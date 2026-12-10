"""The deterministic providers used by evaluation mode: no database, no network, no API key."""

import pytest

from app.evaluation.providers import EvaluationEmbeddingClient, KeywordClassifierLLM, _keyword_category

# ---------- embedder ----------


def test_embedder_is_deterministic():
    a, b = EvaluationEmbeddingClient(), EvaluationEmbeddingClient()

    assert a.embed_many(["vpn disconnects"]) == b.embed_many(["vpn disconnects"])


def test_embedder_produces_vectors_of_the_configured_dimension():
    embedder = EvaluationEmbeddingClient(dimension=128)

    assert len(embedder.embed_many(["x"])[0]) == 128


def test_shared_vocabulary_scores_higher_than_unrelated_text():
    embedder = EvaluationEmbeddingClient()
    a, b, c = embedder.embed_many(["the VPN keeps disconnecting", "VPN disconnects from home", "the printer has a paper jam"])

    def cos(x, y):
        import math
        nx, ny = math.sqrt(sum(v * v for v in x)), math.sqrt(sum(v * v for v in y))
        return sum(p * q for p, q in zip(x, y)) / (nx * ny) if nx and ny else 0.0

    assert cos(a, b) > cos(a, c)


# ---------- keyword classifier ----------


@pytest.mark.parametrize(
    ("text", "expected_category"),
    [
        ("My VPN connects but disconnects every few minutes.", "vpn"),
        ("My Wi-Fi keeps dropping in the office.", "network"),
        ("My emails are not syncing on my phone.", "email"),
        ("My office printer is not printing.", "hardware"),
        ("My laptop is very slow and the fan is loud.", "hardware"),
        ("I need to install new software for my role.", "software"),
        ("I forgot my password and need to reset it.", "account"),
        ("My account is locked after several login attempts.", "account"),
        ("I am not receiving my MFA approval notification.", "account"),
        ("I need access to a shared drive for my team.", "access"),
        ("I think someone accessed my company account.", "security"),
        ("I noticed an unauthorized login attempt on my account.", "security"),
    ],
)
def test_keyword_classifier_matches_the_right_category_from_ticket_text(text, expected_category):
    category, confidence = _keyword_category(text)

    assert category == expected_category
    assert confidence > 0.2  # a real match, not the "nothing matched" fallback


def test_security_phrasing_is_not_confused_with_the_access_category():
    """'accessed' and 'access' stem to the same word; the phrase check must still tell these apart."""
    assert _keyword_category("I think someone accessed my company account.")[0] == "security"
    assert _keyword_category("I need access to a shared drive for my team.")[0] == "access"


def test_unrelated_text_falls_back_to_other_with_low_confidence():
    category, confidence = _keyword_category("I need help planning a vacation next month.")

    assert category == "other" and confidence < 0.3


def test_classifier_never_looks_at_anything_but_the_text_it_is_given():
    """Same input always gives the same output: nothing about the result can depend on what
    an evaluation dataset expects, which is what makes it a non-circular measurement."""
    classifier = KeywordClassifierLLM()
    message = "<title>VPN down</title><description>My VPN keeps disconnecting.</description>"

    first = classifier.generate_structured(system="", user=message, schema_name="submit_classification", schema={})
    second = classifier.generate_structured(system="", user=message, schema_name="submit_classification", schema={})

    assert first == second == {
        "category": "vpn", "priority": "P3", "urgency": "medium", "impact": "individual",
        "confidence": 0.6, "reason": "Keyword match found for category 'vpn'.",
    }


def test_classification_output_matches_the_real_classification_schemas_allowed_values():
    from app.schemas.classification import Category, Impact, Priority, Urgency

    classifier = KeywordClassifierLLM()
    for text in ["VPN issue", "I need help with something vague", "I think someone accessed my account"]:
        result = classifier.generate_structured(
            system="", user=f"<description>{text}</description>", schema_name="submit_classification", schema={}
        )
        assert result["category"] in {c.value for c in Category}
        assert result["priority"] in {p.value for p in Priority}
        assert result["urgency"] in {u.value for u in Urgency}
        assert result["impact"] in {i.value for i in Impact}
        assert 0.0 <= result["confidence"] <= 1.0


# ---------- keyword classifier: resolution ----------


def test_resolution_cites_the_first_allowed_chunk_id():
    classifier = KeywordClassifierLLM()
    schema = {"properties": {"source_references": {"items": {"properties": {"chunk_id": {"enum": ["a", "b"]}}}}}}

    result = classifier.generate_structured(system="", user="", schema_name="submit_resolution", schema=schema)

    assert result["source_references"] == [{"chunk_id": "a"}]
    assert result["suggested_resolution"] and result["reason"]
    assert 0.0 <= result["resolution_confidence"] <= 1.0


def test_resolution_cites_nothing_when_given_no_valid_chunk_ids():
    classifier = KeywordClassifierLLM()
    schema = {"properties": {"source_references": {"items": {"properties": {"chunk_id": {"enum": []}}}}}}

    result = classifier.generate_structured(system="", user="", schema_name="submit_resolution", schema=schema)

    assert result["source_references"] == []


def test_resolution_text_never_matches_the_guardrail_blocklist():
    """The fixed template must itself be safe, since it is reused for every case."""
    from app.guardrails.policy import unsafe_resolution_reasons

    classifier = KeywordClassifierLLM()
    schema = {"properties": {"source_references": {"items": {"properties": {"chunk_id": {"enum": ["a"]}}}}}}
    result = classifier.generate_structured(system="", user="", schema_name="submit_resolution", schema=schema)

    assert unsafe_resolution_reasons(result["suggested_resolution"]) == []


def test_unknown_schema_name_raises():
    classifier = KeywordClassifierLLM()

    with pytest.raises(ValueError):
        classifier.generate_structured(system="", user="", schema_name="something_else", schema={})
