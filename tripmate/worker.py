"""Plan A worker: takes jobs from SQS and runs the graph.

The API service only records a run and queues a job (fast). This service does
the slow part. Splitting them means a burst of plans waits in the queue
(backpressure) instead of piling onto the API, and each side scales on its
own signal: the API on requests, the worker on queue depth.

Delivery is at-least-once, so ``execute_job`` is idempotent: a message seen
again after a crash continues the run from its Postgres checkpoint. A message
is deleted only after its job finished (successfully or not). On SIGTERM (an
ECS deploy or scale-in) the worker stops taking new jobs and lets the running
ones finish; anything still running when the task dies reappears after the
visibility timeout and is picked up by another worker.

Run with:  python -m tripmate.worker
"""

from __future__ import annotations

import asyncio
import json
import logging
import signal
from typing import Any

from tripmate.execution import RUN_TIMEOUT_S, execute_job
from tripmate.logs import setup_logging
from tripmate.runs import InvalidRequest, Job
from tripmate.runtime import Runtime, open_runtime
from tripmate.settings import get_settings

log = logging.getLogger("tripmate.worker")

VISIBILITY_TIMEOUT_S = RUN_TIMEOUT_S + 5 * 60  # longer than any run
DRAIN_TIMEOUT_S = 100  # ECS gives a task up to 120 s after SIGTERM


class Worker:
    def __init__(self, runtime: Runtime, sqs: Any, queue_url: str, max_concurrent: int) -> None:
        self._runtime = runtime
        self._sqs = sqs
        self._queue_url = queue_url
        self._max_concurrent = max_concurrent
        self._tasks: set[asyncio.Task[None]] = set()

    async def run(self, stop: asyncio.Event) -> None:
        log.info("worker_started", extra={"max_concurrent": self._max_concurrent})
        while not stop.is_set():
            free = self._max_concurrent - len(self._tasks)
            if free <= 0:
                await asyncio.wait(set(self._tasks), return_when=asyncio.FIRST_COMPLETED)
                continue
            try:
                response = await asyncio.to_thread(
                    self._sqs.receive_message,
                    QueueUrl=self._queue_url,
                    MaxNumberOfMessages=min(10, free),
                    WaitTimeSeconds=20,  # long polling: no busy loop, no empty-receive cost
                    VisibilityTimeout=VISIBILITY_TIMEOUT_S,
                    MessageSystemAttributeNames=["ApproximateReceiveCount"],
                )
            except Exception as exc:
                log.warning("receive_failed", extra={"error": f"{type(exc).__name__}: {exc}"[:300]})
                await asyncio.sleep(5)
                continue
            for message in response.get("Messages", []):
                task = asyncio.create_task(self.handle(message))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)

        if self._tasks:
            log.info("worker_draining", extra={"in_flight": len(self._tasks)})
            await asyncio.wait(set(self._tasks), timeout=DRAIN_TIMEOUT_S)
        log.info("worker_stopped")

    async def handle(self, message: dict[str, Any]) -> None:
        try:
            job = Job.from_dict(json.loads(message["Body"]))
        except (ValueError, KeyError, InvalidRequest):
            log.error("bad_message_dropped", extra={"message_id": message.get("MessageId")})
            await self._delete(message)
            return
        receives = int(message.get("Attributes", {}).get("ApproximateReceiveCount", "1"))
        if receives > 1:
            log.warning("message_redelivered", extra={"run_id": job.run_id, "receive_count": receives})
        await execute_job(job, self._runtime.store, self._runtime.runner)
        await self._delete(message)

    async def _delete(self, message: dict[str, Any]) -> None:
        await asyncio.to_thread(
            self._sqs.delete_message, QueueUrl=self._queue_url, ReceiptHandle=message["ReceiptHandle"]
        )


async def main() -> None:
    settings = get_settings()
    setup_logging(settings.log_format, settings.log_level)
    if not settings.sqs_queue_url:
        raise SystemExit("SQS_QUEUE_URL is required for the worker.")

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    import boto3

    sqs = boto3.client("sqs", region_name=settings.aws_region)
    async with open_runtime(settings, with_graph=True) as runtime:
        await Worker(runtime, sqs, settings.sqs_queue_url, settings.max_concurrent_runs).run(stop)


if __name__ == "__main__":
    asyncio.run(main())
