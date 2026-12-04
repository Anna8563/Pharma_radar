#!/usr/bin/env python3
"""Read-only collector for Russian prostate-cancer competitor data."""

import argparse
import csv
import hashlib
import io
import json
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.etree import ElementTree as ET

from bs4 import BeautifulSoup


SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_DIR = SCRIPT_DIR.parent
DEFAULT_CONFIG = PROJECT_DIR / "config" / "rpj.json"
DEFAULT_OUTPUT = PROJECT_DIR / "output"
USER_AGENT = "PharmaRadarCompetitorCollector/0.1 (read-only public registry collector)"
EIS_CA_FILE = PROJECT_DIR / "certs" / "russian_trusted_root_ca.pem"
EIS_CA_SHA256 = "d26d2d0231b7c39f92cc738512ba54103519e4405d68b5bd703e9788ca8ecf31"


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def fetch_bytes(url, accept="*/*", timeout=90):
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
            return response.read(), response.geturl(), response.headers.get("Content-Type", "")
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


def matches_medicine(text, medicine):
    haystack = " {} ".format(normalize(text))
    terms = [medicine.get("inn", "")] + medicine.get("aliases", [])
    for term in terms:
        needle = normalize(term)
        if needle and " {} ".format(needle) in haystack:
            return True
    return False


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


def parse_xlsx_records(xlsx_bytes):
    records = []
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes)) as archive:
        shared_strings = xlsx_strings(archive)
        date_styles = xlsx_date_styles(archive)
        sheet_names = sorted(
            (name for name in archive.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", name)),
            key=lambda name: int(re.search(r"sheet(\d+)", name).group(1)),
        )
        for sheet_name in sheet_names:
            root = ET.fromstring(archive.read(sheet_name))
            rows = []
            for row_element in root.iter():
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
    return records


def collect_grls(config, collected_at, active_only=False):
    print("ГРЛС: открываю страницу реестра...", flush=True)
    page_html, final_page_url = fetch_text(config["sources"]["grlsPage"])
    download = find_grls_download(page_html, final_page_url)
    print("ГРЛС: скачиваю полный архив{}...".format(
        " (снимок: {})".format(download["snapshotLabel"]) if download["snapshotLabel"] else ""
    ), flush=True)
    archive_bytes, final_download_url, _ = fetch_bytes(
        download["url"], "application/zip,application/octet-stream,*/*"
    )
    print("ГРЛС: архив загружен ({} МБ), разбираю XLSX...".format(round(len(archive_bytes) / 1024 / 1024, 1)), flush=True)
    products = []
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as outer_archive:
        xlsx_files = [name for name in outer_archive.namelist() if name.lower().endswith(".xlsx")]
        if not xlsx_files:
            raise RuntimeError("В ZIP ГРЛС не найдены XLSX-файлы.")
        if active_only:
            xlsx_files = [
                name for name in xlsx_files
                if Path(name).stem.casefold().rsplit("-", 1)[-1].strip() == "действующий"
            ]
            if not xlsx_files:
                raise RuntimeError("В архиве ГРЛС не найден файл со статусом «Действующий».")
        for file_index, file_name in enumerate(xlsx_files, start=1):
            print("ГРЛС: файл {}/{} — {}".format(file_index, len(xlsx_files), Path(file_name).name), flush=True)
            status = Path(file_name).stem
            records = parse_xlsx_records(outer_archive.read(file_name))
            file_matches = 0
            for record in records:
                medicine = next(
                    (item for item in config["medicines"] if matches_medicine(" | ".join(record.values()), item)),
                    None,
                )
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
                    "fields": record,
                })
                file_matches += 1
            print("ГРЛС: совпадений в файле — {}".format(file_matches), flush=True)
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
            "matchedSearchTerm": term,
            "cohorts": medicine.get("cohorts", []),
        })
    return contracts, eis_result_count(soup)


