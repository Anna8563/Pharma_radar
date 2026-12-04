"""
Pharma Radar — Этап 2 (минимум): карта когорт «молекула -> клиническая группа».

Читает исследования кандидата из radar.db (название, заболевания, критерии
включения), по ключевым словам предлагает клинические когорты, линию лечения и
биомаркеры и записывает их в cohort_map.csv со статусом «hypothesis» (гипотеза).
Это ГИПОТЕЗЫ по тексту реестров: подтверждать их должен эксперт (онколог).

Рабочий процесс:
  1. python stage2_cohort_map.py --db radar.db --shortlist radar_snapshot.xlsx --top 3
  2. Откройте cohort_map.csv в Excel, проверьте строки по evidence_ids
     (номера NCT) и поставьте в столбце status:
         confirmed — когорта подтверждена,   rejected — отклонена;
     заполните reviewer и reviewed_at (ГГГГ-ММ-ДД).
  3. Подтверждённые когорты читает мост radar_to_collector.py (--cohort-map)
     и по ним подбирает конкурентов в РФ.
При повторном запуске ваши отметки (status, reviewer, reviewed_at, note)
сохраняются, обновляются только счётчики и доказательства.

Идентификаторы когорт те же, что в competitor_collector/config/rpj.json:
  localized_very_high_risk_n1, psa_recurrence, nmcrpc_high_risk, mhspc, mcrpc.
Схема клинического выбора заказчика (HTML/DOCX) черновая и требует проверки
онкологом: этот скрипт её не заменяет.
"""
import argparse
import csv
import datetime as dt
import json
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pipeline_metrics import DEFAULT_RUN_DIR, update_cohort_metrics

COHORT_RULES = {
    "mcrpc": [
        r"(?<![\w-])(?<!non )metastatic\W+(?:\w+\W+){0,6}castrat\w*[- ]resistan",
        r"\bmcrpc\b",
        r"castrat\w*[- ]resistan\w*\W+(?:\w+\W+){0,6}(?<!non-)metasta",
    ],
    "nmcrpc_high_risk": [
        r"non[- ]?metastatic\W+(?:\w+\W+){0,6}castrat\w*[- ]resistan",
        r"\bnmcrpc\b",
    ],
    "mhspc": [
        r"hormone[- ]sensitive",
        r"castrat\w*[- ]sensitive",
        r"\bmhspc\b|\bmcspc\b|\bhspc\b",
    ],
    "psa_recurrence": [
        r"biochemical(?:ly)?\W+recurren",
        r"psa\W+recurren",
        r"rising\W+psa",
    ],
    "localized_very_high_risk_n1": [
        r"very[- ]high[- ]risk",
        r"node[- ]positive",
        r"\bn1\b",
    ],
}
BIOMARKERS = {
    "BRCA1/2": r"\bbrca\s?[12]?\b|brca1|brca2",
    "HRR/HRD": r"homologous recombination|\bhrr\b|\bhrd\b",
    "ATM": r"\batm\b",
    "PSMA": r"\bpsma\b",
    "PTEN": r"\bpten\b",
    "MSI-H/dMMR": r"msi-?h\b|microsatellite instab|dmmr|mismatch repair",
    "TMB-H": r"tumou?r mutational burden|\btmb\b",
    "CDK12": r"\bcdk12\b",
    "neuroendocrine": r"neuroendocrine|small cell",
}
# Промежуток между «prior» и препаратом: не пересекает границу предложения и отрицание
GAP = r"(?:(?!\bno\b|\bnot\b|\bwithout\b)[^.;\n]){0,60}?"
NOT = r"(?<!no )(?<!not )(?<!without )"
ARPI = r"(?:abiraterone|enzalutamide|apalutamide|darolutamide|androgen receptor pathway|arpi)"
TAXANE = r"(?:docetaxel|cabazitaxel|taxane)"
LINE_HINTS = {
    "prior ARPI": NOT + r"\b(?:prior|previous\w*|progress\w*|after)\b" + GAP + ARPI,
    "prior taxane": NOT + r"\b(?:prior|previous\w*|progress\w*|after)\b" + GAP + TAXANE,
    "taxane-naive": r"(?:taxane|chemotherapy)[- ]naive|no prior (?:taxane|chemotherapy|docetaxel)",
    "ARPI-naive": r"(?:arpi|abiraterone|enzalutamide)[- ]naive|no prior (?:arpi|abiraterone|enzalutamide|androgen receptor)",
}
FIELDS = ["molecule", "mol_id", "cohort_id", "n_studies_matched", "n_studies_total",
          "evidence_ids", "biomarkers", "line_hints", "status", "reviewer", "reviewed_at", "note"]
