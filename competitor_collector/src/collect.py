#!/usr/bin/env python3
"""Read-only collector for Russian prostate-cancer competitor data."""

import argparse
import csv
import html
import hashlib
import io
import json
import os
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.etree import ElementTree as ET

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None


SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_DIR = SCRIPT_DIR.parent
DEFAULT_CONFIG = PROJECT_DIR / "config" / "rpj.json"
DEFAULT_OUTPUT = PROJECT_DIR / "output"
USER_AGENT = "PharmaRadarCompetitorCollector/0.1 (read-only public registry collector)"
EIS_CA_FILE = PROJECT_DIR / "certs" / "russian_trusted_root_ca.pem"
EIS_CA_SHA256 = "d26d2d0231b7c39f92cc738512ba54103519e4405d68b5bd703e9788ca8ecf31"
MYMEMORY_API_URL = "https://api.mymemory.translated.net/get"
GRLS_CACHE_DIR = PROJECT_DIR / "cache" / "grls"
TRANSLATION_VERSION = "MyMemory API translation-only v2"
OLLAMA_DEFAULT_MODEL = "medgemma:4b-it-q4_K_M"


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def fetch_bytes(url, accept="*/*", timeout=90, show_progress=False):
    hostname = (urllib.parse.urlsplit(url).hostname or "").lower()
    is_eis = hostname == "zakupki.gov.ru" or hostname.endswith(".zakupki.gov.ru")
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": accept,
            "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7" if is_eis else "ru,en;q=0.8",
        },
    )
    try:
        context = None
        if is_eis:
            if not EIS_CA_FILE.is_file():
                raise RuntimeError("Не найден корневой сертификат Минцифры: {}".format(EIS_CA_FILE))
            ca_der = ssl.PEM_cert_to_DER_cert(EIS_CA_FILE.read_text(encoding="ascii"))
            actual_fingerprint = hashlib.sha256(ca_der).hexdigest()
            if actual_fingerprint != EIS_CA_SHA256:
                raise RuntimeError("Не совпал SHA-256 корневого сертификата Минцифры; запрос к ЕИС остановлен.")
            context = ssl.create_default_context()
            context.load_verify_locations(cafile=str(EIS_CA_FILE))
        with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
            if not show_progress:
                return response.read(), response.geturl(), response.headers.get("Content-Type", "")
            try:
                expected_size = int(response.headers.get("Content-Length", "0"))
            except ValueError:
                expected_size = 0
            chunks = []
            downloaded = 0
            chunk_number = 0
            bar_width = 24
            while True:
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                chunks.append(chunk)
                downloaded += len(chunk)
                chunk_number += 1
                downloaded_mb = downloaded / 1024 / 1024
                if expected_size:
                    expected_mb = expected_size / 1024 / 1024
                    percent = min(100, downloaded * 100 / expected_size)
                    filled = round(bar_width * percent / 100)
                    bar = "#" * filled + "-" * (bar_width - filled)
                    print("\rГРЛС: [{}] {:.0f}% ({:.1f} / {:.1f} МБ)".format(bar, percent, downloaded_mb, expected_mb), end="", flush=True)
                else:
                    segment = 5
                    start = chunk_number % (bar_width - segment + 1)
                    bar = "." * start + "#" * segment + "." * (bar_width - start - segment)
                    print("\rГРЛС: [{}] загружено {:.1f} МБ".format(bar, downloaded_mb), end="", flush=True)
            if downloaded:
                print(flush=True)
            return b"".join(chunks), response.geturl(), response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as error:
        if is_eis and error.code == 403:
            raise RuntimeError("ЕИС вернула HTTP 403. TLS проверен; сайт отклонил запрос. Повторите позже или откройте ссылку вручную в браузере.") from error
        raise RuntimeError("HTTP {} при запросе {}".format(error.code, url)) from error
    except urllib.error.URLError as error:
        reason = getattr(error, "reason", error)
        if isinstance(reason, ssl.SSLCertVerificationError):
            raise RuntimeError("Ошибка проверки TLS-сертификата для {}: {}. Проверьте системную дату и настройки VPN/прокси.".format(hostname, reason)) from error
        raise


def fetch_text(url, accept="text/html"):
    content, final_url, _ = fetch_bytes(url, accept)
    return content.decode("utf-8", errors="replace"), final_url


def normalize(value):
    value = str(value or "").lower().replace("ё", "е")
    return " ".join(re.findall(r"[\w]+", value, flags=re.UNICODE))


