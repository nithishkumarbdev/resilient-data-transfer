"""Static checks on the exported n8n workflows. These prove the files are well-formed, fully
connected, secret-free and keep business logic out of n8n. They do NOT prove the workflows run:
that needs a live n8n (see n8n/README.md)."""

import json
import re
from pathlib import Path

WORKFLOW_DIR = Path(__file__).resolve().parents[1] / "n8n" / "workflows"
FILES = ["ticket-intake.json", "ticket-notifications.json", "error-handler.json"]
TRIGGERS = {"n8n-nodes-base.webhook", "n8n-nodes-base.errorTrigger"}


def load(name):
    return json.loads((WORKFLOW_DIR / name).read_text())


def output_count(node):
    t, p = node["type"], node["parameters"]
    if t == "n8n-nodes-base.respondToWebhook":
        return 0
    if t == "n8n-nodes-base.if":
        return 2
    if t == "n8n-nodes-base.switch":
        return len(p["rules"]["values"]) + (1 if p["options"].get("fallbackOutput") == "extra" else 0)
    if node.get("onError") == "continueErrorOutput":
        return 2
    return 1


def edges(wf):
    for source, outputs in wf["connections"].items():
        for index, targets in enumerate(outputs["main"]):
            for target in targets:
                yield source, index, target["node"]


def test_every_expected_workflow_file_exists_and_is_valid_json():
    assert sorted(p.name for p in WORKFLOW_DIR.glob("*.json")) == sorted(FILES)
    for name in FILES:
        wf = load(name)
        assert wf["name"].startswith("ITSM - ")
        assert wf["active"] is False  # imported inactive: an operator turns it on deliberately


def test_node_names_and_ids_are_unique_and_present():
    for name in FILES:
        nodes = load(name)["nodes"]
        names = [n["name"] for n in nodes]
        ids = [n["id"] for n in nodes]
        assert len(names) == len(set(names)), name
        assert len(ids) == len(set(ids)) and all(ids), name


def test_connections_point_at_real_nodes_and_real_outputs():
    for name in FILES:
        wf = load(name)
        by_name = {n["name"]: n for n in wf["nodes"]}
        for source, index, target in edges(wf):
            assert source in by_name, f"{name}: unknown source {source}"
            assert target in by_name, f"{name}: unknown target {target}"
            assert index < output_count(by_name[source]), f"{name}: {source} has no output {index}"


def test_no_node_is_dead_every_node_is_reachable_from_a_trigger():
    for name in FILES:
        wf = load(name)
        seen = {n["name"] for n in wf["nodes"] if n["type"] in TRIGGERS}
        assert seen, f"{name}: no trigger"
        frontier = list(seen)
        while frontier:
            current = frontier.pop()
            for source, _, target in edges(wf):
                if source == current and target not in seen:
                    seen.add(target)
                    frontier.append(target)
        assert seen == {n["name"] for n in wf["nodes"]}, f"{name}: unreachable {set(n['name'] for n in wf['nodes']) - seen}"


def test_every_branch_and_error_output_is_connected():
    """A condition's true/false sides, every switch output, and every error output must lead
    somewhere. (A final node, such as the one that sends an alert, legitimately has no next step.)"""
    for name in FILES:
        wf = load(name)
        connected = {(s, i) for s, i, _ in edges(wf)}
        for node in wf["nodes"]:
            branching = node["type"] in {"n8n-nodes-base.if", "n8n-nodes-base.switch"}
            for index in range(output_count(node)):
                if branching or index >= 1:
                    assert (node["name"], index) in connected, f"{name}: {node['name']} output {index} goes nowhere"


def test_webhooks_require_authentication_and_reply_through_a_respond_node():
    for name in ["ticket-intake.json", "ticket-notifications.json"]:
        hooks = [n for n in load(name)["nodes"] if n["type"] == "n8n-nodes-base.webhook"]
        assert len(hooks) == 1
        assert hooks[0]["parameters"]["authentication"] == "headerAuth"
        assert hooks[0]["parameters"]["responseMode"] == "responseNode"
        assert hooks[0]["parameters"]["httpMethod"] == "POST"


def test_exports_contain_no_secrets_and_no_credential_ids():
    secret_patterns = [r"hooks\.slack\.com", r"xox[abp]-", r"sk-[A-Za-z0-9]{10,}", r"Bearer\s+\S{10,}", r"https?://"]
    for name in FILES:
        text = (WORKFLOW_DIR / name).read_text()
        for pattern in secret_patterns:
            assert not re.search(pattern, text), f"{name} matches {pattern}"
        for node in load(name)["nodes"]:
            for cred in node.get("credentials", {}).values():
                assert cred["id"] == "" and cred["name"], f"{name}: {node['name']} embeds a credential id"


def test_every_url_comes_from_environment_configuration():
    for name in FILES:
        for node in load(name)["nodes"]:
            if node["type"] == "n8n-nodes-base.httpRequest":
                assert "$env." in node["parameters"]["url"], f"{name}: {node['name']} has a hard-coded URL"


def test_the_only_backend_endpoints_called_are_the_two_integration_endpoints():
    wf = load("ticket-intake.json")
    urls = [n["parameters"]["url"] for n in wf["nodes"] if n["type"] == "n8n-nodes-base.httpRequest" and "FASTAPI_BASE_URL" in n["parameters"]["url"]]
    assert len(urls) == 2
    assert any("'/integrations/tickets' }}" in u for u in urls)
    assert any("'/integrations/tickets/' + $json.ticket.id + '/process'" in u for u in urls)
    assert all("/tickets" not in u.replace("/integrations/tickets", "") for u in urls)  # never the dashboard's open endpoints


