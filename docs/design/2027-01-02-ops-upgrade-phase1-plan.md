# Ops upgrade, Phase 1: CI security gates and ISSUES.md — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every push is scanned for secrets (gitleaks), Terraform misconfigurations (Checkov),
image vulnerabilities (Trivy, with SBOM and SARIF) and workflow errors (actionlint). Every action
is pinned to a commit SHA, with Dependabot keeping the pins current. The real findings are fixed.
`ISSUES.md`, the README and the CI diagram describe the result.

**Architecture:** New jobs in `.github/workflows/ci.yml`, a few repo-level config files
(`.gitleaksignore`, `.checkov.yaml`, `.github/dependabot.yml`), small Terraform and Dockerfile
fixes, and text-level pytest checks in `tests/test_ci_workflows.py`, in the same style as the
existing Terraform tests.

**Tech Stack:** GitHub Actions, gitleaks, Checkov, Trivy, actionlint, pytest + PyYAML, Terraform
(AWS provider 6.x), Docker.

**Spec:** `docs/design/2027-01-02-ops-upgrade-design.md` (Phase 1 and the Security review).

## Global Constraints

- Every `uses:` is pinned to a 40-character commit SHA with a `# vX.Y.Z` comment on the same line.
- The gates fail the build, with no `soft_fail`. The only exceptions are written reasons:
  - Checkov skips, each with a reason of at least 15 characters;
  - Trivy ignores in `.trivyignore.yaml`, each with a statement and an `expired_at` at most 60
    days out.
- Scanners never print secret values. gitleaks runs with `--redact`.
- The repo is public: no account IDs or employer wording in files or logs.
- The top-level workflow `permissions` stays `contents: read`. Only the scan jobs that upload SARIF
  get `security-events: write`.
- Claude never runs Terraform. Terraform edits are checked by the local HCL reference checker plus
  CI's `terraform fmt -check` and `validate`.
- Local scans run with `docker create` + `docker cp`, because Docker Desktop can't mount
  `/opt/Claude`. Trivy also needs the proxy CA copied in (`SSL_CERT_FILE=/ca.pem`).

## Pins (resolved 2 Jan 2027)

| Action / image | Version | Pin |
|---|---|---|
| actions/checkout | v7.0.1 | `3d3c42e5aac5ba805825da76410c181273ba90b1` |
| actions/setup-python | v7.1.0 | `6d4fd22b20465ccc0f7354476588e8df7c9ca0e0` |
| hashicorp/setup-terraform | v4.0.1 | `dfe3c3f87815947d99a8997f908cb6525fc44e9e` |
| gitleaks/gitleaks-action | v3.0.0 | `e0c47f4f8be36e29cdc102c57e68cb5cbf0e8d1e` |
| bridgecrewio/checkov-action | v12.1347.0 | `99bb2caf247dfd9f03cf984373bc6043d4e32ebf` |
| aquasecurity/trivy-action | v0.36.0 | `ed142fd0673e97e23eac54620cfb913e5ce36c25` |
| github/codeql-action/upload-sarif | v4.39.7 | `536ab0cf61cdc964bbc218ac93b5274e7c297b2c` |
| docker/setup-buildx-action | v4.4.1 | `f87e5991a6d7451dcb8d9637bfbc97413f497069` |
| docker/build-push-action | v7.4.0 | `c3c9e263c25d99ce0380d002d59b67737d91b0dc` |
| actions/upload-artifact | v7.0.2 | `cf430e030ddbb5b0abf93d22962f4752f3646cd9` |
| rhysd/actionlint (Docker) | 1.7.12 | `sha256:b1934ee5f1c509618f2508e6eb47ee0d3520686341fec936f3b79331f9315667` |

## Baseline (measured locally, 2 Jan)

- gitleaks: 2 findings, both fake test keys:
  - `tests/test_eval_harness.py:69` (`LLM_GATEWAY_KEY`);
  - `tests/test_gateway_admin.py:19` (`EVALS_KEY`).
  - Both come from commit `189b9d22a842af1a15e203d6cde30103f9e5eb24`.
