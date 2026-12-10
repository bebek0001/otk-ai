# -*- coding: utf-8 -*-
"""API 5 interfaces needed when KOMPAS is controlled through API 7."""

from __future__ import annotations

API5_TYPELIB = "{0422828C-F174-495E-AC5D-D31014DBBE87}"


def as_api5_interface(obj, interface_name: str):
    """Query an API 5 interface from a COM object without CastTo's API 7 typelib assumption."""
    import pythoncom
    from win32com.client import gencache

    module = gencache.EnsureModule(API5_TYPELIB, 0, 1, 0)
    interface = getattr(module, interface_name)
    raw = obj._oleobj_.QueryInterface(pythoncom.IID(interface.CLSID))
    return interface(raw)
