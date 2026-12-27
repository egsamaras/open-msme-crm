"""The repository's automation files: GitHub workflows, Dependabot, and the api image's start-up.
These guard the controls themselves (least-privilege tokens, the coverage gate, blocking audits,
no demo seed outside development), not the YAML layout."""

import datetime as dt
import importlib.util
import os
import re
import stat
import subprocess
import tomllib
from fnmatch import fnmatch
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"


def _load(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), path
    # YAML 1.1 reads the bare key `on` as True.
    if True in data:
        data["on"] = data.pop(True)
    return data


def _workflow(name: str) -> dict[str, Any]:
    return _load(WORKFLOWS / name)


def _script(name: str) -> ModuleType:
    """A stdlib script from .github/scripts, imported by path (it is not a package)."""
    path = ROOT / ".github" / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"gh_script_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    steps = job["steps"]
    assert isinstance(steps, list)
    return steps


def test_every_workflow_parses_and_defaults_to_read_only() -> None:
    names = sorted(p.name for p in WORKFLOWS.glob("*.yml"))
    assert names == ["ci.yml", "codeql.yml", "release.yml"]
    for name in names:
        wf = _workflow(name)
        assert wf["permissions"] == {"contents": "read"}, name
        assert wf["jobs"], name


def test_only_the_release_jobs_that_need_it_can_write() -> None:
    writers: dict[str, dict[str, str]] = {}
    for path in WORKFLOWS.glob("*.yml"):
        for job_name, job in _load(path)["jobs"].items():
            perms = job.get("permissions", {})
            writes = {k: v for k, v in perms.items() if v == "write"}
            if writes:
                writers[f"{path.name}:{job_name}"] = writes
    assert writers == {
        "codeql.yml:analyze": {"security-events": "write"},
        "release.yml:images": {"packages": "write"},
        "release.yml:release": {"contents": "write"},
    }


def test_release_runs_on_version_tags_or_by_hand_and_checks_before_publishing() -> None:
    wf = _workflow("release.yml")
    assert wf["on"] == {"push": {"tags": ["v*"]}, "workflow_dispatch": None}
    jobs = wf["jobs"]
    assert jobs["images"]["needs"] == "verify"
    assert jobs["release"]["needs"] == ["verify", "images"]
    verify = "\n".join(str(s.get("run", "")) for s in _steps(jobs["verify"]))
    assert "backend/pyproject.toml" in verify
    assert '"$GITHUB_REF_NAME" != "v$version"' in verify
    assert ".github/scripts/changelog_section.py" in verify
    assert "diff -u ../frontend/openapi.json" in verify


PUSH_ONLY = "github.event_name == 'push'"
DRY_ONLY = "github.event_name != 'push'"

# In the jobs that hold write tokens, the only steps a dry run may run. Any other step there must
# be gated on PUSH_ONLY, so a new publishing step fails this test until it is gated.
DRY_RUN_STEPS = {
    "images": [
        "actions/checkout",
        "Image name (GHCR needs a lower-case owner)",
        "docker/setup-buildx-action",
        "docker/login-action",
        "docker/metadata-action",
        "docker/build-push-action",
    ],
    "release": ["actions/download-artifact", "The release files arrived (dry run)"],
}


def _label(step: dict[str, Any]) -> str:
    return str(step.get("name") or str(step.get("uses", "")).split("@")[0])


