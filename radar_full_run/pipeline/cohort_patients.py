"""Оценить численность клинических когорт в РФ по карте когорт."""

import argparse
import csv
import json
import sys
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import NamedTemporaryFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from pipeline_metrics import DEFAULT_RUN_DIR, update_patient_metrics
STATS = ROOT / "patient_stats"
PROFILE = ROOT / "competitor_collector" / "config" / "rpj.json"
ONCO_COUNT = "Состояли на учёте на конец года"
ROS_COUNTS = {
    "Численность пациентов, состоящих под диспансерным наблюдением",
    "Численность пациентов, состоящих под диспансерным наблюдением на конец года",
}


def add_arguments(parser):
    parser.add_argument("--patient-method", choices=("tables", "llm", "both"), default="both",
                        help="источники численности когорт (по умолчанию оба)")
    parser.add_argument("--collector-src", type=Path, default=ROOT / "competitor_collector" / "src")
    parser.add_argument("--patient-year", type=int, help="год оценки (по умолчанию последний год данных)")
    parser.add_argument("--stats-dir", type=Path, default=STATS, help="каталог двух CSV со статистикой")


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle, delimiter=";"))


def normalize_label(value):
    return " ".join(value.casefold().replace("ё", "е").split())


def patient_count(value, multiplier=1):
    try:
        count = Decimal("".join(value.split()).replace(",", ".")) * multiplier
        if count.is_finite() and count >= 0 and count == count.to_integral_value():
            return int(count)
    except InvalidOperation:
        pass
    return None


def matches(cohort, oncology, rosstat, year):
    names = {normalize_label(name) for name in [cohort["name"], *cohort.get("statistics_labels", [])]}
    result = []
    for row in oncology:
        if (row["year"] == str(year) and normalize_label(row["diagnosis"]) in names
                and row["indicator"] == ONCO_COUNT and row["unit"] == "человек"):
            count = patient_count(row["value"])
            if count is not None and row["source_url"]:
                result.append({**row, "dataset": "oncology", "patients": count})
    for row in rosstat:
        if (row["year"] == str(year)
                and names.intersection(map(normalize_label, (row["row"], row["table_title"])))
                and row["indicator"] in ROS_COUNTS):
            multiplier = {"всего, тыс. человек": 1000, "всего, человек": 1,
                          "человек": 1, "тыс. человек": 1000}.get(normalize_label(row["unit"]))
            count = patient_count(row["published_value"], multiplier) if multiplier else None
            if count is not None and row["source"]:
                result.append({**row, "dataset": "rosstat", "patients": count})
    return result


FIELDS = {
    "patients": {"type": ["integer", "null"]},
    "low": {"type": ["integer", "null"]},
    "high": {"type": ["integer", "null"]},
    "reasoning": {"type": "string"},
    "sources": {"type": "array", "items": {"type": "string"}},
}
SCHEMA = {"type": "object", "properties": FIELDS, "required": list(FIELDS),
          "additionalProperties": False}


