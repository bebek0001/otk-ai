# -*- coding: utf-8 -*-
"""
integrations/kompas/step_export.py — экспорт активного документа 3D из
уже запущенного КОМПАСа в STEP-файл, для живого 3D-просмотра во вкладке
«КОМПАС» (вьюпорт подтягивает модель прямо из открытого в КОМПАСе
документа, без ручного выбора файла).

ВАЖНО — честно о границах, в том же духе, что adapter.py и probe.py:
  Какой именно COM-метод экспортирует активный документ в STEP, отличается
  между API5/API7 и сборками КОМПАСа, а без реальной Windows-машины с
  установленным КОМПАСом это нельзя проверить напрямую. Поэтому здесь
  пробуются НЕСКОЛЬКО известных путей по очереди, и используется первый,
  который реально создал файл. Если ни один не сработал — в result.attempts
  полная история того, что пробовалось и что каждый вариант вернул, чтобы
  можно было прислать её для калибровки точного метода под вашу версию
  КОМПАСа — так же, как было сделано с чтением материала/массы.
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
    except Exception:                                      # noqa: BLE001
        return False


def _is_step(path: str) -> bool:
    """Файл действительно STEP (первая строка ISO-10303-21), а не родной формат КОМПАС."""
    try:
        with open(path, "rb") as f:
            return f.read(64).lstrip().upper().startswith(b"ISO-10303-21")
    except Exception:                                      # noqa: BLE001
        return False


def _head_text(path: str) -> str:
    try:
        with open(path, "rb") as f:
            return repr(f.read(48))
    except Exception:                                      # noqa: BLE001
        return "?"


def api_names(obj, pattern: str, limit: int = 50) -> List[str]:
    """Имена методов и свойств COM-объекта по шаблону: нужны, чтобы подобрать вызов под версию."""
    import re
    names = set()
    try:
        names.update(dir(obj))
        for attr in ("_prop_map_get_", "_prop_map_put_", "_dispid_to_func_"):
            m = getattr(obj, attr, None)
            if isinstance(m, dict):
                names.update(str(k) for k in m)
    except Exception:                                      # noqa: BLE001
        pass
    pat = re.compile(pattern, re.I)
    return sorted(n for n in names if pat.search(str(n)) and not str(n).startswith("_"))[:limit]


def _save_as_step_api7(doc3d, out_path: str, attempts: List[str]) -> bool:
    """Export a KOMPAS API7 3D document using its documented STEP method."""
    try:
        params = doc3d.AdditionFormatParam()
        if params is None:
            raise RuntimeError("AdditionFormatParam вернул пустой объект")
        init = getattr(params, "Init", None)
        if callable(init):
            init()
        params.format = 3  # format_STEP
        saved = doc3d.SaveAsToAdditionFormat(out_path, params)
        if saved and _is_step(out_path):
            attempts.append("IKompasDocument3D.SaveAsToAdditionFormat(STEP) -> успех")
            return True
        attempts.append(
            "IKompasDocument3D.SaveAsToAdditionFormat(STEP) -> "
            + ("КОМПАС вернул отказ" if not saved else "созданный файл не распознан как STEP")
        )
    except Exception as e:  # noqa: BLE001
        attempts.append(
            f"IKompasDocument3D.SaveAsToAdditionFormat(STEP) -> "
            f"ошибка: {type(e).__name__}: {str(e)[:180]}"
        )
    return False


def _save_as_step_api5_transfer(doc3d, out_path: str, attempts: List[str]) -> bool:
    """Export through API5's IDocument3D, which owns AdditionFormatParam.

    Some API7 wrappers expose SaveAsToAdditionFormat but do not expose its
    AdditionFormatParam factory. KOMPAS documents that factory on API5's
    ksDocument3D; TransferInterface converts the same open document safely.
    """
    try:
        from win32com.client import Dispatch
        api5 = Dispatch("KOMPAS.Application.5")
        # ksAPI5Auto=1, o3d_document=103 (KOMPAS API5 enums).
        doc5 = api5.TransferInterface(doc3d, 1, 103)
        if doc5 is None:
            raise RuntimeError("TransferInterface вернул пустой IDocument3D")
        params = doc5.AdditionFormatParam()
        if params is None:
            raise RuntimeError("AdditionFormatParam вернул пустой объект")
        params.format = 3  # format_STEP
        saved = doc5.SaveAsToAdditionFormat(out_path, params)
        if saved and _is_step(out_path):
            attempts.append("API5 TransferInterface + SaveAsToAdditionFormat(STEP) -> успех")
            return True
        attempts.append(
            "API5 TransferInterface + SaveAsToAdditionFormat(STEP) -> "
            + ("КОМПАС вернул отказ" if not saved else "файл не распознан как STEP")
        )
    except Exception as e:  # noqa: BLE001
        attempts.append(
            "API5 TransferInterface + SaveAsToAdditionFormat(STEP) -> "
            f"ошибка: {type(e).__name__}: {str(e)[:180]}"
        )
    return False


def export_doc_to_step(app, doc, out_path: str):
    """Сохраняет ОТКРЫТЫЙ документ в STEP, используя штатный API7 и резервные варианты."""
    attempts: List[str] = []
    try:
        if os.path.exists(out_path):
            os.remove(out_path)
    except Exception:  # noqa: BLE001
        pass

    # Официальный API7 путь: IKompasDocument3D.AdditionFormatParam +
    # SaveAsToAdditionFormat(format_STEP=3). Проверяем заголовок, чтобы не
    # принять родной формат M3D с расширением .step за успешный экспорт.
    doc3d = None
    try:
        from win32com.client import CastTo
        from .adapter import _typed_module_from_running_app
        _typed_module_from_running_app(app)
        doc3d = CastTo(doc, "IKompasDocument3D")
        if _save_as_step_api7(doc3d, out_path, attempts):
            return True, attempts
    except Exception as e:  # noqa: BLE001
        attempts.append(f"API7 IKompasDocument3D -> ошибка: {type(e).__name__}: {str(e)[:180]}")

    # API7's generated wrapper can expose SaveAsToAdditionFormat without the
    # factory for its parameters. In that case obtain the API5 IDocument3D via
    # TransferInterface, where AdditionFormatParam is available.
    if doc3d is not None and _save_as_step_api5_transfer(doc3d, out_path, attempts):
        return True, attempts

    # Older KOMPAS builds may also support one of these automation methods.
    for label, obj, method_name in (
        ("doc.SaveAs(path)", doc, "SaveAs"),
        ("doc3d.SaveToSTEP(path)", doc3d, "SaveToSTEP"),
        ("doc3d.ksSaveToSTEP(path)", doc3d, "ksSaveToSTEP"),
    ):
        try:
            method = getattr(obj, method_name, None) if obj is not None else None
            if callable(method):
                method(out_path)
                if _is_step(out_path):
                    attempts.append(label + " -> успех (STEP)")
                    return True, attempts
                attempts.append(label + " -> файл не распознан как STEP")
            else:
                attempts.append(label + " -> метод отсутствует")
        except Exception as e:  # noqa: BLE001
            attempts.append(f"{label} -> ошибка: {type(e).__name__}: {str(e)[:180]}")

    try:
        converter = getattr(app, "Converter3D", None)
        if converter is not None:
            converter.Export3DToSTEP(doc, out_path)
            if _is_step(out_path):
                attempts.append("app.Converter3D.Export3DToSTEP -> успех")
                return True, attempts
            attempts.append("app.Converter3D.Export3DToSTEP -> файл не распознан как STEP")
        else:
            attempts.append("app.Converter3D -> свойство отсутствует")
    except Exception as e:  # noqa: BLE001
        attempts.append(f"app.Converter3D.Export3DToSTEP -> ошибка: {type(e).__name__}: {str(e)[:180]}")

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

    attempts: List[str] = []

    # Убираем файл заранее — чтобы случайно не принять старый файл за
    # результат нового экспорта, если какой-то из вариантов "тихо" не сработает.
    try:
        if os.path.exists(out_path):
            os.remove(out_path)
    except Exception:                                      # noqa: BLE001
        pass

    # Вариант 1: SaveAs с расширением .stp/.step — многие COM-интерфейсы
    # КОМПАС определяют формат экспорта по расширению целевого файла.
    try:
        doc.SaveAs(out_path)
        if _file_ready(out_path):
            attempts.append("doc.SaveAs(path) -> успех")
            return StepExportResult(True, path=out_path, attempts=attempts)
        attempts.append("doc.SaveAs(path) -> файл не появился")
    except Exception as e:                                 # noqa: BLE001
        attempts.append(f"doc.SaveAs(path) -> ошибка: {e}")

    # Вариант 2: конвертер 3D через IApplication.Converter3D (если такое
    # свойство у этой версии приложения есть).
    try:
        converter = getattr(app, "Converter3D", None)
        if converter is not None:
            converter.Export3DToSTEP(doc, out_path)
            if _file_ready(out_path):
                attempts.append("app.Converter3D.Export3DToSTEP(doc, path) -> успех")
                return StepExportResult(True, path=out_path, attempts=attempts)
            attempts.append("app.Converter3D.Export3DToSTEP(doc, path) -> файл не появился")
        else:
            attempts.append("app.Converter3D -> недоступно (нет такого свойства)")
    except Exception as e:                                 # noqa: BLE001
        attempts.append(f"app.Converter3D.Export3DToSTEP(doc, path) -> ошибка: {e}")

    # Вариант 3: типизированный IKompasDocument3D с методом (ks)SaveToSTEP.
    try:
        from win32com.client import CastTo
        from .adapter import _typed_module_from_running_app
        _typed_module_from_running_app(app)
        doc3d = CastTo(doc, "IKompasDocument3D")
        method = getattr(doc3d, "ksSaveToSTEP", None) or getattr(doc3d, "SaveToSTEP", None)
        if method is not None:
            method(out_path)
            if _file_ready(out_path):
                attempts.append("IKompasDocument3D.(ks)SaveToSTEP(path) -> успех")
                return StepExportResult(True, path=out_path, attempts=attempts)
            attempts.append("IKompasDocument3D.(ks)SaveToSTEP(path) -> файл не появился")
        else:
            attempts.append("IKompasDocument3D -> нет метода (ks)SaveToSTEP")
    except Exception as e:                                 # noqa: BLE001
        attempts.append(f"IKompasDocument3D.(ks)SaveToSTEP(path) -> ошибка: {e}")

    logger.error(
        "КОМПАС(live): экспорт в STEP не удался ни одним известным способом:\n"
        + "\n".join(attempts)
    )
    return StepExportResult(
        False,
        error=(
            "Не удалось подтянуть модель из КОМПАСа ни одним из известных способов "
            "экспорта в STEP. Технические детали — в панели разработчика. Нужно будет "
            "откалибровать точный метод под вашу версию КОМПАСа (как и с чтением "
            "материала/массы) — пришлите эти детали."
        ),
        attempts=attempts,
    )
