"""Собрать досье по сохранённой карте когорт и выгрузке численности."""

import argparse
import csv
import json
import os
import re
import sys
from collections import defaultdict
from copy import copy
from pathlib import Path
from tempfile import TemporaryDirectory

from openpyxl import Workbook, load_workbook

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from pipeline_metrics import update_metrics

from drug_card import SPEC, build


def read_rows(path, columns):
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, delimiter=";")
        missing = set(columns) - set(reader.fieldnames or ())
        if missing:
            raise ValueError(f"{path.name}: отсутствуют колонки {', '.join(sorted(missing))}")
        for row in reader:
            if None in row or any(value is None for value in row.values()):
                raise ValueError(f"{path.name}: некорректная строка {reader.line_num}")
            yield {key: value.strip() for key, value in row.items()}


def load_cohorts(path):
    grouped = defaultdict(dict)
    for row in read_rows(path, ("mol_id", "molecule", "cohort_id", "status",
                               "evidence_ids", "reviewer", "reviewed_at")):
        mol_id, cohort_id = row["mol_id"], row["cohort_id"]
        if not re.fullmatch(r"MOL-[0-9a-fA-F]{8}", mol_id) or not cohort_id or not row["molecule"]:
            raise ValueError(f"{path.name}: некорректная связь {mol_id!r} / {cohort_id!r}")
        if cohort_id in grouped[mol_id]:
            raise ValueError(f"{path.name}: повторяется связь {mol_id} / {cohort_id}")
        grouped[mol_id][cohort_id] = row
    if not grouped:
        raise ValueError(f"{path.name}: карта когорт пуста")
    return grouped


def load_estimates(path):
    estimates = {}
    for row in read_rows(path, ("cohort_id", "cohort", "territory", "year", "patients",
                               "low", "high", "status", "sources", "reasoning")):
        cohort_id = row["cohort_id"]
        if not cohort_id or cohort_id in estimates:
            raise ValueError(f"{path.name}: пустой или повторный идентификатор когорты {cohort_id!r}")
        if row["status"] == "estimate":
            base, low, high = (int(row[key]) for key in ("patients", "low", "high"))
            if not 0 <= low <= base <= high:
                raise ValueError(f"{path.name}: некорректный диапазон для {cohort_id}")
            row.update(patients=base, low=low, high=high)
        else:
            row.update(patients=None, low=None, high=None)
        estimates[cohort_id] = row
    return estimates


def load_competitors(directory, grouped, config):
    if directory is None or not directory.exists():
        return {}, 0
    pairs = {
        (row["molecule"].casefold(), cohort_id): (mol_id, cohort_id)
        for mol_id, cohorts in grouped.items()
        for cohort_id, row in cohorts.items()
    }
    cohort_names = {
        item["name"].casefold(): item["id"] for item in config.get("cohorts", [])
    }
    results, skipped = {}, 0
    for folder in sorted(directory.glob("run_*")):
        report = folder / "competitors.json"
        try:
            data = json.loads(report.read_text(encoding="utf-8"))
            if not (folder / "report.html").is_file():
                continue
            if "molId" in data and "cohortId" in data:
                pair = data["molId"], data["cohortId"]
            else:
                cohort = cohort_names.get(data.get("inputCohort", "").casefold())
                pair = pairs.get((data.get("inputDrug", "").casefold(), cohort))
            if pair is not None and pair[1] in grouped.get(pair[0], {}):
                names = json.loads((folder / "candidates_final.json").read_text(encoding="utf-8"))
                results[pair] = (folder, data["counts"], names)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            skipped += 1
            print(f"{folder.name}: результаты недоступны: {error}", file=sys.stderr)
    return results, skipped


