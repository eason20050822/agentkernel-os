"""A private llama.cpp subprocess and an independent, non-caching HTTP counter."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

from .gpu_lock import gpu_lock
from .worker import GGUF_SHA256, MODEL

HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
LOOPBACK = "127.0.0.1"
SAMPLING = {"temperature": 0, "seed": 42, "max_tokens": 512}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(4 * 1024**2), b""):
            digest.update(block)
    return digest.hexdigest()


def stop_owned(child: subprocess.Popen) -> None:
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=10)


@contextmanager
def engine(root: Path, model: Path, server: Path, device: str | None):
    """No external API, fake transport, inherited endpoint or shared server."""
    if file_hash(model) != GGUF_SHA256:
        raise ValueError("wrong Qwen2.5-Coder GGUF SHA-256")
    # The version and device probes can load a GPU backend too.
    with gpu_lock(), _locked_engine(root, model, server, device) as live:
        yield live


@contextmanager
def _locked_engine(root: Path, model: Path, server: Path, device: str | None):
    with socket.socket() as sock:
        sock.bind((LOOPBACK, 0))
        port = sock.getsockname()[1]
    token = secrets.token_hex(32)
    keyfile = root / "engine.key"
    keyfile.write_text(token + "\n", encoding="ascii")
    flags = [
        "--offline",
        "--no-ui",
        "--no-slots",
        "--no-agent",
        "--parallel",
        "2",
        "--ctx-size",
        "8192",
        "--threads",
        "4",
        "--seed",
        "42",
        "--flash-attn",
        "on",
        "--cache-ram",
        "0",
        "--no-cache-prompt",
        "--gpu-layers",
        "0" if device == "cpu" else "99",
    ]
    if device == "cpu":
        flags.extend(
            ["--device", "none", "--no-op-offload", "--no-kv-offload", "--threads-batch", "4"]
        )
    elif device:
        flags.extend(["--device", device])
    args = [
        str(server),
        "-m",
        str(model),
        "--alias",
        MODEL,
        "--host",
        LOOPBACK,
        "--port",
        str(port),
        "--api-key-file",
        str(keyfile),
        *flags,
    ]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LLAMA_ARG_", "HF_"))}
    env["HF_HUB_OFFLINE"] = "1"
    version = subprocess.run(
        [str(server), "--version"],
        capture_output=True,
        timeout=30,
        env=env,
        check=True,
        creationflags=HIDDEN,
    )
    lines = (version.stdout + version.stderr).decode(errors="replace").splitlines()
    build = next((line.strip() for line in lines if line.startswith("version:")), "")
    if not build:
        raise ValueError("cannot identify llama.cpp version")
    metadata = {
        "model": MODEL,
        "sha256": GGUF_SHA256,
        "bytes": model.stat().st_size,
        "server_sha256": file_hash(server),
        "build": build,
        "flags": flags,
        "sampling": SAMPLING,
    }
    if device and device != "cpu":
        devices = subprocess.run(
            [str(server), "--list-devices"],
            capture_output=True,
            timeout=30,
            env=env,
            check=True,
            creationflags=HIDDEN,
        )
        lines = (devices.stdout + devices.stderr).decode(errors="replace").splitlines()
        prefix = device + ": "
        metadata["device"] = next(
            (
                x.strip()[len(prefix) :].split(" (")[0]
                for x in lines
                if x.strip().startswith(prefix)
            ),
            "",
        )
        if not metadata["device"]:
            raise ValueError(
                "requested inference device is not present in the llama.cpp device list"
            )
    else:
        metadata["device"] = "CPU · 4 threads" if device == "cpu" else "auto"
    with (
        (root / "llama.log").open("wb") as log,
        httpx.Client(
            base_url=f"http://{LOOPBACK}:{port}",
            headers={"Authorization": f"Bearer {token}"},
            trust_env=False,
            timeout=170,
        ) as client,
    ):
        child = subprocess.Popen(
            args, cwd=root, env=env, stdout=log, stderr=log, creationflags=HIDDEN
        )
        try:
            deadline = time.monotonic() + 180
            while child.poll() is None and time.monotonic() < deadline:
                try:
                    if client.get("/health", timeout=2).status_code == 200:
                        models = client.get("/v1/models", timeout=5).raise_for_status().json()
                        if not any(m["id"] == MODEL for m in models["data"]):
                            raise ValueError("unexpected model alias")
                        # An unrelated listener cannot also authenticate our random key.
                        if client.post(
                            "/tokenize",
                            json={"content": "auth"},
                            headers={"Authorization": "Bearer invalid"},
                        ).status_code not in (401, 403):
                            raise RuntimeError("model endpoint accepted an invalid credential")
                        break
                except httpx.TransportError:
                    pass
                time.sleep(0.25)
            else:
                raise RuntimeError(f"llama-server startup failed (exit={child.poll()})")
            print(f"Ready: {MODEL} · {build} · parallel=2", flush=True)
            yield client, metadata
            if child.poll() is not None:
                raise RuntimeError("model server stopped during the experiment")
        finally:
            stop_owned(child)
            keyfile.unlink(missing_ok=True)


class Counter:
    """The worker never owns this clock or these request records."""

    def __init__(self, upstream: httpx.Client, *, capture_wire: bool = False):
        self.upstream = upstream
        self.capture_wire = capture_wire
        self.token = secrets.token_hex(32)
        self.origin = time.perf_counter_ns()
        self.stage = ""
        self.requests: list[dict] = []
        self.lock = threading.Lock()

    def now(self) -> int:
        return (time.perf_counter_ns() - self.origin) // 1000

    def forward(self, key: str, body: bytes) -> bytes:
        payload = json.loads(body)
        if payload["model"] != MODEL or payload["stream"] is not False:
            raise ValueError("unexpected provider payload")
        forwarded = json.dumps({**payload, **SAMPLING}, ensure_ascii=False).encode()
        with self.lock:
            entry = {
                "id": len(self.requests) + 1,
                "stage": self.stage,
                "key": key,
                "request_sha256": sha(forwarded),
                "user": payload["messages"][1]["content"],
                "context_sha256": sha(payload["messages"][0]["content"].encode()),
                "start_us": self.now(),
            }
            # Count *before* the network operation. Never replay, merge or retry in the proxy.
            self.requests.append(entry)
        response = self.upstream.post(
            "/v1/chat/completions",
            content=forwarded,
            headers={"Content-Type": "application/json", "Idempotency-Key": key},
        )
        entry.update(end_us=self.now(), status=response.status_code)
        if self.capture_wire:
            # Only public, generated examples. No endpoint or authorization headers.
            entry.update(request_body=forwarded.decode(), response_body=response.content.decode())
        result = response.raise_for_status().json()
        choice = result["choices"][0]
        entry.update(
            response_sha256=sha(response.content),
            output_sha256=sha(choice["message"]["content"].encode()),
            output=choice["message"]["content"],
            response_id=result["id"],
            model=result["model"],
            finish=choice["finish_reason"],
            prompt_tokens=result["usage"]["prompt_tokens"],
            completion_tokens=result["usage"]["completion_tokens"],
            timings=result.get("timings", {}),
        )
        return response.content


@contextmanager
def counting_proxy(counter: Counter):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            if (
                self.path != "/v1/chat/completions"
                or not secrets.compare_digest(
                    self.headers.get("Authorization", ""), "Bearer " + counter.token
                )
                or not 0 < length <= 1024**2
            ):
                self.send_error(403)
                return
            try:
                result = counter.forward(self.headers["Idempotency-Key"], self.rfile.read(length))
            except Exception:
                self.send_error(502)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(result)))
            self.end_headers()
            self.wfile.write(result)

    with ThreadingHTTPServer((LOOPBACK, 0), Handler) as proxy:
        thread = threading.Thread(target=proxy.serve_forever, args=(0.025,), daemon=True)
        thread.start()
        try:
            yield proxy.server_port
        finally:
            proxy.shutdown()
            thread.join(timeout=5)
