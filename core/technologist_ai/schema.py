"""Единая JSON-структура результата и проверки ответа модели."""

from __future__ import annotations

import math
import re
from typing import Any

RESULT_SCHEMA = {
    "type": "object",
    "required": [
        "file_name", "drawing_number", "detected_geometry", "stock_type", "stock_profile",
        "stock_standard", "stock_dimensions", "part_dimensions", "blank_dimensions", "allowances",
        "material_mark", "material_standard", "part_mass", "blank_mass", "manufacturing_method",
        "reasoning", "reference_examples", "gost_references", "confidence", "uncertainties",
        "requires_technologist_review", "recommendation_status",
    ],
    "properties": {
        "file_name": {"type": ["string", "null"]},
        "drawing_number": {"type": ["string", "null"]},
        "detected_geometry": {"type": ["string", "null"]},
        "stock_type": {"type": ["string", "null"]},
        "stock_profile": {"type": ["string", "null"]},
        "stock_standard": {"type": ["string", "null"]},
        "stock_dimensions": {"type": "array", "items": {"$ref": "#/$defs/dimension"}},
        "part_dimensions": {"type": "array", "items": {"$ref": "#/$defs/dimension"}},
        "blank_dimensions": {"type": "array", "items": {"$ref": "#/$defs/dimension"}},
        "allowances": {"type": "array", "items": {"$ref": "#/$defs/dimension"}},
        "material_mark": {"type": ["string", "null"]},
        "material_standard": {"type": ["string", "null"]},
        "part_mass": {"$ref": "#/$defs/mass"},
        "blank_mass": {"$ref": "#/$defs/mass"},
        "manufacturing_method": {"type": ["string", "null"]},
        "reasoning": {"type": "string"},
        "reference_examples": {"type": "array", "items": {"type": "object"}},
        "gost_references": {"type": "array", "items": {"type": "object"}},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "uncertainties": {"type": "array", "items": {"type": "string"}},
        "requires_technologist_review": {"type": "boolean"},
        "recommendation_status": {"enum": ["нормативно подтверждено", "рекомендация ИИ", "проверить", "недостаточно данных"]},
    },
    "$defs": {
        "dimension": {
            "type": "object", "required": ["name", "value", "unit"],
            "properties": {"name": {"type": "string"}, "value": {"type": ["number", "null"]},
                           "unit": {"enum": ["mm", "мм"]}, "note": {"type": ["string", "null"]}},
        },
        "mass": {
            "type": "object", "required": ["value", "unit", "basis"],
            "properties": {"value": {"type": ["number", "null"]}, "unit": {"enum": ["kg", "кг"]},
                           "basis": {"type": ["string", "null"]}},
        },
    },
}

RESULT_FIELDS = tuple(RESULT_SCHEMA["required"])


class InvalidRecommendation(ValueError):
    pass


def _validate_dims(name: str, dims: Any) -> list[dict]:
    if not isinstance(dims, list):
        raise InvalidRecommendation(f"{name} должен быть массивом")
    out = []
    for item in dims:
        if not isinstance(item, dict) or not item.get("name") or item.get("unit") not in ("mm", "мм"):
            raise InvalidRecommendation(f"Некорректный размер в {name}")
        value = item.get("value")
        if value is not None and (not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0):
            raise InvalidRecommendation(f"Размер {item.get('name')} должен быть положительным числом в мм")
        out.append({"name": str(item["name"]), "value": float(value) if value is not None else None,
                    "unit": "mm", "note": item.get("note")})
    return out


