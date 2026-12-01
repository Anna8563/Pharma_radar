from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .condition_classifier import classify_condition, finalize_classification


def _append_unique(values: list[str], value: str | None) -> None:
    if value and value not in values:
        values.append(value)


def build_disease_graph(
    molecule: str,
    aliases: list[str],
    studies: list[dict[str, Any]],
    mondo_mappings: dict[str, dict[str, Any]],
    query_log: list[dict[str, Any]] | None = None,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Build molecule -> disease graph, excluding non-disease Conditions.

    MONDO-mapped disease/disorder concepts become graph nodes. Symptoms,
    interventions, healthy-volunteer labels and study concepts remain in the
    condition catalogue for transparency but are not drawn as diseases.
    """
    groups: dict[str, dict[str, Any]] = {}
    condition_catalog: dict[str, dict[str, Any]] = {}
    study_urls = {study.get("nct_id"): study.get("source_url") for study in studies if study.get("nct_id")}

    for study in studies:
        nct_id = study.get("nct_id")
        for condition in study.get("conditions", []) or []:
            mapping = mondo_mappings.get(condition, {}) or {}
            classification = mapping.get("classification") or finalize_classification(classify_condition(condition), mapping)
            category = classification.get("category", "unclassified")
            selected = mapping.get("selected")

            entry = condition_catalog.setdefault(condition, {
                "condition": condition,
                "category": category,
                "category_label_ru": classification.get("category_label_ru", "Не классифицировано"),
                "classification_status": classification.get("classification_status", "needs_review"),
                "classification_method": classification.get("classification_method"),
                "classification_reason": classification.get("reason"),
                "mapping_status": mapping.get("mapping_status", "not_mapped"),
                "mapping_method": mapping.get("mapping_method"),
                "llm_used": bool(mapping.get("llm_used", False)),
                "llm_result": mapping.get("llm_result"),
                "llm_error": mapping.get("llm_error"),
                "mondo_id": selected.get("mondo_id") if selected else None,
                "mondo_label": selected.get("label") if selected else None,
                "candidates": mapping.get("candidates", []) or [],
                "trial_ids": [],
                "trial_urls": [],
                "mention_count": 0,
            })
            entry["mention_count"] += 1
            if nct_id and nct_id not in entry["trial_ids"]:
                entry["trial_ids"].append(nct_id)
                if study_urls.get(nct_id):
                    entry["trial_urls"].append(study_urls[nct_id])

            # Only disease/disorder concepts can become target disease nodes.
            if category != "disease_or_disorder" or not selected:
                continue

            mondo_id = selected["mondo_id"]
            group = groups.setdefault(mondo_id, {
                "id": f"disease:{mondo_id.replace(':', '_')}",
                "type": "target_disease_group",
                "category": "disease_or_disorder",
                "label": selected.get("label") or mondo_id,
                "mondo_id": mondo_id,
                "definition": selected.get("definition"),
                "synonyms": selected.get("synonyms", []),
                "iri": selected.get("iri"),
                "mapping_status": mapping.get("mapping_status"),
                "mapping_statuses": [],
                "llm_assisted": False,
                "raw_conditions": [],
                "trial_ids": [],
                "trial_count": 0,
                "condition_mentions": 0,
                "phases": [],
                "statuses": [],
                "countries": [],
                "study_types": [],
                "eligibility_criteria_available": 0,
            })
            _append_unique(group["raw_conditions"], condition)
            _append_unique(group["mapping_statuses"], mapping.get("mapping_status"))
            if str(mapping.get("mapping_status", "")).startswith("llm_"):
                group["llm_assisted"] = True
            group["condition_mentions"] += 1
            if nct_id and nct_id not in group["trial_ids"]:
                group["trial_ids"].append(nct_id)
            if study.get("eligibility_criteria") and nct_id not in group.get("eligibility_trial_ids", []):
                group["eligibility_criteria_available"] += 1
                group.setdefault("eligibility_trial_ids", []).append(nct_id)
            group["phases"] = sorted(set(group["phases"]) | set(study.get("phases", [])))
            group["statuses"] = sorted(set(group["statuses"]) | {study.get("overall_status", "Not specified")})
            group["countries"] = sorted(set(group["countries"]) | set(study.get("countries", [])))
            group["study_types"] = sorted(set(group["study_types"]) | {study.get("study_type", "Not specified")})

    molecule_node = {
        "id": "molecule:input",
        "type": "molecule",
        "label": molecule,
        "aliases": aliases,
    }
    nodes = [molecule_node]
    edges = []
    for mondo_id, group in sorted(groups.items(), key=lambda pair: pair[1]["label"].casefold()):
        group["trial_count"] = len(group["trial_ids"])
        group.pop("eligibility_trial_ids", None)
        nodes.append(group)
        edges.append({
            "id": f"edge:molecule_to_{mondo_id.replace(':', '_')}",
            "source": molecule_node["id"],
            "target": group["id"],
            "type": "INVESTIGATED_FOR",
            "evidence_count": group["trial_count"],
        })

    catalogue = sorted(condition_catalog.values(), key=lambda item: item["condition"].casefold())
    excluded = [item for item in catalogue if item["category"] not in ("disease_or_disorder", "unclassified")]
    unmapped_diseases = [
        item for item in catalogue
        if item["category"] == "disease_or_disorder" and not item.get("mondo_id")
    ]
    needs_review = [item for item in catalogue if item["category"] == "unclassified"]

    return {
        "schema_version": "2.1.0",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "input": {"molecule": molecule, "aliases": aliases},
        "graph_type": "one_to_many_molecule_to_mondo_disease",
        "nodes": nodes,
        "edges": edges,
        "condition_catalog": catalogue,
        "excluded_conditions": excluded,
        "unmapped_conditions": unmapped_diseases + needs_review,
        "studies": studies,
        "query_log": query_log or [],
        "warnings": warnings or [],
        "summary": {
            "matched_studies": len(studies),
            "unique_conditions": len(condition_catalog),
            "mapped_mondo_diseases": len(groups),
            "unmapped_disease_conditions": len(unmapped_diseases),
            "needs_review_conditions": len(needs_review),
            "excluded_non_disease_conditions": len(excluded),
            "unmapped_conditions": len(unmapped_diseases) + len(needs_review),
            "nodes": len(nodes),
            "edges": len(edges),
            "eligibility_filters_applied": False,
            "llm_reviewed_conditions": sum(1 for item in condition_catalog.values() if item.get("llm_used")),
            "llm_assisted_mappings": sum(1 for item in condition_catalog.values() if str(item.get("mapping_status", "")).startswith("llm_") and item.get("mondo_id")),
            "llm_errors": sum(1 for item in condition_catalog.values() if item.get("llm_error")),
        },
        "limitations": [
            "The graph includes only Conditions classified as diseases/disorders and mapped to MONDO.",
            "Symptoms, procedures, healthy-volunteer labels and study concepts are retained in condition_catalog but excluded from disease nodes.",
            "Eligibility Criteria are preserved as source text but are not parsed into patient filters in this version.",
            "A MONDO disease-level count is not the same as the number of patients eligible for a particular drug.",
            "Only ClinicalTrials.gov is connected in this MVP; other national trial registries are not yet integrated.",
            "Fuzzy MONDO suggestions are not auto-selected by rules. GigaChat may suggest an exact/synonym candidate only from OLS-returned IDs; such matches are labeled as LLM-assisted and require expert review.",
        ],
    }
