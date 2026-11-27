"""
Pharma Radar — Этап 1: поиск и мониторинг молекул (MVP).

Что делает:
  1. Загружает новые/обновлённые исследования из ClinicalTrials.gov (API v2)
     за выбранный период, по заданной фазе и состоянию.
  2. Нормализует поля, хранит три даты отдельно:
       - дата события      (start_date)
       - дата публикации   (last_update_post)
       - дата загрузки     (fetched_at / snapshot.taken_at)
  3. Разделяет сущности «Молекула» / «Исследование» / связь между ними,
     дедуплицирует молекулы по синонимам и кодам разработки.
  4. Сохраняет датированный срез и считает изменения относительно прошлого.
  5. Выгружает Excel: Кандидаты, Исследования, Изменения.

Запуск:
  pip install requests pandas openpyxl
  python radar_stage1.py --condition "prostate cancer" --months 12
  (повторный запуск позже -> появится diff со вторым срезом)

Япония (jRCT), Китай (CDE/ChiCTR), регуляторные события (FDA/PMDA/NMPA) —
отдельные коннекторы с тем же форматом dict, см. parse_ctgov_study().
"""
import argparse
import datetime as dt
import hashlib
import json
import re
import sqlite3
from collections import Counter, defaultdict

import pandas as pd
import requests

API = "https://clinicaltrials.gov/api/v2/studies"
DB_PATH = "radar.db"
DEFAULT_PHASES = ["PHASE1", "PHASE2"]
DRUG_TYPES = {"DRUG", "BIOLOGICAL", "GENETIC", "COMBINATION_PRODUCT"}

# Известные/зарегистрированные препараты и компараторы: помечаем, а не выбрасываем.
# Список расширяйте вместе с экспертом (пример для РПЖ).
KNOWN_DRUGS = {
    "abiraterone", "abiraterone acetate", "enzalutamide", "apalutamide",
    "darolutamide", "docetaxel", "cabazitaxel", "leuprolide", "goserelin",
    "degarelix", "relugolix", "triptorelin", "bicalutamide", "olaparib",
    "niraparib", "rucaparib", "talazoparib", "prednisone", "prednisolone",
    "radium-223", "radium ra 223 dichloride", "lutetium lu 177 vipivotide tetraxetan",
    "pembrolizumab", "androgen deprivation therapy", "adt",
    "nivolumab", "ipilimumab", "atezolizumab", "cemiplimab", "carboplatin", "cisplatin",
    "fludarabine", "cyclophosphamide", "dexamethasone", "hydrocortisone",
    "fludrocortisone acetate", "metformin", "tamoxifen", "fulvestrant", "letrozole",
    "femara", "trastuzumab", "bevacizumab", "palbociclib", "abemaciclib", "capivasertib",
    "xofigo", "provenge", "akeega", "posluma", "lynparza", "keytruda", "xtandi",
    "zytiga", "erleada", "nubeqa", "depo-testosterone", "177lu-psma-617",
    "68ga-psma-11", "18f-dcfpyl",
}
SKIP_NAMES = re.compile(r"placebo|standard of care|best supportive|observation|sham", re.I)
# Режимы, классы и комбинации — не молекулы. Через них склеивались разные препараты.
GENERIC_RE = re.compile(
    r"\+|/|, |\band\b|\bwith\b|\bplus\b|regimen|chemotherapy|therapy|treatment|"
    r"inhibitor|antagonist|agonist|blockade|lymphodeplet|combination|\bstandard\b|"
    r"\barsi\b|\bcohort\b|\barm\b|analog|rescue|medication|^adc$|releasing hormone", re.I)


def is_generic(name):
    return bool(GENERIC_RE.search(name))


CODE_RE = re.compile(r"^[a-z]{1,6}[- ]?\d{2,7}[a-z]?$", re.I)  # MK-5684, JNJ-78278343, AZD5305


# --------------------------------------------------------------------------- #
# 1. Получение данных
# --------------------------------------------------------------------------- #
def fetch_ctgov(condition, since, phases, page_size=100, max_pages=50):
    """Тянет исследования, обновлённые с даты `since` (YYYY-MM-DD)."""
    phase_expr = " OR ".join(f"AREA[Phase]{p}" for p in phases)
    params = {
        "query.cond": condition,
        "filter.advanced": f"AREA[LastUpdatePostDate]RANGE[{since},MAX] AND ({phase_expr})",
        "pageSize": page_size,
        "format": "json",
    }
    for _ in range(max_pages):
        r = requests.get(API, params=params, timeout=60)
        r.raise_for_status()
        data = r.json()
        yield from data.get("studies", [])
        token = data.get("nextPageToken")
        if not token:
            break
        params["pageToken"] = token


