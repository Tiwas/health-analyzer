from __future__ import annotations

import atexit
import os
import signal
import socket
import sys
from pathlib import Path
import uvicorn

from . import config
from .config import BASE_DIR

BACKEND_PORT_FILE = BASE_DIR / "data" / ".backend_port"


def _cleanup_port_file(port_file: Path = BACKEND_PORT_FILE) -> None:
    try:
        if port_file.exists():
            port_file.unlink()
    except OSError:
        pass


def find_free_port(host: str, start_port: int, max_tries: int = 100) -> int:
    for port in range(start_port, start_port + max_tries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((host, port))
                return port
            except OSError:
                continue
    raise RuntimeError(f"Could not find a free port between {start_port} and {start_port + max_tries - 1}")


def main() -> None:
    requested = int(os.environ.get("BACKEND_PORT") or config.settings.backend_port)
    host = config.settings.backend_host
    chosen = find_free_port(host, requested)
    if chosen != requested:
        print(
            f"[{config.settings.app_name} Backend] Port {requested} is busy – switching automatically to port {chosen}",
            flush=True,
        )
    os.environ["BACKEND_PORT"] = str(chosen)
    BACKEND_PORT_FILE.parent.mkdir(parents=True, exist_ok=True)
    BACKEND_PORT_FILE.write_text(str(chosen), encoding="utf-8")

    atexit.register(_cleanup_port_file, BACKEND_PORT_FILE)

    def _handle_signal(_signum: int, _frame: object) -> None:
        _cleanup_port_file(BACKEND_PORT_FILE)
        sys.exit(0)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_signal)
        except (ValueError, OSError):
            pass

    reload_raw = os.environ.get("DEV_RELOAD", str(config.settings.dev_reload)).strip().lower()
    dev_reload = reload_raw in ("1", "true", "yes", "on")
    print(f"[{config.settings.app_name} Backend] Starting server on http://{host}:{chosen}", flush=True)
    try:
        uvicorn.run("app.main:app", host=host, port=chosen, reload=dev_reload)
    finally:
        _cleanup_port_file(BACKEND_PORT_FILE)


if __name__ == "__main__":
    main()
