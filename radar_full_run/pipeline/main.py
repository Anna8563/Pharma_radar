"""Запустить радар, проверку когорт и сбор конкурентов по выбранной когорте."""

import argparse
import csv
import json
import re
import subprocess
import sys
from datetime import datetime
from importlib.util import find_spec
from pathlib import Path

from cohort_patients import add_arguments, write_report
from arca_pack_calculator import calculate_packs, write_result
from pipeline_metrics import DEFAULT_RUN_DIR, update_pack_metrics
from stage2_cohort_map import names_from_shortlist
from trial_discovery.radar_stage1 import add_regional_arguments, regional_command_args


ROOT = Path(__file__).resolve().parent.parent
COLLECTOR = ROOT / "competitor_collector"
STREAMLIT_APP = ROOT / "streamlit_app" / "app.py"


def run_script(path, *args):
    subprocess.run([sys.executable, str(path), *map(str, args)], check=True)


def choose_cohorts(path, molecules, cohorts, include_hypotheses, pairs=None):
    allowed = {"confirmed", "hypothesis"} if include_hypotheses else {"confirmed"}
    with path.open(encoding="utf-8-sig", newline="") as handle:
        rows = [
            row for row in csv.DictReader(handle, delimiter=";")
            if row["molecule"].strip().casefold() in molecules
            and row["status"].strip().casefold() in allowed
            and row["cohort_id"].strip() in cohorts
        ]
    if not rows:
        raise ValueError("Для текущего шорт-листа нет доступных когорт. Проверьте статусы и сохраните CSV.")
    if pairs:
        by_pair = {(row["mol_id"].strip(), row["cohort_id"].strip()): row for row in rows}
        selected = list(dict.fromkeys(map(tuple, pairs)))
        missing = [f"{mol_id} / {cohort_id}" for mol_id, cohort_id in selected
                   if (mol_id, cohort_id) not in by_pair]
        if missing:
            raise ValueError("Недоступные пары: " + ", ".join(missing))
        return [by_pair[pair] for pair in selected]
    for index, row in enumerate(rows, 1):
        print(f'{index}. {row["molecule"]} — {cohorts[row["cohort_id"].strip()]} ({row["status"]})')
    while True:
        answer = input("Номера строк через запятую (Enter — завершить): ").strip()
        if not answer:
            return []
        parts = [part.strip() for part in answer.split(",")]
        if all(part.isdecimal() and len(part) <= len(str(len(rows))) for part in parts):
            indices = dict.fromkeys(map(int, parts))
            if all(1 <= index <= len(rows) for index in indices):
                return [rows[index - 1] for index in indices]
        print("Введите номера из списка через запятую, например 2,4,7.")


def build_dossiers(work_dir, config, previous_dir):
    output = work_dir / "dossiers"
    if output.exists():
        output = work_dir / f"dossiers_{datetime.now():%Y%m%d_%H%M%S_%f}"
    estimates = work_dir / "cohort_patients.csv"
    options = ["--estimates", estimates] if estimates.is_file() else []
    if previous_dir:
        options.extend(("--dossier-input", previous_dir))
    run_script(Path(__file__).with_name("build_dossiers.py"),
               "--cohort-map", work_dir / "cohort_map.csv", "--out", output,
               "--config", config, "--competitor-runs", work_dir / "competitor_runs",
               *options)


