from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .text_utils import normalize_text
from .condition_classifier import condition_search_terms

OLS_SEARCH_URL = "https://www.ebi.ac.uk/ols4/api/search"


class MondoLookupError(RuntimeError):
    pass


def extract_mondo_id(term: dict[str, Any]) -> str | None:
    """Extract MONDO CURIE from OLS fields; OLS may return empty obo_id."""
    for value in (term.get("obo_id"), term.get("short_form"), term.get("iri")):
        if not value:
            continue
        match = re.search(r"MONDO[:_](\d{7})", str(value), flags=re.IGNORECASE)
        if match:
            return f"MONDO:{match.group(1)}"
    return None


def _term_synonyms(term: dict[str, Any]) -> list[str]:
    synonyms = term.get("synonyms") or term.get("synonym") or []
    if isinstance(synonyms, str):
        return [synonyms]
    result = []
    for item in synonyms:
        if isinstance(item, dict):
            value = item.get("value") or item.get("label") or item.get("literal")
            if value:
                result.append(str(value))
        elif item:
            result.append(str(item))
    return result


def _score(query: str, term: dict[str, Any]) -> tuple[float, str]:
    q = normalize_text(query)
    label = normalize_text(term.get("label", ""))
    synonyms = [normalize_text(item) for item in _term_synonyms(term)]
    if q and q == label:
        return 1.0, "exact_label"
    if q and q in synonyms:
        return 1.0, "exact_synonym"
    best = SequenceMatcher(None, q, label).ratio() if q else 0.0
    for synonym in synonyms:
        best = max(best, SequenceMatcher(None, q, synonym).ratio())
    return round(best, 3), "fuzzy_suggestion"


class MondoClient:
    def __init__(self, timeout: int = 30):
        self.timeout = timeout
        self.session = requests.Session()
        retry = Retry(
            total=2,
            connect=2,
            read=2,
            backoff_factor=0.6,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset(["GET"]),
            respect_retry_after_header=True,
        )
        self.session.mount("https://", HTTPAdapter(max_retries=retry))
        self.session.headers.update({"User-Agent": "PharmaRadar-ClinicalPopulationExplorer/1.1"})

    def _request_terms(self, condition: str, rows: int, exact: bool, imported_fallback: bool = False) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "q": condition,
            "ontology": "mondo",
            "type": "class",
            "queryFields": "label,synonym",
            "fieldList": "iri,label,short_form,obo_id,description,is_obsolete",
            "rows": rows,
            "obsoletes": "false",
        }
        if exact:
            params["exact"] = "true"
        # OLS4 had a MONDO indexing issue in 2026 where imported=false returned
        # terms while the default/native filter could return no hits. This is a
        # defensive fallback; it does not weaken the exact-match decision.
        if imported_fallback:
            params["imported"] = "false"
        try:
            response = self.session.get(OLS_SEARCH_URL, params=params, timeout=self.timeout)
            response.raise_for_status()
        except requests.RequestException as exc:
            raise MondoLookupError(f"OLS4 request failed for '{condition}': {exc}") from exc
        try:
            payload = response.json()
        except ValueError as exc:
            raise MondoLookupError(f"OLS4 returned invalid JSON for '{condition}'") from exc

        if isinstance(payload, dict):
            # /api/search returns Solr documents. Also accept HAL term lists.
            if "response" in payload:
                section, field = payload["response"], "docs"
            else:
                section, field = payload.get("_embedded"), "terms"
            if isinstance(section, dict):
                terms = section.get(field)
                if isinstance(terms, list) and all(isinstance(term, dict) for term in terms):
                    return terms
        raise MondoLookupError(f"OLS4 returned an unexpected search response for '{condition}'")

    @staticmethod
    def _normalize_terms(terms: list[dict[str, Any]]) -> list[dict[str, Any]]:
        unique: dict[str, dict[str, Any]] = {}
        for term in terms:
            mondo_id = extract_mondo_id(term)
            if not mondo_id:
                continue
            item = {
                "mondo_id": mondo_id,
                "label": term.get("label"),
                "definition": term.get("description"),
                "synonyms": _term_synonyms(term),
                "iri": term.get("iri"),
                "is_obsolete": bool(term.get("is_obsolete", False)),
            }
            existing = unique.get(mondo_id)
            if existing is None or (not existing.get("definition") and item.get("definition")):
                unique[mondo_id] = item
        return list(unique.values())

    def search(self, condition: str, rows: int = 12) -> dict[str, Any]:
        # Search the original ClinicalTrials.gov term and a small explicit list
        # of safe abbreviation/spelling expansions. The original term is never
        # overwritten in the graph or evidence export.
        query_terms = condition_search_terms(condition)
        exact_terms: list[dict[str, Any]] = []
        search_terms: list[dict[str, Any]] = []
        exact_query_by_id: dict[str, str] = {}

        for query_term in query_terms:
            found_exact = self._request_terms(query_term, rows=max(rows, 10), exact=True)
            found_search = self._request_terms(query_term, rows=rows, exact=False)

            # Only use the OLS imported=false compatibility fallback when both
            # standard searches return no terms. This avoids doubling requests
            # for every ordinary no-exact-match condition.
            if not found_exact and not found_search:
                found_exact = self._request_terms(
                    query_term, rows=max(rows, 10), exact=True, imported_fallback=True
                )
                found_search = self._request_terms(
                    query_term, rows=rows, exact=False, imported_fallback=True
                )

            for term in found_exact:
                mondo_id = extract_mondo_id(term)
                if mondo_id:
                    exact_terms.append(term)
                    exact_query_by_id.setdefault(mondo_id, query_term)
            search_terms.extend(found_search)

        exact_items = self._normalize_terms(exact_terms)
        search_items = self._normalize_terms(search_terms)
        query_norm = normalize_text(condition)
        exact_ids = {item["mondo_id"] for item in exact_items}
        ranked: list[dict[str, Any]] = []
        by_id = {item["mondo_id"]: item for item in search_items}
        for item in exact_items:
            by_id.setdefault(item["mondo_id"], item)

        for item in by_id.values():
            score, match_type = _score(condition, item)
            if item["mondo_id"] in exact_ids:
                matched_query = exact_query_by_id.get(item["mondo_id"], condition)
                if normalize_text(item.get("label")) == query_norm:
                    match_type = "exact_label"
                elif normalize_text(matched_query) != query_norm:
                    match_type = "known_alias_exact"
                else:
                    match_type = "exact_synonym"
                score = 1.0
                item["matched_query"] = matched_query
            item["score"] = score
            item["match_type"] = match_type
            ranked.append(item)

        ranked.sort(key=lambda item: (item["score"], item.get("label") or ""), reverse=True)
        exact = [item for item in ranked if item["mondo_id"] in exact_ids]
        if len(exact) == 1:
            status, selected, candidates = "exact_match", exact[0], exact
        elif len(exact) > 1:
            status, selected, candidates = "ambiguous_exact_matches", None, exact
        elif ranked and ranked[0]["score"] >= 0.62:
            status, selected, candidates = "needs_manual_review", None, ranked[:rows]
        else:
            status, selected, candidates = "unmapped", None, ranked[:rows]

        return {
            "raw_condition": condition,
            "mapping_status": status,
            "selected": selected,
            "candidates": candidates,
            "query_terms_used": query_terms,
            "mapping_method": "OLS4 MONDO exact label/synonym search first; explicit abbreviation/spelling expansions; fuzzy candidates are suggestions only",
            "ols_exact_candidate_count": len(exact),
        }
