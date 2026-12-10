"""Static checks of the Docker setup (Dockerfiles, compose.yaml, env and ignore files).

These read the files only. They do NOT build an image or start a container, so they cannot
prove the stack runs; they catch configuration mistakes that would otherwise only show up
when it does not start (wrong setting names, a published database port, a secret in a file).
"""

import ast
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]

# The test image (Dockerfile target "test") contains the application and its tests, not the Docker
# files themselves, so these checks only make sense in a repository checkout: run them with plain
# `pytest` on the host.
if not (ROOT / "compose.yaml").exists():
    pytest.skip("Docker files are not part of the test image; run these checks on the host", allow_module_level=True)
RUNNING_SERVICES = ["database", "backend", "frontend", "n8n"]
# SLACK_WEBHOOK_URL is a secret (anyone holding it can post to the channel). N8N_NOTIFY_WEBHOOK_URL is
# n8n's own internal address, protected by its X-Webhook-Key, so it is not matched here.
SECRET_WORDS = ("PASSWORD", "KEY", "SECRET", "TOKEN", "SLACK_WEBHOOK")


@pytest.fixture(scope="module")
def compose() -> dict:
    return yaml.safe_load((ROOT / "compose.yaml").read_text())


def _env(service: dict) -> dict:
    env = service.get("environment", {})
    assert isinstance(env, dict), "write environment as a mapping so it can be checked"
    return {k: str(v) for k, v in env.items()}


def _settings_env_names() -> set[str]:
    """Environment names the backend reads: the field names of Settings, upper-cased."""
    tree = ast.parse((ROOT / "app" / "core" / "config.py").read_text())
    settings = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Settings")
    return {
        n.target.id.upper()
        for n in settings.body
        if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name)
    }


def _env_example() -> dict[str, str]:
    values = {}
    for line in (ROOT / ".env.example").read_text().splitlines():
        if line.strip() and not line.lstrip().startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values


def test_services_are_the_ones_the_project_needs(compose):
    assert set(compose["services"]) == set(RUNNING_SERVICES) | {"backend-test"}
    assert compose["services"]["backend-test"]["profiles"] == ["test"]  # never started by `up`
    for banned in ("redis", "rabbitmq", "worker"):
        assert banned not in compose["services"]


def test_no_privileged_or_host_networking(compose):
    for name, service in compose["services"].items():
        assert not service.get("privileged"), name
        assert service.get("network_mode") != "host", name


def test_database_is_not_published_and_every_port_is_loopback_only(compose):
    assert "ports" not in compose["services"]["database"]
    for name, service in compose["services"].items():
        for port in service.get("ports", []):
            assert str(port).startswith("127.0.0.1:"), f"{name} publishes {port} on all interfaces"


def test_dependencies_wait_for_health_not_just_start(compose):
    for name, service in compose["services"].items():
        for dependency, spec in service.get("depends_on", {}).items():
            assert isinstance(spec, dict) and spec.get("condition") == "service_healthy", (name, dependency)
    assert "database" in compose["services"]["backend"]["depends_on"]
    assert "backend" in compose["services"]["frontend"]["depends_on"]
    assert "backend" in compose["services"]["n8n"]["depends_on"]


def test_every_running_service_has_a_healthcheck(compose):
    for name in RUNNING_SERVICES:
        assert "healthcheck" in compose["services"][name], name


def test_backend_healthcheck_uses_the_real_health_route(compose):
    test_cmd = " ".join(compose["services"]["backend"]["healthcheck"]["test"])
    assert "/health" in test_cmd
    assert '@router.get("/health")' in (ROOT / "app" / "api" / "routes" / "health.py").read_text()


def test_data_lives_in_named_volumes(compose):
    assert set(compose["volumes"]) == {"postgres_data", "n8n_data"}
    assert "postgres_data:/var/lib/postgresql/data" in compose["services"]["database"]["volumes"]
    assert "n8n_data:/home/node/.n8n" in compose["services"]["n8n"]["volumes"]


def test_backend_only_receives_settings_it_actually_reads(compose):
    unknown = set(_env(compose["services"]["backend"])) - _settings_env_names()
    assert not unknown, f"compose passes variables Settings does not define: {sorted(unknown)}"


def test_backend_reaches_the_database_by_service_name(compose):
    url = _env(compose["services"]["backend"])["DATABASE_URL"]
    assert "@database:5432/" in url
    assert "localhost" not in url and "127.0.0.1" not in url


def test_n8n_reaches_the_backend_by_service_name(compose):
    env = _env(compose["services"]["n8n"])
    assert env["FASTAPI_BASE_URL"] == "http://backend:8000"


def test_n8n_gets_every_variable_its_workflows_read(compose):
    used = set()
    for path in (ROOT / "n8n" / "workflows").glob("*.json"):
        used |= set(re.findall(r"\$env\.([A-Z][A-Z0-9_]*)", path.read_text()))
    assert used, "expected the workflows to read environment variables"
    missing = used - set(_env(compose["services"]["n8n"]))
    assert not missing, f"workflows read variables that n8n is not given: {sorted(missing)}"


