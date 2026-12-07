from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
try:
    # Loading Streamlit secrets exports top-level values for both clients and subprocesses.
    st.secrets.get("GIGACHAT_AUTHORIZATION_KEY")
except FileNotFoundError:
    pass
load_dotenv(BASE_DIR / ".env", override=False)
load_dotenv(BASE_DIR.parent / ".env", override=False)

from core.clinicaltrials import ClinicalTrialsClient, ClinicalTrialsError
from core.mondo import MondoClient, MondoLookupError
from core.graph import build_target_disease_graph
from core.condition_classifier import classify_condition, finalize_classification
from core.epidemiology import (
    default_metric, get_disease_records, latest_year, load_default_epidemiology,
    read_epidemiology_upload,
)
from core.exports import (
    graph_json_bytes, studies_dataframe, studies_xlsx, condition_analysis_dataframe,
    target_indications_dataframe, evidence_assessment_dataframe,
)
from core.text_utils import unique_clean
from core.gigachat_client import GigaChatClient, GigaChatError
from core.llm_matcher import enrich_condition_mapping, should_use_llm
from core.evidence_assessment import assess_study_for_conditions, assessment_error
from background_jobs import render_job_sidebar
from run_workspace import render_run_workspace
from trial_search import render_trial_search
from core.regulatory import (
    get_verified_approvals, normalize_regulatory_registry, read_regulatory_upload,
)


def ru(value: str) -> str:
    return value


T = {
    "page_title": "Pharma Radar | Target Indications",
    "title": "Pharma Radar — граф целевых заболеваний",
    "subtitle": "От молекулы к зарегистрированным показаниям и потенциальным целевым заболеваниям на основании клинических доказательств.",
    "search_header": "Поиск молекулы",
    "molecule": "Название молекулы / МНН",
    "aliases": "Алиасы: коды разработки, торговые названия",
    "aliases_help": "Перечислите через запятую или с новой строки. Указывайте только алиасы этой же молекулы.",
    "page_size": "Записей на страницу",
    "max_pages": "Максимум страниц на каждый алиас",
    "build": "Построить граф целевых заболеваний",
    "searching": "Ищем исследования в ClinicalTrials.gov...",
    "mapping": "Сопоставляем заболевания с MONDO...",
    "evidence": "Оцениваем опубликованные результаты клинических исследований...",
    "filters": "Фильтры исследований",
    "phase": "Фаза",
    "status": "Статус",
    "country": "Страны",
    "study_type": "Тип исследования",
    "year": "Год первой публикации",
    "condition_search": "Поиск по названию заболевания",
    "graph_title": "Иерархия целевых заболеваний",
    "graph_help": "Зелёные/синие/жёлтые узлы — целевые заболевания. Серые узлы — родительские категории MONDO. Кликните по целевому заболеванию для просмотра доказательств и статистики РФ.",
    "export": "Выгрузка источников и результатов",
    "xlsx": "Скачать исследования (XLSX)",
    "csv": "Скачать исследования (CSV)",
    "json": "Скачать целевой граф (JSON)",
    "stats": "Статистика по РФ",
    "year_select": "Год данных",
    "region_select": "Регион",
    "metric_select": "Показатель",
    "upload_stats": "Загрузить статистику РФ (CSV/XLSX)",
    "template": "Скачать шаблон статистики",
    "upload_regulatory": "Реестр зарегистрированных показаний",
    "regulatory_template": "Скачать шаблон регистраций",
    "no_stats": "В наборе нет статистики для этого MONDO ID. Загрузите CSV/XLSX с данными по этому заболеванию.",
    "stats_caveat": "Важно: это общая численность пациентов с диагнозом, а не число пациентов, подходящих под конкретную терапию. Стадия, биомаркер и линия лечения пока не фильтруются.",
    "details": "Доказательства по выбранному заболеванию",
    "unmapped": "Аудит заболеваний и оценка доказательств",
    "no_studies": "По текущим фильтрам исследований нет.",
    "no_targets": "Не найдено заболеваний, которые прошли критерии целевого графа. Это не доказывает отсутствие эффективности: возможно, в реестре нет опубликованных результатов или нужна ручная проверка.",
    "matched_studies": "Найдено исследований",
    "target_count": "Целевых заболеваний",
    "approved_count": "Зарегистрировано (A)",
    "positive_count": "Положительные данные (B)",
    "preliminary_count": "Предварительный сигнал (C)",
    "excluded_count": "Не включено в целевой граф",
    "no_selection": "Выберите целевое заболевание на графе, чтобы увидеть доказательства и статистику.",
    "sources_note": "Ссылки на исследования и публикации не выводятся на графе. Они доступны в отдельных выгрузках.",
    "llm_note": "GigaChat анализирует только исследования с опубликованными outcome results. Отсутствие результатов не трактуется как эффективность. Все уровни B/C требуют экспертной проверки.",
    "source_links": "Источники и методология",
    "api_error": "Ошибка внешнего API",
}

METRIC_LABELS = {
    "patients_under_observation_end_year": "Пациенты на учёте на конец года",
    "newly_registered_patients": "Впервые взяты на учёт за год",
    "prevalence_per_100k": "На конец года на 100 тыс. населения",
    "patients_under_observation_5y_plus": "На учёте 5 лет и более",
    "share_5y_plus_pct": "Доля наблюдаемых 5 лет и более",
    "first_year_lethality_pct": "Летальность на первом году",
    "accumulation_index": "Индекс накопления контингента",
    "lethality_pct": "Летальность",
}


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_trials_cached(molecule: str, aliases: tuple[str, ...], page_size: int, max_pages: int):
    return ClinicalTrialsClient().search_molecule(molecule, list(aliases), page_size, max_pages)


@st.cache_data(ttl=86400, show_spinner=False)
def map_condition_cached(condition: str):
    return MondoClient().search(condition, rows=12)