# --------------------------------------------------------------------------- #
# 2. Нормализация (единый формат для любого источника)
# --------------------------------------------------------------------------- #
def _date(struct):
    return (struct or {}).get("date")


def parse_ctgov_study(raw):
    p = raw.get("protocolSection", {})
    ident = p.get("identificationModule", {})
    status = p.get("statusModule", {})
    design = p.get("designModule", {})
    nct = ident.get("nctId")
    locs = p.get("contactsLocationsModule", {}).get("locations", []) or []
    countries = sorted({l.get("country") for l in locs if l.get("country")})
    interventions = []
    for iv in p.get("armsInterventionsModule", {}).get("interventions", []) or []:
        if iv.get("type") in DRUG_TYPES and not SKIP_NAMES.search(iv.get("name", "")):
            interventions.append({
                "type": iv["type"],
                "name": iv.get("name", ""),
                "other_names": iv.get("otherNames", []) or [],
            })
    return {
        "source": "ClinicalTrials.gov",
        "study_id": nct,
        "source_url": f"https://clinicaltrials.gov/study/{nct}",
        "title": ident.get("briefTitle"),
        "status": status.get("overallStatus"),
        "phases": ",".join(design.get("phases", []) or []),
        "country_scope": "US-registry",
        "start_date": _date(status.get("startDateStruct")),              # дата события
        "last_update_post": _date(status.get("lastUpdatePostDateStruct")),  # дата публикации
        "sponsor": p.get("sponsorCollaboratorsModule", {}).get("leadSponsor", {}).get("name"),
        "sponsor_class": p.get("sponsorCollaboratorsModule", {}).get("leadSponsor", {}).get("class"),
        "conditions": "; ".join(p.get("conditionsModule", {}).get("conditions", []) or []),
        "eligibility": p.get("eligibilityModule", {}).get("eligibilityCriteria"),
        "interventions": interventions,
        "japan_sites": sum(1 for l in locs if l.get("country") == "Japan"),
        "china_sites": sum(1 for l in locs if l.get("country") == "China"),
        "countries": "; ".join(countries),
        "extraction_status": "unverified",  # LLM/эксперт подтверждают позже
    }


def clean_display(name):
    """Название для показа: без дозировок и лекарственной формы."""
    n = re.sub(r"\b\d+(\.\d+)?\s*(mg|mcg|µg|g|ml|iu)(/\S+)?\b", "", name, flags=re.I)
    n = re.sub(r"\b(tablets?|capsules?|injection|oral|twice daily|once daily|daily|bid|qd)\b",
               "", n, flags=re.I)
    return re.sub(r"\s+", " ", n).strip(" ,;.") or name.strip()


def alias_key(name):
    """Ключ сравнения: нижний регистр, без дозировок, коды без дефисов/пробелов."""
    s = name.lower().strip()
    s = re.sub(r"\b\d+(\.\d+)?\s*(mg|mcg|µg|g|ml|iu|mbq|mci)(/\S+)?\b", "", s)
    s = re.sub(r"\b(tablets?|capsules?|injection|oral|twice daily|once daily|daily|bid|qd)\b", "", s)
    s = re.sub(r"\b(acetate|hydrochloride|hcl|phosphate|sulfate|mesylate|tosylate|"
               r"maleate|succinate|citrate|tartrate|sodium)\b", "", s)
    s = re.sub(r"[®™]", "", s)
    s = re.sub(r"\s+", " ", s).strip(" ,;.")
    if CODE_RE.match(s):
        s = re.sub(r"[- ]", "", s)
    return s


# --------------------------------------------------------------------------- #
# 3. Дедупликация молекул (union-find по синонимам)
# --------------------------------------------------------------------------- #
class UnionFind:
    def __init__(self):
        self.parent = {}

    def find(self, x):
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a, b):
        self.parent[self.find(a)] = self.find(b)