def _mass_from_stock(kind: str | None, dimensions: list[dict], density: float | None) -> float | None:
    if not density or density <= 0:
        return None
    vals = {re.sub(r"[^a-zа-я0-9]", "", str(d["name"]).lower()): d["value"]
            for d in dimensions if d.get("value") is not None}
    def pick(*names):
        return next((vals[n] for n in names if n in vals), None)
    length = pick("l", "length", "длина", "lblank")
    typ = (kind or "").lower()
    volume = None
    if any(w in typ for w in ("круг", "круглый", "пруток")):
        d = pick("d", "диаметр", "diameter", "od")
        if d and length:
            volume = math.pi * d * d / 4 * length
    elif "труб" in typ:
        d = pick("od", "d", "наружныйдиаметр", "диаметр")
        wall = pick("s", "t", "стенка", "толщинастенки", "wall")
        if d and wall and length and d > 2 * wall:
            volume = math.pi * (d*d - (d-2*wall)**2) / 4 * length
    elif "лист" in typ:
        t = pick("t", "толщина", "thickness")
        a = pick("a", "ширина", "b", "w")
        b = pick("l", "длина", "length")
        if t and a and b:
            volume = t * a * b
    elif "квадрат" in typ:
        a = pick("a", "сторона", "ширина", "b", "size")
        if a and length:
            volume = a * a * length
    return volume * float(density) / 1e9 if volume else None


