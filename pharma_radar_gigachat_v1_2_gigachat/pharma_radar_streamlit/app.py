from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env", override=False)

from core.clinicaltrials import ClinicalTrialsClient, ClinicalTrialsError
from core.mondo import MondoClient, MondoLookupError
from core.graph import build_disease_graph
from core.condition_classifier import classify_condition, finalize_classification
from core.epidemiology import (
    default_metric,
    get_disease_records,
    latest_year,
    load_default_epidemiology,
    normalize_epidemiology,
    read_epidemiology_upload,
)
from core.exports import graph_json_bytes, studies_dataframe, studies_xlsx, condition_analysis_dataframe
from core.text_utils import unique_clean
from core.gigachat_client import GigaChatClient, GigaChatError
from core.llm_matcher import enrich_condition_mapping, should_use_llm


def ru(value: str) -> str:
    return value


T = {
    "page_title": "Pharma Radar | Clinical Graph",
    "title": "Pharma Radar - Клинический граф заболеваний",
    "subtitle": ru(r"От молекулы к заболеваниям и концепциям MONDO. Исследования выгружаются отдельно."),
    "search_header": ru(r"Поиск молекулы"),
    "molecule": ru(r"Название молекулы / МНН"),
    "aliases": ru(r"Алиасы: коды разработки, торговые названия"),
    "aliases_help": ru(r"Перечислите через запятую или с новой строки. Например: AZD2281, Lynparza."),
    "page_size": ru(r"Записей на страницу"),
    "max_pages": ru(r"Максимум страниц на каждый алиас"),
    "build": ru(r"Построить граф"),
    "searching": ru(r"Ищем исследования в ClinicalTrials.gov..."),
    "mapping": ru(r"Сопоставляем заболевания с MONDO..."),
    "filters": ru(r"Фильтры исследований"),
    "phase": ru(r"Фаза"),
    "status": ru(r"Статус"),
    "country": ru(r"Страны"),
    "study_type": ru(r"Тип исследования"),
    "year": ru(r"Год первой публикации"),
    "condition_search": ru(r"Поиск по названию заболевания"),
    "graph_title": ru(r"Клинический граф: молекула связана с заболеваниями"),
    "graph_help": ru(r"Нажмите на узел заболевания, чтобы открыть детали и статистику РФ. Ссылки на исследования в графе не показываются."),
    "export": ru(r"Выгрузка источников"),
    "xlsx": ru(r"Скачать исследования (XLSX)"),
    "csv": ru(r"Скачать исследования (CSV)"),
    "json": ru(r"Скачать граф (JSON)"),
    "stats": ru(r"Статистика по РФ"),
    "year_select": ru(r"Год данных"),
    "region_select": ru(r"Регион"),
    "metric_select": ru(r"Показатель"),
    "upload_stats": ru(r"Загрузить свою статистику РФ (CSV/XLSX)"),
    "template": ru(r"Скачать шаблон статистики"),
    "no_stats": ru(r"В наборе нет статистики для этого MONDO ID. Загрузите CSV/XLSX с данными по этому заболеванию."),
    "stats_caveat": ru(r"Важно: это общее число пациентов с данным диагнозом на учете, а не число пациентов, которым подходит конкретный препарат. Фильтры по стадии, биомаркерам и линии лечения в этой версии еще не применяются."),
    "details": ru(r"Детали заболевания"),
    "unmapped": ru(r"Классификация Conditions и несопоставленные понятия"),
    "no_studies": ru(r"По текущим фильтрам исследований нет."),
    "no_mapped": ru(r"Не найдено заболеваний с однозначным MONDO-соответствием. Ниже доступна таблица классификации Conditions и кандидатов MONDO."),
    "matched_studies": ru(r"Найдено подходящих исследований"),
    "mapped_diseases": ru(r"Заболеваний с MONDO"),
    "unmapped_count": ru(r"Заболевания без MONDO"),
    "unique_conditions": ru(r"Уникальных Conditions"),
    "excluded_conditions": ru(r"Исключено не-заболеваний"),
    "review_conditions": ru(r"Требуют проверки"),
    "query_diagnostics": ru(r"Диагностика поиска"),
    "condition_export": ru(r"Скачать классификацию Conditions (CSV)"),
    "no_selection": ru(r"Выберите узел заболевания на графе, чтобы увидеть детали и статистику."),
    "sources_note": ru(r"Источники исследований не выводятся на граф. Выгрузите список ссылок отдельно в XLSX или CSV."),
    "llm_note": ru(r"GigaChat используется только для неоднозначных Conditions. Модель может выбирать только среди MONDO-кандидатов, полученных из OLS; широкие, узкие и связанные понятия автоматически в граф не добавляются. LLM-assisted совпадения помечаются и требуют экспертной проверки."),
    "source_links": ru(r"Источники данных"),
    "api_error": ru(r"Ошибка внешнего API"),
    "upload_ok": ru(r"Статистика загружена"),
    "year_latest": ru(r"Последний доступный"),
}

