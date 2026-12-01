from __future__ import annotations

import re
from typing import Any

from .text_utils import normalize_text

# Deterministic, auditable rules. These rules classify the *kind of Condition*;
# they do not decide whether a patient is eligible for a drug.
CATEGORY_LABELS_RU = {
    "disease_or_disorder": "Заболевание / расстройство",
    "symptom_or_sign": "Симптом / клинический признак",
    "procedure_or_intervention": "Процедура / вмешательство",
    "healthy_volunteer": "Здоровые добровольцы",
    "population_characteristic": "Характеристика популяции / возраст",
    "study_concept_or_outcome": "Концепция исследования / исход",
    "other_non_disease": "Другое не-заболевание",
    "unclassified": "Не классифицировано — нужна проверка",
}

NON_DISEASE_EXACT: dict[str, tuple[str, str]] = {
    "healthy": ("healthy_volunteer", "В названии прямо указано здоровое состояние."),
    "healthy males": ("healthy_volunteer", "Обозначена популяция здоровых мужчин."),
    "healthy male": ("healthy_volunteer", "Обозначена популяция здоровых мужчин."),
    "healthy volunteers": ("healthy_volunteer", "Обозначена популяция здоровых добровольцев."),
    "healthy subjects": ("healthy_volunteer", "Обозначена популяция здоровых участников."),
    "bioequivalence": ("study_concept_or_outcome", "Биоэквивалентность — характеристика исследования, а не заболевание."),
    "aging": ("population_characteristic", "Возрастной/биологический процесс, не самостоятельный диагноз в этом контексте."),
    "ageing": ("population_characteristic", "Возрастной/биологический процесс, не самостоятельный диагноз в этом контексте."),
    "development infant": ("population_characteristic", "Возрастная/этапная характеристика популяции."),
    "sexuality and reproductive issues": ("study_concept_or_outcome", "Широкая тематическая категория, а не конкретный диагноз."),
    "psychosocial effects of cancer and its treatment": ("study_concept_or_outcome", "Тематическая категория последствий лечения, а не конкретное заболевание."),
    "tanshinone iia sulfonate": ("other_non_disease", "Название вещества/соединения, а не заболевание."),
}

NON_DISEASE_PATTERNS: list[tuple[re.Pattern[str], str, str]] = [
    (re.compile(r"\b(exercise|exercises|training|pilates|physical activity)\b"), "procedure_or_intervention", "Указано упражнение или тренировочное вмешательство."),
    (re.compile(r"\b(surgery|surgical procedure|operation)\b"), "procedure_or_intervention", "Указана процедура или хирургическое вмешательство."),
    (re.compile(r"\b(bioequivalence|pharmacokinetic study)\b"), "study_concept_or_outcome", "Указана характеристика/цель исследования."),
    (re.compile(r"\bhealthy\b"), "healthy_volunteer", "Указана популяция здоровых добровольцев."),
]

SYMPTOM_EXACT: dict[str, str] = {
    "fatigue": "Указан симптом, а не самостоятельный диагноз.",
    "menstrual pain": "Указан болевой симптом; его нельзя автоматически приравнивать к диагнозу dysmenorrhea.",
    "fetal distress": "Указан клинический признак/состояние плода.",
    "intrapartum fetal distress": "Указан клинический признак/состояние плода во время родов.",
    "radiation toxicity": "Указана токсичность/нежелательное последствие лечения.",
}

# Known clinical disorders whose names do not necessarily contain words such as
# disease, cancer, syndrome, etc.
KNOWN_DISORDERS = {
    "erectile dysfunction",
    "impotence",
    "sexual dysfunction",
    "endothelial dysfunction",
    "urinary incontinence",
    "dysmenorrhea",
    "subfertility female",
    "infertility female",
    "peyronie disease",
    "impaired glucose tolerance",
    "metabolic syndrome",
    "copd",
    "tbi",
    "iugr",
    "cardiovascular diseases",
    "lung diseases",
    "prostatic neoplasms",
    "sickle cell anemia",
    "sickle cell anaemia",
    "recurrent pregnancy loss",
    "fetal growth restriction",
    "fetal growth retardation",
    "ventricular dysfunction left",
    "diabete mellitus",
}

DISEASE_TOKENS = re.compile(
    r"\b(cancer|carcinoma|neoplasm|tumou?r|fibrosis|hypertension|disease|disorders?|"
    r"syndrome|diabetes|endometriosis|fibroid|dysmenorrhea|alopecia|asphyxia|"
    r"encephalopathy|infarction|stroke|injur(?:y|ies)|incontinence|infertility|"
    r"subfertility|emphysema|dystrophy|obstruction|failure|angina|depression|"
    r"macroglobulinemia|concussion|artery disease|pulmonary disease|heart disease|anemia|anaemia|loss)\b"
)