def add_competitors(book, output, mol_id, cohorts, results, previous=None):
    saved = {}
    if "Конкуренты" in book:
        for cells in book["Конкуренты"].iter_rows(min_row=2, max_col=7):
            values = [cell.value for cell in cells]
            if values[2] and cells[6].hyperlink and previous:
                saved[values[0]] = (values, cells[6].hyperlink.target)
        del book["Конкуренты"]
    sheet = book.create_sheet("Конкуренты")
    linked = 0
    sheet.append(["Когорта", "Статус сбора", "МНН", "Записи ГРЛС", "Предельные цены",
                  "Контракты ЕИС", "Отчёт"])
    for cohort_id in sorted(cohorts):
        result = results.get((mol_id, cohort_id))
        if result is None and cohort_id in saved:
            linked += 1
            values, link = saved[cohort_id]
            values[1] = "Сбор завершён (из предыдущего досье)"
            sheet.append(values)
            sheet.cell(sheet.max_row, 3).data_type = "s"
            source_report = (previous.parent / link).resolve()
            sheet.cell(sheet.max_row, 7).hyperlink = Path(os.path.relpath(source_report, output)).as_posix()
            sheet.cell(sheet.max_row, 7).style = "Hyperlink"
            continue
        if result is None:
            sheet.append([cohort_id, "Нет доступного завершённого сбора"])
            continue
        linked += 1
        folder, counts, names = result
        sheet.append([cohort_id, "Сбор завершён", ", ".join(names), counts.get("grlsRecords"),
                      counts.get("priceRecords"), counts.get("purchaseContracts"), folder.name])
        sheet.cell(sheet.max_row, 3).data_type = "s"
        sheet.cell(sheet.max_row, 7).hyperlink = Path(os.path.relpath(folder / "report.html", output)).as_posix()
        sheet.cell(sheet.max_row, 7).style = "Hyperlink"
    sheet.freeze_panes = "A2"
    for column, width in zip("ABCDEFG", (21, 42, 74, 19, 19, 19, 40)):
        sheet.column_dimensions[column].width = width
    return linked


def read_pack_calculation(path, mol_id, cohort_id):
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(result, dict) or (result.get("mol_id"), result.get("cohort_id")) != (mol_id, cohort_id):
            raise ValueError("идентификаторы расчёта не совпадают с картой когорт")
        if result.get("status") not in ("calculated_from_extracted_regimen", "insufficient_evidence", "source_error"):
            raise ValueError("неизвестный статус расчёта")
        presentations = result.get("presentations", [])
        if not isinstance(presentations, list) or any(not isinstance(row, dict) for row in presentations):
            raise ValueError("некорректный список фасовок")
        return result
    except FileNotFoundError:
        return {"status": "not_run"}
    except (OSError, ValueError) as error:
        print(f"{path.name}: расчёт упаковок недоступен: {error}", file=sys.stderr)
        return {"status": "unreadable_result"}


def add_pack_calculations(book, output, directory, mol_id, cohorts, labels):
    if "Упаковки" in book:
        del book["Упаковки"]
    sheet = book.create_sheet("Упаковки")
    sheet.append(["Когорта", "ID когорты", "Статус", "Причина / предупреждение", "Дней лечения",
                  "Суточная доза, мг", "Дозировка единицы, мг", "Единиц в упаковке", "Код упаковки",
                  "Единиц в день", "Упаковок за период", "Проверка для РФ", "Источник", "Файл расчёта"])
    confirmed = [cohort_id for cohort_id, row in cohorts.items() if row["status"].casefold() == "confirmed"]
    for cohort_id in sorted(cohorts):
        path = None
        if re.fullmatch(r"[\w-]+", cohort_id):
            path = directory / f"{mol_id}__{cohort_id}.json"
            result = read_pack_calculation(path, mol_id, cohort_id)
        else:
            result = {"status": "not_run"}
        has_file = path is not None and result["status"] != "not_run"
        details = ", ".join(str(result[key]) for key in ("reason", "source_issue", "error") if result.get(key))
        for presentation in result.get("presentations") or [{}]:
            values = [labels.get(cohort_id) or cohort_id, cohort_id,
                      presentation.get("status", result["status"]), details or None,
                      result.get("days_on_treatment"), result.get("daily_dose_mg"),
                      presentation.get("strength_mg"), presentation.get("pack_size"),
                      presentation.get("package_code"), presentation.get("units_per_day"),
                      presentation.get("packs"),
                      "Требуется" if presentation.get("status") == "calculated" else None,
                      result.get("source_url"), path.name if has_file else None]
            sheet.append([value if type(value) in (str, int, float) else None for value in values])
            for cell in sheet[sheet.max_row]:
                if isinstance(cell.value, str):
                    cell.data_type = "s"
            if has_file:
                link = sheet.cell(sheet.max_row, 14)
                try:
                    link.hyperlink = Path(os.path.relpath(path, output)).as_posix()
                except ValueError:
                    link.hyperlink = path.as_uri()
                link.style = "Hyperlink"
        if confirmed == [cohort_id]:
            prefill_annual_packs(book["Вводные"], result, labels.get(cohort_id) or cohort_id)
    sheet.freeze_panes = "C2"
    sheet.auto_filter.ref = sheet.dimensions
    for column, width in zip("ABCDEFGHIJKLMN", (42, 22, 28, 45, 16, 20, 24, 22, 23, 17, 23, 20, 65, 46)):
        sheet.column_dimensions[column].width = width