@st.cache_data(ttl=86400, show_spinner=False)
def enrich_condition_cached(condition: str, initial_json: str, mapping_json: str) -> dict[str, Any]:
    initial = json.loads(initial_json)
    mapping = json.loads(mapping_json)
    enriched, _ = enrich_condition_mapping(
        condition=condition,
        initial_classification=initial,
        mapping=mapping,
        client=get_gigachat_client(),
        mondo_client=MondoClient(),
    )
    return enriched


@st.cache_data(ttl=86400, show_spinner=False)
def assess_study_cached(study_json: str, conditions: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    study = json.loads(study_json)
    return assess_study_for_conditions(study, list(conditions), get_gigachat_client())


@st.cache_data(ttl=30 * 86400, show_spinner=False)
def hierarchy_cached(mondo_ids: tuple[str, ...], max_depth: int = 6) -> dict[str, Any]:
    return MondoClient().get_ancestor_graph(list(mondo_ids), max_depth=max_depth, max_nodes=180)


@st.cache_data(ttl=30 * 86400, show_spinner=False)
def validate_mondo_id_cached(mondo_id: str) -> bool:
    return MondoClient().validate_mondo_id(mondo_id)


@st.cache_resource(show_spinner=False)
def get_gigachat_client() -> GigaChatClient:
    return GigaChatClient()


@st.cache_data(show_spinner=False)
def load_default_epi_cached() -> pd.DataFrame:
    return load_default_epidemiology()


def parse_aliases(text: str) -> list[str]:
    raw = text.replace("\n", ",").replace(";", ",")
    return unique_clean([part.strip() for part in raw.split(",")])


def display_region(value: str) -> str:
    if str(value).strip().casefold() in ("russia", "россия", "рф", "russian federation"):
        return "Россия"
    return str(value)


def display_country(value: str) -> str:
    labels = {
        "United States": "США", "United States of America": "США",
        "Japan": "Япония", "China": "Китай", "Russian Federation": "Россия", "Russia": "Россия",
    }
    return labels.get(str(value), str(value))


def display_number(value: float, unit: str) -> str:
    rendered = f"{value:,.1f}" if unit in ("percent", "per_100k", "index") else f"{int(value):,}"
    return rendered.replace(",", " ").replace(".", ",")


def apply_study_filters(
    studies: list[dict[str, Any]], phases: list[str], statuses: list[str], countries: list[str],
    study_types: list[str], years: list[int], condition_query: str,
) -> list[dict[str, Any]]:
    result = []
    query = condition_query.strip().casefold()
    for study in studies:
        if phases and not set(study.get("phases", [])) & set(phases):
            continue
        if statuses and study.get("overall_status") not in statuses:
            continue
        if countries and not set(study.get("countries", [])) & set(countries):
            continue
        if study_types and study.get("study_type") not in study_types:
            continue
        year = study.get("first_posted_year")
        if years and year not in years:
            continue
        if query and not any(query in condition.casefold() for condition in study.get("conditions", [])):
            continue
        result.append(study)
    return result


def make_graph_figure(graph: dict[str, Any], selected_node_id: str | None = None) -> go.Figure:
    nodes = graph.get("nodes", [])
    edges = graph.get("edges", [])
    if not nodes:
        fig = go.Figure()
        fig.update_layout(height=250, xaxis_visible=False, yaxis_visible=False)
        return fig

    molecule = next((node for node in nodes if node.get("type") == "molecule"), None)
    root_mondo_id = graph.get("root", {}).get("mondo_id") or "MONDO:0000001"
    mondo_nodes = [node for node in nodes if node.get("mondo_id") and node["mondo_id"] != root_mondo_id]
    first_depth = min((int(node.get("depth") or 0) for node in mondo_nodes), default=0)
    level_groups: dict[int, list[dict[str, Any]]] = {}
    for node in mondo_nodes:
        level = int(node.get("depth") or 0) - first_depth
        level_groups.setdefault(level, []).append(node)
    max_depth = max(level_groups, default=1)
    for level in level_groups:
        level_groups[level].sort(key=lambda item: (not bool(item.get("is_target")), str(item.get("label", "")).casefold()))

    positions: dict[str, tuple[float, float]] = {}
    for level, group in level_groups.items():
        total = len(group)
        for index, node in enumerate(group):
            y = (total - 1) / 2 - index
            positions[str(node["id"])] = (float(level), float(y))
    if molecule:
        positions[molecule["id"]] = (-1.6, 0.0)

    fig = go.Figure()
    for edge in edges:
        source = str(edge.get("source"))
        target = str(edge.get("target"))
        if source not in positions or target not in positions:
            continue
        x0, y0 = positions[source]
        x1, y1 = positions[target]
        color = "#8B98A5" if edge.get("type") == "IS_A" else "#2F78A8"
        width = 1.4 if edge.get("type") == "IS_A" else 2.2
        dash = "solid" if edge.get("type") == "IS_A" else "dot"
        fig.add_trace(go.Scatter(
            x=[x0, x1, None], y=[y0, y1, None], mode="lines",
            line={"color": color, "width": width, "dash": dash},
            hoverinfo="skip", showlegend=False,
        ))

    if molecule:
        fig.add_trace(go.Scatter(
            x=[positions[molecule["id"]][0]], y=[positions[molecule["id"]][1]],
            mode="markers+text", text=[molecule.get("label", "Molecule")],
            textposition="middle left", textfont={"size": 13, "color": "#17324D"},
            marker={"size": 42, "color": "#246B9A", "line": {"color": "#FFFFFF", "width": 2}},
            customdata=[[molecule["id"]]], hovertemplate="<b>%{text}</b><br>Молекула<extra></extra>",
            showlegend=False,
        ))

    palette = {
        "A": "#16835D", "B": "#2878B9", "C": "#D69A17", None: "#87939E",
    }
    x_values, y_values, labels, custom, hover, colors, sizes = [], [], [], [], [], [], []
    for node in mondo_nodes:
        x, y = positions[str(node["id"])]
        label = str(node.get("label") or node.get("mondo_id"))
        is_target = bool(node.get("is_target"))
        level = node.get("evidence_level")
        x_values.append(x)
        y_values.append(y)
        labels.append(f"{label}<br><sup>{node.get('mondo_id')}</sup>" if is_target else label)
        custom.append([node.get("id")])
        colors.append("#F1B93A" if node.get("id") == selected_node_id else (palette.get(level) if is_target else "#AAB4BE"))
        sizes.append(min(20 + int(node.get("trial_count", 0)) * 2, 38) if is_target else 16)
        hover.append(
            f"<b>{label}</b><br>MONDO: {node.get('mondo_id')}<br>"
            + (f"Статус: {node.get('target_status')}<br>Уровень: {level}<br>Исследований: {node.get('trial_count', 0)}" if is_target else "Родительская категория MONDO")
        )

    fig.add_trace(go.Scatter(
        x=x_values, y=y_values, mode="markers+text", text=labels,
        textposition="middle right", textfont={"size": 10, "color": "#1C2936"},
        marker={"size": sizes, "color": colors, "line": {"color": "#FFFFFF", "width": 1.5}},
        customdata=custom, hovertext=hover, hovertemplate="%{hovertext}<extra></extra>",
        showlegend=False,
    ))
    height = max(600, 36 * len(mondo_nodes) + 180)
    fig.update_layout(
        height=height,
        margin={"l": 25, "r": 280, "t": 35, "b": 35},
        plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)",
        xaxis={"visible": False, "range": [-2.5, max_depth + 4.0], "fixedrange": True},
        yaxis={"visible": False, "fixedrange": True},
        clickmode="event+select", dragmode="pan", showlegend=False,
    )
    return fig


