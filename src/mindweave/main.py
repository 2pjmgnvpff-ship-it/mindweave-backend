"""MindWeave (心络) FastAPI Application Factory & Unified Composition Root."""

from __future__ import annotations

import logging
import mimetypes
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import structlog
from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import Field
from sqlalchemy import text
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mindweave.core.config import Settings, get_settings
from mindweave.core.dependencies import AppContainer, get_container
from mindweave.core.dto import CamelModel
from mindweave.core.errors import AppError, problem_response, register_exception_handlers
from mindweave.core.ids import new_id
from mindweave.core.logging import configure_logging, get_logger
from mindweave.modules.bootstrap.api.router import router as bootstrap_router
from mindweave.modules.capture.api.router import router as capture_router
from mindweave.modules.companion.api.router import router as companion_router
from mindweave.modules.data_rights.api.router import router as data_rights_router
from mindweave.modules.identity.api.router import router as identity_router
from mindweave.modules.memory.api.router import router as memory_router
from mindweave.modules.people.api.router import router as people_router
from mindweave.modules.preferences.api.router import router as preferences_router
from mindweave.modules.reminders.api.router import router as reminders_router
from mindweave.modules.safety.api.router import router as safety_router
from mindweave.modules.telemetry.api.router import router as telemetry_router
from mindweave.shared.aigc_provenance import build_aigc_http_headers
from mindweave.wiring import wire_container_services

logger = get_logger(__name__)

mimetypes.add_type("text/javascript", ".mjs")
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("image/webp", ".webp")

_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_AI_DISCLOSURE_PATH_RE = re.compile(
    r"(?:/chat(?:/|$)|/companion/|/voice/ingest|/captures(?:/|$)|"
    r"/dispute-ledger(?:/|$)|/ai/|/me/ai-consent(?:/|$)|/me/exports/.+/download$)"
)
_SENSITIVE_QUERY_PARAM_RE = re.compile(
    r"([?&](?:token|sig|signature|access_token|refresh_token|reauth_token|export_token|"
    r"api_key|secret|code|otp|uid)=)([^&\s\"']+)",
    re.IGNORECASE,
)

_SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    ("Permissions-Policy", "microphone=(self), camera=(), geolocation=(), payment=(), usb=()"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
)
_DEFAULT_CSP = (
    "default-src 'self'; script-src 'self'; script-src-attr 'none'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' blob: data:; media-src 'self' blob: data:; font-src 'self' data:; "
    "connect-src 'self'; worker-src 'self'; manifest-src 'self'; object-src 'none'; "
    "base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
)
_CSP_EXEMPT_PREFIXES: tuple[str, ...] = ("/docs", "/redoc", "/workbench")
_STATIC_CACHE_CONTROL: dict[str, str] = {
    "assets": "public, max-age=86400",
    "styles": "public, max-age=300, must-revalidate",
    "scripts": "public, max-age=300, must-revalidate",
}


class _SseSafeGZipMiddleware(GZipMiddleware):
    """GZipMiddleware that bypasses SSE `text/event-stream` responses so streaming never buffers."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            req_headers = Headers(scope=scope)
            accept = req_headers.get("accept", "").lower()
            path = str(scope.get("path", ""))
            method = str(scope.get("method", "GET")).upper()
            query_str = bytes(scope.get("query_string") or b"").decode("latin-1").lower()
            is_sse_chat_messages = (
                method == "POST"
                and path.endswith("/chat/messages")
                and "stream=false" not in query_str
                and "application/json" not in accept
            )
            if (
                "text/event-stream" in accept
                or path.endswith("/chat/stream")
                or path.endswith("/events")
                or is_sse_chat_messages
            ):
                await self.app(scope, receive, send)
                return
        await super().__call__(scope, receive, send)


class _CachedStaticFiles(StaticFiles):
    """StaticFiles mount emitting explicit Cache-Control headers on successful static responses."""

    def __init__(self, *, directory: str, cache_control: str) -> None:
        super().__init__(directory=directory)
        self._cache_control = cache_control

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        if response.status_code in (200, 304):
            response.headers.setdefault("Cache-Control", self._cache_control)
        return response


_ALL_MODULE_ROUTERS = (
    identity_router,
    preferences_router,
    bootstrap_router,
    people_router,
    capture_router,
    memory_router,
    companion_router,
    reminders_router,
    safety_router,
    data_rights_router,
    telemetry_router,
)


def redact_sensitive_query_params(value: str) -> str:
    """Redact export tokens, signed media signatures, and sensitive query params from log lines (MW-006)."""
    return _SENSITIVE_QUERY_PARAM_RE.sub(r"\1[REDACTED]", value)


class AccessLogQueryRedactionFilter(logging.Filter):
    """Logging filter for `uvicorn.access` preserving AccessFormatter's 5-tuple args while redacting secrets."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_sensitive_query_params(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(
                redact_sensitive_query_params(arg) if isinstance(arg, str) else arg
                for arg in record.args
            )
        elif isinstance(record.args, dict):
            record.args = {
                k: (redact_sensitive_query_params(v) if isinstance(v, str) else v)
                for k, v in record.args.items()
            }
        return True


