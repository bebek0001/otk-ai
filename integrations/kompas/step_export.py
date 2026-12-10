# -*- coding: utf-8 -*-
"""
Экспорт 3D-документов КОМПАС в STEP через штатный API.
Исходный документ не переименовывается и не сохраняется повторно.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import List

from core import logger
from .connector import connect, get_active_document, is_available


@dataclass
class StepExportResult:
    ok: bool
    path: str = ""
    error: str = ""
    attempts: List[str] = field(default_factory=list)


def _file_ready(path: str) -> bool:
    try:
        return os.path.exists(path) and os.path.getsize(path) > 0
    except Exception:  # noqa: BLE001
        return False


def _is_step(path: str) -> bool:
    """Файл действительно STEP (первая строка ISO-10303-21), а не родной формат КОМПАС."""
    try:
        with open(path, "rb") as f:
            return f.read(64).lstrip().upper().startswith(b"ISO-10303-21")
    except Exception:  # noqa: BLE001
        return False


def api_names(obj, pattern: str, limit: int = 50) -> List[str]:
    """Имена методов и свойств COM-объекта по шаблону."""
    import re
    names = set()
    try:
        names.update(dir(obj))
        for attr in ("_prop_map_get_", "_prop_map_put_", "_dispid_to_func_"):
            m = getattr(obj, attr, None)
            if isinstance(m, dict):
                names.update(str(k) for k in m)
    except Exception:  # noqa: BLE001
        pass
    pat = re.compile(pattern, re.I)
    return sorted(n for n in names if pat.search(str(n)) and not str(n).startswith("_"))[:limit]


def export_doc_to_step(app, doc, out_path: str):
    """Экспортирует уже открытый документ. Возвращает (успех, список попыток)."""
    attempts: List[str] = []
    try:
        if os.path.exists(out_path):
            os.remove(out_path)
    except Exception:  # noqa: BLE001
        pass

    # SDK КОМПАС 22: IDocument3D.AdditionFormatParam + SaveAsToAdditionFormat.
    # Значение 3 — STEP AP203; параметры принадлежат временному объекту API,
    # сам документ остаётся открытым под исходным именем.
    try:
        from win32com.client import CastTo
        from .adapter import _typed_module_from_running_app
        _typed_module_from_running_app(app)
        doc3d = CastTo(doc, "IDocument3D")
        params = doc3d.AdditionFormatParam()
        if params is None:
            raise RuntimeError("КОМПАС не вернул AdditionFormatParam")
        params.format = 3
        result = doc3d.SaveAsToAdditionFormat(out_path, params)
        if result and _is_step(out_path):
            attempts.append("IDocument3D.SaveAsToAdditionFormat(STEP) -> успех")
            return True, attempts
        attempts.append(
            "IDocument3D.SaveAsToAdditionFormat(STEP) -> "
            + ("КОМПАС вернул отказ" if not result else "файл не STEP")
        )
    except Exception as e:  # noqa: BLE001
        attempts.append(f"IDocument3D.SaveAsToAdditionFormat(STEP) -> ошибка: {str(e)[:140]}")

    # Некоторые сборки публикуют тот же API через интерфейс API7.
    try:
        from win32com.client import CastTo
        from .adapter import _typed_module_from_running_app
        _typed_module_from_running_app(app)
        doc3d = CastTo(doc, "IKompasDocument3D")
        params = doc3d.AdditionFormatParam()
        if params is None:
            raise RuntimeError("КОМПАС не вернул AdditionFormatParam")
        params.format = 3
        result = doc3d.SaveAsToAdditionFormat(out_path, params)
        if result and _is_step(out_path):
            attempts.append("IKompasDocument3D.SaveAsToAdditionFormat(STEP) -> успех")
            return True, attempts
        attempts.append(
            "IKompasDocument3D.SaveAsToAdditionFormat(STEP) -> "
            + ("КОМПАС вернул отказ" if not result else "файл не STEP")
        )
    except Exception as e:  # noqa: BLE001
        attempts.append(f"IKompasDocument3D.SaveAsToAdditionFormat(STEP) -> ошибка: {str(e)[:140]}")

    return False, attempts


def export_active_to_step(out_path: str) -> StepExportResult:
    """Экспортирует активный 3D-документ уже запущенного КОМПАСа в STEP."""
    if not is_available():
        return StepExportResult(False, error="Доступно только в Windows-сборке")

    status = connect()
    if not status.connected:
        return StepExportResult(False, error=status.error)

    app = status.app
    doc = get_active_document(app)
    if doc is None:
        return StepExportResult(
            False,
            error="Нет активного документа. Откройте деталь/сборку в КОМПАСе и повторите.",
        )

    ok, attempts = export_doc_to_step(app, doc, out_path)
    if ok:
        return StepExportResult(True, path=out_path, attempts=attempts)

    logger.error(
        "КОМПАС(live): экспорт в STEP не удался:\n" + "\n".join(attempts)
    )
    return StepExportResult(
        False,
        error=(
            "КОМПАС не смог экспортировать активную модель в STEP штатным API. "
            "Технические детали — в панели разработчика и журнале kompas_batch.log."
        ),
        attempts=attempts,
    )
