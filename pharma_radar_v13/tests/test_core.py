from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.clinicaltrials import extract_results, match_interventions
from core.graph import build_target_disease_graph
from core.regulatory import get_verified_approvals, normalize_regulatory_registry
import pandas as pd


def _study(nct="NCT00000001", condition="Prostate Cancer", phase="PHASE2"):
    return {
        "nct_id": nct,
        "brief_title": "Study of Drug A in prostate cancer",
        "conditions": [condition],
        "phases": [phase],
        "overall_status": "COMPLETED",
        "study_type": "INTERVENTIONAL",
        "countries": ["United States"],
        "matched_interventions": [{"name": "Drug A", "type": "DRUG", "matched_aliases": ["Drug A"]}],
        "has_results": True,
        "results": {
            "has_results": True,
            "outcomes": [{
                "outcome_id": "OM_1", "type": "PRIMARY", "title": "Objective response rate",
                "description": "Proportion of participants with confirmed response",
                "has_numeric_results": True,
                "classes": [{"title": "Response", "categories": [{"title": "Overall", "measurements": [{"group_id": "G1", "value": "45"}]}]}],
                "analyses": [{"p_value": "0.01", "statistical_method": "Example method"}],
            }],
        },
        "source_url": f"https://clinicaltrials.gov/study/{nct}",
    }


def _mapping():
    selected = {
        "mondo_id": "MONDO:0008315", "label": "prostate cancer",
        "definition": "A malignant neoplasm of prostate.", "synonyms": [],
        "iri": "http://purl.obolibrary.org/obo/MONDO_0008315",
    }
    return {"Prostate Cancer": {
        "selected": selected, "mapping_status": "exact_match",
        "classification": {"category": "disease_or_disorder", "category_label_ru": "Заболевание", "classification_status": "classified_by_mondo"},
    }}


def test_intervention_alias_matching():
    interventions = [{"name": "Olaparib", "otherNames": ["AZD2281"]}, {"name": "Placebo", "otherNames": []}]
    matches = match_interventions(interventions, ["olaparib", "Lynparza"])
    assert len(matches) == 1
    assert matches[0]["name"] == "Olaparib"


def test_extract_results_compacts_outcome_measures():
    raw = {
        "hasResults": True,
        "protocolSection": {"referencesModule": {"references": [{"pmid": "123456", "citation": "Example citation"}]}},
        "resultsSection": {"outcomeMeasuresModule": {"outcomeMeasures": [{
            "type": "PRIMARY", "title": "Overall survival", "timeFrame": "12 months",
            "classes": [{"title": "Overall", "categories": [{"title": "All participants", "measurements": [{"groupId": "G1", "value": "10"}]}]}],
        }]}},
    }
    result = extract_results(raw)
    assert result["has_results"] is True
    assert result["outcome_count"] == 1
    assert result["outcomes"][0]["outcome_id"] == "OM_1"
    assert result["outcomes"][0]["has_numeric_results"] is True
    assert result["references"][0]["url"].endswith("123456/")


def test_graph_excludes_conditions_without_positive_evidence():
    study = _study()
    study["conditions"] = ["Prostate Cancer", "Breast Cancer"]
    mappings = _mapping()
    mappings["Breast Cancer"] = {
        "selected": {"mondo_id": "MONDO:0007254", "label": "breast cancer", "definition": "", "synonyms": []},
        "mapping_status": "exact_match",
        "classification": {"category": "disease_or_disorder", "category_label_ru": "Заболевание", "classification_status": "classified_by_mondo"},
    }
    evidence = {"NCT00000001": {
        "Prostate Cancer": {
            "condition": "Prostate Cancer", "nct_id": "NCT00000001", "evidence_level": "B",
            "included_as_potential_evidence": True, "efficacy_signal": "positive", "phases": ["PHASE2"],
        },
        "Breast Cancer": {
            "condition": "Breast Cancer", "nct_id": "NCT00000001", "evidence_level": None,
            "included_as_potential_evidence": False, "efficacy_signal": "inconclusive", "phases": ["PHASE2"],
        },
    }}
    hierarchy = {
        "root_mondo_id": "MONDO:0000001",
        "nodes": [
            {"id": "mondo:MONDO_0000001", "mondo_id": "MONDO:0000001", "label": "disease", "type": "ontology_root", "depth": 0},
            {"id": "mondo:MONDO_0008315", "mondo_id": "MONDO:0008315", "label": "prostate cancer", "type": "target_disease_group", "depth": 1},
        ],
        "edges": [{"id": "e1", "source": "mondo:MONDO_0000001", "target": "mondo:MONDO_0008315", "type": "IS_A"}],
        "errors": [],
    }
    graph = build_target_disease_graph("Drug A", [], [study], mappings, evidence, [], hierarchy)
    targets = [node for node in graph["nodes"] if node.get("type") == "target_disease_group"]
    assert [node["mondo_id"] for node in targets] == ["MONDO:0008315"]
    assert graph["summary"]["positive_clinical_evidence"] == 1
    assert graph["summary"]["target_diseases"] == 1


