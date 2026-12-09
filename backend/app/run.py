from __future__ import annotations

import os
import socket
import uvicorn

from .config import BASE_DIR, settings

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
    requested = int(os.environ.get("BACKEND_PORT") or settings.backend_port)
    host = settings.backend_host
    chosen = find_free_port(host, requested)
    if chosen != requested:
        print(
            f"[{settings.app_name} Backend] Port {requested} er opptatt – bytter automatisk til port {chosen}",
            flush=True,
        )
    os.environ["BACKEND_PORT"] = str(chosen)
    BACKEND_PORT_FILE.parent.mkdir(parents=True, exist_ok=True)
    BACKEND_PORT_FILE.write_text(str(chosen), encoding="utf-8")
    print(f"[{settings.app_name} Backend] Starter server på http://{host}:{chosen}", flush=True)
    uvicorn.run("app.main:app", host=host, port=chosen, reload=True)


if __name__ == "__main__":
    main()
