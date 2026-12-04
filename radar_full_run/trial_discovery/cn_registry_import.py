"""
Pharma Radar — Этап 1, Китай: импорт исследований из файла, полученного вами законно.

Официального API/выгрузки у китайских реестров (платформа CDE chinadrugtrials.org.cn,
ChiCTR) я не нашёл, а условия использования не проверял. Поэтому скрипт НЕ ходит
на сайты: он читает CSV/XLSX, который у вас уже есть (ручной экспорт в рамках
личного использования, лицензированная база, выгрузка от коллег и т.п.).

Что делает: берёт строки про нужное заболевание, приводит фазу/статус к тем же
значениям, что у ClinicalTrials.gov, кладёт в ту же базу (source = "CN-file:<имя>")
и пересобирает молекулы. Молекулы, найденные только в китайском файле, выводятся
отдельным списком — это то, чего нет в американском реестре.

Связь с уже найденными молекулами идёт по латинским названиям и кодам
разработки (например HRS-5041, SHR3680). Чисто китайские названия без латиницы
остаются отдельными «молекулами» — для их связи нужен словарь названий.

Запуск:
  pip install pandas openpyxl
  python cn_registry_import.py --db radar.db --file cde_export.csv
  # если заголовки нестандартные:
  python cn_registry_import.py --db radar.db --file x.xlsx --map id=登记号 drug=试验药
"""
import argparse
from contextlib import closing
import datetime as dt
import os
import re
import sqlite3

import pandas as pd

from radar_stage1 import SCHEMA, SKIP_NAMES, migrate, rebuild_molecules

FIELDS = {
    "id": ["trial_id", "登记号", "注册号", "Registration number", "registration_number", "reg_no", "id"],
    "title": ["试验题目", "试验名称", "标题", "Public title", "title"],
    "drug": ["药物名称", "试验药", "试验用药", "Intervention", "drug_name", "drug"],
    "indication": ["适应症", "适应证", "Condition", "indications", "indication"],
    "status": ["试验状态", "状态", "Recruiting status", "status"],
    "sponsor": ["申办者", "申办方", "Primary sponsor", "sponsor", "applicant"],
    "phase": ["试验分期", "分期", "Phase", "phase"],
    "date": ["首次公示信息日期", "公示日期", "Date of registration", "first_posted", "date"],
}


def read_table(path):
    if path.lower().endswith((".xlsx", ".xls")):
        return pd.read_excel(path, dtype=str).fillna("")
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return pd.read_csv(path, dtype=str, encoding=enc).fillna("")
        except UnicodeDecodeError:
            continue
    raise ValueError("не удалось прочитать CSV: неизвестная кодировка")


def resolve_columns(df, fields, overrides=None):
    norm = {str(c).strip().lower(): c for c in df.columns}
    cols = {}
    for f, cands in fields.items():
        if overrides and f in overrides:
            cols[f] = overrides[f]
            continue
        for c in cands:
            if c.lower() in norm:
                cols[f] = norm[c.lower()]
                break
    return cols


def norm_phase(txt):
    t = (txt or "").replace("Ⅳ", "IV").replace("Ⅲ", "III").replace("Ⅱ", "II").replace("Ⅰ", "I")
    found = re.findall(r"(?<![A-Za-z])(IV|III|II|I)(?![A-Za-z])", t)
    nums = {"I": 1, "II": 2, "III": 3, "IV": 4}
    ph = [nums[x] for x in found] or [int(x) for x in re.findall(r"(?<!\d)([1-4])(?!\d)", t)]
    return ",".join(f"PHASE{n}" for n in dict.fromkeys(ph))


def norm_status(txt):
    t = txt or ""
    if "尚未招募" in t:
        return "NOT_YET_RECRUITING"
    if "招募中" in t:
        return "RECRUITING"
    if "招募完成" in t:
        return "ACTIVE_NOT_RECRUITING"
    if "终止" in t:
        return "TERMINATED"
    if "暂停" in t:
        return "SUSPENDED"
    if "完成" in t:
        return "COMPLETED"
    return t.strip() or "UNKNOWN"


