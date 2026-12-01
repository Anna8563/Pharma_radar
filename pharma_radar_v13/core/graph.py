from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .condition_classifier import classify_condition, finalize_classification


def _append_unique(values: list[str], value: str | None) -> None:
    if value and value not in values:
        values.append(value)


def _phase_numbers(study: dict[str, Any]) -> set[int]:
    found = set()
    for phase in study.get("phases", []) or []:
        text = str(phase).upper()
        for number in (1, 2, 3, 4):
            if f"PHASE{number}" in text or f"PHASE {number}" in text:
                found.add(number)
    return found


def _aggregate_evidence(records: list[dict[str, Any]], approvals: list[dict[str, Any]]) -> tuple[str | None, str, bool]:
    if approvals:
        return "A", "approved", True
    positive_b = [item for item in records if item.get("evidence_level") == "B" and item.get("included_as_potential_evidence")]
    positive_c = [item for item in records if item.get("evidence_level") == "C" and item.get("included_as_potential_evidence")]
    late_negative = [
        item for item in records
        if (item.get("efficacy_signal") in {"negative", "mixed"} or item.get("primary_endpoint_status") == "not_met")
        and bool(_phase_numbers({"phases": item.get("phases", [])}) & {3, 4})
    ]
    late_positive = [
        item for item in positive_b
        if bool(_phase_numbers({"phases": item.get("phases", [])}) & {3, 4})
    ]
    if late_negative and not late_positive:
        return None, "mixed_or_conflicting", False
    if positive_b:
        return "B", "positive_clinical_evidence", True
    if positive_c:
        return "C", "preliminary_efficacy_signal", True
    return None, "no_sufficient_evidence", False


