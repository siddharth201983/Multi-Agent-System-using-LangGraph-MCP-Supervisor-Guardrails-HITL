"""TripMate's HTTP API and web UI (local runs and Plan A).

    POST /v1/runs                      start a plan          -> 202 {run_id}
    GET  /v1/runs/{run_id}             status, progress, result (owner only)
    POST /v1/runs/{run_id}/approval    approve or revise     -> 202
    GET  /health/live                  the process is up
    GET  /health/ready                 its dependencies answer
    GET  /config.json                  sign-in settings for the UI
    GET  /                             the UI (static files in ui/)

The request never waits for the graph: a run takes 30-60 seconds, so the API
records it, hands the job to an executor and returns 202 at once (the event
loop is never blocked). The UI polls the run and shows progress per step.

Run with:  uvicorn --factory tripmate.api:create_app
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from tripmate.auth import AuthError, CognitoVerifier, Principal, bearer_token, dev_principal
from tripmate.logs import setup_logging
from tripmate.runs import MAX_FEEDBACK_CHARS, MAX_MESSAGE_CHARS, Job, RunError, run_view
from tripmate.runtime import Runtime, open_runtime
from tripmate.settings import Settings, get_settings

log = logging.getLogger("tripmate.api")

UI_DIR = Path(__file__).resolve().parent.parent / "ui"
MAX_BODY_BYTES = 64 * 1024


class StartRunRequest(BaseModel):
    message: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)


class ApprovalRequest(BaseModel):
    approved: bool
    feedback: str = Field(default="", max_length=MAX_FEEDBACK_CHARS)


def content_security_policy(settings: Settings) -> str:
    """The browser's rule book: only our own scripts run, whatever the model writes.

    DOMPurify cleans the model's HTML first; this is the second layer if
    something slips through. No inline scripts, no third-party scripts, no
    remote images (tracking pixels), no framing.
    """
    connect = "'self'"
    if settings.auth_mode == "cognito" and settings.cognito_domain:
        connect += f" https://{settings.cognito_domain}"
    return (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        f"font-src 'self'; connect-src {connect}; frame-ancestors 'none'; base-uri 'none'; "
        "form-action 'self'; object-src 'none'"
    )


def _error(status: int, message: str, **extra: Any) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": message, **extra})


class BodySizeLimitMiddleware:
    """Caps the request body by counting the bytes actually received.

    A Content-Length check alone is not enough: a chunked request has no
    Content-Length and could stream an unlimited body. So the body is read
    here first, at most ``max_bytes`` of it (64 KB, cheap to hold), and the
    app gets it replayed. Over the limit, the app is never called.
    """

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") in ("GET", "HEAD", "OPTIONS"):
            await self.app(scope, receive, send)
            return
        declared = dict(scope.get("headers") or []).get(b"content-length")
        if declared is not None and (not declared.isdigit() or int(declared) > self.max_bytes):
            await _error(413, "Request body is too large.")(scope, receive, send)
            return

        body = bytearray()
        more_body = True
        while more_body:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body += message.get("body", b"")
            more_body = message.get("more_body", False)
            if len(body) > self.max_bytes:
                await _error(413, "Request body is too large.")(scope, receive, send)
                return

        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


def get_runtime(request: Request) -> Runtime:
    runtime: Runtime = request.app.state.runtime
    return runtime


# A plain function: FastAPI runs it in a worker thread, so the (cached,
# hourly) JWKS download never blocks the event loop.
def get_principal(request: Request) -> Principal:
    verifier: CognitoVerifier | None = request.app.state.verifier
    if verifier is None:
        return dev_principal(request.headers.get("x-dev-user"))
    return verifier.verify(bearer_token(request.headers.get("authorization")))


User = Annotated[Principal, Depends(get_principal)]
Rt = Annotated[Runtime, Depends(get_runtime)]


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    setup_logging(settings.log_format, settings.log_level)
    prod = settings.app_env == "prod"

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Plan A's API only records runs and queues jobs; the worker runs them.
        async with open_runtime(settings, with_graph=settings.executor == "inline") as runtime:
            app.state.runtime = runtime
            log.info("api_started", extra={"env": settings.app_env, "executor": settings.executor})
            yield

    app = FastAPI(
        title="TripMate AI",
        version="4.0.0",
        lifespan=lifespan,
        docs_url=None if prod else "/docs",
        redoc_url=None,
        openapi_url=None if prod else "/openapi.json",
    )

    app.state.verifier = (
        CognitoVerifier(issuer=settings.cognito_issuer, client_id=settings.cognito_client_id)
        if settings.auth_mode == "cognito"
        else None
    )
    csp = content_security_policy(settings)

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = csp
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        if request.url.path.startswith(("/v1/", "/health", "/config.json")):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(RunError)
    async def run_error(request: Request, exc: RunError) -> JSONResponse:
        return _error(exc.http_status, str(exc))

    @app.exception_handler(AuthError)
    async def auth_error(request: Request, exc: AuthError) -> JSONResponse:
        log.info("auth_rejected", extra={"reason": str(exc)})
        return _error(401, "Please sign in again.")

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        return _error(400, "Invalid request.")

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception) -> JSONResponse:
        reference = uuid.uuid4().hex[:8]
        log.error("request_failed", exc_info=exc, extra={"reference": reference, "path": request.url.path})
        return _error(500, f"Something went wrong. Reference: {reference}", reference=reference)

    async def submit(rt: Runtime, job: Job) -> None:
        if rt.executor is None:
            raise RuntimeError("this process has no executor (EXECUTOR must be inline or sqs)")
        try:
            await rt.executor.submit(job)
        except Exception:
            await rt.service.mark_failed(job.run_id, "The plan couldn't be queued. Please try again.")
            raise

    @app.post("/v1/runs", status_code=202)
    async def start_run(body: StartRunRequest, user: User, rt: Rt) -> dict[str, Any]:
        run = await rt.service.create(user.sub, body.message)
        await submit(rt, Job(kind="start", run_id=run.run_id, owner=user.sub, message=body.message.strip()))
        return run_view(run)

    @app.get("/v1/runs/{run_id}")
    async def get_run(run_id: str, user: User, rt: Rt) -> dict[str, Any]:
        return run_view(await rt.service.get(user.sub, run_id))

    @app.post("/v1/runs/{run_id}/approval", status_code=202)
    async def approve_run(run_id: str, body: ApprovalRequest, user: User, rt: Rt) -> dict[str, Any]:
        run = await rt.service.request_approval(user.sub, run_id, body.approved, body.feedback)
        await submit(
            rt,
            Job(kind="resume", run_id=run_id, owner=user.sub, approved=body.approved, feedback=body.feedback.strip()),
        )
        return run_view(run)

    @app.get("/health/live")
    async def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    async def ready(rt: Rt) -> JSONResponse:
        checks: dict[str, Any] = {}
        healthy = True
        try:
            await rt.store.ping()
            checks["run_store"] = "ok"
        except Exception as exc:
            checks["run_store"] = f"down ({type(exc).__name__})"
            healthy = False
        if rt.tools is not None:
            # Third-party APIs being down degrades answers but is not "not ready".
            checks["tools"] = await rt.tools.health()
        checks["executor"] = settings.executor
        return JSONResponse(
            status_code=200 if healthy else 503, content={"status": "ok" if healthy else "degraded", "checks": checks}
        )

    @app.get("/health")
    async def health() -> dict[str, str]:  # kept for old probes; same as /health/live
        return {"status": "ok"}

    @app.get("/config.json")
    async def ui_config() -> dict[str, str]:
        return {
            "authMode": settings.auth_mode,
            "cognitoDomain": settings.cognito_domain,
            "clientId": settings.cognito_client_id,
            "apiBase": "",
        }

    # Outermost, so the cap applies before anything reads the body.
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=MAX_BODY_BYTES)

    # Last, so /v1, /health and /config.json win over the static files.
    app.mount("/", StaticFiles(directory=UI_DIR, html=True), name="ui")
    return app
