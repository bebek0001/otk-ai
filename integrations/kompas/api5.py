"""Typed helpers for converting KOMPAS API7 dispatches to API5 Automation."""
from __future__ import annotations

API5_TYPELIB = "{0422828C-F174-495E-AC5D-D31014DBBE87}"
API5_AUTO = 1
OBJECT_TYPES = {"ksDocument3D": 103, "ksPart": 104}


def api5_module():
    from win32com.client import gencache
    return gencache.EnsureModule(API5_TYPELIB, 0, 1, 0)


def wrap_api5_kompas_object(dispatch):
    """Bind the API5 KompasObject interface to a KOMPAS.Application.5 dispatch."""
    import pythoncom
    module = api5_module()
    raw = getattr(dispatch, "_oleobj_", dispatch)
    queried = raw.QueryInterface(module.KompasObject.CLSID, pythoncom.IID_IDispatch)
    return module.KompasObject(queried)


def get_active_api5_kompas_object():
    import win32com.client as wc
    return wrap_api5_kompas_object(wc.GetActiveObject("KOMPAS.Application.5"))


def as_api5_automation(obj, automation_name: str):
    """Transfer an API7 document into the actual API5 Automation interface."""
    if automation_name not in OBJECT_TYPES:
        raise ValueError(f"Unsupported API5 Automation interface: {automation_name}")
    module = api5_module()
    kompas = get_active_api5_kompas_object()
    transferred = kompas.TransferInterface(obj, API5_AUTO, OBJECT_TYPES[automation_name])
    if transferred is None:
        raise RuntimeError(f"TransferInterface не вернул {automation_name}")
    return getattr(module, automation_name)(transferred)
