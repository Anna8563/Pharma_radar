from __future__ import annotations

import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.gigachat_client import GigaChatClient, GigaChatError, OAUTH_URL
from core.llm_matcher import enrich_condition_mapping, should_use_llm
from core.condition_classifier import classify_condition


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.ok = 200 <= status_code < 300
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self):
        self.posts = []
        self.requests = []
        self.token_calls = 0

    def mount(self, *args, **kwargs):
        return None

    def post(self, url, headers=None, data=None, json=None, timeout=None, verify=True):
        self.posts.append((url, headers or {}, data, json))
        self.token_calls += 1
        return FakeResponse({"access_token": "access-token", "expires_at": 4102444800})

    def request(self, method, url, headers=None, timeout=None, verify=True, **kwargs):
        self.requests.append((method, url, headers or {}, kwargs))
        if url.endswith("/models"):
            return FakeResponse({"data": [{"id": "GigaChat-2-Pro"}, {"id": "GigaChat-2"}]})
        return FakeResponse({
            "choices": [{"message": {"content": '{"answer":"ok"}'}}]
        })


def test_gigachat_oauth_token_is_cached_and_uses_basic_key():
    session = FakeSession()
    client = GigaChatClient(
        authorization_key="base64-client-secret",
        scope="GIGACHAT_API_PERS",
        session=session,
    )

    assert client.get_access_token() == "access-token"
    assert client.get_access_token() == "access-token"
    assert session.token_calls == 1
    url, headers, data, _ = session.posts[0]
    assert url == OAUTH_URL
    assert headers["Authorization"] == "Basic base64-client-secret"
    assert headers["RqUID"]
    assert data["scope"] == "GIGACHAT_API_PERS"


def test_gigachat_lists_models_and_parses_structured_json():
    session = FakeSession()
    client = GigaChatClient(authorization_key="secret", session=session)

    models = client.list_models()
    assert [item["id"] for item in models] == ["GigaChat-2-Pro", "GigaChat-2"]

    result = client.chat_json(
        messages=[{"role": "user", "content": "test"}],
        schema={"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]},
    )
    assert result == {"answer": "ok"}
    assert any(url.endswith("/chat/completions") for _, url, _, _ in session.requests)


def test_gigachat_requires_authorization_key():
    client = GigaChatClient(authorization_key="")
    try:
        client.get_access_token()
    except GigaChatError as exc:
        assert "GIGACHAT_AUTHORIZATION_KEY" in str(exc)
    else:
        raise AssertionError("Expected GigaChatError")


def test_llm_selected_mondo_must_be_one_of_ols_candidates():
    class FakeClient:
        def chat_json(self, **kwargs):
            return {
                "condition_type": "disease_or_disorder",
                "selected_mondo_id": "MONDO:9999999",
                "match_relation": "exact_equivalent",
                "confidence": "high",
                "normalized_search_terms": [],
                "explanation": "test",
            }

    class FakeMondo:
        def search(self, *args, **kwargs):
            return {"candidates": []}

    initial = classify_condition("Unusual clinical term")
    mapping = {"candidates": [{"mondo_id": "MONDO:0008315", "label": "Prostate cancer"}], "selected": None}
    result, _ = enrich_condition_mapping("Unusual clinical term", initial, mapping, FakeClient(), FakeMondo())

    assert result["selected"] is None
    assert result["mapping_status"] == "llm_needs_review"
    assert result["llm_result"]["selected_mondo_id"] == ""
    assert result["llm_result"]["proposed_mondo_id"] == "MONDO:9999999"


def test_llm_accepts_only_high_confidence_exact_candidate():
    class FakeClient:
        def chat_json(self, **kwargs):
            return {
                "condition_type": "disease_or_disorder",
                "selected_mondo_id": "MONDO:0008315",
                "match_relation": "synonym",
                "confidence": "high",
                "normalized_search_terms": [],
                "explanation": "Exact synonym.",
            }

    class FakeMondo:
        def search(self, *args, **kwargs):
            return {"candidates": []}

    initial = classify_condition("Prostate cancer")
    mapping = {
        "candidates": [{
            "mondo_id": "MONDO:0008315",
            "label": "prostate cancer",
            "definition": "A malignant neoplasm of prostate.",
            "synonyms": ["cancer of prostate gland"],
            "score": 0.9,
        }],
        "selected": None,
    }
    result, _ = enrich_condition_mapping("Prostate cancer", initial, mapping, FakeClient(), FakeMondo())

    assert result["selected"]["mondo_id"] == "MONDO:0008315"
    assert result["mapping_status"] == "llm_synonym_match"
    assert result["classification"]["classification_status"] == "classified_by_llm_assisted_mondo"


def test_llm_is_only_requested_for_ambiguous_or_unclassified_conditions():
    assert should_use_llm(classify_condition("Erectile Dysfunction"), {"selected": {"mondo_id": "MONDO:1"}}) is False
    assert should_use_llm(classify_condition("Unfamiliar term"), {"selected": None}) is True
    assert should_use_llm(classify_condition("Prostate Cancer"), {"selected": None}) is True


def test_broader_mondo_match_is_not_automatically_selected():
    class FakeClient:
        def chat_json(self, **kwargs):
            return {
                "condition_type": "disease_or_disorder",
                "selected_mondo_id": "MONDO:0008315",
                "match_relation": "broader",
                "confidence": "high",
                "normalized_search_terms": [],
                "explanation": "Candidate is broader than source term.",
            }

    class FakeMondo:
        def search(self, *args, **kwargs):
            return {"candidates": []}

    initial = classify_condition("Prostate cancer subtype")
    mapping = {
        "candidates": [{"mondo_id": "MONDO:0008315", "label": "prostate cancer"}],
        "selected": None,
    }
    result, _ = enrich_condition_mapping("Prostate cancer subtype", initial, mapping, FakeClient(), FakeMondo())

    assert result["selected"] is None
    assert result["mapping_status"] == "llm_needs_review"


def test_explicit_symptom_rule_is_not_overridden_by_llm():
    assert should_use_llm(classify_condition("Fatigue"), {"selected": None}) is False
