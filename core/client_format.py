# -*- coding: utf-8 -*-
"""
Выгрузка в формате таблицы заказчика (образец: акт 03.08.2026).

Колонки: № | № чертежа | Наименование | Заготовка | Размер заготовки |
Масса заг., кг | Масса чист., кг  (+ необязательно «Ошибка» для PLM).
Без цветов, без служебных строк и колонки «Источник».
"""

from __future__ import annotations

import re
from typing import Any, Dict, List

HEADERS = ["№", "№ чертежа", "Наименование", "Заготовка",
           "Размер заготовки", "Масса заг., кг", "Масса чист., кг"]
ERROR_HEADER = "Ошибка"


def _gost_spaced(s: str) -> str:
    return re.sub(r"ГОСТ\s*(?=\d)", "ГОСТ ", s or "")


def _mass(v: Any) -> str:
    """0,60 -> 0,6; точка -> запятая (как в таблице заказчика)."""
    s = str(v if v is not None else "").strip().replace(".", ",")
    if re.fullmatch(r"\d+,\d+", s):
        s = s.rstrip("0").rstrip(",")
    return s


def _zagotovka(r: Dict[str, Any]) -> str:
    s = _gost_spaced(r.get("new_sortament", "")).strip()
    if s and "/" not in s:
        mat = _gost_spaced(r.get("material", "")).strip()
        # штамп КОМПАС хранит «сортамент;марка»: сортамент уже в s, берём марку
        if ";" in mat:
            parts = [p.strip() for p in mat.split(";")]
            if parts[0].split(" ")[0].lower() == s.split(" ")[0].lower():
                mat = "; ".join(parts[1:])
            else:
                mat = mat.replace(";", ",")
        if mat:
            s = f"{s}/ {mat}"
    return s


def _size(r: Dict[str, Any]) -> str:
    """Чистые размеры без названия сортамента, единиц и пояснений."""
    size = str(r.get("stock_size", "") or "").strip()
    if not size:
        return ""

    # Common STEP recommendation strings → concise dimensions only.
    m = re.search(r"Круг\s*(\d+(?:[.,]\d+)?)\s*,?\s*L\s*=\s*(\d+(?:[.,]\d+)?)", size, re.I)
    if m:
        return f"Ø{m.group(1)}×{m.group(2)}"
    m = re.search(r"Труба\s*(\d+(?:[.,]\d+)?\s*[xхXХ]\s*\d+(?:[.,]\d+)?)\s*,?\s*L\s*=\s*(\d+(?:[.,]\d+)?)", size, re.I)
    if m:
        section = re.sub(r"\s*[xхXХ]\s*", "×", m.group(1))
        return f"{section}×{m.group(2)}"
    m = re.search(r"Лист\s*(\d+(?:[.,]\d+)?)\s*,\s*(\d+(?:[.,]\d+)?)\s*[xхXХ]\s*(\d+(?:[.,]\d+)?)", size, re.I)
    if m:
        return f"{m.group(2)}×{m.group(3)}×{m.group(1)}"

    size = re.sub(r"\s*\([^)]*\)\s*$", "", size)
    size = re.sub(r"(?i)^\s*(?:H\s*[xхXХ]\s*L\s*=|размер\s*=)\s*", "", size)
    size = re.sub(r"(?i)\bL\s*=\s*", "", size)
    size = re.sub(r"(?i)\bмм\b", "", size)
    size = re.sub(r"\s*[xхXХ]\s*", "×", size)
    size = size.replace(",", " ")
    size = re.sub(r"\s+", " ", size).strip(" ;")
    return size

def _drawing_sort_key(drawing_no: str):
    """Натуральная сортировка по номеру чертежа; без номера — в конец."""
    if not drawing_no:
        return (1, ())
    return (0, tuple(int(x) for x in re.findall(r"\d+", drawing_no)))