# Small, explicit abbreviation/spelling dictionary used only to broaden OLS
# lookup. It never silently changes the source Condition shown to the user.
CONDITION_SEARCH_ALIASES: dict[str, list[str]] = {
    "copd": ["Chronic Obstructive Pulmonary Disease"],
    "tbi": ["Traumatic Brain Injury"],
    "iugr": ["Intrauterine Growth Restriction", "Fetal Growth Restriction"],
    "diabete mellitus": ["Diabetes Mellitus"],
    "prostatic neoplasms": ["Prostate Cancer"],
    "hypertension pulmonary artery": ["Pulmonary Arterial Hypertension"],
    "hypertension pulmonary": ["Pulmonary Hypertension"],
}


def condition_search_terms(condition: str) -> list[str]:
    normalized = normalize_text(condition)
    return [str(condition).strip(), *CONDITION_SEARCH_ALIASES.get(normalized, [])]


def classify_condition(condition: str) -> dict[str, Any]:
    """Classify a ClinicalTrials.gov Condition without using an LLM.

    Conservative rules are applied first. Unknown terms remain unclassified until
    MONDO mapping supplies additional evidence or a human reviews them.
    """
    raw = str(condition or "").strip()
    normalized = normalize_text(raw)

    if not normalized:
        return {
            "category": "unclassified",
            "category_label_ru": CATEGORY_LABELS_RU["unclassified"],
            "classification_status": "needs_review",
            "classification_method": "empty_value",
            "reason": "Пустое название Condition.",
        }

    if normalized in NON_DISEASE_EXACT:
        category, reason = NON_DISEASE_EXACT[normalized]
        return _result(category, "rule_exact", reason)

    if normalized in SYMPTOM_EXACT:
        return _result("symptom_or_sign", "rule_exact", SYMPTOM_EXACT[normalized])

    if normalized in KNOWN_DISORDERS:
        return _result("disease_or_disorder", "rule_exact", "Название соответствует известному клиническому расстройству." )

    for pattern, category, reason in NON_DISEASE_PATTERNS:
        if pattern.search(normalized):
            return _result(category, "rule_pattern", reason)

    # Some generic terms are not diagnoses even though they may occur in trial
    # Conditions. Keep them out of the disease graph pending a richer review.
    if normalized in {"development infant", "aging", "ageing", "healthy males", "healthy"}:
        return _result("population_characteristic", "rule_exact", "Характеристика популяции, а не диагноз.")

    if DISEASE_TOKENS.search(normalized):
        return _result("disease_or_disorder", "rule_pattern", "В названии присутствует термин, характерный для заболевания/расстройства; MONDO-сопоставление требуется отдельно.")

    if re.search(r"\b(pain|fatigue|distress|toxicity|symptom|weakness)\b", normalized):
        return _result("symptom_or_sign", "rule_pattern", "Название похоже на симптом, признак или нежелательное последствие.")

    return _result("unclassified", "rule_fallback", "Правила не позволяют надёжно определить тип понятия; требуется проверка.")


def finalize_classification(
    initial: dict[str, Any],
    mapping: dict[str, Any] | None,
) -> dict[str, Any]:
    """Use a selected MONDO disease concept as additional evidence.

    Explicit non-disease categories are never overridden by an ontology hit.
    """
    result = dict(initial or {})
    category = result.get("category", "unclassified")
    if category in {
        "healthy_volunteer", "population_characteristic", "procedure_or_intervention",
        "study_concept_or_outcome", "other_non_disease", "symptom_or_sign",
    }:
        result["classification_status"] = "excluded_from_disease_graph"
        return result

    if mapping and mapping.get("selected"):
        result.update({
            "category": "disease_or_disorder",
            "category_label_ru": CATEGORY_LABELS_RU["disease_or_disorder"],
            "classification_status": "classified_by_mondo",
            "classification_method": f"{result.get('classification_method', 'rule_fallback')}+mondo",
            "reason": "Найдено однозначное соответствие в MONDO; понятие включено в слой заболеваний.",
        })
    elif category == "disease_or_disorder":
        result["classification_status"] = "disease_unmapped"
    else:
        result["classification_status"] = "needs_review"
    return result


def _result(category: str, method: str, reason: str) -> dict[str, Any]:
    return {
        "category": category,
        "category_label_ru": CATEGORY_LABELS_RU[category],
        "classification_status": "classified_by_rule",
        "classification_method": method,
        "reason": reason,
    }
