from __future__ import annotations

import hashlib
import io
import json
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

import pandas as pd
import streamlit as st

from background_jobs import is_busy, start_job
from trial_search import EXAMPLE_DIR, ROOT, RUNS_DIR

PIPELINE = ROOT / "pipeline"
DEFAULT_PROFILE = ROOT / "competitor_collector" / "config" / "rpj.json"
EDITABLE = ("status", "reviewer", "note")
STATUSES = ("hypothesis", "confirmed", "rejected")


def select_run() -> Path | None:
    runs = sorted(
        (path for path in RUNS_DIR.glob("*") if path.is_dir()
         and any((path / name).is_file() for name in ("radar_snapshot.xlsx", "cohort_map.csv"))),
        key=lambda path: path.stat().st_mtime, reverse=True,
    )
    preferred = st.session_state.get("selected_run", st.session_state.get("stage1_run_dir"))
    if EXAMPLE_DIR.is_dir():
        runs.append(EXAMPLE_DIR)
    if not runs:
        st.info("Сначала запустите поиск исследований.")
        return None
    selected = st.selectbox(
        "Прогон", runs, index=runs.index(preferred) if preferred in runs else 0,
        format_func=lambda path: f"Пример · {path.name}" if path == EXAMPLE_DIR else path.name,
    )
    st.session_state["selected_run"] = selected
    return selected


def read_csv(data: bytes) -> pd.DataFrame:
    return pd.read_csv(io.BytesIO(data), sep=";", encoding="utf-8-sig", dtype=str, keep_default_na=False)


def save_review(path: Path, original: bytes, table: pd.DataFrame) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as file:
        pending = Path(file.name)
    try:
        table.to_csv(pending, sep=";", encoding="utf-8-sig", index=False)
        if path.read_bytes() != original:
            st.warning("Карта изменилась. Откройте актуальные данные и повторите правки.")
            return
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)
    st.success("Решения сохранены.")


def render_cohorts(run: Path, profile: dict) -> None:
    path = run / "cohort_map.csv"
    example = run == EXAMPLE_DIR
    snapshot, db = (run / name for name in ("radar_snapshot.xlsx", "radar.db"))
    if not example and not path.exists() and snapshot.is_file() and db.is_file():
        st.caption("Правила сопоставления когорт рассчитаны на рак предстательной железы.")
        top = st.number_input("Молекул из шорт-листа", min_value=1, value=3, key=f"top:{run}")
        if st.button("Построить карту когорт", type="primary", disabled=is_busy()):
            start_job("Карта когорт", PIPELINE / "stage2_cohort_map.py", "--db", db, "--shortlist", snapshot,
                        "--top", top, "--out", path)
    if not path.is_file():
        st.info("Карта когорт пока отсутствует.")
        return

    original = path.read_bytes()
    table = read_csv(original)
    names = {cohort["id"]: cohort["name"] for cohort in profile["cohorts"]}
    table.insert(3, "cohort_name", table["cohort_id"].map(names).fillna(table["cohort_id"]))
    columns = {
        "molecule": "Молекула", "cohort_name": "Когорта",
        "evidence_ids": "Исследования (NCT)", "reviewer": "Эксперт",
        "note": "Примечание", "reviewed_at": "Дата проверки",
        "status": st.column_config.SelectboxColumn("Решение", options=STATUSES, required=True),
    }
    download(path, "Скачать карту когорт")
    if table.empty or example:
        st.dataframe(table, column_config=columns, hide_index=True)
        if table.empty:
            st.info("В карте нет связей с когортами.")
        return
    st.caption("hypothesis — гипотеза · confirmed — подтверждена · rejected — отклонена")
    review_key = f"review:{run}:{hashlib.sha256(original).hexdigest()}"
    with st.form(review_key):
        edited = st.data_editor(
            table, column_config=columns, hide_index=True,
            disabled=[column for column in table if column not in EDITABLE],
            key=f"{review_key}:editor",
        )
        if st.form_submit_button("Сохранить решения", type="primary", disabled=is_busy()):
            if not edited["status"].isin(STATUSES).all():
                st.error("Выберите решение для каждой строки.")
                return
            changed = edited[list(EDITABLE)].ne(table[list(EDITABLE)]).any(axis=1)
            if changed.any():
                edited.loc[changed, "reviewed_at"] = datetime.now().isoformat(timespec="seconds")
                save_review(path, original, edited.drop(columns="cohort_name"))
            else:
                st.info("Изменений нет.")


def download(path: Path, label: str) -> None:
    try:
        data = path.read_bytes()
    except OSError as exc:
        st.warning(f"Файл «{path.name}» недоступен: {exc.strerror}.")
        return
    st.download_button(label, data, file_name=path.name, key=f"download:{path}")