def install_access_log_redaction_filter() -> None:
    """Attach `AccessLogQueryRedactionFilter` idempotently to `uvicorn.access` logger and handlers."""
    access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, AccessLogQueryRedactionFilter) for f in access_logger.filters):
        access_logger.addFilter(AccessLogQueryRedactionFilter())
    for handler in access_logger.handlers:
        if not any(isinstance(f, AccessLogQueryRedactionFilter) for f in handler.filters):
            handler.addFilter(AccessLogQueryRedactionFilter())


class HealthStatusResponse(CamelModel):
    status: str = Field(default="ok")
    service: str = Field(default="mindweave-backend")
    version: str = Field(default="0.1.0")


class ReadinessStatusResponse(CamelModel):
    status: str = Field(default="ready")
    database: str = Field(default="ok")


def _resolve_request_id(raw_header: str | None) -> str:
    if raw_header:
        candidate = raw_header.strip()
        if _SAFE_REQUEST_ID_RE.match(candidate):
            return candidate
    return str(new_id())


def _apply_security_headers_to_raw_headers(
    raw_headers: list[tuple[bytes, bytes]],
    *,
    path: str,
    req_id: str = "",
    status_code: int = 200,
    is_https: bool = False,
) -> list[tuple[bytes, bytes]]:
    existing = {k.lower() for k, _ in raw_headers}
    updated = list(raw_headers)
    for header_name, header_value in _SECURITY_HEADERS:
        if header_name.lower().encode("latin-1") not in existing:
            updated.append((header_name.encode("latin-1"), header_value.encode("latin-1")))
    if is_https and b"strict-transport-security" not in existing:
        updated.append((b"Strict-Transport-Security", b"max-age=31536000; includeSubDomains"))
        existing.add(b"strict-transport-security")
    if (
        path.startswith("/v1/") or path.startswith("/api/v1/")
    ) and b"cache-control" not in existing:
        updated.append((b"Cache-Control", b"no-store"))
        existing.add(b"cache-control")
    if b"content-security-policy" not in existing and not any(
        path == prefix or path.startswith(f"{prefix}/") for prefix in _CSP_EXEMPT_PREFIXES
    ):
        updated.append((b"content-security-policy", _DEFAULT_CSP.encode("latin-1")))
    if 200 <= status_code < 300 and _AI_DISCLOSURE_PATH_RE.search(path):
        for hdr_k, hdr_v in build_aigc_http_headers(
            content_id=req_id or "mw-turn",
            model_id="mindweave-cupid",
        ).items():
            key_bytes = hdr_k.lower().encode("latin-1")
            if key_bytes not in existing:
                updated.append((hdr_k.encode("latin-1"), hdr_v.encode("latin-1")))
                existing.add(key_bytes)
    return updated


