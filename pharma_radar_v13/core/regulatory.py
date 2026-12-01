from __future__ import annotations

from io import BytesIO
from typing import Any

import pandas as pd

from .text_utils import normalize_text

REGULATORY_COLUMNS = [
    "molecule_terms", "raw_indication", "mondo_id", "country", "regulator",
    "approval_date", "source_title", "source_url", "verification_status", "notes",
]


def normalize_regulatory_registry(frame: pd.DataFrame) -> pd.DataFrame:
    missing = [column for column in REGULATORY_COLUMNS if column not in frame.columns]
    if missing:
        raise ValueError("В реестре регистраций отсутствуют столбцы: " + ", ".join(missing))
    result = frame.copy()
    for column in REGULATORY_COLUMNS:
        result[column] = result[column].fillna("").astype(str).str.strip()
    result["mondo_id"] = result["mondo_id"].str.upper()
    return result


def read_regulatory_upload(filename: str, file_bytes: bytes) -> pd.DataFrame:
    buffer = BytesIO(file_bytes)
    if filename.lower().endswith(".xlsx"):
        frame = pd.read_excel(buffer)
    else:
        frame = pd.read_csv(buffer)
    return normalize_regulatory_registry(frame)


def _molecule_terms(value: str) -> list[str]:
    return [normalize_text(item) for item in str(value or "").replace(",", ";").split(";") if normalize_text(item)]


def get_verified_approvals(
    frame: pd.DataFrame,
    molecule: str,
    aliases: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Only explicitly verified, source-linked registry rows count as approved indications."""
    if frame is None or frame.empty:
        return []
    names = {normalize_text(molecule), *(normalize_text(item) for item in (aliases or []))}
    names.discard("")
    approved = []
    for row in frame.to_dict(orient="records"):
        terms = set(_molecule_terms(row.get("molecule_terms", "")))
        if not (terms & names):
            continue
        if str(row.get("verification_status", "")).casefold() not in {"verified", "проверено", "true", "yes"}:
            continue
        mondo_id = str(row.get("mondo_id", "")).upper().strip()
        if not mondo_id.startswith("MONDO:") or not str(row.get("source_url", "")).startswith("http"):
            continue
        approved.append({
            "molecule_terms": row.get("molecule_terms"),
            "raw_indication": row.get("raw_indication"),
            "mondo_id": mondo_id,
            "country": row.get("country"),
            "regulator": row.get("regulator"),
            "approval_date": row.get("approval_date"),
            "source_title": row.get("source_title"),
            "source_url": row.get("source_url"),
            "verification_status": "verified",
            "notes": row.get("notes"),
            "evidence_level": "A",
            "evidence_label": "Зарегистрированное показание",
            "requires_expert_review": False,
        })
    return approved


def empty_regulatory_template() -> pd.DataFrame:
    return pd.DataFrame(columns=REGULATORY_COLUMNS)
