"""
crie_regulatory_canon.py: Централизованное хранилище и канонический исполнитель нормативных формул.
Строго соблюдает политику: «все формулы хранятся отдельно и пересматриваются очень редко».

Нормативные акты:
1. Приказ Минобрнауки РФ № 824 / 842 (п. 12): З_ij = КЦпр_ij * (1 + T_j) + РГ_j
2. Приказ Минздрава РФ № 771н: Лимиты приема ординатуры по клинической базе
"""

import json
import os
import math
from typing import Dict, Any, Optional

CANONICAL_FORMULAS_PATH = os.path.join(
    os.path.dirname(__file__), "data", "normative", "regulatory_formulas.json"
)

# Кешированное представление формул в памяти
_CANONICAL_CACHE: Optional[Dict[str, Any]] = None


def load_canonical_formulas() -> Dict[str, Any]:
    """
    Загружает нормативные формулы из изолированного JSON-реестра.
    """
    global _CANONICAL_CACHE
    if _CANONICAL_CACHE is not None:
        return _CANONICAL_CACHE

    if os.path.exists(CANONICAL_FORMULAS_PATH):
        with open(CANONICAL_FORMULAS_PATH, "r", encoding="utf-8") as f:
            _CANONICAL_CACHE = json.load(f)
    else:
        # Fallback в случае отсутствия файла на диске
        _CANONICAL_CACHE = {
            "registry_version": "1.0.0",
            "last_audit_date": "2026-11-16",
            "governance": {
                "status": "APPROVED_IMMUTABLE_CANON",
                "policy": "Иммутабельный нормативный канон. Формулы пересматриваются исключительно при выходе новых федеральных приказов."
            },
            "formulas": {
                "KCP_ORDER_824_P12": {
                    "id": "KCP_ORDER_824_P12",
                    "canonical_name": "Расчет предельных значений предложений по КЦП (ординатура и аспирантура)",
                    "normative_act": "Приказ Минобрнауки России от 28.08.2023 № 824 (п. 12)",
                    "symbolic_expression": "З_ij = КЦпр_ij * (1 + T_j) + РГ_j",
                    "rounding_policy": "round_half_up"
                }
            }
        }

    return _CANONICAL_CACHE


def get_formula_canon(formula_id: str) -> Optional[Dict[str, Any]]:
    """
    Возвращает спецификацию конкретной нормативной формулы.
    """
    data = load_canonical_formulas()
    return data.get("formulas", {}).get(formula_id)


def compute_kcp_canonical(
    base_places: int,
    tj_rate: float,
    rg_group: int,
    formula_id: str = "KCP_ORDER_824_P12"
) -> Dict[str, Any]:
    """
    Вычисляет предельное предложение организации строго по нормативной формуле п. 12:
    З_ij = round(base_places * (1 + tj_rate) + rg_group)
    """
    formula_meta = get_formula_canon(formula_id)
    if not formula_meta:
        raise ValueError(f"Нормативная формула {formula_id} не найдена в каноническом реестре!")

    # Принудительная валидация ограничений
    if base_places < 0:
        raise ValueError("Базовое количество мест не может быть отрицательным")
    if tj_rate < 0:
        tj_rate = 0.0
    if rg_group < 1:
        rg_group = 1

    exact_value = float(base_places) * (1.0 + float(tj_rate)) + float(rg_group)
    # Математическое округление
    rounded_value = int(math.floor(exact_value + 0.5))

    growth_abs = rounded_value - base_places
    growth_pct = round((growth_abs / base_places * 100.0), 2) if base_places > 0 else 0.0

    return {
        "formula_id": formula_id,
        "normative_act": formula_meta.get("normative_act"),
        "symbolic_expression": formula_meta.get("symbolic_expression"),
        "inputs": {
            "КЦпр_ij": base_places,
            "T_j": tj_rate,
            "РГ_j": rg_group
        },
        "exact_value": round(exact_value, 4),
        "rounded_value": rounded_value,
        "growth_abs": growth_abs,
        "growth_pct": growth_pct,
        "human_readable": f"{base_places} × (1 + {tj_rate:.2f}) + {rg_group} = {exact_value:.2f} → {rounded_value} мест ({'+' if growth_abs>=0 else ''}{growth_abs} мест, {growth_pct}%)"
    }
