"""
Pharma Radar — Этап 1, Япония: регуляторные события из списков PMDA.

У PMDA нет API, но есть публичные PDF: «List of Approved Drugs» (с 2004 г.)
и ежемесячные «New Drugs Approved». Скрипт читает такие PDF и ищет в каждой
строке одобрения названия молекул из вашего реестра (radar.db).

ВАЖНО (юридически безопасный режим по умолчанию): скачайте PDF с сайта PMDA
вручную и передайте путь к файлу. Передача URL тоже поддерживается, но
условия PMDA на автоматическую загрузку я не проверял — сверьтесь сами.

Запуск:
  pip install pypdf
  python pmda_events.py --db radar.db --pdf "List_of_Approved_Drugs.pdf" --since 2025-01-01
Затем снова python radar_stage1.py ... — в выгрузке появятся лист «Япония PMDA»
и столбец jp_approval_date.

Что именно фиксируется: факт появления препарата в списке PMDA — это новое
одобрение ИЛИ изменение (например, новое показание). Различать их по тексту
автоматически ненадёжно, поэтому в brand_text сохраняется фрагмент строки
для ручной проверки. Каждое событие требует проверки человеком.
"""
import argparse
import datetime as dt
import io
import re
import sqlite3
import json

from radar_stage1 import CODE_RE, is_generic

MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
ROW_START = re.compile(r"^\s*(?:\d{1,3}\s+)?([A-Z][a-z]{2,4})\.?\s+(\d{1,2}),\s+(\d{4})\b")


def read_pdf_text(path_or_url):
    from pypdf import PdfReader
    if path_or_url.lower().startswith("http"):
        import requests
        r = requests.get(path_or_url, timeout=120)
        r.raise_for_status()
        reader = PdfReader(io.BytesIO(r.content))
    else:
        reader = PdfReader(path_or_url)
    return "\n".join((pg.extract_text() or "") for pg in reader.pages)


def split_blocks(text):
    """Список (ISO-дата одобрения, текст строки таблицы). Блок начинается со строки с датой."""
    blocks, cur = [], None
    for line in text.splitlines():
        m = ROW_START.match(line)
        month = MONTHS.get(m.group(1)[:3].lower()) if m else None
        if m and month:
            if cur:
                blocks.append(cur)
            iso = dt.date(int(m.group(3)), month, int(m.group(2))).isoformat()
            cur = [iso, line.strip()]
        elif cur:
            cur[1] += " " + line.strip()
    if cur:
        blocks.append(cur)
    return [(d, re.sub(r"\s+", " ", t)) for d, t in blocks]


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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="radar.db")
    ap.add_argument("--pdf", nargs="+", required=True, help="пути или URL PDF-списков PMDA")
    ap.add_argument("--since", default=(dt.date.today() - dt.timedelta(days=365)).isoformat())
    args = ap.parse_args()

    con = sqlite3.connect(args.db)
    con.execute("""CREATE TABLE IF NOT EXISTS regulatory_events(
      source TEXT, event_type TEXT, event_date TEXT, matched_alias TEXT, molecule TEXT,
      brand_text TEXT, source_file TEXT, loaded_at TEXT)""")
    mols = [(n, json.loads(a)) for n, a in
            con.execute("SELECT canonical_name, aliases FROM molecules")]
    rx, key_to_mol = build_matcher(mols)
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")

    for src in args.pdf:
        blocks = split_blocks(read_pdf_text(src))
        events = match_events(blocks, rx, key_to_mol, args.since)
        con.execute("DELETE FROM regulatory_events WHERE source_file=?", (src,))
        for date, key, mol, text in events:
            con.execute("INSERT INTO regulatory_events VALUES(?,?,?,?,?,?,?,?)",
                        ("PMDA", "approval_or_change_listed", date, key, mol, text, src, now))
        print(f"{src}: строк одобрений {len(blocks)}, "
              f"совпадений с реестром (с {args.since}): {len(events)}")
        for date, key, mol, text in sorted(events, reverse=True)[:15]:
            print(f"  {date}  {mol}  <- {text[:90]}")
    con.commit()


if __name__ == "__main__":
    main()
