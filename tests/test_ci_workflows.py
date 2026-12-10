"""Static checks of .github/ (workflows and Dependabot configuration).

These read the files only. They cannot prove a workflow RUNS on GitHub (only a real run proves
that); they catch the mistakes that can be caught without one: excess permissions, script
injection, jobs that can fail silently, and commands or files that do not exist.
"""

import json
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]

# The test image (Dockerfile target "test") has the application and tests but not .github/.
if not (ROOT / ".github").exists():
    pytest.skip("workflow files are not part of the test image; run these checks on the host", allow_module_level=True)

WORKFLOWS = {name: ROOT / ".github" / "workflows" / f"{name}.yml" for name in ("ci", "release")}


def _load(name: str) -> dict:
    return yaml.safe_load(WORKFLOWS[name].read_text())


def _triggers(workflow: dict) -> dict:
    # PyYAML reads the bare key `on` as the boolean True.
    return workflow.get("on") or workflow.get(True)


def _steps(workflow: dict):
    for job_name, job in workflow["jobs"].items():
        for step in job.get("steps", []):
            yield job_name, step


@pytest.fixture(scope="module")
def ci() -> dict:
    return _load("ci")


@pytest.fixture(scope="module")
def release() -> dict:
    return _load("release")


def test_workflow_files_exist_and_parse():
    for path in WORKFLOWS.values():
        assert isinstance(yaml.safe_load(path.read_text()), dict), path
    assert (ROOT / ".github" / "dependabot.yml").exists()


@pytest.mark.parametrize("name", sorted(WORKFLOWS))
def test_default_token_is_read_only(name):
    assert _load(name)["permissions"] == {"contents": "read"}


@pytest.mark.parametrize("name", sorted(WORKFLOWS))
def test_untrusted_pull_request_code_never_runs_with_privileges(name):
    workflow = _load(name)
    assert "pull_request_target" not in _triggers(workflow)
    # ...nor mentioned anywhere outside comments (a mention in a comment explaining why not is fine)
    code = "\n".join(line for line in WORKFLOWS[name].read_text().splitlines() if not line.lstrip().startswith("#"))
    assert "pull_request_target" not in code


def test_ci_triggers(ci):
    triggers = _triggers(ci)
    assert {"pull_request", "push", "workflow_dispatch", "workflow_call"} <= set(triggers)
    assert triggers["push"]["branches"] == ["main"]


def test_release_runs_only_for_version_tags(release):
    triggers = _triggers(release)
    assert set(triggers) == {"push"}
    assert "branches" not in triggers["push"]
    (pattern,) = triggers["push"]["tags"]
    assert pattern.startswith("v")


def test_only_the_release_publishing_job_can_write_packages(ci, release):
    for job in ci["jobs"].values():
        assert "permissions" not in job or "write" not in json.dumps(job["permissions"])
    writers = [n for n, j in release["jobs"].items() if "write" in json.dumps(j.get("permissions", {}))]
    assert writers == ["publish-backend-image"]
    assert release["jobs"]["publish-backend-image"]["permissions"] == {"contents": "read", "packages": "write"}


def test_no_custom_secrets_are_used():
    for name, path in WORKFLOWS.items():
        used = set(re.findall(r"\$\{\{\s*secrets\.([A-Za-z0-9_]+)", path.read_text()))
        assert used <= {"GITHUB_TOKEN"}, f"{name} uses secrets {sorted(used)}"


@pytest.mark.parametrize("name", sorted(WORKFLOWS))
def test_no_failure_is_swallowed(name):
    text = WORKFLOWS[name].read_text()
    assert "continue-on-error" not in text
    assert "|| true" not in text


def test_every_job_has_a_timeout(ci, release):
    for workflow in (ci, release):
        for name, job in workflow["jobs"].items():
            if "uses" not in job:  # a job that calls a reusable workflow cannot set one
                assert "timeout-minutes" in job, name