def translate_texts_with_mymemory(texts):
    """Translate names one by one through MyMemory; stop cleanly on quota/network errors."""
    texts = list(dict.fromkeys(text.strip() for text in texts if text and text.strip()))
    translated = {}
    attempted = set()
    stop_reason = ""
    contact_email = os.environ.get("MYMEMORY_EMAIL", "").strip()
    for index, text in enumerate(texts, start=1):
        if len(text.encode("utf-8")) > 500:
            print("MyMemory: пропущено название длиннее лимита 500 байт.", flush=True)
            continue
        params = {"q": text, "langpair": "en|ru", "mt": "1"}
        if contact_email:
            params["de"] = contact_email
        request = urllib.request.Request(
            MYMEMORY_API_URL + "?" + urllib.parse.urlencode(params),
            headers={"Accept": "application/json", "User-Agent": USER_AGENT},
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                result = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            attempted.add(text)
            body = error.read().decode("utf-8", errors="replace").strip()
            stop_reason = "HTTP {}{}".format(error.code, ": " + body[:500] if body else "")
            print("MyMemory: перевод остановлен после {} из {} названий: {}".format(index - 1, len(texts), stop_reason), flush=True)
            break
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
            stop_reason = str(error)
            print("MyMemory: перевод остановлен после {} из {} названий: {}".format(index - 1, len(texts), error), flush=True)
            break
        attempted.add(text)
        if result.get("responseStatus") != 200:
            stop_reason = str(result.get("responseDetails", "ошибка API"))
            print("MyMemory: перевод остановлен после {} из {} названий: {}".format(
                index, len(texts), stop_reason), flush=True)
            break
        value = result.get("responseData", {}).get("translatedText", "")
        if value:
            translated[text] = html.unescape(str(value)).strip()
        if index % 25 == 0 or index == len(texts):
            print("MyMemory: обработано {} из {} названий".format(index, len(texts)), flush=True)
    return translated, attempted, stop_reason


def translate_texts_with_ollama(texts, model):
    """Translate candidate names one by one through a locally running Ollama server."""
    texts = list(dict.fromkeys(text.strip() for text in texts if text and text.strip()))
    translated = {}
    attempted = set()
    stop_reason = ""
    base_url = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
    for index, text in enumerate(texts, start=1):
        prompt = (
            "Переведи на русский название лекарственного вещества или препарата для поискового запроса. "
            "МНН передавай русской транслитерацией, если это принято в русском языке. "
            "Торговые названия, коды, числа и химические обозначения сохраняй. "
            "Не объясняй и не определяй показания. Верни только русскую поисковую форму.\nНазвание: " + text
        )
        payload = json.dumps({
            "model": model,
            "prompt": prompt,
            "stream": False,
            "options": {"temperature": 0, "num_predict": 80, "num_ctx": 1024},
        }).encode("utf-8")
        request = urllib.request.Request(
            base_url + "/api/generate", data=payload,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                result = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as error:
            stop_reason = str(error)
            print("Ollama: перевод остановлен после {} из {} названий: {}".format(index - 1, len(texts), error), flush=True)
            break
        attempted.add(text)
        value = html.unescape(str(result.get("response", ""))).strip()
        if value:
            translated[text] = value
        if index % 10 == 0 or index == len(texts):
            print("Ollama ({}): обработано {} из {} названий".format(model, index, len(texts)), flush=True)
    return translated, attempted, stop_reason


def parse_json_list(value):
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        parsed = []
    return [str(item).strip() for item in parsed if str(item).strip()] if isinstance(parsed, list) else []


def candidate_map_path(output_dir):
    return PROJECT_DIR / "config" / "candidate_names_en_ru.csv"


def is_development_code(value):
    value = str(value or "").strip()
    return bool(re.fullmatch(r"(?:[A-Z]{1,12}\d[A-Z0-9-]*|[A-Z0-9]{2,}(?:-[A-Z0-9]{2,})+)", value, re.I))


def load_stage1_candidates(xlsx_path, map_path, max_candidates=None, skip_translation=False,
                           translation_provider="mymemory", ollama_model=OLLAMA_DEFAULT_MODEL):
    records = parse_xlsx_records(xlsx_path.read_bytes())
    candidates = {}
    for row in records:
        mol_id = row.get("mol_id", "").strip()
        name = row.get("molecule", "").strip()
        if not mol_id or not name:
            continue
        aliases = parse_json_list(row.get("aliases", ""))
        dev_codes = parse_json_list(row.get("dev_codes", ""))
        candidates[mol_id] = {"mol_id": mol_id, "name": name, "aliases": aliases, "dev_codes": dev_codes}
    if not candidates:
        raise RuntimeError("На листе Кандидаты не найдены строки с mol_id и molecule.")
    if max_candidates:
        candidates = dict(list(candidates.items())[:max_candidates])

    map_path.parent.mkdir(parents=True, exist_ok=True)
    saved = {}
    legacy_map = map_path.with_name("candidate_search_terms.csv")
    saved_path = map_path if map_path.is_file() else (legacy_map if map_path.name == "candidate_names_en_ru.csv" and legacy_map.is_file() else None)
    if saved_path:
        with saved_path.open(encoding="utf-8-sig", newline="") as file:
            saved = {row.get("mol_id", ""): row for row in csv.DictReader(file) if row.get("mol_id")}

    def source_aliases(candidate):
        return list(dict.fromkeys(candidate["aliases"] + candidate["dev_codes"]))

    cached_translations = {}
    for previous in saved.values():
        try:
            pairs = json.loads(previous.get("translationPairs", "[]"))
        except (TypeError, ValueError):
            pairs = []
        for pair in (pairs if isinstance(pairs, list) else []):
            if isinstance(pair, dict) and pair.get("source") and pair.get("translation"):
                if re.search(r"[а-яё]", str(pair["translation"]), re.I):
                    cached_translations[str(pair["source"]).strip()] = str(pair["translation"]).strip()

    source_names = {
        mol_id: list(dict.fromkeys(value.strip() for value in [candidate["name"]] + candidate["aliases"]
                                   if value and not is_development_code(value)))
        for mol_id, candidate in candidates.items()
    }
    names_to_translate = [
        value for values in source_names.values() for value in values
        if re.search(r"[a-z]", value, re.I) and not re.search(r"[а-яё]", value, re.I)
        and value not in cached_translations
    ]
    if skip_translation:
        new_translations, attempted_names = {}, set()
        api_stop_reason = "перевод отключён параметром --no-translation"
        translation_version = TRANSLATION_VERSION
    elif translation_provider == "ollama":
        new_translations, attempted_names, api_stop_reason = translate_texts_with_ollama(names_to_translate, ollama_model)
        translation_version = "Ollama local ({})".format(ollama_model)
    else:
        new_translations, attempted_names, api_stop_reason = translate_texts_with_mymemory(names_to_translate)
        translation_version = TRANSLATION_VERSION
    translated = dict(cached_translations)
    translated.update(new_translations)

    rows = []
    medicines = []
    for mol_id, candidate in candidates.items():
        previous = saved.get(mol_id, {})
        aliases = source_aliases(candidate)
        terms = []
        translation_pairs = []
        untranslated_names = []
        not_attempted_names = []
        translation_required = 0
        api_translation_count = 0
        already_russian_count = 0
        for value in source_names[mol_id]:
            if re.search(r"[а-яё]", value, re.I):
                terms.append(value)
                translation_pairs.append({"source": value, "translation": value, "kind": "already_russian"})
                already_russian_count += 1
            elif re.search(r"[a-z]", value, re.I):
                translation_required += 1
                api_translation = str(translated.get(value, "")).strip()
                if api_translation and re.search(r"[а-яё]", api_translation, re.I):
                    terms.append(api_translation)
                    translation_pairs.append({"source": value, "translation": api_translation, "kind": "translation"})
                    api_translation_count += 1
                else:
                    if value in attempted_names:
                        untranslated_names.append(value)
                    else:
                        not_attempted_names.append(value)
        terms = list(dict.fromkeys(terms))
        translation_failed = len(untranslated_names)
        translation_not_attempted = len(not_attempted_names)
        if translation_required == 0:
            translation_status = "не требовался"
        elif api_stop_reason.startswith("перевод отключён"):
            translation_status = "перевод отключён"
        elif translation_not_attempted:
            translation_status = "не завершён: лимит или ошибка источника перевода"
        elif translation_failed == 0:
            translation_status = "успешно"
        elif api_translation_count:
            translation_status = "частично"
        else:
            translation_status = "не удалось"
        rows.append({
            "mol_id": mol_id,
            "candidateName": candidate["name"],
            "sourceAliases": " | ".join(aliases),
            "sourceNames": " | ".join(source_names[mol_id]),
            "ruSearchNames": " | ".join(terms),
            "translationPairs": json.dumps(translation_pairs, ensure_ascii=False),
            "untranslatedNames": " | ".join(untranslated_names),
            "notAttemptedNames": " | ".join(not_attempted_names),
            "apiStopReason": api_stop_reason,
            "translationRequired": translation_required,
            "translationSucceeded": api_translation_count,
            "translationFailed": translation_failed,
            "translationNotAttempted": translation_not_attempted,
            "alreadyRussian": already_russian_count,
            "translationStatus": translation_status,
            "generation": translation_version if translation_failed == 0 and translation_not_attempted == 0 else translation_version + " (translation incomplete)",
        })
        medicines.append({
            "inn": terms[0] if terms else "",
            "aliases": terms[1:], "cohorts": [], "candidateId": mol_id,
            "candidateName": candidate["name"], "sourceAliases": aliases,
        })
    with map_path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=CANDIDATE_MAP_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    return medicines, rows


def candidate_translation_report(candidate_map_rows):
    return [{
        "mol_id": row["mol_id"],
        "candidateName": row["candidateName"],
        "sourceNames": row["sourceNames"],
        "translationRequired": row["translationRequired"],
        "translationSucceeded": row["translationSucceeded"],
        "translationFailed": row["translationFailed"],
        "translationNotAttempted": row["translationNotAttempted"],
        "alreadyRussian": row["alreadyRussian"],
        "successRatePercent": round(100 * int(row["translationSucceeded"]) / int(row["translationRequired"]), 1) if int(row["translationRequired"]) else "",
        "translatedPairs": " | ".join("{} → {}".format(pair["source"], pair["translation"])
                                      for pair in json.loads(row["translationPairs"]) if pair.get("kind") != "already_russian"),
        "untranslatedNames": row["untranslatedNames"],
        "notAttemptedNames": row["notAttemptedNames"],
        "apiStopReason": row["apiStopReason"],
        "status": row["translationStatus"],
    } for row in candidate_map_rows]


CANDIDATE_MAP_COLUMNS = [
    "mol_id", "candidateName", "sourceAliases", "sourceNames", "ruSearchNames", "translationPairs",
    "untranslatedNames", "notAttemptedNames", "apiStopReason", "translationRequired", "translationSucceeded",
    "translationFailed", "translationNotAttempted", "alreadyRussian", "translationStatus", "generation",
]
CANDIDATE_TRANSLATION_COLUMNS = [
    "mol_id", "candidateName", "sourceNames", "translationRequired", "translationSucceeded",
    "translationFailed", "translationNotAttempted", "alreadyRussian", "successRatePercent", "translatedPairs",
    "untranslatedNames", "notAttemptedNames", "apiStopReason", "status",
]


def create_run_output(output_root):
    run_stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    run_output = output_root / ("run_" + run_stamp)
    suffix = 2
    while run_output.exists():
        run_output = output_root / ("run_{}_{}".format(run_stamp, suffix))
        suffix += 1
    run_output.mkdir(parents=True, exist_ok=True)
    return run_output


def matches_medicine(text, medicine):
    haystack = " {} ".format(normalize(text))
    terms = [medicine.get("inn", "")] + medicine.get("aliases", [])
    for term in terms:
        needle = normalize(term)
        if needle and " {} ".format(needle) in haystack:
            return True
    return False


def build_medicine_match_trie(medicines):
    """Index normalized Russian search phrases for fast GRLS record matching."""
    trie = {}
    for medicine_index, medicine in enumerate(medicines):
        terms = [medicine.get("inn", "")] + medicine.get("aliases", [])
        for term in dict.fromkeys(normalize(value) for value in terms if value):
            tokens = term.split()
            if not tokens:
                continue
            node = trie
            for token in tokens:
                node = node.setdefault(token, {})
            previous_index = node.get(None)
            if previous_index is None or medicine_index < previous_index:
                node[None] = medicine_index
    return trie


def find_medicine_in_text(text, trie, medicines):
    """Return the earliest configured medicine whose phrase occurs in normalized text."""
    tokens = normalize(text).split()
    best_index = None
    for start in range(len(tokens)):
        node = trie
        for end in range(start, len(tokens)):
            node = node.get(tokens[end])
            if node is None:
                break
            medicine_index = node.get(None)
            if medicine_index is not None and (best_index is None or medicine_index < best_index):
                best_index = medicine_index
                if best_index == 0:
                    return medicines[0]
    return medicines[best_index] if best_index is not None else None


def find_grls_download(html, page_url):
    soup = BeautifulSoup(html, "html.parser")
    for element in soup.select("[onclick]"):
        onclick = element.get("onclick", "")
        match = re.search(r"go\(['\"]([^'\"]*GetGRLS\.ashx\?[^'\"]+)['\"]\)", onclick, re.I)
        if match:
            title = element.get("title", "")
            label_match = re.search(r"ZIP[^;]*?от\s*([^\)]+)", title, re.I)
            return {
                "url": urllib.parse.urljoin(page_url, match.group(1).replace("&amp;", "&")),
                "snapshotLabel": label_match.group(1).strip() if label_match else None,
            }
    raise RuntimeError("На странице ГРЛС не найдена ссылка на ZIP-выгрузку; структура источника могла измениться.")


def grls_cache_path(download):
    parsed = urllib.parse.urlsplit(download["url"])
    query = urllib.parse.parse_qs(parsed.query)
    file_guid = next(iter(query.get("FileGUID", [])), "")
    stable_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path,
                                          urllib.parse.urlencode(sorted((key, value) for key, values in query.items()
                                                                        if key.lower() != "userreq" for value in values)), ""))
    identity = "{}|{}".format(download.get("snapshotLabel") or "", file_guid or stable_url)
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]
    label = re.sub(r"[^A-Za-zА-Яа-яЁё0-9._-]+", "_", download.get("snapshotLabel") or "latest").strip("_.")
    return GRLS_CACHE_DIR / "grls_{}_{}.zip".format(label or "latest", digest)


