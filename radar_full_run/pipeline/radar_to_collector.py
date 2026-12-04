"""
Мост между этапом 1 (радар молекул) и этапом 3 (сборщик конкурентов РФ).

Берёт молекулы-кандидаты из листа «Шорт-лист» файла radar_snapshot.xlsx и
формирует JSON-профиль для collect.py: кандидаты + конкуренты из базового
профиля (по умолчанию config/rpj_extended.json), отобранные по общей когорте.

Когорты кандидатов берутся из карты когорт этапа 2 (cohort_map.csv, см.
stage2_cohort_map.py): конкурентами считаются препараты, применяемые в той же
клинической когорте. По умолчанию учитываются только ПОДТВЕРЖДЁННЫЕ экспертом
строки (status = confirmed); гипотезы включаются флагом --include-hypotheses.

Для новых молекул (ещё не зарегистрированных в РФ) ГРЛС, реестр цен и ЕИС
ожидаемо вернут 0 записей: это и есть результат «в РФ не зарегистрирован /
не закупается». Поисковые запросы по кандидатам сохраняются в
purchase_searches.csv как доказательство, что проверка выполнялась.

Нужны pandas и openpyxl (collect.py сам их не использует):
    py -3 -m pip install pandas openpyxl

Примеры:
    # когорты из карты этапа 2 (рекомендуется)
    py -3 competitor_collector\\src\\radar_to_collector.py ^
        --shortlist radar_snapshot.xlsx --top 3 --cohort-map cohort_map.csv

    # когорты задаются вручную (если этап 2 ещё не сделан)
    py -3 competitor_collector\\src\\radar_to_collector.py ^
        --shortlist radar_snapshot.xlsx --top 3 --cohorts mcrpc

    # конкретные молекулы с русскими названиями (если они есть)
    py -3 competitor_collector\\src\\radar_to_collector.py ^
        --shortlist radar_snapshot.xlsx --molecules Saruparib Opevesostat ^
        --ru Saruparib=Сарупариб --cohorts mcrpc

    # затем сбор:
    py -3 competitor_collector\\src\\collect.py ^
        --config competitor_collector\\config\\candidates.json ^
        --output competitor_collector\\output_candidates
"""
import argparse
import csv
import datetime as dt
import json
import re
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from pipeline_metrics import DEFAULT_RUN_DIR

DEFAULT_BASE = ROOT / "competitor_collector" / "config" / "rpj.json"
DEFAULT_OUT = DEFAULT_RUN_DIR / "candidates.json"
SHEET = "Шорт-лист"


def load_shortlist(path):
    try:
        df = pd.read_excel(path, sheet_name=SHEET)
    except ValueError:
        sys.exit("В файле {} нет листа «{}». Запустите radar_stage1.py и передайте "
                 "его свежий radar_snapshot.xlsx.".format(path, SHEET))
    for col in ("molecule", "aliases", "dev_codes"):
        if col not in df.columns:
            sys.exit("В листе «{}» нет столбца {}. Обновите radar_stage1.py.".format(SHEET, col))
    return df


def select_rows(df, names, top):
    if not names:
        return df.head(top)
    wanted, rows = [n.lower() for n in names], []
    for name in wanted:
        hit = None
        for _, row in df.iterrows():
            aliases = [a.lower() for a in json.loads(row["aliases"] or "[]")]
            if str(row["molecule"]).lower() == name or name in aliases:
                hit = row
                break
        if hit is None:
            print("ПРЕДУПРЕЖДЕНИЕ: «{}» нет в шорт-листе, пропускаю.".format(name))
        else:
            rows.append(hit)
    return pd.DataFrame(rows)


def load_cohort_map(path, include_hypotheses):
    """molecule(lower) -> {cohorts, profile}. Берёт confirmed (и hypothesis по флагу), rejected пропускает."""
    allowed = {"confirmed"} | ({"hypothesis"} if include_hypotheses else set())
    result = {}
    with path.open(encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f, delimiter=";"):
            if (r.get("status") or "").strip().lower() not in allowed:
                continue
            entry = result.setdefault(r["molecule"].strip().lower(),
                                      {"cohorts": [], "profile": {}, "status": set()})
            entry["cohorts"].append(r["cohort_id"].strip())
            entry["status"].add(r["status"].strip().lower())
            entry["profile"][r["cohort_id"].strip()] = {
                "biomarkers": r.get("biomarkers", ""), "lineHints": r.get("line_hints", ""),
                "evidenceIds": r.get("evidence_ids", ""), "reviewer": r.get("reviewer", ""),
                "reviewedAt": r.get("reviewed_at", "")}
    return result


def lookup_cohorts(row, cohort_map):
    names = [str(row["molecule"]).lower()] + [a.lower() for a in json.loads(row["aliases"] or "[]")]
    for n in names:
        if n in cohort_map:
            return cohort_map[n]
    return None


def candidate_entry(row, ru_names, cohorts, profile=None, cohort_source="manual"):
    inn = str(row["molecule"]).strip()
    aliases = []
    for key in json.loads(row["aliases"] or "[]"):
        if len(key) >= 3 and key != inn.lower() and key not in aliases:
            aliases.append(key)
    ru = ru_names.get(inn.lower())
    if ru:
        aliases.insert(0, ru)
    return {
        "inn": inn,
        "aliases": aliases[:10],
        "cohorts": cohorts,
        "role": "candidate",
        "cohortSource": cohort_source,
        "clinicalProfile": profile or {},
        "radarMoleculeId": row.get("mol_id"),
        "radarSource": {"studies": int(row.get("n_studies", 0) or 0),
                        "sponsors": str(row.get("sponsors", "") or "")[:200]},
    }