def test_n8n_is_not_given_backend_or_database_secrets(compose):
    env = _env(compose["services"]["n8n"])
    for name in ("POSTGRES_PASSWORD", "DATABASE_URL", "LLM_API_KEY", "EMBEDDING_API_KEY", "INTEGRATION_API_KEY"):
        assert name not in env


def test_backend_is_not_given_n8n_secrets(compose):
    assert "N8N_ENCRYPTION_KEY" not in _env(compose["services"]["backend"])


def test_cors_origin_and_api_address_follow_the_published_ports(compose):
    assert "${FRONTEND_PORT" in _env(compose["services"]["backend"])["FRONTEND_ORIGIN"]
    build_args = compose["services"]["frontend"]["build"]["args"]
    assert "${BACKEND_PORT" in build_args["VITE_API_BASE_URL"]
    assert "backend:8000" not in build_args["VITE_API_BASE_URL"]  # a browser cannot resolve it


def test_compose_contains_no_literal_secrets(compose):
    for name, service in compose["services"].items():
        for key, value in _env(service).items():
            if any(word in key for word in SECRET_WORDS):
                assert "${" in value, f"{name}.{key} must come from the environment, not be written here"


def test_required_secrets_fail_loudly_when_unset(compose):
    assert "${POSTGRES_PASSWORD:?" in _env(compose["services"]["database"])["POSTGRES_PASSWORD"]
    assert "${N8N_ENCRYPTION_KEY:?" in _env(compose["services"]["n8n"])["N8N_ENCRYPTION_KEY"]


def test_every_compose_variable_is_documented_in_env_example(compose):
    used = set(re.findall(r"\$\{([A-Z][A-Z0-9_]*)", (ROOT / "compose.yaml").read_text()))
    documented = set(_env_example())
    assert not (used - documented), f"missing from .env.example: {sorted(used - documented)}"


def test_env_example_holds_no_secret_values():
    values = _env_example()
    for name in ("POSTGRES_PASSWORD", "N8N_ENCRYPTION_KEY", "SLACK_WEBHOOK_URL", "LLM_API_KEY",
                 "EMBEDDING_API_KEY", "INTEGRATION_API_KEY"):
        assert values[name] == "", f"{name} must be empty in .env.example"


@pytest.mark.parametrize("ignore_file", [".dockerignore", "frontend/.dockerignore"])
def test_dockerignore_keeps_secrets_and_dependencies_out(ignore_file):
    lines = {line.strip() for line in (ROOT / ignore_file).read_text().splitlines()}
    assert ".env" in lines
    if ignore_file == ".dockerignore":
        assert ".git" in lines
    else:
        assert "node_modules/" in lines


def test_gitignore_excludes_env():
    lines = {line.strip() for line in (ROOT / ".gitignore").read_text().splitlines()}
    assert ".env" in lines


def _dockerfile_stages(path: str) -> dict[str, list[str]]:
    stages: dict[str, list[str]] = {}
    current = None
    for raw in (ROOT / path).read_text().splitlines():
        line = raw.strip()
        match = re.match(r"FROM\s+\S+\s+AS\s+(\S+)", line, re.IGNORECASE)
        if match:
            current = match.group(1)
            stages[current] = []
        elif current and line and not line.startswith("#"):
            stages[current].append(line)
    return stages


def test_backend_runtime_image_runs_as_non_root_with_exec_form_cmd():
    runtime = _dockerfile_stages("Dockerfile")["runtime"]
    users = [line for line in runtime if line.startswith("USER ")]
    assert users and users[-1] != "USER root"
    cmd = [line for line in runtime if line.startswith("CMD ")][-1]
    assert cmd.startswith('CMD ["uvicorn"') and "0.0.0.0" in cmd  # exec form, container-reachable
    assert not any(line.startswith("COPY") and ".env" in line.split() for line in runtime)


def test_backend_runtime_image_has_no_test_or_dev_dependencies():
    stages = _dockerfile_stages("Dockerfile")
    text = "\n".join(stages["base"] + stages["runtime"])
    assert "requirements-dev" not in text and "tests" not in text
    assert any("requirements-dev" in line for line in stages["test"])


def test_frontend_runtime_image_is_static_and_unprivileged():
    stages = _dockerfile_stages("frontend/Dockerfile")
    runtime_from = next(
        line for line in (ROOT / "frontend" / "Dockerfile").read_text().splitlines()
        if re.match(r"FROM\s+\S+\s+AS\s+runtime", line)
    )
    assert "nginx-unprivileged" in runtime_from
    assert not any("npm" in line for line in stages["runtime"])


@pytest.mark.parametrize("path", ["Dockerfile", "frontend/Dockerfile"])
def test_dockerfiles_bake_in_no_secrets(path):
    for line in (ROOT / path).read_text().splitlines():
        if re.match(r"\s*(ENV|ARG)\s", line):
            name = line.split()[1].split("=")[0].upper()
            assert not any(word in name for word in ("PASSWORD", "SECRET", "TOKEN", "API_KEY")), line