def prefill_annual_packs(inputs, result, cohort):
    if (result["status"] != "calculated_from_extracted_regimen"
            or result.get("days_on_treatment") != 365):
        return
    calculated = [row.get("packs") for row in result.get("presentations", [])
                  if row.get("status") == "calculated"]
    if not calculated or any(type(value) is not int or value <= 0 for value in calculated):
        return
    if len(set(calculated)) != 1:
        return
    label = next(spec[1] for spec in SPEC if spec[0] == "packs")
    row = next((cell.row for cell in inputs["B"] if cell.value == label), None)
    if row is None:
        return
    base, low, high = (inputs.cell(row, col) for col in (3, 4, 5))
    if (base.value not in (None, "") or inputs.cell(row, 9).value not in (None, "")
            or any(cell.value not in (None, "", f"=C{row}") for cell in (low, high))):
        return
    base.value = calculated[0]
    inputs.cell(row, 7).value = (
        f"Arca, {cohort}, 365 дней непрерывного лечения. "
        "Фасовки и источник на листе «Упаковки». Проверить применимость для РФ."
    )
    inputs.cell(row, 8).value = "условное допущение"


def preserve_manual_workbook(path, previous):
    """Keep the reviewed workbook and replace the cohort export."""
    source = load_workbook(path)
    target = load_workbook(previous)
    try:
        if not {"Вводные", "Патенты", "Расчёт", "Карточка"} <= set(target.sheetnames):
            raise ValueError(f"{previous.name}: отсутствуют листы карточки")
        if "Когорты" in target:
            del target["Когорты"]
        original = source["Когорты"]
        sheet = target.create_sheet("Когорты")
        for row in original.iter_rows():
            for cell in row:
                new = sheet.cell(cell.row, cell.column, cell.value)
                new.data_type = cell.data_type
                new.font = copy(cell.font)
                new.fill = copy(cell.fill)
                new.alignment = copy(cell.alignment)
                new.number_format = cell.number_format
        for key, dimension in original.column_dimensions.items():
            sheet.column_dimensions[key].width = dimension.width
        sheet.freeze_panes = original.freeze_panes
        sheet.auto_filter.ref = original.auto_filter.ref
        fresh_inputs = source["Вводные"]
        saved_inputs = target["Вводные"]
        fresh_row = next((cell.row for cell in fresh_inputs["B"] if cell.value == "Нозология"), None)
        saved_row = next((cell.row for cell in saved_inputs["B"] if cell.value == "Нозология"), None)
        if (fresh_row and saved_row and fresh_inputs.cell(fresh_row, 3).value
                and not saved_inputs.cell(saved_row, 3).value):
            for col in (3, 7, 8):
                saved_inputs.cell(saved_row, col).value = fresh_inputs.cell(fresh_row, col).value
        pool_label = next(spec[1] for spec in SPEC if spec[0] == "pool")
        fresh_pool = next((cell.row for cell in fresh_inputs["B"] if cell.value == pool_label), None)
        saved_pool = next((cell.row for cell in saved_inputs["B"] if cell.value == pool_label), None)
        if fresh_pool and saved_pool and fresh_inputs.cell(fresh_pool, 3).value is not None:
            current = [saved_inputs.cell(saved_pool, col).value for col in (3, 4, 5)]
            if current[0] in (None, "") and all(
                value in (None, "", f"=C{saved_pool}") for value in current[1:]
            ):
                for col in (3, 4, 5, 7, 8):
                    saved_inputs.cell(saved_pool, col).value = fresh_inputs.cell(fresh_pool, col).value
        target.save(path)
    finally:
        source.close()
        target.close()



