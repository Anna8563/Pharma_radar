from __future__ import annotations

from datetime import date, datetime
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
    with st.expander("Как пользоваться"):
        st.markdown(
            "1. Укажите заболевание или показание, период поиска в месяцах и фазы исследований.\n"
            "2. При необходимости настройте источники в блоке «Япония и Китай».\n"
            "3. Нажмите **Найти исследования**. Когда поиск завершится, просмотрите шорт-лист молекул и скачайте Excel."
        )

    with st.form("trial_search"):
        condition = st.text_input("Заболевание или показание", value="prostate cancer")
        months = st.number_input("Период поиска, месяцев", min_value=1, max_value=120, value=12)
        phases = st.multiselect("Фазы", list(PHASES), default=["Фаза 1", "Фаза 2"])
        with st.expander("Япония и Китай"):
            japan_only = st.checkbox("Только исследования с центрами в Японии")
            cn_trials = st.file_uploader("Китайские исследования", type=["csv", "xlsx"])
            cn_condition = st.text_input("Фильтр показания в китайском файле (регулярное выражение)")
            pmda = st.file_uploader("Список одобрений PMDA", type=["pdf"])
            nmpa = st.file_uploader("Записи об одобрениях NMPA", type=["csv", "xlsx"])
            approval_since = st.date_input("Учитывать одобрения с даты", value=date(2025, 1, 1))
        submitted = st.form_submit_button("Найти исследования", type="primary", disabled=is_busy())

    if submitted:
        if not condition.strip() or not phases:
            st.warning("Укажите заболевание и выберите хотя бы одну фазу.")
        elif japan_only and cn_trials:
            st.warning("Для импорта китайских исследований снимите фильтр по центрам Японии.")
        else:
            run_dir = RUNS_DIR / f"stage1_{datetime.now():%Y%m%d_%H%M%S}_{uuid4().hex[:8]}"
            regional_args = ["--japan-only"] if japan_only else []
            uploads = (("--cn-trials", "cn_trials", cn_trials),
                       ("--pmda-pdf", "pmda", pmda), ("--nmpa-file", "nmpa", nmpa))
            for flag, name, upload in uploads:
                if upload is not None:
                    inputs = run_dir / "inputs"
                    inputs.mkdir(parents=True, exist_ok=True)
                    path = inputs / (name + "." + upload.name.rsplit(".", 1)[-1].lower())
                    path.write_bytes(upload.getbuffer())
                    regional_args.extend((flag, path))
            if cn_condition.strip():
                regional_args.extend(("--cn-condition-re", cn_condition.strip()))
            if approval_since and (pmda or nmpa):
                regional_args.extend(("--approval-since", approval_since.isoformat()))

            start_job(
                "Поиск исследований", ROOT / "trial_discovery" / "radar_stage1.py",
                "--condition", condition.strip(), "--months", months,
                "--db", run_dir / "radar.db", "--out", run_dir / "radar_snapshot.xlsx",
                "--phases", *(PHASES[phase] for phase in phases), *regional_args, trial_run=run_dir,
            )

    run_dir = st.session_state.get("stage1_run_dir", EXAMPLE_DIR)
    snapshot = run_dir / "radar_snapshot.xlsx"
    try:
        data = snapshot.read_bytes()
        with pd.ExcelFile(snapshot) as workbook:
            names = ("Шорт-лист", "Кандидаты", "Исследования", "Япония PMDA", "Китай NMPA")
            sheets = workbook.parse(sheet_name=[name for name in names if name in workbook.sheet_names])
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