def estimate(client, cohort, indication, year, statistics):
    result = client.chat_json([
        {"role": "system", "content": (
            "Оцени число пациентов в России на конец указанного года для заданной когорты. "
            "Используй локальную статистику и свои знания. Если прямого значения нет, "
            "рассчитай ориентировочную численность с явными допущениями, когда для них есть основания. "
            "Верни patients как ориентир в людях, low и high как границы, reasoning с формулой, "
            "периодом, знаменателем и допущениями. Для точного значения границы совпадают. "
            "Число пациентов по всему диагнозу может служить базой для расчёта подгруппы. "
            "Годовую заболеваемость и размер выборки исследования нельзя выдавать за численность когорты. "
            "В sources укажи использованные ссылки из statistics. Источники, которые помнишь, "
            "укажи только в reasoning как непроверенные библиографические сведения, без догадок о ссылках. "
            "Если обоснованной оценки нет, верни patients, low и high равными null и объясни пробел."
        )},
        {"role": "user", "content": json.dumps({
            "cohort": cohort["name"], "definition_notes": cohort.get("notes", ""),
            "indication": indication, "year": year,
            "statistics": statistics,
        }, ensure_ascii=False)},
    ], SCHEMA)
    patients, low, high = (result.get(key) for key in ("patients", "low", "high"))
    reasoning, sources = result.get("reasoning"), result.get("sources")
    if not isinstance(reasoning, str) or not reasoning.strip() or not isinstance(sources, list):
        raise ValueError("В ответе GigaChat отсутствует обоснование или список источников.")
    allowed_urls = {row.get("source_url") or row.get("source") for row in statistics}
    if any(not isinstance(url, str) or url not in allowed_urls for url in sources):
        raise ValueError("GigaChat сослался на публикацию вне переданной статистики.")
    if patients is None and low is None and high is None:
        return {"status": "insufficient_data", "reasoning": reasoning, "sources": sources}
    if any(type(value) is not int for value in (patients, low, high)) or not 0 <= low <= patients <= high:
        raise ValueError("GigaChat вернул некорректный диапазон.")
    return {"status": "estimate", "patients": patients, "low": low, "high": high, "reasoning": reasoning,
            "sources": sources, "sources_verified": False}


