from __future__ import annotations

from datetime import datetime
from uuid import uuid4

import pandas as pd
import streamlit as st

from background_jobs import ROOT, is_busy, start_job
RUNS_DIR = ROOT / "runs"
EXAMPLE_DIR = ROOT / "examples" / "run_20261203_231656"
PHASES = {
    "Ранняя фаза 1": "EARLY_PHASE1",
    "Фаза 1": "PHASE1",
    "Фаза 2": "PHASE2",
    "Фаза 3": "PHASE3",
    "Фаза 4": "PHASE4",
}


def render_trial_search() -> None:
    st.title("Поиск клинических исследований")
    st.caption("ClinicalTrials.gov")

    with st.form("trial_search"):
        condition = st.text_input("Заболевание или показание", value="prostate cancer")
        months = st.number_input("Период поиска, месяцев", min_value=1, max_value=120, value=12)
        phases = st.multiselect("Фазы", list(PHASES), default=["Фаза 1", "Фаза 2"])
        submitted = st.form_submit_button("Найти исследования", type="primary", disabled=is_busy())

    if submitted:
        if not condition.strip() or not phases:
            st.warning("Укажите заболевание и выберите хотя бы одну фазу.")
        else:
            run_dir = RUNS_DIR / f"stage1_{datetime.now():%Y%m%d_%H%M%S}_{uuid4().hex[:8]}"
            start_job(
                "Поиск исследований", ROOT / "trial_discovery" / "radar_stage1.py",
                "--condition", condition.strip(), "--months", months,
                "--db", run_dir / "radar.db", "--out", run_dir / "radar_snapshot.xlsx",
                "--phases", *(PHASES[phase] for phase in phases), trial_run=run_dir,
            )

    run_dir = st.session_state.get("stage1_run_dir", EXAMPLE_DIR)
    snapshot = run_dir / "radar_snapshot.xlsx"
    try:
        data = snapshot.read_bytes()
        sheets = pd.read_excel(snapshot, sheet_name=["Шорт-лист", "Кандидаты", "Исследования"])
    except (OSError, ValueError) as exc:
        st.error(f"Не удалось открыть результаты: {exc}")
        return

    st.subheader("Результаты")
    if run_dir == EXAMPLE_DIR:
        st.caption("Сохранённый пример прогона от 3 декабря 2026 года")
    else:
        st.caption(f"Прогон · runs/{run_dir.name}")
    st.download_button(
        "Скачать результаты в Excel", data, file_name=snapshot.name,
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    for tab, (label, table) in zip(st.tabs(list(sheets)), sheets.items()):
        with tab:
            if table.empty:
                st.info(f"Раздел «{label}» пуст.")
            else:
                st.dataframe(table, hide_index=True)
