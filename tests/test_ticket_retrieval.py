import uuid
from datetime import datetime

import pytest
from sqlalchemy import select

from app.models import Ticket


def create(client, title):
    response = client.post(
        "/tickets",
        json={
            "source": "web",
            "requester": "user@example.com",
            "title": title,
            "description": f"Description for {title}",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_get_ticket_returns_the_stored_record(client, db, ticket):
    response = client.get(f"/tickets/{ticket['id']}")

    assert response.status_code == 200
    body = response.json()
    stored = db.scalars(select(Ticket).where(Ticket.id == uuid.UUID(ticket["id"]))).one()
    assert body["id"] == str(stored.id)
    assert body["source"] == stored.source
    assert body["requester"] == stored.requester
    assert body["title"] == stored.title
    assert body["description"] == stored.description
    assert body["status"] == stored.status == "new"
    assert datetime.fromisoformat(body["created_at"]) == stored.created_at
    assert datetime.fromisoformat(body["updated_at"]) == stored.updated_at


def test_get_unknown_ticket_returns_404(client):
    response = client.get(f"/tickets/{uuid.uuid4()}")

    assert response.status_code == 404
    assert response.json() == {"detail": "Ticket not found"}


def test_get_ticket_with_malformed_id_returns_422(client):
    assert client.get("/tickets/not-a-uuid").status_code == 422


def test_list_is_empty_when_there_are_no_tickets(client):
    response = client.get("/tickets")

    assert response.status_code == 200
    body = response.json()
    assert body["items"] == [] and body["total"] == 0
    assert body["limit"] == 50 and body["offset"] == 0  # defaults


def test_list_returns_created_tickets_newest_first_with_a_total_count(client):
    first = create(client, "First ticket")
    second = create(client, "Second ticket")
    third = create(client, "Third ticket")

    response = client.get("/tickets")

    assert response.status_code == 200
    body = response.json()
    assert [t["id"] for t in body["items"]] == [third["id"], second["id"], first["id"]]
    assert body["total"] == 3


def test_list_pagination(client):
    first = create(client, "First ticket")
    second = create(client, "Second ticket")
    third = create(client, "Third ticket")

    page_one = client.get("/tickets", params={"limit": 2}).json()
    page_two = client.get("/tickets", params={"limit": 2, "offset": 2}).json()

    assert [t["id"] for t in page_one["items"]] == [third["id"], second["id"]]
    assert [t["id"] for t in page_two["items"]] == [first["id"]]
    assert page_one["total"] == page_two["total"] == 3


def test_list_rejects_out_of_range_pagination(client):
    assert client.get("/tickets", params={"limit": 0}).status_code == 422
    assert client.get("/tickets", params={"limit": 201}).status_code == 422
    assert client.get("/tickets", params={"offset": -1}).status_code == 422


# ---------- filters ----------


def test_list_filters_by_status(client, move_to):
    new_ticket = create(client, "New ticket")
    other = create(client, "Other ticket")
    move_to(other["id"], "processing")

    body = client.get("/tickets", params={"status": "new"}).json()

    assert [t["id"] for t in body["items"]] == [new_ticket["id"]]
    assert body["total"] == 1


def test_list_filters_by_category_priority_and_team(client, llm):
    llm.returns(category="vpn", priority="P1")
    vpn_ticket = create(client, "VPN ticket")
    client.post(f"/tickets/{vpn_ticket['id']}/process")
    llm.returns(category="hardware", priority="P3")
    hw_ticket = create(client, "Hardware ticket")
    client.post(f"/tickets/{hw_ticket['id']}/process")

    assert [t["id"] for t in client.get("/tickets", params={"category": "vpn"}).json()["items"]] == [vpn_ticket["id"]]
    assert [t["id"] for t in client.get("/tickets", params={"priority": "P3"}).json()["items"]] == [hw_ticket["id"]]
    assert [t["id"] for t in client.get("/tickets", params={"assigned_team": "Network"}).json()["items"]] == [vpn_ticket["id"]]


def test_list_filters_by_guardrail_status(client, indexed_kb, llm):
    llm.returns(category="security")
    security_ticket = create(client, "Security ticket")
    client.post(f"/tickets/{security_ticket['id']}/process")
    llm.returns(category="vpn")
    vpn_ticket = create(client, "VPN ticket")
    client.post(f"/tickets/{vpn_ticket['id']}/process")

    body = client.get("/tickets", params={"guardrail_status": "requires_human_review"}).json()

    assert [t["id"] for t in body["items"]] == [security_ticket["id"]]


def test_list_search_matches_title_case_insensitively(client):
    create(client, "VPN disconnects constantly")
    create(client, "Printer not working")

    body = client.get("/tickets", params={"q": "vpn"}).json()

    assert len(body["items"]) == 1 and "VPN" in body["items"][0]["title"]


def test_list_filters_can_combine_to_return_nothing(client, move_to):
    ticket = create(client, "A ticket")
    move_to(ticket["id"], "processing")

    body = client.get("/tickets", params={"status": "new", "q": "A ticket"}).json()

    assert body["items"] == [] and body["total"] == 0


@pytest.mark.parametrize(
    ("param", "value"),
    [("status", "bogus"), ("priority", "P9"), ("category", "banana"), ("assigned_team", "Nowhere"), ("guardrail_status", "maybe")],
)
def test_list_rejects_unknown_filter_values(client, param, value):
    assert client.get("/tickets", params={param: value}).status_code == 422


# ---------- sorting ----------


def test_list_sort_by_priority_ascending(client, llm):
    llm.returns(priority="P3")
    low = create(client, "Low priority")
    client.post(f"/tickets/{low['id']}/process")
    llm.returns(priority="P1")
    high = create(client, "High priority")
    client.post(f"/tickets/{high['id']}/process")

    body = client.get("/tickets", params={"sort_by": "priority", "sort_dir": "asc"}).json()

    assert [t["id"] for t in body["items"]] == [high["id"], low["id"]]


def test_list_sort_defaults_to_created_at_descending(client):
    first = create(client, "First")
    second = create(client, "Second")

    body = client.get("/tickets").json()

    assert [t["id"] for t in body["items"]] == [second["id"], first["id"]]


def test_list_rejects_an_unknown_sort_field(client):
    assert client.get("/tickets", params={"sort_by": "requester"}).status_code == 422


# ---------- stats ----------


def test_stats_on_an_empty_database(client):
    body = client.get("/tickets/stats").json()

    assert body == {"total": 0, "by_status": {}, "by_guardrail_status": {}}


def test_stats_counts_tickets_by_status_and_guardrail_status(client, indexed_kb, llm, move_to):
    llm.returns(category="vpn")
    passing = create(client, "VPN ticket")
    client.post(f"/tickets/{passing['id']}/process")
    llm.returns(category="security")
    security = create(client, "Security ticket")
    client.post(f"/tickets/{security['id']}/process")
    new_ticket = create(client, "Untouched ticket")

    body = client.get("/tickets/stats").json()

    assert body["total"] == 3
    assert body["by_status"] == {"new": 1, "processing": 2}
    assert body["by_guardrail_status"] == {"passed": 1, "requires_human_review": 1}


def test_stats_route_is_not_shadowed_by_the_ticket_id_route(client):
    response = client.get("/tickets/stats")

    assert response.status_code == 200
