from __future__ import annotations

import logging
import os
import sys
from contextlib import asynccontextmanager
from html import escape
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import config
from .config import BASE_DIR, LOCAL_ORIGIN_REGEX, settings
from .db import init_db
from .routers import activities, health, providers, routes, settings as settings_router
from .services.sample_data import seed_demo_data_if_empty

logger = logging.getLogger("garmin_analyzer")


def _detect_runtime_port() -> int:
    for i, arg in enumerate(sys.argv):
        if arg == "--port" and i + 1 < len(sys.argv):
            try:
                return int(sys.argv[i + 1])
            except ValueError:
                pass
        if arg.startswith("--port="):
            try:
                return int(arg.split("=", 1)[1])
            except ValueError:
                pass
    env_port = os.environ.get("BACKEND_PORT")
    if env_port and env_port.isdigit():
        return int(env_port)
    return settings.backend_port


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    if settings.seed_demo_data:
        seed_demo_data_if_empty(force=False)

    port = _detect_runtime_port()
    host = settings.backend_host
    frontend_port = os.environ.get("VITE_PORT")
    print(f"\n[{settings.app_name} Backend] Klar på: http://{host}:{port}", flush=True)
    print(f"[{settings.app_name} Backend] API-docs: http://{host}:{port}/docs", flush=True)
    if frontend_port:
        print(f"[{settings.app_name} Backend] Konfigurert frontend: http://localhost:{frontend_port}\n", flush=True)
    else:
        print("", flush=True)
    yield


app = FastAPI(
    title=f"{settings.app_name} – Garmin Personal API Dashboard",
    version="0.1.0",
    description="Open-source dashboard for Garmin Connect Personal API, Garmin Alpha GPS/dog tracks, 3D topographic analysis, and route planning.",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_origin_regex=LOCAL_ORIGIN_REGEX.pattern,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def csrf_origin_guard(request: Request, call_next):
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        origin = request.headers.get("origin")
        if origin is not None and not config.settings.is_allowed_origin(origin):
            return JSONResponse(
                {"detail": "Blocked mutating request from disallowed Origin."},
                status_code=403,
            )
    return await call_next(request)


app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.allowed_host_list)

app.include_router(health.router)
app.include_router(activities.router)
app.include_router(routes.router)
app.include_router(providers.router)
app.include_router(settings_router.router)


@app.get("/api/ping")
def ping() -> dict[str, str]:
    return {"status": "ok", "service": settings.app_name}


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> Response:
    return Response(status_code=204)


FRONTEND_DIST = BASE_DIR / "frontend" / "dist"
if (FRONTEND_DIST / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=str(FRONTEND_DIST / "assets")), name="assets")


@app.get("/", include_in_schema=False)
def serve_root():
    index_file = FRONTEND_DIST / "index.html"
    if index_file.is_file():
        return FileResponse(str(index_file))
    safe_app = escape(config.settings.app_name)
    safe_fe_url = escape(config.settings.frontend_url)
    return HTMLResponse(
        content=f"""
        <!doctype html>
        <html lang="nb">
          <head><meta charset="utf-8"><title>{safe_app} Backend</title></head>
          <body style="font-family:system-ui;background:#0a0f14;color:#e6edf3;padding:40px;">
            <h2>{safe_app} Backend</h2>
            <p>Frontend dev-server: <a style="color:#22c55e" href="{safe_fe_url}">{safe_fe_url}</a></p>
            <p>API-dokumentasjon: <a style="color:#38bdf8" href="/docs">/docs</a></p>
          </body>
        </html>
        """
    )
