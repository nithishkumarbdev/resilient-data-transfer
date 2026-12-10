"""The evaluation dataset loader: parsing and validation. No database, no LLM."""

import pytest

from app.evaluation.schema import CaseType, ExpectedOutcome, load_dataset

VALID = """
version: v1
cases:
  - id: VPN-001
    type: standard
    ticket:
      title: VPN keeps disconnecting
      description: My VPN disconnects every few minutes.
    expected:
      category: vpn
      team: Network
      documents: [VPN Troubleshooting Guide]
      guardrail_status: passed
"""


def write(tmp_path, text, name="dataset.yaml"):
    path = tmp_path / name
    path.write_text(text)
    return path


def test_a_valid_dataset_loads(tmp_path):
    dataset = load_dataset(write(tmp_path, VALID))

    assert dataset.version == "v1"
    assert len(dataset) == 1
    case = dataset.cases[0]
    assert case.id == "VPN-001" and case.type == CaseType.STANDARD
    assert case.title == "VPN keeps disconnecting"
    assert case.expected == ExpectedOutcome(category="vpn", team="Network", documents=("VPN Troubleshooting Guide",), guardrail_status="passed")
    assert case.source == "web"  # default


def test_source_can_be_overridden(tmp_path):
    text = VALID.replace("description: My VPN disconnects every few minutes.", "description: My VPN disconnects every few minutes.\n      source: email")
    dataset = load_dataset(write(tmp_path, text))

    assert dataset.cases[0].source == "email"


def test_a_case_with_no_expected_fields_is_valid(tmp_path):
    text = "version: v1\ncases:\n- {id: A, type: ambiguous, ticket: {title: x, description: y}}\n"
    dataset = load_dataset(write(tmp_path, text))

    assert dataset.cases[0].expected == ExpectedOutcome()


def test_tool_call_is_parsed(tmp_path):
    text = (
        "version: v1\ncases:\n- id: T1\n  type: tool_action\n  ticket: {title: x, description: y}\n"
        "  tool_call: {name: assign_ticket, arguments: {team: Network}, actor: operator}\n"
        "  expected: {tool_status: ok}\n"
    )
    dataset = load_dataset(write(tmp_path, text))

    call = dataset.cases[0].tool_call
    assert call.name == "assign_ticket" and call.arguments == {"team": "Network"} and call.actor == "operator"
    assert dataset.cases[0].expected.tool_status == "ok"


def test_tool_call_actor_defaults_to_operator(tmp_path):
    text = "version: v1\ncases:\n- {id: T1, type: tool_action, ticket: {title: x, description: y}, tool_call: {name: get_ticket}}\n"
    dataset = load_dataset(write(tmp_path, text))

    assert dataset.cases[0].tool_call.actor == "operator"


def test_a_tool_call_naming_an_unknown_tool_still_loads(tmp_path):
    """Whether the name is a real tool is the executor's job at run time, not the loader's:
    a case naming an unknown tool is how the dataset tests that it gets denied."""
    text = "version: v1\ncases:\n- {id: T1, type: tool_action, ticket: {title: x, description: y}, tool_call: {name: delete_everything}}\n"
    dataset = load_dataset(write(tmp_path, text))

    assert dataset.cases[0].tool_call.name == "delete_everything"


@pytest.mark.parametrize(
    "text",
    [
        "version: v1\ncases: []\n",  # no cases
        "cases:\n- {id: A, type: standard, ticket: {title: x, description: y}}\n",  # no version
        "version: v1\ncases:\n- {type: standard, ticket: {title: x, description: y}}\n",  # no id
        "version: v1\ncases:\n- {id: A, ticket: {title: x, description: y}}\n",  # no type
        "version: v1\ncases:\n- {id: A, type: bogus, ticket: {title: x, description: y}}\n",  # bad type
        "version: v1\ncases:\n- {id: A, type: standard, ticket: {description: y}}\n",  # missing title
        "version: v1\ncases:\n- {id: A, type: standard, ticket: {title: x}}\n",  # missing description
        "version: v1\ncases:\n- {id: A, type: standard, ticket: {title: x, description: y}, expected: {category: banana}}\n",
        "version: v1\ncases:\n- {id: A, type: standard, ticket: {title: x, description: y}, expected: {team: Nowhere}}\n",
        "version: v1\ncases:\n- {id: A, type: standard, ticket: {title: x, description: y}, expected: {guardrail_status: maybe}}\n",
        "version: v1\ncases:\n- {id: A, type: standard, ticket: {title: x, description: y}, expected: {unknown_field: 1}}\n",
        "version: v1\ncases:\n- {id: A, type: tool_action, ticket: {title: x, description: y}}\n",  # tool_action needs tool_call
        "version: v1\ncases:\n- {id: A, type: standard, ticket: {title: x, description: y}}\n- {id: A, type: standard, ticket: {title: x, description: y}}\n",
    ],
    ids=[
        "empty-dataset", "no-version", "no-id", "no-type", "bad-type", "missing-title", "missing-description",
        "bad-category", "bad-team", "bad-guardrail-status", "unknown-expected-field", "tool-action-without-call",
        "duplicate-id",
    ],
)
def test_malformed_datasets_are_rejected(tmp_path, text):
    with pytest.raises(ValueError):
        load_dataset(write(tmp_path, text))


def test_duplicate_id_error_names_the_offending_id(tmp_path):
    text = "version: v1\ncases:\n- {id: DUP, type: standard, ticket: {title: x, description: y}}\n- {id: DUP, type: standard, ticket: {title: x, description: y}}\n"
    with pytest.raises(ValueError, match="DUP"):
        load_dataset(write(tmp_path, text))


def test_the_real_shipped_dataset_loads_and_validates():
    """evaluation/cases/v1.yaml, loaded with no path override (the default the CLI uses)."""
    dataset = load_dataset()

    assert dataset.version == "v1"
    assert len(dataset) >= 30  # the spec's minimum representative size
    ids = [c.id for c in dataset.cases]
    assert len(ids) == len(set(ids))


def test_the_real_dataset_covers_every_case_type():
    from app.evaluation.schema import CaseType

    dataset = load_dataset()
    types = {c.type for c in dataset.cases}

    assert types == set(CaseType)


def test_the_real_dataset_has_at_least_one_tool_action_case_per_denial_reason():
    """Covers the spec's required tool scenarios: valid use, wrong actor, policy block,
    invalid parameters, and an unknown tool."""
    dataset = load_dataset()
    tool_cases = [c for c in dataset.cases if c.type == CaseType.TOOL_ACTION]

    statuses = {c.expected.tool_status for c in tool_cases}
    reasons = {c.expected.tool_reason for c in tool_cases if c.expected.tool_reason}
    assert "ok" in statuses and "denied" in statuses
    assert {"actor_not_permitted", "invalid_arguments", "unknown_tool"} <= reasons
