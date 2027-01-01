"""Running the graph in the background: the "token system".

The HTTP request never waits for the 30-60 second run. The API records the
run, hands a ``Job`` to an executor and answers 202 with the run ID at once.
The client polls ``GET /v1/runs/{id}``, which shows progress after every node.

Executors:

* ``InlineExecutor``  an asyncio task in the same process (local runs, and the
                      AgentCore runtime, where each session is its own microVM)
* ``SqsExecutor``     Plan A: the API puts the job on SQS; worker.py runs it

``execute_job`` is safe to run twice for the same job (SQS can deliver a
message again, e.g. after a worker crash): it skips work that is already done
and continues an interrupted run from its last checkpoint.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from langgraph.types import Command

from tripmate.checkpoint import thread_config
from tripmate.graph import build_graph, initial_state, interrupt_payload, serialize_result
from tripmate.llm import LLMAccessDenied
from tripmate.logs import bind_run
from tripmate.runs import TERMINAL, Job, RunStore

log = logging.getLogger("tripmate.execution")

RUN_TIMEOUT_S = 15 * 60  # the whole run; each node also has its own timeout


class GraphRunner:
    """The compiled graph plus the logic to start, resume or continue a run."""

    def __init__(self, checkpointer: Any) -> None:
        self.graph = build_graph().compile(checkpointer=checkpointer)

    async def run(
        self, job: Job, on_progress: Callable[[str], Awaitable[None]]
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        config = thread_config(job.run_id, job.owner)
        snapshot = await self.graph.aget_state(config)
        pending = interrupt_payload(snapshot.interrupts)

        graph_input: Any
        if job.kind == "start":
            if snapshot.values and (snapshot.next or pending):
                # Delivered again after a crash: carry on from the checkpoint
                # (or, if it already reached the approval step, do nothing).
                if pending:
                    return snapshot.values, pending
                graph_input = None
            else:
                graph_input = initial_state(job.message)
        else:
            if pending:
                graph_input = Command(resume={"approved": job.approved, "feedback": job.feedback.strip()})
            elif snapshot.next:
                graph_input = None  # resumed before, then crashed: carry on
            else:
                return snapshot.values, None  # already finished

        async for chunk in self.graph.astream(graph_input, config, stream_mode="updates"):
            for node in chunk:
                if not node.startswith("__"):
                    await on_progress(node)

        final = await self.graph.aget_state(config)
        return final.values, interrupt_payload(final.interrupts)


# The log event for a run the gateway refused (unknown key, spent budget). Plan A's
# CloudWatch alarm counts exactly this JSON msg (deploy/ecs/monitoring.tf).
LLM_ACCESS_FAILURE_EVENT = "run_failed_llm_access"


def final_status(values: dict[str, Any], pending: dict[str, Any] | None) -> str:
    if pending:
        return "awaiting_approval"
    if values.get("guardrail_allowed") is not True or values.get("feedback_blocked"):
        return "blocked"
    return "completed"


async def execute_job(job: Job, store: RunStore, runner: GraphRunner) -> None:
    """Run one job end to end and record the outcome. Never raises."""
    with bind_run(job.run_id, job.owner):
        run = await store.get(job.run_id)
        if run is None or run.owner != job.owner:
            log.error("job_for_unknown_run")
            return
        if run.status in TERMINAL:
            log.info("job_skipped", extra={"reason": f"run already {run.status}"})
            return
        if job.kind == "start" and run.status == "awaiting_approval":
            log.info("job_skipped", extra={"reason": "start already reached approval"})
            return
        if job.kind == "resume" and run.status not in ("queued", "running"):
            log.info("job_skipped", extra={"reason": f"resume while {run.status}"})
            return

        await store.update(job.run_id, status="running", updated_at=time.time())
        started = time.perf_counter()

        async def on_progress(node: str) -> None:
            await store.append_progress(job.run_id, node)

        try:
            values, pending = await asyncio.wait_for(runner.run(job, on_progress), timeout=RUN_TIMEOUT_S)
            status = final_status(values, pending)
            await store.update(
                job.run_id, status=status, result=serialize_result(values, pending), error=None, updated_at=time.time()
            )
            log.info(
                "run_step_finished",
                extra={
                    "job": job.kind,
                    "status": status,
                    "seconds": round(time.perf_counter() - started, 2),
                    "llm_calls": values.get("llm_calls", 0),
                    "input_tokens": values.get("input_tokens", 0),
                    "output_tokens": values.get("output_tokens", 0),
                },
            )
        except LLMAccessDenied as exc:
            # The gateway refused this consumer (unknown key, spent budget): say so
            # on the run. The message is ours and carries no secret.
            log.error(LLM_ACCESS_FAILURE_EVENT, extra={"error": type(exc).__name__, "job": job.kind})
            await store.update(job.run_id, status="failed", error=str(exc), updated_at=time.time())
        except Exception as exc:
            reference = uuid.uuid4().hex[:8]
            log.error("run_failed", exc_info=exc, extra={"reference": reference, "job": job.kind})
            await store.update(
                job.run_id,
                status="failed",
                error=f"Something went wrong. Reference: {reference}",
                updated_at=time.time(),
            )


class Executor(Protocol):
    async def submit(self, job: Job) -> None: ...
    async def close(self) -> None: ...


class InlineExecutor:
    """Background asyncio tasks, at most ``max_concurrent`` at a time."""

    def __init__(self, store: RunStore, runner: GraphRunner, max_concurrent: int) -> None:
        self._store = store
        self._runner = runner
        self._slots = asyncio.Semaphore(max_concurrent)
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def busy(self) -> bool:
        return bool(self._tasks)

    async def submit(self, job: Job) -> None:
        task = asyncio.create_task(self._run(job), name=f"run-{job.kind}-{job.run_id}")
        self._tasks.add(task)  # keep a reference, or the task can be garbage-collected
        task.add_done_callback(self._tasks.discard)

    async def _run(self, job: Job) -> None:
        async with self._slots:
            await execute_job(job, self._store, self._runner)

    async def close(self, timeout: float = 30) -> None:
        if not self._tasks:
            return
        _, pending = await asyncio.wait(set(self._tasks), timeout=timeout)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


class SqsExecutor:
    """Plan A: hand the job to the worker service through SQS."""

    def __init__(self, queue_url: str, region: str, client: Any = None) -> None:
        self._queue_url = queue_url
        if client is None:
            import boto3

            client = boto3.client("sqs", region_name=region)
        self._client = client

    async def submit(self, job: Job) -> None:
        await asyncio.to_thread(self._client.send_message, QueueUrl=self._queue_url, MessageBody=job.to_json())

    async def close(self) -> None:
        return None
