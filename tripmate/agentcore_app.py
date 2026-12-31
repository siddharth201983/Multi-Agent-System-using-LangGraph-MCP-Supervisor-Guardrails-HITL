"""Plan B: TripMate inside an Amazon Bedrock AgentCore Runtime session.

The AgentCore HTTP contract: the container listens on 0.0.0.0:8080 and serves

    POST /invocations   the BFF Lambda calls InvokeAgentRuntime -> this
    GET  /ping          {"status": "Healthy" | "HealthyBusy"}

Each runtime session (= one TripMate run; the session ID is the run ID) gets
its own microVM. ``/invocations`` starts the graph as a background task and
returns at once, so the Lambda (30 s limit behind API Gateway) never waits for
the 30-60 second run. While that task runs, ``/ping`` says HealthyBusy, which
keeps the session alive; once the run pauses for approval it says Healthy,
and after 15 idle minutes AgentCore recycles the microVM. The approval then
starts a new microVM, which resumes from the checkpoint in AgentCore Memory.

``time_of_last_update`` is deliberately not sent: the docs warn that a value
that changes on every ping stops the idle timeout from ever firing.

Progress and results go to the DynamoDB runs table, where the BFF reads them.

Run with:  uvicorn --factory tripmate.agentcore_app:create_app --host 0.0.0.0 --port 8080
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from tripmate.logs import setup_logging
from tripmate.runs import InvalidRequest, Job
from tripmate.runtime import open_runtime
from tripmate.settings import Settings, get_settings

log = logging.getLogger("tripmate.agentcore")

SESSION_HEADER = "x-amzn-bedrock-agentcore-runtime-session-id"
MAX_PAYLOAD_BYTES = 64 * 1024


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    setup_logging(settings.log_format, settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with open_runtime(settings, with_graph=True) as runtime:
            app.state.runtime = runtime
            yield

    app = FastAPI(title="TripMate on AgentCore", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/ping")
    async def ping(request: Request) -> dict[str, str]:
        executor = request.app.state.runtime.executor
        return {"status": "HealthyBusy" if executor.busy else "Healthy"}

    @app.post("/invocations")
    async def invocations(request: Request) -> JSONResponse:
        body = await request.body()
        if len(body) > MAX_PAYLOAD_BYTES:
            return JSONResponse(status_code=413, content={"error": "payload too large"})
        try:
            payload: Any = json.loads(body or b"{}")
            job = Job.from_dict(payload if isinstance(payload, dict) else {})
        except (ValueError, InvalidRequest):
            return JSONResponse(status_code=400, content={"error": "invalid job"})
        session_id = request.headers.get(SESSION_HEADER, "")
        if session_id and session_id != job.run_id:
            # One session = one run. A mismatch means a caller bug, or a
            # caller trying to touch another run from this session.
            log.warning("session_run_mismatch", extra={"run_id": job.run_id})
            return JSONResponse(status_code=400, content={"error": "session id must equal run_id"})

        await request.app.state.runtime.executor.submit(job)
        log.info("job_accepted", extra={"run_id": job.run_id, "job": job.kind})
        return JSONResponse(status_code=200, content={"accepted": True, "run_id": job.run_id})

    return app