def load_grls_archive(download, force_refresh=False):
    cache_path = grls_cache_path(download)
    if not force_refresh and cache_path.is_file():
        try:
            cached = cache_path.read_bytes()
            with zipfile.ZipFile(io.BytesIO(cached)) as archive:
                if any(name.lower().endswith(".xlsx") for name in archive.namelist()):
                    print("ГРЛС: использую локальный архив {} ({:.1f} МБ).".format(cache_path.name, len(cached) / 1024 / 1024), flush=True)
                    return cached, download["url"], True, cache_path
        except (OSError, zipfile.BadZipFile):
            pass
        print("ГРЛС: локальный архив повреждён или неполный, скачиваю заново.", flush=True)

    print("ГРЛС: скачиваю полный архив{}...".format(
        " (снимок: {})".format(download["snapshotLabel"]) if download.get("snapshotLabel") else ""
    ), flush=True)
    archive_bytes, final_download_url, _ = fetch_bytes(
        download["url"], "application/zip,application/octet-stream,*/*", show_progress=True
    )
    try:
        with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
            if not any(name.lower().endswith(".xlsx") for name in archive.namelist()):
                raise RuntimeError("В ZIP ГРЛС не найдены XLSX-файлы.")
    except zipfile.BadZipFile as error:
        raise RuntimeError("Скачанный архив ГРЛС не является корректным ZIP-файлом.") from error
    GRLS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_path.write_bytes(archive_bytes)
    print("ГРЛС: архив сохранён в локальный кэш {}.".format(cache_path), flush=True)
    return archive_bytes, final_download_url, False, cache_path


def local_name(tag):
    return tag.rsplit("}", 1)[-1]


def column_index(cell_ref):
    letters = re.match(r"[A-Z]+", cell_ref.upper())
    letters = letters.group(0) if letters else "A"
    result = 0
    for character in letters:
        result = result * 26 + ord(character) - ord("A") + 1
    return result - 1


