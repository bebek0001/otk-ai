# -*- coding: utf-8 -*-
"""Typed KOMPAS API5 helpers.

API7 IDispatch objects must be converted with KompasObject.TransferInterface.
Constructing an API5 generated wrapper directly around an API7 dispatch only
changes Python's view of the object; it does not convert the COM interface.
"""
from __future__ import annotations

API5_TYPELIB = "{0422828C-F174-495E-AC5D-D31014DBBE87}"
API5_AUTO = 1
API7_DUAL = 2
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


def is_api5_automation(obj, automation_name: str | None = None) -> bool:
    cls = type(obj)
    module_name = getattr(cls, "__module__", "")
    if API5_TYPELIB.strip("{}").lower() not in module_name.lower():
        return False
    return automation_name is None or cls.__name__ == automation_name


def get_active_api5_kompas_object():
    import win32com.client as wc
    raw = wc.GetActiveObject("KOMPAS.Application.5")
    return wrap_api5_kompas_object(raw)


def as_api5_automation(obj, automation_name: str):
    """Return a real API5 Automation object; transfer API7 objects through KOMPAS."""
    if automation_name not in OBJECT_TYPES:
        raise ValueError(f"Unsupported API5 Automation interface: {automation_name}")
    if is_api5_automation(obj, automation_name):
        return obj

    module = api5_module()
    kompas = get_active_api5_kompas_object()
    transferred = kompas.TransferInterface(obj, API5_AUTO, OBJECT_TYPES[automation_name])
    if transferred is None:
        raise RuntimeError(f"TransferInterface не вернул {automation_name}")
    return getattr(module, automation_name)(transferred)