def test_backend_calls_carry_the_integration_key_credential_never_a_literal_key():
    for node in load("ticket-intake.json")["nodes"]:
        if node["type"] == "n8n-nodes-base.httpRequest" and "FASTAPI_BASE_URL" in node["parameters"]["url"]:
            assert node["parameters"]["genericAuthType"] == "httpHeaderAuth"
            assert node["credentials"]["httpHeaderAuth"]["name"] == "ITSM Integration Key"
            assert "headerParameters" not in node["parameters"]


def test_retries_are_bounded_and_every_http_node_decides_what_an_error_does():
    for name in FILES:
        for node in load(name)["nodes"]:
            if node["type"] != "n8n-nodes-base.httpRequest":
                continue
            assert node.get("onError") in {"continueErrorOutput", "continueRegularOutput"}, f"{name}: {node['name']} would stop the whole run on error"
            if node.get("retryOnFail"):
                assert 2 <= node["maxTries"] <= 3 and 1000 <= node["waitBetweenTries"] <= 5000
            assert node["parameters"]["options"]["timeout"] <= 60000


def test_failures_to_create_a_ticket_are_never_reported_as_success():
    wf = load("ticket-intake.json")
    by_name = {n["name"]: n for n in wf["nodes"]}
    error_targets = [t for s, i, t in edges(wf) if s == "Create Ticket (FastAPI)" and i == 1]
    assert error_targets == ["Respond 502 Ticket Not Created"]
    assert by_name["Respond 502 Ticket Not Created"]["parameters"]["options"]["responseCode"] == 502


def test_a_failed_notification_cannot_stop_the_ticket_response():
    wf = load("ticket-intake.json")
    notify = next(n for n in wf["nodes"] if n["name"] == "Send Notification")
    assert notify["onError"] == "continueRegularOutput"
    assert ("Send Notification", 0, "Respond 201 Created") in set(edges(wf))
    assert "notification: $json.error ? 'failed' : 'sent'" in next(n for n in wf["nodes"] if n["name"] == "Respond 201 Created")["parameters"]["responseBody"]


def test_a_duplicate_event_is_answered_without_processing_or_notifying():
    wf = load("ticket-intake.json")
    duplicate_branch = [t for s, i, t in edges(wf) if s == "Duplicate Event?" and i == 0]
    assert duplicate_branch == ["Respond 200 Duplicate Event"]


def test_only_the_five_mapped_fields_are_forwarded_so_protected_fields_cannot_be_set():
    code = next(n for n in load("ticket-intake.json")["nodes"] if n["type"] == "n8n-nodes-base.code")["parameters"]["jsCode"]
    assert "ticket: { event_id: eventId, source, requester, title, description }" in code
    for protected in ["assigned_team", "guardrail", "category", "priority", "status", "confidence", "auto_resolution"]:
        assert protected not in code


def test_no_business_logic_lives_in_code_nodes():
    for name in FILES:
        for node in load(name)["nodes"]:
            if node["type"] == "n8n-nodes-base.code":
                code = node["parameters"]["jsCode"]
                assert len(code.splitlines()) <= 40
                for banned in ["fetch(", "require(", "http", "classif", "route", "retriev", "embedding", "guardrail"]:
                    assert banned not in code.lower(), f"{name}: Code node mentions {banned}"


def test_security_sensitive_messages_omit_the_title_and_resolution_text():
    nodes = {n["name"]: n for n in load("ticket-notifications.json")["nodes"]}
    for name in ["Message - Review Required", "Message - Blocked", "Message - Needs Attention"]:
        value = nodes[name]["parameters"]["assignments"]["assignments"][0]["value"]
        assert ".title" not in value and "suggested_resolution" not in value, name


def test_a_suggestion_is_never_presented_as_an_executed_action():
    nodes = {n["name"]: n for n in load("ticket-notifications.json")["nodes"]}
    standard = nodes["Message - Standard"]["parameters"]["assignments"]["assignments"][0]["value"]
    assert "a suggestion only, nothing has been applied" in standard
    for node in nodes.values():
        if node["type"] == "n8n-nodes-base.set":
            assert "resolved" not in node["parameters"]["assignments"]["assignments"][0]["value"].lower()


def test_the_notification_switch_covers_every_guardrail_outcome_plus_a_fallback():
    switch = next(n for n in load("ticket-notifications.json")["nodes"] if n["type"] == "n8n-nodes-base.switch")
    values = {c["rightValue"] for rule in switch["parameters"]["rules"]["values"] for c in rule["conditions"]["conditions"]}
    assert values == {"passed", "requires_human_review", "blocked_restricted_content", "ungrounded"}
    assert switch["parameters"]["options"]["fallbackOutput"] == "extra"  # a ticket the guardrails never checked


def test_the_error_workflow_truncates_the_error_text_and_never_includes_ticket_content():
    alert = next(n for n in load("error-handler.json")["nodes"] if n["name"] == "Build Error Alert")
    value = alert["parameters"]["assignments"]["assignments"][0]["value"]
    assert ".slice(0, 200)" in value
    assert "ticket" not in value.lower() and "description" not in value.lower()