def collect_packs(work_dir, row, cohort, days):
    mol_id, cohort_id = (row[key].strip() for key in ("mol_id", "cohort_id"))
    if not re.fullmatch(r"MOL-[0-9a-fA-F]{8}", mol_id) or not re.fullmatch(r"[\w-]+", cohort_id):
        raise ValueError(f"Некорректная связь {mol_id!r} / {cohort_id!r}")
    drug = row["molecule"].strip()
    query = f"{drug} {cohort.get('web_search_name_en') or cohort['name']}"
    directory = work_dir / "pack_calculations"
    directory.mkdir(exist_ok=True)
    output = directory / f"{mol_id}__{cohort_id}.json"
    print(f"Расчёт упаковок Arca для {drug} / {cohort['name']}", flush=True)
    result = calculate_packs(query, days, drug_name=drug)
    result.update(mol_id=mol_id, cohort_id=cohort_id, molecule=drug, cohort=cohort["name"])
    write_result(output, result)
    update_pack_metrics(directory)
    status = result.get("reason", result["status"])
    print(f"{output} — {status}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--months", type=int, default=12, help="глубина поиска исследований в месяцах")
    parser.add_argument("--top", type=int, default=3, help="число молекул из шорт-листа")
    parser.add_argument("--work-dir", type=Path, default=DEFAULT_RUN_DIR, help="каталог базы, Excel и карты когорт")
    parser.add_argument("--config", type=Path, help="Переопределить профиль прогона")
    parser.add_argument("--include-hypotheses", action="store_true", help="разрешить выбор когорт со статусом hypothesis")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--graph", metavar="MOL_ID", help="Открыть граф показаний для молекулы из прогона")
    modes.add_argument("--streamlit-only", action="store_true", help="Запустить Streamlit для поиска молекулы")
    parser.add_argument("--graph-app", type=Path, help="Переопределить путь к app.py для --graph")
    modes.add_argument("--dossiers-only", action="store_true", help="Собрать досье по готовым файлам")
    modes.add_argument("--prepare-only", action="store_true",
                       help="Собрать исследования и карту для проверки")
    modes.add_argument("--resume-after-review", action="store_true",
                       help="Продолжить с оценки численности по проверенной карте")
    modes.add_argument("--competitors-only", action="store_true",
                        help="Использовать существующую карту когорт и перейти к сбору конкурентов")
    modes.add_argument("--packs-only", action="store_true", help="Рассчитать упаковки по готовой карте когорт")
    parser.add_argument("--pair", action="append", nargs=2, metavar=("MOL_ID", "COHORT_ID"),
                        help="Выбрать пару без интерактивного ввода. Можно указать несколько раз.")
    parser.add_argument("--accept-candidates", action="store_true",
                        help="Подтвердить список кандидатов без запроса в консоли")
    parser.add_argument("--active-grls", action="store_true",
                        help="Читать только файл «Действующий» в архиве ГРЛС")
    parser.add_argument("--pack-days", type=int, default=365, help="Дней непрерывного лечения для расчёта упаковок")
    parser.add_argument("--dossier-input", type=Path, help="Каталог ранее заполненных карточек")
    parser.add_argument("--names", type=Path,
                        help="Готовый JSON со списком МНН для сбора без GigaChat")
    add_regional_arguments(parser)
    add_arguments(parser)
    args = parser.parse_args()
    if args.top < 1 or args.months < 1:
        parser.error("--top и --months должны быть положительными.")
    if args.pack_days < 1:
        parser.error("--pack-days должен быть положительным.")
    if args.graph_app and not args.graph:
        parser.error("--graph-app используется вместе с --graph MOL_ID.")
    if args.pair and not (args.competitors_only or args.packs_only):
        parser.error("--pair используется с --competitors-only или --packs-only.")
    if args.accept_candidates and not (args.competitors_only and args.pair):
        parser.error("--accept-candidates используется с --competitors-only и --pair.")

    try:
        if args.streamlit_only or args.graph:
            app_args = []
            if args.graph:
                db = args.work_dir.resolve() / "radar.db"
                if not db.is_file():
                    raise ValueError(f"База прогона не найдена: {db}")
                app_args.extend(("--", "--radar-db", str(db), "--mol-id", args.graph))
            app = args.graph_app.resolve() if args.graph_app else STREAMLIT_APP
            if not app.is_file():
                raise ValueError(f"Приложение графа не найдено: {app}")
            if find_spec("streamlit") is None:
                requirements = STREAMLIT_APP.with_name("requirements.txt")
                raise ValueError(f'Установите зависимости Streamlit: python -m pip install -r "{requirements}"')
            subprocess.run(
                [sys.executable, "-m", "streamlit", "run", str(app), *app_args],
                cwd=app.parent, check=True,
            )
            return

        work_dir = args.work_dir.resolve()
        profile_path = work_dir / "run_profile.json"
        source = args.config or (profile_path if profile_path.is_file() else COLLECTOR / "config" / "rpj.json")
        profile_text = source.read_text(encoding="utf-8-sig")
        profile = json.loads(profile_text)
        cohort_profiles = {cohort["id"]: cohort for cohort in profile["cohorts"]}
        cohorts = {key: value["name"] for key, value in cohort_profiles.items()}
        indication = profile["indication"]
        work_dir.mkdir(parents=True, exist_ok=True)
        if source.resolve() != profile_path:
            profile_path.write_text(profile_text, encoding="utf-8")
            print(f"Профиль прогона: {source} → {profile_path}", flush=True)
        db = work_dir / "radar.db"
        shortlist = work_dir / "radar_snapshot.xlsx"
        cohort_map = work_dir / "cohort_map.csv"

        if args.dossiers_only:
            build_dossiers(work_dir, profile_path, args.dossier_input)
            return

        if args.competitors_only or args.packs_only:
            with cohort_map.open(encoding="utf-8-sig", newline="") as handle:
                molecules = {row["molecule"].strip().casefold()
                             for row in csv.DictReader(handle, delimiter=";")}
        elif not args.resume_after_review:
            print("Этап 1. Поиск молекул для РПЖ", flush=True)
            run_script(ROOT / "trial_discovery" / "radar_stage1.py", "--months", args.months,
                       "--db", db, "--out", shortlist, *regional_command_args(args))
            molecules = {name.strip().casefold() for name in names_from_shortlist(shortlist, args.top)}
            if not molecules:
                raise ValueError("В шорт-листе нет молекул.")

            print("Этап 2. Подготовка карты когорт", flush=True)
            run_script(Path(__file__).with_name("stage2_cohort_map.py"), "--db", db,
                       "--shortlist", shortlist, "--top", args.top, "--out", cohort_map)
            print(f"Откройте {cohort_map}, проверьте исследования из evidence_ids, "
                  "проставьте confirmed или rejected и сохраните CSV.")
            if args.prepare_only:
                return
            input("Нажмите Enter после сохранения карты: ")

        if not (args.competitors_only or args.packs_only):
            if args.resume_after_review:
                molecules = {name.strip().casefold() for name in names_from_shortlist(shortlist, args.top)}
            print("Оценка численности пациентов по когортам", flush=True)
            write_report(cohort_map, profile, work_dir / "cohort_patients.json", args, molecules)

        for row in choose_cohorts(cohort_map, molecules, cohorts, args.include_hypotheses, args.pair):
            cohort_id = row["cohort_id"].strip()
            if args.packs_only:
                collect_packs(work_dir, row, cohort_profiles[cohort_id], args.pack_days)
                continue
            drug = row["molecule"].strip()
            cohort = cohorts[cohort_id]
            query = (
                f"Предложи МНН потенциальных конкурентов в РФ для {drug}. "
                f"Показание: {indication}. Когорта: {cohort}. "
                "Подбирай варианты для этой когорты и верни список МНН."
            )
            print("Этап 3. Подбор и сбор данных по конкурентам в РФ", flush=True)
            selection = ("--names", args.names) if args.names else ("--query", query)
            pair_ids = ("--mol-id", row["mol_id"], "--cohort-id", row["cohort_id"])
            review = ("--accept-candidates",) if args.accept_candidates else ()
            sources = ("--active-grls",) if args.active_grls else ()
            run_script(COLLECTOR / "src" / "run_competitor_pipeline_llm.py",
                       drug, "--config", profile_path, "--runs-dir", work_dir / "competitor_runs",
                       "--cohort", cohort, "--metrics-dir", work_dir, *pair_ids, *selection, *review, *sources)
            if not args.competitors_only:
                collect_packs(work_dir, row, cohort_profiles[cohort_id], args.pack_days)
        if args.packs_only:
            return
        print("Этап 4. Сборка черновиков досье", flush=True)
        build_dossiers(work_dir, profile_path, args.dossier_input)
    except (OSError, ValueError, KeyError, EOFError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Сценарий остановлен: {error}\n")


if __name__ == "__main__":
    main()