class _RequestContextAndAccessLogMiddleware:
    """Pure ASGI middleware for X-Request-Id, security headers, and zero-PII access logging.

    Avoids Starlette `BaseHTTPMiddleware` (which spawns an inner `anyio` task group and
    0-buffer memory stream that interferes with SSE `StreamingResponse` and cancels in-flight
    `asyncpg` cleanup on client disconnect).
    """

    def __init__(self, app: ASGIApp, *, is_deployed: bool = False) -> None:
        self.app = app
        self._is_deployed = is_deployed

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        req_headers = Headers(scope=scope)
        req_id = _resolve_request_id(req_headers.get("x-request-id"))
        state = scope.setdefault("state", {})
        state["request_id"] = req_id
        method = str(scope.get("method", "GET"))
        path = str(scope.get("path", "/"))
        forwarded_proto = req_headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        is_https = (
            self._is_deployed
            or str(scope.get("scheme", "")).lower() == "https"
            or forwarded_proto == "https"
        )

        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(request_id=req_id)
        started = time.perf_counter()
        response_started = False
        req_id_bytes = req_id.encode("latin-1")

        async def send_with_headers(message: Message) -> None:
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
                status_code = int(message.get("status", 200))
                raw_hdrs = list(message.get("headers") or [])
                filtered_hdrs = [(k, v) for (k, v) in raw_hdrs if k.lower() != b"x-request-id"]
                filtered_hdrs.append((b"x-request-id", req_id_bytes))
                filtered_hdrs = _apply_security_headers_to_raw_headers(
                    filtered_hdrs,
                    path=path,
                    req_id=req_id,
                    status_code=status_code,
                    is_https=is_https,
                )
                message = {**message, "headers": filtered_hdrs}
                elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
                logger.info(
                    "http.access",
                    method=method,
                    path=path,
                    status_code=status_code,
                    latency_ms=elapsed_ms,
                )
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        except AppError as exc:
            if response_started:
                raise
            err_resp = problem_response(
                status_code=exc.status_code,
                error_code=exc.error_code,
                title=exc.title,
                detail=exc.detail,
                instance=path,
                request_id=req_id,
                extensions=exc.extensions,
            )
            await err_resp(scope, receive, send_with_headers)
        except Exception as exc:
            if response_started:
                logger.error(
                    "http.stream_unhandled_exception",
                    method=method,
                    path=path,
                    error_type=type(exc).__name__,
                )
                raise
            logger.error(
                "http.unhandled_exception",
                method=method,
                path=path,
                error_type=type(exc).__name__,
            )
            err_resp = problem_response(
                status_code=500,
                error_code="internal_error",
                title="Internal Server Error",
                detail="An unexpected internal error occurred.",
                instance=path,
                request_id=req_id,
            )
            await err_resp(scope, receive, send_with_headers)
        finally:
            structlog.contextvars.clear_contextvars()


