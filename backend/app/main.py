from __future__ import annotations

import asyncio
import logging
import math
import os
import sys
from contextlib import asynccontextmanager
from html import escape
from typing import Any
from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import config
from .config import BASE_DIR, settings
from .db import init_db
from .errors import error_payload
from .routers import activities, health, providers, routes, settings as settings_router
from .services.auto_sync import auto_sync_loop, log_invalid_auto_sync_env_config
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
    log_invalid_auto_sync_env_config()

    port = _detect_runtime_port()
    host = settings.backend_host
    frontend_port = os.environ.get("VITE_PORT")
    print(f"\n[{settings.app_name} Backend] Ready at: http://{host}:{port}", flush=True)
    if config.settings.enable_api_docs:
        print(f"[{settings.app_name} Backend] API docs: http://{host}:{port}/docs", flush=True)
    if frontend_port:
        print(f"[{settings.app_name} Backend] Configured frontend: http://localhost:{frontend_port}\n", flush=True)
    else:
        print("", flush=True)
    sync_task = asyncio.create_task(auto_sync_loop())
    try:
        yield
    finally:
        sync_task.cancel()
        try:
            await sync_task
        except asyncio.CancelledError:
            pass


app = FastAPI(
    title=f"{settings.app_name} – Health & GPS Dashboard",
    version="0.1.0",
    description="Open-source dashboard for Garmin Connect Personal API, Garmin Alpha GPS/dog tracks, 3D topographic analysis, and route planning.",
    docs_url="/docs" if settings.enable_api_docs else None,
    redoc_url="/redoc" if settings.enable_api_docs else None,
    openapi_url="/openapi.json" if settings.enable_api_docs else None,
    lifespan=lifespan,
)


def _sanitize_json_errors(obj: Any) -> Any:
    if isinstance(obj, float) and not math.isfinite(obj):
        return str(obj)
    if isinstance(obj, dict):
        return {k: _sanitize_json_errors(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json_errors(v) for v in obj]
    return obj


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
    """Ensure validation errors containing NaN/Infinity still serialize cleanly as HTTP 422."""
    return JSONResponse(
        status_code=422,
        content={"detail": jsonable_encoder(_sanitize_json_errors(exc.errors()))},
    )


_SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("X-Frame-Options", "DENY"),
    ("Content-Security-Policy", "frame-ancestors 'none'"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
)


class SecurityHeadersMiddleware:
    """Outermost ASGI middleware that guarantees baseline security headers on every HTTP response,
    including TrustedHostMiddleware 400s and unhandled 500 error responses."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        response_started = False

        async def send_with_headers(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
                headers = MutableHeaders(scope=message)
                for header_name, header_val in _SECURITY_HEADERS:
                    headers.setdefault(header_name, header_val)
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        except Exception:
            if not response_started:
                fallback = PlainTextResponse("Internal Server Error", status_code=500)
                await fallback(scope, receive, send_with_headers)
            raise


@app.middleware("http")
async def dynamic_cors_and_security_middleware(request: Request, call_next):
    origin = request.headers.get("origin")
    origin_allowed = bool(origin and config.settings.is_allowed_origin(origin))

    # 1. Handle CORS preflight dynamically against explicit CORS_ORIGINS + active .frontend_port
    if request.method == "OPTIONS" and origin is not None and request.headers.get("access-control-request-method"):
        if not origin_allowed:
            return Response(status_code=403)
        req_headers = request.headers.get("access-control-request-headers", "*")
        return Response(
            status_code=204,
            headers={
                "Access-Control-Allow-Origin": origin,
                "Access-Control-Allow-Credentials": "true",
                "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": req_headers,
                "Access-Control-Expose-Headers": "X-Total-Count",
                "Vary": "Origin",
            },
        )

    # 2. Block mutating requests from disallowed Origins (CSRF protection)
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        if origin is not None and not origin_allowed:
            return JSONResponse(
                error_payload(
                    "DISALLOWED_ORIGIN",
                    "Blocked mutating request from disallowed Origin.",
                ),
                status_code=403,
            )

        # 3. Early Content-Length guard before buffering large bodies to disk
        content_len_raw = request.headers.get("content-length")
        if content_len_raw and content_len_raw.isdigit():
            max_upload_mb = config.settings.max_upload_mb
            # Allow 1 MB multipart framing overhead on top of MAX_UPLOAD_MB
            hard_limit = (max(1, max_upload_mb) + 1) * 1024 * 1024
            if int(content_len_raw) > hard_limit:
                return JSONResponse(
                    error_payload(
                        "FILE_TOO_LARGE",
                        f"File exceeds maximum allowed size ({max_upload_mb} MB).",
                        max_mb=max_upload_mb,
                    ),
                    status_code=413,
                )

    response = await call_next(request)
    if origin_allowed and origin is not None:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
        response.headers["Access-Control-Expose-Headers"] = "X-Total-Count"
        existing_vary = response.headers.get("Vary")
        if existing_vary:
            if "origin" not in existing_vary.lower():
                response.headers["Vary"] = f"{existing_vary}, Origin"
        else:
            response.headers["Vary"] = "Origin"
    return response


app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.allowed_host_list)
app.add_middleware(SecurityHeadersMiddleware)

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
    docs_line = (
        '<p>API documentation: <a style="color:#38bdf8" href="/docs">/docs</a></p>'
        if config.settings.enable_api_docs
        else ""
    )
    return HTMLResponse(
        content=f"""
        <!doctype html>
        <html lang="en">
          <head><meta charset="utf-8"><title>{safe_app} Backend</title></head>
          <body style="font-family:system-ui;background:#0a0f14;color:#e6edf3;padding:40px;">
            <h2>{safe_app} Backend</h2>
            <p>Frontend dev server: <a style="color:#22c55e" href="{safe_fe_url}">{safe_fe_url}</a></p>
            {docs_line}
          </body>
        </html>
        """
    )
