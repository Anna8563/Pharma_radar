from pathlib import Path
import sys

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.clinicaltrials import match_interventions
from core.graph import build_disease_graph
from core.epidemiology import load_default_epidemiology, get_disease_records, latest_year, default_metric
from core.exports import studies_dataframe, studies_xlsx, graph_json_bytes


def test_intervention_alias_matching():
    interventions = [
        {"name": "Olaparib", "otherNames": ["AZD2281"]},
        {"name": "Placebo", "otherNames": []},
    ]
    matches = match_interventions(interventions, ["olaparib", "Lynparza"])
    assert len(matches) == 1
    assert matches[0]["name"] == "Olaparib"
    assert "olaparib" in matches[0]["matched_aliases"]


def test_graph_aggregates_same_mondo_disease():
    studies = [
        {
            "nct_id": "NCT00000001", "conditions": ["Prostate Cancer"],
            "phases": ["PHASE2"], "overall_status": "COMPLETED", "countries": ["United States"],
            "study_type": "INTERVENTIONAL", "eligibility_criteria": "Some criteria",
        },
        {
            "nct_id": "NCT00000002", "conditions": ["Cancer of prostate gland"],
            "phases": ["PHASE3"], "overall_status": "RECRUITING", "countries": ["Japan"],
            "study_type": "INTERVENTIONAL", "eligibility_criteria": "Other criteria",
        },
    ]
    selected = {
        "mondo_id": "MONDO:0008315", "label": "prostate cancer",
        "definition": "A malignant tumor involving the prostate gland.",
        "synonyms": [], "iri": "http://purl.obolibrary.org/obo/MONDO_0008315",
    }
    mappings = {
        "Prostate Cancer": {"selected": selected, "mapping_status": "exact_match"},
        "Cancer of prostate gland": {"selected": selected, "mapping_status": "exact_match"},
    }
    graph = build_disease_graph("olaparib", ["AZD2281"], studies, mappings)
    disease_nodes = [n for n in graph["nodes"] if n["type"] == "target_disease_group"]
    assert len(disease_nodes) == 1
    assert disease_nodes[0]["trial_count"] == 2
    assert len(graph["edges"]) == 1
    assert graph["summary"]["eligibility_filters_applied"] is False


def test_default_epidemiology_contains_latest_prostate_count():
    df = load_default_epidemiology()
    records = get_disease_records(df, "MONDO:0008315")
    assert latest_year(records) == 2025
    assert default_metric(records) == "patients_under_observation_end_year"
    value = records.loc[
        records["metric_code"] == "patients_under_observation_end_year", "value"
    ].iloc[0]
    assert int(value) == 381012


def test_exports_are_created():
    studies = [{
        "nct_id": "NCT00000001", "brief_title": "Example", "conditions": ["Example disease"],
        "phases": ["PHASE2"], "overall_status": "COMPLETED", "study_type": "INTERVENTIONAL",
        "countries": ["United States"], "first_posted": "2025-01-01",
        "source_url": "https://clinicaltrials.gov/study/NCT00000001",
        "matched_interventions": [{"name": "Drug A", "matched_aliases": ["Drug A"]}],
    }]
    assert len(studies_dataframe(studies)) == 1
    assert studies_xlsx(studies, "Drug A").startswith(b"PK")
    graph = build_disease_graph("Drug A", [], studies, {})
    assert graph_json_bytes(graph).startswith(b"{")


def test_condition_classifier_separates_disease_symptom_and_non_disease():
    from core.condition_classifier import classify_condition

    assert classify_condition("Prostate Cancer")["category"] == "disease_or_disorder"
    assert classify_condition("Erectile Dysfunction")["category"] == "disease_or_disorder"
    assert classify_condition("Fatigue")["category"] == "symptom_or_sign"
    assert classify_condition("Pilates Exercise")["category"] == "procedure_or_intervention"
    assert classify_condition("Healthy Males")["category"] == "healthy_volunteer"
    assert classify_condition("Bioequivalence")["category"] == "study_concept_or_outcome"
    assert classify_condition("COPD")["category"] == "disease_or_disorder"


def test_graph_excludes_non_disease_conditions_but_keeps_them_in_catalogue():
    from core.condition_classifier import classify_condition, finalize_classification

    studies = [{
        "nct_id": "NCT00000003",
        "conditions": ["Prostate Cancer", "Pilates Exercise", "Healthy Males", "Fatigue"],
        "phases": ["PHASE2"],
        "overall_status": "COMPLETED",
        "countries": ["United States"],
        "study_type": "INTERVENTIONAL",
        "eligibility_criteria": "Some criteria",
    }]
    selected = {
        "mondo_id": "MONDO:0008315", "label": "prostate cancer",
        "definition": "A malignant tumor involving the prostate gland.",
        "synonyms": [], "iri": "http://purl.obolibrary.org/obo/MONDO_0008315",
    }
    mappings = {
        "Prostate Cancer": {
            "selected": selected,
            "mapping_status": "exact_match",
            "classification": finalize_classification(classify_condition("Prostate Cancer"), {"selected": selected}),
        },
    }
    for condition in ["Pilates Exercise", "Healthy Males", "Fatigue"]:
        initial = classify_condition(condition)
        mappings[condition] = {
            "selected": None,
            "mapping_status": "not_applicable_non_disease",
            "classification": finalize_classification(initial, None),
        }

    graph = build_disease_graph("sildenafil", [], studies, mappings)
    disease_nodes = [n for n in graph["nodes"] if n["type"] == "target_disease_group"]
    assert len(disease_nodes) == 1
    assert disease_nodes[0]["mondo_id"] == "MONDO:0008315"
    assert graph["summary"]["excluded_non_disease_conditions"] == 3
    assert len(graph["condition_catalog"]) == 4


def test_mondo_id_can_be_extracted_when_obo_id_is_empty():
    from core.mondo import extract_mondo_id

    assert extract_mondo_id({
        "obo_id": "",
        "short_form": "MONDO_0008315",
        "iri": "http://purl.obolibrary.org/obo/MONDO_0008315",
    }) == "MONDO:0008315"


def test_known_condition_abbreviations_expand_without_changing_source_label():
    from core.condition_classifier import condition_search_terms

    assert condition_search_terms("COPD") == [
        "COPD", "Chronic Obstructive Pulmonary Disease"
    ]
    assert condition_search_terms("Diabete Mellitus") == [
        "Diabete Mellitus", "Diabetes Mellitus"
    ]


def test_mondo_client_uses_exact_ols_hit_and_short_form():
    from core.mondo import MondoClient

    class FakeResponse:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self.payload

    class FakeSession:
        def __init__(self):
            self.headers = {}
            self.calls = []

        def mount(self, *args, **kwargs):
            return None

        def get(self, url, params=None, timeout=None):
            self.calls.append(dict(params or {}))
            term = {
                "obo_id": "",
                "short_form": "MONDO_0008315",
                "iri": "http://purl.obolibrary.org/obo/MONDO_0008315",
                "label": "prostate cancer",
                "description": "A malignant tumor involving the prostate gland.",
            }
            return FakeResponse({"response": {"numFound": 1, "docs": [term]}})

    client = MondoClient()
    client.session = FakeSession()
    result = client.search("Prostate Cancer")

    assert result["mapping_status"] == "exact_match"
    assert result["selected"]["mondo_id"] == "MONDO:0008315"
    assert result["selected"]["match_type"] == "exact_label"
