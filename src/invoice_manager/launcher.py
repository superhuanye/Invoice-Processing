"""Start or reuse the local invoice management server."""

import argparse
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import socket
import sys
from threading import Thread
from time import monotonic, sleep
import webbrowser


HOST = "127.0.0.1"
DEFAULT_PORT = 8765
_HEALTH_PATH = "/api/health"
_CONFIG_HEADER = "X-Invoice-Manager-Config"


def _port(value: str) -> int:
    try:
        port = int(value)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be an integer from 1 to 65535")
    return port


def _config_path(config: Path | None) -> Path:
    if config is None:
        local_appdata = os.environ.get("LOCALAPPDATA")
        base = Path(local_appdata) if local_appdata else Path.home() / "AppData" / "Local"
        config = base / "InvoiceProcessing" / "config.json"
    return config.expanduser().absolute()


def _probe(port: int, config_id: str) -> str | None:
    connection = HTTPConnection(HOST, port, timeout=0.5)
    try:
        connection.request("GET", _HEALTH_PATH)
        with connection.getresponse() as response:
            if response.status != 200:
                return "other"
            payload = json.loads(response.read(4096))
            if not isinstance(payload, dict) or payload.get("service") != "invoice-manager":
                return "other"
            if response.getheader(_CONFIG_HEADER) != config_id:
                return "different-config"
            return "matching"
    except ConnectionRefusedError:
        # A concurrent launcher may already own the socket but be in startup.
        return None
    except (OSError, HTTPException, ValueError):
        return "other"
    finally:
        connection.close()


def _open_browser(url: str) -> None:
    try:
        if webbrowser.open(url):
            return
    except (webbrowser.Error, OSError):
        pass
    print(f"Could not open the browser. Open {url} manually.", file=sys.stderr, flush=True)


def _serve(listener: socket.socket, config: Path, config_id: str, url: str, open_browser: bool) -> int:
    import uvicorn

    from .api import create_app

    api = create_app(config_file=config)

    async def app(scope, receive, send):
        if scope["type"] != "http" or scope["path"] != _HEALTH_PATH:
            await api(scope, receive, send)
            return

        async def send_with_identity(message):
            if message["type"] == "http.response.start":
                header = (_CONFIG_HEADER.lower().encode("ascii"), config_id.encode("ascii"))
                message = {**message, "headers": [*message.get("headers", ()), header]}
            await send(message)

        await api(scope, receive, send_with_identity)

    class LocalServer(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            if self.started:
                print(f"Invoice Manager is running at {url}", flush=True)
                if open_browser:
                    Thread(target=_open_browser, args=(url,), daemon=True).start()

    server = LocalServer(uvicorn.Config(
        app, host=HOST, port=listener.getsockname()[1], interface="asgi3",
        proxy_headers=False, workers=1, lifespan="on", access_log=False,
    ))
    try:
        server.run(sockets=[listener])
    except KeyboardInterrupt:
        # Uvicorn restores the normal SIGINT handler after graceful shutdown.
        pass
    return 0 if server.started else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Invoice Manager on this computer only.")
    parser.add_argument("--port", type=_port, default=DEFAULT_PORT, help="loopback port (default: %(default)s)")
    parser.add_argument("--config", type=Path, help="settings JSON (default: %%LOCALAPPDATA%%/InvoiceProcessing/config.json)")
    parser.add_argument("--no-browser", action="store_true", help="do not open the management page automatically")
    args = parser.parse_args(argv)

    config = _config_path(args.config)
    config_id = sha256(os.fsencode(os.path.normcase(config.resolve()))).hexdigest()
    url = f"http://{HOST}:{args.port}/"

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        if os.name == "nt":
            # Never share a port with an existing Windows process.
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((HOST, args.port))
        except OSError as error:
            deadline = monotonic() + 2
            state = _probe(args.port, config_id)
            while state is None and monotonic() < deadline:
                sleep(0.1)
                state = _probe(args.port, config_id)
            if state == "matching":
                print(f"Invoice Manager is already running at {url}")
                if not args.no_browser:
                    _open_browser(url)
                return 0
            if state == "different-config":
                print(f"{url} is running Invoice Manager with a different or unverified configuration. "
                      "Stop that instance or choose another --port.", file=sys.stderr)
            elif state == "other":
                print(f"Port {args.port} is in use by another or unrecognized service. "
                      "Choose another --port.", file=sys.stderr)
            else:
                print(f"Cannot listen at {url}: {error}. "
                      "If Invoice Manager is still starting, try again once it is ready.", file=sys.stderr)
            return 1
        return _serve(listener, config, config_id, url, not args.no_browser)


if __name__ == "__main__":
    raise SystemExit(main())
