from __future__ import annotations

from datetime import datetime
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .text_utils import compact_text, normalize_text, unique_clean

API_URL = "https://clinicaltrials.gov/api/v2/studies"


class ClinicalTrialsError(RuntimeError):
    pass


def _contains_alias(candidate: str, alias: str) -> bool:
    candidate_norm = normalize_text(candidate)
    alias_norm = normalize_text(alias)
    if not candidate_norm or not alias_norm:
        return False
    if candidate_norm == alias_norm:
        return True
    if compact_text(candidate) == compact_text(alias):
        return True
    return f" {alias_norm} " in f" {candidate_norm} "


def match_interventions(interventions: list[dict[str, Any]], aliases: list[str]) -> list[dict[str, Any]]:
    """Match intervention names and registered otherNames, not arbitrary free text."""
    matches: list[dict[str, Any]] = []
    for intervention in interventions or []:
        name = intervention.get("name") or ""
        other_names = intervention.get("otherNames") or []
        if isinstance(other_names, str):
            other_names = [other_names]
        matched_aliases: list[str] = []
        for alias in aliases:
            if any(_contains_alias(str(candidate), alias) for candidate in [name, *other_names]):
                matched_aliases.append(alias)
        if matched_aliases:
            matches.append({
                "name": name,
                "type": intervention.get("type"),
                "other_names": other_names,
                "matched_aliases": unique_clean(matched_aliases),
                "arm_group_labels": intervention.get("armGroupLabels") or [],
                "description": intervention.get("description") or "",
            })
    return matches


def _date_value(struct: dict[str, Any] | None) -> str | None:
    if not isinstance(struct, dict):
        return None
    return struct.get("date")


def _clean_measurement(measurement: dict[str, Any]) -> dict[str, Any]:
    keep = (
        "groupId", "value", "spread", "lowerLimit", "upperLimit", "comment",
        "title", "units", "counts", "denomCount", "denomUnits",
    )
    return {key: measurement.get(key) for key in keep if measurement.get(key) not in (None, "")}


def _compact_outcome_measure(measure: dict[str, Any], index: int) -> dict[str, Any]:
    groups = measure.get("groups") or []
    compact_groups = [
        {key: group.get(key) for key in ("id", "title", "description") if group.get(key) not in (None, "")}
        for group in groups if isinstance(group, dict)
    ]
    classes = []
    for class_index, outcome_class in enumerate(measure.get("classes") or []):
        if not isinstance(outcome_class, dict):
            continue
        categories = []
        for category in outcome_class.get("categories") or []:
            if not isinstance(category, dict):
                continue
            categories.append({
                "title": category.get("title"),
                "measurements": [
                    _clean_measurement(item)
                    for item in (category.get("measurements") or [])
                    if isinstance(item, dict)
                ],
            })
        classes.append({"title": outcome_class.get("title"), "categories": categories})

    analyses = []
    for analysis in measure.get("analyses") or []:
        if not isinstance(analysis, dict):
            continue
        keep = (
            "groupIds", "groupDescription", "nonInferiorityType", "pValue", "pValueComment",
            "statisticalMethod", "statisticalComment", "paramType", "paramValue",
            "dispersionType", "ciPct", "ciLowerLimit", "ciUpperLimit", "ciNumSides",
            "ciLowerLimitComment", "ciUpperLimitComment", "ciOtherNumSides",
            "ciOtherLowerLimit", "ciOtherUpperLimit", "ciOtherComment", "method",
            "methodDescription", "estimateComment",
        )
        analyses.append({key: analysis.get(key) for key in keep if analysis.get(key) not in (None, "")})

    has_measurement_value = any(
        measurement.get("value") not in (None, "")
        or measurement.get("lowerLimit") not in (None, "")
        or measurement.get("upperLimit") not in (None, "")
        for outcome_class in classes
        for category in (outcome_class.get("categories") or [])
        for measurement in (category.get("measurements") or [])
        if isinstance(measurement, dict)
    )
    has_analysis_value = any(
        analysis.get("pValue") not in (None, "")
        or analysis.get("paramValue") not in (None, "")
        or analysis.get("ciLowerLimit") not in (None, "")
        or analysis.get("ciUpperLimit") not in (None, "")
        for analysis in analyses
    )
    return {
        "outcome_id": f"OM_{index + 1}",
        "type": measure.get("type") or "NOT_SPECIFIED",
        "title": measure.get("title") or "",
        "description": measure.get("description") or "",
        "time_frame": measure.get("timeFrame") or "",
        "param_type": measure.get("paramType"),
        "dispersion_type": measure.get("dispersionType"),
        "unit_of_measure": measure.get("unitOfMeasure"),
        "groups": compact_groups,
        "classes": classes,
        "analyses": analyses,
        "has_numeric_results": bool(has_measurement_value or has_analysis_value),
    }