- Checkov: 70 failed checks across about 49 check IDs (triage table in Task 3).
- Trivy, HIGH/CRITICAL with a fix available:
  - app: 1 (`setuptools` → 78.1.1);
  - gateway: 21 (Wolfi `nodejs`, `glibc`, `openssl`, and `pypdf` → 7.2.0);
  - agent: 0.
- actionlint: clean.

## Review Focus

1. **A real key added later under `tests/` must still be caught.** The allowlist is by fingerprint
   only, never a path. Tested in Task 2 by `test_gitleaks_allowlist_is_fingerprints_in_tests_only`.
2. **A config-level Checkov skip hides the same check on a new resource.** Only policy-level
   checks go in `.checkov.yaml`; resource-specific ones stay inline. Tested in Task 3 by
   `test_checkov_config_skips_only_policy_checks`, which compares against an allowed list.
3. **A Trivy exception outlives its reason.** Every ignore needs `expired_at`. Tested in Task 4 by
   `test_trivy_ignores_expire_within_60_days`.
4. **Pins go stale.** Dependabot covers `github-actions`. Tested in Task 1 by
   `test_dependabot_covers_actions_and_pip`.
5. **A new job widens token permissions.** Tested in Task 1 by
   `test_only_scan_jobs_can_write_security_events`.

---

### Task 1: Workflow hygiene (SHA pins, Dependabot, actionlint)

**Files:**
- Modify: `.github/workflows/ci.yml`
- Create: `.github/dependabot.yml`, `tests/test_ci_workflows.py`

**Interfaces:**
- Produces: `tests/test_ci_workflows.py` with helpers `_workflows() -> dict[str, dict]` (parsed
  YAML by file name) and `_uses_lines() -> list[tuple[str, str]]` (raw `uses:` lines with their
  file names). Tasks 2 to 4 add tests to this file.

- [ ] **Step 1: Write the failing tests**

```python
def test_every_action_is_pinned_to_a_commit_sha():
    for path, line in _uses_lines():
        ref = line.split("uses:", 1)[1].split("#", 1)[0].strip()
        if ref.startswith(("./", "docker://")):
            continue
        assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", ref), f"{path}: {ref}"
        assert re.search(r"#\s*v\d+\.\d+\.\d+", line), f"{path}: add a '# vX.Y.Z' comment"

def test_dependabot_covers_actions_and_pip():
    cfg = yaml.safe_load(Path(".github/dependabot.yml").read_text())
    ecosystems = {u["package-ecosystem"]: u["schedule"]["interval"] for u in cfg["updates"]}
    assert ecosystems == {"github-actions": "weekly", "pip": "weekly"}

def test_only_scan_jobs_can_write_security_events():
    ci = _workflows()["ci.yml"]
    assert ci["permissions"] == {"contents": "read"}
    writers = {name for name, job in ci["jobs"].items()
               if (job.get("permissions") or {}).get("security-events") == "write"}
    assert writers <= {"iac", "images"}

def test_workflows_are_linted_by_a_pinned_actionlint():
    job = _workflows()["ci.yml"]["jobs"]["workflows"]
    run = " ".join(step.get("run", "") for step in job["steps"])
    assert "rhysd/actionlint@sha256:b1934ee5f1c509618f2508e6eb47ee0d3520686341fec936f3b79331f9315667" in run
```

- [ ] **Step 2: Run them and see them fail**

Run: `.venv/bin/python -m pytest -q tests/test_ci_workflows.py`
Expected: 4 failed (tag refs not pinned, no `dependabot.yml`, no `workflows` job).

- [ ] **Step 3: Implement**

- Pin every existing `uses:` from the Pins table, with the `# vX.Y.Z` comment.
- Add the job `workflows` (`ubuntu-latest`, 5 min). It checks out, then runs
  `docker run --rm -v "$PWD:/repo" -w /repo rhysd/actionlint@sha256:<pin> -color`.
- Create `.github/dependabot.yml` (version 2) with `github-actions` at `/` and `pip` at `/`, both
  weekly, grouping minor and patch updates.

- [ ] **Step 4: Verify**

Run: `.venv/bin/python -m pytest -q tests/test_ci_workflows.py` — Expected: 4 passed.

Then run actionlint locally:
`docker create --name al -w /repo rhysd/actionlint@sha256:<pin> .github/workflows/ci.yml`,
then `docker cp .github al:/repo/.github`, then `docker start -a al`.
Expected: exit 0, no output.