def rows_for_client(results: List[Dict[str, Any]], include_errors: bool = True):
    """Строки таблицы. Позиции с ошибкой остаются в таблице с пустой заготовкой."""
    rows = []
    results = [r for r in results if r.get("status") != "Сборка (пропуск)"]
    for i, r in enumerate(sorted(results, key=lambda x: _drawing_sort_key(x.get("drawing_no", ""))), 1):
        ok = r.get("status") in ("ОК", "⚠ проверить длину", "⚠ аналог: проверить", "⚠ контур: проверить", "⚠ расхождение с базой", "⚠ проверить")
        # сортамент из штампа CDW точен, даже если размер заготовки не найден
        stamp_only = (r.get("status") == "⚠ нет длины" and r.get("source") in ("CDW", "M3D", "КОМПАС")
                      and bool(r.get("new_sortament")))
        has_recommendation = bool(
            r.get("new_sortament") or r.get("stock_size") or r.get("stock_mass_kg")
        )
        show_stock = ok or stamp_only or has_recommendation
        stock = _zagotovka(r) if show_stock and r.get("new_sortament") else ""
        size = _size(r) if show_stock and r.get("stock_size") else ""
        blank_mass = _mass(r.get("stock_mass_kg")) if show_stock and r.get("stock_mass_kg") else ""
        if not stock:
            stock = "Не определено"
        if not size:
            size = "Не определено"
        if not blank_mass:
            blank_mass = "Не определена"
        row = [i, r.get("drawing_no", ""), r.get("part_name", ""),
               stock, size, blank_mass, _mass(r.get("clean_mass_kg"))]
        if include_errors:
            # предложения программы (аналог, контур, длина по размерам) остаются
            # помеченными: технолог видит, что ответ не подтверждён, а импорт
            # «Обучения» не принимает такие строки в базу без снятия пометки
            proposal = ok and r.get("status") != "ОК"
            row.append((r.get("error") or r.get("status", "")) if (proposal or not ok)
                       else (r.get("note") or ""))
        rows.append(row)
    return rows


def export_client_xlsx(results: List[Dict[str, Any]], save_path: str,
                       include_errors: bool = True) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, Side

    wb = Workbook()
    ws = wb.active
    ws.title = "Заготовки"
    hdr = HEADERS + ([ERROR_HEADER] if include_errors else [])
    ws.append(hdr)
    for row in rows_for_client(results, include_errors):
        ws.append(row)

    thin = Side(style="thin", color="000000")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    font = Font(name="Times New Roman", size=11)
    for ri, row in enumerate(ws.iter_rows(), 1):
        for c in row:
            c.font = Font(name="Times New Roman", size=11, bold=(ri == 1))
            c.border = border
            c.alignment = Alignment(
                horizontal="center" if (ri == 1 or c.column in (1, 6, 7)) else "left",
                vertical="center", wrap_text=True)
    for col, w in zip("ABCDEFGH", (5, 18, 22, 48, 30, 14, 14, 36)):
        ws.column_dimensions[col].width = w

    # Подробная ведомость M3D дополняет привычную таблицу заказчика, сохраняя
    # исходные колонки и одновременно показывая основания и ограничения расчёта.
    m3d_rows = [r for r in results if str(r.get("file", "")).lower().endswith((".m3d", ".a3d"))]
    if m3d_rows:
        detail = wb.create_sheet("Анализ M3D")
        detail_headers = ["Файл", "Обозначение", "Наименование", "Материал из модели",
                          "Габариты детали, мм", "Тип заготовки", "Сортамент", "ГОСТ",
                          "Размер заготовки", "Припуск, мм", "Масса чистовая, кг",
                          "Масса заготовки, кг", "Источник рекомендации", "Уверенность",
                          "Требует подтверждения", "Плотность условная", "Статус / комментарий"]
        detail.append(detail_headers)
        for r in sorted(m3d_rows, key=lambda x: _drawing_sort_key(x.get("drawing_no", ""))):
            stock_name = r.get("new_sortament") or "Не определено"
            blank_size = r.get("stock_size") or "Не определено"
            blank_mass = r.get("stock_mass_kg") or "Не определена"
            detail.append([
                r.get("file", ""), r.get("drawing_no", ""), r.get("part_name", ""),
                r.get("material", ""), r.get("dimensions_mm", ""),
                r.get("recommendation_type", ""), stock_name,
                r.get("standard_gost", ""), blank_size,
                r.get("allowance_mm", ""), r.get("clean_mass_kg", ""),
                blank_mass, r.get("recommendation_source", "") or r.get("source", ""),
                r.get("confidence", ""), "Да" if r.get("requires_confirmation") else "Нет",
                "Да" if r.get("conditional_density") else "Нет",
                r.get("error", "") or r.get("status", "")])
        for row_idx, row in enumerate(detail.iter_rows(), 1):
            for cell in row:
                cell.font = Font(name="Times New Roman", size=10, bold=(row_idx == 1))
                cell.border = border
                cell.alignment = Alignment(vertical="top", wrap_text=True)
        for col, width in enumerate((28, 20, 26, 28, 22, 20, 38, 20, 28, 14, 18, 18, 38, 16, 20, 18, 54), 1):
            detail.column_dimensions[detail.cell(1, col).column_letter].width = width
    wb.save(save_path)
