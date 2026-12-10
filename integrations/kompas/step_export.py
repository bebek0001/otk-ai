# -*- coding: utf-8 -*-
"""
Экспорт 3D-документов КОМПАС в STEP через штатный API 5.
Экспорт создаёт отдельный временный файл и не сохраняет исходную модель.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import List

from core import logger
from .connector import connect, get_active_document, is_available
from .api5 import as_api5_automation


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

    try:
        # API5 typelib exposes ksDocument3D as an Automation wrapper; IDocument3D
        # is a native interface name and is not generated as a Python class.
        doc5 = as_api5_automation(doc, "ksDocument3D")
        params = doc5.AdditionFormatParam()
        if params is None:
            raise RuntimeError("КОМПАС не вернул AdditionFormatParam")
        # API5 documents expose Init on ksAdditionFormatParam; initialize the
        # conversion options before selecting STEP AP203.
        init = getattr(params, "Init", None)
        if callable(init):
            init()
        params.format = 3  # format_STEP, AP203
        result = doc5.SaveAsToAdditionFormat(out_path, params)
        if result and _is_step(out_path):
            attempts.append("API5 ksDocument3D.SaveAsToAdditionFormat(STEP) -> успех")
            return True, attempts
        attempts.append(
            "API5 ksDocument3D.SaveAsToAdditionFormat(STEP) -> "
            + ("КОМПАС вернул отказ" if not result else "созданный файл не STEP")
        )
    except Exception as e:  # noqa: BLE001
        attempts.append(f"API5 ksDocument3D STEP export -> ошибка: {type(e).__name__}: {str(e)[:220]}")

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

    logger.error("КОМПАС(live): экспорт в STEP не удался:\n" + "\n".join(attempts))
    return StepExportResult(
        False,
        error=(
            "Не удалось экспортировать модель в STEP через интерфейс API5 КОМПАСа. "
            "Технические детали — в панели разработчика и журнале kompas_batch.log."
        ),
        attempts=attempts,
    )