- [ ] **Step 5: Commit**

Commit "CI: pin actions to commit SHAs, lint workflows, Dependabot".

### Task 2: Secret scanning (gitleaks)

**Files:**
- Modify: `.github/workflows/ci.yml`, `tests/test_eval_harness.py:69`,
  `tests/test_gateway_admin.py:19`
- Create: `.gitleaksignore`
- Test: `tests/test_ci_workflows.py`

**Interfaces:**
- Consumes: `_workflows()` from Task 1.

- [ ] **Step 1: Write the failing tests**

```python
def test_gitleaks_scans_the_full_history():
    job = _workflows()["ci.yml"]["jobs"]["secrets"]
    checkout = next(s for s in job["steps"] if "actions/checkout" in s.get("uses", ""))
    assert checkout["with"]["fetch-depth"] == 0
    assert any("gitleaks/gitleaks-action" in s.get("uses", "") for s in job["steps"])

def test_gitleaks_allowlist_is_fingerprints_in_tests_only():
    lines = [l for l in Path(".gitleaksignore").read_text().splitlines() if l and not l.startswith("#")]
    assert len(lines) == 2
    for line in lines:
        commit, path, rule, lineno = line.split(":")
        assert re.fullmatch(r"[0-9a-f]{40}", commit) and path.startswith("tests/") and lineno.isdigit()
    assert not Path(".gitleaks.toml").exists()  # no path- or regex-wide allowlist
```

- [ ] **Step 2: Run them and see them fail**

Run: `.venv/bin/python -m pytest -q tests/test_ci_workflows.py -k gitleaks`
Expected: 2 failed.

- [ ] **Step 3: Implement**

- Add the job `secrets`:
  - checkout with `fetch-depth: 0`;
  - `gitleaks/gitleaks-action@<pin>` with `env: GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}`;
  - no licence is needed for a personal repo. If v3 asks for one anyway, replace the action with
    the pinned `ghcr.io/gitleaks/gitleaks` image by digest, run as
    `git . --redact --no-banner`, and record a `Ruling:`.
- Create `.gitleaksignore` with a comment line, then these two fingerprints:
  - `189b9d22a842af1a15e203d6cde30103f9e5eb24:tests/test_eval_harness.py:generic-api-key:69`
  - `189b9d22a842af1a15e203d6cde30103f9e5eb24:tests/test_gateway_admin.py:generic-api-key:19`
- Append `  # gitleaks:allow (fake key for tests)` to those two source lines.

- [ ] **Step 4: Verify**

Run: `.venv/bin/python -m pytest -q tests/test_ci_workflows.py tests/test_eval_harness.py tests/test_gateway_admin.py`
Expected: all pass.

Then run gitleaks locally: `docker create` with `git /repo --redact --no-banner`, `docker cp . <c>:/repo`, `docker start -a`.
Expected: exit 0, `no leaks found`.

- [ ] **Step 5: Commit**

Commit "CI: secret scanning with gitleaks (fingerprint allowlist for two fake test keys)".

### Task 3: IaC scanning (Checkov), with real fixes and reasoned skips

**Files:**
- Modify: `.github/workflows/ci.yml`; `deploy/ecs/edge.tf`, `deploy/ecs/network.tf`,
  `deploy/ecs/data.tf`, `deploy/ecs/monitoring.tf`, `deploy/ecs/main.tf`, `deploy/ecs/gateway.tf`;
  `deploy/agentcore/web.tf`, `deploy/agentcore/bff.tf`
- Create: `.checkov.yaml`
- Test: `tests/test_ci_workflows.py`, `tests/test_gateway_config.py` (existing Terraform text
  helpers)

**Interfaces:**
- Consumes: `_workflows()` from Task 1.
- Produces: `POLICY_SKIPS: frozenset[str]` in `tests/test_ci_workflows.py`. It is the only set of
  check IDs allowed in `.checkov.yaml`, taken from the table below.

**Triage** (the decision rule and the decisions):
- **Fix** a check when the fix is real and cheap at test size.
- **Config-skip** a check that encodes a test-stack policy across all resources.
- **Inline-skip** a check that is specific to one resource.

