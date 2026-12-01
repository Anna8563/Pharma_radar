from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.evidence_assessment import assess_study_for_conditions


class FakeClient:
    def __init__(self, response):
        self.response = response
        self.calls = 0

    def chat_json(self, **kwargs):
        self.calls += 1
        return self.response


def study(phase="PHASE2", has_results=True):
    return {
        "nct_id": "NCT00000001",
        "brief_title": "Drug A in prostate cancer",
        "study_type": "INTERVENTIONAL",
        "phases": [phase],
        "overall_status": "COMPLETED",
        "conditions": ["Prostate Cancer"],
        "matched_interventions": [{"name": "Drug A", "type": "DRUG"}],
        "has_results": has_results,
        "source_url": "https://clinicaltrials.gov/study/NCT00000001",
        "results": {
            "has_results": has_results,
            "outcomes": [{
                "outcome_id": "OM_1", "type": "PRIMARY", "title": "Objective response rate",
                "has_numeric_results": True,
                "classes": [{"title": "Response", "categories": [{"title": "All", "measurements": [{"value": "45"}]}]}],
                "analyses": [{"p_value": "0.01"}],
            }] if has_results else [],
        },
    }


def response(primary="met", signal="positive", specificity="direct", outcome_ids=None):
    return {"assessments": [{
        "condition": "Prostate Cancer",
        "condition_specificity": specificity,
        "efficacy_signal": signal,
        "primary_endpoint_status": primary,
        "evidence_outcome_ids": outcome_ids or ["OM_1"],
        "confidence": "high",
        "rationale": "Primary outcome result supports a positive signal.",
        "limitations": ["Requires expert review."],
    }], "overall_note": "Test"}


def test_phase2_positive_primary_endpoint_is_level_b():
    client = FakeClient(response())
    result = assess_study_for_conditions(study(), ["Prostate Cancer"], client)["Prostate Cancer"]
    assert result["evidence_level"] == "B"
    assert result["included_as_potential_evidence"] is True
    assert client.calls == 1


def test_phase1_positive_signal_is_level_c():
    client = FakeClient(response(primary="unclear"))
    result = assess_study_for_conditions(study("PHASE1"), ["Prostate Cancer"], client)["Prostate Cancer"]
    assert result["evidence_level"] == "C"


def test_indirect_condition_is_not_included():
    client = FakeClient(response(specificity="unclear"))
    result = assess_study_for_conditions(study(), ["Prostate Cancer"], client)["Prostate Cancer"]
    assert result["evidence_level"] is None
    assert result["included_as_potential_evidence"] is False


def test_failed_primary_endpoint_is_not_promoted():
    client = FakeClient(response(primary="not_met"))
    result = assess_study_for_conditions(study(), ["Prostate Cancer"], client)["Prostate Cancer"]
    assert result["evidence_level"] is None


def test_no_results_does_not_call_llm():
    client = FakeClient(response())
    result = assess_study_for_conditions(study(has_results=False), ["Prostate Cancer"], client)["Prostate Cancer"]
    assert result["assessment_status"] == "no_results"
    assert client.calls == 0


def test_llm_cannot_cite_unknown_outcome_id():
    client = FakeClient(response(outcome_ids=["OM_999"]))
    result = assess_study_for_conditions(study(), ["Prostate Cancer"], client)["Prostate Cancer"]
    assert result["evidence_level"] is None
    assert result["evidence_outcome_ids"] == []
