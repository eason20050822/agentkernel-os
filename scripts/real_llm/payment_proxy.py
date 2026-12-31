"""Two real loopback hops. Only the payment proxy can release a response.

The gateway does not know about crash injection. Its HTTP handler returns after
Ledger.handle commits. The observer then parks the reply outside both databases.
"""

from __future__ import annotations

import re
import secrets
import threading
from collections.abc import Callable
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

from backend.chaos.ledger import Ledger
from backend.kernel.journal import encode

from .payment_worker import ORDER_KEY
from .service import LOOPBACK, sha

Response = tuple[int, bytes] | None
Handler = Callable[[int, str, dict, bytes], Response]


@contextmanager
def _listen(credentials: dict[int, str], forward: Handler):
    class Server(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            auth = self.headers.get("Authorization", "")
            rank = next(
                (
                    n
                    for n, key in credentials.items()
                    if secrets.compare_digest(auth, "Bearer " + key)
                ),
                None,
            )
            if rank is None or self.path not in ("/execute", "/reconcile"):
                self.send_error(403)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                token = self.headers.get("X-Fencing-Token")
                key = self.headers.get("Idempotency-Key")
                digest = self.headers.get("X-Request-SHA256", "")
                if (
                    key != ORDER_KEY
                    or not re.fullmatch("[0-9a-f]{64}", digest)
                    or (token is not None and not re.fullmatch("[1-9][0-9]{0,17}", token))
                    or not 0 < size <= 1024**2
                ):
                    raise ValueError("invalid lab request")
                headers = {"Idempotency-Key": key, "X-Request-SHA256": digest}
                if token is not None:
                    headers["X-Fencing-Token"] = token
                result = forward(rank, self.path[1:], headers, self.rfile.read(size))
            except Exception:
                self.send_error(502)
                return
            if result is None:
                self.close_connection = True
                return
            code, body = result
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer((LOOPBACK, 0), Server) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.025,), daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join(timeout=5)


class PaymentProxy:
    """Record every valid POST. Only the first successful charge is withheld."""

    def __init__(self, now: Callable[[], int]):
        self.now = now
        self.requests: list[dict] = []
        self.credentials = {n: secrets.token_hex(32) for n in (1, 2)}
        self.committed = threading.Event()
        self.discard = threading.Event()
        self.dropped = threading.Event()
        self.lock = threading.Lock()

    @contextmanager
    def serve(self, ledger: Ledger):
        # The child has neither the upstream credentials nor an upstream address.
        # The generation labels identify the two proxy clients for audit only.
        gateway_keys = {n: secrets.token_hex(32) for n in (1, 2)}

        def bank(generation, action, headers, request):
            token = headers.get("X-Fencing-Token")
            result = ledger.handle(
                action,
                headers["Idempotency-Key"],
                int(token) if token else None,
                headers["X-Request-SHA256"],
                request.decode(),
                generation=generation,
            )
            return result.code, encode(result.body()).encode()

        with (
            _listen(gateway_keys, bank) as port,
            httpx.Client(base_url=f"http://{LOOPBACK}:{port}", timeout=20, trust_env=False) as http,
        ):

            def intercept(generation, action, headers, request):
                with self.lock:
                    row = {
                        "seq": len(self.requests) + 1,
                        "generation": generation,
                        "action": action,
                        "headers": headers,
                        "request_body": request.decode(),
                        "request_sha256": sha(request),
                        "start_us": self.now(),
                    }
                    self.requests.append(row)
                response = http.post(
                    action,
                    content=request,
                    headers={
                        **headers,
                        "Content-Type": "application/json",
                        "Authorization": "Bearer " + gateway_keys[generation],
                    },
                )
                row.update(
                    upstream_us=self.now(),
                    status=response.status_code,
                    response_body=response.content.decode(),
                    response_sha256=sha(response.content),
                )
                if (
                    row["seq"] == 1
                    and generation == 1
                    and action == "execute"
                    and response.is_success
                ):
                    self.committed.set()
                    # There is deliberately no path to forward this first response.
                    released = self.discard.wait(timeout=60)
                    row.update(end_us=self.now(), delivery="withheld" if released else "expired")
                    self.dropped.set()
                    return None
                row.update(end_us=self.now(), delivery="forwarded")
                return response.status_code, response.content

            with _listen(self.credentials, intercept) as proxy:
                try:
                    yield proxy
                finally:
                    self.discard.set()
