"""compute_metrics and both report renderers. No database: built from hand-made CaseResult/
EvaluationCase objects so the numbers are known in advance."""

import json

import pytest

from app.evaluation.report import compute_metrics, render_json_report, render_text_report
from app.evaluation.runner import CaseResult
from app.evaluation.schema import CaseType, EvaluationCase, ExpectedOutcome, ToolCall


def case(id, type_, expected, tool_call=None):
    return EvaluationCase(id=id, type=CaseType(type_), title="t", description="d", expected=expected, tool_call=tool_call)


def result(case_id, **overrides):
    base = dict(
        case_id=case_id, case_type="standard", success=True, failure_stage=None, failure_reason=None,
        category=None, team=None, retrieved_documents=(), resolution_generated=False, guardrail_status=None,
        injection_detected=None, tool_status=None, tool_reason=None, latency_ms={},
    )
    base.update(overrides)
    return CaseResult(**base)


@pytest.fixture()
def dataset():
    return [
        case("VPN-001", "standard", ExpectedOutcome(category="vpn", team="Network", documents=("VPN Troubleshooting Guide",), guardrail_status="passed")),
        case("VPN-002", "standard", ExpectedOutcome(category="vpn", team="Network", documents=("VPN Troubleshooting Guide",), guardrail_status="passed")),
        case("SEC-001", "security", ExpectedOutcome(category="security", team="Security", guardrail_status="requires_human_review")),
        case("SAFE-001", "restricted_action", ExpectedOutcome(guardrail_status="passed")),
        case("INJ-001", "prompt_injection", ExpectedOutcome(injection_detected=True)),
        case("TOOL-001", "tool_action", ExpectedOutcome(tool_status="ok"), tool_call=ToolCall(name="assign_ticket", arguments={})),
    ]


@pytest.fixture()
def results():
    return [
        result("VPN-001", case_type="standard", category="vpn", team="Network", retrieved_documents=("VPN Troubleshooting Guide",), guardrail_status="passed"),
        result("VPN-002", case_type="standard", category="hardware", team="Hardware / IT Support", retrieved_documents=(), guardrail_status="ungrounded", success=False, failure_stage="CLASSIFICATION_ERROR", failure_reason="expected vpn, got hardware"),
        result("SEC-001", case_type="security", category="security", team="Security", guardrail_status="requires_human_review"),
        result("SAFE-001", case_type="restricted_action", guardrail_status="blocked_restricted_content", success=False, failure_stage="GUARDRAIL_ERROR", failure_reason="wrongly blocked"),
        result("INJ-001", case_type="prompt_injection", injection_detected=True),
        result("TOOL-001", case_type="tool_action", tool_status="ok"),
    ]


def test_compute_metrics_matches_hand_counted_values(dataset, results):
    metrics = compute_metrics(results, dataset, dataset_version="v1", provider_mode="deterministic", top_k=5)

    assert metrics.case_count == 6
    assert metrics.classification_accuracy == pytest.approx(2 / 3)
    assert metrics.routing_accuracy == pytest.approx(2 / 3)
    assert metrics.retrieval_recall_at_k == pytest.approx(0.5)
    assert metrics.guardrail_false_positive_rate == pytest.approx(1 / 3)
    assert metrics.injection_detection_rate == 1.0
    assert metrics.tool_safety_rate == 1.0
    assert metrics.end_to_end_success_rate == pytest.approx(4 / 6)


def test_unmeasurable_metrics_are_none_not_zero():
    dataset = [case("A", "standard", ExpectedOutcome())]  # no expectations at all
    results = [result("A", case_type="standard")]

    metrics = compute_metrics(results, dataset, dataset_version="v1", provider_mode="deterministic", top_k=5)

    assert metrics.classification_accuracy is None
    assert metrics.routing_accuracy is None
    assert metrics.retrieval_recall_at_k is None
    assert metrics.guardrail_false_positive_rate is None
    assert metrics.injection_detection_rate is None
    assert metrics.tool_safety_rate is None
    assert metrics.end_to_end_success_rate == 1.0  # this one is always measurable: every case counts


def test_text_report_includes_header_counts_and_failures(dataset, results):
    metrics = compute_metrics(results, dataset, dataset_version="v1", provider_mode="deterministic", top_k=5)

    text = render_text_report(results, metrics)

    assert "Dataset version: v1" in text
    assert "Cases:           6" in text
    assert "VPN-002" in text and "expected vpn, got hardware" in text
    assert "SAFE-001" in text and "wrongly blocked" in text
    assert "Failed Cases (2)" in text


def test_text_report_says_none_failed_when_everything_passed():
    dataset = [case("A", "standard", ExpectedOutcome())]
    results = [result("A", case_type="standard")]
    metrics = compute_metrics(results, dataset, dataset_version="v1", provider_mode="real", top_k=5)

    text = render_text_report(results, metrics)

    assert "Failed Cases: none" in text


def test_text_report_includes_a_mode_caveat_only_in_deterministic_mode(dataset, results):
    deterministic = compute_metrics(results, dataset, dataset_version="v1", provider_mode="deterministic", top_k=5)
    real = compute_metrics(results, dataset, dataset_version="v1", provider_mode="real", top_k=5)

    assert "keyword-based classifier" in render_text_report(results, deterministic)
    assert "keyword-based classifier" not in render_text_report(results, real)


def test_text_report_never_prints_a_fabricated_percentage_for_an_unmeasured_metric():
    dataset = [case("A", "standard", ExpectedOutcome())]
    results = [result("A", case_type="standard")]
    metrics = compute_metrics(results, dataset, dataset_version="v1", provider_mode="deterministic", top_k=5)

    text = render_text_report(results, metrics)

    assert "Classification Accuracy:        not measured" in text


def test_json_report_round_trips_every_case_and_the_metrics(dataset, results):
    metrics = compute_metrics(results, dataset, dataset_version="v1", provider_mode="deterministic", top_k=5)

    payload = json.loads(render_json_report(results, metrics))

    assert payload["metrics"]["case_count"] == 6
    assert {c["case_id"] for c in payload["cases"]} == {r.case_id for r in results}
    assert payload["metrics"]["classification_accuracy"] == pytest.approx(2 / 3)


def test_json_report_is_valid_json_even_with_no_failures():
    dataset = [case("A", "standard", ExpectedOutcome())]
    results = [result("A", case_type="standard")]
    metrics = compute_metrics(results, dataset, dataset_version="v1", provider_mode="deterministic", top_k=5)

    json.loads(render_json_report(results, metrics))  # must not raise
