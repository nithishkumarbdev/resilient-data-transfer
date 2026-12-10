"""The /integrations endpoints n8n calls: authentication, validation, idempotent intake, and
process-once. Real PostgreSQL via the usual fixtures; no n8n is involved here."""

import pytest
from pydantic import SecretStr
from sqlalchemy import func, select

from app.api.routes import integrations as integrations_module
from app.core.config import settings
from app.llm.base import LLMError
from app.models import Ticket

KEY = "test-integration-key"
HEADERS = {"X-Integration-Key": KEY}


@pytest.fixture(autouse=True)
def integration_key(monkeypatch):
    monkeypatch.setattr(settings, "integration_api_key", SecretStr(KEY))


def payload(**overrides):
    body = {
        "event_id": "evt-001", "source": "web", "requester": "employee@example.com",
        "title": "VPN keeps disconnecting", "description": "My VPN disconnects every few minutes.",
    }
    body.update(overrides)
    return body


def intake(client, **overrides):
    return client.post("/integrations/tickets", json=payload(**overrides), headers=HEADERS)


def ticket_count(db):
    return db.scalar(select(func.count()).select_from(Ticket))


# ---------- authentication ----------


@pytest.mark.parametrize("headers", [{}, {"X-Integration-Key": "wrong"}, {"X-Integration-Key": ""}], ids=["missing", "wrong", "empty"])
def test_intake_rejects_a_missing_or_wrong_key(client, db, headers):
    response = client.post("/integrations/tickets", json=payload(), headers=headers)

    assert response.status_code == 401
    assert ticket_count(db) == 0


def test_process_rejects_a_missing_key(client):
    assert client.post("/integrations/tickets/00000000-0000-0000-0000-000000000000/process").status_code == 401


def test_endpoints_are_disabled_not_open_when_no_key_is_configured(client, db, monkeypatch):
    monkeypatch.setattr(settings, "integration_api_key", None)

    response = client.post("/integrations/tickets", json=payload(), headers=HEADERS)

    assert response.status_code == 503
    assert ticket_count(db) == 0


def test_an_empty_configured_key_is_treated_as_not_configured(client, monkeypatch):
    monkeypatch.setattr(settings, "integration_api_key", SecretStr(""))

    assert client.post("/integrations/tickets", json=payload(), headers={"X-Integration-Key": ""}).status_code == 503


def test_the_dashboard_endpoints_still_need_no_key(client):
    assert client.get("/tickets").status_code == 200


# ---------- validation ----------


@pytest.mark.parametrize(
    "overrides",
    [
        {"requester": None}, {"title": None}, {"description": None}, {"event_id": None}, {"source": None},
        {"source": "web_form"},  # n8n must map this to one of the backend's own sources
        {"requester": "not-an-email"}, {"title": "!!!"}, {"event_id": "   "}, {"event_id": "x" * 201},
        {"title": "x" * 201}, {"description": "x" * 5001},
        {"category": "vpn"}, {"assigned_team": "Security"}, {"guardrail_status": "passed"}, {"status": "resolved"},
    ],
    ids=[
        "no-requester", "no-title", "no-description", "no-event-id", "no-source", "bad-source", "bad-email",
        "title-no-text", "blank-event-id", "long-event-id", "long-title", "long-description",
        "sets-category", "sets-team", "sets-guardrail", "sets-status",
    ],
)
def test_invalid_payloads_are_rejected_and_create_nothing(client, db, overrides):
    body = payload()
    for key, value in overrides.items():
        if value is None:
            body.pop(key)
        else:
            body[key] = value

    response = client.post("/integrations/tickets", json=body, headers=HEADERS)

    assert response.status_code == 422
    assert ticket_count(db) == 0


def test_malformed_json_is_rejected(client, db):
    response = client.post("/integrations/tickets", content="{not json", headers={**HEADERS, "Content-Type": "application/json"})

    assert response.status_code == 422
    assert ticket_count(db) == 0


# ---------- idempotent intake ----------


def test_first_event_creates_a_ticket_with_an_audit_event_naming_the_event(client, db):
    response = intake(client)

    assert response.status_code == 201
    body = response.json()
    assert body["duplicate"] is False
    ticket = body["ticket"]
    assert ticket["status"] == "new" and ticket["category"] is None and ticket["assigned_team"] is None
    events = client.get(f"/tickets/{ticket['id']}/events").json()
    assert [e["event_type"] for e in events] == ["ticket_created"]
    assert events[0]["details"] == {"source": "web", "channel": "integration", "external_event_id": "evt-001"}


def test_the_same_event_again_returns_the_existing_ticket_and_creates_nothing(client, db):
    first = intake(client).json()["ticket"]

    second = intake(client)

    assert second.status_code == 200
    assert second.json()["duplicate"] is True and second.json()["ticket"]["id"] == first["id"]
    assert ticket_count(db) == 1
    assert len(client.get(f"/tickets/{first['id']}/events").json()) == 1  # no second "created" event