def render_actions(run: Path, path: Path, profile: dict, config: Path) -> None:
    table = read_csv(path.read_bytes())
    names = {cohort["id"]: cohort["name"] for cohort in profile["cohorts"]}
    pairs = {
        (row.mol_id.strip(), row.cohort_id.strip()): f"{row.molecule} · {names[row.cohort_id.strip()]}"
        for row in table.itertuples()
        if row.status.strip().casefold() == "confirmed" and row.cohort_id.strip() in names
    }
    if not pairs:
        st.info("Для расчёта численности, сбора конкурентов и расчёта упаковок подтвердите когорты в карте.")
    with st.expander("Численность пациентов"):
        method = st.selectbox(
            "Источники", ("both", "llm", "tables"),
            format_func={"both": "Статистика и GigaChat", "llm": "GigaChat",
                         "tables": "Локальная статистика"}.get,
        )
        if st.button("Оценить численность", disabled=not pairs or is_busy()):
            start_job("Численность пациентов", PIPELINE / "cohort_patients.py", path, "--config", config, "--patient-method", method)
    with st.expander("Конкуренты и упаковки"):
        selected = st.multiselect("Подтверждённые пары", list(pairs), format_func=pairs.get,
                                  key=f"pairs:{run}")
        selection = [part for pair in selected for part in ("--pair", *pair)]
        all_grls_files = st.checkbox("Искать во всех файлах выгрузки ГРЛС", key=f"all_grls_files:{run}",
                                     help="По умолчанию используется файл «Действующий».")
        accept_candidates = st.checkbox(
            "Использовать предложенный GigaChat список конкурентов без ручной проверки",
            key=f"accept_candidates:{run}",
        )
        st.caption("После сбора конкурентов автоматически собираются черновики досье.")
        if st.button("Собрать данные по конкурентам", disabled=not selected or not accept_candidates or is_busy()):
            sources = () if all_grls_files else ("--active-grls",)
            start_job("Сбор конкурентов", PIPELINE / "main.py", "--work-dir", run,
                      "--competitors-only", "--accept-candidates", *sources, *selection)
        days = st.number_input("Дней непрерывного лечения", min_value=1, value=365)
        if st.button("Рассчитать упаковки", disabled=not selected or is_busy()):
            start_job("Расчёт упаковок", PIPELINE / "main.py", "--work-dir", run, "--packs-only", "--pack-days", days, *selection)
    if st.button("Собрать досье", disabled=table.empty or is_busy()):
        start_job("Сборка досье", PIPELINE / "main.py", "--work-dir", run, "--dossiers-only")


def render_artifacts(run: Path) -> None:
    report, estimates = (run / name for name in ("cohort_patients.json", "cohort_patients.csv"))
    if report.is_file() or estimates.is_file():
        st.subheader("Численность пациентов")
        method = None
        if report.is_file():
            data = json.loads(report.read_text(encoding="utf-8-sig"))
            method = data.get("method")
            download(report, "Скачать отчёт по численности (JSON)")
            if method == "tables":
                st.json(data, expanded=1)
        if estimates.is_file() and method != "tables":
            st.dataframe(read_csv(estimates.read_bytes()), hide_index=True)
            download(estimates, "Скачать оценки численности (CSV)")

    groups = {
        "Отчёты по конкурентам": sorted(run.glob("competitor_runs/run_*/report.html"), reverse=True),
        "Расчёты упаковок": sorted(run.glob("pack_calculations/*.json")),
        "Досье": sorted(
            (path for path in run.glob("dossiers*/*.xlsx") if not path.name.startswith("~$")),
            reverse=True,
        ),
        "Метрики": [run / "pipeline_metrics.xlsx"] if (run / "pipeline_metrics.xlsx").is_file() else [],
    }
    for title, files in groups.items():
        if files:
            with st.expander(title):
                for path in files:
                    download(path, path.relative_to(run).as_posix())
    if not any(groups.values()) and not (report.is_file() or estimates.is_file()):
        st.info("Готовых отчётов пока нет.")


def render_run_workspace(page: str) -> None:
    st.title(page)
    with st.expander("Как пользоваться"):
        if page == "Карта когорт":
            st.markdown(
                "1. Выберите прогон поиска исследований и нажмите **Построить карту когорт**.\n"
                "2. Проверьте исследования по номерам NCT, укажите решение, эксперта и примечание.\n"
                "3. Нажмите **Сохранить решения**."
            )
        else:
            st.markdown(
                "1. Выберите прогон с построенной картой когорт.\n"
                "2. Для подтверждённых когорт оцените численность пациентов. Для сбора конкурентов и расчёта упаковок "
                "выберите нужные пары «молекула — когорта».\n"
                "3. Соберите досье и скачайте готовые файлы."
            )
    try:
        run = select_run()
        if run is None:
            return
        config = run / "run_profile.json"
        if not config.is_file():
            config = DEFAULT_PROFILE
        profile = json.loads(config.read_text(encoding="utf-8-sig"))
        if page == "Карта когорт":
            render_cohorts(run, profile)
        else:
            path = run / "cohort_map.csv"
            if run != EXAMPLE_DIR:
                if path.is_file():
                    render_actions(run, path, profile, config)
                else:
                    st.info("Чтобы запустить расчёты, сначала постройте карту когорт.")
            render_artifacts(run)
    except (OSError, ValueError, KeyError) as exc:
        st.error(f"Не удалось обработать данные прогона: {exc}")