def build_molecules(interventions, extra_links=()):
    """interventions: список (study_id, name, other_names).
    extra_links: накопленные пары синонимов из прошлых срезов.
    Защита от цепочек: два самостоятельных названия (не коды, основное имя
    минимум в 2 исследованиях) не склеиваются; код <-> МНН склеивать можно."""
    display = defaultdict(Counter)
    primary_cnt, links, seen = Counter(), Counter(), set()
    all_keys = set()
    for sid, name, others in interventions:
        if not name or is_generic(name):
            continue
        names = [n for n in [name] + list(others)
                 if n and not is_generic(n) and alias_key(n)]
        if not names:
            continue
        keys = [alias_key(n) for n in names]
        for i, (n, k) in enumerate(zip(names, keys)):
            display[k][clean_display(n)] += 2 if i == 0 else 1  # основное имя весит больше
            all_keys.add(k)
        if (sid, keys[0]) not in seen:
            seen.add((sid, keys[0]))
            primary_cnt[keys[0]] += 1
        for k in keys[1:]:
            links[(keys[0], k)] += 1
    for a_, b_ in extra_links:
        if a_ and b_ and not is_generic(a_) and not is_generic(b_):
            links[(a_, b_)] += 0
            all_keys.update((a_, b_))
    for k in all_keys:
        if not display[k]:
            display[k][k] = 0

    parent = {k: k for k in all_keys}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    strong = {k: ({k} if (not CODE_RE.match(k) and primary_cnt[k] >= 2) else set())
              for k in all_keys}
    for (x, y), _ in sorted(links.items(), key=lambda kv: (-kv[1], kv[0])):
        rx, ry = find(x), find(y)
        if rx == ry or (strong[rx] and strong[ry]):
            continue
        parent[rx] = ry
        strong[ry] |= strong[rx]

    clusters = defaultdict(set)
    for k in all_keys:
        clusters[find(k)].add(k)
    molecules = {}
    for members in clusters.values():
        # каноническое имя: сначала не-код (МНН), затем самый частый вариант
        def rank(k):
            shown, cnt = display[k].most_common(1)[0]
            return (bool(CODE_RE.match(k)), -cnt, len(shown))
        best = min(members, key=rank)
        mol_id = "MOL-" + hashlib.sha1(min(members).encode()).hexdigest()[:8]
        molecules[mol_id] = {
            "canonical_name": display[best].most_common(1)[0][0],
            "aliases": sorted(members),
            "dev_codes": sorted(k for k in members if CODE_RE.match(k)),
            "is_known_drug": int(any(k in KNOWN_DRUGS for k in members)),
        }
    return molecules


# --------------------------------------------------------------------------- #
# 4. Хранилище и срезы (SQLite для MVP; схема переносится в PostgreSQL)
# --------------------------------------------------------------------------- #
SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots(
  id INTEGER PRIMARY KEY AUTOINCREMENT, taken_at TEXT, period_from TEXT,
  condition TEXT, phases TEXT);
CREATE TABLE IF NOT EXISTS studies(
  study_id TEXT PRIMARY KEY, source TEXT, source_url TEXT, title TEXT, status TEXT,
  phases TEXT, start_date TEXT, last_update_post TEXT, sponsor TEXT,
  conditions TEXT, eligibility TEXT, extraction_status TEXT,
  first_seen_snapshot INTEGER, fetched_at TEXT, sponsor_class TEXT);
CREATE TABLE IF NOT EXISTS study_interventions(
  study_id TEXT, type TEXT, name TEXT, other_names TEXT);
CREATE TABLE IF NOT EXISTS snapshot_studies(
  snapshot_id INTEGER, study_id TEXT, status TEXT, phases TEXT, last_update_post TEXT);
CREATE TABLE IF NOT EXISTS molecules(
  mol_id TEXT PRIMARY KEY, canonical_name TEXT, aliases TEXT, dev_codes TEXT,
  is_known_drug INTEGER, review_status TEXT DEFAULT 'не проверено');
CREATE TABLE IF NOT EXISTS study_molecules(study_id TEXT, mol_id TEXT);
CREATE TABLE IF NOT EXISTS fda_check(name_key TEXT PRIMARY KEY, approved INTEGER, checked_at TEXT);
CREATE TABLE IF NOT EXISTS regulatory_events(
  source TEXT, event_type TEXT, event_date TEXT, matched_alias TEXT, molecule TEXT,
  brand_text TEXT, source_file TEXT, loaded_at TEXT);