def xlsx_strings(archive):
    try:
        xml = archive.read("xl/sharedStrings.xml")
    except KeyError:
        return []
    root = ET.fromstring(xml)
    strings = []
    for item in root.iter():
        if local_name(item.tag) == "si":
            strings.append("".join(node.text or "" for node in item.iter() if local_name(node.tag) == "t"))
    return strings


def xlsx_date_styles(archive):
    try:
        root = ET.fromstring(archive.read("xl/styles.xml"))
    except KeyError:
        return set()
    custom_formats = {}
    cell_formats = None
    for element in root.iter():
        if local_name(element.tag) == "numFmt":
            custom_formats[int(element.attrib.get("numFmtId", "0"))] = element.attrib.get("formatCode", "")
        elif local_name(element.tag) == "cellXfs":
            cell_formats = list(element)
    date_styles = set()
    for style_index, style in enumerate(cell_formats or []):
        try:
            number_format = int(style.attrib.get("numFmtId", "0"))
        except ValueError:
            continue
        format_code = custom_formats.get(number_format, "")
        if 14 <= number_format <= 22 or re.search(r"y{2,4}|d{1,2}", format_code, re.I):
            date_styles.add(style_index)
    return date_styles


def excel_date(value):
    try:
        return (datetime(1899, 12, 30) + timedelta(days=float(value))).date().isoformat()
    except (ValueError, OverflowError):
        return value


