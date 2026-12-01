from __future__ import annotations

from io import BytesIO
from typing import Any
import json

import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter


def studies_dataframe(studies: list[dict[str, Any]]) -> pd.DataFrame:
    rows = []
    for study in studies:
        matched = study.get("matched_interventions", []) or []
        rows.append({
            "NCT ID": study.get("nct_id"),
            "Study title": study.get("brief_title"),
            "Acronym": study.get("acronym"),
            "Matched intervention": "; ".join(item.get("name", "") for item in matched),
            "Matched intervention type": "; ".join(str(item.get("type") or "") for item in matched),
            "Matched aliases": "; ".join(sorted({alias for item in matched for alias in item.get("matched_aliases", [])})),
            "Intervention other names": "; ".join(sorted({name for item in matched for name in item.get("other_names", [])})),
            "Conditions": "; ".join(study.get("conditions", [])),
            "Phases": "; ".join(study.get("phases", [])),
            "Status": study.get("overall_status"),
            "Study type": study.get("study_type"),
            "Countries": "; ".join(study.get("countries", [])),
            "First posted": study.get("first_posted"),
            "Last updated": study.get("last_update_posted"),
            "Start date": study.get("start_date"),
            "Lead sponsor": study.get("lead_sponsor"),
            "Has published results": bool(study.get("has_results")),
            "Outcome measures": (study.get("results") or {}).get("outcome_count", 0),
            "Outcome measures with data": (study.get("results") or {}).get("outcomes_with_data", 0),
            "ClinicalTrials URL": study.get("source_url"),
        })
    return pd.DataFrame(rows)


def condition_analysis_dataframe(graph: dict[str, Any]) -> pd.DataFrame:
    rows = []
    for item in graph.get("condition_catalog", []):
        candidates = item.get("candidates", []) or []
        rows.append({
            "Condition (source)": item.get("condition"),
            "Category": item.get("category"),
            "Category (RU)": item.get("category_label_ru"),
            "Classification status": item.get("classification_status"),
            "Classification method": item.get("classification_method"),
            "Classification reason": item.get("classification_reason"),
            "MONDO ID": item.get("mondo_id"),
            "MONDO label": item.get("mondo_label"),
            "MONDO status": item.get("mapping_status"),
            "MONDO mapping method": item.get("mapping_method"),
            "LLM used": item.get("llm_used", False),
            "LLM match relation": (item.get("llm_result") or {}).get("match_relation"),
            "LLM confidence": (item.get("llm_result") or {}).get("confidence"),
            "LLM proposed MONDO ID": (item.get("llm_result") or {}).get("proposed_mondo_id"),
            "LLM rejected MONDO ID": (item.get("llm_result") or {}).get("rejected_mondo_id"),
            "LLM explanation": (item.get("llm_result") or {}).get("explanation"),
            "LLM error": item.get("llm_error"),
            "MONDO suggestions": "; ".join(
                f"{c.get('label')} [{c.get('mondo_id')}; score={c.get('score')} ]"
                for c in candidates[:5]
            ),
            "Trial count": len(item.get("trial_ids", [])),
            "Trial IDs": "; ".join(item.get("trial_ids", [])),
            "Trial URLs": "; ".join(item.get("trial_urls", [])),
            "Target status": item.get("target_status"),
            "Evidence level": item.get("evidence_level"),
            "Included in target graph": item.get("included_in_target_graph", False),
            "Evidence assessments": " | ".join(
                f"{a.get('nct_id')}: {a.get('evidence_level') or '-'} / {a.get('efficacy_signal') or '-'} / {a.get('assessment_status') or '-'}"
                for a in item.get("evidence_assessments", [])
            ),
            "Evidence rationale": " | ".join(str(a.get("rationale") or a.get("exclusion_reason") or "") for a in item.get("evidence_assessments", [])),
        })
    return pd.DataFrame(rows)


