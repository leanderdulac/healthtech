"""Motor oficial de risco de internação e elegibilidade (next2u-hospitalization-risk-v1).

Espelha exatamente RISK_ELIGIBILITY_BACKEND_CONTRACT.md (e a função pura da Web,
src/modules/risco). Puro: sem relógio, rede ou banco. O Core nunca aceita score
ou elegibilidade calculados pelo cliente; recebe só os fatos (risk_input).
"""

from __future__ import annotations

from typing import Any

RISK_RULE_VERSION = "next2u-hospitalization-risk-v1"

RISK_BOOLEAN_FIELDS: dict[str, str] = {
    "cognitive_disorder": "Transtorno cognitivo",
    "mental_disorder": "Transtorno mental",
    "heart_failure": "Insuficiência cardíaca",
    "hepatic_failure": "Insuficiência hepática",
    "active_neoplasm": "Neoplasia ativa",
    "neoplasm_under_treatment": "Neoplasia em tratamento",
    "copd": "DPOC",
    "chronic_kidney_disease": "Doença renal crônica",
    "uncontrolled_diabetes": "Diabetes descompensado",
    "coronary_artery_disease": "Doença coronariana",
    "reduced_mobility": "Mobilidade reduzida",
    "hospitalization_last_6_months": "Internação nos últimos 6 meses",
    "social_isolation": "Isolamento social",
    "lives_alone": "Mora sozinho",
    "no_capable_caregiver": "Sem cuidador capaz",
}
RISK_COUNT_FIELDS: dict[str, str] = {
    "active_disease_count": "Doenças ativas",
    "continuous_medication_count": "Medicamentos contínuos",
}
RISK_INPUT_FIELDS = tuple(RISK_COUNT_FIELDS) + tuple(RISK_BOOLEAN_FIELDS)

# (código, rótulo, pontos, tipo, campos, mínimo)
RISK_RULES: tuple[tuple[str, str, int, str, tuple[str, ...], int], ...] = (
    ("MULTIMORBIDITY", "Multimorbidade (3 ou mais doenças ativas)", 5, "count", ("active_disease_count",), 3),
    ("COGNITIVE_OR_MENTAL_DISORDER", "Transtorno cognitivo ou mental", 4, "any", ("cognitive_disorder", "mental_disorder"), 0),
    ("HEART_OR_HEPATIC_FAILURE", "Insuficiência cardíaca ou hepática", 4, "any", ("heart_failure", "hepatic_failure"), 0),
    ("ACTIVE_OR_TREATED_NEOPLASM", "Neoplasia ativa ou em tratamento", 3, "any", ("active_neoplasm", "neoplasm_under_treatment"), 0),
    ("COPD_OR_CHRONIC_KIDNEY_DISEASE", "DPOC ou doença renal crônica", 3, "any", ("copd", "chronic_kidney_disease"), 0),
    ("UNCONTROLLED_DIABETES_OR_CORONARY_DISEASE", "Diabetes descompensado ou doença coronariana", 2, "any",
     ("uncontrolled_diabetes", "coronary_artery_disease"), 0),
    ("REDUCED_MOBILITY", "Mobilidade reduzida", 1, "any", ("reduced_mobility",), 0),
    ("POLYPHARMACY", "Polifarmácia (mais de 5 medicamentos contínuos)", 2, "count", ("continuous_medication_count",), 6),
    ("RECENT_HOSPITALIZATION", "Internação nos últimos 6 meses", 3, "any", ("hospitalization_last_6_months",), 0),
    ("SOCIAL_VULNERABILITY", "Isolamento social, mora sozinho ou sem cuidador capaz", 3, "any",
     ("social_isolation", "lives_alone", "no_capable_caregiver"), 0),
)

# (máximo, faixa, elegibilidade, motivo)
RISK_BANDS = (
    (5, "LOW", "NOT_ELIGIBLE", "RISK_BELOW_ELIGIBILITY_THRESHOLD"),
    (10, "MODERATE", "NOT_ELIGIBLE", "RISK_BELOW_ELIGIBILITY_THRESHOLD"),
    (15, "HIGH", "ELIGIBLE", "HIGH_OR_CRITICAL_HOSPITALIZATION_RISK"),
    (None, "CRITICAL", "ELIGIBLE", "HIGH_OR_CRITICAL_HOSPITALIZATION_RISK"),
)

_MAX_SAFE_INT = 2**53 - 1


class RiskInputError(ValueError):
    """Fatos incompletos ou inválidos. A mensagem nunca repete o valor recebido."""


def validate_risk_input(value: Any) -> dict[str, Any]:
    """Todos os campos obrigatórios; contagens inteiras >= 0; fatos booleanos explícitos. Sem coerção."""
    if not isinstance(value, dict):
        raise RiskInputError("risk_input deve ser um objeto com os fatos completos")
    extra = set(value) - set(RISK_INPUT_FIELDS)
    if extra:
        raise RiskInputError("risk_input tem campo não previsto")
    out: dict[str, Any] = {}
    for field in RISK_COUNT_FIELDS:
        v = value.get(field)
        if field not in value or isinstance(v, bool) or not isinstance(v, int) or v < 0 or v > _MAX_SAFE_INT:
            raise RiskInputError(f"contagem inválida: {field}")
        out[field] = v
    for field in RISK_BOOLEAN_FIELDS:
        v = value.get(field)
        if field not in value or not isinstance(v, bool):
            raise RiskInputError(f"fato booleano obrigatório: {field}")
        out[field] = v
    return out


def calculate_hospitalization_risk(risk_input: dict[str, Any]) -> dict[str, Any]:
    data = validate_risk_input(risk_input)
    drivers: list[dict[str, Any]] = []
    for code, label, points, kind, fields, minimum in RISK_RULES:
        if kind == "count":
            field = fields[0]
            if data[field] >= minimum:
                drivers.append({
                    "code": code, "label": label, "points": points,
                    "description": f"{RISK_COUNT_FIELDS[field]}: {data[field]}.", "matched_fields": [field],
                })
        else:
            matched = [f for f in fields if data[f]]
            if matched:
                drivers.append({
                    "code": code, "label": label, "points": points,
                    "description": " · ".join(RISK_BOOLEAN_FIELDS[f] for f in matched), "matched_fields": matched,
                })
    score = sum(d["points"] for d in drivers)
    for maximum, level, eligibility, reason in RISK_BANDS:
        if maximum is None or score <= maximum:
            break
    return {
        "risk_score": score,
        "risk_level": level,
        "risk_drivers": drivers,
        "eligibility_status": eligibility,
        "eligibility_reason": reason,
        "rule_version": RISK_RULE_VERSION,
    }
