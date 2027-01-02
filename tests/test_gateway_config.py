"""The gateway image (deploy/ecs/gateway): its LiteLLM config and its entrypoint."""

import importlib.util
from pathlib import Path

import pytest
import yaml

from tripmate.settings import DEFAULT_FAST_MODEL, DEFAULT_SMART_MODEL

GATEWAY = Path(__file__).resolve().parents[1] / "deploy" / "ecs" / "gateway"
PINNED = "ghcr.io/berriai/litellm-database@sha256:d8cd8c5b8bde7e3959b22f5adbd5492d5a12be143173ebb1c7a4f30d07028005"


def _config():
    return yaml.safe_load((GATEWAY / "config.yaml").read_text())


def _entrypoint():
    spec = importlib.util.spec_from_file_location("gateway_entrypoint", GATEWAY / "entrypoint.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_aliases_map_to_the_app_default_models():
    models = {m["model_name"]: m["litellm_params"]["model"] for m in _config()["model_list"]}
    assert models == {"fast": f"bedrock/{DEFAULT_FAST_MODEL}", "smart": f"bedrock/{DEFAULT_SMART_MODEL}"}


def test_router_falls_back_from_smart_to_fast_with_bounded_retries():
    router = _config()["router_settings"]
    assert router["fallbacks"] == [{"smart": ["fast"]}]
    assert router["num_retries"] <= 1


def test_secrets_come_from_the_environment_not_the_file():
    general = _config()["general_settings"]
    assert general["master_key"] == "os.environ/LITELLM_MASTER_KEY"
    assert general["database_url"] == "os.environ/DATABASE_URL"
    assert "sk-" not in (GATEWAY / "config.yaml").read_text()


def test_dockerfile_pins_litellm_and_keeps_the_price_list_offline():
    dockerfile = (GATEWAY / "Dockerfile").read_text()
    assert f"FROM {PINNED}" in dockerfile
    assert "LITELLM_LOCAL_MODEL_COST_MAP=True" in dockerfile


def test_gateway_runs_as_a_non_root_user():
    lines = (GATEWAY / "Dockerfile").read_text().splitlines()
    assert "USER 10001:10001" in lines


def test_database_url_encodes_the_password_and_sets_the_schema():
    url = _entrypoint().database_url(
        host="db.internal", port="5432", name="tripmate", user="litellm", password="p@ss:w/rd?#"
    )
    # RDS PostgreSQL 15+ refuses connections without TLS (rds.force_ssl is on by default)
    assert url == "postgresql://litellm:p%40ss%3Aw%2Frd%3F%23@db.internal:5432/tripmate?schema=litellm&sslmode=require"


def test_database_url_sslmode_can_be_relaxed_for_a_local_rehearsal():
    url = _entrypoint().database_url(
        host="db", port="5432", name="tripmate", user="litellm", password="x" * 20, sslmode="disable"
    )
    assert url.endswith("?schema=litellm&sslmode=disable")


def test_entrypoint_refuses_to_start_without_database_parts(monkeypatch):
    for name in ("DB_HOST", "DB_NAME", "DB_USER", "DB_PASSWORD", "DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DB_HOST", "db.internal")
    monkeypatch.setenv("DB_PASSWORD", "never-print-this")

    with pytest.raises(SystemExit) as info:
        _entrypoint().database_url_from_env()

    assert "DB_NAME" in str(info.value) and "DB_USER" in str(info.value)
    assert "never-print-this" not in str(info.value)


def test_admin_ui_is_switched_off():
    """The spec's non-goal: the LiteLLM admin UI is exposed nowhere, not even inside the VPC."""
    assert "DISABLE_ADMIN_UI=True" in (GATEWAY / "Dockerfile").read_text()


def _gateway_tf():
    return (GATEWAY.parent / "gateway.tf").read_text()


def test_first_start_has_room_for_the_database_migrations():
    """A 90 s start period could trip the circuit breaker on the one-time first deploy (0.5 vCPU, 233 migrations)."""
    import re

    period = int(re.search(r"startPeriod\s*=\s*(\d+)", _gateway_tf()).group(1))
    assert period >= 300


def test_cloud_map_service_can_be_destroyed_while_ecs_deregisters():
    import re

    block = re.search(r'resource "aws_service_discovery_service" "litellm" \{(.*?)\n\}', _gateway_tf(), re.S).group(1)
    assert re.search(r"force_destroy\s*=\s*true", block)


def test_smart_then_fast_fits_inside_the_apps_timeout():
    """A timed-out Sonnet attempt isn't retried: Sonnet then Haiku must finish before the app gives up."""
    import re

    router = _config()["router_settings"]
    assert router["retry_policy"]["TimeoutErrorRetries"] == 0
    app_timeout = int(re.search(r'"LLM_TIMEOUT_S", value = "(\d+)"', _gateway_tf()).group(1))
    assert 2 * router["timeout"] < app_timeout


def _block(text, kind, name):
    import re

    return re.search(rf'{kind} "{name.split(".")[0]}" "{name.split(".")[1]}" \{{(.*?)\n\}}', text, re.S).group(1)


def test_gateway_and_one_off_tasks_use_their_own_execution_roles():
    import re

    tf = _gateway_tf()
    assert re.search(
        r"execution_role_arn\s*=\s*aws_iam_role\.gateway_execution\.arn",
        _block(tf, "resource", "aws_ecs_task_definition.gateway"),
    )
    for name in ("gateway_admin", "evals"):
        assert re.search(
            r"execution_role_arn\s*=\s*aws_iam_role\.oneoff_execution\.arn",
            _block(tf, "resource", f"aws_ecs_task_definition.{name}"),
        )


def test_one_off_tasks_cannot_read_the_database_master_secret():
    iam = (GATEWAY.parent / "iam.tf").read_text()
    doc = _block(iam, "data", "aws_iam_policy_document.oneoff_execution_secrets")
    assert "master_user_secret" not in doc and "gateway_keys" in doc


def test_a_rejected_key_or_spent_budget_raises_an_alarm():
    monitoring = (GATEWAY.parent / "monitoring.tf").read_text()
    metric_filter = _block(monitoring, "resource", "aws_cloudwatch_log_metric_filter.llm_access_denied")
    assert "aws_cloudwatch_log_group.worker.name" in metric_filter
    alarm = _block(monitoring, "resource", "aws_cloudwatch_metric_alarm.llm_access_denied")
    assert "LLMAccessDenied" in alarm and "local.alarm_actions" in alarm


def test_only_the_gateway_role_may_invoke_models():
    """Every other role reaches a model only through the gateway (checked on AWS, 2 Jan 2027)."""
    import re

    tf = "\n".join(p.read_text() for p in sorted(GATEWAY.parent.glob("*.tf")))
    docs = dict(re.findall(r'^data "aws_iam_policy_document" "(\w+)" \{(.*?)^\}', tf, re.S | re.M))
    invokers = sorted(name for name, body in docs.items() if "bedrock:InvokeModel" in body)
    assert invokers == ["gateway"]
    assert tf.count("bedrock:InvokeModel") == docs["gateway"].count("bedrock:InvokeModel")  # nowhere else
    # No bedrock:* action (the region wildcard inside foundation-model ARNs is fine) and no managed Bedrock policy.
    assert '"bedrock:*"' not in tf and "AmazonBedrock" not in tf
