"""The LangGraph checkpointer: where a paused run's state is saved.

* memory     local runs and tests (lost on restart)
* postgres   Plan A: RDS, through a connection POOL (the original code shared
             one connection between every request)
* agentcore  Plan B: AgentCore Memory. A session's microVM is recycled after
             15 idle minutes, so the paused state must live outside it; the
             approval resumes in a new microVM from this checkpoint.
"""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from langchain_core.runnables import RunnableConfig

from tripmate.settings import Settings

log = logging.getLogger("tripmate.checkpoint")

SETUP_LOCK_ID = 4_220_012


def actor_id_for(owner: str) -> str:
    """AgentCore Memory actor IDs allow letters, digits, '-', '_' and '/'.

    Cognito subs are UUIDs and already fit; this keeps dev user names safe too.
    """
    actor = re.sub(r"[^a-zA-Z0-9\-_/]", "-", owner)[:255]
    return actor if actor[:1].isalnum() else f"u{actor}"[:255]


def thread_config(run_id: str, owner: str) -> RunnableConfig:
    # thread_id = the run ID (also the AgentCore session ID); actor_id is
    # required by AgentCoreMemorySaver and ignored by the other savers.
    return {"configurable": {"thread_id": run_id, "actor_id": actor_id_for(owner)}}


@asynccontextmanager
async def open_checkpointer(settings: Settings) -> AsyncIterator[Any]:
    if settings.checkpointer == "memory":
        from langgraph.checkpoint.memory import InMemorySaver

        log.info("checkpointer_memory", extra={"note": "paused runs are lost on restart"})
        yield InMemorySaver()
        return

    if settings.checkpointer == "postgres":
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
        from psycopg.rows import dict_row
        from psycopg_pool import AsyncConnectionPool

        pool = AsyncConnectionPool(
            conninfo=settings.postgres_conninfo(),
            min_size=1,
            max_size=settings.db_pool_max,
            open=False,
            # The settings the LangGraph Postgres saver documents for a pool.
            kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        )
        await pool.open(wait=True, timeout=30)
        try:
            saver = AsyncPostgresSaver(pool)  # type: ignore[arg-type]
            # Several workers may start at once; run the migrations one at a
            # time. The lock is held on its own connection while setup() uses
            # another one from the pool.
            async with pool.connection() as lock_conn:
                await lock_conn.execute("SELECT pg_advisory_lock(%s)", (SETUP_LOCK_ID,))
                try:
                    await saver.setup()
                finally:
                    await lock_conn.execute("SELECT pg_advisory_unlock(%s)", (SETUP_LOCK_ID,))
            yield saver
        finally:
            await pool.close()
        return

    if settings.checkpointer == "agentcore":
        from langgraph_checkpoint_aws import AgentCoreMemorySaver

        yield AgentCoreMemorySaver(settings.agentcore_memory_id, region_name=settings.aws_region)
        return

    raise ValueError(f"unknown checkpointer {settings.checkpointer!r}")
