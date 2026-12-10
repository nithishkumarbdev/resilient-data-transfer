"""Metric calculations: deterministic, pure functions. No database, no LLM."""

import pytest

from app.evaluation.metrics import accuracy, latency_stats, recall_at_k, rate


def test_rate_is_the_simple_division():
    assert rate(8, 10) == 0.8


def test_rate_with_zero_denominator_is_none_not_zero():
    assert rate(0, 0) is None


def test_accuracy_matches_the_specs_worked_example():
    """10 cases, 8 correct -> accuracy = 0.8 (the exact example from the Phase 10 spec)."""
    pairs = [("vpn", "vpn")] * 8 + [("vpn", "other"), ("security", "vpn")]

    assert accuracy(pairs) == 0.8


def test_accuracy_excludes_cases_with_no_expected_value():
    pairs = [("vpn", "vpn"), (None, "anything"), (None, "vpn")]

    assert accuracy(pairs) == 1.0


def test_accuracy_with_nothing_eligible_is_none():
    assert accuracy([(None, "x"), (None, "y")]) is None


def test_accuracy_of_an_empty_list_is_none():
    assert accuracy([]) is None


def test_recall_at_k_matches_the_specs_worked_example():
    """10 cases, 7 have an expected source in the top results -> Recall@5 = 0.7."""
    hits = [(("VPN Troubleshooting Guide",), ("VPN Troubleshooting Guide", "Other Guide"))] * 7
    misses = [(("VPN Troubleshooting Guide",), ("Unrelated Guide",))] * 3

    assert recall_at_k(hits + misses) == 0.7


def test_recall_at_k_counts_a_hit_if_any_expected_document_is_present():
    result = [(("A", "B"), ("B", "C"))]

    assert recall_at_k(result) == 1.0


def test_recall_at_k_excludes_cases_with_no_expected_documents():
    """A case with nothing to find (no_knowledge-style) should not count against recall."""
    assert recall_at_k([((), ("Something",))]) is None


def test_recall_at_k_of_an_empty_result_set_is_zero_not_a_miss_excluded():
    assert recall_at_k([(("A",), ())]) == 0.0


def test_latency_stats_on_a_known_set_of_values():
    stats = latency_stats([10, 20, 30, 40, 50])

    assert stats.count == 5
    assert stats.average_ms == 30.0
    assert stats.median_ms == 30.0


def test_latency_stats_median_of_an_even_count_averages_the_middle_two():
    stats = latency_stats([10, 20, 30, 40])

    assert stats.median_ms == 25.0


def test_latency_stats_p95_is_near_the_top_of_the_distribution():
    stats = latency_stats(list(range(1, 101)))  # 1..100

    assert stats.p95_ms >= 94  # within a reasonable band of the true 95th percentile


def test_latency_stats_of_an_empty_list_has_no_fabricated_numbers():
    stats = latency_stats([])

    assert stats.count == 0
    assert stats.average_ms is None and stats.median_ms is None and stats.p95_ms is None


def test_latency_stats_of_a_single_value():
    stats = latency_stats([42.0])

    assert stats.count == 1 and stats.average_ms == stats.median_ms == stats.p95_ms == 42.0