def search_terms(medicine):
    """Те же правила, что в collect.py: МНН + русские псевдонимы."""
    terms = [medicine.get("inn", "")]
    terms += [a for a in medicine.get("aliases", []) if re.search(r"[а-яё]", a, re.I)]
    return list(dict.fromkeys(t.strip() for t in terms if t and t.strip()))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--shortlist", default=DEFAULT_RUN_DIR / "radar_snapshot.xlsx", type=Path, help="radar_snapshot.xlsx")
    ap.add_argument("--top", type=int, default=3, help="сколько первых молекул шорт-листа взять")
    ap.add_argument("--molecules", nargs="*", help="конкретные молекулы (имя или синоним) вместо --top")
    ap.add_argument("--cohorts", nargs="+", default=None,
                    help="когорты кандидатов вручную (id из профиля); запасной вариант без карты этапа 2")
    ap.add_argument("--cohort-map", type=Path, help="cohort_map.csv из stage2_cohort_map.py")
    ap.add_argument("--include-hypotheses", action="store_true",
                    help="учитывать непроверенные гипотезы (status = hypothesis)")
    ap.add_argument("--ru", nargs="*", default=[], help="русские названия: Saruparib=Сарупариб")
    ap.add_argument("--base-config", type=Path, default=DEFAULT_BASE)
    ap.add_argument("--all-competitors", action="store_true",
                    help="взять всех конкурентов профиля, а не только из общих когорт")
    ap.add_argument("--output", type=Path, default=DEFAULT_OUT)
    args = ap.parse_args()

    base = json.loads(args.base_config.read_text(encoding="utf-8"))
    known = {c["id"] for c in base.get("cohorts", [])}
    bad = [c for c in (args.cohorts or []) if c not in known]
    if bad:
        sys.exit("Неизвестные когорты {}. Доступные: {}".format(bad, sorted(known)))
    cohort_map = load_cohort_map(args.cohort_map, args.include_hypotheses) if args.cohort_map else {}
    if not args.cohort_map and not args.cohorts:
        print("ПРЕДУПРЕЖДЕНИЕ: ни карты этапа 2, ни --cohorts не заданы; беру mcrpc по умолчанию. "
              "Это НЕ результат этапа 2.")
        args.cohorts = ["mcrpc"]

    ru_names = {}
    for item in args.ru:
        if "=" not in item:
            sys.exit("Формат --ru: Название=Русское_название, получено: " + item)
        k, v = item.split("=", 1)
        ru_names[k.strip().lower()] = v.strip()

    rows = select_rows(load_shortlist(args.shortlist), args.molecules, args.top)
    if rows.empty:
        sys.exit("Не выбрано ни одной молекулы.")
    candidates, missing = [], []
    for _, r in rows.iterrows():
        hit = lookup_cohorts(r, cohort_map) if cohort_map else None
        if hit:
            src = "cohort_map:" + "+".join(sorted(hit["status"]))
            candidates.append(candidate_entry(r, ru_names, sorted(set(hit["cohorts"])), hit["profile"], src))
        elif args.cohorts:
            candidates.append(candidate_entry(r, ru_names, args.cohorts, None, "manual"))
        else:
            missing.append(str(r["molecule"]))
    if missing:
        sys.exit("Для молекул {} нет подтверждённых когорт в {}. Проверьте cohort_map.csv "
                 "(status = confirmed) или передайте --include-hypotheses / --cohorts."
                 .format(", ".join(missing), args.cohort_map))
    all_cohorts = sorted({c for cand in candidates for c in cand["cohorts"]})

    cand_names = {c["inn"].lower() for c in candidates}
    competitors = []
    for med in base["medicines"]:
        if med["inn"].lower() in cand_names:
            continue
        if args.all_competitors or set(med.get("cohorts", [])) & set(all_cohorts):
            competitors.append(dict(med, role=med.get("role", "competitor")))

    config = dict(base)
    config["medicines"] = competitors + candidates
    config["candidates"] = [c["inn"] for c in candidates]
    config["provenance"] = {
        "generatedAt": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "generator": "radar_to_collector.py",
        "shortlistFile": str(args.shortlist),
        "baseConfig": str(args.base_config),
        "cohorts": all_cohorts,
        "cohortMap": str(args.cohort_map) if args.cohort_map else None,
        "includeHypotheses": bool(args.include_hypotheses),
        "note": "Кандидаты взяты из шорт-листа радара автоматически и требуют проверки человеком. "
                "Нулевой результат поиска по кандидату не доказывает отсутствие препарата: "
                "название в реестрах РФ может отличаться от английского МНН.",
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    n_terms = sum(len(search_terms(m)) for m in config["medicines"])
    for c in candidates:
        print("  {} -> когорты {} (источник: {})".format(c["inn"], ", ".join(c["cohorts"]), c["cohortSource"]))
    print("Кандидаты ({}): {}".format(len(candidates), ", ".join(c["inn"] for c in candidates)))
    print("Конкуренты в общих когортах ({}): {}".format(
        len(competitors), ", ".join(c["inn"] for c in competitors)))
    print("Поисковых терминов: {} (ЕИС выполнит ~{} запросов: 44-ФЗ и 223-ФЗ на каждый)".format(
        n_terms, n_terms * 2))
    print("Профиль записан: {}".format(args.output))
    print("Дальше: py -3 competitor_collector\\src\\collect.py --config {} --output <папка>".format(args.output))


if __name__ == "__main__":
    main()