METRIC_LABELS = {
    "patients_under_observation_end_year": ru(r"Пациенты на учете на конец года"),
    "newly_registered_patients": ru(r"Впервые взяты на учет за год"),
    "prevalence_per_100k": ru(r"На конец года на 100 тыс. населения"),
    "patients_under_observation_5y_plus": ru(r"На учете 5 лет и более"),
    "share_5y_plus_pct": ru(r"Доля наблюдаемых 5 лет и более"),
    "first_year_lethality_pct": ru(r"Летальность на первом году"),
    "accumulation_index": ru(r"Индекс накопления контингента"),
    "lethality_pct": ru(r"Летальность"),
}


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_trials_cached(molecule: str, aliases: tuple[str, ...], page_size: int, max_pages: int):
    return ClinicalTrialsClient().search_molecule(molecule, list(aliases), page_size, max_pages)


@st.cache_data(ttl=86400, show_spinner=False)
def map_condition_cached(condition: str):
    return MondoClient().search(condition, rows=12)


@st.cache_data(show_spinner=False)
def load_default_epi_cached() -> pd.DataFrame:
    return load_default_epidemiology()


@st.cache_resource(show_spinner=False)
def get_gigachat_client() -> GigaChatClient:
    return GigaChatClient()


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


def display_region(value: str) -> str:
    if str(value).strip().casefold() in ("russia", "россия", "рф", "russian federation"):
        return "Россия"
    return str(value)


def display_country(value: str) -> str:
    labels = {
        "United States": "США",
        "United States of America": "США",
        "Japan": "Япония",
        "China": "Китай",
        "Russian Federation": "Россия",
        "Russia": "Россия",
    }
    return labels.get(str(value), str(value))


def display_number(value: float, unit: str) -> str:
    if unit in ("percent", "per_100k", "index"):
        rendered = f"{value:,.1f}"
    else:
        rendered = f"{int(value):,}"
    return rendered.replace(",", " ").replace(".", ",")


def parse_aliases(text: str) -> list[str]:
    raw = text.replace("\n", ",").replace(";", ",")
    return unique_clean([part.strip() for part in raw.split(",")])