def validate_result(raw: Any, source: dict | None = None, gost_evidence: list[dict] | None = None) -> dict:
    """Проверяет обязательную структуру, единицы, базовую геометрию и evidence.

    Модельный confidence не становится фактом. Любой вывод остаётся на проверку,
    кроме нормативной ссылки, чьё обозначение и числовой размер найдены в PDF.
    """
    if not isinstance(raw, dict):
        raise InvalidRecommendation("Ответ ИИ должен быть JSON-объектом")
    missing = [k for k in RESULT_FIELDS if k not in raw]
    if missing:
        raise InvalidRecommendation("В JSON отсутствуют поля: " + ", ".join(missing))
    result = dict(raw)
    for key in ("uncertainties", "reference_examples", "gost_references"):
        if not isinstance(result[key], list):
            raise InvalidRecommendation(f"{key} должен быть массивом")
    for key in ("file_name", "drawing_number", "detected_geometry", "stock_type", "stock_profile",
                "stock_standard", "material_mark", "material_standard", "manufacturing_method", "reasoning"):
        if key == "reasoning":
            if not isinstance(result[key], str):
                raise InvalidRecommendation("reasoning должен быть строкой")
        elif result[key] is not None and not isinstance(result[key], str):
            raise InvalidRecommendation(f"{key} должен быть строкой или null")
    for key in ("stock_dimensions", "part_dimensions", "blank_dimensions", "allowances"):
        result[key] = _validate_dims(key, result[key])
    for key in ("part_mass", "blank_mass"):
        mass = result[key]
        if not isinstance(mass, dict) or mass.get("unit") not in ("kg", "кг") or "value" not in mass:
            raise InvalidRecommendation(f"{key} должен содержать value и единицу kg")
        value = mass["value"]
        if value is not None and (not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0):
            raise InvalidRecommendation(f"Некорректная масса {key}")
        result[key] = {"value": float(value) if value is not None else None, "unit": "kg",
                       "basis": mass.get("basis")}
    confidence = result["confidence"]
    if not isinstance(confidence, (int, float)) or not math.isfinite(confidence) or not 0 <= confidence <= 1:
        raise InvalidRecommendation("confidence должен быть числом от 0 до 1")
    if not isinstance(result["requires_technologist_review"], bool):
        raise InvalidRecommendation("requires_technologist_review должен быть boolean")
    if result["recommendation_status"] not in ("нормативно подтверждено", "рекомендация ИИ", "проверить", "недостаточно данных"):
        raise InvalidRecommendation("Неизвестный recommendation_status")

    source = source or {}
    if source.get("material_mark"):
        result["material_mark"] = source["material_mark"]
        result["material_standard"] = source.get("material_standard")
    else:
        result["material_mark"] = None
        result["material_standard"] = None
    if source.get("mass_kg") is not None:
        result["part_mass"] = {"value": float(source["mass_kg"]), "unit": "kg", "basis": "Свойство исходной M3D"}
    elif not source.get("density_kg_m3"):
        result["part_mass"] = {"value": None, "unit": "kg", "basis": "Плотность материала неизвестна"}
    elif source.get("geometry", {}).get("volume_mm3"):
        m_part = float(source["geometry"]["volume_mm3"]) * float(source["density_kg_m3"]) / 1e9
        result["part_mass"] = {"value": m_part, "unit": "kg", "basis": "Объём OpenCASCADE × плотность из M3D"}
    if not source.get("density_kg_m3"):
        result["blank_mass"] = {"value": None, "unit": "kg", "basis": "Плотность материала неизвестна"}
        if not any("плотност" in x.lower() for x in result["uncertainties"]):
            result["uncertainties"].append("Масса заготовки не рассчитана: плотность материала неизвестна")
    else:
        stock_dims = result["blank_dimensions"] or result["stock_dimensions"]
        calculated = _mass_from_stock(result.get("stock_type"), stock_dims, source.get("density_kg_m3"))
        if calculated is not None:
            result["blank_mass"] = {"value": calculated, "unit": "kg",
                                    "basis": "Расчёт объёма выбранного сортамента × плотность из M3D"}
        else:
            result["blank_mass"] = {"value": None, "unit": "kg",
                                    "basis": "Не удалось независимо рассчитать по размерам заготовки"}

    exact_bbox = (source.get("geometry", {}).get("bbox_xyz_mm")
                  or source.get("geometry", {}).get("kompas_bbox_mm"))
    if exact_bbox:
        result["part_dimensions"] = [
            {"name": axis, "value": float(value), "unit": "mm", "note": "точный габарит исходной геометрии"}
            for axis, value in zip(("X", "Y", "Z"), exact_bbox)
            if isinstance(value, (int, float)) and math.isfinite(value) and value > 0
        ]

    # Любая заготовка должна хотя бы не расходиться с габаритами детали.
    part = [d["value"] for d in result["part_dimensions"] if d["value"] is not None]
    blank = [d["value"] for d in result["blank_dimensions"] if d["value"] is not None]
    typ = (result.get("stock_type") or "").lower()
    smaller = False
    if part and blank and len(part) >= 3 and len(blank) == 2 and any(w in typ for w in ("круг", "квадрат", "труб")):
        sorted_part, sorted_blank = sorted(part), sorted(blank)
        smaller = sorted_blank[0] + 1e-6 < sorted_part[1] or sorted_blank[1] + 1e-6 < sorted_part[2]
    elif part and blank and len(part) >= 2 and len(blank) >= len(part):
        smaller = any(b + 1e-6 < p for p, b in zip(sorted(part), sorted(blank)))
    if smaller:
            result["recommendation_status"] = "проверить"
            result["requires_technologist_review"] = True
            result["uncertainties"].append("Габарит заготовки меньше габарита детали хотя бы по одной оси")

    # Нормативный статус выдаём только если локальный PDF содержит и ГОСТ,
    # и указанный типоразмер. Само утверждение модели недостаточно.
    evidence = gost_evidence or []
    valid_refs = []
    for ref in result["gost_references"] if isinstance(result["gost_references"], list) else []:
        if not isinstance(ref, dict):
            continue
        standard = str(ref.get("standard") or "").lower().replace(" ", "")
        claim_nums = [str(d["value"]).rstrip("0").rstrip(".") for d in result["stock_dimensions"] if d["value"] is not None]
        for ev in evidence:
            text = str(ev.get("text", "")).lower().replace(" ", "")
            file_text = (str(ev.get("file_name", "")) + str(ev.get("standard", ""))).lower().replace(" ", "").replace("_", "")
            has_standard = standard and (standard in text or standard in file_text or
                                         standard.replace("гост", "") in file_text)
            if has_standard and claim_nums and all(n.replace(".", ",") in text or n in text for n in claim_nums):
                valid_refs.append({**ref, "source_file": ev.get("file_name"), "source_page": ev.get("page")})
                break
    result["gost_references"] = valid_refs
    if result["recommendation_status"] == "проверить":
        result["requires_technologist_review"] = True
    elif result["recommendation_status"] == "нормативно подтверждено" and not valid_refs:
        result["recommendation_status"] = "рекомендация ИИ"
        result["requires_technologist_review"] = True
        result["uncertainties"].append("Нормативный типоразмер не удалось подтвердить по локальному PDF ГОСТ")
    elif result["recommendation_status"] != "недостаточно данных":
        result["recommendation_status"] = "нормативно подтверждено" if valid_refs else "рекомендация ИИ"
        result["requires_technologist_review"] = True

    # Источники примеров не принимаются без точного локального эталона.
    return result