| Decision | Checks |
|---|---|
| **Fix** | CKV2_AWS_32: Plan A CloudFront gets a response headers policy (HSTS, nosniff, frame DENY, no-referrer). No CSP in that policy, because the app sets CSP itself. |
| | CKV_AWS_259: HSTS added to Plan B's existing `aws_cloudfront_response_headers_policy.security`. |
| | CKV2_AWS_12: `aws_default_security_group` for `aws_vpc.main`, with no rules. |
| | CKV2_AWS_60: `copy_tags_to_snapshot = true` on `aws_db_instance.main`. |
| | CKV_AWS_50: `tracing_config { mode = "Active" }` on `aws_lambda_function.bff`, plus X-Ray write on its role. |
| | CKV_AWS_21 and CKV2_AWS_61: Plan B UI bucket versioning, and a lifecycle rule (abort incomplete multipart uploads after 7 days, expire noncurrent versions after 30 days). |
| | CKV_AWS_394: make `data.aws_availability_zones.available` deterministic if a filter or state argument satisfies the check; otherwise inline-skip with a reason. |
| **Config-skip** (`.checkov.yaml`, one `#` reason per line) | CMKs instead of AWS-managed keys: CKV_AWS_158, 136, 149, 119, 145. 1-year log retention: CKV_AWS_338. Deletion protection: CKV_AWS_293, 150. Multi-AZ (controlled by `var.ha`): CKV_AWS_157. |
| | Geo restriction: CKV_AWS_374. Origin failover: CKV_AWS_310. Custom certificate and TLS floor (need a custom domain): CKV2_AWS_42, CKV_AWS_174. Lambda code signing: CKV_AWS_272. S3 replication and event notifications: CKV_AWS_144, CKV2_AWS_62. |
| | Access, flow and WAF logs: CKV_AWS_18, 91, 86, CKV2_AWS_31, CKV2_AWS_11. RDS monitoring, Performance Insights and log export: CKV_AWS_118, 353, 129, CKV2_AWS_30. Container Insights: CKV_AWS_65. |
| | DynamoDB PITR: CKV_AWS_28. Automatic rotation (third-party keys; the gateway rotates through `gateway_keys_version`): CKV2_AWS_57. RDS IAM auth (managed password + TLS by design): CKV_AWS_161. |
| **Inline-skip** (`#checkov:skip=<ID>:<reason>` in the resource) | CKV_AWS_2, CKV2_AWS_20, CKV_AWS_103, CKV_AWS_378 on the internal ALB and listener: reached only through the CloudFront VPC origin; TLS ends at CloudFront; internal-hop TLS is a documented known limit. |
| | CKV_AWS_260 on `alb_from_cloudfront`: the source is the CloudFront origin-facing managed prefix list, not 0.0.0.0/0. |
| | CKV_AWS_26 on `aws_sns_topic.alarms`: CloudWatch alarms can't publish to a topic encrypted with the AWS-managed `aws/sns` key, and a CMK with a CloudWatch key policy is out of scope for test stacks. |
| | CKV_AWS_305 on Plan A's distribution: the app serves `/` itself. |
| | CKV_AWS_336 on the evals task: a read-only root filesystem for every task lands in Phase 3, with tested writable mounts. |
| | CKV_AWS_117, 116, 115, 173 on `aws_lambda_function.bff`: it calls only public AWS APIs (no VPC), it is synchronous (no async DLQ), reserved concurrency would throttle the demo, and its environment holds no secrets. |

- [ ] **Step 1: Write the failing tests**

```python
POLICY_SKIPS = frozenset({...})  # exactly the Config-skip IDs above

def test_checkov_runs_on_deploy_and_fails_the_build():
    job = _workflows()["ci.yml"]["jobs"]["iac"]
    step = next(s for s in job["steps"] if "checkov-action" in s.get("uses", ""))
    assert step["with"]["directory"] == "deploy" and step["with"].get("soft_fail") in (None, False)
    assert step["with"]["config_file"] == ".checkov.yaml"

def test_checkov_config_skips_only_policy_checks():
    raw = Path(".checkov.yaml").read_text()
    skips = set(yaml.safe_load(raw)["skip-check"])
    assert skips == POLICY_SKIPS
    for check in skips:  # each on its own line, with a reason comment
        line = next(l for l in raw.splitlines() if check in l)
        assert re.search(r"#\s*\S.{14,}", line), f"{check} needs a reason"

def test_every_inline_checkov_skip_has_a_reason():
    for tf in Path("deploy").rglob("*.tf"):
        for m in re.finditer(r"#checkov:skip=(CKV2?_AWS_\d+):(.*)", tf.read_text()):
            assert len(m.group(2).strip()) >= 15, f"{tf}: {m.group(1)}"
```