def parse_xlsx_records(xlsx_bytes, progress_callback=None):
    records = []
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes)) as archive:
        shared_strings = xlsx_strings(archive)
        date_styles = xlsx_date_styles(archive)
        sheet_names = sorted(
            (name for name in archive.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", name)),
            key=lambda name: int(re.search(r"sheet(\d+)", name).group(1)),
        )
        sheet_sizes = [archive.getinfo(name).file_size for name in sheet_names]
        total_sheet_bytes = max(1, sum(sheet_sizes))
        preceding_sheet_bytes = 0
        last_progress_reported = 0.0
        for sheet_index, sheet_name in enumerate(sheet_names):
            rows = []
            with archive.open(sheet_name) as sheet_stream:
                for _, row_element in ET.iterparse(sheet_stream, events=("end",)):
                    if local_name(row_element.tag) != "row":
                        continue
                    values = []
                    for cell in row_element:
                        if local_name(cell.tag) != "c":
                            continue
                        reference = cell.attrib.get("r", "A1")
                        cell_type = cell.attrib.get("t", "")
                        style_index = int(cell.attrib.get("s", "-1"))
                        index = column_index(reference)
                        while len(values) <= index:
                            values.append("")
                        value = ""
                        for child in cell.iter():
                            if local_name(child.tag) == "v":
                                value = child.text or ""
                                break
                        if cell_type == "s" and value:
                            try:
                                value = shared_strings[int(value)]
                            except (ValueError, IndexError):
                                value = ""
                        elif cell_type == "inlineStr":
                            value = "".join(child.text or "" for child in cell.iter() if local_name(child.tag) == "t")
                        elif style_index in date_styles:
                            value = excel_date(value)
                        values[index] = value.strip() if isinstance(value, str) else value
                    if any(str(value).strip() for value in values):
                        rows.append(values)
                    row_element.clear()
                    if progress_callback and len(rows) % 250 == 0:
                        bytes_done = preceding_sheet_bytes + sheet_stream.tell()
                        file_progress = min(1.0, bytes_done / total_sheet_bytes)
                        if file_progress - last_progress_reported >= 0.05:
                            progress_callback(file_progress)
                            last_progress_reported = file_progress
            preceding_sheet_bytes += sheet_sizes[sheet_index]

            header_index = None
            for index, row in enumerate(rows):
                nonempty = sum(1 for value in row if str(value).strip())
                if nonempty >= min(3, len(row)):
                    header_index = index
                    break
            if header_index is None:
                continue

            headers = [str(value).strip() or "column_{}".format(i + 1) for i, value in enumerate(rows[header_index])]
            for values in rows[header_index + 1:]:
                record = {}
                for index, header in enumerate(headers):
                    if index < len(values) and str(values[index]).strip():
                        record[header] = str(values[index]).strip()
                if record:
                    records.append(record)
        if progress_callback:
            progress_callback(1.0)
    return records


def collect_grls(config, collected_at, force_refresh=False):
    print("ГРЛС: открываю страницу реестра...", flush=True)
    page_html, final_page_url = fetch_text(config["sources"]["grlsPage"])
    download = find_grls_download(page_html, final_page_url)
    archive_bytes, final_download_url, cache_hit, cache_path = load_grls_archive(download, force_refresh)
    print("ГРЛС: архив загружен ({} МБ), разбираю XLSX...".format(round(len(archive_bytes) / 1024 / 1024, 1)), flush=True)
    products = []
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as outer_archive:
        xlsx_files = [name for name in outer_archive.namelist() if name.lower().endswith(".xlsx")]
        if not xlsx_files:
            raise RuntimeError("В ZIP ГРЛС не найдены XLSX-файлы.")
        medicine_match_trie = build_medicine_match_trie(config["medicines"])
        for file_index, file_name in enumerate(xlsx_files, start=1):
            progress_width = 24
            progress = int(progress_width * (file_index - 1) / len(xlsx_files))
            bar = "#" * progress + "-" * (progress_width - progress)
            percent = int(100 * (file_index - 1) / len(xlsx_files))
            print("\r\x1b[2KГРЛС: XLSX [{}] всего {:>3}% — файл {}/{}; разбираю".format(
                bar, percent, file_index, len(xlsx_files)
            ), end="", flush=True)
            status = Path(file_name).stem
            def render_file_progress(file_progress, phase):
                overall_progress = ((file_index - 1) + file_progress) / len(xlsx_files)
                progress = int(progress_width * overall_progress)
                bar = "#" * progress + "-" * (progress_width - progress)
                percent = int(100 * overall_progress)
                print("\r\x1b[2KГРЛС: XLSX [{}] всего {:>3}% — файл {}/{}; {} {:.0f}%".format(
                    bar, percent, file_index, len(xlsx_files), phase, file_progress * 100
                ), end="", flush=True)

            def report_file_progress(file_progress):
                render_file_progress(file_progress * 0.6, "разбор")

            records = parse_xlsx_records(outer_archive.read(file_name), progress_callback=report_file_progress)
            file_matches = 0
            match_update_interval = max(1, len(records) // 20)
            for record_index, record in enumerate(records, start=1):
                if record_index == 1 or record_index % match_update_interval == 0 or record_index == len(records):
                    match_progress = record_index / max(1, len(records))
                    render_file_progress(0.6 + 0.4 * match_progress, "сопоставляю")
                medicine = find_medicine_in_text(" | ".join(record.values()), medicine_match_trie, config["medicines"])
                if not medicine:
                    continue
                products.append({
                    "source": "ГРЛС Минздрава",
                    "sourceUrl": final_download_url,
                    "collectedAt": collected_at,
                    "snapshotLabel": download["snapshotLabel"],
                    "registryFileStatus": status,
                    "indication": config["indication"],
                    "cohorts": medicine.get("cohorts", []),
                    "innConfigured": medicine["inn"],
                    "candidateId": medicine.get("candidateId"),
                    "candidateName": medicine.get("candidateName"),
                    "fields": record,
                })
                file_matches += 1
            render_file_progress(1.0, "готово")
            progress = int(progress_width * file_index / len(xlsx_files))
            bar = "#" * progress + "-" * (progress_width - progress)
            percent = int(100 * file_index / len(xlsx_files))
            print("\r\x1b[2KГРЛС: разбор XLSX [{}] {:>3}% — файл {}/{} готов, совпадений: {}".format(
                bar, percent, file_index, len(xlsx_files), file_matches
            ), flush=True)
    print("ГРЛС: готово, найдено записей — {}.".format(len(products)), flush=True)
    return {
        "products": products,
        "source": {
            "name": "ГРЛС Минздрава",
            "pageUrl": final_page_url,
            "downloadUrl": final_download_url,
            "snapshotLabel": download["snapshotLabel"],
            "downloadedAt": collected_at,
            "archiveBytes": len(archive_bytes),
            "archiveCached": cache_hit,
            "archiveCachePath": str(cache_path),
            "xlsxFiles": xlsx_files,
            "status": "Собран",
        },
    }


def table_fields(row):
    fields = {}
    for header in row.select(".table_input_header"):
        value = header.find_next(class_="table_input_value")
        key = header.get_text(" ", strip=True).rstrip(":")
        if key and value:
            fields[key] = value.get_text(" ", strip=True)
    return fields


def parse_price_page(html, medicine, term, url, collected_at, indication):
    soup = BeautifulSoup(html, "html.parser")
    records = []
    for row in soup.select("tr.mz-register-row"):
        row_text = row.get_text(" ", strip=True)
        if not matches_medicine(row_text, medicine):
            continue
        fields = table_fields(row)
        trade_name = row.select_one(".font_lato_bold")
        badge = row.select_one(".badge_style")
        record_id = row.get("data-link-url", "").rsplit("/", 1)[-1] or None
        detail_url = "https://pots.minzdrav.gov.ru/public_price_limit/{}".format(record_id) if record_id else None
        records.append({
            "source": "Реестр предельных цен Минздрава",
            "sourceUrl": url,
            "detailUrl": detail_url,
            "collectedAt": collected_at,
            "indication": indication,
            "cohorts": medicine.get("cohorts", []),
            "innConfigured": medicine["inn"],
            "candidateId": medicine.get("candidateId"),
            "candidateName": medicine.get("candidateName"),
            "matchedSearchTerm": term,
            "tradeName": trade_name.get_text(" ", strip=True) if trade_name else None,
            "registryRecordNumber": fields.get("Номер реестровой записи"),
            "dosageAndPack": fields.get("Лекарственная форма, дозировка, упаковка (полная)"),
            "inn": fields.get("МНН"),
            "holderAndManufacturer": fields.get("Владелец РУ/производитель/упаковщик/Выпускающий контроль"),
            "maxPriceRubWithoutVat": fields.get("Предельная цена руб. без НДС"),
            "priceRegistrationDate": fields.get("Дата регистрации цены"),
            "registrationNumber": fields.get("Номер РУ"),
            "recordStatus": badge.get("data-original-title") if badge else None,
            "rawText": row_text,
        })
    return records, soup


def collect_prices(config, collected_at):
    records = []
    searches = []
    jobs = []
    for medicine in config["medicines"]:
        terms = [medicine.get("inn", "")]
        terms.extend(alias for alias in medicine.get("aliases", []) if re.search(r"[а-яё]", alias, re.I))
        terms = list(dict.fromkeys(term for term in terms if term))
        for term in terms:
            jobs.append((medicine, term))

    for job_index, (medicine, term) in enumerate(jobs, start=1):
        print("Цены: запрос {}/{} — {} / {}...".format(job_index, len(jobs), medicine["inn"], term), flush=True)
        query = urllib.parse.urlencode({"q[index_search]": term, "per_page": "45"})
        page_url = config["sources"]["priceSearch"] + "?" + query
        first_url = page_url
        page_count = 0
        found = []
        error = None
        pagination_limit_reached = False
        try:
            while page_url and page_count < 50:
                html, final_url = fetch_text(page_url)
                page_records, soup = parse_price_page(
                    html, medicine, term, final_url, collected_at, config["indication"]
                )
                found.extend(page_records)
                page_count += 1
                next_link = soup.select_one('a[aria-label="next"]')
                if not next_link or "disabled" in next_link.get("class", []):
                    page_url = ""
                else:
                    next_href = next_link.get("href")
                    page_url = urllib.parse.urljoin(final_url, next_href) if next_href else ""
            pagination_limit_reached = page_count == 50 and bool(page_url)
        except Exception as exception:
            error = str(exception)
        records.extend(found)
        searches.append({
            "medicine": medicine["inn"],
            "candidateId": medicine.get("candidateId"),
            "candidateName": medicine.get("candidateName"),
            "term": term,
            "url": first_url,
            "pagesRead": page_count,
            "recordsFound": len(found),
            "paginationLimitReached": pagination_limit_reached,
            "error": error,
            "collectedAt": collected_at,
        })
        print("Цены: завершено, страниц — {}, записей — {}{}".format(
            page_count, len(found), "; ошибка: {}".format(error) if error else ""
        ), flush=True)
    unique = {}
    for record in records:
        key = record.get("registryRecordNumber") or "|".join(str(record.get(field) or "") for field in (
            "inn", "tradeName", "dosageAndPack", "priceRegistrationDate"
        ))
        unique[key] = record
    return {"records": list(unique.values()), "searches": searches}


def eis_terms(medicine):
    terms = [medicine.get("inn", "")]
    terms.extend(
        alias for alias in medicine.get("aliases", [])
        if re.search(r"[а-яё]", alias, re.I)
    )
    return list(dict.fromkeys(term.strip() for term in terms if term and term.strip()))


def eis_search_url(base_url, term, page_number, config):
    parts = urllib.parse.urlsplit(base_url)
    query = dict(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
    date_to = str(config.get("purchaseDateTo") or "today")
    if date_to.lower() == "today":
        date_to = datetime.now().strftime("%d.%m.%Y")
    query.update({
        "searchString": term,
        "contractDateFrom": config.get("purchaseDateFrom", "01.01.2023"),
        "contractDateTo": date_to,
        "recordsPerPage": "_{}".format(int(config.get("purchaseRecordsPerPage", 50))),
        "pageNumber": str(page_number),
    })
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(query), ""))


def eis_result_count(soup):
    total = soup.select_one(".search-results__total")
    if not total:
        return None
    value = total.get_text(" ", strip=True).replace("\xa0", " ")
    digits = re.sub(r"\D", "", value)
    return {"text": value, "numeric": int(digits) if digits else None, "approximate": value.lower().startswith("более")}


def parse_eis_contracts(html, search_url, law, medicine, term, collected_at, indication):
    soup = BeautifulSoup(html, "html.parser")
    entries = soup.select(".search-registry-entry-block")
    if not entries and not soup.select_one(".search-results__total"):
        raise RuntimeError("Ответ ЕИС не содержит блока результатов поиска; разметка могла измениться или сервер вернул страницу защиты.")
    contracts = []
    for entry in entries:
        number_link = entry.select_one(".registry-entry__header-mid__number a")
        if not number_link:
            continue
        detail_url = urllib.parse.urljoin(search_url, number_link.get("href", ""))
        detail_query = urllib.parse.parse_qs(urllib.parse.urlsplit(detail_url).query)
        registry_number = next(iter(detail_query.get("reestrNumber", [])), None)
        if not registry_number:
            number_match = re.search(r"\d{10,}", number_link.get_text(" ", strip=True))
            registry_number = number_match.group(0) if number_match else None
        if not registry_number:
            continue

        fields = {}
        for block in entry.select(".registry-entry__body-block"):
            label = block.select_one(".registry-entry__body-title")
            if not label:
                continue
            key = label.get_text(" ", strip=True).rstrip(":")
            value = block.select_one(".registry-entry__body-href, .registry-entry__body-value")
            if value:
                fields[key] = value.get_text(" ", strip=True)

        item_nodes = entry.select(
            ".registry-entry__body .lots-wrap-content__body--item .lots-wrap-content__body__val"
        )
        dates = {}
        for label in entry.select(".data-block__title"):
            value = label.find_next_sibling(class_="data-block__value")
            if value:
                dates[label.get_text(" ", strip=True).rstrip(":")] = value.get_text(" ", strip=True)

        price = entry.select_one(".price-block__value")
        status = entry.select_one(".registry-entry__header-mid__title")
        customer_link = entry.select_one(".registry-entry__body-block .registry-entry__body-href a")
        contracts.append({
            "source": "ЕИС — реестр контрактов",
            "sourceUrl": search_url,
            "detailUrl": detail_url,
            "collectedAt": collected_at,
            "law": law,
            "registryNumber": registry_number,
            "status": status.get_text(" ", strip=True) if status else None,
            "contractNumber": fields.get("Контракт") or fields.get("Номер договора"),
            "customer": fields.get("Заказчик"),
            "customerUrl": urllib.parse.urljoin(search_url, customer_link.get("href", "")) if customer_link else None,
            "purchaseItems": [node.get_text(" ", strip=True) for node in item_nodes if node.get_text(" ", strip=True)],
            "contractPriceRub": price.get_text(" ", strip=True) if price else None,
            "contractDate": dates.get("Заключение контракта") or dates.get("Заключение договора"),
            "executionEndDate": dates.get("Срок исполнения"),
            "registeredAt": dates.get("Размещен контракт в реестре контрактов") or dates.get("Размещено"),
            "updatedAt": dates.get("Обновлен контракт в реестре контрактов") or dates.get("Обновлено"),
            "indication": indication,
            "innConfigured": medicine["inn"],
            "candidateId": medicine.get("candidateId"),
            "candidateName": medicine.get("candidateName"),
            "matchedSearchTerm": term,
            "cohorts": medicine.get("cohorts", []),
        })
    return contracts, eis_result_count(soup)


def collect_purchase(config, collected_at, eis_workers=4):
    sources = config["sources"]
    registries = [("44-ФЗ", sources.get("purchaseSearch44")), ("223-ФЗ", sources.get("purchaseSearch223"))]
    if not any(url for _, url in registries) and sources.get("purchaseSearch"):
        registries = [("44-ФЗ", sources["purchaseSearch"])]

    max_pages = max(1, int(config.get("purchaseMaxPagesPerSearch", 1)))
    page_size = max(10, min(50, int(config.get("purchaseRecordsPerPage", 50))))
    date_to = str(config.get("purchaseDateTo") or "today")
    if date_to.lower() == "today":
        date_to = datetime.now().strftime("%d.%m.%Y")
    jobs = [
        (medicine, term, law, base_url)
        for medicine in config["medicines"]
        for term in eis_terms(medicine)
        for law, base_url in registries if base_url
    ]
    if not jobs:
        return {"records": [], "searches": []}
    workers = min(eis_workers, len(jobs))
    config = {**config, "purchaseDateTo": date_to}

    def collect_search(job):
        medicine, term, law, base_url = job
        first_url = eis_search_url(base_url, term, 1, config)
        search = {
            "medicine": medicine["inn"],
            "candidateId": medicine.get("candidateId"),
            "candidateName": medicine.get("candidateName"),
            "term": term,
            "law": law,
            "url": first_url,
            "dateFrom": config.get("purchaseDateFrom", "01.01.2023"),
            "dateTo": date_to,
            "pagesRead": 0,
            "recordsFound": 0,
            "resultCount": None,
            "error": None,
            "collectedAt": collected_at,
        }
        search_records = []
        try:
            for page_number in range(1, max_pages + 1):
                page_url = eis_search_url(base_url, term, page_number, config)
                page_bytes, final_url, _ = fetch_bytes(page_url, "text/html", timeout=60)
                page_records, result_count = parse_eis_contracts(
                    page_bytes.decode("utf-8", errors="replace"), final_url,
                    law, medicine, term, collected_at, config["indication"],
                )
                if search["resultCount"] is None:
                    search["resultCount"] = result_count
                search["pagesRead"] += 1
                search["recordsFound"] += len(page_records)
                search_records.extend(page_records)
                if len(page_records) < page_size:
                    break
        except Exception as error:
            search["error"] = str(error)
        return search, search_records

    print("ЕИС: запросов {}, параллельно до {}.".format(len(jobs), workers), flush=True)
    results = [None] * len(jobs)
    with ThreadPoolExecutor(max_workers=workers) as executor:
        pending = {executor.submit(collect_search, job): index for index, job in enumerate(jobs)}
        for completed, future in enumerate(as_completed(pending), start=1):
            search, search_records = future.result()
            results[pending[future]] = (search, search_records)
            status = "страниц {}, записей {}".format(search["pagesRead"], search["recordsFound"])
            if search["error"] is not None:
                status += ", ошибка: " + search["error"]
            print("ЕИС: завершено {}/{} — {} / {} / {} — {}.".format(
                completed, len(jobs), search["law"], search["medicine"], search["term"], status
            ), flush=True)

    records = {}
    searches = []
    for search, search_records in results:
        searches.append(search)
        for record in search_records:
            key = (search["law"], record["registryNumber"])
            if key not in records:
                records[key] = record
            else:
                previous = records[key]
                previous["matchedSearchTerms"] = list(dict.fromkeys(
                    previous.get("matchedSearchTerms", [previous.get("matchedSearchTerm")]) + [search["term"]]
                ))
                previous["matchedInns"] = list(dict.fromkeys(
                    previous.get("matchedInns", [previous.get("innConfigured")]) + [search["medicine"]]
                ))

    return {"records": list(records.values()), "searches": searches}


def csv_value(value):
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def write_csv(path, rows, columns):
    with path.open("w", encoding="utf-8-sig", newline="") as output_file:
        writer = csv.DictWriter(output_file, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: csv_value(row.get(key)) for key in columns})


