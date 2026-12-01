from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import Any

import pandas as pd

REQUIRED_COLUMNS = [
    "year", "country", "region", "icd10_code", "mondo_id", "disease_label",
    "metric_code", "metric_label", "value", "unit", "source_title", "source_url",
    "source_page", "source_table", "data_status", "notes",
]

METRIC_PRIORITY = [
    "patients_under_observation_end_year",
    "newly_registered_patients",
    "patients_under_observation_5y_plus",
    "prevalence_per_100k",
]


def normalize_epidemiology(df: pd.DataFrame) -> pd.DataFrame:
    missing = [column for column in REQUIRED_COLUMNS if column not in df.columns]
    if missing:
        raise ValueError("Missing required columns: " + ", ".join(missing))
    result = df.copy()
    result["year"] = pd.to_numeric(result["year"], errors="coerce")
    result["value"] = pd.to_numeric(result["value"], errors="coerce")
    result = result.dropna(subset=["year", "value"])
    result["year"] = result["year"].astype(int)
    for column in REQUIRED_COLUMNS:
        if column not in ("year", "value"):
            result[column] = result[column].fillna("").astype(str).str.strip()
    result["mondo_id"] = result["mondo_id"].str.upper()
    result["icd10_code"] = result["icd10_code"].str.upper().str.replace(" ", "", regex=False)
    return result


def read_epidemiology_upload(filename: str, file_bytes: bytes) -> pd.DataFrame:
    buffer = BytesIO(file_bytes)
    if filename.lower().endswith(".xlsx"):
        frame = pd.read_excel(buffer)
    else:
        frame = pd.read_csv(buffer)
    return normalize_epidemiology(frame)


def load_default_epidemiology() -> pd.DataFrame:
    path = Path(__file__).resolve().parents[1] / "data" / "epidemiology_ru.csv"
    return normalize_epidemiology(pd.read_csv(path))


def get_disease_records(
    df: pd.DataFrame,
    mondo_id: str,
    icd10_codes: list[str] | None = None,
) -> pd.DataFrame:
    if df.empty:
        return df.copy()
    by_mondo = df[df["mondo_id"].str.upper() == (mondo_id or "").upper()]
    if not by_mondo.empty:
        return by_mondo.copy()
    codes = {str(code).upper().replace(" ", "") for code in (icd10_codes or [])}
    if codes:
        return df[df["icd10_code"].isin(codes)].copy()
    return df.iloc[0:0].copy()


def latest_year(records: pd.DataFrame) -> int | None:
    if records.empty:
        return None
    return int(records["year"].max())


def default_metric(records: pd.DataFrame) -> str | None:
    available = set(records["metric_code"].tolist())
    for metric in METRIC_PRIORITY:
        if metric in available:
            return metric
    return sorted(available)[0] if available else None