# Мини-словарь китайских названий -> МНН (пример для РПЖ). Расширяйте вместе с экспертом.
CN_INN = {
    "恩扎卢胺": "enzalutamide", "阿比特龙": "abiraterone", "阿帕他胺": "apalutamide",
    "达罗他胺": "darolutamide", "多西他赛": "docetaxel", "卡巴他赛": "cabazitaxel",
    "奥拉帕利": "olaparib", "尼拉帕利": "niraparib", "卢卡帕利": "rucaparib",
    "他拉唑帕利": "talazoparib", "戈舍瑞林": "goserelin", "亮丙瑞林": "leuprolide",
    "曲普瑞林": "triptorelin", "地加瑞克": "degarelix", "比卡鲁胺": "bicalutamide",
    "氟他胺": "flutamide", "泼尼松": "prednisone", "帕博利珠单抗": "pembrolizumab",
    "瑞维鲁胺": "rezvilutamide",
}


def split_drugs(txt):
    out = []
    for part in re.split(r"[;；、\n,，+＋]|\s/\s", txt or ""):
        part = part.strip()
        if not part or SKIP_NAMES.search(part) or "安慰剂" in part:
            continue
        known = next((v for k, v in CN_INN.items() if k in part), None)
        if known:
            out.append(known)
            continue
        latin = re.findall(r"[A-Za-z][A-Za-z0-9\-]{2,}(?: [A-Za-z0-9\-]+)*", part)
        out.append(max(latin, key=len) if latin else part)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="radar.db")
    ap.add_argument("--file", nargs="+", required=True)
    ap.add_argument("--condition-re", default="前列腺|prostat")
    ap.add_argument("--map", nargs="*", default=[], help="поле=Заголовок, напр. id=登记号")
    args = ap.parse_args(argv)
    overrides = dict(m.split("=", 1) for m in args.map)

    with closing(sqlite3.connect(args.db)) as con, con:
        con.executescript(SCHEMA)
        migrate(con)
        now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        snap = con.execute("SELECT MAX(id) FROM snapshots").fetchone()[0] or 0
        cond = re.compile(args.condition_re, re.I)

        for path in args.file:
            df = read_table(path)
            cols = resolve_columns(df, FIELDS, overrides)
            print(f"{path}: строк {len(df)}; распознанные колонки: {cols}")
            missing = [f for f in ("id", "drug") if f not in cols]
            if missing:
                print(f"  НЕ найдены колонки {missing}. Заголовки файла: {list(df.columns)}\n"
                      f"  Укажите вручную: --map id=<заголовок> drug=<заголовок>")
                raise SystemExit("Проверьте заголовки китайского файла.")
            get = lambda row, f: str(row[cols[f]]).strip() if f in cols else ""
            kept = 0
            for _, row in df.iterrows():
                hay = " ".join(get(row, f) for f in ("indication", "title", "drug"))
                if not cond.search(hay):
                    continue
                sid, drugs = get(row, "id"), split_drugs(get(row, "drug"))
                if not sid or not drugs:
                    continue
                sid = "CN:" + sid.removeprefix("CN:")
                con.execute("DELETE FROM studies WHERE study_id=?", (sid,))
                con.execute("DELETE FROM study_interventions WHERE study_id=?", (sid,))
                date = get(row, "date")
                con.execute(
                    "INSERT INTO studies(study_id,source,source_url,title,status,phases,start_date,"
                    "last_update_post,sponsor,conditions,eligibility,extraction_status,"
                    "first_seen_snapshot,fetched_at,sponsor_class,japan_sites,countries,china_sites) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (sid, "CN-file:" + os.path.basename(path), "", get(row, "title"),
                     norm_status(get(row, "status")), norm_phase(get(row, "phase")), "", date,
                     get(row, "sponsor"), get(row, "indication"), "", "unverified",
                     snap, now, "", None, "China", None))
                for d in drugs:
                    con.execute("INSERT INTO study_interventions VALUES(?,?,?,?)",
                                (sid, "DRUG", d, "[]"))
                kept += 1
            print(f"  загружено исследований по условию «{args.condition_re}»: {kept}")
        rebuild_molecules(con)

        only = con.execute("""
            SELECT m.canonical_name, m.dev_codes, COUNT(DISTINCT s.study_id)
            FROM molecules m JOIN study_molecules sm USING(mol_id) JOIN studies s USING(study_id)
            WHERE m.is_known_drug=0
            GROUP BY m.mol_id HAVING SUM(s.source NOT LIKE 'CN-file%')=0
            ORDER BY 3 DESC LIMIT 25""").fetchall()
        print(f"\nМолекулы, найденные ТОЛЬКО в китайском файле (нет в реестре США): {len(only)}")
        for name, codes, n in only:
            print(f"  {name}  {codes}  исследований: {n}")


if __name__ == "__main__":
    main()
