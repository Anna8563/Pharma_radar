"""Record metrics alongside pipeline outputs."""

import csv
import json
from collections import Counter
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from warnings import warn

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font


DEFAULT_RUN_DIR = Path(__file__).resolve().parent / "runs" / "current"


def update_metrics(directory, stage, metrics):
    path = Path(directory) / "pipeline_metrics.xlsx"
    pending = path.with_name("pipeline_metrics.pending.xlsx")
    source = pending if pending.exists() else path
    temp = None
    try:
        book = load_workbook(source) if source.exists() else Workbook()
        sheet = book["Pipeline metrics"] if source.exists() else book.active
        sheet.title = "Pipeline metrics"
        records = [
            row for row in list(sheet.values)[1:]
            if len(row) == 5 and row[0] != stage and row[0] is not None
        ]
        sheet.delete_rows(1, sheet.max_row)
        sheet.append(("Stage", "Metric", "Value", "Source", "Updated"))
        for row in records:
            sheet.append(row)
        updated = datetime.now().astimezone().isoformat(timespec="seconds")
        for metric, value, source in metrics:
            sheet.append((stage, metric, value, source, updated))
        if "Patient estimates" in book:
            del book["Patient estimates"]
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        for column, width in zip("ABCDE", (20, 35, 13, 35, 30)):
            sheet.column_dimensions[column].width = width
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        with NamedTemporaryFile(dir=path.parent, suffix=".xlsx", delete=False) as handle:
            temp = Path(handle.name)
        book.save(temp)
        book.close()
        try:
            temp.replace(path)
        except PermissionError:
            temp.replace(pending)
            warn(f"Close {path.name} in Excel. Updated metrics saved in {pending.name}.", stacklevel=2)
        else:
            pending.unlink(missing_ok=True)
    except OSError as error:
        warn(f"Could not update {path}: {error}", stacklevel=2)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def update_cohort_metrics(path, rows):
    confirmed = [row for row in rows if row["status"].strip().casefold() == "confirmed"]
    update_metrics(path.parent, "Cohort map", [
        ("Molecules in cohort map", len({row["molecule"] for row in rows}), path.name),
        ("Molecule-cohort rows", len(rows), path.name),
        ("Confirmed rows", len(confirmed), path.name),
        ("Unique confirmed cohorts", len({row["cohort_id"] for row in confirmed}), path.name),
    ])


def update_patient_metrics(cohort_map, output, report):
    with cohort_map.open(encoding="utf-8-sig", newline="") as handle:
        update_cohort_metrics(cohort_map, list(csv.DictReader(handle, delimiter=";")))
    cohorts = report["cohorts"]
    metrics = [("Cohorts processed", len(cohorts), output.name)]
    for method, statuses in (
        ("tables", ("found", "no_exact_match")),
        ("gigachat", ("estimate", "insufficient_data", "error")),
    ):
        counts = Counter(row[method]["status"] for row in cohorts if method in row)
        if counts:
            metrics.extend((f"{method}: {status}", counts[status], output.name) for status in statuses)
    update_metrics(output.parent, "Patient estimates", metrics)


def update_pack_metrics(directory):
    counts = Counter()
    calculated_presentations = 0
    statuses = ("calculated_from_extracted_regimen", "insufficient_evidence", "source_error")
    for path in directory.glob("MOL-*__*.json"):
        try:
            result = json.loads(path.read_text(encoding="utf-8"))
            status = result["status"]
            presentations = result.get("presentations", [])
            if status not in statuses or not isinstance(presentations, list):
                raise ValueError("Unexpected pack calculation structure")
            calculated_presentations += sum(row.get("status") == "calculated" for row in presentations)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            counts["unreadable_result"] += 1
        else:
            counts[status] += 1
    source = directory.name
    update_metrics(directory.parent, "Pack calculations", [
        ("Pairs with saved results", sum(counts.values()), source),
        ("Calculated pairs", counts["calculated_from_extracted_regimen"], source),
        ("Calculated presentations", calculated_presentations, source),
        ("Insufficient evidence", counts["insufficient_evidence"], source),
        ("Source errors", counts["source_error"], source),
        ("Unreadable results", counts["unreadable_result"], source),
    ])
