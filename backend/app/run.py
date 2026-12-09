from __future__ import annotations

import os
import socket
import uvicorn

from . import config
from .config import BASE_DIR

BACKEND_PORT_FILE = BASE_DIR / "data" / ".backend_port"


def find_free_port(host: str, start_port: int, max_tries: int = 100) -> int:
    for port in range(start_port, start_port + max_tries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((host, port))
                return port
            except OSError:
                continue
    raise RuntimeError(f"Fant ingen ledig port mellom {start_port} og {start_port + max_tries - 1}")


def main() -> None:
    requested = int(os.environ.get("BACKEND_PORT") or config.settings.backend_port)
    host = config.settings.backend_host
    chosen = find_free_port(host, requested)
    if chosen != requested:
        print(
            f"[{config.settings.app_name} Backend] Port {requested} er opptatt – bytter automatisk til port {chosen}",
            flush=True,
        )
    os.environ["BACKEND_PORT"] = str(chosen)
    BACKEND_PORT_FILE.parent.mkdir(parents=True, exist_ok=True)
    BACKEND_PORT_FILE.write_text(str(chosen), encoding="utf-8")
    reload_raw = os.environ.get("DEV_RELOAD", str(config.settings.dev_reload)).strip().lower()
    dev_reload = reload_raw in ("1", "true", "yes", "on")
    print(f"[{config.settings.app_name} Backend] Starter server på http://{host}:{chosen}", flush=True)
    uvicorn.run("app.main:app", host=host, port=chosen, reload=dev_reload)


if __name__ == "__main__":
    main()
