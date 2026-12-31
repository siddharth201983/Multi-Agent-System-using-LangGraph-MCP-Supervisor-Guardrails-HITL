"""Plan B BFF ("backend for frontend"): API Gateway HTTP API -> this Lambda.

API Gateway's JWT authorizer has already verified the Cognito access token
(issuer, signature, expiry, audience/client) before this code runs; the
user's ``sub`` arrives in the request context. This Lambda then does what the
Plan A API does, minus the graph:

    POST /v1/runs                    quota + record the run (DynamoDB), then
                                     InvokeAgentRuntime (session id = run id)
    GET  /v1/runs/{run_id}           read it back, owner only
    POST /v1/runs/{run_id}/approval  compare-and-set, then InvokeAgentRuntime

It ships with only ``tripmate/runs.py``, ``tripmate/logs.py`` and this file,
and uses nothing beyond the standard library and the boto3 that the Lambda
Python runtime already includes.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import os
import uuid
from typing import Any

from tripmate.logs import setup_logging
from tripmate.runs import (
    MAX_FEEDBACK_CHARS,
    MAX_MESSAGE_CHARS,
    DynamoRunStore,
    Job,
    RunError,
    RunService,
    run_view,
)

log = logging.getLogger("tripmate.bff")
setup_logging(os.environ.get("LOG_FORMAT", "json"), os.environ.get("LOG_LEVEL", "INFO"))

_service: RunService | None = None
_agentcore: Any = None


def get_service() -> RunService:
    global _service
    if _service is None:
        region = os.environ.get("AWS_REGION", "us-east-1")
        _service = RunService(
            DynamoRunStore(os.environ["RUNS_TABLE"], region),
            quota_runs_per_day=int(os.environ.get("QUOTA_RUNS_PER_DAY", "20")),
            quota_active_runs=int(os.environ.get("QUOTA_ACTIVE_RUNS", "2")),
        )
    return _service


def get_agentcore() -> Any:
    global _agentcore
    if _agentcore is None:
        import boto3
        from botocore.config import Config

        if "bedrock-agentcore" not in boto3.session.Session().get_available_services():
            # The runtime's bundled boto3 is too old. Fix: bundle boto3 in the
            # zip (deploy/agentcore/RUNBOOK.md, "If the BFF can't find AgentCore").
            log.error("boto3_without_agentcore", extra={"boto3": boto3.__version__})

        _agentcore = boto3.client(
            "bedrock-agentcore",
            region_name=os.environ.get("AWS_REGION", "us-east-1"),
            # The agent answers at once (the run continues in the background),
            # but a cold microVM can take a few seconds; API Gateway gives 30 s.
            config=Config(connect_timeout=5, read_timeout=25, retries={"mode": "standard", "max_attempts": 3}),
        )
    return _agentcore


def _response(status: int, body: dict[str, Any]) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json", "Cache-Control": "no-store"},
        "body": json.dumps(body),
    }


def _body(event: dict[str, Any]) -> dict[str, Any]:
    raw = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8")
    if len(raw) > 64 * 1024:
        raise ValueError("body too large")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("body must be a JSON object")
    return data


def _from_cloudfront(event: dict[str, Any]) -> bool:
    """CloudFront adds a secret header; requests that skip it (straight to the
    execute-api URL, around the WAF) are refused. Unset locally."""
    expected = os.environ.get("ORIGIN_VERIFY_SECRET", "")
    if not expected:
        return True
    received = (event.get("headers") or {}).get("x-origin-verify", "")
    return hmac.compare_digest(received.encode(), expected.encode())


def _owner(event: dict[str, Any]) -> str:
    claims = event.get("requestContext", {}).get("authorizer", {}).get("jwt", {}).get("claims", {})
    # The authorizer checked the signature; this rejects an ID token used as
    # an access token (both are valid JWTs from the same pool).
    if claims.get("token_use") != "access" or not claims.get("sub"):
        raise PermissionError("not an access token")
    return str(claims["sub"])


async def _invoke(job: Job) -> None:
    def call() -> None:
        response = get_agentcore().invoke_agent_runtime(
            agentRuntimeArn=os.environ["AGENT_RUNTIME_ARN"],
            qualifier=os.environ.get("AGENT_ENDPOINT", "prod"),  # a pinned endpoint, never DEFAULT
            runtimeSessionId=job.run_id,
            contentType="application/json",
            accept="application/json",
            payload=job.to_json().encode("utf-8"),
        )
        body = response.get("response")
        if body is not None and hasattr(body, "read"):
            body.read()

    try:
        await asyncio.to_thread(call)
    except Exception:
        await get_service().mark_failed(job.run_id, "The plan couldn't be started. Please try again.")
        raise


async def handle(event: dict[str, Any]) -> dict[str, Any]:
    route = event.get("routeKey", "")
    if not _from_cloudfront(event):
        return _response(403, {"error": "Forbidden."})
    try:
        owner = _owner(event)
    except PermissionError:
        return _response(401, {"error": "Please sign in again."})
    service = get_service()
    try:
        if route == "POST /v1/runs":
            message = _body(event).get("message")
            if not isinstance(message, str) or not message.strip() or len(message) > MAX_MESSAGE_CHARS:
                return _response(400, {"error": "Invalid request."})
            run = await service.create(owner, message)
            await _invoke(Job(kind="start", run_id=run.run_id, owner=owner, message=message.strip()))
            return _response(202, run_view(run))

        run_id = (event.get("pathParameters") or {}).get("run_id", "")
        if route == "GET /v1/runs/{run_id}":
            return _response(200, run_view(await service.get(owner, run_id)))

        if route == "POST /v1/runs/{run_id}/approval":
            body = _body(event)
            approved, feedback = body.get("approved"), body.get("feedback", "")
            if not isinstance(approved, bool) or not isinstance(feedback, str) or len(feedback) > MAX_FEEDBACK_CHARS:
                return _response(400, {"error": "Invalid request."})
            run = await service.request_approval(owner, run_id, approved, feedback)
            await _invoke(Job(kind="resume", run_id=run_id, owner=owner, approved=approved, feedback=feedback.strip()))
            return _response(202, run_view(run))

        return _response(404, {"error": "Not found."})
    except RunError as exc:
        return _response(exc.http_status, {"error": str(exc)})
    except ValueError:
        return _response(400, {"error": "Invalid request."})
    except Exception as exc:
        reference = uuid.uuid4().hex[:8]
        log.error("bff_failed", exc_info=exc, extra={"reference": reference, "route": route})
        return _response(500, {"error": f"Something went wrong. Reference: {reference}"})


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    return asyncio.run(handle(event))
