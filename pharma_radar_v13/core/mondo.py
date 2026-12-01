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

    def get_direct_parents(self, mondo_id: str, rows: int = 50) -> list[dict[str, Any]]:
        """Return direct MONDO is_a parents for a concept using OLS4."""
        params = {"id": mondo_id, "size": rows}
        url = "https://www.ebi.ac.uk/ols4/api/ontologies/mondo/parents"
        try:
            response = self.session.get(url, params=params, timeout=self.timeout)
            response.raise_for_status()
            payload = response.json()
        except requests.RequestException as exc:
            raise MondoLookupError(f"OLS4 hierarchy request failed for '{mondo_id}': {exc}") from exc
        except ValueError as exc:
            raise MondoLookupError(f"OLS4 returned invalid hierarchy JSON for '{mondo_id}'") from exc

        terms = []
        if isinstance(payload, dict):
            embedded = payload.get("_embedded") or {}
            terms = embedded.get("terms") or []
            if not terms and isinstance(payload.get("response"), dict):
                terms = payload["response"].get("docs") or []
        return self._normalize_terms([item for item in terms if isinstance(item, dict)])

    def get_ancestor_graph(
        self, target_mondo_ids: list[str], max_depth: int = 6, max_nodes: int = 180
    ) -> dict[str, Any]:
        """Fetch direct is_a parents recursively, retaining multiple-parent DAG structure."""
        root_id = "MONDO:0000001"
        nodes: dict[str, dict[str, Any]] = {
            root_id: {
                "id": f"mondo:{root_id.replace(':', '_')}",
                "type": "ontology_root",
                "mondo_id": root_id,
                "label": "disease",
                "definition": "Root disease concept in MONDO.",
                "is_target": False,
                "depth": 0,
            }
        }
        edges: dict[tuple[str, str], dict[str, Any]] = {}
        visited_depth: dict[str, int] = {}
        queue: list[tuple[str, int]] = [(str(item), 0) for item in target_mondo_ids if item]
        target_set = {str(item) for item in target_mondo_ids if item}
        errors: list[str] = []

        while queue and len(nodes) < max_nodes:
            current_id, depth = queue.pop(0)
            if current_id in visited_depth and visited_depth[current_id] <= depth:
                continue
            visited_depth[current_id] = depth

            if current_id not in nodes:
                nodes[current_id] = {
                    "id": f"mondo:{current_id.replace(':', '_')}",
                    "type": "target_disease_group" if current_id in target_set else "hierarchy_category",
                    "mondo_id": current_id,
                    "label": current_id,
                    "definition": None,
                    "is_target": current_id in target_set,
                    "depth": None,
                }
            if current_id == root_id:
                continue
            if depth >= max_depth:
                # Connect the truncated branch to the visual root with a clearly
                # marked non-ontology edge; do not pretend it is an is_a relation.
                edges[(root_id, current_id)] = {
                    "id": f"edge:root_of_depth_limit_{current_id.replace(':', '_')}",
                    "source": nodes[root_id]["id"],
                    "target": nodes[current_id]["id"],
                    "type": "ROOT_OF",
                    "synthetic_visual_root": True,
                    "reason": "display_depth_limit",
                }
                continue
            try:
                parents = self.get_direct_parents(current_id)
            except MondoLookupError as exc:
                errors.append(str(exc))
                continue

            mondo_parents = [parent for parent in parents if parent.get("mondo_id")]
            if not mondo_parents and current_id != root_id:
                # A visual connection only; never label this synthetic edge as is_a.
                edges[(root_id, current_id)] = {
                    "id": f"edge:root_of_{current_id.replace(':', '_')}",
                    "source": nodes[root_id]["id"],
                    "target": nodes[current_id]["id"],
                    "type": "ROOT_OF",
                    "synthetic_visual_root": True,
                }
            for parent in mondo_parents:
                parent_id = parent["mondo_id"]
                if parent_id not in nodes:
                    nodes[parent_id] = {
                        "id": f"mondo:{parent_id.replace(':', '_')}",
                        "type": "ontology_root" if parent_id == root_id else "hierarchy_category",
                        "mondo_id": parent_id,
                        "label": parent.get("label") or parent_id,
                        "definition": parent.get("definition"),
                        "synonyms": parent.get("synonyms", []),
                        "is_target": parent_id in target_set,
                        "depth": None,
                    }
                else:
                    if nodes[parent_id].get("label") == parent_id and parent.get("label"):
                        nodes[parent_id]["label"] = parent["label"]
                        nodes[parent_id]["definition"] = parent.get("definition")
                edges[(parent_id, current_id)] = {
                    "id": f"edge:is_a_{parent_id.replace(':', '_')}_{current_id.replace(':', '_')}",
                    "source": nodes[parent_id]["id"],
                    "target": nodes[current_id]["id"],
                    "type": "IS_A",
                    "synthetic_visual_root": False,
                }
                if parent_id not in visited_depth and parent_id != root_id:
                    queue.append((parent_id, depth + 1))

        # Compute a display depth from the MONDO disease root. Multiple parents are retained.
        child_edges = [(edge["source"], edge["target"]) for edge in edges.values() if edge["type"] == "IS_A"]
        root_node_id = nodes[root_id]["id"]
        depth_by_node = {root_node_id: 0}
        for _ in range(max_depth + 2):
            changed = False
            for source, target in child_edges:
                if source in depth_by_node:
                    candidate_depth = depth_by_node[source] + 1
                    if target not in depth_by_node or candidate_depth < depth_by_node[target]:
                        depth_by_node[target] = candidate_depth
                        changed = True
            if not changed:
                break
        for mondo_id, node in nodes.items():
            node["depth"] = depth_by_node.get(node["id"], visited_depth.get(mondo_id, max_depth) + 1)
            if mondo_id in target_set:
                node["type"] = "target_disease_group"
                node["is_target"] = True
        return {"nodes": list(nodes.values()), "edges": list(edges.values()), "root_mondo_id": root_id, "errors": errors}

    def validate_mondo_id(self, mondo_id: str) -> bool:
        """Check that an exact MONDO identifier is present in OLS results."""
        if not re.fullmatch(r"MONDO:\d{7}", str(mondo_id or "").upper().strip()):
            return False
        terms = self._request_terms(str(mondo_id).upper().strip(), rows=10, exact=True)
        return any(item.get("mondo_id") == str(mondo_id).upper().strip() for item in self._normalize_terms(terms))
