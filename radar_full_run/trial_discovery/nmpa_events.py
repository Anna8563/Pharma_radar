"""
Pharma Radar — Этап 1, Китай: одобрения NMPA из файла, полученного вами законно.

API NMPA для массовой выгрузки я не нашёл. Скрипт читает CSV/XLSX (например, ваш
ручной экспорт из раздела «药品查询» на сайте NMPA или лицензированная база) и
ищет в строках названия молекул из вашего реестра.

Нужны колонки: дата одобрения и АНГЛИЙСКОЕ название (英文名称). Строки только с
китайскими названиями не сопоставляются (нужен словарь названий).

  python nmpa_events.py --db radar.db --file nmpa_export.xlsx --since 2025-01-01
"""
import argparse
from contextlib import closing
import datetime as dt
import json
import re
import sqlite3

from cn_registry_import import read_table, resolve_columns
from pmda_events import build_matcher, match_events

FIELDS = {
    "date": ["批准日期", "批准时间", "approval_date", "date"],
    "en": ["英文名称", "英文名", "english_name", "inn"],
    "name": ["产品名称", "药品名称", "通用名称", "product_name"],
    "brand": ["商品名", "brand"],
    "company": ["生产单位", "上市许可持有人", "企业名称", "company"],
}


def iso_date(s):
    s = re.sub(r"[年月/.]", "-", str(s)).replace("日", "").strip()
    m = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    try:
        return dt.date(int(m[1]), int(m[2]), int(m[3])).isoformat() if m else None
    except ValueError:
        return None


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="radar.db")
    ap.add_argument("--file", nargs="+", required=True)
    ap.add_argument("--since", default=(dt.date.today() - dt.timedelta(days=365)).isoformat())
    ap.add_argument("--map", nargs="*", default=[])
    args = ap.parse_args(argv)
    if any(not path.lower().endswith((".csv", ".xlsx")) for path in args.file):
        ap.error("Для NMPA требуется CSV или XLSX.")
    overrides = dict(m.split("=", 1) for m in args.map)

    with closing(sqlite3.connect(args.db)) as con, con:
        con.execute("""CREATE TABLE IF NOT EXISTS regulatory_events(
          source TEXT, event_type TEXT, event_date TEXT, matched_alias TEXT, molecule TEXT,
          brand_text TEXT, source_file TEXT, loaded_at TEXT)""")
        rx, key_to_mol = build_matcher(
            [(n, json.loads(a)) for n, a in con.execute("SELECT canonical_name, aliases FROM molecules")])
        now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")

        for path in args.file:
            df = read_table(path)
            cols = resolve_columns(df, FIELDS, overrides)
            print(f"{path}: строк {len(df)}; колонки: {cols}")
            if "date" not in cols or "en" not in cols:
                print(f"  нужны колонки date и en. Заголовки: {list(df.columns)}; "
                      f"используйте --map date=<...> en=<...>")
                raise SystemExit("Проверьте заголовки файла NMPA.")
            blocks, no_en = [], 0
            for _, row in df.iterrows():
                d = iso_date(row[cols["date"]])
                if not d:
                    continue
                name = row[cols["en"]].strip()
                if not name:
                    no_en += 1
                    continue
                blocks.append((d, name))
            events = match_events(blocks, rx, key_to_mol, args.since)
            con.execute("DELETE FROM regulatory_events WHERE source='NMPA' AND source_file=?", (path,))
            for d, key, mol, text in events:
                con.execute("INSERT INTO regulatory_events VALUES(?,?,?,?,?,?,?,?)",
                            ("NMPA", "nmpa_approval_listed", d, key, mol, re.sub(r"\s+", " ", text)[:300],
                             path, now))
            print(f"  строк с датой: {len(blocks)}, без английского названия: {no_en}, "
                  f"совпадений с реестром (с {args.since}): {len(events)}")
            for d, key, mol, text in sorted(events, reverse=True)[:15]:
                print(f"    {d}  {mol}  <- {text[:80]}")


if __name__ == "__main__":
    main()