def target_indications_dataframe(graph: dict[str, Any]) -> pd.DataFrame:
    rows = []
    for item in graph.get("target_diseases", []) or []:
        approvals = item.get("approved_indications", []) or []
        evidence = item.get("evidence_records", []) or []
        rows.append({
            "MONDO ID": item.get("mondo_id"),
            "Target disease": item.get("label"),
            "Evidence level": item.get("evidence_level"),
            "Target status": item.get("target_status"),
            "Countries of approval": "; ".join(sorted({str(a.get("country")) for a in approvals if a.get("country")})),
            "Regulators": "; ".join(sorted({str(a.get("regulator")) for a in approvals if a.get("regulator")})),
            "Trial count": item.get("trial_count", 0),
            "Trial IDs": "; ".join(item.get("trial_ids", [])),
            "Positive evidence assessments": item.get("positive_evidence_count", 0),
            "Approved source URLs": "; ".join(a.get("source_url", "") for a in approvals if a.get("source_url")),
            "Evidence summaries": " | ".join(str(e.get("rationale") or "") for e in evidence),
        })
    return pd.DataFrame(rows)


def evidence_assessment_dataframe(graph: dict[str, Any]) -> pd.DataFrame:
    rows = []
    for condition in graph.get("condition_catalog", []) or []:
        for item in condition.get("evidence_assessments", []) or []:
            rows.append({
                "Condition": condition.get("condition"),
                "MONDO ID": condition.get("mondo_id"),
                "NCT ID": item.get("nct_id"),
                "Evidence level": item.get("evidence_level"),
                "Signal": item.get("efficacy_signal"),
                "Condition specificity": item.get("condition_specificity"),
                "Primary endpoint": item.get("primary_endpoint_status"),
                "Confidence": item.get("confidence"),
                "Assessment status": item.get("assessment_status"),
                "Rationale": item.get("rationale") or item.get("exclusion_reason"),
                "Limitations": "; ".join(item.get("limitations", []) or []),
                "Outcome IDs": "; ".join(item.get("evidence_outcome_ids", []) or []),
                "Source URL": item.get("source_url"),
            })
    return pd.DataFrame(rows)


def studies_xlsx(studies: list[dict[str, Any]], molecule: str, query_log: list[dict[str, Any]] | None = None) -> bytes:
    df = studies_dataframe(studies)
    wb = Workbook()
    ws = wb.active
    ws.title = "Studies"
    if df.empty:
        ws.append(["No studies matched the molecule and current filters."])
    else:
        ws.append(list(df.columns))
        for row in df.itertuples(index=False, name=None):
            ws.append(list(row))
        url_col = list(df.columns).index("ClinicalTrials URL") + 1
        for row_idx in range(2, ws.max_row + 1):
            cell = ws.cell(row=row_idx, column=url_col)
            if cell.value:
                cell.hyperlink = cell.value
                cell.font = Font(color="0563C1", underline="single")
    header_fill = PatternFill("solid", fgColor="17324D")
    for cell in ws[1]:
        cell.fill = header_fill
        cell.font = Font(color="FFFFFF", bold=True)
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    for column_cells in ws.columns:
        max_len = min(max(len(str(cell.value or "")) for cell in column_cells) + 2, 55)
        ws.column_dimensions[get_column_letter(column_cells[0].column)].width = max(14, max_len)

    meta = wb.create_sheet("Export info")
    meta.append(["Field", "Value"])
    meta.append(["Molecule", molecule])
    meta.append(["Studies exported", len(studies)])
    meta.append(["Source", "ClinicalTrials.gov API v2"])
    meta.append(["Export purpose", "Evidence links supporting the displayed disease graph"])
    for cell in meta[1]:
        cell.fill = header_fill
        cell.font = Font(color="FFFFFF", bold=True)
    meta.column_dimensions["A"].width = 24
    meta.column_dimensions["B"].width = 90

    if query_log:
        log_ws = wb.create_sheet("Search log")
        log_ws.append(["Query term", "Pages read", "Records returned"])
        for item in query_log:
            log_ws.append([item.get("query_term"), item.get("pages_read"), item.get("records_returned")])
        for cell in log_ws[1]:
            cell.fill = header_fill
            cell.font = Font(color="FFFFFF", bold=True)
        log_ws.column_dimensions["A"].width = 35
        log_ws.column_dimensions["B"].width = 16
        log_ws.column_dimensions["C"].width = 20

    output = BytesIO()
    wb.save(output)
    return output.getvalue()


def graph_json_bytes(graph: dict[str, Any]) -> bytes:
    return json.dumps(graph, ensure_ascii=False, indent=2).encode("utf-8")