def extract_results(study: dict[str, Any]) -> dict[str, Any]:
    results_section = study.get("resultsSection") or {}
    outcome_module = results_section.get("outcomeMeasuresModule") or {}
    outcomes_raw = outcome_module.get("outcomeMeasures") or []
    outcomes = [
        _compact_outcome_measure(item, index)
        for index, item in enumerate(outcomes_raw)
        if isinstance(item, dict)
    ]
    participant_flow = results_section.get("participantFlowModule") or {}
    references_module = (study.get("protocolSection", {}) or {}).get("referencesModule", {}) or {}
    references = []
    for reference in references_module.get("references", []) or []:
        if not isinstance(reference, dict):
            continue
        references.append({
            "pmid": reference.get("pmid"),
            "citation": reference.get("citation"),
            "type": reference.get("type"),
            "url": f"https://pubmed.ncbi.nlm.nih.gov/{reference.get('pmid')}/" if reference.get("pmid") else None,
        })
    return {
        "has_results": bool(study.get("hasResults") or results_section),
        "outcomes": outcomes,
        "outcome_count": len(outcomes),
        "outcomes_with_data": sum(1 for item in outcomes if item.get("has_numeric_results")),
        "participant_flow_available": bool(participant_flow),
        "references": references,
    }


def parse_study(study: dict[str, Any], matched_interventions: list[dict[str, Any]], query_terms: list[str]) -> dict[str, Any]:
    protocol = study.get("protocolSection", {}) or {}
    identification = protocol.get("identificationModule", {}) or {}
    status = protocol.get("statusModule", {}) or {}
    design = protocol.get("designModule", {}) or {}
    conditions = (protocol.get("conditionsModule", {}) or {}).get("conditions", []) or []
    eligibility = protocol.get("eligibilityModule", {}) or {}
    intervention_module = protocol.get("armsInterventionsModule", {}) or {}
    sponsor_module = protocol.get("sponsorCollaboratorsModule", {}) or {}
    locations_module = protocol.get("contactsLocationsModule", {}) or {}
    description_module = protocol.get("descriptionModule", {}) or {}
    outcomes_module = protocol.get("outcomesModule", {}) or {}

    locations = locations_module.get("locations", []) or []
    countries = sorted({
        str(location.get("country")).strip()
        for location in locations if location.get("country")
    })
    phases = [str(phase) for phase in (design.get("phases", []) or []) if phase] or ["Not specified"]
    nct_id = identification.get("nctId") or study.get("studyId")
    first_posted = _date_value(status.get("studyFirstPostDateStruct"))
    last_update = _date_value(status.get("studyLastUpdatePostDateStruct"))
    start_date = _date_value(status.get("startDateStruct"))
    try:
        first_posted_year = int(first_posted[:4]) if first_posted else None
    except (TypeError, ValueError):
        first_posted_year = None
    lead_sponsor = sponsor_module.get("leadSponsor", {}) or {}

    primary_outcomes = outcomes_module.get("primaryOutcomes", []) or []
    secondary_outcomes = outcomes_module.get("secondaryOutcomes", []) or []
    protocol_outcomes = []
    for kind, entries in (("PRIMARY", primary_outcomes), ("SECONDARY", secondary_outcomes)):
        for item in entries:
            if isinstance(item, dict):
                protocol_outcomes.append({
                    "type": kind,
                    "measure": item.get("measure"),
                    "description": item.get("description"),
                    "time_frame": item.get("timeFrame"),
                })

    return {
        "nct_id": nct_id,
        "brief_title": identification.get("briefTitle") or nct_id,
        "official_title": identification.get("officialTitle"),
        "acronym": identification.get("acronym"),
        "brief_summary": description_module.get("briefSummary") or "",
        "detailed_description": description_module.get("detailedDescription") or "",
        "overall_status": status.get("overallStatus") or "Not specified",
        "study_type": design.get("studyType") or "Not specified",
        "phases": phases,
        "first_posted": first_posted,
        "first_posted_year": first_posted_year,
        "last_update_posted": last_update,
        "start_date": start_date,
        "completion_date": _date_value(status.get("completionDateStruct")),
        "conditions": [str(item).strip() for item in conditions if str(item).strip()],
        "eligibility_criteria": eligibility.get("eligibilityCriteria") or "",
        "eligibility_metadata": {
            "sex": eligibility.get("sex"),
            "minimum_age": eligibility.get("minimumAge"),
            "maximum_age": eligibility.get("maximumAge"),
            "healthy_volunteers": eligibility.get("healthyVolunteers"),
            "std_ages": eligibility.get("stdAges", []),
        },
        "interventions": intervention_module.get("interventions", []) or [],
        "matched_interventions": matched_interventions,
        "countries": countries,
        "locations": locations,
        "lead_sponsor": lead_sponsor.get("name"),
        "protocol_outcomes": protocol_outcomes,
        "results": extract_results(study),
        "has_results": bool(study.get("hasResults") or study.get("resultsSection")),
        "query_terms": query_terms,
        "source_url": f"https://clinicaltrials.gov/study/{nct_id}" if nct_id else None,
    }