def write_report(cohort_map, profile, output, args, molecules=None):
    csv_output = output.with_suffix(".csv")
    if args.patient_method != "tables" and csv_output.resolve() in {
        output.resolve(), cohort_map.resolve(),
    }:
        raise ValueError("Путь CSV с оценками совпадает с картой когорт или JSON-отчётом.")
    print(f"Читаю карту когорт: {cohort_map}", flush=True)
    cohorts = {cohort["id"]: cohort for cohort in profile["cohorts"]}
    allowed = {"confirmed", "hypothesis"} if args.include_hypotheses else {"confirmed"}
    selected = {}
    for row in read_csv(cohort_map):
        molecule, cohort_id = row["molecule"].strip(), row["cohort_id"].strip()
        status = row["status"].strip().casefold()
        if status in allowed and (molecules is None or molecule.casefold() in molecules):
            selected.setdefault(cohort_id, []).append({"molecule": molecule, "status": status})
    for cohort_id in selected:
        if cohort_id not in cohorts:
            raise ValueError(f"Когорта {cohort_id} отсутствует в профиле.")

    oncology, rosstat = [], []
    if args.patient_method in {"tables", "both"}:
        print(f"Загружаю таблицы статистики: {args.stats_dir}", flush=True)
    oncology_path = args.stats_dir / "oncology_2025.csv"
    rosstat_path = args.stats_dir / "rosstat_morbidity_2025.csv"
    if args.patient_method != "llm" or oncology_path.is_file():
        oncology = [row for row in read_csv(oncology_path)
                    if normalize_label(row["territory"]) == "россия"
                    and normalize_label(row["population_group"]) == "все население"]
    if args.patient_method != "llm" or rosstat_path.is_file():
        rosstat = read_csv(rosstat_path)
    disease = [row for row in oncology if row["icd10"] == profile.get("indicationCode")]
    year = args.patient_year or max(
        (int(row["year"]) for row in (disease or oncology + rosstat)), default=date.today().year - 1
    )
    background = [row for row in disease if row["year"] == str(year)]
    print(f"Когорт к обработке: {len(selected)}. Год: {year}. Режим: {args.patient_method}.", flush=True)

    client = None
    client_error = None
    if selected and args.patient_method in {"llm", "both"}:
        print("Загружаю настройки GigaChat.", flush=True)
        sys.path.insert(0, str(args.collector_src.resolve()))
        try:
            from suggest_competitors import GigaChatError, make_client
        except ImportError as error:
            client_error = str(error)
        else:
            try:
                client = make_client()
            except (GigaChatError, OSError, ValueError) as error:
                client_error = str(error)

    results = []
    for index, (cohort_id, links) in enumerate(selected.items(), 1):
        cohort = cohorts[cohort_id]
        print(f'[{index}/{len(selected)}] {cohort["name"]}', flush=True)
        result = {"cohort_id": cohort_id, "cohort": cohort["name"], "molecules": links}
        rows = matches(cohort, oncology, rosstat, year)
        if args.patient_method in {"tables", "both"}:
            print(f"  Таблицы — прямых совпадений: {len(rows)}.", flush=True)
            result["tables"] = {"status": "found" if rows else "no_exact_match", "rows": rows}
        if args.patient_method in {"llm", "both"}:
            if client_error is not None:
                result["gigachat"] = {"status": "error", "reason": client_error}
            else:
                statistics = rows + [
                    row for row in background
                    if row["indicator"] == ONCO_COUNT and row["source_url"]
                    and not any(row.items() <= match.items() for match in rows)
                ]
                result["statistics_for_gigachat"] = statistics
                print(f"  GigaChat — строк локальной статистики: {len(statistics)}.", flush=True)
                try:
                    result["gigachat"] = estimate(client, cohort, profile["indication"], year, statistics)
                except (GigaChatError, OSError, ValueError, KeyError) as error:
                    result["gigachat"] = {"status": "error", "reason": str(error)}
            status = result["gigachat"]["status"]
            message = {"estimate": "оценка получена", "insufficient_data": "недостаточно данных",
                       "error": "ошибка, подробности будут в отчёте"}[status]
            print(f'  {result["gigachat"].get("stage", "GigaChat")} — {message}.', flush=True)
        results.append(result)
    report = {"territory": "Россия", "year": year, "indication": profile["indication"],
              "method": args.patient_method, "diagnosis_context": background, "cohorts": results}

    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            json.dump(report, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.close()
            temp.replace(output)
        finally:
            handle.close()
            temp.unlink(missing_ok=True)
    if args.patient_method != "tables":
        with NamedTemporaryFile(mode="w", encoding="utf-8-sig", newline="",
                                dir=output.parent, delete=False) as handle:
            temp = Path(handle.name)
            try:
                writer = csv.writer(handle, delimiter=";")
                writer.writerow(["cohort_id", "cohort", "territory", "year", "patients",
                                 "low", "high", "status", "sources", "reasoning"])
                for row in results:
                    assessment = row["gigachat"]
                    writer.writerow([
                        row["cohort_id"], row["cohort"], report["territory"], year,
                        assessment.get("patients"), assessment.get("low"), assessment.get("high"),
                        assessment["status"], " | ".join(assessment.get("sources", [])),
                        assessment.get("reasoning", assessment.get("reason", "")),
                    ])
                handle.close()
                temp.replace(csv_output)
            finally:
                handle.close()
                temp.unlink(missing_ok=True)
        print(f"Таблица оценок GigaChat: {csv_output}", flush=True)
    print(f"Когорт: {len(results)}. Отчёт: {output}", flush=True)
    update_patient_metrics(cohort_map, output, report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cohort_map", nargs="?", type=Path, default=DEFAULT_RUN_DIR / "cohort_map.csv")
    parser.add_argument("--config", type=Path, default=PROFILE)
    parser.add_argument("--out", type=Path, help="по умолчанию cohort_patients.json рядом с картой")
    parser.add_argument("--include-hypotheses", action="store_true")
    add_arguments(parser)
    args = parser.parse_args()
    try:
        profile = json.loads(args.config.read_text(encoding="utf-8-sig"))
        output = args.out or args.cohort_map.with_name("cohort_patients.json")
        if output.resolve() == args.cohort_map.resolve():
            raise ValueError("Укажите отдельный файл для отчёта.")
        write_report(args.cohort_map, profile, output, args)
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"Ошибка: {error}\n")


if __name__ == "__main__":
    main()