def test_the_final_gate_depends_on_every_job_and_always_runs(ci):
    jobs = ci["jobs"]
    assert jobs["result"]["if"] == "always()"
    assert set(jobs["result"]["needs"]) == set(jobs) - {"result"}
    for workflow in (ci,):
        for name, job in workflow["jobs"].items():
            for needed in (job.get("needs") or []):
                assert needed in workflow["jobs"], (name, needed)


def test_release_publishes_only_after_the_full_ci(release):
    assert release["jobs"]["verify"]["uses"] == "./.github/workflows/ci.yml"
    assert (ROOT / ".github" / "workflows" / "ci.yml").exists()
    assert release["jobs"]["publish-backend-image"]["needs"] == "verify"


def test_actions_are_first_party_and_versioned():
    for name, path in WORKFLOWS.items():
        for used in re.findall(r"^\s*(?:-\s*)?uses:\s*(\S+)", path.read_text(), re.MULTILINE):
            if used.startswith("./"):
                assert (ROOT / used[2:]).exists(), used
                continue
            assert used.startswith("actions/"), f"{name}: third-party action {used} needs review and a SHA pin"
            version = used.split("@", 1)[1]
            assert version not in {"main", "master", "latest"} and re.match(r"v\d", version), used


@pytest.mark.parametrize("name", sorted(WORKFLOWS))
def test_untrusted_input_is_never_interpolated_into_shell_code(name):
    unsafe = re.compile(r"\$\{\{[^}]*(github\.event|head_ref|ref_name|inputs\.|secrets\.)[^}]*\}\}")
    for job, step in _steps(_load(name)):
        run = step.get("run", "")
        assert not unsafe.search(run), f"{name}/{job}: pass it through env: instead\n{run}"


def test_artifacts_have_a_bounded_retention(ci):
    uploads = [s for _, s in _steps(ci) if str(s.get("uses", "")).startswith("actions/upload-artifact")]
    assert len(uploads) == 2
    for step in uploads:
        assert 1 <= int(step["with"]["retention-days"]) <= 30
        assert step.get("if") == "always()"  # reports matter most when the job failed


def test_concurrency(ci, release):
    assert "pull_request" in ci["concurrency"]["cancel-in-progress"]  # only PR runs are cancelled
    assert release["concurrency"]["cancel-in-progress"] is False


def test_no_cloud_deployment_or_orchestration_is_present():
    for path in WORKFLOWS.values():
        text = path.read_text().lower()
        for banned in ("aws-actions", "aws_access_key", "aws_secret", "kubectl", "helm ", "terraform", "ssh "):
            assert banned not in text, banned


def test_no_latest_image_tag_is_published():
    assert ":latest" not in WORKFLOWS["release"].read_text()


def test_every_repository_file_a_command_mentions_exists(ci, release):
    runs = "\n".join(s.get("run", "") for w in (ci, release) for _, s in _steps(w))
    paths = set(re.findall(r"\b((?:scripts|tests)/[\w./-]+\.(?:py|sh))\b", runs))
    paths |= set(re.findall(r"\b(requirements[\w-]*\.txt)\b", runs))
    paths |= {m.replace(".", "/") + ".py" for m in re.findall(r"python -m (scripts\.\w+)", runs)}
    assert {"scripts/scan_secrets.py", "scripts/verify_docker.sh", "tests/test_n8n_workflows.py"} <= paths
    for path in sorted(paths):
        assert (ROOT / path).exists(), path


def test_commands_match_the_real_project_configuration(ci):
    package = json.loads((ROOT / "frontend" / "package.json").read_text())
    runs = {name: "\n".join(s.get("run", "") for _, s in _steps({"jobs": {name: job}})) for name, job in ci["jobs"].items()}
    assert "npm test" in runs["frontend"] and "test" in package["scripts"]
    assert "npm run build" in runs["frontend"] and "build" in package["scripts"]
    assert ci["jobs"]["frontend"]["defaults"]["run"]["working-directory"] == "frontend"

    compose = yaml.safe_load((ROOT / "compose.yaml").read_text())
    for service, image in (("backend", "itsm-ai-agent-backend:local"), ("frontend", "itsm-ai-agent-frontend:local")):
        assert compose["services"][service]["image"] == image
        assert image in runs["docker"]


