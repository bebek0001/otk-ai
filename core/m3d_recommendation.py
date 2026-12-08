"""Safe preliminary recommendations for incomplete KOMPAS M3D metadata.

This module deliberately uses only an exact drawing-number match from the
existing approved drawing database. It never infers material or stock section
from a bounding box.
"""
from __future__ import annotations

import re
from typing import Optional

from core.analogs import sort_head

_STOCK_PREFIXES = ("лист", "жесть", "круг", "пруток", "квадрат", "труба",
                   "профиль", "швеллер", "двутавр", "балка", "уголок",
                   "полоса", "шестигранник")
_MATERIAL_PREFIX = re.compile(
    r"^(?:сталь\s*\d+[а-яa-z0-9]*|ст\s*\d+(?:сп|пс|кп)?|"
    r"\d{2,3}[а-яa-z][а-яa-z0-9]*|ад\d+[а-яa-z0-9]*|"
    r"амг\d*|амц\d*|ав\d+[а-яa-z0-9]*|д16[а-яa-z]*|"
    r"в95[а-яa-z0-9]*|бр[а-яa-z0-9]*|л\d+[а-яa-z0-9]*|"
    r"м\d+[а-яa-z0-9]*|сч\d+|вч\d+|кч\d+)", re.I)


def explicit_material_mark(material: str, material_mark: str = "") -> str:
    """Return a recognizable material designation, never a stock label."""
    values = [material_mark] + str(material or "").split(";")
    for value in values:
        value = re.sub(r"\s+", " ", str(value or "")).strip()
        if not value:
            continue
        head = sort_head(value).casefold()
        if head.startswith(_STOCK_PREFIXES):
            continue
        match = _MATERIAL_PREFIX.search(value)
        if match:
            return match.group(0).strip()
    return ""


def has_explicit_material(material: str, material_mark: str = "") -> bool:
    return bool(explicit_material_mark(material, material_mark))


def recommendation_summary(row: dict) -> str:
    """Format a proposal for the KOMPAS tab without presenting it as a fact."""
    confidence = str(row.get("recommendation_confidence") or "").strip()
    if not confidence:
        return ""
    parts = []
    stock = str(row.get("new_sortament") or row.get("stock") or "").strip()
    size = str(row.get("stock_size") or "").strip()
    if stock:
        parts.append("сортамент: " + stock + (f"; размер: {size}" if size else ""))
    material = str(row.get("recommended_material") or "").strip()
    if material:
        parts.append("кандидат материала: " + material)
    parts.append("уверенность: " + confidence)
    source = str(row.get("recommendation_source") or "").strip()
    if source:
        parts.append("источник: " + source)
    reason = str(row.get("error") or row.get("reason") or "").strip()
    if reason:
        parts.append("пояснение: " + reason)
    return "Предварительная рекомендация (требует подтверждения): " + "; ".join(parts)


def mark_stock_unresolved(row: dict) -> dict:
    """Keep unidentified stock blank; material grade is not an assortment."""
    row.update({
        "new_sortament": "",
        "zagotovka_full": "",
        "drawing_sortament": "",
        "stock_size": "",
        "stock_mass_kg": "",
        "status": "⚠ сортамент не определён",
        "error": (
            "Марка материала сохранена отдельно, но сортамент и размер заготовки "
            "не найдены в модели или точном эталоне. По одной марке стали, массе "
            "и габаритной коробке тип проката достоверно определить нельзя. "
            "Нужны точный эталон по обозначению, сортамент в свойствах модели "
            "или подтверждение технолога."
        ),
        "source": "M3D",
    })
    return row


def exact_etalon_recommendation(info, etalon: Optional[dict]) -> dict:
    """Return a reviewable suggestion from an exact drawing-number etalon.

    Existing model fields are treated as facts. Conflicts stop the suggestion;
    geometry is not used to resolve them.
    """
    result = {
        "available": False,
        "confidence": "низкая",
        "source": "",
        "stock": "",
        "stock_size": "",
        "stock_mass_kg": "",
        "material": "",
        "reason": "Нет точного эталона по обозначению; материал нельзя определить по геометрии, а габаритная коробка не устанавливает тип проката.",
    }
    if not etalon or not info or not info.drawing_no:
        return result
    normalize = lambda value: re.sub(r"\s+", "", str(value or "")).casefold()
    if normalize(etalon.get("drawing_no")) != normalize(info.drawing_no):
        return result

    lines = [line.strip().rstrip(";") for line in
             str(etalon.get("result_line") or "").splitlines() if line.strip()]
    if not lines:
        return result
    stock_line = lines[0]
    size = lines[1] if len(lines) > 1 else ""
    mass_match = re.search(r"Масса заготовки,?\s*кг:\s*([\d.,]+)",
                           "\n".join(lines[2:]), re.I)
    suggested_mass = mass_match.group(1) if mass_match else ""

    known_stock = sort_head(info.material)
    if not known_stock.casefold().startswith(_STOCK_PREFIXES):
        known_stock = ""
    etalon_stock = sort_head(stock_line)
    if known_stock and etalon_stock and known_stock != etalon_stock:
        result["reason"] = "Эталон с тем же обозначением расходится с сортаментом, указанным в модели; рекомендация остановлена для проверки технологом."
        return result

    known_mark = normalize(explicit_material_mark(info.material, info.material_mark))
    suggested_mark = normalize(etalon.get("material_mark"))
    if known_mark and suggested_mark and known_mark != suggested_mark:
        result["reason"] = "Эталон с тем же обозначением расходится с маркой материала в модели; рекомендация остановлена для проверки технологом."
        return result

    mark = str(etalon.get("material_mark") or "").strip()
    gost = str(etalon.get("material_gost") or "").strip()
    proposed = []
    if not known_stock and stock_line:
        proposed.append("сортамент")
    if not known_mark and mark:
        proposed.append("материал")
    if not proposed:
        if not known_stock or not known_mark:
            result["reason"] = ("Точный эталон найден, но в нём нет достаточных данных "
                                 "для заполнения отсутствующих полей.")
            result["source"] = "Точный эталон по обозначению " + str(info.drawing_no)
            return result
        result["reason"] = "Материал и сортамент уже указаны в модели; эталон не используется для их замены."
        return result

    result.update({
        "available": True,
        "confidence": "высокая",
        "source": "Точный эталон по обозначению " + str(info.drawing_no),
        "stock": stock_line,
        "stock_size": size,
        "stock_mass_kg": suggested_mass,
        "material": " ".join(part for part in (mark, gost) if part),
        "reason": ("Предварительно предложены " + " и ".join(proposed) +
                   " из эталона с точным совпадением обозначения. Сверьте исполнение, "
                   "ревизию и требования чертежа; подтвердите у технолога."),
    })
    return result
