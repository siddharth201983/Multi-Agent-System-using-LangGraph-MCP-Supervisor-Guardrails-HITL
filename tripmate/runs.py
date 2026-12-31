"""The run register: who started which run, its status, progress and result.

This module fixes two of the five code flaws:

* IDOR. The server mints every run ID, stores the owner (the signed-in user's
  Cognito ``sub``) on the run, and answers "not found" to anyone else, so a
  leaked run ID is useless to another user.
* Denial of wallet. A per-user daily quota, taken with an atomic conditional
  increment (no check-then-act race), and a cap on runs in progress per user.

It imports only the standard library at module level, because the Plan B BFF
Lambda uses it with nothing but boto3 available. Each store imports its own
driver lazily.

Statuses: queued -> running -> awaiting_approval -> queued -> running ->
completed. ``blocked`` (a guardrail said no) and ``failed`` are terminal too.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

log = logging.getLogger("tripmate.runs")

RUN_TTL_S = 7 * 24 * 3600
STALE_AFTER_S = 15 * 60  # a run with no progress for this long is treated as dead
MAX_MESSAGE_CHARS = 10_000  # hard cap; the guardrail gives the friendly (smaller) limit
MAX_FEEDBACK_CHARS = 4_000

ACTIVE = ("queued", "running")
TERMINAL = ("completed", "blocked", "failed")
Status = Literal["queued", "running", "awaiting_approval", "completed", "blocked", "failed"]


class RunError(Exception):
    """An error the API turns into an HTTP response with a safe message."""

    http_status = 400


class InvalidRequest(RunError):
    http_status = 400


class RunNotFound(RunError):
    http_status = 404


class Conflict(RunError):
    http_status = 409


class QuotaExceeded(RunError):
    http_status = 429


def new_run_id() -> str:
    """36 characters. AgentCore session IDs must be at least 33, so the same ID
    names the run, the LangGraph thread and the AgentCore session."""
    return f"run-{uuid.uuid4().hex}"


def utc_day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


@dataclass
class Run:
    run_id: str
    owner: str
    status: Status
    created_at: float
    updated_at: float
    progress: list[str] = field(default_factory=list)
    result: dict[str, Any] | None = None
    error: str | None = None
    expires_at: int = 0


@dataclass(frozen=True)
class Job:
    """One unit of background work: start a run, or resume it after review."""

    kind: Literal["start", "resume"]
    run_id: str
    owner: str
    message: str = ""
    approved: bool = False
    feedback: str = ""

    def to_json(self) -> str:
        return json.dumps(dataclasses.asdict(self))

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Job:
        kind = data.get("kind")
        run_id = data.get("run_id")
        owner = data.get("owner")
        if kind not in ("start", "resume") or not isinstance(run_id, str) or not isinstance(owner, str):
            raise InvalidRequest("malformed job")
        if not run_id.startswith("run-") or not owner:
            raise InvalidRequest("malformed job")
        return cls(
            kind=kind,
            run_id=run_id,
            owner=owner,
            message=str(data.get("message", ""))[:MAX_MESSAGE_CHARS],
            approved=bool(data.get("approved", False)),
            feedback=str(data.get("feedback", ""))[:MAX_FEEDBACK_CHARS],
        )


def run_view(run: Run) -> dict[str, Any]:
    """The JSON a client sees. No owner: the caller already is the owner."""
    return {
        "run_id": run.run_id,
        "status": run.status,
        "progress": list(run.progress),
        "created_at": run.created_at,
        "updated_at": run.updated_at,
        "result": run.result,
        "error": run.error,
    }


# =========================================================
# Stores
# =========================================================
class RunStore(Protocol):
    async def create(self, run: Run) -> None: ...
    async def get(self, run_id: str) -> Run | None: ...
    async def update(self, run_id: str, *, expected_status: tuple[str, ...] | None = None, **fields: Any) -> bool: ...
    async def append_progress(self, run_id: str, node: str) -> None: ...
    async def consume_daily_quota(self, owner: str, day: str, limit: int) -> bool: ...
    async def count_active(self, owner: str, updated_since: float) -> int: ...
    async def ping(self) -> None: ...
    async def close(self) -> None: ...


class MemoryRunStore:
    """For local runs and tests. Lost on restart."""

    def __init__(self) -> None:
        self._runs: dict[str, Run] = {}
        self._quota: dict[tuple[str, str], int] = {}
        self._lock = asyncio.Lock()

    async def create(self, run: Run) -> None:
        async with self._lock:
            if run.run_id in self._runs:
                raise Conflict("run already exists")
            self._runs[run.run_id] = dataclasses.replace(run, progress=list(run.progress))

    async def get(self, run_id: str) -> Run | None:
        run = self._runs.get(run_id)
        return dataclasses.replace(run, progress=list(run.progress)) if run else None

    async def update(self, run_id: str, *, expected_status: tuple[str, ...] | None = None, **fields: Any) -> bool:
        async with self._lock:
            run = self._runs.get(run_id)
            if run is None or (expected_status is not None and run.status not in expected_status):
                return False
            self._runs[run_id] = dataclasses.replace(run, **fields)
            return True

    async def append_progress(self, run_id: str, node: str) -> None:
        async with self._lock:
            run = self._runs.get(run_id)
            if run is not None:
                run.progress.append(node)
                run.updated_at = time.time()

    async def consume_daily_quota(self, owner: str, day: str, limit: int) -> bool:
        async with self._lock:
            used = self._quota.get((owner, day), 0)
            if used >= limit:
                return False
            self._quota[(owner, day)] = used + 1
            return True

    async def count_active(self, owner: str, updated_since: float) -> int:
        return sum(
            1
            for run in self._runs.values()
            if run.owner == owner and run.status in ACTIVE and run.updated_at >= updated_since
        )

    async def ping(self) -> None:
        return None

    async def close(self) -> None:
        return None


class DynamoRunStore:
    """Plan B: one DynamoDB table, written by the BFF Lambda and the agent.

    Items: ``pk = RUN#<run_id>`` for runs, ``pk = QUOTA#<owner>#<day>`` for
    the daily counters. A sparse GSI (``owner``, ``created_at``) finds a user's
    runs. ``expires_at`` is the table's TTL attribute, so old runs and counters
    delete themselves. boto3 is synchronous, so calls run in a worker thread.
    """

    OWNER_INDEX = "owner-created-index"

    def __init__(self, table_name: str, region: str, client: Any = None) -> None:
        self._table_name = table_name
        if client is None:
            import boto3
            from botocore.config import Config

            client = boto3.client(
                "dynamodb", region_name=region, config=Config(retries={"mode": "standard", "max_attempts": 3})
            )
        self._client = client

    @staticmethod
    def _item(run: Run) -> dict[str, Any]:
        item: dict[str, Any] = {
            "pk": {"S": f"RUN#{run.run_id}"},
            "run_id": {"S": run.run_id},
            "owner": {"S": run.owner},
            "status": {"S": run.status},
            "created_at": {"N": str(int(run.created_at))},
            "updated_at": {"N": str(int(run.updated_at))},
            "progress": {"L": [{"S": p} for p in run.progress]},
            "expires_at": {"N": str(run.expires_at)},
        }
        if run.result is not None:
            item["result_json"] = {"S": json.dumps(run.result)}
        if run.error:
            item["error"] = {"S": run.error}
        return item

    @staticmethod
    def _run(item: dict[str, Any]) -> Run:
        return Run(
            run_id=item["run_id"]["S"],
            owner=item["owner"]["S"],
            status=item["status"]["S"],
            created_at=float(item["created_at"]["N"]),
            updated_at=float(item["updated_at"]["N"]),
            progress=[p["S"] for p in item.get("progress", {}).get("L", [])],
            result=json.loads(item["result_json"]["S"]) if "result_json" in item else None,
            error=item.get("error", {}).get("S"),
            expires_at=int(item.get("expires_at", {}).get("N", "0")),
        )

    async def _call(self, method: str, **kwargs: Any) -> Any:
        return await asyncio.to_thread(getattr(self._client, method), TableName=self._table_name, **kwargs)

    def _is_condition_failure(self, exc: Exception) -> bool:
        code = getattr(exc, "response", {}).get("Error", {}).get("Code")
        return code == "ConditionalCheckFailedException"

    async def create(self, run: Run) -> None:
        try:
            await self._call("put_item", Item=self._item(run), ConditionExpression="attribute_not_exists(pk)")
        except Exception as exc:
            if self._is_condition_failure(exc):
                raise Conflict("run already exists") from exc
            raise

    async def get(self, run_id: str) -> Run | None:
        response = await self._call("get_item", Key={"pk": {"S": f"RUN#{run_id}"}}, ConsistentRead=True)
        item = response.get("Item")
        return self._run(item) if item else None

    async def update(self, run_id: str, *, expected_status: tuple[str, ...] | None = None, **fields: Any) -> bool:
        names: dict[str, str] = {}
        values: dict[str, Any] = {}
        sets: list[str] = []
        removes: list[str] = []
        for i, (key, value) in enumerate(fields.items()):
            attr = {"result": "result_json"}.get(key, key)
            names[f"#f{i}"] = attr
            if value is None:
                removes.append(f"#f{i}")
                continue
            if key == "result":
                values[f":v{i}"] = {"S": json.dumps(value)}
            elif key in ("created_at", "updated_at", "expires_at"):
                values[f":v{i}"] = {"N": str(int(value))}
            elif key == "progress":
                values[f":v{i}"] = {"L": [{"S": p} for p in value]}
            else:
                values[f":v{i}"] = {"S": str(value)}
            sets.append(f"#f{i} = :v{i}")
        expression = ""
        if sets:
            expression += "SET " + ", ".join(sets)
        if removes:
            expression += " REMOVE " + ", ".join(removes)
        condition = "attribute_exists(pk)"
        if expected_status:
            names["#status"] = "status"
            placeholders = []
            for j, status in enumerate(expected_status):
                values[f":e{j}"] = {"S": status}
                placeholders.append(f":e{j}")
            condition += f" AND #status IN ({', '.join(placeholders)})"
        kwargs: dict[str, Any] = {
            "Key": {"pk": {"S": f"RUN#{run_id}"}},
            "UpdateExpression": expression.strip(),
            "ConditionExpression": condition,
            "ExpressionAttributeNames": names,
        }
        if values:
            kwargs["ExpressionAttributeValues"] = values
        try:
            await self._call("update_item", **kwargs)
            return True
        except Exception as exc:
            if self._is_condition_failure(exc):
                return False
            raise

    async def append_progress(self, run_id: str, node: str) -> None:
        await self._call(
            "update_item",
            Key={"pk": {"S": f"RUN#{run_id}"}},
            UpdateExpression="SET progress = list_append(if_not_exists(progress, :empty), :node), updated_at = :now",
            ExpressionAttributeValues={
                ":empty": {"L": []},
                ":node": {"L": [{"S": node}]},
                ":now": {"N": str(int(time.time()))},
            },
        )

    async def consume_daily_quota(self, owner: str, day: str, limit: int) -> bool:
        try:
            await self._call(
                "update_item",
                Key={"pk": {"S": f"QUOTA#{owner}#{day}"}},
                UpdateExpression="ADD used :one SET expires_at = :ttl",
                ConditionExpression="attribute_not_exists(used) OR used < :limit",
                ExpressionAttributeValues={
                    ":one": {"N": "1"},
                    ":limit": {"N": str(limit)},
                    ":ttl": {"N": str(int(time.time()) + 2 * 24 * 3600)},
                },
            )
            return True
        except Exception as exc:
            if self._is_condition_failure(exc):
                return False
            raise

    async def count_active(self, owner: str, updated_since: float) -> int:
        response = await self._call(
            "query",
            IndexName=self.OWNER_INDEX,
            # A run resumed after approval can be old but active, so look a
            # day back by creation time and filter on recent progress.
            KeyConditionExpression="#owner = :owner AND created_at >= :created",
            FilterExpression="#status IN (:queued, :running) AND updated_at >= :since",
            ExpressionAttributeNames={"#owner": "owner", "#status": "status"},
            ExpressionAttributeValues={
                ":owner": {"S": owner},
                ":created": {"N": str(int(updated_since) - 24 * 3600)},
                ":since": {"N": str(int(updated_since))},
                ":queued": {"S": "queued"},
                ":running": {"S": "running"},
            },
            Select="COUNT",
        )
        return int(response.get("Count", 0))

    async def ping(self) -> None:
        await self._call("describe_table")

    async def close(self) -> None:
        return None


SCHEMA_LOCK_ID = 4_220_011  # any constant shared by every TripMate process

POSTGRES_SCHEMA = """
CREATE TABLE IF NOT EXISTS tripmate_runs (
    run_id     text PRIMARY KEY,
    owner      text NOT NULL,
    status     text NOT NULL,
    created_at double precision NOT NULL,
    updated_at double precision NOT NULL,
    progress   jsonb NOT NULL DEFAULT '[]'::jsonb,
    result     jsonb,
    error      text,
    expires_at bigint NOT NULL
);
CREATE INDEX IF NOT EXISTS tripmate_runs_owner_created ON tripmate_runs (owner, created_at);
CREATE TABLE IF NOT EXISTS tripmate_quota (
    owner text NOT NULL,
    day   text NOT NULL,
    used  integer NOT NULL,
    PRIMARY KEY (owner, day)
);
"""


class PostgresRunStore:
    """Plan A: two small tables next to the LangGraph checkpoint tables."""

    _COLUMNS = ("run_id", "owner", "status", "created_at", "updated_at", "progress", "result", "error", "expires_at")
    _UPDATABLE = frozenset({"status", "updated_at", "progress", "result", "error"})

    def __init__(self, conninfo: str, max_size: int = 5, pool: Any = None) -> None:
        self._conninfo = conninfo
        self._max_size = max_size
        self._pool = pool

    async def open(self) -> None:
        if self._pool is None:
            from psycopg.rows import dict_row
            from psycopg_pool import AsyncConnectionPool

            self._pool = AsyncConnectionPool(
                conninfo=self._conninfo,
                min_size=1,
                max_size=self._max_size,
                open=False,
                kwargs={"autocommit": True, "row_factory": dict_row},
            )
            await self._pool.open(wait=True, timeout=30)
        async with self._pool.connection() as conn:
            # API and worker tasks start together; concurrent CREATE TABLE IF
            # NOT EXISTS can still collide in Postgres, so take turns.
            await conn.execute("SELECT pg_advisory_lock(%s)", (SCHEMA_LOCK_ID,))
            try:
                await conn.execute(POSTGRES_SCHEMA)
            finally:
                await conn.execute("SELECT pg_advisory_unlock(%s)", (SCHEMA_LOCK_ID,))

    @staticmethod
    def _run(row: dict[str, Any]) -> Run:
        return Run(
            run_id=row["run_id"],
            owner=row["owner"],
            status=row["status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            progress=list(row["progress"] or []),
            result=row["result"],
            error=row["error"],
            expires_at=row["expires_at"],
        )

    async def create(self, run: Run) -> None:
        from psycopg import errors, sql
        from psycopg.types.json import Jsonb

        statement = sql.SQL("INSERT INTO tripmate_runs ({}) VALUES ({})").format(
            sql.SQL(", ").join(map(sql.Identifier, self._COLUMNS)),
            sql.SQL(", ").join(sql.Placeholder() * len(self._COLUMNS)),
        )
        try:
            async with self._pool.connection() as conn:
                await conn.execute(
                    statement,
                    (
                        run.run_id,
                        run.owner,
                        run.status,
                        run.created_at,
                        run.updated_at,
                        Jsonb(run.progress),
                        Jsonb(run.result) if run.result is not None else None,
                        run.error,
                        run.expires_at,
                    ),
                )
        except errors.UniqueViolation as exc:
            raise Conflict("run already exists") from exc

    async def get(self, run_id: str) -> Run | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute("SELECT * FROM tripmate_runs WHERE run_id = %s", (run_id,))
            row = await cursor.fetchone()
        return self._run(row) if row else None

    async def update(self, run_id: str, *, expected_status: tuple[str, ...] | None = None, **fields: Any) -> bool:
        from psycopg import sql
        from psycopg.types.json import Jsonb

        unknown = set(fields) - self._UPDATABLE
        if unknown:
            raise ValueError(f"can't update {sorted(unknown)}")
        # Column names are quoted identifiers (and allowlisted above); values
        # are always bound parameters, never pasted into the SQL text.
        assignments = sql.SQL(", ").join(
            sql.SQL("{} = {}").format(sql.Identifier(key), sql.Placeholder()) for key in fields
        )
        params: list[Any] = [
            Jsonb(value) if key in ("progress", "result") and value is not None else value
            for key, value in fields.items()
        ]
        statement = sql.SQL("UPDATE tripmate_runs SET {} WHERE run_id = %s").format(assignments)
        params.append(run_id)
        if expected_status:
            statement = sql.SQL("{} AND status = ANY(%s)").format(statement)
            params.append(list(expected_status))
        async with self._pool.connection() as conn:
            cursor = await conn.execute(statement, params)
            return cursor.rowcount == 1

    async def append_progress(self, run_id: str, node: str) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                "UPDATE tripmate_runs SET progress = progress || to_jsonb(%s::text), updated_at = %s WHERE run_id = %s",
                (node, time.time(), run_id),
            )

    async def consume_daily_quota(self, owner: str, day: str, limit: int) -> bool:
        # One statement: insert the first use, or add one only while under the
        # limit. Two simultaneous requests can't both take the last slot.
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """INSERT INTO tripmate_quota (owner, day, used) VALUES (%s, %s, 1)
                   ON CONFLICT (owner, day) DO UPDATE SET used = tripmate_quota.used + 1
                   WHERE tripmate_quota.used < %s
                   RETURNING used""",
                (owner, day, limit),
            )
            return await cursor.fetchone() is not None

    async def count_active(self, owner: str, updated_since: float) -> int:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT count(*) AS n FROM tripmate_runs WHERE owner = %s AND status = ANY(%s) AND updated_at >= %s",
                (owner, list(ACTIVE), updated_since),
            )
            row = await cursor.fetchone()
        return int(row["n"]) if row else 0

    async def ping(self) -> None:
        async with self._pool.connection() as conn:
            await conn.execute("SELECT 1")

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()


# =========================================================
# The rules: create, read and approve runs
# =========================================================
class RunService:
    """Validation, ownership and quotas. No LangGraph here: the BFF uses it too."""

    def __init__(
        self,
        store: RunStore,
        *,
        quota_runs_per_day: int,
        quota_active_runs: int,
        clock: Any = time.time,
    ) -> None:
        self.store = store
        self.quota_runs_per_day = quota_runs_per_day
        self.quota_active_runs = quota_active_runs
        self._clock = clock

    async def create(self, owner: str, message: str) -> Run:
        message = message.strip()
        if not message:
            raise InvalidRequest("Message cannot be empty.")
        if len(message) > MAX_MESSAGE_CHARS:
            raise InvalidRequest(f"Message is longer than {MAX_MESSAGE_CHARS} characters.")
        now = self._clock()
        active = await self.store.count_active(owner, now - STALE_AFTER_S)
        if active >= self.quota_active_runs:
            raise QuotaExceeded(
                f"You already have {active} plan(s) in progress. Wait for one to finish, then try again."
            )
        if not await self.store.consume_daily_quota(owner, utc_day(now), self.quota_runs_per_day):
            raise QuotaExceeded(f"You've reached today's limit of {self.quota_runs_per_day} plans. Try again tomorrow.")
        run = Run(
            run_id=new_run_id(),
            owner=owner,
            status="queued",
            created_at=now,
            updated_at=now,
            expires_at=int(now) + RUN_TTL_S,
        )
        await self.store.create(run)
        log.info("run_created", extra={"run_id": run.run_id})
        return run

    async def get(self, owner: str, run_id: str) -> Run:
        """Only the owner can see a run; anyone else gets "not found" (404, not
        403, so the response doesn't even confirm the run exists)."""
        if not isinstance(run_id, str) or not run_id.startswith("run-") or len(run_id) > 64:
            raise RunNotFound("Run not found.")
        run = await self.store.get(run_id)
        if run is None or run.owner != owner:
            raise RunNotFound("Run not found.")
        if run.status in ACTIVE and run.updated_at < self._clock() - STALE_AFTER_S:
            # The worker died without finishing. Say so instead of spinning forever.
            error = "This plan stopped making progress. Please start a new one."
            if await self.store.update(
                run_id, expected_status=ACTIVE, status="failed", error=error, updated_at=self._clock()
            ):
                run = dataclasses.replace(run, status="failed", error=error)
        return run

    async def request_approval(self, owner: str, run_id: str, approved: bool, feedback: str) -> Run:
        feedback = feedback.strip()
        if len(feedback) > MAX_FEEDBACK_CHARS:
            raise InvalidRequest(f"Feedback is longer than {MAX_FEEDBACK_CHARS} characters.")
        if not approved and not feedback:
            raise InvalidRequest("Please provide revision feedback when rejecting the draft.")
        run = await self.get(owner, run_id)
        if run.status != "awaiting_approval":
            raise Conflict("This plan isn't waiting for approval.")
        # Compare-and-set: of two simultaneous clicks, exactly one wins.
        now = self._clock()
        if not await self.store.update(run_id, expected_status=("awaiting_approval",), status="queued", updated_at=now):
            raise Conflict("This plan isn't waiting for approval.")
        return dataclasses.replace(run, status="queued", updated_at=now)

    async def mark_failed(self, run_id: str, error: str) -> None:
        await self.store.update(run_id, status="failed", error=error, updated_at=self._clock())