def test_tool_versions_match_the_docker_images(ci):
    dockerfile = (ROOT / "Dockerfile").read_text()
    frontend = (ROOT / "frontend" / "Dockerfile").read_text()
    assert f"ARG PYTHON_VERSION={ci['env']['PYTHON_VERSION']}" in dockerfile
    assert f"ARG NODE_VERSION={ci['env']['NODE_VERSION']}" in frontend


def test_ci_database_matches_what_the_tests_require(ci):
    backend = ci["jobs"]["backend"]
    service = backend["services"]["postgres"]
    assert service["env"]["POSTGRES_DB"].endswith("_test")  # tests/conftest.py refuses any other name
    assert backend["env"]["TEST_DATABASE_URL"].rstrip("/").endswith("/" + service["env"]["POSTGRES_DB"])
    assert "--health-cmd" in service["options"]
    # the major version compose.yaml defaults to (POSTGRES_IMAGE:-postgres:16-alpine)
    assert "postgres:16" in (ROOT / "compose.yaml").read_text()
    assert service["image"].startswith("postgres:16")


def test_backend_job_runs_the_whole_suite_with_a_mock_ai(ci):
    run = next(s["run"] for _, s in _steps({"jobs": {"b": ci["jobs"]["backend"]}}) if s.get("run", "").startswith("pytest"))
    assert run.split()[0] == "pytest" and "--ignore" not in run and "--deselect" not in run and "-k " not in run
    env_text = json.dumps(ci["jobs"]["backend"])
    assert "API_KEY" not in env_text  # no AI provider credential is available to the tests


def test_the_n8n_job_needs_no_application_or_database(ci):
    run = next(s["run"] for _, s in _steps({"jobs": {"n8n": ci["jobs"]["n8n"]}}) if s.get("run", "").startswith("pytest"))
    assert "--noconftest" in run and "tests/test_n8n_workflows.py" in run
    assert "services" not in ci["jobs"]["n8n"]


def test_evaluation_gate_cannot_be_hidden_by_a_pipe(ci):
    for _, step in _steps(ci):
        if "| tee" in step.get("run", ""):
            assert step.get("shell") == "bash", "a pipe needs the explicit bash shell (pipefail) so failures are not masked"
    evaluation = next(s for _, s in _steps({"jobs": {"e": ci["jobs"]["evaluation"]}}) if "run_evaluation" in s.get("run", "") and "tee" in s["run"])
    assert "--mode deterministic" in evaluation["run"]
    assert "--check-regression" in evaluation["run"]
    assert "API_KEY" not in json.dumps(ci["jobs"]["evaluation"])


def test_docker_job_creates_masked_throwaway_secrets_and_cleans_up(ci):
    steps = ci["jobs"]["docker"]["steps"]
    secret_step = next(s for s in steps if "Create throwaway secrets" in s.get("name", ""))
    assert "::add-mask::" in secret_step["run"] and "POSTGRES_PASSWORD" in secret_step["run"] and "N8N_ENCRYPTION_KEY" in secret_step["run"]
    assert steps[-1]["if"] == "always()" and "down" in steps[-1]["run"]
    assert any(s.get("if") == "failure()" and "logs" in s["run"] for s in steps)


def test_dependabot_covers_the_ecosystems_in_use():
    config = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text())
    covered = {(u["package-ecosystem"], u["directory"]) for u in config["updates"]}
    assert {("github-actions", "/"), ("pip", "/"), ("npm", "/frontend")} <= covered