def apply_study_filters(
    studies: list[dict[str, Any]],
    phases: list[str],
    statuses: list[str],
    countries: list[str],
    study_types: list[str],
    years: list[int],
    condition_query: str,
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
    disease_nodes = [node for node in graph.get("nodes", []) if node.get("type") == "target_disease_group"]
    count = len(disease_nodes)
    if count == 0:
        fig = go.Figure()
        fig.update_layout(height=250, xaxis_visible=False, yaxis_visible=False)
        return fig

    y_positions = [float(count - 1 - index) for index in range(count)]
    root_y = (count - 1) / 2
    root_x = 0.3
    disease_x = 3.4

    edge_x: list[float | None] = []
    edge_y: list[float | None] = []
    for y in y_positions:
        edge_x.extend([root_x + 0.18, disease_x - 0.2, None])
        edge_y.extend([root_y, y, None])

    fig = go.Figure()
    fig.add_trace(go.Scatter(
        x=edge_x,
        y=edge_y,
        mode="lines",
        line={"color": "#9AA8B5", "width": 1.5},
        hoverinfo="skip",
        showlegend=False,
    ))

    fig.add_trace(go.Scatter(
        x=[root_x],
        y=[root_y],
        mode="markers+text",
        text=[graph.get("input", {}).get("molecule", "Molecule")],
        textposition="middle left",
        textfont={"size": 13, "color": "#17324D"},
        marker={"size": 42, "color": "#246B9A", "line": {"color": "#FFFFFF", "width": 2}},
        customdata=[["molecule:input"]],
        hovertemplate="<b>%{text}</b><br>Input molecule<extra></extra>",
        showlegend=False,
    ))

    labels = []
    hover = []
    sizes = []
    custom = []
    selected_index = None
    for index, node in enumerate(disease_nodes):
        label = str(node.get("label") or node.get("mondo_id"))
        mondo_id = node.get("mondo_id", "")
        labels.append(f"{label}<br><sup>{mondo_id}</sup>")
        hover.append(
            f"<b>{label}</b><br>MONDO: {mondo_id}<br>"
            f"Supporting trials: {node.get('trial_count', 0)}<br>"
            f"Conditions: {', '.join(node.get('raw_conditions', []))}<br>"
            f"Phases: {', '.join(node.get('phases', []))}<br>"
            f"Countries: {', '.join(node.get('countries', []))}"
        )
        sizes.append(min(24 + int(node.get("trial_count", 0)) * 3, 48))
        custom.append([node.get("id"), mondo_id])
        if node.get("id") == selected_node_id:
            selected_index = index

    disease_colors = ["#E3A008" if node.get("id") == selected_node_id else "#16835D" for node in disease_nodes]
    fig.add_trace(go.Scatter(
        x=[disease_x] * count,
        y=y_positions,
        mode="markers+text",
        text=labels,
        textposition="middle right",
        textfont={"size": 11, "color": "#1C2936"},
        marker={
            "size": sizes,
            "color": disease_colors,
            "line": {"color": "#FFFFFF", "width": 2},
        },
        customdata=custom,
        hovertext=hover,
        hovertemplate="%{hovertext}<extra></extra>",
        selectedpoints=[selected_index] if selected_index is not None else None,
        showlegend=False,
    ))

    fig.update_layout(
        height=max(470, 105 * count + 120),
        margin={"l": 25, "r": 230, "t": 35, "b": 35},
        plot_bgcolor="rgba(0,0,0,0)",
        paper_bgcolor="rgba(0,0,0,0)",
        xaxis={"visible": False, "range": [-1.0, 7.3], "fixedrange": True},
        yaxis={"visible": False, "range": [-1, count], "fixedrange": True},
        clickmode="event+select",
        dragmode="pan",
        showlegend=False,
    )
    return fig


def render_epidemiology(node: dict[str, Any], epi_df: pd.DataFrame) -> None:
    st.subheader(T["stats"])
    mondo_id = node.get("mondo_id", "")
    st.caption(f"MONDO: {mondo_id}")
    records = get_disease_records(epi_df, mondo_id)
    if records.empty:
        st.info(T["no_stats"])
        st.caption("The built-in sample contains 2025 data for prostate cancer (ICD-10 C61 / MONDO:0008315). Upload a CSV/XLSX file to add other diseases.")
        return

    years = sorted(records["year"].unique().tolist())
    latest = latest_year(records)
    year_options = [T["year_latest"], *[str(year) for year in reversed(years)]]
    selected_year_label = st.selectbox(T["year_select"], year_options, index=0, key=f"epi_year_{mondo_id}")
    selected_year = latest if selected_year_label == T["year_latest"] else int(selected_year_label)
    year_records = records[records["year"] == selected_year].copy()

    regions = sorted(year_records["region"].dropna().astype(str).unique().tolist())
    default_region = next((region for region in regions if region.casefold() in ("russia", "россия", "рф")), regions[0] if regions else "")
    region_options = regions
    selected_region = st.selectbox(
        T["region_select"], region_options,
        index=region_options.index(default_region) if default_region in region_options else 0,
        format_func=display_region,
        key=f"epi_region_{mondo_id}_{selected_year}",
    ) if region_options else ""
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
        value = float(row["value"])
        unit = str(row["unit"])
        display_value = display_number(value, unit)
        st.metric(metric_labels.get(selected_metric, selected_metric), display_value)
        st.caption(f"{selected_year} | {display_region(selected_region)} | {row['data_status']}")
        if row.get("source_url"):
            st.markdown(f"[Open source report]({row['source_url']})")
        source_meta = f"Table {row.get('source_table', '')}; page {row.get('source_page', '')}"
        st.caption(source_meta)
        if row.get("notes"):
            st.caption(str(row["notes"]))

    # Show all available metrics for the selected disease/year/region.
    display = year_records.copy()
    display["metric_label_ru"] = display["metric_code"].map(lambda code: METRIC_LABELS.get(code, code))
    st.dataframe(
        display[["metric_label_ru", "value", "unit", "source_title", "source_page", "source_table"]].rename(columns={
            "metric_label_ru": "Metric", "value": "Value", "unit": "Unit",
            "source_title": "Source", "source_page": "Page", "source_table": "Table",
        }),
        use_container_width=True,
        hide_index=True,
    )
    st.warning(T["stats_caveat"])


def main() -> None:
    st.set_page_config(page_title=T["page_title"], page_icon="🧬", layout="wide")
    st.title(T["title"])
    st.caption(T["subtitle"])

    base_dir = BASE_DIR
    template_path = base_dir / "data" / "epidemiology_template.csv"
    gigachat_configured = get_gigachat_client().is_configured

    with st.sidebar:
        st.header("Интеллектуальная нормализация")
        if gigachat_configured:
            use_gigachat = st.checkbox(
                "Использовать GigaChat для неоднозначных Conditions",
                value=True,
                key="use_gigachat",
                help="Точные MONDO-совпадения обрабатываются без LLM. GigaChat вызывается только для спорных и неклассифицированных названий.",
            )
            st.caption(f"Модель: {get_gigachat_client().model} | Scope: {get_gigachat_client().scope}")
            if st.button("Проверить подключение GigaChat", use_container_width=True):
                try:
                    connection = get_gigachat_client().test_connection()
                    if connection["model_available"]:
                        st.success(f"GigaChat доступен. Модель {connection['configured_model']} найдена.")
                    else:
                        st.warning(
                            f"Авторизация работает, но модель {connection['configured_model']} не найдена в доступном списке. "
                            f"Доступные модели: {', '.join(connection['models'][:12]) or 'список пуст'}. "
                            "Поменяйте GIGACHAT_MODEL в .env."
                        )
                except GigaChatError as exc:
                    st.error(f"Не удалось подключиться к GigaChat: {exc}")
        else:
            use_gigachat = False
            st.warning("GigaChat не настроен. Проверьте GIGACHAT_AUTHORIZATION_KEY в .env и перезапустите приложение.")

        st.divider()
        st.header(T["search_header"])
        with st.form("molecule_search_form"):
            molecule = st.text_input(T["molecule"], placeholder="Olaparib")
            aliases_text = st.text_area(T["aliases"], placeholder="AZD2281, Lynparza", help=T["aliases_help"])
            page_size = st.select_slider(T["page_size"], options=[20, 50, 100], value=100)
            max_pages = st.slider(T["max_pages"], min_value=1, max_value=5, value=2)
            submitted = st.form_submit_button(T["build"], type="primary", use_container_width=True)

        st.divider()
        st.subheader(T["upload_stats"])
        uploaded_epi = st.file_uploader("CSV or XLSX", type=["csv", "xlsx"], key="epi_upload")
        st.download_button(
            T["template"],
            data=template_path.read_bytes(),
            file_name="epidemiology_template.csv",
            mime="text/csv",
            use_container_width=True,
        )

    if uploaded_epi is not None:
        try:
            epi_df = read_epidemiology_upload(uploaded_epi.name, uploaded_epi.getvalue())
            st.sidebar.success(T["upload_ok"])
        except Exception as exc:
            st.sidebar.error(f"Invalid epidemiology file: {exc}")
            epi_df = load_default_epi_cached()
    else:
        epi_df = load_default_epi_cached()

    if submitted:
        if not molecule.strip():
            st.sidebar.error("Enter a molecule name.")
        else:
            aliases = parse_aliases(aliases_text)
            with st.spinner(T["searching"]):
                try:
                    studies, query_log, unmatched_count = fetch_trials_cached(
                        molecule.strip(), tuple(aliases), int(page_size), int(max_pages)
                    )
                except ClinicalTrialsError as exc:
                    st.error(f"{T['api_error']}: {exc}")
                    studies, query_log, unmatched_count = [], [], 0

            if studies:
                conditions = unique_clean([
                    condition
                    for study in studies
                    for condition in study.get("conditions", [])
                ])
                mappings: dict[str, dict[str, Any]] = {}
                progress = st.progress(0.0, text=T["mapping"])
                mapping_warnings = []
                skip_mondo_categories = {
                    "symptom_or_sign", "procedure_or_intervention", "healthy_volunteer",
                    "population_characteristic", "study_concept_or_outcome", "other_non_disease",
                }
                llm_reviewed = 0
                llm_errors = 0
                for index, condition in enumerate(conditions, start=1):
                    initial_classification = classify_condition(condition)
                    if initial_classification.get("category") in skip_mondo_categories:
                        mapping = {
                            "raw_condition": condition,
                            "mapping_status": "not_applicable_non_disease",
                            "selected": None,
                            "candidates": [],
                            "mapping_method": "Skipped by deterministic Condition classification rules",
                        }
                        mapping["classification"] = finalize_classification(initial_classification, mapping)
                        mappings[condition] = mapping
                    else:
                        try:
                            mapping = map_condition_cached(condition)
                            if use_gigachat and should_use_llm(initial_classification, mapping):
                                try:
                                    mapping = enrich_condition_cached(
                                        condition,
                                        json.dumps(initial_classification, ensure_ascii=False, sort_keys=True),
                                        json.dumps(mapping, ensure_ascii=False, sort_keys=True),
                                    )
                                    llm_reviewed += 1
                                except GigaChatError as exc:
                                    mapping["llm_used"] = True
                                    mapping["llm_error"] = str(exc)
                                    llm_errors += 1
                                    mapping_warnings.append(f"GigaChat: {condition}: {exc}")
                                    mapping["classification"] = finalize_classification(initial_classification, mapping)
                            else:
                                mapping["classification"] = finalize_classification(initial_classification, mapping)
                            mappings[condition] = mapping
                        except MondoLookupError as exc:
                            mapping = {
                                "raw_condition": condition,
                                "mapping_status": "lookup_error",
                                "selected": None,
                                "candidates": [],
                                "error": str(exc),
                            }
                            if use_gigachat and initial_classification.get("category") == "unclassified":
                                try:
                                    mapping = enrich_condition_cached(
                                        condition,
                                        json.dumps(initial_classification, ensure_ascii=False, sort_keys=True),
                                        json.dumps(mapping, ensure_ascii=False, sort_keys=True),
                                    )
                                    llm_reviewed += 1
                                except GigaChatError as llm_exc:
                                    mapping["llm_used"] = True
                                    mapping["llm_error"] = str(llm_exc)
                                    llm_errors += 1
                            mapping["classification"] = mapping.get("classification") or finalize_classification(initial_classification, mapping)
                            mappings[condition] = mapping
                            mapping_warnings.append(str(exc))
                    progress.progress(index / max(len(conditions), 1), text=f"{T['mapping']} {index}/{len(conditions)}")
                progress.empty()
                graph = build_disease_graph(
                    molecule.strip(), aliases, studies, mappings,
                    query_log=query_log,
                    warnings=mapping_warnings,
                )
                st.session_state["radar_molecule"] = molecule.strip()
                st.session_state["radar_aliases"] = aliases
                st.session_state["radar_studies"] = studies
                st.session_state["radar_mappings"] = mappings
                st.session_state["radar_graph"] = graph
                st.session_state["radar_unmatched_count"] = unmatched_count
                st.session_state["radar_llm_enabled"] = bool(use_gigachat)
                st.session_state["radar_llm_reviewed"] = llm_reviewed
                st.session_state["radar_llm_errors"] = llm_errors
                st.session_state["selected_disease_node"] = None
                st.session_state["search_complete"] = True
            else:
                st.session_state["radar_molecule"] = molecule.strip()
                st.session_state["radar_aliases"] = aliases
                st.session_state["radar_studies"] = []
                st.session_state["radar_mappings"] = {}
                st.session_state["radar_graph"] = None
                st.session_state["search_complete"] = True
                st.warning("No matching studies were found. Try additional aliases or a different development code.")

    graph_base = st.session_state.get("radar_graph")
    if not graph_base:
        st.info("Enter a molecule name and optional aliases in the sidebar, then build the graph.")
        st.markdown("**Data sources:** ClinicalTrials.gov API v2 for trial metadata and EMBL-EBI OLS4 / MONDO for standardized disease concepts.")
        st.markdown(T["llm_note"])
        st.stop()

    all_studies = st.session_state.get("radar_studies", [])
    molecule_name = st.session_state.get("radar_molecule", "")
    aliases = st.session_state.get("radar_aliases", [])
    mappings = st.session_state.get("radar_mappings", {})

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

    filtered_studies = apply_study_filters(
        all_studies,
        selected_phases,
        selected_statuses,
        selected_countries,
        selected_types,
        selected_years,
        condition_query,
    )
    filtered_graph = build_disease_graph(
        molecule_name,
        aliases,
        filtered_studies,
        mappings,
        query_log=graph_base.get("query_log", []),
        warnings=graph_base.get("warnings", []),
    )

    summary = filtered_graph["summary"]
    summary_cols = st.columns(6)
    summary_cols[0].metric(T["matched_studies"], len(filtered_studies))
    summary_cols[1].metric(T["unique_conditions"], summary["unique_conditions"])
    summary_cols[2].metric(T["mapped_diseases"], summary["mapped_mondo_diseases"])
    summary_cols[3].metric(T["unmapped_count"], summary["unmapped_disease_conditions"])
    summary_cols[4].metric(T["excluded_conditions"], summary["excluded_non_disease_conditions"])
    summary_cols[5].metric(T["review_conditions"], summary["needs_review_conditions"])
    if st.session_state.get("radar_llm_enabled"):
        llm_cols = st.columns(3)
        llm_cols[0].metric("Conditions проверено GigaChat", summary.get("llm_reviewed_conditions", 0))
        llm_cols[1].metric("LLM-assisted MONDO", summary.get("llm_assisted_mappings", 0))
        llm_cols[2].metric("Ошибки GigaChat", summary.get("llm_errors", 0))

    st.subheader(T["graph_title"])
    st.caption(T["graph_help"])
    if st.session_state.get("radar_llm_enabled"):
        st.caption(T["llm_note"])
    else:
        st.caption("GigaChat не применялся в последнем поиске. Точные MONDO-совпадения и правила классификации выполняются без LLM.")

    if not filtered_studies:
        st.warning(T["no_studies"])
    elif not any(node.get("type") == "target_disease_group" for node in filtered_graph.get("nodes", [])):
        st.warning(T["no_mapped"])
    else:
        disease_ids = [node["id"] for node in filtered_graph["nodes"] if node.get("type") == "target_disease_group"]
        selected_id = st.session_state.get("selected_disease_node")
        if selected_id not in disease_ids:
            selected_id = None
            st.session_state["selected_disease_node"] = None
        signature = hashlib.sha1("|".join(disease_ids).encode("utf-8")).hexdigest()[:10]
        fig = make_graph_figure(filtered_graph, selected_id)
        event = st.plotly_chart(
            fig,
            key=f"clinical_graph_{signature}",
            on_select="rerun",
            selection_mode="points",
            use_container_width=True,
            config={"displaylogo": False, "scrollZoom": True},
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
            if isinstance(custom, (list, tuple)) and custom:
                selected = custom[0]
            else:
                selected = custom
            current_selected = st.session_state.get("selected_disease_node")
            if selected and str(selected).startswith("disease:") and str(selected) != current_selected:
                st.session_state["selected_disease_node"] = str(selected)
                st.rerun()
            elif selected == "molecule:input" and current_selected is not None:
                st.session_state["selected_disease_node"] = None
                st.rerun()

        selected_node = next((node for node in filtered_graph["nodes"] if node.get("id") == selected_id), None)
        if selected_node:
            with st.container(border=True):
                st.subheader(T["details"])
                st.markdown(f"### {selected_node.get('label')}")
                st.caption(f"MONDO: {selected_node.get('mondo_id')}")
                if selected_node.get("definition"):
                    st.write(selected_node["definition"])
                details_cols = st.columns(3)
                details_cols[0].metric("Supporting studies", selected_node.get("trial_count", 0))
                details_cols[1].metric("Reported condition names", len(selected_node.get("raw_conditions", [])))
                details_cols[2].metric("Eligibility text available", selected_node.get("eligibility_criteria_available", 0))
                if selected_node.get("raw_conditions"):
                    st.write("**Conditions as reported:** " + "; ".join(selected_node["raw_conditions"]))
                if selected_node.get("phases"):
                    st.write("**Phases:** " + ", ".join(selected_node["phases"]))
                if selected_node.get("countries"):
                    st.write("**Countries:** " + ", ".join(selected_node["countries"]))
                if selected_node.get("llm_assisted") or str(selected_node.get("mapping_status", "")).startswith("llm_"):
                    st.info("Для одного или нескольких исходных Conditions MONDO-сопоставление предложено GigaChat по кандидатам OLS. Проверьте его перед клиническим или регуляторным использованием.")
                render_epidemiology(selected_node, epi_df)
        else:
            st.info(T["no_selection"])

    st.subheader(T["export"])
    st.caption(T["sources_note"])
    export_cols = st.columns(3)
    export_cols[0].download_button(
        T["xlsx"],
        data=studies_xlsx(filtered_studies, molecule_name, graph_base.get("query_log", [])),
        file_name=f"{molecule_name.replace(' ', '_')}_clinical_trials.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        use_container_width=True,
    )
    studies_csv = studies_dataframe(filtered_studies).to_csv(index=False).encode("utf-8-sig")
    export_cols[1].download_button(
        T["csv"], data=studies_csv,
        file_name=f"{molecule_name.replace(' ', '_')}_clinical_trials.csv",
        mime="text/csv",
        use_container_width=True,
    )
    export_cols[2].download_button(
        T["json"], data=graph_json_bytes(filtered_graph),
        file_name=f"{molecule_name.replace(' ', '_')}_clinical_graph.json",
        mime="application/json",
        use_container_width=True,
    )

    condition_df = condition_analysis_dataframe(filtered_graph)
    st.download_button(
        T["condition_export"],
        data=condition_df.to_csv(index=False).encode("utf-8-sig"),
        file_name=f"{molecule_name.replace(' ', '_')}_conditions_classification.csv",
        mime="text/csv",
    )

    with st.expander(T["unmapped"], expanded=summary["unmapped_disease_conditions"] > 0 or summary["needs_review_conditions"] > 0):
        if not condition_df.empty:
            st.dataframe(
                condition_df.rename(columns={
                    "Condition (source)": "Condition из ClinicalTrials.gov",
                    "Category (RU)": "Тип понятия",
                    "Classification status": "Статус классификации",
                    "Classification reason": "Обоснование правила",
                    "MONDO ID": "MONDO ID",
                    "MONDO label": "Название MONDO",
                    "MONDO status": "Статус MONDO",
                    "MONDO suggestions": "Возможные соответствия",
                    "Trial count": "Количество исследований",
                    "Trial IDs": "ID исследований",
                }),
                use_container_width=True,
                hide_index=True,
            )
        else:
            st.info("Conditions для отображения отсутствуют.")

    with st.expander(T["query_diagnostics"]):
        query_log = graph_base.get("query_log", [])
        raw_records = sum(int(item.get("records_returned", 0)) for item in query_log)
        unmatched = int(st.session_state.get("radar_unmatched_count", 0) or 0)
        diagnostic_cols = st.columns(3)
        diagnostic_cols[0].metric("Записей получено из API (с повторами)", raw_records)
        diagnostic_cols[1].metric("Уникальных исследований после поиска", len(all_studies) + unmatched)
        diagnostic_cols[2].metric("Отсеяно без совпадения Intervention", unmatched)
        if query_log:
            st.dataframe(pd.DataFrame(query_log).rename(columns={
                "query_term": "Поисковый термин",
                "pages_read": "Прочитано страниц",
                "records_returned": "Записей API",
            }), use_container_width=True, hide_index=True)
        st.caption("Число записей API может быть больше числа уникальных исследований из-за повторов между страницами и алиасами. В XLSX выгружаются исследования после дедупликации и проверки Intervention.")
        if st.session_state.get("radar_llm_enabled"):
            st.caption(
                f"GigaChat: проверено {summary.get('llm_reviewed_conditions', 0)} Conditions; "
                f"LLM-assisted MONDO-сопоставлений: {summary.get('llm_assisted_mappings', 0)}; "
                f"ошибок: {summary.get('llm_errors', 0)}."
            )

    with st.expander(T["source_links"]):
        st.write("ClinicalTrials.gov API v2: https://clinicaltrials.gov/data-api/about-api")
        st.write("MONDO via EMBL-EBI OLS4: https://www.ebi.ac.uk/ols4/ontologies/mondo")
        st.write("GigaChat API: https://developers.sber.ru/docs/ru/gigachat/api/main")
        st.write("Russian oncology statistics: https://oncology.ru/service/statistics/condition/")
        st.markdown(T["llm_note"])


if __name__ == "__main__":
    main()