def purchase_search_links(config, searches, collected_at):
    medicines = {item["inn"]: item for item in config["medicines"]}
    rows = []
    for search in searches:
        medicine = medicines.get(search["medicine"], {})
        status = "Найдено записей: {}; страниц: {}".format(search["recordsFound"], search["pagesRead"])
        if search["error"]:
            status += "; ошибка: {}".format(search["error"])
        rows.append({
            "indication": config["indication"],
            "inn": search["medicine"],
            "searchTerm": search["term"],
            "cohorts": ";".join(medicine.get("cohorts", [])),
            "law": search["law"],
            "source": "ЕИС — реестр контрактов",
            "searchUrl": search["url"],
            "collectedAt": collected_at,
            "collectionStatus": status,
        })
    return rows


def write_eis_exports(output_dir, indication, collected_at, purchase):
    output_dir.mkdir(parents=True, exist_ok=True)
    source = {
        "name": "ЕИС закупок",
        "pageUrl": "https://zakupki.gov.ru/",
        "downloadedAt": collected_at,
        "status": "Собраны результаты; часть запросов завершилась ошибкой" if any(item["error"] for item in purchase["searches"]) else "Собрана ограниченная выборка; глубина задаётся purchaseMaxPagesPerSearch",
        "searches": purchase["searches"],
    }
    eis_output = {
        "schemaVersion": "0.1",
        "indication": indication,
        "collectedAt": collected_at,
        "source": source,
        "counts": {
            "searches": len(purchase["searches"]),
            "contracts": len(purchase["records"]),
            "searchErrors": sum(1 for item in purchase["searches"] if item["error"]),
        },
        "searches": purchase["searches"],
        "contracts": purchase["records"],
    }
    (output_dir / "purchases_eis.json").write_text(
        json.dumps(eis_output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    write_csv(output_dir / "purchase_searches.csv", purchase["searches"], [
        "medicine", "candidateId", "candidateName", "term", "law", "url", "dateFrom", "dateTo", "pagesRead", "recordsFound", "resultCount", "error", "collectedAt",
    ])
    write_csv(output_dir / "purchase_contracts.csv", purchase["records"], [
        "source", "collectedAt", "law", "registryNumber", "contractNumber", "status", "customer", "purchaseItems",
        "contractPriceRub", "contractDate", "executionEndDate", "registeredAt", "updatedAt", "candidateId", "candidateName", "innConfigured",
        "matchedInns", "matchedSearchTerm", "matchedSearchTerms", "cohorts", "detailUrl", "sourceUrl",
    ])


def candidate_search_report(medicines, grls, prices, procurement, grls_error=False, only_eis=False):
    rows = []
    for medicine in medicines:
        candidate_id = medicine.get("candidateId")
        terms = eis_terms(medicine)
        grls_hits = [item for item in grls.get("products", []) if item.get("candidateId") == candidate_id]
        grls_matched = []
        for term in terms:
            if any(matches_medicine(" | ".join(str(v) for v in item.get("fields", {}).values()), {"inn": term, "aliases": []}) for item in grls_hits):
                grls_matched.append(term)
        price_logs = [item for item in prices.get("searches", []) if item.get("candidateId") == candidate_id]
        eis_logs = [item for item in procurement.get("searches", []) if item.get("candidateId") == candidate_id]
        successful_prices = [item for item in price_logs if not item.get("error")]
        successful_eis = [item for item in eis_logs if not item.get("error")]
        def status(checked, matched, errors):
            if errors:
                return "ошибка источника"
            if not checked:
                return "не проверялся"
            return "найдено" if matched else "не найдено"

        rows.append({
            "mol_id": candidate_id,
            "candidateName": medicine.get("candidateName"),
            "ГРЛС": "не проверялся" if only_eis else status(
                0 if grls_error else len(terms), 0 if grls_error else len(grls_matched), 1 if grls_error else 0
            ),
            "Реестр предельных цен": "не проверялся" if only_eis else status(
                len(successful_prices),
                sum(1 for item in successful_prices if item.get("recordsFound", 0) > 0),
                len(price_logs) - len(successful_prices),
            ),
            "ЕИС закупок": status(
                len(successful_eis),
                sum(1 for item in successful_eis if item.get("recordsFound", 0) > 0),
                len(eis_logs) - len(successful_eis),
            ),
        })
    return rows


CANDIDATE_SEARCH_COLUMNS = ["mol_id", "candidateName", "ГРЛС", "Реестр предельных цен", "ЕИС закупок"]


def main():
    parser = argparse.ArgumentParser(description="Сбор регистрационных записей и предельных цен по списку лекарств.")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="JSON-файл направления и списка МНН")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="Папка для выгрузки результатов")
    parser.add_argument("--output-filename", default="competitors.json", help="Имя основного JSON-файла результата внутри папки --output")
    parser.add_argument("--eis-workers", type=int, choices=range(1, 9), default=4,
                        help="Количество параллельных поисков ЕИС (по умолчанию 4)")
    parser.add_argument("--only-eis", action="store_true", help="Собрать только ЕИС, не перезаписывая файлы других источников")
    parser.add_argument("--stage1-xlsx", type=Path, help="Использовать кандидатов с листа Кандидаты Excel-файла этапа 1")
    parser.add_argument("--max-candidates", type=int, help="Ограничить число кандидатов при тестовом запуске")
    parser.add_argument("--candidate-map", type=Path, help="CSV английских имён, aliases и русских поисковых форм (по умолчанию config/candidate_names_en_ru.csv)")
    parser.add_argument("--translation-provider", choices=("mymemory", "ollama"), default="mymemory",
                        help="Источник новых переводов для кандидатов (по умолчанию: mymemory)")
    parser.add_argument("--ollama-model", default=os.environ.get("OLLAMA_MODEL", OLLAMA_DEFAULT_MODEL),
                        help="Модель в Ollama для --translation-provider ollama")
    parser.add_argument("--no-translation", action="store_true", help="Не запрашивать перевод; использовать только переводы из candidate-map")
    parser.add_argument("--prepare-candidate-map", action="store_true", help="Только создать/обновить таблицу переводов и завершить без сбора рынка")
    parser.add_argument("--refresh-grls", action="store_true", help="Принудительно скачать текущий ZIP ГРЛС, даже если снимок уже сохранён локально")
    args = parser.parse_args()
    if args.max_candidates is not None and args.max_candidates < 1:
        parser.error("--max-candidates должен быть больше нуля")
    if Path(args.output_filename).name != args.output_filename:
        parser.error("--output-filename должен содержать только имя файла, без пути")

    config = json.loads(args.config.read_text(encoding="utf-8"))
    candidate_map_rows = []
    candidate_translation_rows = []
    if args.stage1_xlsx:
        map_path = args.candidate_map or candidate_map_path(args.output)
        candidate_medicines, candidate_map_rows = load_stage1_candidates(
            args.stage1_xlsx, map_path, args.max_candidates, skip_translation=args.no_translation,
            translation_provider=args.translation_provider, ollama_model=args.ollama_model
        )
        candidate_translation_rows = candidate_translation_report(candidate_map_rows)
        config["medicines"] = candidate_medicines
        print("Этап 1: кандидатов — {}; таблица поисковых форм: {}".format(len(candidate_medicines), map_path.resolve()), flush=True)
        if args.prepare_candidate_map:
            args.output = create_run_output(args.output)
            write_csv(args.output / "candidate_names_en_ru.csv", candidate_map_rows, CANDIDATE_MAP_COLUMNS)
            write_csv(args.output / "candidate_translation_report.csv", candidate_translation_rows, CANDIDATE_TRANSLATION_COLUMNS)
            print("Таблица и сводка перевода сохранены: {}".format(args.output.resolve()), flush=True)
            return
    if BeautifulSoup is None:
        raise RuntimeError("Для сетевого сбора установите зависимости командой: python -m pip install -r competitor_collector/requirements.txt")
    output_root = args.output
    args.output = create_run_output(output_root)
    run_output = args.output
    print("Папка этого запуска: {}".format(run_output.resolve()), flush=True)
    collected_at = now_iso()
    source_log = []
    grls = {"products": []}
    prices = {"records": [], "searches": []}
    print("Начинаю сбор данных о конкурентах для направления: {}.".format(config["indication"]), flush=True)
    if not args.only_eis:
        try:
            grls = collect_grls(config, collected_at, force_refresh=args.refresh_grls)
            source_log.append(grls["source"])
        except Exception as error:
            print("ГРЛС: сбор не выполнен — {}".format(error), flush=True)
            source_log.append({
                "name": "ГРЛС Минздрава",
                "pageUrl": config["sources"]["grlsPage"],
                "downloadedAt": collected_at,
                "status": "Ошибка сбора",
                "error": str(error),
            })

        print("Реестр предельных цен: начинаю поиск...", flush=True)
        prices = collect_prices(config, collected_at)
        source_log.append({
            "name": "Реестр предельных цен Минздрава",
            "pageUrl": config["sources"]["priceSearch"],
            "downloadedAt": collected_at,
            "status": "Собран частично; см. ошибки запросов" if any(item["error"] for item in prices["searches"]) else "Собран",
            "searches": prices["searches"],
        })

    purchase = collect_purchase(config, collected_at, args.eis_workers)
    source_log.append({
        "name": "ЕИС закупок",
        "pageUrl": "https://zakupki.gov.ru/",
        "downloadedAt": collected_at,
        "status": "Собраны результаты; часть запросов завершилась ошибкой" if any(item["error"] for item in purchase["searches"]) else "Собрана ограниченная выборка; глубина задаётся purchaseMaxPagesPerSearch",
        "searches": purchase["searches"],
    })

    if args.only_eis:
        print("Сохраняю выгрузку ЕИС...", flush=True)
        write_eis_exports(args.output, config["indication"], collected_at, purchase)
        if args.stage1_xlsx:
            summary = candidate_search_report(config["medicines"], grls, prices, purchase, only_eis=True)
            write_csv(args.output / "candidate_search_report.csv", summary, CANDIDATE_SEARCH_COLUMNS)
            write_csv(args.output / "candidate_names_en_ru.csv", candidate_map_rows, CANDIDATE_MAP_COLUMNS)
            write_csv(args.output / "candidate_translation_report.csv", candidate_translation_rows, CANDIDATE_TRANSLATION_COLUMNS)
        print("Сбор ЕИС завершён: запросов — {}; контрактов — {}.".format(
            len(purchase["searches"]), len(purchase["records"])
        ))
        print("Результаты ЕИС: {}".format(args.output.resolve()))
        return

    search_links = purchase_search_links(config, purchase["searches"], collected_at)
    summary = candidate_search_report(
        config["medicines"], grls, prices, purchase,
        grls_error=any(item.get("name") == "ГРЛС Минздрава" and item.get("status") == "Ошибка сбора" for item in source_log),
    ) if args.stage1_xlsx else []
    output = {
        "schemaVersion": "0.1",
        "indication": config["indication"],
        "indicationCode": config.get("indicationCode"),
        "collectedAt": collected_at,
        "cohorts": config.get("cohorts", []),
        "sources": source_log,
        "counts": {
            "configuredMedicines": len(config["medicines"]),
            "grlsRecords": len(grls["products"]),
            "priceRecords": len(prices["records"]),
            "purchaseContracts": len(purchase["records"]),
            "purchaseSearches": len(search_links),
            "purchaseSearchLinks": len(search_links),
        },
        "grlsProducts": grls["products"],
        "priceRecords": prices["records"],
        "purchaseSearches": search_links,
        "purchaseSearchLogs": purchase["searches"],
        "purchaseContracts": purchase["records"],
        "candidateSearchSummary": summary,
    }

    args.output.mkdir(parents=True, exist_ok=True)
    print("Сохраняю файлы результата...", flush=True)
    output_file = args.output / args.output_filename
    output_file.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    grls_rows = []
    grls_columns = ["source", "collectedAt", "snapshotLabel", "registryFileStatus", "innConfigured", "candidateId", "candidateName", "cohorts"]
    for product in grls["products"]:
        row = {key: product.get(key) for key in grls_columns}
        row.update(product.get("fields", {}))
        grls_rows.append(row)
        for key in product.get("fields", {}):
            if key not in grls_columns:
                grls_columns.append(key)
    write_csv(args.output / "grls_products.csv", grls_rows, grls_columns)
    write_csv(args.output / "price_limits.csv", prices["records"], [
        "source", "collectedAt", "candidateId", "candidateName", "innConfigured", "inn", "tradeName", "dosageAndPack",
        "maxPriceRubWithoutVat", "priceRegistrationDate", "registrationNumber", "recordStatus",
        "detailUrl", "sourceUrl",
    ])
    write_eis_exports(args.output, config["indication"], collected_at, purchase)
    if args.stage1_xlsx:
        write_csv(args.output / "candidate_search_report.csv", summary, CANDIDATE_SEARCH_COLUMNS)
        write_csv(args.output / "candidate_names_en_ru.csv", candidate_map_rows, CANDIDATE_MAP_COLUMNS)
        write_csv(args.output / "candidate_translation_report.csv", candidate_translation_rows, CANDIDATE_TRANSLATION_COLUMNS)

    try:
        from report import render_report
        report_path = args.output / "report.html"
        report_path.write_text(render_report(output), encoding="utf-8")
        print("HTML-отчёт создан: {}".format(report_path.resolve()), flush=True)
    except Exception as error:
        print("HTML-отчёт не создан: {}".format(error), flush=True)

    print("Сбор завершён: ГРЛС — {}; предельные цены — {}; контрактов ЕИС — {}.".format(
        len(grls["products"]), len(prices["records"]), len(purchase["records"])
    ))
    print("Результаты: {}".format(args.output.resolve()))
    print("Основной JSON-файл: {}".format(output_file.resolve()))


if __name__ == "__main__":
    main()