def test_approved_registry_requires_verified_status_and_source_url():
    frame = pd.DataFrame([{
        "molecule_terms": "Drug A; Alias A", "raw_indication": "Prostate cancer",
        "mondo_id": "MONDO:0008315", "country": "US", "regulator": "FDA",
        "approval_date": "2025-01-01", "source_title": "Official label",
        "source_url": "https://www.fda.gov/example", "verification_status": "verified", "notes": "",
    }, {
        "molecule_terms": "Drug A", "raw_indication": "Other disease",
        "mondo_id": "MONDO:0000001", "country": "US", "regulator": "FDA",
        "approval_date": "2025-01-01", "source_title": "No source",
        "source_url": "", "verification_status": "verified", "notes": "",
    }, {
        "molecule_terms": "Drug A", "raw_indication": "Unverified disease",
        "mondo_id": "MONDO:0000001", "country": "US", "regulator": "FDA",
        "approval_date": "2025-01-01", "source_title": "Unverified",
        "source_url": "https://www.fda.gov/example", "verification_status": "pending", "notes": "",
    }])
    normalized = normalize_regulatory_registry(frame)
    approvals = get_verified_approvals(normalized, "Drug A", ["Alias A"])
    assert len(approvals) == 1
    assert approvals[0]["evidence_level"] == "A"


def test_target_graph_has_separate_molecule_and_is_a_relations():
    study = _study()
    mapping = _mapping()
    evidence = {"NCT00000001": {"Prostate Cancer": {
        "condition": "Prostate Cancer", "nct_id": "NCT00000001", "evidence_level": "B",
        "included_as_potential_evidence": True, "efficacy_signal": "positive", "phases": ["PHASE2"],
    }}}
    hierarchy = {
        "root_mondo_id": "MONDO:0000001",
        "nodes": [
            {"id": "mondo:MONDO_0000001", "mondo_id": "MONDO:0000001", "label": "disease", "type": "ontology_root", "depth": 0},
            {"id": "mondo:MONDO_0008315", "mondo_id": "MONDO:0008315", "label": "prostate cancer", "type": "target_disease_group", "depth": 1},
        ],
        "edges": [{"id": "is-a", "source": "mondo:MONDO_0000001", "target": "mondo:MONDO_0008315", "type": "IS_A"}],
        "errors": [],
    }
    graph = build_target_disease_graph("Drug A", [], [study], mapping, evidence, [], hierarchy)
    edge_types = {edge["type"] for edge in graph["edges"]}
    assert "TARGET_INDICATION" in edge_types
    assert "IS_A" in edge_types
    assert graph["root"]["mondo_id"] == "MONDO:0000001"


def test_mondo_hierarchy_fetches_direct_is_a_parents_and_keeps_multiple_parents():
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
            self.calls.append((url, params))
            current = (params or {}).get("id")
            if current == "MONDO:0008315":
                terms = [{"obo_id": "MONDO:0000001", "label": "disease", "description": "root"}]
            else:
                terms = []
            return FakeResponse({"_embedded": {"terms": terms}})

    client = MondoClient()
    client.session = FakeSession()
    result = client.get_ancestor_graph(["MONDO:0008315"], max_depth=3)
    ids = {node["mondo_id"] for node in result["nodes"]}
    assert "MONDO:0000001" in ids
    assert "MONDO:0008315" in ids
    assert any(edge["type"] == "IS_A" for edge in result["edges"])


def test_target_and_evidence_exports_are_created():
    from core.exports import target_indications_dataframe, evidence_assessment_dataframe
    graph = {
        "target_diseases": [{
            "mondo_id": "MONDO:0008315", "label": "prostate cancer", "evidence_level": "B",
            "target_status": "positive_clinical_evidence", "trial_count": 1, "trial_ids": ["NCT00000001"],
            "positive_evidence_count": 1, "approved_indications": [], "evidence_records": [],
        }],
        "condition_catalog": [{
            "condition": "Prostate Cancer", "mondo_id": "MONDO:0008315",
            "evidence_assessments": [{"nct_id": "NCT00000001", "evidence_level": "B", "efficacy_signal": "positive", "source_url": "https://clinicaltrials.gov/study/NCT00000001"}],
        }],
    }
    assert len(target_indications_dataframe(graph)) == 1
    assert len(evidence_assessment_dataframe(graph)) == 1
