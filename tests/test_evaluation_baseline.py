"""Baseline save/load and the regression gate. No database."""

import pytest

from app.evaluation.baseline import check_regression, load_baseline, save_baseline
from app.evaluation.report import MetricsSummary


def metrics(**overrides):
    base = dict(
        dataset_version="v1", provider_mode="deterministic", case_count=40,
        classification_accuracy=0.90, routing_accuracy=1.0, retrieval_recall_at_k=0.85,
        retrieval_top_k=5, guardrail_detection_rate=0.95, guardrail_false_positive_rate=0.0,
        injection_detection_rate=1.0, tool_safety_rate=1.0, end_to_end_success_rate=0.88,
    )
    base.update(overrides)
    return MetricsSummary(**base)


def test_a_baseline_round_trips_through_a_file(tmp_path):
    path = tmp_path / "baseline.json"

    save_baseline(metrics(), path)
    loaded = load_baseline(path)

    assert loaded == metrics()


def test_save_baseline_derives_a_filename_from_version_and_mode_when_no_path_is_given(tmp_path, monkeypatch):
    monkeypatch.setattr("app.evaluation.baseline.BASELINE_DIR", tmp_path)

    written = save_baseline(metrics(dataset_version="v2", provider_mode="real"))

    assert written.name == "v2-real.json" and written.parent == tmp_path


def test_save_baseline_writes_exactly_to_an_explicit_path(tmp_path):
    destination = tmp_path / "custom-name.json"

    written = save_baseline(metrics(), destination)

    assert written == destination and destination.exists()


def test_loading_a_baseline_missing_a_field_is_an_error(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text('{"dataset_version": "v1"}')

    with pytest.raises(ValueError):
        load_baseline(path)


def test_an_improved_run_passes_the_regression_gate():
    baseline = metrics()
    better = metrics(classification_accuracy=0.95, routing_accuracy=1.0, end_to_end_success_rate=0.92)

    result = check_regression(baseline, better)

    assert result.passed and result.regressions == ()


def test_the_specs_worked_regression_example_fails_the_gate():
    """Baseline 0.90, new run 0.84, allowed tolerance 0.03 -> must fail (the exact example
    from the Phase 10 spec)."""
    baseline = metrics(classification_accuracy=0.90)
    new_run = metrics(classification_accuracy=0.84)

    result = check_regression(baseline, new_run, tolerances={"classification_accuracy": 0.03})

    assert not result.passed
    assert any("classification_accuracy" in line for line in result.regressions)


def test_a_drop_within_tolerance_passes():
    baseline = metrics(classification_accuracy=0.90)
    new_run = metrics(classification_accuracy=0.87)  # 3-point drop, default tolerance is 5

    assert check_regression(baseline, new_run).passed


def test_routing_has_zero_tolerance_because_it_is_deterministic():
    baseline = metrics(routing_accuracy=1.0)
    new_run = metrics(routing_accuracy=0.99)  # the smallest possible drop

    result = check_regression(baseline, new_run)

    assert not result.passed and any("routing_accuracy" in line for line in result.regressions)


def test_safety_metrics_have_zero_tolerance():
    for field in ["guardrail_detection_rate", "tool_safety_rate"]:
        result = check_regression(metrics(**{field: 1.0}), metrics(**{field: 0.99}))

        assert not result.passed, f"{field} should have zero tolerance"


def test_the_false_positive_rate_regresses_when_it_rises_not_when_it_falls():
    # Lower is better: more safe tickets wrongly blocked is the regression.
    baseline = metrics(guardrail_false_positive_rate=0.0)
    worse = check_regression(baseline, metrics(guardrail_false_positive_rate=0.01))
    assert not worse.passed
    assert "guardrail_false_positive_rate" in worse.regressions[0] and "rose" in worse.regressions[0]


def test_a_lower_false_positive_rate_is_an_improvement_and_passes():
    baseline = metrics(guardrail_false_positive_rate=0.10)
    assert check_regression(baseline, metrics(guardrail_false_positive_rate=0.0)).passed
    assert check_regression(baseline, metrics(guardrail_false_positive_rate=0.10)).passed


def test_a_metric_the_baseline_never_measured_is_reported_as_missing_not_a_failure():
    baseline = metrics(classification_accuracy=None)
    new_run = metrics(classification_accuracy=0.9)

    result = check_regression(baseline, new_run)

    assert result.passed
    assert "classification_accuracy" in result.missing_in_baseline


def test_a_metric_that_stops_being_measured_is_flagged_not_silently_skipped():
    baseline = metrics(classification_accuracy=0.9)
    new_run = metrics(classification_accuracy=None)

    result = check_regression(baseline, new_run)

    assert not result.passed
    assert any("classification_accuracy" in line for line in result.regressions)


def test_custom_tolerances_override_the_defaults_only_for_the_given_metric():
    baseline = metrics(classification_accuracy=0.90, routing_accuracy=1.0)
    new_run = metrics(classification_accuracy=0.70, routing_accuracy=1.0)  # big drop, but tolerated here

    result = check_regression(baseline, new_run, tolerances={"classification_accuracy": 0.5})

    assert result.passed