def render_epidemiology(node: dict[str, Any], epi_df: pd.DataFrame) -> None:
    st.subheader(T["stats"])
    mondo_id = node.get("mondo_id", "")
    st.caption(f"MONDO: {mondo_id}")
    records = get_disease_records(epi_df, mondo_id)
    if records.empty:
        st.info(T["no_stats"])
        st.caption("Встроенный набор содержит данные 2025 года для рака предстательной железы (C61 / MONDO:0008315). Для других заболеваний загрузите CSV/XLSX.")
        return
    years = sorted(records["year"].unique().tolist())
    latest = latest_year(records)
    year_options = ["Последний доступный", *[str(year) for year in reversed(years)]]
    selected_year_label = st.selectbox(T["year_select"], year_options, index=0, key=f"epi_year_{mondo_id}")
    selected_year = latest if selected_year_label == "Последний доступный" else int(selected_year_label)
    year_records = records[records["year"] == selected_year].copy()
    regions = sorted(year_records["region"].dropna().astype(str).unique().tolist())
    default_region = next((region for region in regions if region.casefold() in ("russia", "россия", "рф")), regions[0] if regions else "")
    selected_region = st.selectbox(
        T["region_select"], regions,
        index=regions.index(default_region) if default_region in regions else 0,
        format_func=display_region, key=f"epi_region_{mondo_id}_{selected_year}",
    ) if regions else ""
    if selected_region:
        year_records = year_records[year_records["region"] == selected_region]
    metric_codes = year_records["metric_code"].dropna().unique().tolist()
    preferred = default_metric(year_records)
    metric_labels = {code: METRIC_LABELS.get(code, code) for code in metric_codes}
    metric_options = sorted(metric_codes, key=lambda code: (0 if code == preferred else 1, metric_labels[code]))
    selected_metric = st.selectbox(
        T["metric_select"], metric_options,
        format_func=lambda code: metric_labels.get(code, code),
        key=f"epi_metric_{mondo_id}_{selected_year}_{selected_region}",
    ) if metric_options else None
    selected_rows = year_records[year_records["metric_code"] == selected_metric] if selected_metric else year_records
    if not selected_rows.empty:
        row = selected_rows.iloc[0]
        st.metric(metric_labels.get(selected_metric, selected_metric), display_number(float(row["value"]), str(row["unit"])))
        st.caption(f"{selected_year} | {display_region(selected_region)} | {row['data_status']}")
        if row.get("source_url"):
            st.markdown(f"[Открыть источник статистики]({row['source_url']})")
        st.caption(f"Таблица {row.get('source_table', '')}; страница {row.get('source_page', '')}")
        if row.get("notes"):
            st.caption(str(row["notes"]))
    display = year_records.copy()
    display["metric_label_ru"] = display["metric_code"].map(lambda code: METRIC_LABELS.get(code, code))
    st.dataframe(display[["metric_label_ru", "value", "unit", "source_title", "source_page", "source_table"]].rename(columns={
        "metric_label_ru": "Показатель", "value": "Значение", "unit": "Единица",
        "source_title": "Источник", "source_page": "Страница", "source_table": "Таблица",
    }), use_container_width=True, hide_index=True)
    st.warning(T["stats_caveat"])


