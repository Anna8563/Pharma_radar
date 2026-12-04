from __future__ import annotations

import re
import unicodedata


def normalize_text(value: str | None) -> str:
    if not value:
        return ""
    value = unicodedata.normalize("NFKC", str(value)).casefold()
    value = re.sub(r"[^\w]+", " ", value, flags=re.UNICODE)
    return re.sub(r"\s+", " ", value).strip()


def compact_text(value: str | None) -> str:
    return normalize_text(value).replace(" ", "")


def unique_clean(values: list[str] | None) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values or []:
        cleaned = str(value).strip()
        key = normalize_text(cleaned)
        if cleaned and key and key not in seen:
            result.append(cleaned)
            seen.add(key)
    return result
