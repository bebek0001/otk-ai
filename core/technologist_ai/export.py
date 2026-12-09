"""Excel/CSV export for the batch recommendation workspace."""

from __future__ import annotations

import csv
import json

HEADERS = [
    "Файл", "Обозначение", "Форма", "Тип заготовки", "Профиль", "Сортамент/ГОСТ",
    "Размеры заготовки, мм", "Размеры детали, мм", "Припуски, мм", "Материал",
    "ГОСТ материала", "Масса детали, кг", "Масса заготовки, кг", "Способ изготовления",
    "Обоснование", "Примеры", "Нормативные ссылки", "Уверенность", "Статус",
    "Проверить технологу", "Неопределённости",
]


def _show(dims) -> str:
    return "; ".join(f"{d.get('name')}: {d.get('value')} {d.get('unit')}" for d in dims or [])


def _mass(mass: dict) -> str:
    return "" if not mass or mass.get("value") is None else str(mass["value"])


def export_rows(rows: list[dict], edited: dict | None = None) -> list[list[str]]:
    edited = edited or {}
    result = []
    for row in rows:
        patch = edited.get(row.get("_source_file"), {})
        result.append([
            str(row.get("file_name") or ""), str(row.get("drawing_number") or ""),
            str(row.get("detected_geometry") or ""), str(patch.get("stock_type", row.get("stock_type") or "")),
            str(patch.get("stock_profile", row.get("stock_profile") or "")),
            str(patch.get("stock_standard", row.get("stock_standard") or "")),
            str(patch.get("stock_dimensions_text", _show(row.get("stock_dimensions")))),
            _show(row.get("part_dimensions")), _show(row.get("allowances")),
            str(row.get("material_mark") or ""), str(row.get("material_standard") or ""),
            _mass(row.get("part_mass")), _mass(row.get("blank_mass")),
            str(row.get("manufacturing_method") or ""), str(row.get("reasoning") or ""),
            json.dumps(row.get("reference_examples", []), ensure_ascii=False),
            json.dumps(row.get("gost_references", []), ensure_ascii=False),
            str(row.get("confidence", "")), str(row.get("recommendation_status", "")),
            str(bool(row.get("requires_technologist_review"))),
            "; ".join(row.get("uncertainties", []) or []),
        ])
    return result


def export_csv(path: str, rows: list[dict], edited: dict | None = None) -> None:
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f, delimiter=";")
        writer.writerow(HEADERS)
        writer.writerows(export_rows(rows, edited))


def export_xlsx(path: str, rows: list[dict], edited: dict | None = None) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    wb = Workbook()
    ws = wb.active
    ws.title = "Рекомендации"
    ws.append(HEADERS)
    for row in export_rows(rows, edited):
        ws.append(row)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="24364B")
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    for col in ws.columns:
        letter = col[0].column_letter
        width = min(54, max(14, max(len(str(c.value or "")) for c in col) + 2))
        ws.column_dimensions[letter].width = width
        for cell in col[1:]:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
    wb.save(path)