KEEP = ("status", "reviewer", "reviewed_at", "note")


def find_hits(text, rules):
    return {name for name, pats in rules.items()
            if any(re.search(p, text, re.I) for p in (pats if isinstance(pats, list) else [pats]))}


def classify(text):
    return (find_hits(text, COHORT_RULES), find_hits(text, BIOMARKERS), find_hits(text, LINE_HINTS))


def names_from_shortlist(path, top):
    import pandas as pd
    return [str(m) for m in pd.read_excel(path, sheet_name="Шорт-лист")["molecule"].head(top)]


def find_molecule(con, name):
    name = name.lower()
    for mol_id, canon, aliases in con.execute("SELECT mol_id, canonical_name, aliases FROM molecules"):
        if canon.lower() == name or name in [a.lower() for a in json.loads(aliases)]:
            return mol_id, canon
    return None, None


def build_rows(con, name):
    mol_id, canon = find_molecule(con, name)
    if not mol_id:
        print("ПРЕДУПРЕЖДЕНИЕ: молекула «{}» не найдена в базе, пропускаю.".format(name))
        return []
    studies = con.execute(
        "SELECT s.study_id, s.title, s.conditions, s.eligibility FROM studies s "
        "JOIN study_molecules sm USING(study_id) WHERE sm.mol_id=?", (mol_id,)).fetchall()
    matched, bio, line, unclassified = defaultdict(list), defaultdict(Counter), defaultdict(Counter), []
    for sid, title, cond, elig in studies:
        cohorts, markers, lines = classify(" ".join(filter(None, (title, cond, elig))))
        if not cohorts:
            unclassified.append(sid)
        for c in cohorts:
            matched[c].append(sid)
            bio[c].update(markers)
            line[c].update(lines)
    print("{}: исследований {}, без когорты {}".format(canon, len(studies), len(unclassified)))
    rows = []
    for c, ids in matched.items():
        rows.append({
            "molecule": canon, "mol_id": mol_id, "cohort_id": c,
            "n_studies_matched": len(ids), "n_studies_total": len(studies),
            "evidence_ids": "; ".join(sorted(ids)[:6]),
            "biomarkers": "; ".join("{} ({})".format(k, v) for k, v in bio[c].most_common()),
            "line_hints": "; ".join("{} ({})".format(k, v) for k, v in line[c].most_common()),
            "status": "hypothesis", "reviewer": "", "reviewed_at": "", "note": "",
        })
    return rows


def read_existing(path):
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f, delimiter=";"))


def merge(old, new):
    """Обновляет счётчики, сохраняя отметки эксперта; ручные строки не трогает."""
    index = {(r["molecule"].lower(), r["cohort_id"]): r for r in old}
    for r in new:
        key = (r["molecule"].lower(), r["cohort_id"])
        if key in index:
            for k in KEEP:
                r[k] = index[key].get(k, r[k]) or r[k]
            index[key].update(r)
        else:
            index[key] = r
    return sorted(index.values(), key=lambda r: (r["molecule"].lower(), r["cohort_id"]))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", type=Path, default=DEFAULT_RUN_DIR / "radar.db")
    ap.add_argument("--molecules", nargs="*", help="молекулы (имя или синоним)")
    ap.add_argument("--shortlist", type=Path, default=DEFAULT_RUN_DIR / "radar_snapshot.xlsx", help="radar_snapshot.xlsx: взять первые --top молекул шорт-листа")
    ap.add_argument("--top", type=int, default=3)
    ap.add_argument("--out", type=Path, default=DEFAULT_RUN_DIR / "cohort_map.csv")
    args = ap.parse_args()
    names = args.molecules or (names_from_shortlist(args.shortlist, args.top) if args.shortlist else [])
    if not names:
        raise SystemExit("Укажите --molecules или --shortlist.")

    if not args.db.is_file():
        ap.error(f"База не найдена: {args.db}")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(args.db)
    new = [r for n in names for r in build_rows(con, n)]
    rows = merge(read_existing(args.out), new)
    with args.out.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, delimiter=";")
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in FIELDS})
    update_cohort_metrics(args.out, rows)
    c = Counter(r["status"] for r in rows)
    print("Записано {} строк в {}: {}".format(len(rows), args.out, dict(c)))
    print("Следующий шаг: откройте файл в Excel, проверьте evidence_ids и поставьте "
          "status = confirmed / rejected, reviewer, reviewed_at.")


if __name__ == "__main__":
    main()