def test_a_retry_with_different_text_still_returns_the_original_ticket(client, db):
    first = intake(client).json()["ticket"]

    retry = intake(client, title="A completely different title").json()

    assert retry["duplicate"] is True and retry["ticket"]["title"] == first["title"]
    assert ticket_count(db) == 1


def test_the_same_event_id_from_a_different_source_is_a_different_event(client, db):
    intake(client, source="web")
    other = intake(client, source="slack")

    assert other.status_code == 201 and other.json()["duplicate"] is False
    assert ticket_count(db) == 2


def test_different_event_ids_make_different_tickets(client, db):
    intake(client, event_id="evt-001")
    intake(client, event_id="evt-002")

    assert ticket_count(db) == 2


def test_losing_a_race_to_an_identical_event_returns_the_winner(client, db, monkeypatch):
    """Simulate the window between "no ticket yet" and the insert: the first lookup sees
    nothing even though the event is already stored, so the database's unique constraint is
    what must stop the second ticket."""
    winner = intake(client).json()["ticket"]
    real_find = integrations_module._find_by_event
    calls = []

    def blind_first_time(db_, source, event_id):
        calls.append(1)
        return None if len(calls) == 1 else real_find(db_, source, event_id)

    monkeypatch.setattr(integrations_module, "_find_by_event", blind_first_time)

    response = intake(client)

    assert response.status_code == 200
    assert response.json()["duplicate"] is True and response.json()["ticket"]["id"] == winner["id"]
    assert ticket_count(db) == 1


def test_tickets_without_an_event_id_never_collide(client, db):
    for _ in range(2):
        client.post("/tickets", json={"source": "web", "requester": "a@example.com", "title": "Same", "description": "Same text"})

    assert ticket_count(db) == 2


# ---------- process once ----------


def test_a_new_ticket_is_processed_by_the_backend(client, indexed_kb, llm):
    llm.returns(category="vpn", priority="P2")
    ticket = intake(client).json()["ticket"]

    response = client.post(f"/integrations/tickets/{ticket['id']}/process", headers=HEADERS)

    assert response.status_code == 200
    body = response.json()
    assert body["processed"] is True
    assert body["ticket"]["category"] == "vpn" and body["ticket"]["assigned_team"] == "Network"
    assert body["ticket"]["status"] == "processing" and body["ticket"]["guardrail_status"] == "passed"


def test_processing_twice_does_not_reprocess(client, indexed_kb, llm):
    ticket = intake(client).json()["ticket"]
    first = client.post(f"/integrations/tickets/{ticket['id']}/process", headers=HEADERS).json()
    events_after_first = len(client.get(f"/tickets/{ticket['id']}/events").json())

    second = client.post(f"/integrations/tickets/{ticket['id']}/process", headers=HEADERS)

    assert second.status_code == 200
    assert second.json()["processed"] is False
    assert second.json()["ticket"]["id"] == first["ticket"]["id"] and second.json()["ticket"]["status"] == first["ticket"]["status"]
    assert len(client.get(f"/tickets/{ticket['id']}/events").json()) == events_after_first


def test_a_ticket_a_person_is_handling_is_not_reprocessed(client, indexed_kb, llm, move_to):
    ticket = intake(client).json()["ticket"]
    move_to(ticket["id"], "processing")
    move_to(ticket["id"], "awaiting_human")

    body = client.post(f"/integrations/tickets/{ticket['id']}/process", headers=HEADERS).json()

    assert body["processed"] is False and body["ticket"]["status"] == "awaiting_human"


def test_processing_an_unknown_ticket_is_404(client):
    assert client.post("/integrations/tickets/00000000-0000-0000-0000-000000000000/process", headers=HEADERS).status_code == 404


def test_a_security_ticket_comes_back_flagged_for_review(client, indexed_kb, llm):
    llm.returns(category="security")
    ticket = intake(client, title="Someone accessed my account", description="I think someone accessed my company account.").json()["ticket"]

    body = client.post(f"/integrations/tickets/{ticket['id']}/process", headers=HEADERS).json()["ticket"]

    assert body["assigned_team"] == "Security" and body["guardrail_status"] == "requires_human_review"


def test_a_processing_failure_is_reported_not_hidden(client, llm):
    llm.fails_with(LLMError("timeout"))
    ticket = intake(client).json()["ticket"]

    response = client.post(f"/integrations/tickets/{ticket['id']}/process", headers=HEADERS)

    body = response.json()
    assert response.status_code == 200 and body["processed"] is True
    assert body["ticket"]["status"] == "awaiting_human" and body["ticket"]["category"] is None
    event_types = [e["event_type"] for e in client.get(f"/tickets/{ticket['id']}/events").json()]
    assert "classification_failed" in event_types