def build_target_disease_graph(
    molecule: str,
    aliases: list[str],
    studies: list[dict[str, Any]],
    mondo_mappings: dict[str, dict[str, Any]],
    evidence_assessments: dict[str, dict[str, dict[str, Any]]],
    approved_indications: list[dict[str, Any]],
    hierarchy: dict[str, Any] | None = None,
    query_log: list[dict[str, Any]] | None = None,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Build target-only graph: molecule evidence links plus MONDO is_a hierarchy.

    Conditions without an approved indication or a positive, condition-specific
    clinical evidence assessment are retained in the audit catalogue but do not
    become target-disease nodes.
    """
    hierarchy = hierarchy or {"nodes": [], "edges": [], "root_mondo_id": "MONDO:0000001", "errors": []}
    studies_by_id = {str(study.get("nct_id")): study for study in studies if study.get("nct_id")}
    approvals_by_mondo: dict[str, list[dict[str, Any]]] = {}
    for approval in approved_indications or []:
        mondo_id = str(approval.get("mondo_id") or "").upper()
        if mondo_id:
            approvals_by_mondo.setdefault(mondo_id, []).append(approval)

    evidence_by_mondo: dict[str, dict[str, Any]] = {}
    condition_catalog: dict[str, dict[str, Any]] = {}
    for study in studies:
        nct_id = str(study.get("nct_id") or "")
        study_assessments = evidence_assessments.get(nct_id, {}) or {}
        for condition in study.get("conditions", []) or []:
            mapping = mondo_mappings.get(condition, {}) or {}
            classification = mapping.get("classification") or finalize_classification(classify_condition(condition), mapping)
            selected = mapping.get("selected") if classification.get("category") == "disease_or_disorder" else None
            assessment = study_assessments.get(condition, {})
            entry = condition_catalog.setdefault(condition, {
                "condition": condition,
                "category": classification.get("category"),
                "category_label_ru": classification.get("category_label_ru"),
                "mondo_id": selected.get("mondo_id") if selected else None,
                "mondo_label": selected.get("label") if selected else None,
                "mapping_status": mapping.get("mapping_status"),
                "classification_status": classification.get("classification_status"),
                "classification_method": classification.get("classification_method"),
                "classification_reason": classification.get("reason"),
                "mapping_method": mapping.get("mapping_method"),
                "llm_used": bool(mapping.get("llm_used", False)),
                "llm_result": mapping.get("llm_result"),
                "llm_error": mapping.get("llm_error"),
                "candidates": mapping.get("candidates", []) or [],
                "trial_urls": [],
                "trial_ids": [],
                "trial_count": 0,
                "evidence_assessments": [],
                "target_status": "not_assessed",
            })
            if nct_id and nct_id not in entry["trial_ids"]:
                entry["trial_ids"].append(nct_id)
                entry["trial_count"] += 1
                source_url = study.get("source_url")
                if source_url:
                    entry["trial_urls"].append(source_url)
            if assessment:
                entry["evidence_assessments"].append(assessment)

            if not selected:
                continue
            mondo_id = str(selected.get("mondo_id") or "").upper()
            if not mondo_id:
                continue
            group = evidence_by_mondo.setdefault(mondo_id, {
                "mondo_id": mondo_id,
                "label": selected.get("label") or mondo_id,
                "definition": selected.get("definition"),
                "iri": selected.get("iri"),
                "synonyms": selected.get("synonyms", []),
                "raw_conditions": [],
                "trial_ids": [],
                "evidence_records": [],
                "phases": [],
                "countries": [],
                "statuses": [],
                "mapping_statuses": [],
            })
            _append_unique(group["raw_conditions"], condition)
            _append_unique(group["mapping_statuses"], mapping.get("mapping_status"))
            if nct_id:
                _append_unique(group["trial_ids"], nct_id)
            group["phases"] = sorted(set(group["phases"]) | set(study.get("phases", [])))
            group["countries"] = sorted(set(group["countries"]) | set(study.get("countries", [])))
            _append_unique(group["statuses"], study.get("overall_status"))
            if assessment:
                record = dict(assessment)
                record["condition"] = condition
                record["mondo_id"] = mondo_id
                group["evidence_records"].append(record)

    target_groups: dict[str, dict[str, Any]] = {}
    for mondo_id, group in evidence_by_mondo.items():
        approvals = approvals_by_mondo.get(mondo_id, [])
        level, status, included = _aggregate_evidence(group["evidence_records"], approvals)
        group["approved_indications"] = approvals
        group["evidence_level"] = level
        group["target_status"] = status
        group["is_target"] = included
        group["trial_count"] = len(group["trial_ids"])
        group["positive_evidence_count"] = sum(1 for item in group["evidence_records"] if item.get("included_as_potential_evidence"))
        if included:
            target_groups[mondo_id] = group

    # Approved registry rows can add target indications even if the molecule's
    # current ClinicalTrials.gov search did not return a corresponding trial.
    for mondo_id, approvals in approvals_by_mondo.items():
        if mondo_id not in target_groups:
            first = approvals[0]
            target_groups[mondo_id] = {
                "mondo_id": mondo_id,
                "label": first.get("raw_indication") or mondo_id,
                "definition": None,
                "iri": None,
                "synonyms": [],
                "raw_conditions": [first.get("raw_indication")] if first.get("raw_indication") else [],
                "trial_ids": [],
                "trial_count": 0,
                "evidence_records": [],
                "phases": [],
                "countries": [],
                "statuses": [],
                "mapping_statuses": [],
                "approved_indications": approvals,
                "evidence_level": "A",
                "target_status": "approved",
                "is_target": True,
                "positive_evidence_count": 0,
            }
        else:
            target_groups[mondo_id]["approved_indications"] = approvals
            target_groups[mondo_id]["evidence_level"] = "A"
            target_groups[mondo_id]["target_status"] = "approved"
            target_groups[mondo_id]["is_target"] = True

    hierarchy_nodes = {str(node.get("mondo_id")): dict(node) for node in hierarchy.get("nodes", []) if node.get("mondo_id")}
    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    molecule_node = {
        "id": "molecule:input", "type": "molecule", "label": molecule,
        "aliases": aliases, "is_target": False,
    }
    nodes.append(molecule_node)

    for mondo_id, node in hierarchy_nodes.items():
        if mondo_id in target_groups:
            target = target_groups[mondo_id]
            merged = dict(node)
            merged.update(target)
            merged.update({
                "id": node.get("id") or f"mondo:{mondo_id.replace(':', '_')}",
                "type": "target_disease_group",
                "is_target": True,
            })
            nodes.append(merged)
        else:
            node.setdefault("id", f"mondo:{mondo_id.replace(':', '_')}")
            node.setdefault("type", "hierarchy_category")
            node["is_target"] = False
            nodes.append(node)

    # Ensure target nodes still exist if hierarchy lookup failed.
    existing_ids = {node.get("mondo_id") for node in nodes}
    for mondo_id, target in target_groups.items():
        if mondo_id not in existing_ids:
            nodes.append({
                **target,
                "id": f"mondo:{mondo_id.replace(':', '_')}",
                "type": "target_disease_group",
                "depth": 1,
                "is_target": True,
            })

    for edge in hierarchy.get("edges", []) or []:
        edges.append(dict(edge))
    for mondo_id, target in target_groups.items():
        edges.append({
            "id": f"edge:molecule_target_{mondo_id.replace(':', '_')}",
            "source": molecule_node["id"],
            "target": f"mondo:{mondo_id.replace(':', '_')}",
            "type": "TARGET_INDICATION",
            "evidence_level": target.get("evidence_level"),
            "evidence_count": target.get("positive_evidence_count", 0),
        })

    # Preserve the full audit trail for Conditions that did not qualify as targets.
    for condition, entry in condition_catalog.items():
        records = entry.get("evidence_assessments", [])
        mondo_id = entry.get("mondo_id")
        approvals = approvals_by_mondo.get(str(mondo_id or ""), [])
        level, status, included = _aggregate_evidence(records, approvals)
        entry["target_status"] = status
        entry["evidence_level"] = level
        entry["included_in_target_graph"] = included

    catalogue = sorted(condition_catalog.values(), key=lambda item: item["condition"].casefold())
    excluded = [item for item in catalogue if not item.get("included_in_target_graph")]
    evidence_records = [
        record
        for group in target_groups.values()
        for record in group.get("evidence_records", [])
    ]
    return {
        "schema_version": "3.0.0",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "input": {"molecule": molecule, "aliases": aliases},
        "graph_type": "target_indications_with_mondo_is_a_dag",
        "root": {"mondo_id": hierarchy.get("root_mondo_id", "MONDO:0000001"), "label": "disease"},
        "nodes": nodes,
        "edges": edges,
        "target_diseases": list(target_groups.values()),
        "condition_catalog": catalogue,
        "excluded_conditions": excluded,
        "evidence_assessments": evidence_records,
        "approved_indications": approved_indications or [],
        "hierarchy_errors": hierarchy.get("errors", []),
        "studies": studies,
        "query_log": query_log or [],
        "warnings": warnings or [],
        "summary": {
            "matched_studies": len(studies),
            "unique_conditions": len(condition_catalog),
            "target_diseases": len(target_groups),
            "approved_indications": sum(1 for item in target_groups.values() if item.get("evidence_level") == "A"),
            "positive_clinical_evidence": sum(1 for item in target_groups.values() if item.get("evidence_level") == "B"),
            "preliminary_signals": sum(1 for item in target_groups.values() if item.get("evidence_level") == "C"),
            "excluded_conditions": len(excluded),
            "conditions_with_results": sum(1 for item in catalogue if any(a.get("assessment_status") == "assessed" for a in item.get("evidence_assessments", []))),
            "hierarchy_nodes": sum(1 for node in nodes if node.get("type") in {"ontology_root", "hierarchy_category"}),
            "hierarchy_edges": sum(1 for edge in edges if edge.get("type") == "IS_A"),
            "eligibility_filters_applied": False,
        },
        "limitations": [
            "В целевой граф включаются только проверенные регистрационные показания (уровень A) или condition-specific положительные сигналы по опубликованным результатам клинических исследований (уровни B/C).",
            "Conditions и сам факт проведения исследования не являются доказательством эффективности.",
            "Потенциальные уровни B/C анализируются GigaChat по структурированным результатам ClinicalTrials.gov; каждое такое заключение требует экспертной проверки.",
            "Уровень A учитывается только из загруженного реестра регистраций со статусом verified и ссылкой на первичный регуляторный источник.",
            "Отсутствие результата в ClinicalTrials.gov не означает отсутствие эффективности; оно означает, что приложение не располагает достаточными данными для включения заболевания в целевой граф.",
            "Узкие критерии пациента (стадия, биомаркер, линия, предшествующая терапия) пока не применяются; граф относится к целевому заболеванию/популяции, описанной в исследовании или регистрации.",
            "Иерархические связи IS_A загружаются из MONDO/OLS. Справочные родительские узлы не означают, что препарат исследовался для всех их дочерних заболеваний.",
        ],
    }