In `tests/test_gateway_config.py` (Terraform text), add:
- `test_plan_a_cloudfront_sends_security_headers`: the policy has HSTS with `max_age_sec >= 31536000`, no `content_security_policy`, and is attached to both cache behaviours.
- `test_plan_b_headers_policy_has_hsts`.
- `test_default_security_group_allows_nothing`: the resource exists, with no `ingress` or `egress` blocks.
- `test_rds_copies_tags_to_snapshots`.
- `test_plan_b_bff_lambda_traces_with_xray`.
- `test_plan_b_ui_bucket_versioned_with_lifecycle`.

- [ ] **Step 2: Run them and see them fail**

Run: `.venv/bin/python -m pytest -q tests/test_ci_workflows.py tests/test_gateway_config.py`
Expected: the new tests fail.

- [ ] **Step 3: Implement the fixes, the config, the inline skips and the job**

- The job `iac`:
  - `bridgecrewio/checkov-action@<pin>` with `directory: deploy`, `framework: terraform`,
    `config_file: .checkov.yaml`, `quiet: true`, and `output_format: cli,sarif`;
  - then `upload-sarif` (category `checkov`, `if: always()`);
  - job permissions `contents: read` and `security-events: write`.

- [ ] **Step 4: Verify**

1. Run: `.venv/bin/python -m pytest -q` — Expected: all pass.
2. Run the local HCL reference check on `deploy/ecs` and `deploy/agentcore`
   (`$CLAUDE_JOB_DIR/tmp/tfrefs.py`) — Expected: OK.
3. Run Checkov locally with `docker create` and `-d /tf --framework terraform --config-file
   /tf/.checkov.yaml`, then `docker cp deploy` and `.checkov.yaml`, then `docker start -a`.
   Expected: `failed checks: 0`.

- [ ] **Step 5: Commit**

Commit "CI: Checkov on Terraform; fix headers, default SG, snapshot tags, Lambda tracing, UI
bucket; reasoned skips".

### Task 4: Image scanning (Trivy), SBOM and SARIF, with the image fixes