def test_a_release_dry_run_publishes_nothing() -> None:
    """A manual run (workflow_dispatch) is a dry run, on main only. It skips the main and CI
    checks and (through DRY_RUN) the tag comparison, and in the jobs that hold write tokens it
    runs only the steps listed above; build-push-action pushes only for a pushed tag."""
    jobs = _workflow("release.yml")["jobs"]

    def step(job: str, label: str) -> dict[str, Any]:
        found = [s for s in _steps(jobs[job]) if label in _label(s)]
        assert len(found) == 1, (job, label)
        return found[0]

    main_only = step("verify", "dry run runs only on main")
    assert main_only["if"] == DRY_ONLY
    assert '"$GITHUB_REF" != "refs/heads/main"' in main_only["run"]
    assert _steps(jobs["verify"]).index(main_only) == 1  # right after checkout
    assert step("verify", "The tagged commit is on main")["if"] == PUSH_ONLY
    assert step("verify", "Every CI job passed")["if"] == PUSH_ONLY
    tag = step("verify", "Tag matches")
    assert "if" not in tag  # it also outputs the version the release notes need
    assert tag["env"]["DRY_RUN"] == "${{ github.event_name != 'push' }}"
    assert '[ "$DRY_RUN" != "true" ] && [ "$GITHUB_REF_NAME" != "v$version" ]' in tag["run"]
    build = step("images", "docker/build-push-action")["with"]
    assert build["push"] == "${{ github.event_name == 'push' }}"
    assert "outputs" not in build and "load" not in build
    assert "if" not in step("verify", "actions/upload-artifact")

    for job, allowed in DRY_RUN_STEPS.items():
        for s in _steps(jobs[job]):
            label = _label(s)
            if label in allowed:
                if label == "The release files arrived (dry run)":
                    assert s["if"] == DRY_ONLY
                else:
                    assert "if" not in s, (job, label)
            else:
                assert s.get("if") == PUSH_ONLY, f"{job}: {label} must be gated on {PUSH_ONLY}"
        labels = [_label(s) for s in _steps(jobs[job])]
        assert all(a in labels for a in allowed), (job, allowed, labels)
    assert set(jobs) == {"verify", "images", "release"}


def test_scripts_named_in_workflows_exist() -> None:
    for path in WORKFLOWS.glob("*.yml"):
        for job in _load(path)["jobs"].values():
            for step in job.get("steps", []):
                for word in str(step.get("run", "")).split():
                    if word.startswith(".github/scripts/"):
                        assert (ROOT / word).is_file(), f"{path.name}: {word}"


def test_ci_keeps_the_coverage_gate_and_blocking_audits() -> None:
    jobs = _workflow("ci.yml")["jobs"]
    backend = {s.get("name", ""): s for s in _steps(jobs["backend"])}
    gate = backend["Coverage gate (financial_math at 100%)"]
    assert "app/services/financial_math.py" in gate["run"]
    assert "--fail-under=100" in gate["run"]
    assert "continue-on-error" not in gate
    assert "--cov=app " in backend["Tests"]["run"]

    steps = _steps(jobs["security"])
    blocking = [s.get("run", "") for s in steps if not s.get("continue-on-error")]
    runs = "\n".join(str(r) for r in blocking)
    assert "pip-audit --strict" in runs
    assert "--no-dev" in runs
    assert "npm audit --omit=dev --audit-level=high" in runs


def test_dependabot_covers_every_ecosystem() -> None:
    config = _load(ROOT / ".github" / "dependabot.yml")
    assert config["version"] == 2
    ecosystems = {u["package-ecosystem"] for u in config["updates"]}
    assert ecosystems == {"uv", "npm", "github-actions", "docker", "docker-compose"}
    for update in config["updates"]:
        assert update["schedule"]["interval"] == "weekly"
        assert update["open-pull-requests-limit"] == 5


def test_api_image_defaults_to_production() -> None:
    dockerfile = (ROOT / "backend" / "Dockerfile").read_text(encoding="utf-8")
    final_stage = dockerfile.rsplit("\nFROM ", 1)[1]
    assert "ENVIRONMENT=production" in final_stage