def collect_purchase(config, collected_at):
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
    records = {}
    searches = []
    for job_index, (medicine, term, law, base_url) in enumerate(jobs, start=1):
        first_url = eis_search_url(base_url, term, 1, config)
        search = {
            "medicine": medicine["inn"],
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
        print("ЕИС: запрос {}/{} — {} / {} / {}...".format(
            job_index, len(jobs), law, medicine["inn"], term
        ), flush=True)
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
                for record in page_records:
                    key = (law, record["registryNumber"])
                    if key not in records:
                        records[key] = record
                    else:
                        previous = records[key]
                        previous["matchedSearchTerms"] = list(dict.fromkeys(
                            previous.get("matchedSearchTerms", [previous.get("matchedSearchTerm")]) + [term]
                        ))
                        previous["matchedInns"] = list(dict.fromkeys(
                            previous.get("matchedInns", [previous.get("innConfigured")]) + [medicine["inn"]]
                        ))
                print("ЕИС: страница {}/{} — записей {}, всего в запросе {}.".format(
                    page_number, max_pages, len(page_records), search["recordsFound"]
                ), flush=True)
                if len(page_records) < page_size:
                    break
        except Exception as error:
            search["error"] = str(error)
            print("ЕИС: ошибка запроса — {}".format(error), flush=True)
        searches.append(search)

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
        "medicine", "term", "law", "url", "dateFrom", "dateTo", "pagesRead", "recordsFound", "resultCount", "error", "collectedAt",
    ])
    write_csv(output_dir / "purchase_contracts.csv", purchase["records"], [
        "source", "collectedAt", "law", "registryNumber", "contractNumber", "status", "customer", "purchaseItems",
        "contractPriceRub", "contractDate", "executionEndDate", "registeredAt", "updatedAt", "innConfigured",
        "matchedInns", "matchedSearchTerm", "matchedSearchTerms", "cohorts", "detailUrl", "sourceUrl",
    ])


def main():
    parser = argparse.ArgumentParser(description="Сбор регистрационных записей и предельных цен по списку лекарств.")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="JSON-файл направления и списка МНН")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="Папка для выгрузки результатов")
    parser.add_argument("--only-eis", action="store_true", help="Собрать только ЕИС, не перезаписывая файлы других источников")
    parser.add_argument("--active-grls", action="store_true", help="Читать только файл «Действующий» в архиве ГРЛС")
    args = parser.parse_args()

    config = json.loads(args.config.read_text(encoding="utf-8"))
    collected_at = now_iso()
    source_log = []
    grls = {"products": []}
    prices = {"records": [], "searches": []}
    print("Начинаю сбор данных о конкурентах для направления: {}.".format(config["indication"]), flush=True)
    if not args.only_eis:
        try:
            grls = collect_grls(config, collected_at, active_only=args.active_grls)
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

    purchase = collect_purchase(config, collected_at)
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
        print("Сбор ЕИС завершён: запросов — {}; контрактов — {}.".format(
            len(purchase["searches"]), len(purchase["records"])
        ))
        print("Результаты ЕИС: {}".format(args.output.resolve()))
        return

    search_links = purchase_search_links(config, purchase["searches"], collected_at)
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
    }

    args.output.mkdir(parents=True, exist_ok=True)
    print("Сохраняю файлы результата...", flush=True)
    (args.output / "competitors.json").write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    grls_rows = []
    grls_columns = ["source", "collectedAt", "snapshotLabel", "registryFileStatus", "innConfigured", "cohorts"]
    for product in grls["products"]:
        row = {key: product.get(key) for key in grls_columns}
        row.update(product.get("fields", {}))
        grls_rows.append(row)
        for key in product.get("fields", {}):
            if key not in grls_columns:
                grls_columns.append(key)
    write_csv(args.output / "grls_products.csv", grls_rows, grls_columns)
    write_csv(args.output / "price_limits.csv", prices["records"], [
        "source", "collectedAt", "innConfigured", "inn", "tradeName", "dosageAndPack",
        "maxPriceRubWithoutVat", "priceRegistrationDate", "registrationNumber", "recordStatus",
        "detailUrl", "sourceUrl",
    ])
    write_eis_exports(args.output, config["indication"], collected_at, purchase)

    print("Сбор завершён: ГРЛС — {}; предельные цены — {}; контрактов ЕИС — {}.".format(
        len(grls["products"]), len(prices["records"]), len(purchase["records"])
    ))
    print("Результаты: {}".format(args.output.resolve()))


if __name__ == "__main__":
    main()
