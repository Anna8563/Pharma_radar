"""Импорт записей из локальных таблиц одобрений PMDA."""
import argparse
from contextlib import closing
import datetime as dt
import re
import sqlite3
import json

from radar_stage1 import CODE_RE, is_generic

MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
ROW_START = re.compile(r"^\s*(?:\d{1,3}\s+)?([A-Z][a-z]{2,4})\.?\s+(\d{1,2}),\s+(\d{4})\b")


def read_approval_rows(path):
    """Сопоставляет названия только с ингредиентом и брендом той же строки."""
    import pdfplumber

    rows = []
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages:
            for table in page.extract_tables():
                if not table:
                    continue
                header = [re.sub(r"\s+", " ", cell or "").lower() for cell in table[0]]
                indexes = {}
                for field, prefix in (("date", "approval date"), ("brand", "brand name"),
                                      ("ingredient", "active ingredient")):
                    indexes[field] = next((i for i, cell in enumerate(header)
                                           if cell.startswith(prefix)), None)
                if any(index is None for index in indexes.values()):
                    continue
                for row in table[1:]:
                    match = ROW_START.match(row[indexes["date"]] or "")
                    month = MONTHS.get(match[1][:3].lower()) if match else None
                    ingredient = row[indexes["ingredient"]]
                    brand = (row[indexes["brand"]] or "").split("(", 1)[0]
                    if month and ingredient:
                        date = dt.date(int(match[3]), month, int(match[2])).isoformat()
                        rows.append((date, re.sub(r"\s+", " ", f"{ingredient} | {brand}").strip()))
    if not rows:
        raise SystemExit(f"{path}: не найдена таблица PMDA с датой, брендом и действующим веществом.")
    return rows


def build_matcher(molecules):
    """molecules: список (canonical_name, [alias_key,...]). Только МНН-подобные ключи."""
    key_to_mol = {}
    for name, aliases in molecules:
        for k in aliases:
            if len(k) >= 5 and not CODE_RE.match(k) and not is_generic(k) \
                    and not re.search(r"\d", k):
                key_to_mol.setdefault(k, name)
    if not key_to_mol:
        return None, key_to_mol
    keys = sorted(key_to_mol, key=len, reverse=True)
    rx = re.compile(r"\b(?:" + "|".join(re.escape(k) for k in keys) + r")\b", re.I)
    return rx, key_to_mol


def match_events(blocks, rx, key_to_mol, since):
    events = []
    for date, text in blocks:
        if date < since or rx is None:
            continue
        for k in {m.lower() for m in rx.findall(text)}:
            events.append((date, k, key_to_mol[k], text[:300]))
    return events


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="radar.db")
    ap.add_argument("--pdf", nargs="+", required=True, help="пути к PDF-спискам PMDA")
    ap.add_argument("--since", default=(dt.date.today() - dt.timedelta(days=365)).isoformat())
    args = ap.parse_args(argv)

    with closing(sqlite3.connect(args.db)) as con, con:
        con.execute("""CREATE TABLE IF NOT EXISTS regulatory_events(
          source TEXT, event_type TEXT, event_date TEXT, matched_alias TEXT, molecule TEXT,
          brand_text TEXT, source_file TEXT, loaded_at TEXT)""")
        mols = [(n, json.loads(a)) for n, a in
                con.execute("SELECT canonical_name, aliases FROM molecules")]
        rx, key_to_mol = build_matcher(mols)
        now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")

        for src in args.pdf:
            blocks = read_approval_rows(src)
            events = match_events(blocks, rx, key_to_mol, args.since)
            con.execute("DELETE FROM regulatory_events WHERE source='PMDA' AND source_file=?", (src,))
            for date, key, mol, text in events:
                con.execute("INSERT INTO regulatory_events VALUES(?,?,?,?,?,?,?,?)",
                            ("PMDA", "approval_or_change_listed", date, key, mol, text, src, now))
            print(f"{src}: строк одобрений {len(blocks)}, "
                  f"совпадений с реестром (с {args.since}): {len(events)}")
            for date, key, mol, text in sorted(events, reverse=True)[:15]:
                print(f"  {date}  {mol}  <- {text[:90]}")


if __name__ == "__main__":
    main()
