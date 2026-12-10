# -*- coding: utf-8 -*-
"""API 5 Automation wrappers used when KOMPAS is controlled through API 7."""

from __future__ import annotations

API5_TYPELIB = "{0422828C-F174-495E-AC5D-D31014DBBE87}"


def as_api5_automation(obj, automation_name: str):
    """Wrap an existing COM dispatch object with its API 5 Automation class.

    KOMPAS API 5's type library exposes Automation names such as ksPart and
    ksDocument3D. IPart and IDocument3D are native COM interface names and are
    not generated as Python classes in this typelib.
    """
    from win32com.client import gencache

    module = gencache.EnsureModule(API5_TYPELIB, 0, 1, 0)
    automation_class = getattr(module, automation_name)
    dispatch = getattr(obj, "_oleobj_", obj)
    return automation_class(dispatch)
