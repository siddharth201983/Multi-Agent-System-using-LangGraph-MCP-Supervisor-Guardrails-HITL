"""Wiring: build the store, tools, checkpointer, graph and executor from settings.

Who needs what:

| process                    | store | graph + tools + checkpointer | executor        |
|----------------------------|-------|------------------------------|-----------------|
| local API (EXECUTOR=inline)| yes   | yes                          | InlineExecutor  |
| Plan A API (EXECUTOR=sqs)  | yes   | no                           | SqsExecutor     |
| Plan A worker              | yes   | yes                          | (reads SQS)     |
| Plan B AgentCore runtime   | yes   | yes                          | InlineExecutor  |
| Plan B BFF Lambda          | yes   | no (see bff.py)              | InvokeAgentRuntime |

Everything opened here is closed in reverse order on shutdown.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from tripmate.runs import DynamoRunStore, MemoryRunStore, PostgresRunStore, RunService, RunStore
from tripmate.settings import Settings

log = logging.getLogger("tripmate.runtime")


@dataclass
class Runtime:
    settings: Settings
    store: RunStore
    service: RunService
    executor: Any = None  # Executor, when this process starts runs
    runner: Any = None  # GraphRunner, when this process runs the graph
    tools: Any = None  # ToolBackend


async def make_store(settings: Settings) -> RunStore:
    if settings.run_store == "dynamodb":
        return DynamoRunStore(settings.runs_table, settings.aws_region)
    if settings.run_store == "postgres":
        store = PostgresRunStore(settings.postgres_conninfo())
        await store.open()
        return store
    return MemoryRunStore()


def make_service(settings: Settings, store: RunStore) -> RunService:
    return RunService(
        store, quota_runs_per_day=settings.quota_runs_per_day, quota_active_runs=settings.quota_active_runs
    )


@asynccontextmanager
async def open_runtime(settings: Settings, *, with_graph: bool) -> AsyncIterator[Runtime]:
    store = await make_store(settings)
    service = make_service(settings, store)
    try:
        if not with_graph:
            from tripmate.execution import SqsExecutor

            executor = SqsExecutor(settings.sqs_queue_url, settings.aws_region) if settings.executor == "sqs" else None
            yield Runtime(settings, store, service, executor=executor)
            return

        # Imported here so processes without the graph never load LangGraph.
        from tripmate.checkpoint import open_checkpointer
        from tripmate.execution import GraphRunner, InlineExecutor, SqsExecutor
        from tripmate.tools import make_tools, set_tools

        tools = make_tools(settings)
        set_tools(tools)
        await tools.start()  # opens the long-lived MCP sessions
        try:
            async with open_checkpointer(settings) as checkpointer:
                runner = GraphRunner(checkpointer)
                run_executor: Any = (
                    SqsExecutor(settings.sqs_queue_url, settings.aws_region)
                    if settings.executor == "sqs"
                    else InlineExecutor(store, runner, settings.max_concurrent_runs)
                )
                try:
                    yield Runtime(settings, store, service, executor=run_executor, runner=runner, tools=tools)
                finally:
                    await run_executor.close()
        finally:
            await tools.close()
            set_tools(None)
    finally:
        await store.close()