def _build_mappings(conditions: list[str], use_gigachat: bool, progress=None) -> tuple[dict[str, dict[str, Any]], int, int, list[str]]:
    mappings: dict[str, dict[str, Any]] = {}
    llm_reviewed = 0
    llm_errors = 0
    warnings = []
    skip_categories = {
        "symptom_or_sign", "procedure_or_intervention", "healthy_volunteer",
        "population_characteristic", "study_concept_or_outcome", "other_non_disease",
    }
    for index, condition in enumerate(conditions, start=1):
        initial = classify_condition(condition)
        if initial.get("category") in skip_categories:
            mapping = {
                "raw_condition": condition, "mapping_status": "not_applicable_non_disease",
                "selected": None, "candidates": [],
                "mapping_method": "Skipped by deterministic Condition classification rules",
            }
            mapping["classification"] = finalize_classification(initial, mapping)
            mappings[condition] = mapping
            continue
        try:
            mapping = map_condition_cached(condition)
            if use_gigachat and should_use_llm(initial, mapping):
                try:
                    mapping = enrich_condition_cached(
                        condition,
                        json.dumps(initial, ensure_ascii=False, sort_keys=True),
                        json.dumps(mapping, ensure_ascii=False, sort_keys=True),
                    )
                    llm_reviewed += 1
                except GigaChatError as exc:
                    mapping["llm_used"] = True
                    mapping["llm_error"] = str(exc)
                    llm_errors += 1
                    warnings.append(f"GigaChat mapping: {condition}: {exc}")
                    mapping["classification"] = finalize_classification(initial, mapping)
            else:
                mapping["classification"] = finalize_classification(initial, mapping)
            mappings[condition] = mapping
        except MondoLookupError as exc:
            mapping = {"raw_condition": condition, "mapping_status": "lookup_error", "selected": None, "candidates": [], "error": str(exc)}
            if use_gigachat and initial.get("category") == "unclassified":
                try:
                    mapping = enrich_condition_cached(
                        condition,
                        json.dumps(initial, ensure_ascii=False, sort_keys=True),
                        json.dumps(mapping, ensure_ascii=False, sort_keys=True),
                    )
                    llm_reviewed += 1
                except GigaChatError as llm_exc:
                    mapping["llm_used"] = True
                    mapping["llm_error"] = str(llm_exc)
                    llm_errors += 1
            mapping["classification"] = mapping.get("classification") or finalize_classification(initial, mapping)
            mappings[condition] = mapping
            warnings.append(str(exc))
        if progress:
            progress.progress(index / max(len(conditions), 1), text=f"{T['mapping']} {index}/{len(conditions)}")
    return mappings, llm_reviewed, llm_errors, warnings


def _build_evidence_assessments(
    studies: list[dict[str, Any]], mappings: dict[str, dict[str, Any]],
    use_evidence_llm: bool, max_evidence_studies: int, progress=None,
) -> tuple[dict[str, dict[str, dict[str, Any]]], int, int, list[str]]:
    evidence: dict[str, dict[str, dict[str, Any]]] = {}
    llm_studies = 0
    errors = 0
    warnings = []
    eligible_studies = []
    for study in studies:
        mapped_conditions = [
            condition for condition in (study.get("conditions", []) or [])
            if (mappings.get(condition, {}).get("selected") is not None)
            and (mappings.get(condition, {}).get("classification", {}).get("category") == "disease_or_disorder")
        ]
        if mapped_conditions:
            eligible_studies.append((study, mapped_conditions))
    result_studies = [item for item in eligible_studies if (item[0].get("results") or {}).get("outcomes")]
    assessed_ids = {str(item[0].get("nct_id")) for item in result_studies[:max_evidence_studies]} if use_evidence_llm else set()

    for index, (study, mapped_conditions) in enumerate(eligible_studies, start=1):
        nct_id = str(study.get("nct_id") or "")
        evidence[nct_id] = {}
        outcomes = (study.get("results") or {}).get("outcomes", []) or []
        if not study.get("has_results") or not outcomes:
            for condition in mapped_conditions:
                evidence[nct_id][condition] = {
                    "condition": condition, "nct_id": nct_id, "source_url": study.get("source_url"),
                    "evidence_level": None, "included_as_potential_evidence": False,
                    "assessment_status": "no_results",
                    "exclusion_reason": "В ClinicalTrials.gov нет опубликованных Results/outcome measures.",
                    "requires_expert_review": True,
                }
        elif not use_evidence_llm:
            for condition in mapped_conditions:
                evidence[nct_id][condition] = {
                    "condition": condition, "nct_id": nct_id, "source_url": study.get("source_url"),
                    "evidence_level": None, "included_as_potential_evidence": False,
                    "assessment_status": "llm_disabled",
                    "exclusion_reason": "Оценка клинической эффективности через GigaChat отключена.",
                    "requires_expert_review": True,
                }
        elif nct_id not in assessed_ids:
            for condition in mapped_conditions:
                evidence[nct_id][condition] = {
                    "condition": condition, "nct_id": nct_id, "source_url": study.get("source_url"),
                    "evidence_level": None, "included_as_potential_evidence": False,
                    "assessment_status": "assessment_limit",
                    "exclusion_reason": "Исследование не вошло в установленный лимит LLM-оценки.",
                    "requires_expert_review": True,
                }
        else:
            try:
                study_json = json.dumps(study, ensure_ascii=False, sort_keys=True)
                assessed = assess_study_cached(study_json, tuple(mapped_conditions))
                evidence[nct_id].update(assessed)
                llm_studies += 1
            except GigaChatError as exc:
                errors += 1
                warnings.append(f"GigaChat evidence {nct_id}: {exc}")
                for condition in mapped_conditions:
                    evidence[nct_id][condition] = assessment_error(condition, study, exc)
        if progress:
            progress.progress(index / max(len(eligible_studies), 1), text=f"{T['evidence']} {index}/{len(eligible_studies)}")
    return evidence, llm_studies, errors, warnings


def _prepare_graph(
    molecule: str, aliases: list[str], studies: list[dict[str, Any]], mappings: dict[str, dict[str, Any]],
    evidence: dict[str, dict[str, dict[str, Any]]], approvals: list[dict[str, Any]],
    query_log: list[dict[str, Any]], warnings: list[str], max_depth: int,
) -> dict[str, Any]:
    first_pass = build_target_disease_graph(molecule, aliases, studies, mappings, evidence, approvals, hierarchy=None, query_log=query_log, warnings=warnings)
    target_ids = tuple(sorted({item["mondo_id"] for item in first_pass.get("target_diseases", []) if item.get("mondo_id")}))
    if target_ids:
        try:
            hierarchy = hierarchy_cached(target_ids, max_depth)
        except MondoLookupError as exc:
            hierarchy = {"nodes": [], "edges": [], "root_mondo_id": "MONDO:0000001", "errors": [str(exc)]}
    else:
        hierarchy = {"nodes": [], "edges": [], "root_mondo_id": "MONDO:0000001", "errors": []}
    return build_target_disease_graph(molecule, aliases, studies, mappings, evidence, approvals, hierarchy=hierarchy, query_log=query_log, warnings=warnings)


