"""scripts/scan_secrets.py: it must catch recognisable secrets, ignore documented placeholders,
never print a full secret, and the repository itself must be clean.

Fake secrets are assembled at run time, so this file contains nothing the scanner would flag."""

import pytest

from scripts import scan_secrets

FAKE_SECRETS = {
    "Anthropic API key": "ANTHROPIC_KEY=" + "sk-ant-" + "a1B2c3D4" * 4,
    "OpenAI-style API key": "key = " + "sk-" + "Zz9Yy8Xx" * 5,
    "GitHub token": "token: " + "ghp_" + "Ab1Cd2Ef" * 5,
    "AWS access key id": "id " + "AKIA" + "ABCDEFGHIJKLMNOP",
    "Slack incoming webhook": "https://hooks.slack.com/services/" + "T" + "0" * 8 + "/B" + "0" * 8 + "/" + "x" * 24,
    "Slack token": "slack " + "xoxb-" + "1234567890-" + "abcdefghij",
    "Private key block": "-----BEGIN " + "RSA PRIVATE KEY-----",
    "Database URL with a password": "postgresql+psycopg://itsm:" + "S3cretPw99" + "@db:5432/itsm",
    "Secret-looking assignment": "N8N_ENCRYPTION_KEY=" + "9f8e7d6c5b4a3210" * 2,
}


@pytest.mark.parametrize("rule", sorted(FAKE_SECRETS))
def test_each_kind_of_secret_is_detected(rule):
    findings = scan_secrets.scan_text(FAKE_SECRETS[rule], "x.txt")
    assert [f.rule for f in findings] == [rule]


@pytest.mark.parametrize("rule", sorted(FAKE_SECRETS))
def test_a_finding_never_contains_the_secret(rule):
    text = FAKE_SECRETS[rule]
    secret_part = text.split("=")[-1].split(" ")[-1].split(":")[-1]
    rendered = scan_secrets.scan_text(text, "x.txt")[0].render()
    assert len(secret_part) < 12 or secret_part not in rendered


@pytest.mark.parametrize(
    "line",
    [
        "DATABASE_URL=postgresql+psycopg://USER:PASSWORD@localhost:5432/itsm",
        "DATABASE_URL: postgresql+psycopg://${POSTGRES_USER:-itsm}:${POSTGRES_PASSWORD}@database:5432/x",
        "N8N_ENCRYPTION_KEY: ${N8N_ENCRYPTION_KEY:?Set N8N_ENCRYPTION_KEY in .env}",
        "LLM_API_KEY=",
        "INTEGRATION_API_KEY=<random secret>",
        "POSTGRES_PASSWORD: ci_only_not_a_secret",
        "api_key = settings.llm_api_key.get_secret_value() if settings.llm_api_key else None",
    ],
)
def test_documented_placeholders_and_variable_references_are_not_flagged(line):
    assert scan_secrets.scan_text(line) == []


def test_the_ignore_marker_exempts_a_line():
    line = FAKE_SECRETS["AWS access key id"] + "  # scan-secrets: ignore"
    assert scan_secrets.scan_text(line) == []


def test_committed_env_files_are_flagged_but_env_example_is_not(tmp_path):
    (tmp_path / ".env").write_text("LLM_MODEL=something\n")
    (tmp_path / ".env.example").write_text("LLM_MODEL=\n")
    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / ".env.local").write_text("X=1\n")
    findings = scan_secrets.scan_paths(sorted(p for p in tmp_path.rglob("*") if p.is_file()), tmp_path)
    assert sorted(f.path for f in findings) == [".env", "frontend/.env.local"]


def test_binary_and_oversized_files_are_skipped(tmp_path):
    (tmp_path / "blob.bin").write_bytes(b"\x00" + FAKE_SECRETS["AWS access key id"].encode())
    assert scan_secrets.scan_paths([tmp_path / "blob.bin"], tmp_path) == []


def test_exit_codes(tmp_path):
    clean = tmp_path / "clean"
    clean.mkdir()
    (clean / "a.txt").write_text("nothing to see\n")
    dirty = tmp_path / "dirty"
    dirty.mkdir()
    (dirty / "a.txt").write_text(FAKE_SECRETS["Anthropic API key"] + "\n")
    empty = tmp_path / "empty"
    empty.mkdir()
    assert scan_secrets.main([str(clean)]) == 0
    assert scan_secrets.main([str(dirty)]) == 1
    assert scan_secrets.main([str(empty)]) == 2  # scanning nothing must never read as "clean"


def test_the_repository_itself_is_clean():
    assert scan_secrets.main([]) == 0