class ClinicalTrialsClient:
    def __init__(self, timeout: int = 45):
        self.timeout = timeout
        self.session = requests.Session()
        retry = Retry(
            total=3, connect=3, read=3, backoff_factor=0.7,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset(["GET"]), respect_retry_after_header=True,
        )
        self.session.mount("https://", HTTPAdapter(max_retries=retry))
        self.session.headers.update({"User-Agent": "PharmaRadar-ClinicalPopulationExplorer/1.3"})

    def _search_term(self, term: str, page_size: int, max_pages: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        records: list[dict[str, Any]] = []
        page_token = None
        pages_read = 0
        while pages_read < max_pages:
            params: dict[str, Any] = {"query.intr": term, "format": "json", "pageSize": page_size}
            if page_token:
                params["pageToken"] = page_token
            try:
                response = self.session.get(API_URL, params=params, timeout=self.timeout)
                response.raise_for_status()
                payload = response.json()
            except requests.RequestException as exc:
                raise ClinicalTrialsError(f"ClinicalTrials.gov request failed for '{term}': {exc}") from exc
            except ValueError as exc:
                raise ClinicalTrialsError(f"ClinicalTrials.gov returned invalid JSON for '{term}'") from exc
            records.extend(payload.get("studies", []) or [])
            pages_read += 1
            page_token = payload.get("nextPageToken")
            if not page_token:
                break
        return records, {"query_term": term, "pages_read": pages_read, "records_returned": len(records)}

    def fetch_by_ids(self, ids, terms):
        studies, log = [], []
        for nct_id in ids:
            try:
                response = self.session.get(f"{API_URL}/{nct_id}", timeout=self.timeout)
                response.raise_for_status()
                record = response.json()
            except (requests.RequestException, ValueError) as exc:
                log.append({"query_term": nct_id, "pages_read": 0, "records_returned": 0,
                            "error": str(exc)})
                continue
            protocol = record.get("protocolSection") or {}
            interventions = (protocol.get("armsInterventionsModule") or {}).get("interventions") or []
            studies.append(parse_study(record, match_interventions(interventions, terms), [nct_id]))
            log.append({"query_term": nct_id, "pages_read": 1, "records_returned": 1})
        return studies, log, 0

    def search_molecule(
        self, molecule: str, aliases: list[str] | None = None,
        page_size: int = 100, max_pages: int = 3,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
        terms = unique_clean([molecule, *(aliases or [])])
        studies_by_id: dict[str, dict[str, Any]] = {}
        query_log: list[dict[str, Any]] = []
        for term in terms:
            records, log = self._search_term(term, page_size, max_pages)
            query_log.append(log)
            for record in records:
                protocol = record.get("protocolSection", {}) or {}
                nct_id = (protocol.get("identificationModule", {}) or {}).get("nctId")
                if not nct_id:
                    continue
                if nct_id not in studies_by_id:
                    studies_by_id[nct_id] = record
                    studies_by_id[nct_id]["_query_terms"] = [term]
                elif term not in studies_by_id[nct_id]["_query_terms"]:
                    studies_by_id[nct_id]["_query_terms"].append(term)

        matched: list[dict[str, Any]] = []
        unmatched_count = 0
        for record in studies_by_id.values():
            protocol = record.get("protocolSection", {}) or {}
            interventions = (protocol.get("armsInterventionsModule", {}) or {}).get("interventions", []) or []
            matches = match_interventions(interventions, terms)
            if not matches:
                unmatched_count += 1
                continue
            matched.append(parse_study(record, matches, record.get("_query_terms", [])))

        matched.sort(key=lambda item: (item.get("first_posted") or "", item.get("nct_id") or ""), reverse=True)
        return matched, query_log, unmatched_count
