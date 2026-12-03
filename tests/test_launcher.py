"""Exercise the Windows launcher without touching the actual invoice directory."""

from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
from threading import Thread
from time import monotonic, sleep

import pytest


# Stand in for the parallel API's factory; the launcher still uses a real
# listener, Uvicorn, ASGI lifespan, and HTTP health response.
_TEST_API = '''
import json
import sys
from types import ModuleType

api = ModuleType("invoice_manager.api")

def create_app(config_file):
    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            await receive()
            await send({"type": "lifespan.startup.complete"})
            await receive()
            await send({"type": "lifespan.shutdown.complete"})
            return
        payload = {"service": "invoice-manager", "config_file": str(config_file)}
        if config_file.is_file():
            payload.update(json.loads(config_file.read_text(encoding="utf-8")))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": json.dumps(payload).encode()})
    return app

api.create_app = create_app
sys.modules[api.__name__] = api
from invoice_manager.launcher import main
raise SystemExit(main())
'''


def _get_health(port):
    conn = HTTPConnection("127.0.0.1", port, timeout=0.25)
    try:
        conn.request("GET", "/api/health")
        with conn.getresponse() as response:
            return json.load(response)
    finally:
        conn.close()


@contextmanager
def _running_launcher(tmp_path, config, *, default_config=False, port=None, stop=False):
    if port is None:
        with socket.socket() as available:
            available.bind(("127.0.0.1", 0))
            port = available.getsockname()[1]
    source = Path(__file__).resolve().parents[1] / "src"
    env = dict(os.environ, PYTHONPATH=str(source), LOCALAPPDATA=str(tmp_path),
               PYTHONIOENCODING="utf-8")
    command = [sys.executable, "-c", _TEST_API, "--port", str(port), "--no-browser"]
    if not default_config:
        command.extend(("--config", str(config)))
    # CTRL_BREAK_EVENT is the Windows test equivalent of an interactive Ctrl+C.
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if stop and os.name == "nt" else 0
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          env=env, encoding="utf-8", creationflags=flags) as process:
        try:
            deadline = monotonic() + 10
            while monotonic() < deadline and process.poll() is None:
                try:
                    health = _get_health(port)
                except OSError:
                    sleep(0.05)
                else:
                    break
            else:
                if process.poll() is None:
                    process.terminate()
                output, _ = process.communicate(timeout=5)
                pytest.fail(f"Launcher did not become ready: {output}")
            yield port, health
            assert process.poll() is None, "The original instance was stopped"
            if stop:
                graceful = signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT
                process.send_signal(graceful)
                output, _ = process.communicate(timeout=10)
                assert "Application shutdown complete" in output
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=5)


def test_launcher_listens_on_ipv4_loopback_only(tmp_path):
    # Binding a wildcard would also prevent this socket on any non-loopback
    # interface from using the launcher's port. No external traffic is sent.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 80))
        except OSError:
            pytest.skip("No routable non-loopback interface available")
        non_loopback = probe.getsockname()[0]
    with _running_launcher(tmp_path, tmp_path / "unused.json") as (port, _):
        with socket.socket() as other_interface:
            other_interface.bind((non_loopback, port))
            other_interface.listen()


def test_launcher_can_restart_on_same_port_after_graceful_shutdown(tmp_path):
    config = tmp_path / "settings.json"
    with _running_launcher(tmp_path, config, stop=True) as (port, first):
        assert _get_health(port) == first
    with _running_launcher(tmp_path, config, port=port) as (_, second):
        assert second == first


def test_launcher_uses_existing_custom_configuration_without_touching_root(tmp_path):
    root = tmp_path / "测试 发票"
    root.mkdir()
    marker = root / "existing.txt"
    marker.write_bytes(b"keep")
    config = tmp_path / "custom settings.json"
    original = json.dumps({"root_dir": str(root)}, ensure_ascii=False)
    config.write_text(original, encoding="utf-8")

    with _running_launcher(tmp_path, config) as (_, health):
        assert health["config_file"] == str(config)
        assert health["root_dir"] == str(root)
        assert config.read_text(encoding="utf-8") == original
        assert list(root.iterdir()) == [marker]
        assert not (tmp_path / "InvoiceProcessing").exists()


def test_default_unconfigured_start_does_not_create_config_directory(tmp_path):
    config = tmp_path / "InvoiceProcessing" / "config.json"
    with _running_launcher(tmp_path, config, default_config=True) as (_, health):
        assert health["config_file"] == str(config)
        assert not config.parent.exists()


@pytest.mark.parametrize("no_browser", [False, True])
def test_repeated_launch_reuses_same_config(tmp_path, monkeypatch, capsys, no_browser):
    from invoice_manager import launcher

    config = tmp_path / "settings.json"
    opened = []
    monkeypatch.setattr(launcher.webbrowser, "open", lambda url: opened.append(url) or True)
    with _running_launcher(tmp_path, config) as (port, before):
        args = ["--port", str(port), "--config", str(config)]
        if no_browser:
            args.append("--no-browser")
        assert launcher.main(args) == 0
        assert "already running" in capsys.readouterr().out.lower()
        assert _get_health(port) == before
        assert opened == ([] if no_browser else [f"http://127.0.0.1:{port}/"])


def test_launcher_refuses_same_port_with_different_configuration(tmp_path, monkeypatch, capsys):
    from invoice_manager import launcher

    monkeypatch.setattr(launcher.webbrowser, "open", lambda _: pytest.fail("Opened wrong instance"))
    with _running_launcher(tmp_path, tmp_path / "settings.json") as (port, before):
        assert launcher.main(["--port", str(port), "--config", str(tmp_path / "another.json")]) == 1
        assert "configuration" in capsys.readouterr().err.lower()
        assert _get_health(port) == before


def test_launcher_refuses_unrelated_listener_without_opening_browser(tmp_path, monkeypatch, capsys):
    from invoice_manager import launcher

    class Unrelated(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"service":"unrelated"}')

    monkeypatch.setattr(launcher.webbrowser, "open", lambda _: pytest.fail("Opened unrelated service"))
    with ThreadingHTTPServer(("127.0.0.1", 0), Unrelated) as other:
        thread = Thread(target=other.serve_forever)
        thread.start()
        try:
            assert launcher.main(["--port", str(other.server_port),
                                  "--config", str(tmp_path / "settings.json")]) == 1
            assert "in use" in capsys.readouterr().err.lower()
            assert _get_health(other.server_port) == {"service": "unrelated"}
        finally:
            other.shutdown()
            thread.join(timeout=5)


@pytest.mark.parametrize("port", ["0", "65536", "bad"])
def test_launcher_rejects_invalid_port(port):
    from invoice_manager import launcher

    with pytest.raises(SystemExit) as error:
        launcher.main(["--port", port])
    assert error.value.code == 2


def test_powershell_script_does_not_install_without_consent(tmp_path):
    host = shutil.which("powershell") or shutil.which("pwsh")
    if host is None:
        pytest.skip("PowerShell is not installed")
    repo = tmp_path / "project with spaces"
    scripts = repo / "scripts"
    scripts.mkdir(parents=True)
    script = scripts / "start.ps1"
    shutil.copyfile(Path(__file__).resolve().parents[1] / "scripts" / script.name, script)
    result = subprocess.run(
        [host, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), "-NoBrowser"],
        cwd=tmp_path, capture_output=True, timeout=15,
    )
    assert result.returncode == 1
    assert b"py -3 -m venv .venv" in result.stderr
    assert not (repo / ".venv").exists()
