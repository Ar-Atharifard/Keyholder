import asyncio
import hashlib
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import select
from starlette.exceptions import HTTPException

from keyholder import shop
from keyholder.api import admin, billing, checkout, operations, public, storage
from keyholder.api import shop as shop_api
from keyholder.backends.registry import backend_configs, build_backends
from keyholder.config import Settings
from keyholder.db import make_database
from keyholder.models import Backend
from keyholder.rate_limit import MemoryRateLimiter

logger = logging.getLogger("keyholder")
logger.setLevel(logging.INFO)
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()  # type: ignore[call-arg]  # Loaded from environment.
    # HTTP libraries may log URLs at INFO; keep adapter diagnostics secret-safe.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    for library in ("boto3", "botocore", "s3transfer"):
        logging.getLogger(library).setLevel(logging.WARNING)
    engine, sessions = make_database(
        settings.database_url, busy_timeout=settings.sqlite_busy_timeout
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        try:
            configured = {c.id: c for c in backend_configs(settings)}
            with sessions() as db:
                for row in db.scalars(select(Backend)):
                    spec = configured.get(row.id)
                    if spec and (
                        row.provider != spec.provider or row.config_ref != spec.config_ref
                    ):
                        raise RuntimeError("Registered backend identity differs from configuration")
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(
                    settings.upstream_timeout, connect=settings.upstream_connect_timeout
                ),
                limits=httpx.Limits(
                    max_connections=settings.upstream_max_connections,
                    max_keepalive_connections=settings.upstream_max_keepalive_connections,
                    keepalive_expiry=settings.upstream_keepalive_expiry,
                ),
                follow_redirects=False,
                trust_env=False,
            ) as client:
                app.state.backends = build_backends(settings, client)
                retry_task = (
                    asyncio.create_task(shop.retry_deliveries(app))
                    if settings.checkout_key.get_secret_value()
                    else None
                )
                try:
                    yield
                finally:
                    if retry_task:
                        retry_task.cancel()
                        with suppress(asyncio.CancelledError):
                            await retry_task
        finally:
            engine.dispose()

    app = FastAPI(
        title="Keyholder", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.settings = settings
    app.state.engine = engine
    app.state.sessions = sessions
    from keyholder.object_storage import ObjectStorage

    app.state.receipt_store = ObjectStorage(settings) if settings.receipt_s3_bucket else None
    app.state.limiter = MemoryRateLimiter(
        settings.rate_limit_per_minute, max_keys=settings.rate_limit_max_keys
    )
    app.include_router(public.router)
    app.include_router(admin.router)
    app.include_router(operations.router)
    app.include_router(billing.router)
    app.include_router(storage.router)
    app.include_router(checkout.router)
    app.include_router(shop_api.router)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> Response:
        # Pydantic errors contain input values: never echo credentials or public tokens.
        return JSONResponse({"detail": "Invalid request"}, status_code=422)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> Response:
        return JSONResponse(
            {"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers
        )

    @app.middleware("http")
    async def safe_requests(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        start = time.monotonic()
        path = request.url.path
        peer = request.client.host if request.client else "unknown"
        if path.startswith("/s/"):
            # Hash even malformed/Unicode tokens safely; never retain or log the raw token.
            digest = hashlib.sha256(path.removeprefix("/s/").encode("utf-8")).hexdigest()
            bucket = "subscription:" + digest
        elif path == "/admin" or path.startswith("/admin/"):
            bucket = "admin:" + peer
        elif path.startswith("/checkout/shop/"):
            bucket = None  # The private shop applies its limit after authenticating the bot.
        elif path.startswith("/checkout/"):
            bucket = "checkout:" + peer
        else:
            bucket = "public:" + peer
        if bucket is not None and not app.state.limiter.allow(bucket):
            response: Response = JSONResponse(
                {"detail": "Rate limit exceeded"}, status_code=429, headers={"Retry-After": "60"}
            )
        else:
            try:
                response = await call_next(request)
            except Exception:
                # Never log exception objects: HTTP libraries may embed secret URLs.
                response = JSONResponse({"detail": "Internal server error"}, status_code=500)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        route = request.scope.get("route")
        logger.info(
            json.dumps(
                {
                    "event": "http_request",
                    "method": request.method,
                    "route": getattr(route, "path", "unmatched"),
                    "status": response.status_code,
                    "duration_ms": round((time.monotonic() - start) * 1000),
                }
            )
        )
        return response

    return app
