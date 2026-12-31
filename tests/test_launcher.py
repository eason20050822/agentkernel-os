"""Regression checks for installation, loopback isolation and the foreground lifecycle."""

import os
import shutil
import subprocess
import sys

import pytest

from scripts import serve


@pytest.mark.parametrize("ports", [(0, 5173), (8000, 65536), (5173, 5173)])
def test_invalid_ports_rejected_before_install(ports):
    with pytest.raises(SystemExit, match="2"):
        serve.arguments(["--api-port", str(ports[0]), "--web-port", str(ports[1])])


@pytest.mark.parametrize("staged", [False, True])
def test_cached_build_and_recovery(tmp_path, monkeypatch, staged):
    if staged:
        tmp_path = tmp_path / "中文 path #1"
        tmp_path.mkdir()
    web = tmp_path / "frontend"
    venv = tmp_path / ".venv"
    venv.mkdir()
    (web / "src").mkdir(parents=True)
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("fastapi")
    lock = web / "package-lock.json"
    lock.write_text("{}")
    (web / "package.json").write_text("{}")
    (web / ".env").write_text("LOCAL_ONLY=private")
    data = tmp_path / "backend/chaos"
    data.mkdir(parents=True)
    for name in serve.PUBLIC_ARCHIVES:
        (data / name).write_text("{}")
    (data / "private.json").write_text("not a public archive")
    (data / "bank.db").touch()
    source = web / "src/app.ts"
    source.write_text("export {}")
    monkeypatch.setattr(serve, "ROOT", tmp_path)
    monkeypatch.setattr(serve, "VENV", venv)
    monkeypatch.setattr(serve, "FRONTEND", web)
    monkeypatch.setattr(serve, "DIST", web / "dist")
    monkeypatch.setattr(shutil, "which", lambda program: program)
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: "22.12.0")
    calls = []

    def command(argv, cwd, check):
        assert check
        if "pip" in argv:
            calls.append("pip")
        elif "ci" in argv:
            if staged:
                assert "#" not in str(cwd)
                assert (cwd / "src/app.ts").is_file()
                assert not (cwd / ".env").exists()
                staged_data = cwd.parent / "backend/chaos"
                assert {p.name for p in staged_data.iterdir()} == set(serve.PUBLIC_ARCHIVES)
                for name in serve.PUBLIC_ARCHIVES:
                    assert (staged_data / name).read_bytes() == (data / name).read_bytes()
            calls.append("npm ci")
            vite = cwd / "node_modules/vite/bin/vite.js"
            vite.parent.mkdir(parents=True, exist_ok=True)
            vite.touch()
        else:
            calls.append("build")
            (cwd / "dist").mkdir(exist_ok=True)
            (cwd / "dist/index.html").touch()
            (cwd / "dist/console.js").write_text("built")

    monkeypatch.setattr(subprocess, "run", command)
    for _ in range(2):
        serve.install_python()
        serve.build_web()
    assert calls == ["pip", "npm ci", "build"]
    calls.clear()
    source.write_text("export const port = 8000")
    serve.build_web()
    # A staged build only retains dist. The temporary node_modules tree is removed.
    expected_rebuild = ["npm ci", "build"] if staged else ["build"]
    assert calls == expected_rebuild
    for name in serve.PUBLIC_ARCHIVES:
        calls.clear()
        (data / name).write_text('{"case":1}')
        serve.build_web()
        serve.build_web()
        assert calls == expected_rebuild
    calls.clear()
    (data / "private.json").write_text("changed")
    serve.build_web()
    assert not calls
    calls.clear()
    (web / "dist/console.js").write_text("damaged")
    serve.build_web()
    assert calls == expected_rebuild
    assert (web / "dist/console.js").read_text() == "built"
    calls.clear()
    lock.write_text('{"version":2}')
    requirements.write_text("uvicorn")
    serve.install_python()
    serve.build_web()
    assert calls == ["pip", "npm ci", "build"]


def test_launcher_tracks_every_external_archive_imported_by_the_console():
    import re

    imports = {
        name
        for folder in ("src", "e2e")
        for source in (serve.FRONTEND / folder).rglob("*.ts*")
        for name in re.findall(r"backend/chaos/([a-z_]+\.json)", source.read_text(encoding="utf8"))
    }
    assert imports == set(serve.PUBLIC_ARCHIVES)
    assert all((serve.ROOT / "backend/chaos" / name).is_file() for name in imports)


def test_busy_web_port_preserves_existing_listener(tmp_path, monkeypatch):
    (tmp_path / "index.html").touch()
    monkeypatch.setattr(serve, "DIST", tmp_path)
    monkeypatch.setattr(serve, "PYTHON", tmp_path / "absent")
    with serve.listener(0) as existing:
        web_port = existing.getsockname()[1]
        with serve.listener(0) as free:
            api_port = free.getsockname()[1]
        with pytest.raises(RuntimeError, match=f"Cannot bind 127.0.0.1:{web_port}"):
            serve.main(["--api-port", str(api_port), "--web-port", str(web_port), "--smoke-test"])
        assert existing.getsockname() == (serve.HOST, web_port)
        with serve.listener(api_port):
            pass


@pytest.mark.parametrize("good_entry", [True, False])
def test_offline_smoke_and_cleanup(tmp_path, good_entry):
    # Backend-only CI has no node_modules. Use a small static fixture and the real API,
    # SQLite journal and SSE over TCP. The release smoke command uses the full Vite build.
    project = tmp_path / "中文 workspace #1"
    scripts = project / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "__init__.py").touch()
    shutil.copyfile(serve.__file__, scripts / "serve.py")
    dist = project / "frontend/dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text('<script type="module" src="./assets/main.js"></script>')
    if good_entry:
        (dist / "assets/main.js").write_text("new URLSearchParams(location.search).get('apiPort')")
    (project / ".env").write_text("AK_CONCURRENCY=invalid\nAK_DB=private.db")
    env = {
        **os.environ,
        "PYTHONPATH": str(serve.ROOT),
        "PYTHONUTF8": "1",
        "AK_PROVIDER": "openai",
        "AK_FAST_API_KEY": "unused-smoke-sentinel",
        "AK_DB": str(project / "existing.db"),
        "HTTP_PROXY": "http://127.0.0.1:1",
        "NO_PROXY": "",
        "TEMP": str(tmp_path),
        "TMPDIR": str(tmp_path),
    }
    with serve.listener(0) as api, serve.listener(0) as web:
        api_port, web_port = api.getsockname()[1], web.getsockname()[1]
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.serve",
            "--smoke-test",
            "--api-port",
            str(api_port),
            "--web-port",
            str(web_port),
        ],
        cwd=project,
        env=env,
        capture_output=True,
        encoding="utf8",
        timeout=45,
    )
    assert f"http://127.0.0.1:{web_port}/?local=1&apiPort={api_port}#/overview" in result.stdout
    if good_entry:
        assert result.returncode == 0, result.stderr
        assert "SSE events and replay" in result.stdout
        assert "Smoke passed" in result.stdout
    else:
        assert result.returncode != 0
        assert "Smoke test failed" in result.stderr
    assert "unused-smoke-sentinel" not in result.stdout + result.stderr
    assert not list(project.rglob("*.db*"))
    assert not list(tmp_path.glob("ak-smoke-*"))
    assert not (project / ".venv").exists()
    with serve.listener(api_port), serve.listener(web_port):
        pass
