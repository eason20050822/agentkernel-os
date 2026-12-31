"""Run the local console and API in one foreground process, bound only to IPv4 loopback."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import webbrowser
from contextlib import nullcontext
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VENV = ROOT / ".venv"
PYTHON = VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
FRONTEND = ROOT / "frontend"
DIST = FRONTEND / "dist"
HOST = "127.0.0.1"
MIN_PYTHON = (3, 10)
# The console imports these files from outside frontend/. They must participate
# in cache invalidation and keep their original relative paths in staged builds.
PUBLIC_ARCHIVES = (
    "real_llm_recovery.json",
    "real_llm_outbox.json",
    "outbox_results.json",
    "outbox_failover.json",
    "outbox_restore.json",
)


def arguments(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-port", type=int, default=8000)
    parser.add_argument("--web-port", type=int, default=5173)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument(
        "--skip-install", action="store_true", help="use existing packages and dist"
    )
    parser.add_argument(
        "--smoke-test", action="store_true", help="offline check of the prebuilt UI, API and SSE"
    )
    args = parser.parse_args(argv)
    if not all(1 <= port <= 65535 for port in (args.api_port, args.web_port)):
        parser.error("ports must be in 1..65535")
    if args.api_port == args.web_port:
        parser.error("API and web ports must differ")
    if args.smoke_test:
        args.skip_install = args.no_browser = True
    return args


def fingerprint(version: str, inputs: list[Path]) -> str:
    digest = hashlib.sha256(version.encode())
    for path in sorted(inputs):
        digest.update(path.relative_to(ROOT).as_posix().encode())
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def cached(stamp: Path, key: str) -> bool:
    return stamp.is_file() and stamp.read_text(encoding="ascii") == key


def install_python() -> None:
    stamp = VENV / ".agentkernel-requirements"
    key = fingerprint(sys.version, [ROOT / "requirements.txt"])
    if not cached(stamp, key):
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "-r", "requirements.txt"], cwd=ROOT, check=True
        )
        stamp.write_text(key, encoding="ascii")


def files_in(directory: Path) -> list[Path]:
    return [path for path in directory.rglob("*") if path.is_file()]


def web_inputs() -> list[Path]:
    sources = [
        p
        for p in FRONTEND.iterdir()
        if p.is_file() and p.suffix in {".ts", ".js", ".json", ".html"}
    ]
    for folder in ("public", "src", "e2e"):
        sources.extend(files_in(FRONTEND / folder))
    sources.extend(ROOT / "backend/chaos" / name for name in PUBLIC_ARCHIVES)
    return sources


def build_web() -> None:
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    node = shutil.which("node")
    if not node or not npm:
        raise RuntimeError("Install Node.js 22.12+ (22.x) or 24+ with npm.")
    version = subprocess.check_output([node, "-p", "process.versions.node"], text=True).strip()
    major, minor, _ = map(int, version.split("."))
    if not ((major == 22 and minor >= 12) or major >= 24):
        raise RuntimeError(f"Node.js {version} is unsupported. Use 22.12+ (22.x) or 24+.")

    inputs = web_inputs()
    build_key = fingerprint(version, inputs)
    stamp = ROOT / ".local" / "launcher" / "build"
    # Also detect a partial build or an asset removed since the previous launch.
    if (DIST / "index.html").is_file() and cached(stamp, fingerprint(build_key, files_in(DIST))):
        return

    # Vite treats a literal '#' in absolute filenames as a URL fragment. Stage just the
    # public sources and explicitly listed archives, never the entire backend.
    staged = "#" in str(FRONTEND)
    with tempfile.TemporaryDirectory(prefix="ak-build-") if staged else nullcontext() as temp:
        work = Path(temp) / "frontend" if temp else FRONTEND
        if temp:
            for source in inputs:
                target = Path(temp) / source.relative_to(ROOT)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
        deps = work / "node_modules" / ".agentkernel-deps"
        lock = fingerprint(version, [FRONTEND / "package.json", FRONTEND / "package-lock.json"])
        if not cached(deps, lock) or not (deps.parent / "vite/bin/vite.js").is_file():
            subprocess.run(
                [npm, "ci", "--include=dev", "--no-audit", "--no-fund"], cwd=work, check=True
            )
            deps.write_text(lock, encoding="ascii")
        subprocess.run([npm, "run", "build"], cwd=work, check=True)
        if temp:
            shutil.copytree(work / "dist", DIST, dirs_exist_ok=True)
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(fingerprint(build_key, files_in(DIST)), encoding="ascii")


def listener(port: int) -> socket.socket:
    sock = socket.socket()
    try:
        option = socket.SO_EXCLUSIVEADDRUSE if os.name == "nt" else socket.SO_REUSEADDR
        sock.setsockopt(socket.SOL_SOCKET, option, 1)
        sock.bind((HOST, port))
        sock.listen()
        return sock
    except OSError as error:
        sock.close()
        raise RuntimeError(
            f"Cannot bind {HOST}:{port} (error {error.errno}). Choose a different port."
        ) from error


async def smoke(url: str, origin: str, api: str) -> None:
    import httpx

    async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
        page = (await client.get(url)).raise_for_status()
        module = re.search(r'<script\b[^>]*\bsrc="\./(assets/[\w.-]+\.js)"', page.text)
        if not module:
            raise RuntimeError("Missing built console entry point")
        script = (await client.get(f"{origin}/{module[1]}")).raise_for_status()
        if "apiPort" not in script.text:
            raise RuntimeError("The console does not support the local API port")
        health = (await client.get(api + "/health")).raise_for_status().json()
        runtime = (await client.get(api + "/runtime")).raise_for_status().json()
        if health["status"] != "ok" or not runtime["provider"].startswith("sim-"):
            raise RuntimeError("Expected a healthy simulator")
        headers = {"Origin": origin}
        run = await client.post(api + "/runs", headers=headers, json={"scenario": "gateway"})
        if run.raise_for_status().headers.get("access-control-allow-origin") != origin:
            raise RuntimeError("Cross-origin API access failed")
        path = api + "/runs/" + run.json()["run_id"]
        events = (await client.get(path + "/events", headers=headers)).raise_for_status()
        if not events.headers["content-type"].startswith("text/event-stream"):
            raise RuntimeError("Expected SSE")
        frames = [
            dict(line.split(": ", 1) for line in block.splitlines())
            for block in events.text.strip().split("\n\n")
            if not block.startswith(":")
        ]
        end = frames.pop()
        if (
            not frames
            or end.get("event") != "end"
            or json.loads(end["data"])["status"] != "completed"
        ):
            raise RuntimeError("The simulator run did not complete")
        replay = (await client.get(path + "/verify")).raise_for_status().json()
        if (
            not replay["verified"]
            or json.loads(frames[-1]["data"])["event_hash"] != replay["head_hash"]
        ):
            raise RuntimeError("SSE and replay disagree")
        print(f"Verified console, API, simulator, {len(frames)} SSE events and replay.")


async def serve(
    args: argparse.Namespace, api_socket: socket.socket, web_socket: socket.socket, temp: str | None
) -> None:
    import uvicorn
    from starlette.applications import Starlette
    from starlette.middleware.trustedhost import TrustedHostMiddleware
    from starlette.routing import Mount
    from starlette.staticfiles import StaticFiles

    from backend.config import Settings
    from backend.main import create_app

    settings = None
    if temp:
        settings = Settings(
            db=Path(temp) / "smoke.db", provider="simulator", sim_min_ms=0, sim_max_ms=0
        )
    api = create_app(settings)
    web = Starlette(routes=[Mount("/", StaticFiles(directory=DIST, html=True))])
    web.add_middleware(TrustedHostMiddleware, allowed_hosts=[HOST, "localhost"])

    async def app(scope, receive, send):
        # Route by the bound socket, never by a client-supplied Host header.
        target = web if scope["type"] == "http" and scope["server"][1] == args.web_port else api
        await target(scope, receive, send)

    config = uvicorn.Config(
        app,
        host=HOST,
        port=args.api_port,
        log_level="warning",
        proxy_headers=False,
        ws="none",
        workers=1,
        timeout_graceful_shutdown=5,
    )
    origin = f"http://{HOST}:{args.web_port}"
    url = f"{origin}/?local=1&apiPort={args.api_port}#/overview"
    base = f"http://{HOST}:{args.api_port}/api"

    class LocalServer(uvicorn.Server):
        smoke_error: Exception | None = None

        async def main_loop(self):
            # Uvicorn enters here only after lifespan startup and both binds succeed.
            print(f"Console: {url}\nAPI: {base}/health", flush=True)
            if args.smoke_test:
                try:
                    await asyncio.wait_for(smoke(url, origin, base), timeout=30)
                except Exception as error:
                    # Let Uvicorn close SQLite and both listeners before reporting failure.
                    self.smoke_error = error
                return
            print("Press Ctrl+C to stop both listeners.", flush=True)
            if not args.no_browser:
                await asyncio.to_thread(webbrowser.open, url)
            await super().main_loop()

    server = LocalServer(config)
    await server.serve(sockets=[api_socket, web_socket])
    if server.smoke_error:
        raise RuntimeError(f"Smoke test failed: {server.smoke_error}") from server.smoke_error


def main(argv: list[str]) -> int:
    args = arguments(argv)
    if sys.version_info < MIN_PYTHON:
        raise RuntimeError("Python 3.10 or later is required.")
    if not args.skip_install and not PYTHON.is_file():
        subprocess.run([sys.executable, "-m", "venv", ".venv"], cwd=ROOT, check=True)
    if PYTHON.is_file() and Path(sys.prefix).resolve() != VENV.resolve():
        command = [str(PYTHON), "-m", "scripts.serve", *argv]
        if os.name != "nt":
            os.execv(command[0], command)
        # Windows exec spawns a process and exits immediately. Stay in the foreground
        # while the venv interpreter handles console signals and drains its listeners.
        with subprocess.Popen(command, cwd=ROOT) as child:
            try:
                return child.wait()
            except KeyboardInterrupt:
                return child.wait(timeout=15)
    if not args.skip_install:
        install_python()
        build_web()
    if not (DIST / "index.html").is_file():
        raise RuntimeError(
            "Missing frontend/dist. Run once without --skip-install or --smoke-test."
        )
    with listener(args.api_port) as api, listener(args.web_port) as web:
        temporary = (
            tempfile.TemporaryDirectory(prefix="ak-smoke-") if args.smoke_test else nullcontext()
        )
        with temporary as temp:
            asyncio.run(serve(args, api, web, temp))
    if args.smoke_test:
        print("Smoke passed. Both listeners closed.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit(130)
    except ImportError as exc:
        sys.exit(f"AgentKernel-OS: {exc}. Run once without --skip-install or --smoke-test.")
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(f"AgentKernel-OS: {exc}")