CREATE TABLE IF NOT EXISTS alias_links(a TEXT, b TEXT, PRIMARY KEY(a,b));
"""


def migrate(con):
    """Добавляет новые колонки в базу, созданную старой версией скрипта."""
    cols = {r[1] for r in con.execute("PRAGMA table_info(studies)")}
    for name, typ in (("japan_sites", "INTEGER"), ("countries", "TEXT"),
                      ("china_sites", "INTEGER")):
        if name not in cols:
            con.execute(f"ALTER TABLE studies ADD COLUMN {name} {typ}")
    con.commit()


def save_snapshot(con, studies, args, since):
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    cur = con.execute(
        "INSERT INTO snapshots(taken_at,period_from,condition,phases) VALUES(?,?,?,?)",
        (now, since, args.condition, ",".join(args.phases)))
    snap = cur.lastrowid
    for s in studies:
        old = con.execute("SELECT first_seen_snapshot FROM studies WHERE study_id=?",
                          (s["study_id"],)).fetchone()
        first = old[0] if old else snap
        con.execute("DELETE FROM studies WHERE study_id=?", (s["study_id"],))
        con.execute("DELETE FROM study_interventions WHERE study_id=?", (s["study_id"],))
        con.execute(
            "INSERT INTO studies(study_id,source,source_url,title,status,phases,start_date,"
            "last_update_post,sponsor,conditions,eligibility,extraction_status,"
            "first_seen_snapshot,fetched_at,sponsor_class,japan_sites,countries,china_sites) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (s["study_id"], s["source"], s["source_url"], s["title"], s["status"],
             s["phases"], s["start_date"], s["last_update_post"], s["sponsor"],
             s["conditions"], s["eligibility"], s["extraction_status"], first, now,
             s["sponsor_class"], s["japan_sites"], s["countries"], s["china_sites"]))
        for iv in s["interventions"]:
            con.execute("INSERT INTO study_interventions VALUES(?,?,?,?)",
                        (s["study_id"], iv["type"], iv["name"], json.dumps(iv["other_names"])))
        con.execute("INSERT INTO snapshot_studies VALUES(?,?,?,?,?)",
                    (snap, s["study_id"], s["status"], s["phases"], s["last_update_post"]))
    con.commit()
    return snap


def rebuild_molecules(con):
    rows = con.execute("SELECT study_id,name,other_names FROM study_interventions").fetchall()
    # связи синонимов накапливаются: обновлённая запись не стирает прошлые алиасы
    for _, n, o in rows:
        if not n or is_generic(n):
            continue
        keys = [alias_key(x) for x in [n] + json.loads(o)
                if x and not is_generic(x) and alias_key(x)]
        for k in keys[1:]:
            con.execute("INSERT OR IGNORE INTO alias_links VALUES(?,?)", (keys[0], k))
    links = con.execute("SELECT a,b FROM alias_links").fetchall()
    mols = build_molecules([(sid, n, json.loads(o)) for sid, n, o in rows], links)
    review = dict(con.execute("SELECT mol_id,review_status FROM molecules").fetchall())
    con.execute("DELETE FROM molecules")
    con.execute("DELETE FROM study_molecules")
    alias_to_mol = {a: m for m, d in mols.items() for a in d["aliases"]}
    for mid, d in mols.items():
        con.execute("INSERT INTO molecules VALUES(?,?,?,?,?,?)",
                    (mid, d["canonical_name"], json.dumps(d["aliases"]),
                     json.dumps(d["dev_codes"]), d["is_known_drug"],
                     review.get(mid, "проверить: большой кластер" if len(d["aliases"]) > 15
                                 else "не проверено")))
    for sid, name, _ in rows:
        mid = alias_to_mol.get(alias_key(name))
        if mid:
            con.execute("INSERT INTO study_molecules SELECT ?,? WHERE NOT EXISTS "
                        "(SELECT 1 FROM study_molecules WHERE study_id=? AND mol_id=?)",
                        (sid, mid, sid, mid))
    con.commit()


FDA_API = "https://api.fda.gov/drug/drugsfda.json"


def fda_lookup(name):
    """1 — есть в Drugs@FDA (зарегистрирован в США), 0 — нет, None — не удалось проверить."""
    for field in ("openfda.generic_name", "openfda.brand_name"):
        try:
            r = requests.get(FDA_API, params={"search": f'{field}:"{name}"', "limit": 1},
                             timeout=30)
        except requests.RequestException:
            return None
        if r.status_code == 404:      # openFDA отвечает 404, если совпадений нет
            continue
        if r.status_code == 429:      # лимит запросов
            return None
        if r.ok and r.json().get("results"):
            return 1
    return 0


def enrich_fda(con, limit=600, pause=0.3):
    """Помечает молекулы, чьё название есть в Drugs@FDA. Результаты кэшируются."""
    import time
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    done = {k for (k,) in con.execute("SELECT name_key FROM fda_check")}
    todo = []
    for aliases, known in con.execute("SELECT aliases,is_known_drug FROM molecules"):
        if known:
            continue
        names = [a for a in json.loads(aliases)
                 if not CODE_RE.match(a) and not re.search(r"\d", a) and len(a) > 4]
        todo += [a for a in names[:3] if a not in done]
    n = 0
    for name in dict.fromkeys(todo):
        if n >= limit:
            print(f"FDA: достигнут лимит {limit} запросов, остальное при следующем запуске")
            break
        res = fda_lookup(name)
        n += 1
        if res is None:
            print("FDA: лимит или сеть недоступны, проверка остановлена (результаты сохранены)")
            break
        con.execute("INSERT OR REPLACE INTO fda_check VALUES(?,?,?)", (name, res, now))
        time.sleep(pause)
    con.commit()
    print(f"FDA: проверено новых названий: {n}")


def diff_snapshots(con, snap):
    """Изменения относительно предыдущего среза."""
    prev = con.execute("SELECT MAX(id) FROM snapshots WHERE id<?", (snap,)).fetchone()[0]
    cur_rows = {r[0]: r for r in con.execute(
        "SELECT study_id,status,phases,last_update_post FROM snapshot_studies "
        "WHERE snapshot_id=?", (snap,))}
    if prev is None:
        return [dict(event="new_study", study_id=k, old="", new=v[1]) for k, v in cur_rows.items()]
    prev_rows = {r[0]: r for r in con.execute(
        "SELECT study_id,status,phases,last_update_post FROM snapshot_studies "
        "WHERE snapshot_id=?", (prev,))}
    events = []
    for sid, r in cur_rows.items():
        o = prev_rows.get(sid)
        if o is None:
            events.append(dict(event="new_study", study_id=sid, old="", new=r[1]))
        else:
            if o[1] != r[1]:
                events.append(dict(event="status_change", study_id=sid, old=o[1], new=r[1]))
            if o[2] != r[2]:
                events.append(dict(event="phase_change", study_id=sid, old=o[2], new=r[2]))
    return events


# --------------------------------------------------------------------------- #
# 5. Выгрузка
# --------------------------------------------------------------------------- #
def export_excel(con, events, path):
    cand = pd.read_sql_query("""
        SELECT m.mol_id, m.canonical_name AS molecule, m.dev_codes, m.aliases,
               m.is_known_drug, m.review_status,
               COUNT(DISTINCT sm.study_id) AS n_studies,
               GROUP_CONCAT(DISTINCT s.sponsor) AS sponsors,
               GROUP_CONCAT(DISTINCT s.sponsor_class) AS sponsor_classes,
               GROUP_CONCAT(DISTINCT s.phases) AS phases,
               GROUP_CONCAT(DISTINCT s.status) AS statuses,
               SUM(s.sponsor_class='INDUSTRY') AS n_industry,
               SUM(COALESCE(s.japan_sites,0) > 0) AS n_japan_studies,
               SUM(COALESCE(s.china_sites,0) > 0) AS n_china_studies,
               SUM(s.source LIKE 'CN-file%') AS n_cn_file_studies,
               SUM(s.status IN ('RECRUITING','NOT_YET_RECRUITING',
                   'ACTIVE_NOT_RECRUITING','ENROLLING_BY_INVITATION')) AS n_active,
               MAX(s.last_update_post) AS last_update
        FROM molecules m
        JOIN study_molecules sm USING(mol_id) JOIN studies s USING(study_id)
        GROUP BY m.mol_id ORDER BY m.is_known_drug, n_studies DESC""", con)
    for col in ("phases", "statuses", "sponsor_classes"):
        cand[col] = cand[col].map(
            lambda x: ", ".join(sorted(set(str(x).split(",")) - {"None", "nan"})) if x else "")
    fda = dict(con.execute("SELECT name_key, approved FROM fda_check").fetchall())
    cand["fda_approved"] = cand.aliases.map(
        lambda a: int(any(fda.get(k) == 1 for k in json.loads(a))))
    cand["is_known_drug"] = (cand.is_known_drug | cand.fda_approved).astype(int)
    ev = pd.read_sql_query(
        "SELECT source,event_date,molecule,matched_alias,brand_text,source_file,loaded_at "
        "FROM regulatory_events ORDER BY event_date DESC", con)
    ev_jp, ev_cn = ev[ev.source == "PMDA"], ev[ev.source == "NMPA"]

    def latest(evs):
        def f(a):
            m = evs[evs.matched_alias.isin(set(json.loads(a)))]
            return m.event_date.max() if len(m) else ""
        return f
    cand["jp_approval_date"] = cand.aliases.map(latest(ev_jp))
    cand["cn_approval_date"] = cand.aliases.map(latest(ev_cn))
    cand["cn_only"] = ((cand.n_cn_file_studies > 0) &
                       (cand.n_cn_file_studies == cand.n_studies)).astype(int)
    cand["has_dev_code"] = cand.dev_codes.map(lambda d: int(len(json.loads(d)) > 0))
    cand["phase3_in_data"] = cand.phases.str.contains("PHASE3").astype(int)
    short = cand[(cand.is_known_drug == 0) & (cand.n_industry > 0) & (cand.n_active > 0)]
    short = short.sort_values(["has_dev_code", "n_industry", "n_studies"], ascending=False)
    studies = pd.read_sql_query(
        "SELECT study_id,source,title,status,phases,start_date,last_update_post,sponsor,"
        "conditions,sponsor_class,japan_sites,china_sites,countries,source_url,extraction_status,first_seen_snapshot,fetched_at "
        "FROM studies ORDER BY last_update_post DESC", con)
    with pd.ExcelWriter(path) as xw:
        short.to_excel(xw, sheet_name="Шорт-лист", index=False)
        cand.to_excel(xw, sheet_name="Кандидаты", index=False)
        ev_jp.to_excel(xw, sheet_name="Япония PMDA", index=False)
        ev_cn.to_excel(xw, sheet_name="Китай NMPA", index=False)
        studies.to_excel(xw, sheet_name="Исследования", index=False)
        pd.DataFrame(events).to_excel(xw, sheet_name="Изменения", index=False)
    return len(cand), len(studies)


def main(fetcher=fetch_ctgov):
    ap = argparse.ArgumentParser()
    ap.add_argument("--condition", default="prostate cancer")
    ap.add_argument("--months", type=int, default=12)
    ap.add_argument("--phases", nargs="+", default=DEFAULT_PHASES)
    ap.add_argument("--db", default=DB_PATH)
    ap.add_argument("--out", default="radar_snapshot.xlsx")
    ap.add_argument("--japan-only", action="store_true",
                    help="оставить только исследования с центрами в Японии")
    ap.add_argument("--no-fda", action="store_true", help="не проверять названия по Drugs@FDA")
    args = ap.parse_args()

    since = (dt.date.today() - dt.timedelta(days=30 * args.months)).isoformat()
    studies = [parse_ctgov_study(r) for r in fetcher(args.condition, since, args.phases)]
    studies = [s for s in studies if s["study_id"] and s["interventions"]]
    if args.japan_only:
        studies = [s for s in studies if s["japan_sites"] > 0]

    con = sqlite3.connect(args.db)
    con.executescript(SCHEMA)
    migrate(con)
    snap = save_snapshot(con, studies, args, since)
    rebuild_molecules(con)
    if not args.no_fda:
        enrich_fda(con)
    events = diff_snapshots(con, snap)
    n_c, n_s = export_excel(con, events, args.out)
    print(f"Срез #{snap}: исследований {n_s}, молекул-кандидатов {n_c}, изменений {len(events)}")
    print(f"Файл: {args.out}")


if __name__ == "__main__":
    main()