def read_radar_molecule(db, mol_id):
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        row = connection.execute(
            "SELECT canonical_name, aliases FROM molecules WHERE mol_id = ?", (mol_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"Молекула {mol_id} отсутствует в {db.name}.")
        ids = tuple(study_id for (study_id,) in connection.execute(
            "SELECT DISTINCT study_id FROM study_molecules WHERE mol_id = ? ORDER BY study_id",
            (mol_id,),
        ) if re.fullmatch(r"NCT[0-9]{8}", study_id))
    if not ids:
        raise ValueError(f"Для {mol_id} в базе нет связанных NCT.")
    return row[0], json.loads(row[1]), ids


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_radar_trials(ids, terms):
    return ClinicalTrialsClient().fetch_by_ids(ids, terms)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--radar-db", type=Path)
    parser.add_argument("--mol-id")
    options = parser.parse_args()
    if bool(options.radar_db) != bool(options.mol_id):
        parser.error("--radar-db и --mol-id передаются вместе.")
    radar_name, radar_aliases, radar_ids = "", [], ()
    if options.radar_db:
        try:
            radar_name, radar_aliases, radar_ids = read_radar_molecule(options.radar_db, options.mol_id)
        except (sqlite3.Error, ValueError) as exc:
            st.error(f"Не удалось прочитать прогон радара: {exc}")
            st.stop()
    st.set_page_config(page_title=T["page_title"], page_icon="🧬", layout="wide")
    if not options.radar_db:
        results_page = "Сводка по препарату"
        page = st.sidebar.radio(
            "Раздел", ("Поиск исследований", "Граф показаний", "Карта когорт", results_page),
        )
        with st.sidebar:
            render_job_sidebar()
        if page == "Поиск исследований":
            render_trial_search()
            return
        if page in {"Карта когорт", results_page}:
            render_run_workspace(page)
            return
    st.title(T["title"])
    st.caption(T["subtitle"])
    with st.expander("Как пользоваться"):
        st.markdown(
            f"1. Укажите **{T['molecule']}** в боковом меню или используйте молекулу, уже выбранную из прогона.\n"
            f"2. Нажмите **{T['build']}**.\n"
            "3. Выберите узел графа, чтобы посмотреть данные по показанию и связанные исследования."
        )
    template_path = BASE_DIR / "data" / "epidemiology_template.csv"
    regulatory_template_path = BASE_DIR / "data" / "regulatory_indications_template.csv"
    client = get_gigachat_client()

    with st.sidebar:
        st.header("Интеллектуальный анализ")
        if client.is_configured:
            use_gigachat_mapping = st.checkbox(
                "GigaChat: нормализация Conditions", value=True, key="use_gigachat_mapping",
                help="Используется для неоднозначных названий и выбора среди MONDO-кандидатов OLS.",
            )
            use_evidence_llm = st.checkbox(
                "GigaChat: оценка клинических результатов", value=True, key="use_evidence_llm",
                help="Оценивает только исследования с опубликованными outcome results. Положительные B/C требуют экспертной проверки.",
            )
            max_evidence_studies = st.slider("Максимум исследований для LLM-оценки", 1, 100, 30, key="max_evidence_studies")
            st.caption(f"Модель: {client.model} | Scope: {client.scope}")
            if st.button("Проверить подключение GigaChat", use_container_width=True):
                try:
                    connection = client.test_connection()
                    if connection["model_available"]:
                        st.success(f"GigaChat доступен: {connection['configured_model']}")
                    else:
                        st.warning(f"Авторизация работает, но модель {connection['configured_model']} не найдена. Доступные: {', '.join(connection['models'][:12])}")
                except GigaChatError as exc:
                    st.error(f"GigaChat: {exc}")
        else:
            use_gigachat_mapping = False
            use_evidence_llm = False
            max_evidence_studies = 30
            st.warning("Укажите GIGACHAT_AUTHORIZATION_KEY в настройках Secrets приложения или в локальном .env. Будут учитываться только подтверждённые регистрации из загруженного реестра.")

        st.divider()
        st.header(T["search_header"])
        with st.form("molecule_search_form"):
            molecule = st.text_input(T["molecule"], value=radar_name, placeholder="Olaparib", disabled=bool(radar_ids))
            aliases_text = st.text_area(T["aliases"], value=", ".join(radar_aliases), placeholder="AZD2281, Lynparza", help=T["aliases_help"], disabled=bool(radar_ids))
            if radar_ids:
                st.caption(f"NCT из radar.db: {', '.join(radar_ids)}")
            else:
                page_size = st.select_slider(T["page_size"], options=[20, 50, 100], value=100)
                max_pages = st.slider(T["max_pages"], min_value=1, max_value=5, value=2)
            max_hierarchy_depth = st.slider("Глубина иерархии MONDO", 1, 8, 6)
            submitted = st.form_submit_button(T["build"], type="primary", use_container_width=True)

        st.divider()
        st.subheader(T["upload_stats"])
        uploaded_epi = st.file_uploader("Статистика: CSV/XLSX", type=["csv", "xlsx"], key="epi_upload")
        st.download_button(T["template"], data=template_path.read_bytes(), file_name="epidemiology_template.csv", mime="text/csv", use_container_width=True)
        st.divider()
        st.subheader(T["upload_regulatory"])
        uploaded_regulatory = st.file_uploader("Подтверждённые показания: CSV/XLSX", type=["csv", "xlsx"], key="regulatory_upload")
        st.download_button(T["regulatory_template"], data=regulatory_template_path.read_bytes(), file_name="regulatory_indications_template.csv", mime="text/csv", use_container_width=True)

    if uploaded_epi is not None:
        try:
            epi_df = read_epidemiology_upload(uploaded_epi.name, uploaded_epi.getvalue())
            st.sidebar.success("Статистика загружена")
        except Exception as exc:
            st.sidebar.error(f"Ошибка статистики: {exc}")
            epi_df = load_default_epi_cached()
    else:
        epi_df = load_default_epi_cached()

    if uploaded_regulatory is not None:
        try:
            regulatory_df = read_regulatory_upload(uploaded_regulatory.name, uploaded_regulatory.getvalue())
            st.sidebar.success(f"Строк реестра регистраций: {len(regulatory_df)}")
        except Exception as exc:
            st.sidebar.error(f"Ошибка реестра регистраций: {exc}")
            regulatory_df = pd.DataFrame()
    else:
        regulatory_df = pd.DataFrame(columns=[
            "molecule_terms", "raw_indication", "mondo_id", "country", "regulator",
            "approval_date", "source_title", "source_url", "verification_status", "notes",
        ])

    if submitted:
        if not molecule.strip():
            st.sidebar.error("Введите название молекулы.")
        else:
            aliases = parse_aliases(aliases_text)
            with st.spinner(T["searching"]):
                try:
                    if radar_ids:
                        studies, query_log, unmatched_count = fetch_radar_trials(
                            radar_ids, tuple(unique_clean([molecule, *aliases]))
                        )
                        failed_ids = [item["query_term"] for item in query_log if item.get("error")]
                        if failed_ids:
                            st.warning("Не удалось загрузить записи: " + ", ".join(failed_ids))
                    else:
                        studies, query_log, unmatched_count = fetch_trials_cached(
                            molecule.strip(), tuple(aliases), int(page_size), int(max_pages)
                        )
                except ClinicalTrialsError as exc:
                    st.error(f"{T['api_error']}: {exc}")
                    studies, query_log, unmatched_count = [], [], 0
            if studies:
                conditions = unique_clean([condition for study in studies for condition in study.get("conditions", [])])
                progress = st.progress(0.0, text=T["mapping"])
                mappings, mapping_llm_count, mapping_errors, mapping_warnings = _build_mappings(conditions, bool(use_gigachat_mapping), progress)
                progress.empty()
                mapped_disease_conditions = [
                    condition for condition in conditions
                    if mappings.get(condition, {}).get("selected")
                    and mappings.get(condition, {}).get("classification", {}).get("category") == "disease_or_disorder"
                ]
                approved_candidates = get_verified_approvals(regulatory_df, molecule.strip(), aliases)
                approved = []
                approval_warnings = []
                for approval in approved_candidates:
                    try:
                        if validate_mondo_id_cached(approval["mondo_id"]):
                            approved.append(approval)
                        else:
                            approval_warnings.append(f"MONDO ID не найден в OLS: {approval['mondo_id']} ({approval.get('raw_indication')})")
                    except MondoLookupError as exc:
                        approval_warnings.append(f"Не удалось проверить MONDO ID {approval['mondo_id']}: {exc}")
                evidence_progress = st.progress(0.0, text=T["evidence"])
                evidence, evidence_llm_studies, evidence_errors, evidence_warnings = _build_evidence_assessments(
                    studies, mappings, bool(use_evidence_llm), int(max_evidence_studies), evidence_progress,
                )
                evidence_progress.empty()
                warnings = mapping_warnings + evidence_warnings + approval_warnings
                graph = _prepare_graph(
                    molecule.strip(), aliases, studies, mappings, evidence, approved,
                    query_log, warnings, int(max_hierarchy_depth),
                )
                st.session_state["radar_molecule"] = molecule.strip()
                st.session_state["radar_aliases"] = aliases
                st.session_state["radar_studies"] = studies
                st.session_state["radar_mappings"] = mappings
                st.session_state["radar_evidence"] = evidence
                st.session_state["radar_approvals"] = approved
                st.session_state["radar_graph"] = graph
                st.session_state["radar_query_log"] = query_log
                st.session_state["radar_unmatched_count"] = unmatched_count
                st.session_state["radar_mapping_llm_count"] = mapping_llm_count
                st.session_state["radar_mapping_errors"] = mapping_errors
                st.session_state["radar_evidence_llm_studies"] = evidence_llm_studies
                st.session_state["radar_evidence_errors"] = evidence_errors
                st.session_state["radar_use_evidence_llm"] = bool(use_evidence_llm)
                st.session_state["selected_target_node"] = None
                st.session_state["search_complete"] = True
            else:
                st.session_state["radar_molecule"] = molecule.strip()
                st.session_state["radar_aliases"] = aliases
                st.session_state["radar_studies"] = []
                st.session_state["radar_graph"] = None
                st.session_state["search_complete"] = True
                st.warning("Исследования не найдены. Проверьте МНН и алиасы.")

    graph_base = st.session_state.get("radar_graph")
    if not graph_base:
        st.info("Введите молекулу и нажмите «Построить граф целевых заболеваний».")
        st.markdown("Источники: ClinicalTrials.gov API v2, MONDO/OLS4, GigaChat API. Зарегистрированные показания принимаются из отдельного проверяемого реестра.")
        st.stop()

    all_studies = st.session_state.get("radar_studies", [])
    molecule_name = st.session_state.get("radar_molecule", "")
    aliases = st.session_state.get("radar_aliases", [])
    mappings = st.session_state.get("radar_mappings", {})
    evidence = st.session_state.get("radar_evidence", {})
    approvals = st.session_state.get("radar_approvals", [])

    with st.sidebar:
        st.divider()
        st.header(T["filters"])
        phase_options = sorted({phase for study in all_studies for phase in study.get("phases", [])})
        status_options = sorted({study.get("overall_status", "Not specified") for study in all_studies})
        country_options = sorted({country for study in all_studies for country in study.get("countries", [])})
        type_options = sorted({study.get("study_type", "Not specified") for study in all_studies})
        year_options = sorted({study.get("first_posted_year") for study in all_studies if study.get("first_posted_year")})
        selected_phases = st.multiselect(T["phase"], phase_options, default=phase_options)
        selected_statuses = st.multiselect(T["status"], status_options, default=status_options)
        selected_countries = st.multiselect(T["country"], country_options, default=country_options, format_func=display_country)
        selected_types = st.multiselect(T["study_type"], type_options, default=type_options)
        selected_years = st.multiselect(T["year"], year_options, default=year_options)
        condition_query = st.text_input(T["condition_search"], value="")

    filtered_studies = apply_study_filters(all_studies, selected_phases, selected_statuses, selected_countries, selected_types, selected_years, condition_query)
    filtered_ids = {str(study.get("nct_id")) for study in filtered_studies}
    filtered_evidence = {nct: rows for nct, rows in evidence.items() if nct in filtered_ids}
    filtered_graph = _prepare_graph(
        molecule_name, aliases, filtered_studies, mappings, filtered_evidence, approvals,
        graph_base.get("query_log", []), graph_base.get("warnings", []), int(max_hierarchy_depth) if "max_hierarchy_depth" in locals() else 6,
    )

    summary = filtered_graph["summary"]
    metric_cols = st.columns(6)
    metric_cols[0].metric(T["matched_studies"], len(filtered_studies))
    metric_cols[1].metric(T["target_count"], summary["target_diseases"])
    metric_cols[2].metric(T["approved_count"], summary["approved_indications"])
    metric_cols[3].metric(T["positive_count"], summary["positive_clinical_evidence"])
    metric_cols[4].metric(T["preliminary_count"], summary["preliminary_signals"])
    metric_cols[5].metric(T["excluded_count"], summary["excluded_conditions"])

    evidence_cols = st.columns(3)
    evidence_cols[0].metric("Исследований с Results", sum(1 for study in filtered_studies if (study.get("results") or {}).get("outcomes")))
    evidence_cols[1].metric("Исследований оценено GigaChat", st.session_state.get("radar_evidence_llm_studies", 0))
    evidence_cols[2].metric("Ошибок GigaChat", st.session_state.get("radar_evidence_errors", 0) + st.session_state.get("radar_mapping_errors", 0))

    st.subheader(T["graph_title"])
    st.caption(T["graph_help"])
    st.caption("A — зарегистрированное показание; B — положительные клинические результаты; C — предварительный сигнал. Родительские узлы MONDO — справочная иерархия, а не отдельные показания.")
    if not filtered_studies and not approvals:
        st.warning(T["no_studies"])
    elif not filtered_graph.get("target_diseases"):
        st.warning(T["no_targets"])
        if not client.is_configured:
            st.info("Подключите GigaChat или загрузите проверенный реестр зарегистрированных показаний. Без оценки опубликованных результатов потенциальные показания автоматически не добавляются.")
    else:
        target_nodes = [node for node in filtered_graph["nodes"] if node.get("type") == "target_disease_group"]
        target_ids = [node["id"] for node in target_nodes]
        selected_id = st.session_state.get("selected_target_node")
        if selected_id not in target_ids:
            selected_id = None
            st.session_state["selected_target_node"] = None
        signature = hashlib.sha1("|".join(sorted(target_ids)).encode("utf-8")).hexdigest()[:10]
        fig = make_graph_figure(filtered_graph, selected_id)
        event = st.plotly_chart(
            fig, key=f"target_graph_{signature}", on_select="rerun", selection_mode="points",
            use_container_width=True, config={"displaylogo": False, "scrollZoom": True},
        )
        points = []
        try:
            points = event.selection.points
        except Exception:
            try:
                points = event.get("selection", {}).get("points", [])
            except Exception:
                points = []
        if points:
            custom = points[0].get("customdata")
            selected = custom[0] if isinstance(custom, (list, tuple)) and custom else custom
            if selected and str(selected).startswith("mondo:") and str(selected) != selected_id:
                selected_node = next((node for node in target_nodes if node.get("id") == selected), None)
                if selected_node:
                    st.session_state["selected_target_node"] = str(selected)
                    st.rerun()

        selected_node = next((node for node in target_nodes if node.get("id") == selected_id), None)
        if selected_node:
            with st.container(border=True):
                st.subheader(T["details"])
                st.markdown(f"### {selected_node.get('label')}")
                st.caption(f"MONDO: {selected_node.get('mondo_id')}")
                level = selected_node.get("evidence_level")
                if level == "A":
                    st.success("A — зарегистрированное показание")
                elif level == "B":
                    st.info("B — положительные клинические результаты; требуется экспертная проверка")
                elif level == "C":
                    st.warning("C — предварительный сигнал эффективности; требуется экспертная проверка")
                if selected_node.get("definition"):
                    st.write(selected_node["definition"])
                cols = st.columns(3)
                cols[0].metric("Исследований", selected_node.get("trial_count", 0))
                cols[1].metric("Положительных оценок", selected_node.get("positive_evidence_count", 0))
                cols[2].metric("Стран регистрации", len({item.get("country") for item in selected_node.get("approved_indications", []) if item.get("country")}))
                if selected_node.get("approved_indications"):
                    st.markdown("**Зарегистрированные показания**")
                    st.dataframe(pd.DataFrame(selected_node["approved_indications"])[["country", "regulator", "approval_date", "source_title", "source_url"]], use_container_width=True, hide_index=True)
                if selected_node.get("evidence_records"):
                    st.markdown("**Клинические доказательства**")
                    for record in selected_node["evidence_records"]:
                        with st.expander(f"{record.get('nct_id')} · уровень {record.get('evidence_level') or 'не присвоен'} · {record.get('efficacy_signal', 'нет оценки')}"):
                            st.write(record.get("rationale") or record.get("exclusion_reason") or "Нет пояснения.")
                            st.caption(f"Condition: {record.get('condition')} | Специфичность: {record.get('condition_specificity')} | Первичная конечная точка: {record.get('primary_endpoint_status')}")
                            if record.get("limitations"):
                                st.write("**Ограничения:** " + "; ".join(record["limitations"]))
                            if record.get("source_url"):
                                st.markdown(f"[Открыть исследование {record.get('nct_id')}]({record['source_url']})")
                            for outcome in record.get("evidence_outcomes", []):
                                st.markdown(f"**{outcome.get('type')}: {outcome.get('title')}**")
                                if outcome.get("description"):
                                    st.caption(outcome["description"])
                                if outcome.get("analyses"):
                                    st.json(outcome["analyses"])
                                if outcome.get("classes"):
                                    st.json(outcome["classes"])
                if selected_node.get("trial_ids"):
                    st.caption("Поддерживающие исследования: " + ", ".join(selected_node["trial_ids"]))
                render_epidemiology(selected_node, epi_df)
        else:
            st.info(T["no_selection"])

    st.subheader(T["export"])
    st.caption(T["sources_note"])
    export_cols = st.columns(3)
    export_cols[0].download_button(
        T["xlsx"], data=studies_xlsx(filtered_studies, molecule_name, graph_base.get("query_log", [])),
        file_name=f"{molecule_name.replace(' ', '_')}_clinical_trials.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", use_container_width=True,
    )
    export_cols[1].download_button(
        T["csv"], data=studies_dataframe(filtered_studies).to_csv(index=False).encode("utf-8-sig"),
        file_name=f"{molecule_name.replace(' ', '_')}_clinical_trials.csv", mime="text/csv", use_container_width=True,
    )
    export_cols[2].download_button(
        T["json"], data=graph_json_bytes(filtered_graph),
        file_name=f"{molecule_name.replace(' ', '_')}_target_disease_graph.json", mime="application/json", use_container_width=True,
    )

    condition_df = condition_analysis_dataframe(filtered_graph)
    export_more = st.columns(3)
    export_more[0].download_button(
        "Скачать аудит Conditions (CSV)",
        data=condition_df.to_csv(index=False).encode("utf-8-sig"),
        file_name=f"{molecule_name.replace(' ', '_')}_condition_evidence_audit.csv", mime="text/csv",
        use_container_width=True,
    )
    targets_df = target_indications_dataframe(filtered_graph)
    export_more[1].download_button(
        "Скачать целевые показания (CSV)",
        data=targets_df.to_csv(index=False).encode("utf-8-sig"),
        file_name=f"{molecule_name.replace(' ', '_')}_target_indications.csv", mime="text/csv",
        use_container_width=True,
    )
    evidence_df = evidence_assessment_dataframe(filtered_graph)
    export_more[2].download_button(
        "Скачать оценку доказательств (CSV)",
        data=evidence_df.to_csv(index=False).encode("utf-8-sig"),
        file_name=f"{molecule_name.replace(' ', '_')}_evidence_assessment.csv", mime="text/csv",
        use_container_width=True,
    )

    with st.expander(T["unmapped"], expanded=not bool(filtered_graph.get("target_diseases"))):
        if condition_df.empty:
            st.info("Нет Conditions для аудита.")
        else:
            st.dataframe(condition_df, use_container_width=True, hide_index=True)

    with st.expander("Методология и ограничения"):
        for limitation in filtered_graph.get("limitations", []):
            st.write(f"- {limitation}")
        st.caption(T["llm_note"])
        if filtered_graph.get("hierarchy_errors"):
            st.warning("Часть иерархии MONDO не удалось загрузить: " + "; ".join(filtered_graph["hierarchy_errors"][:5]))
        if filtered_graph.get("warnings"):
            st.warning("Предупреждения: " + "; ".join(filtered_graph["warnings"][:5]))

    with st.expander("Диагностика поиска"):
        query_log = graph_base.get("query_log", [])
        raw_records = sum(int(item.get("records_returned", 0)) for item in query_log)
        unmatched = int(st.session_state.get("radar_unmatched_count", 0) or 0)
        diagnostic_cols = st.columns(3)
        diagnostic_cols[0].metric("Записей API с повторами", raw_records)
        diagnostic_cols[1].metric("Уникальных исследований после фильтра Intervention", len(all_studies) + unmatched)
        diagnostic_cols[2].metric("Отсеяно без совпадения Intervention", unmatched)
        if query_log:
            st.dataframe(pd.DataFrame(query_log).rename(columns={
                "query_term": "Поисковый термин", "pages_read": "Прочитано страниц", "records_returned": "Записей API",
            }), use_container_width=True, hide_index=True)
        st.caption(f"Condition mapping GigaChat: {st.session_state.get('radar_mapping_llm_count', 0)}; evidence assessment GigaChat: {st.session_state.get('radar_evidence_llm_studies', 0)} исследований.")

    with st.expander(T["source_links"]):
        st.markdown("- [ClinicalTrials.gov API v2](https://clinicaltrials.gov/data-api/about-api)")
        st.markdown("- [MONDO via EMBL-EBI OLS4](https://www.ebi.ac.uk/ols4/ontologies/mondo)")
        st.markdown("- [GigaChat API](https://developers.sber.ru/docs/ru/gigachat/api/main)")
        st.markdown("- [Drugs@FDA](https://www.accessdata.fda.gov/scripts/cder/daf/)")
        st.markdown("- [FDA openFDA drug labels](https://open.fda.gov/apis/drug/label/)")
        st.markdown("- [Российская онкологическая статистика](https://oncology.ru/service/statistics/condition/)")


if __name__ == "__main__":
    main()