@pytest.fixture
def fake_tools(tmp_path: Path) -> tuple[Path, Path]:
    """Stand-ins for python, alembic and uvicorn that only record how they were called."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    for tool in ("python", "alembic", "uvicorn"):
        fake = bin_dir / tool
        fake.write_text(f'#!/bin/sh\necho "{tool} $*" >> "{log}"\n')
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    return bin_dir, log


def _start(
    bin_dir: Path, environment: str | None, **extra: str
) -> subprocess.CompletedProcess[str]:
    env = {"PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin", **extra}
    if environment is not None:
        env["ENVIRONMENT"] = environment
    return subprocess.run(
        ["sh", str(ROOT / "backend" / "docker-entrypoint.sh")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("environment", "seeds"),
    [("development", True), ("production", False), ("test", False), (None, False)],
)
def test_entrypoint_seeds_demo_data_only_in_development(
    fake_tools: tuple[Path, Path], environment: str | None, seeds: bool
) -> None:
    bin_dir, log = fake_tools
    result = _start(bin_dir, environment)
    assert result.returncode == 0, result.stderr
    calls = log.read_text().splitlines()
    # The database is created only in development (anywhere else the role may not reach the
    # `postgres` maintenance database), always before migrating.
    expected = ["python -m app.db.create"] if seeds else []
    assert calls[: len(expected) + 1] == [*expected, "alembic upgrade head"]
    assert ("python -m app.db.create" in calls) is seeds
    assert ("python -m app.db.seed --if-empty" in calls) is seeds
    assert calls[-1].startswith("uvicorn app.main:app ")
    if not seeds:
        assert "not seeding" in result.stdout


@pytest.mark.parametrize(
    ("environment", "create", "creates"),
    [("production", "true", True), ("development", "false", False)],
)
def test_create_database_overrides_the_create_step(
    fake_tools: tuple[Path, Path], environment: str, create: str, creates: bool
) -> None:
    bin_dir, log = fake_tools
    result = _start(bin_dir, environment, CREATE_DATABASE=create)
    assert result.returncode == 0, result.stderr
    assert ("python -m app.db.create" in log.read_text().splitlines()) is creates


def test_a_create_database_value_that_is_not_a_boolean_stops_the_start(
    fake_tools: tuple[Path, Path],
) -> None:
    bin_dir, log = fake_tools
    result = _start(bin_dir, "development", CREATE_DATABASE="yes")
    assert result.returncode == 2 and "CREATE_DATABASE" in result.stderr
    assert not log.exists() or log.read_text() == ""


@pytest.mark.parametrize(("allowed", "expected"), [(None, "127.0.0.1,::1"), ("*", "*")])
def test_entrypoint_trusts_forwarded_headers_only_from_forwarded_allow_ips(
    fake_tools: tuple[Path, Path], allowed: str | None, expected: str
) -> None:
    """Run on its own the image trusts only itself, so no client can pick its address."""
    bin_dir, log = fake_tools
    env = {"PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin"}
    if allowed is not None:
        env["FORWARDED_ALLOW_IPS"] = allowed
    result = subprocess.run(
        ["sh", str(ROOT / "backend" / "docker-entrypoint.sh")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    uvicorn = log.read_text().splitlines()[-1]
    assert uvicorn.endswith(f"--proxy-headers --forwarded-allow-ips {expected}"), uvicorn


def test_nginx_overwrites_the_client_address_and_logs_no_query_string() -> None:
    conf = (ROOT / "frontend" / "nginx.conf").read_text(encoding="utf-8")
    locations = re.findall(r"location [^{]*\{(.*?)\n    \}", conf, flags=re.S)
    proxied = [body for body in locations if "proxy_pass" in body]
    assert len(proxied) == 2
    for body in proxied:
        assert "proxy_set_header X-Forwarded-For $remote_addr;" in body
        assert "proxy_set_header X-Request-ID $request_id;" in body
    log_format = conf.split("log_format crm", 1)[1].split(";", 1)[0]
    assert "$request " not in log_format and "$request_uri" not in log_format
    assert "$http_referer" not in log_format and "$http_user_agent" not in log_format
    assert "rid=$request_id" in log_format
    assert "access_log /var/log/nginx/access.log crm;" in conf
    # Request errors end with the request line (query string included), so the server block
    # writes only emerg-level errors; start-up errors still reach the image's main error log.
    assert "error_log /var/log/nginx/error.log emerg;" in conf


def test_codeql_has_no_path_filters() -> None:
    """A skipped workflow leaves its required checks pending and blocks the PR."""
    on = _workflow("codeql.yml")["on"]
    for event in ("push", "pull_request"):
        trigger = on[event] or {}
        assert "paths" not in trigger and "paths-ignore" not in trigger, event


def test_dependabot_keeps_nginx_on_the_stable_line() -> None:
    """nginx stable minors are even and mainline minors odd, so minor bumps are made by hand."""
    config = _load(ROOT / ".github" / "dependabot.yml")
    [docker] = [u for u in config["updates"] if u["package-ecosystem"] == "docker"]
    [rule] = [r for r in docker["ignore"] if r["dependency-name"] == "nginxinc/nginx-unprivileged"]
    assert set(rule["update-types"]) >= {
        "version-update:semver-major",
        "version-update:semver-minor",
    }


def test_compose_api_trusts_nginx_only_because_it_publishes_no_port() -> None:
    api = _load(ROOT / "docker-compose.yml")["services"]["api"]
    assert api["environment"]["FORWARDED_ALLOW_IPS"] == "*"
    assert "ports" not in api


def test_api_image_sends_the_cookie_secure_by_default() -> None:
    dockerfile = (ROOT / "backend" / "Dockerfile").read_text(encoding="utf-8")
    final_stage = dockerfile.rsplit("\nFROM ", 1)[1]
    assert "COOKIE_SECURE=true" in final_stage


@pytest.mark.parametrize("name", ["ci.yml", "codeql.yml", "release.yml"])
def test_every_workflow_pins_actions_to_commits(name: str) -> None:
    """A tag can be moved to other code; a commit cannot. The version comment is for Dependabot."""
    for job_name, job in _workflow(name)["jobs"].items():
        for step in job.get("steps", []):
            if "uses" in step:
                assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", step["uses"]), (
                    f"{name}:{job_name}: {step['uses']}"
                )
    for line in (WORKFLOWS / name).read_text(encoding="utf-8").splitlines():
        if re.search(r"uses: \S+@[0-9a-f]{40}", line):
            assert re.search(r"# v\d+\.\d+\.\d+$", line), line


def test_release_needs_green_ci_on_main() -> None:
    jobs = _workflow("release.yml")["jobs"]
    verify = "\n".join(str(s.get("run", "")) for s in _steps(jobs["verify"]))
    assert 'merge-base --is-ancestor "$GITHUB_SHA" origin/main' in verify
    assert ".github/scripts/ci_passed.py" in verify


def test_ci_passed_requires_every_ci_job() -> None:
    ci_passed = _script("ci_passed")
    ci_yml = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
    jobs = _workflow("ci.yml")["jobs"]
    expected = [job.get("name", key) for key, job in jobs.items()]
    assert ci_passed.required_checks(ci_yml) == expected
    assert set(expected) >= {"backend", "frontend", "security", "e2e", "docker-demo"}


def test_ci_passed_counts_only_the_latest_run_of_each_check() -> None:
    failures = _script("ci_passed").failures
    ok = {"status": "completed", "conclusion": "success"}
    runs = [
        {"name": "a", "status": "completed", "conclusion": "failure", "started_at": "T1"},
        {"name": "a", **ok, "started_at": "T2"},  # a re-run replaces the failure
        {"name": "b", "status": "in_progress", "conclusion": None, "started_at": "T1"},
    ]
    problems = failures(["a", "b", "c"], runs)
    assert len(problems) == 2
    assert problems[0].startswith("b: still in_progress")
    assert problems[1] == "c: no CI run for this commit"
    assert failures(["a"], runs) == []


def _audit(*vias: dict[str, Any]) -> dict[str, Any]:
    return {"auditReportVersion": 2, "vulnerabilities": {"pkg": {"via": list(vias)}}}


HIGH = {
    "name": "pkg",
    "severity": "high",
    "title": "Bad thing",
    "url": "https://github.com/advisories/GHSA-aaaa-bbbb-cccc",
}


def test_npm_audit_gate_blocks_an_unwaived_high_advisory() -> None:
    gate = _script("npm_audit_gate")
    today = dt.date(2026, 6, 1)
    assert gate.blocking_advisories(_audit(HIGH)) == {"GHSA-aaaa-bbbb-cccc": "pkg: Bad thing"}
    assert gate.blocking_advisories(_audit({**HIGH, "severity": "moderate"}, "other")) == {}
    [problem] = gate.problems(_audit(HIGH), {}, today)
    assert "GHSA-aaaa-bbbb-cccc" in problem and "not waived" in problem
    waived = gate.parse_waivers("# note\n\nGHSA-aaaa-bbbb-cccc  2026-07-01  no fix yet\n")
    assert waived == {"GHSA-aaaa-bbbb-cccc": dt.date(2026, 7, 1)}
    assert gate.problems(_audit(HIGH), waived, today) == []


def test_npm_audit_gate_fails_an_expired_waiver_a_bad_line_and_an_npm_error() -> None:
    gate = _script("npm_audit_gate")
    expired = {"GHSA-aaaa-bbbb-cccc": dt.date(2026, 5, 31)}
    [problem] = gate.problems(_audit(HIGH), expired, dt.date(2026, 6, 1))
    assert "due for review on 2026-05-31" in problem
    with pytest.raises(ValueError, match="waiver line 1"):
        gate.parse_waivers("GHSA-aaaa-bbbb-cccc  soon  typo\n")
    with pytest.raises(ValueError, match="did not produce a report"):
        gate.blocking_advisories({"error": {"code": "ENOLOCK"}})


def test_the_committed_npm_waivers_parse() -> None:
    gate = _script("npm_audit_gate")
    gate.parse_waivers((ROOT / ".github" / "npm-audit-waivers.txt").read_text(encoding="utf-8"))


def test_dependabot_uses_its_own_labels_and_groups_only_minor_and_patch() -> None:
    config = _load(ROOT / ".github" / "dependabot.yml")
    for update in config["updates"]:
        assert "labels" not in update, update["package-ecosystem"]
        for group in update.get("groups", {}).values():
            assert group["update-types"] == ["minor", "patch"]


def test_ci_also_runs_weekly_so_the_audits_see_new_advisories() -> None:
    on = _workflow("ci.yml")["on"]
    assert on["schedule"] and all("cron" in s for s in on["schedule"])
    assert "workflow_dispatch" in on


def test_dependabot_uv_groups_split_dev_tools_by_name() -> None:
    """uv updates do not support `dependency-type`, so the dev tools are grouped by name, and no
    runtime dependency may match a dev pattern."""
    config = _load(ROOT / ".github" / "dependabot.yml")
    [uv] = [u for u in config["updates"] if u["package-ecosystem"] == "uv"]
    groups = uv["groups"]
    for group in groups.values():
        assert "dependency-type" not in group
    dev_patterns = groups["python-dev"]["patterns"]
    assert groups["python-minor-patch"]["exclude-patterns"] == dev_patterns
    pyproject = tomllib.loads((ROOT / "backend" / "pyproject.toml").read_text(encoding="utf-8"))

    def name(requirement: str) -> str:
        return re.split(r"[\[<>=!~ ;]", requirement, maxsplit=1)[0].lower()

    runtime = [name(r) for r in pyproject["project"]["dependencies"]]
    dev = [name(r) for r in pyproject["dependency-groups"]["dev"]]
    assert not [r for r in runtime if any(fnmatch(r, p) for p in dev_patterns)]
    grouped = {d for d in dev if any(fnmatch(d, p) for p in dev_patterns)}
    assert {"pytest", "ruff", "mypy"} <= grouped


@pytest.mark.parametrize("dockerfile", ["backend/Dockerfile", "frontend/Dockerfile"])
def test_base_images_are_pinned_by_digest(dockerfile: str) -> None:
    text = (ROOT / dockerfile).read_text(encoding="utf-8")
    froms = re.findall(r"^FROM (\S+)", text, flags=re.M)
    assert froms
    for image in froms:
        assert re.fullmatch(r"[\w./-]+:[\w.-]+@sha256:[0-9a-f]{64}", image), image


def test_web_image_takes_its_api_upstream_from_the_environment() -> None:
    dockerfile = (ROOT / "frontend" / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY nginx.conf /etc/nginx/templates/default.conf.template" in dockerfile
    assert "ENV API_UPSTREAM=api:8000" in dockerfile
    conf = (ROOT / "frontend" / "nginx.conf").read_text(encoding="utf-8")
    assert conf.count("proxy_pass http://${API_UPSTREAM};") == 2
    assert "http://api:8000" not in conf


def test_compose_demo_creates_its_database_and_names_the_api_upstream() -> None:
    services = _load(ROOT / "docker-compose.yml")["services"]
    assert services["api"]["environment"]["CREATE_DATABASE"] == "true"
    assert services["web"]["environment"]["API_UPSTREAM"] == "api:8000"