def assemble(cohort_map, estimates_path, output, competitor_runs=None, config=None, previous_dir=None):
    grouped = load_cohorts(cohort_map)
    competitors, skipped = load_competitors(competitor_runs, grouped, config or {})
    estimates = load_estimates(estimates_path) if estimates_path else {}
    pack_directory = cohort_map.resolve().parent / "pack_calculations"
    cohort_labels = {item["id"]: item["name"] for item in (config or {}).get("cohorts", [])}
    metrics = Workbook()
    sheet = metrics.active
    sheet.title = "Досье"
    sheet.append(["Молекула", "ID", "Файл досье", "Когорты", "Отметка confirmed",
                  "Confirmed с проверяющим и датой", "Оценки численности",
                  "Заполнено из входных файлов", "Поля «Вводных»", "Доля заполнения из файлов", "Когорты со сбором конкурентов"])
    preserved = 0
    linked_cohorts = linked_drafts = 0
    field_count = sum(spec[0] != "sec" for spec in SPEC)
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="radar-dossiers-", dir=output.parent) as temp:
        result = Path(temp) / "result"
        result.mkdir()
        for mol_id, cohorts in sorted(grouped.items()):
            rows = []
            names = {row["molecule"] for row in cohorts.values()}
            if len(names) != 1:
                raise ValueError(f"{cohort_map.name}: разные названия для {mol_id}")
            name = names.pop()
            for cohort_id, link in sorted(cohorts.items()):
                estimate = estimates.get(cohort_id, {})
                rows.append([
                    estimate.get("cohort") or cohort_id, link["status"], link["evidence_ids"],
                    link["reviewer"], link["reviewed_at"], estimate.get("territory"),
                    estimate.get("year"), estimate.get("patients"), estimate.get("low"),
                    estimate.get("high"), estimate.get("status", "нет записи"),
                    estimate.get("sources"), estimate.get("reasoning"),
                ])
            filename = f"{mol_id}.xlsx"
            data = {
                "name": name, "cohort_rows": rows,
                "_src": {"name": f"{cohort_map.name}, {mol_id}"},
                "_statuses": {"name": "из радара"},
            }
            if indication := (config or {}).get("indication"):
                data["nosology"] = indication
                code = (config or {}).get("indicationCode")
                data["_src"]["nosology"] = "Профиль прогона" + (f", МКБ-10: {code}" if code else "")
                data["_statuses"]["nosology"] = "из источника (указан)"
            pool_cohort = cohorts.get("mhspc", {})
            pool_estimate = estimates.get("mhspc", {})
            if pool_cohort.get("status", "").casefold() == "confirmed" and pool_estimate.get("status") == "estimate":
                data["pool"] = tuple(pool_estimate[key] for key in ("patients", "low", "high"))
                data["_statuses"]["pool"] = "условное допущение"
                data["_src"]["pool"] = (
                    f"Предварительный сценарий: вся когорта мГЧРПЖ, "
                    f'{pool_estimate["territory"]}, {pool_estimate["year"]}. '
                    f"Источник: оценка GigaChat, {estimates_path.name}. "
                    "Источник и период показателя требуют проверки; "
                    f"применимость всей когорты для {name} не подтверждена."
                )
            workbook = result / filename
            build(workbook, data)
            previous = previous_dir / filename if previous_dir else None
            if previous is not None and previous.exists():
                preserve_manual_workbook(workbook, previous)
                preserved += 1
            book = load_workbook(workbook)
            try:
                linked = add_competitors(book, output, mol_id, cohorts, competitors, previous)
                add_pack_calculations(book, output, pack_directory, mol_id, cohorts, cohort_labels)
                book.save(workbook)
            finally:
                book.close()
            linked_cohorts += linked
            linked_drafts += bool(linked)
            filled = sum(spec[0] != "sec" and spec[0] in data for spec in SPEC)
            confirmed = [row for row in cohorts.values() if row["status"] == "confirmed"]
            sheet.append([
                name, mol_id, filename, len(rows), len(confirmed),
                sum(bool(row["reviewer"] and row["reviewed_at"]) for row in confirmed),
                sum(row[10] == "estimate" for row in rows), filled, field_count, filled / field_count,
                linked,
            ])
            sheet.cell(sheet.max_row, 10).number_format = "0.0%"
        sheet.freeze_panes = "B2"
        sheet.auto_filter.ref = sheet.dimensions
        for column in sheet.columns:
            sheet.column_dimensions[column[0].column_letter].width = max(18, len(column[0].value) + 3)
        metrics.save(result / "dossier_metrics.xlsx")
        result.rename(output)
    update_metrics(output.parent, "Dossiers", [
        ("Draft workbooks", len(grouped), output.name),
        ("Previous workbooks preserved", preserved, output.name),
        ("Drafts with competitor data", linked_drafts, output.name),
        ("Cohorts with competitor data", linked_cohorts, output.name),
        ("Unreadable competitor runs", skipped, output.name),
    ])
    return len(grouped)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cohort-map", required=True, type=Path)
    parser.add_argument("--estimates", type=Path)
    parser.add_argument("--dossier-input", type=Path, help="Каталог ранее заполненных карточек")
    parser.add_argument("--competitor-runs", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--out", required=True, type=Path, help="Новый каталог досье и метрик")
    args = parser.parse_args()
    if args.dossier_input and not args.dossier_input.is_dir():
        parser.error(f"Каталог карточек не найден: {args.dossier_input}")
    if args.out.exists():
        parser.error(f"Каталог уже существует: {args.out}")
    try:
        profile_path = args.config or args.cohort_map.with_name("run_profile.json")
        config = json.loads(profile_path.read_text(encoding="utf-8-sig")) if (
            args.config or profile_path.is_file()
        ) else {}
        count = assemble(args.cohort_map, args.estimates, args.out.resolve(),
                         args.competitor_runs, config, args.dossier_input)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Ошибка сборки досье: {error}\n")
    print(f"Сформировано досье: {count}. Каталог {args.out}")


if __name__ == "__main__":
    main()