def create_app(
    *,
    settings: Settings | None = None,
    container: AppContainer | None = None,
) -> FastAPI:
    """Construct and wire the complete MindWeave FastAPI application."""
    resolved_settings = (
        container.settings if container is not None else (settings or get_settings())
    )
    configure_logging(
        json_logs=resolved_settings.environment not in ("dev", "test"),
        level=logging.DEBUG if resolved_settings.debug else logging.INFO,
    )
    install_access_log_redaction_filter()

    owns_container = container is None
    app_container = container or AppContainer.build(resolved_settings)
    wire_container_services(app_container)

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI) -> AsyncIterator[None]:
        import asyncio

        install_access_log_redaction_filter()
        app_instance.state.container = app_container
        wire_container_services(app_container)
        worker_task: asyncio.Task[None] | None = None
        worker_stop_event: asyncio.Event | None = None
        app_instance.state.embedded_worker_task = None
        if resolved_settings.embed_worker_in_api:
            from mindweave.workers.__main__ import build_default_worker_runner

            embedded_runner = build_default_worker_runner(app_container)
            worker_stop_event = asyncio.Event()
            worker_task = asyncio.create_task(
                embedded_runner.run_forever(
                    poll_interval=1.0,
                    max_idle_poll_interval=15.0,
                    stop_event=worker_stop_event,
                    install_signal_handlers=False,
                ),
                name="mindweave-embedded-worker",
            )
            app_instance.state.embedded_worker_task = worker_task
        logger.info(
            "app.startup",
            service=resolved_settings.service_name,
            environment=resolved_settings.environment,
            ai_primary_provider=resolved_settings.ai_primary_provider,
            embed_worker_in_api=resolved_settings.embed_worker_in_api,
        )
        try:
            yield
        finally:
            if worker_stop_event is not None:
                worker_stop_event.set()
            if worker_task is not None:
                try:
                    await asyncio.wait_for(worker_task, timeout=10.0)
                except TimeoutError:
                    worker_task.cancel()
                    try:
                        await worker_task
                    except asyncio.CancelledError:
                        pass
                except asyncio.CancelledError:
                    pass
                app_instance.state.embedded_worker_task = None
            if owns_container:
                aclose_storage = getattr(app_container.storage, "aclose", None)
                if callable(aclose_storage):
                    await aclose_storage()
                await app_container.db.dispose()
            logger.info("app.shutdown", service=resolved_settings.service_name)

    app = FastAPI(
        title="MindWeave (心络) Backend API",
        description=(
            "Privacy-first relationship memory, multimodal capture, and Cupid companion API. "
            "Enforces PostgreSQL RLS, per-user AES-256-GCM envelope encryption, GatePolicy, "
            "and independent L1+L2 safety guardrails."
        ),
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.container = app_container

    cors_has_wildcard = any(origin.strip() == "*" for origin in resolved_settings.cors_origins)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_settings.cors_origins,
        allow_credentials=bool(resolved_settings.cors_allow_credentials and not cors_has_wildcard),
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=[
            "X-Request-Id",
            "ETag",
            "X-MindWeave-AIGC-Label",
            "AI-Disclosure",
            "Content-Usage",
        ],
    )

    app.add_middleware(
        _RequestContextAndAccessLogMiddleware,
        is_deployed=(resolved_settings.environment in ("staging", "prod", "prod_cn")),
    )
    app.add_middleware(_SseSafeGZipMiddleware, minimum_size=500)

    register_exception_handlers(app)

    @app.get("/healthz", response_model=HealthStatusResponse, tags=["ops"])
    async def healthz() -> HealthStatusResponse:
        return HealthStatusResponse(
            status="ok",
            service=resolved_settings.service_name,
            version="0.1.0",
        )

    @app.get("/readyz", response_model=ReadinessStatusResponse, tags=["ops"])
    async def readyz(request: Request) -> ReadinessStatusResponse | JSONResponse:
        active_container = get_container(request)
        try:
            async with active_container.db.system_session() as sys_sess:
                probe = await sys_sess.scalar(text("SELECT 1"))
            if probe != 1:
                raise RuntimeError("Unexpected database probe result")
        except Exception as exc:
            logger.error("ops.readyz_failed", error_type=type(exc).__name__)
            req_id = getattr(request.state, "request_id", None)
            return problem_response(
                status_code=503,
                error_code="database_unavailable",
                title="Service Unavailable",
                detail="Database readiness probe failed.",
                instance=str(request.url.path),
                request_id=req_id,
            )
        embedded_task = getattr(request.app.state, "embedded_worker_task", None)
        if embedded_task is not None and embedded_task.done():
            logger.error("ops.readyz_worker_dead")
            req_id = getattr(request.state, "request_id", None)
            return problem_response(
                status_code=503,
                error_code="worker_unavailable",
                title="Service Unavailable",
                detail="Embedded background worker is not running.",
                instance=str(request.url.path),
                request_id=req_id,
            )
        return ReadinessStatusResponse(status="ready", database="ok")

    webapp_dir = Path(__file__).resolve().parent / "webapp"
    if webapp_dir.is_dir():
        for subdir_name in ("assets", "styles", "scripts"):
            subdir = webapp_dir / subdir_name
            if subdir.is_dir():
                app.mount(
                    f"/{subdir_name}",
                    _CachedStaticFiles(
                        directory=str(subdir),
                        cache_control=_STATIC_CACHE_CONTROL[subdir_name],
                    ),
                    name=f"webapp-{subdir_name}",
                )

        webapp_index_path = webapp_dir / "index.html"
        webapp_favicon_path = webapp_dir / "favicon.ico"

        if webapp_favicon_path.is_file():
            from fastapi.responses import FileResponse

            @app.api_route(
                "/favicon.ico",
                methods=["GET", "HEAD"],
                include_in_schema=False,
            )
            async def production_webapp_favicon() -> FileResponse:
                return FileResponse(
                    path=str(webapp_favicon_path),
                    media_type="image/x-icon",
                    headers={"Cache-Control": "public, max-age=86400"},
                )

        @app.api_route(
            "/", methods=["GET", "HEAD"], response_class=HTMLResponse, include_in_schema=False
        )
        async def production_webapp_root() -> HTMLResponse:
            return HTMLResponse(
                content=webapp_index_path.read_text(encoding="utf-8"),
                headers={"Cache-Control": "no-cache"},
            )

    if resolved_settings.environment in ("dev", "test"):
        workbench_path = Path(__file__).resolve().parent / "tools" / "workbench.html"

        @app.get("/workbench", response_class=HTMLResponse, include_in_schema=False)
        async def dev_workbench() -> HTMLResponse:
            return HTMLResponse(content=workbench_path.read_text(encoding="utf-8"))

    canonical_prefix = resolved_settings.api_prefix.rstrip("/") or "/v1"
    for module_router in _ALL_MODULE_ROUTERS:
        app.include_router(module_router, prefix=canonical_prefix)
        # V10 frontend compatibility alias (`/api/v1/...`), omitted from canonical OpenAPI snapshot
        if canonical_prefix != "/api/v1":
            app.include_router(module_router, prefix="/api/v1", include_in_schema=False)

    return app


app = create_app()