**Files:**
- Modify: `.github/workflows/ci.yml`, `Dockerfile`, `deploy/ecs/gateway/Dockerfile`
- Create (only if a fix can't land): `.trivyignore.yaml`
- Test: `tests/test_ci_workflows.py`, `tests/test_gateway_config.py`

**Interfaces:**
- Consumes: `_workflows()` from Task 1.

- [ ] **Step 1: Write the failing tests**

```python
def test_images_job_scans_all_three_images_and_fails_on_fixable_highs():
    job = _workflows()["ci.yml"]["jobs"]["images"]
    files = {i["dockerfile"] for i in job["strategy"]["matrix"]["include"]}
    assert files == {"Dockerfile", "Dockerfile.agentcore", "deploy/ecs/gateway/Dockerfile"}
    scan = next(s for s in job["steps"] if "trivy-action" in s.get("uses", "") and s["with"].get("exit-code") == "1")
    assert scan["with"]["severity"] == "HIGH,CRITICAL" and scan["with"]["ignore-unfixed"] is True
    assert job["runs-on"] == "ubuntu-24.04-arm"  # native arm64 builds, same as the deploys

def test_trivy_ignores_expire_within_60_days():
    path = Path(".trivyignore.yaml")
    if not path.exists():
        return
    for entry in yaml.safe_load(path.read_text())["vulnerabilities"]:
        assert entry["statement"] and date.fromisoformat(str(entry["expired_at"])) <= date.today() + timedelta(days=60)
```

In `tests/test_gateway_config.py`, add
`test_gateway_image_patches_os_packages_then_drops_root`. The gateway Dockerfile must contain
`apk upgrade --no-cache` before the final `USER 10001:10001`.

- [ ] **Step 2: Run them and see them fail**

Run: `.venv/bin/python -m pytest -q tests/test_ci_workflows.py tests/test_gateway_config.py -k "images or trivy or patches"`
Expected: 2 failed (the ignore-file test passes vacuously).

- [ ] **Step 3: Implement**

- The job `images`:
  - matrix `include` over `app` (Dockerfile, context `.`), `agent` (Dockerfile.agentcore,
    context `.`) and `gateway` (deploy/ecs/gateway/Dockerfile, context `deploy/ecs/gateway`);
  - `docker/setup-buildx-action`, then `build-push-action` with `load: true`, `push: false`,
    `tags: tripmate-<name>:ci`;
  - Trivy twice: SARIF with `exit-code: "1"` (gating), then CycloneDX SBOM with `exit-code: "0"`;
  - `upload-sarif` (category `trivy-<name>`, `if: always()`) and `upload-artifact` for
    `sbom-<name>`;
  - job permissions `contents: read` and `security-events: write`.
- **App Dockerfile:** upgrade `setuptools>=78.1.1` in the existing pip layer.
- **Gateway Dockerfile:**
  - `USER root`, then `RUN apk upgrade --no-cache`, then upgrade `pypdf>=7.2.0` inside
    `/app/.venv` (use the image's `uv` or `pip`, whichever exists), then `USER 10001:10001`.
  - If the `pypdf` upgrade breaks LiteLLM in Step 4's smoke test, drop that upgrade and add one
    `.trivyignore.yaml` entry: the CVE, `paths`, a statement, and `expired_at` 30 days out.
    Record a `Ruling:`.

- [ ] **Step 4: Verify**

1. Run: `.venv/bin/python -m pytest -q` — Expected: all pass.
2. Rebuild the three images locally (arm64). Scan each with Trivy, with the CA copied in, using
   `--ignore-unfixed --severity HIGH,CRITICAL --exit-code 1`. Expected: exit 0 for all three.
3. Gateway smoke: run the image with Postgres (as in the gateway plan's rehearsal).
   Expected: `/health/liveliness` returns 200 within 2 minutes, and the log shows no import or
   migration errors.

- [ ] **Step 5: Commit**

Commit "CI: Trivy image gate with SBOM and SARIF; patch the app's setuptools and the gateway's
OS packages".

### Task 5: ISSUES.md, README and the CI diagram

**Files:**
- Create: `ISSUES.md`
- Modify: `README.md`, `cloud/architecture.py`, `cloud/steps.py`, `cloud/details.py`; regenerated
  `cloud/out/*`, `TRIPMATE-ARCHITECTURE.html`

- [ ] **Step 1: Write `ISSUES.md`**

Write the 13 entries listed in the spec's Phase 1. Each entry has these fields: problem, root
cause, fix, lesson. Include real numbers and file paths, and no account IDs.

- [ ] **Step 2: README**

Add a "CI security gates" subsection:
- one line per job;
- where findings show up (Security → Code scanning, and the SBOM artifact);
- how exceptions work (Checkov reasons, Trivy expiry).

Link `ISSUES.md`. Update the test count everywhere it appears. The count comes from
`pytest -q --co | tail -1`.

- [ ] **Step 3: Diagram**

In the quality tab (`tripmate-06-quality`), add CI nodes for gitleaks, Checkov, Trivy + SBOM and
actionlint next to pytest, ruff/mypy and pip-audit. Update the step text and the node details.
Then run `cloud/architecture.py` and `cloud/build_cloud.py`.
Expected: "rendered 7 diagrams" and "wrote TRIPMATE-ARCHITECTURE.html".

- [ ] **Step 4: Verify**

Run: `.venv/bin/ruff check . && .venv/bin/mypy && .venv/bin/python -m pytest -q`, plus the
Postgres run (`TRIPMATE_TEST_PG=...?sslmode=disable`).
Expected: all green.

- [ ] **Step 5: Commit, PR, CI, review, merge**

- Commit "Docs: ISSUES.md, CI security gates in the README and the diagram".
- Push the branch and open a PR. CI must be green, including the 4 new jobs.
- Run the final whole-branch review.
- Then fast-forward `main`, as with the earlier PRs.
