"""Read-only retrieval of approved examples and local GOST evidence."""

from __future__ import annotations

import re
from pathlib import Path

from core import drawing_db, logger
from core.assistant import store

_WORD = re.compile(r"[0-9a-zа-яё]{2,}", re.I)


def _tokens(text: str) -> set[str]:
    return {x.casefold().replace("ё", "е") for x in _WORD.findall(text or "")}


def _similarity(query: str, candidate: str) -> float:
    a, b = _tokens(query), _tokens(candidate)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def relevant_examples(facts: dict, use_etalon: bool = True,
                      use_confirmed: bool = True, limit: int = 6) -> list[dict]:
    query = " ".join(str(facts.get(k) or "") for k in (
        "part_name", "drawing_number", "file_name", "material_mark", "shape_hint", "shape_description"))
    out = []
    if use_etalon:
        for rec in drawing_db.get_all_etalons_readonly():
            line = str(rec.get("result_line") or "")
            text = " ".join((str(rec.get("part_name") or ""), str(rec.get("drawing_no") or ""),
                             str(rec.get("material_mark") or ""), line))
            score = _similarity(query, text)
            if score >= 0.06:
                out.append({"source": "drawing_db.json", "score": round(score, 3),
                            "drawing_number": rec.get("drawing_no"), "part_name": rec.get("part_name"),
                            "material_mark": rec.get("material_mark"), "result_line": line,
                            "reference_only": True})
    if use_confirmed:
        for rec in store.load_technologist_solutions():
            text = " ".join((str(rec.get("part_name") or ""), str(rec.get("drawing_number") or ""),
                             str(rec.get("material_mark") or ""), str(rec.get("recommendation") or "")))
            score = _similarity(query, text)
            if score >= 0.06:
                out.append({"source": "technologist_solutions.json", "score": round(score, 3),
                            "drawing_number": rec.get("drawing_number"), "part_name": rec.get("part_name"),
                            "material_mark": rec.get("material_mark"),
                            "recommendation": rec.get("recommendation"), "reference_only": True})
    out.sort(key=lambda x: (-x["score"], x["source"], x.get("drawing_number") or ""))
    return out[:max(0, min(int(limit), 10))]


def local_gost_evidence(geometry: dict, use_gosts: bool = True) -> tuple[str, list[dict]]:
    if not use_gosts:
        return "", []
    from core import gost_reader
    hint = " ".join(str(geometry.get(k) or "") for k in ("shape_hint", "shape_description"))
    key_map = (
        ("круг", "круг"), ("труба проф", "профильная"), ("труба", "труба"),
        ("лист", "лист"), ("квадрат", "квадрат"), ("шестигран", "шестигранник"),
        ("двутавр", "двутавр"), ("швеллер", "швеллер"), ("уголок", "уголок"),
    )
    matches = [label for key, label in key_map if key in hint.lower()]
    if not matches:
        return "Доступные локальные документы: " + ", ".join(gost_reader.list_available_gosts()), []
    contexts, evidence = [], []
    seen = set()
    for stock in matches[:3]:
        path = gost_reader.find_gost_file(stock)
        if not path or path in seen:
            continue
        seen.add(path)
        table = gost_reader.extract_table_pages(path)
        if not table:
            continue
        fname = Path(path).name
        standard = re.search(r"(\d+(?:\.\d+)?-\d{2,4})", fname)
        code = standard.group(1) if standard else ""
        contexts.append(f"[Локальный источник: {fname}, ГОСТ {code or 'номер уточнить'}]\n{table[:6500]}")
        pages = re.split(r"(?=\[Страница \d+\])", table)
        for page in pages:
            if page.strip():
                pm = re.search(r"\[Страница (\d+)\]", page)
                evidence.append({"file_name": fname, "standard": code,
                                 "page": pm.group(1) if pm else None,
                                 "text": f"ГОСТ{code}\n{page}"})
    if not contexts:
        available = ", ".join(gost_reader.list_available_gosts())
        return f"Для типа {hint or 'не определён'} таблица размеров в локальных PDF не найдена. Есть: {available}", []
    return "\n\n".join(contexts), evidence

