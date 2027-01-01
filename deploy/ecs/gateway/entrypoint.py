"""Start LiteLLM with a database URL built from the parts ECS injects.

RDS manages the database password in a JSON secret; ECS injects its fields one
by one (DB_USER, DB_PASSWORD). LiteLLM wants one DATABASE_URL, so this builds
it, percent-encoding the password (RDS passwords can contain @ : / ? #), puts
LiteLLM's tables in their own schema, asks for TLS (RDS PostgreSQL 15+ refuses
plain connections), and then hands over to LiteLLM.

In Plan A the credentials are LiteLLM's own role (see db-setup in
tripmate/gateway_admin.py), not the master user's.
"""

from __future__ import annotations

import os
import sys
from urllib.parse import quote

SCHEMA = "litellm"
CONFIG = "/app/config.yaml"
LITELLM = "/app/.venv/bin/litellm"  # absolute path inside the pinned image


def database_url(*, host: str, port: str, name: str, user: str, password: str, sslmode: str = "require") -> str:
    return (
        f"postgresql://{quote(user, safe='')}:{quote(password, safe='')}@{host}:{port}/"
        f"{quote(name, safe='')}?schema={SCHEMA}&sslmode={quote(sslmode, safe='')}"
    )


def database_url_from_env() -> str:
    parts = {name: os.environ.get(name, "") for name in ("DB_HOST", "DB_NAME", "DB_USER", "DB_PASSWORD")}
    missing = [name for name, value in parts.items() if not value]
    if missing:
        raise SystemExit("gateway entrypoint: missing " + ", ".join(missing) + " (values are never printed).")
    return database_url(
        host=parts["DB_HOST"],
        port=os.environ.get("DB_PORT", "5432"),
        name=parts["DB_NAME"],
        user=parts["DB_USER"],
        password=parts["DB_PASSWORD"],
        sslmode=os.environ.get("DB_SSLMODE", "require"),
    )


def main() -> None:
    os.environ["DATABASE_URL"] = database_url_from_env()
    # Replace this process with LiteLLM: a fixed absolute path and fixed arguments, no shell.
    os.execv(LITELLM, [LITELLM, "--config", CONFIG, "--port", "4000", *sys.argv[1:]])  # noqa: S606


if __name__ == "__main__":
    main()
