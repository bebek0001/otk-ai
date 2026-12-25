"""
BATCH_TOOL.PY — Пакетная обработка чертежей (PDF, КОМПАС .cdw, КОМПАС .m3d/.a3d)

Режимы:
  1. Список файлов — выбрать чертежи вручную.
  2. Режим папки:
       Папка 1 — исходные чертежи и модели (.cdw, .pdf, .m3d/.a3d), без изменения файлов
       Папка 2 — Excel-таблица и протокол обработки

.m3d/.a3d свойства читаются напрямую. При отсутствии материала/сортамента
на Windows выполняется фоновый экспорт временной копии в STEP и анализ
OpenCASCADE; такие рекомендации требуют подтверждения технологом.
"""

import math
import os
import re
import threading
import datetime
import tempfile
import customtkinter as ctk
from ui import thread_bridge
from tkinter import filedialog, messagebox

from core.engine import (
    extract_from_pdf,
    normalize_mark,
    normalize_gost,
    ai_ask,
)
# Расширение сортаментов: шестигранник, полоса, уголок.
# Импорт обязателен ДО первого расчёта — модуль дополняет справочники движка.
# Сам engine.py при этом не изменён.
from core.stock_ext import calculate_stock_line as calculate_missing_stock_line
from core import cdw_bridge
from core import cdw_dims
from core import client_format
from core import settings
from core import drawing_db
from core.drawing_db import build_etalon_examples_block, lookup_etalon
from core.gost_reader import get_gost_context_for_query
from core import logger
from core import activity_log
from core import confirm_queue
from core.assistant import store as assistant_store
from core import mass_check
from core import trace
from core import m3d_stock


def _apply_mass_check(result: dict, path: str, ex) -> None:
    """Масса заготовки против массы детали. Не сходится: строка с пометкой
    «⚠ масса не сходится» и на разбор технологу (расчётные значения остаются)."""
    ok, msg = mass_check.check(result.get("stock_mass_kg"), result.get("clean_mass_kg"))
    if ok:
        return
    result["status"] = "⚠ масса не сходится"
    result["error"] = msg[:160]
    _register_case(path, ex, result, msg)


def _register_case(path: str, ex, result: dict, error: str) -> None:
    """Позиция, где заготовка не определилась, уходит в «Помощник технолога».
    Best-effort: сбой здесь не должен срывать пакетную обработку."""
    try:
        assistant_store.add_case(
            source_file=path, part_name=result.get("part_name") or ex.part_name or "",
            material=result.get("material", ""), length_mm=getattr(ex, "length_mm", None),
            drawing_no=result.get("drawing_no", ""), reason="error", error=error)
    except Exception as e:                                    # noqa: BLE001
        logger.warn(f"Помощник: позиция не поставлена на разбор {path}: {e}")


def _enqueue_if_guessed(res, ex, path: str) -> None:
    """
    Если calculate_missing_stock_line() ответил через RAG/Vision (угадал
    по похожим чертежам/картинке, а не посчитал по ГОСТ) — кладёт
    результат в очередь подтверждения, чтобы он не попал в базу
    эталонов как новый образец без проверки технологом. Детерминированный
    расчёт (в т.ч. CDW+расчёт) сюда не попадает — он сам по себе не
    пишется в базу из пакетной обработки, подтверждение ему не нужно.
    Best-effort: ошибка здесь не должна срывать пакетную обработку.
    """
    if not getattr(res, "needs_confirmation", False):
        return
    try:
        fields = confirm_queue.calc_result_to_pending_fields(
            res, pdf_text=ex.pdf_text, part_name=ex.part_name,
            source_file=path,
        )
        confirm_queue.add_pending(fields)
    except Exception as e:                                    # noqa: BLE001
        logger.warn(f"Не удалось поставить в очередь подтверждения {path}: {e}")


# ============================================================
# Вспомогательные функции
# ============================================================

def extract_drawing_no(text: str) -> str:
    if not text:
        return ""
    m = re.search(r"\b(\d{2,6}\.\d{2}\.\d{2,3}\.\d{3,})\b", text)
    return m.group(1) if m else ""


def _drawing_sort_key(drawing_no: str):
    """
    Ключ натуральной сортировки по номеру чертежа.
    '290426.00.00.071' → (290426, 0, 0, 71). Пустые/без номера — в конец.
    """
    if not drawing_no:
        return (1, ())
    nums = tuple(int(x) for x in re.findall(r"\d+", drawing_no))
    return (0, nums)


def extract_clean_mass(pdf_text: str) -> str:
    """
    Масса чистовая — из поля 'Масса' штампа чертежа.
    Это одиночное число (целое или с запятой) рядом с датами и литерой И.
    """
    lines = [ln.strip() for ln in pdf_text.splitlines()]
    mass_re = re.compile(r'^\d{1,5}(?:[,\.]\d{1,3})?$')
    date_re = re.compile(r'\d{2}\.\d{2}\.\d{4}')

    candidates = []
    for i, ln in enumerate(lines):
        if not mass_re.match(ln):
            continue
        nearby = lines[max(0, i - 5):i + 6]
        has_date = any(date_re.search(l) for l in nearby)
        has_lit  = any(l in ('И', 'И ') for l in nearby)
        if not has_date:
            continue
        val = ln.replace('.', ',')
        try:
            if float(val.replace(',', '.')) > 500:
                continue
        except ValueError:
            pass
        candidates.append((i, val, has_lit))

    lit_cands = [c for c in candidates if c[2]]
    if lit_cands:
        return lit_cands[0][1]
    if candidates:
        return candidates[0][1]
    return ""


def _fmt_mass_ru(v) -> str:
    """Число → русская строка без лишних нулей: 1.3→'1,3', 0.052→'0,052', 63.0→'63'."""
    if v is None or v == "":
        return ""
    try:
        from decimal import Decimal, ROUND_HALF_UP
        d = Decimal(repr(round(float(v), 6))).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        s = f"{d:f}".rstrip("0").rstrip(".")
        return s.replace(".", ",")
    except (ValueError, TypeError):
        return str(v)


def extract_sortament_from_text(text: str) -> str:
    """
    Сортамент из штампа чертежа — поле Заготовка + Материал.
    Блок после литеры И: тип заготовки + марка материала.
    """
    if not text:
        return ""
    lines = [ln.strip() for ln in text.splitlines()]

    stock_re = re.compile(
        r"^(Круг|Лист|Труба|Квадрат|Шестигранник|Полоса|Уголок|Швеллер|Двутавр)",
        re.IGNORECASE,
    )
    material_re = re.compile(
        r"^(Сталь|Ст\d|40Х|38Х|30Х|12Х|09Г|В\s*\d|Д\d|АМ|Л\d|\d{2}Х)",
        re.IGNORECASE,
    )

    def norm_stock(s):
        return re.sub(
            r"^(Круг|Лист|Труба|Квадрат|Шестигранник|Полоса)(\d)",
            r"\1 \2", s, flags=re.IGNORECASE
        )

    stock_line = ""
    material_line = ""

    for i, ln in enumerate(lines):
        if ln in ("И", "И "):
            for j in range(i + 1, min(len(lines), i + 5)):
                raw = lines[j]
                c = norm_stock(raw)
                if stock_re.match(c) and not stock_line:
                    stock_line = c
                elif material_re.match(raw) and not material_line:
                    material_line = raw
            break

    if not stock_line and not material_line:
        for ln in lines:
            c = norm_stock(ln)
            if stock_re.match(c) and ln.lower() not in ("лист", "листов") and not stock_line:
                stock_line = c
            if material_re.match(ln) and not material_line:
                material_line = ln

    if stock_line and material_line:
        return f"{stock_line} / {material_line}"
    return stock_line or material_line or ""


def parse_result_line(result_line: str) -> tuple:
    """
    Разбирает строку результата на (сортамент_новый, размер, масса_заг).

    Формат строки в базе:
      'Круг 130 ГОСТ2590-2006;\nL=4680;\nМасса заготовки, кг: 490,00'

    Возвращает:
      new_sortament = 'Круг 130 ГОСТ2590-2006'
      stock_size    = 'L=4680'
      stock_mass    = '490,00'
    """
    if not result_line:
        return "", "", ""

    parts = [p.strip().rstrip(";") for p in result_line.split("\n")]
    new_sortament = parts[0] if len(parts) > 0 else ""
    stock_size    = parts[1] if len(parts) > 1 else ""
    massa_str     = parts[2] if len(parts) > 2 else ""

    # Извлекаем число из "Масса заготовки, кг: 490,00"
    m = re.search(r":\s*([\d,\.]+)", massa_str)
    stock_mass = m.group(1) if m else ""

    return new_sortament, stock_size, stock_mass


def _blank_result(path: str) -> dict:
    return {
        "file":               os.path.basename(path),
        "path":               path,
        "drawing_no":         "",
        "part_name":          "",
        "zagotovka_full":     "",   # Заготовка (сортамент/материал)
        "new_sortament":      "",   # Новый сортамент (ответ OTK.AI)
        "drawing_sortament":  "",   # Сортамент из чертежа (штамп)
        "stock_size":         "",   # Размер заготовки
        "stock_mass_kg":      "",   # Масса заготовки
        "clean_mass_kg":      "",   # Масса чистовая
        "material":           "",   # Материал из штампа
        "source":             "",
        "status":             "ОК",
        "error":              "",
        "recommendation_source": "",
        "recommendation_type": "",
        "standard_gost":       "",
        "dimensions_mm":       "",
        "allowance_mm":        "",
        "confidence":          "",
        "requires_confirmation": False,
        "conditional_density": False,
    }


# ============================================================
# Обработка одного PDF
# ============================================================

def process_one_pdf(pdf_path: str) -> dict:
    name = os.path.basename(pdf_path)
    result = _blank_result(pdf_path)

    try:
        ex = extract_from_pdf(pdf_path, max_pages=3)
        result["_raw_text"] = getattr(ex, "pdf_text", "") or ""
        raw_name = ex.part_name or name.replace(".pdf", "")
        # Убираем префикс из имени: "23_14_02_004_Тяга" → "Тяга"
        m_clean = re.match(r'^[\d_]+([А-ЯЁа-яёA-Za-z].*)', raw_name)
        if m_clean:
            raw_name = m_clean.group(1)
        # Заменяем оставшиеся одиночные подчёркивания на пробелы
        raw_name = raw_name.replace("_", " ").strip()
        result["part_name"]         = raw_name
        result["drawing_no"]        = extract_drawing_no(ex.pdf_text)
        result["drawing_sortament"] = extract_sortament_from_text(ex.pdf_text)
        result["clean_mass_kg"]     = extract_clean_mass(ex.pdf_text)
        result["material"]          = " ".join(
            x for x in (ex.material_mark or "", ex.material_gost or "") if x
        )

        etalon = lookup_etalon(ex.pdf_text, ex.part_name)
        if etalon:
            result["drawing_no"] = etalon.get("drawing_no", result["drawing_no"])
            # Берём наименование из базы — оно правильное (без номера чертежа)
            db_name = etalon.get("part_name", "")
            if db_name:
                m_c = re.match(r'^[\d_]+([А-ЯЁа-яёA-Za-z].*)', db_name)
                result["part_name"] = m_c.group(1).replace("_", " ").strip() if m_c else db_name

            new_sortament, stock_size, stock_mass = parse_result_line(
                etalon.get("result_line", "")
            )
            result["new_sortament"]  = new_sortament
            result["stock_size"]     = stock_size
            result["stock_mass_kg"]  = stock_mass
            # Чистовая масса: приоритет — из базы эталонов, иначе из штампа
            db_clean = etalon.get("mass_clean_kg", None)
            if db_clean is not None:
                result["clean_mass_kg"] = _fmt_mass_ru(db_clean)
            result["zagotovka_full"] = new_sortament
            result["source"]         = "база"
            return result

        # Алгоритм
        mark = normalize_mark(ex.material_mark or "")
        gost = normalize_gost(ex.material_gost or "")
        length_mm = ex.length_mm

        if not mark:
            result["status"] = "⚠ нет марки"
            result["error"]  = "Марка материала не найдена"
            return result
        if not gost:
            result["status"] = "⚠ нет ГОСТ"
            result["error"]  = "ГОСТ материала не найден"
            return result
        if not length_mm or length_mm <= 0:
            result["status"] = "⚠ нет длины"
            result["error"]  = "Длина детали не определена"
            return result

        try:
            res = calculate_missing_stock_line(ex, length_mm, mark, gost)
        except Exception as calc_err:
            result["status"] = "⚠ заготовка не определена"
            result["error"]  = str(calc_err)[:120]
            _register_case(pdf_path, ex, result, str(calc_err))
            logger.warn(f"PDF {name}: расчёт заготовки не удался: {calc_err}")
            return result
        new_sortament, stock_size, stock_mass = parse_result_line(res.result_line)

        result["new_sortament"]  = new_sortament
        result["stock_size"]     = stock_size
        result["stock_mass_kg"]  = stock_mass
        result["zagotovka_full"] = new_sortament
        result["source"]         = "RAG (ждёт подтверждения)" if getattr(res, "needs_confirmation", False) else "расчёт"
        _enqueue_if_guessed(res, ex, pdf_path)
        _apply_mass_check(result, pdf_path, ex)

    except Exception as e:
        result["status"] = "❌ ошибка"
        result["error"]  = str(e)[:120]
        logger.error(f"Пакетная обработка: ошибка {name}: {e}")

    return result


# ============================================================
# Обработка одного .cdw (КОМПАС)
# ============================================================

_STOCK_WORDS = (
    "уголок", "швеллер", "труба", "круг", "квадрат",
    "полоса", "лист", "двутавр", "шестигранник", "балка",
)


STATUS_ASSEMBLY = "Сборка (пропуск)"


def is_assembly(marking: str, name: str) -> bool:
    m = (marking or "").strip().upper()
    n = (name or "").lower()
    return (m.endswith(" СБ") or "сборочный чертеж" in n
            or "сборочный чертёж" in n)


def _sortament_from_library(card: dict) -> str:
    """
    Если деталь вставлена из библиотеки проката, сортамент лежит
    прямо в файле: 'Уголок неравнопол. ГОСТ 8510.frw'.
    """
    for ref in card.get("library_refs", []):
        base = os.path.splitext(ref)[0]
        if any(w in base.lower() for w in _STOCK_WORDS):
            return base.strip()
    return ""



STATUS_ANALOG = "⚠ аналог: проверить"


def _apply_analog(result: dict, card: dict, cdw_path: str = "") -> bool:
    """Размер заготовки у аналога из базы (то же наименование, сортамент и масса).
    Ответ только предложение: технолог подтверждает его в таблице."""
    try:
        from core import analogs
        mat0 = (card.get("material") or "").split(";")[0].strip()
        mass = card.get("mass")
        mass_f = float(str(mass).replace(",", ".")) if mass not in (None, "") else None
        # Габариты детали: контур листа или длина по размерам чертежа. Наименование
        # в поиске не участвует.
        part_dims = part_len = None
        try:
            from core import cdw_contour
            g = cdw_contour.part_gabarit(cdw_path, analogs.sort_head(mat0), mass_f, card.get("density"))
            if g:
                part_dims = (g[0], g[1])
            else:
                sec = cdw_dims.parse_section(mat0)
                if sec and sec.kind != "Лист" and mass_f:
                    pr = cdw_dims.propose_length(sec, cdw_dims.dimension_values(cdw_path), mass_f,
                                                 float(card.get("density") or 7850.0), 0.0)
                    part_len = pr.part_length_mm
        except Exception as e:                                   # noqa: BLE001
            logger.warn(f"Габариты для поиска аналога не получены: {e}")
        trace.step("аналог", (f"габарит детали {part_dims[0]:g}x{part_dims[1]:g}" if part_dims else
                              (f"длина детали {part_len:g}" if part_len else "габаритов детали нет, допуск по массе вдвое жёстче")))
        a = analogs.find_analog(card.get("name", ""), mat0, mass, drawing_db.load_db(),
                                drawing_no=card.get("marking", ""),
                                part_dims=part_dims, part_length=part_len)
    except Exception as e:                                       # noqa: BLE001
        logger.warn(f"Поиск аналога не удался: {e}")
        return False
    if not a.n:
        trace.step("аналог", a.reason or "не найден")
        return False
    if a.stock_mass_kg and mass_f and a.stock_mass_kg < mass_f:    # заготовка легче детали: аналог не годится
        trace.step("аналог", f"отброшен: масса заготовки {a.stock_mass_kg} меньше детали {mass_f}")
        return False
    trace.step("аналог", f"{a.size_text}; найдено {a.n}, совпали {a.n_agree}, {a.confidence}; "
               f"источники {', '.join(a.sources[:3])}")
    result["status"] = STATUS_ANALOG
    result["new_sortament"] = mat0
    result["zagotovka_full"] = mat0
    result["stock_size"] = a.size_text
    result["stock_mass_kg"] = _fmt_mass_ru(a.stock_mass_kg) if a.stock_mass_kg else ""
    result["error"] = (f"Размер взят у аналога из базы ({', '.join(a.sources[:3])}; "
                       f"{a.n_agree} из {a.n} совпали, {a.confidence} уверенность): проверьте")
    result["source"] = "CDW+аналог"
    return True

STATUS_CONTOUR = "⚠ контур: проверить"
STATUS_DB_MISMATCH = "⚠ расхождение с базой"


def _crosscheck_with_db(result: dict, card: dict, etalon: dict) -> None:
    """Сверка штампа CDW с записью базы: расхождение помечается, а не скрывается;
    недостающая чистая масса в записи базы дополняется из чертежа."""
    try:
        from core import crosscheck
        notes = crosscheck.compare(card, etalon)
        from_tech = etalon.get("source") == "excel_import"
        if notes and from_tech:
            # Запись проверена технологом: его ответ главный, расхождение со штампом
            # остаётся только в журнале и не превращается в ошибку строки
            trace.step("сверка с базой", "расхождение со штампом (ответ технолога главный): " + "; ".join(notes))
            notes = []
        else:
            trace.step("сверка с базой", "; ".join(notes) if notes else "штамп и база согласованы")
        if notes:
            result["status"] = STATUS_DB_MISMATCH
            result["error"] = "Данные чертежа и базы расходятся: " + "; ".join(notes) + ". Проверьте"
        m = crosscheck.missing_clean_mass(card, etalon)
        if m and etalon.get("drawing_no"):
            etalon["mass_clean_kg"] = m
            drawing_db.upsert_by_drawing_no(dict(etalon))
    except Exception as e:                                       # noqa: BLE001
        logger.warn(f"Сверка с базой не удалась: {e}")


def _apply_contour(result: dict, card: dict, cdw_path: str) -> bool:
    """Размер листа по контуру чертежа (габарит, проверенный по массе).
    Только предложение: технолог подтверждает его в таблице."""
    try:
        from core import analogs, cdw_contour
        mat0 = (card.get("material") or "").split(";")[0].strip()
        if not analogs.sort_head(mat0).startswith("лист"):
            return False
        mass = card.get("mass")
        mass_f = float(str(mass).replace(",", ".")) if mass not in (None, "") else None
        dens = card.get("density")
        dens_f = float(str(dens).replace(",", ".")) if dens not in (None, "") else None
        ra_v = cdw_contour.parse_ra(card.get("roughness", ""))
        c = cdw_contour.propose_sheet(cdw_path, mat0, mass_f, dens_f, ra_v)
    except Exception as e:                                       # noqa: BLE001
        logger.warn(f"Контур листа не определён: {e}")
        return False
    from core import cdw_contour as _cc
    trace.step("контур", (f"HxL={c.h_mm:g}x{c.l_mm:g} ({c.method}, {c.note})" if c
                          else "предложения нет: " + "; ".join(_cc.last_debug)))
    if c is None:
        return False
    from_model = c.method in ("параметры модели", "эскиз модели")
    mat_show = re.sub(r"\s*;\s*", "/ ", (card.get("material") or mat0).strip()) if from_model else mat0
    result["new_sortament"] = mat_show
    result["zagotovka_full"] = mat_show
    if from_model:
        result["drawing_sortament"] = ""      # то же самое уже в «Заготовка»
    result["stock_size"] = (f"HxL = {c.h_mm:g}x{c.l_mm:g}" if from_model
                            else f"HxL={c.h_mm:g}x{c.l_mm:g}")
    result["stock_mass_kg"] = _fmt_mass_ru(round(c.blank_mass_kg, 2) if from_model else c.blank_mass_kg)
    if from_model:
        # размер прочитан из самой модели: строка без пометок, как есть
        result["status"] = "ОК"
        result["error"] = ""
        result["source"] = "M3D"
    else:
        result["status"] = STATUS_CONTOUR
        result["error"] = (f"Размер листа по контуру ({c.confidence} уверенность): "
                           "нет в базе технолога, проверьте")
        result["source"] = "CDW+контур"
    return True


_FNAME_RE = re.compile(r"^\s*(\d[\d.\-]*\d)(\s+СБ)?(?:\s+(.+))?$", re.I)


def _fill_from_filename(card: dict, cdw_path: str, result: dict) -> None:
    """Если в свойствах файла нет обозначения или наименования (конструктор
    заполнил только штамп), берём их из имени файла: «935028.01.08.005 Прокладка.cdw».
    Строка помечается в Excel, чтобы технолог проверил."""
    if card.get("marking") and card.get("name"):
        return
    stem = os.path.splitext(os.path.basename(cdw_path))[0]
    m = _FNAME_RE.match(stem)
    if not m:
        trace.step("чтение", "в свойствах нет обозначения/наименования, из имени файла не разобрать")
        return
    used = []
    if not card.get("marking"):
        card["marking"] = m.group(1) + (" СБ" if m.group(2) else "")
        used.append("обозначение")
    if not card.get("name") and m.group(3):
        card["name"] = m.group(3).strip()
        used.append("наименование")
    if used:
        result["note"] = f"{' и '.join(used).capitalize()} взято из имени файла: проверьте по штампу"
        trace.step("чтение", f"в свойствах файла пусто, {' и '.join(used)} взято из имени файла",
                   marking=card.get("marking"), name=card.get("name"))


def _propose_from_dims(cdw_path: str, card: dict):
    """Предложение длины заготовки по размерам чертежа и массе. None, если
    сортамент в штампе не линейный или размеров нет."""
    try:
        sec = cdw_dims.parse_section(card.get("material") or "")
        if sec is None:
            return None
        dens = card.get("density") or 7850.0
        default_allow = float(settings.load_settings().get("stock_allowance_mm", cdw_dims.DEFAULT_ALLOWANCE_MM))
        try:
            from core import allowance
            allow, _n, _learned = allowance.get(sec.kind, default_allow)
            trace.step("припуск", f"{sec.kind}: {allow:g} мм, наблюдений {_n}, "
                       f"{'выучен' if _learned else 'из настроек'}")
        except Exception:                                       # noqa: BLE001
            allow = default_allow
        return cdw_dims.propose_length(
            sec, cdw_dims.dimension_values(cdw_path),
            card.get("mass") or 0.0, float(dens), allow)
    except Exception as e:                                    # noqa: BLE001
        logger.warn(f"Размеры из CDW не прочитаны: {e}")
        return None


def process_one_cdw(cdw_path: str) -> dict:
    """
    Чертёж КОМПАС читается структурно: обозначение, наименование,
    материал, плотность, масса чистовая берутся из файла точно.
    """
    name = os.path.basename(cdw_path)
    result = _blank_result(cdw_path)

    try:
        ex   = cdw_bridge.extract_from_cdw(cdw_path)
        result["_raw_text"] = getattr(ex, "pdf_text", "") or ""
        card = getattr(ex, "cdw_card", {}) or {}
        _fill_from_filename(card, cdw_path, result)

        result["drawing_no"]    = card.get("marking", "")
        result["part_name"]     = card.get("name", "") or os.path.splitext(name)[0]
        result["material"]      = card.get("material", "")
        result["clean_mass_kg"] = _fmt_mass_ru(card.get("mass"))
        trace.step("чтение", f"обозначение {card.get('marking', '')}, «{card.get('name', '')}», "
                   f"штамп «{card.get('material', '')}», масса {card.get('mass')}, "
                   f"плотность {card.get('density')}")

        if is_assembly(card.get("marking", ""), card.get("name", "")):
            result["status"] = STATUS_ASSEMBLY
            result["error"]  = "Сборочный чертёж: заготовка не рассчитывается"
            result["source"] = "CDW"
            return result

        lib = _sortament_from_library(card)
        if lib:
            result["drawing_sortament"] = f"{lib} / {card.get('material', '')}".strip(" /")
        else:
            result["drawing_sortament"] = card.get("material", "")

        # 1) База эталонов.
        # Для CDW обозначение известно ТОЧНО — это свойство marking из файла,
        # поэтому ищем сразу по нему. Разбирать номер из текста не нужно и
        # опасно: _extract_drawing_no() рассчитан на формат 23.14.02.004 и
        # из «290426.00.00.141» выдаёт обрезанное «00.00.141».
        etalon = None
        marking = (card.get("marking") or "").strip()
        if marking:
            finder = getattr(drawing_db, "lookup_by_drawing_no", None)
            if finder:
                try:
                    etalon = finder(marking)
                except Exception as e:                       # noqa: BLE001
                    logger.warn(f"Поиск эталона по обозначению не удался: {e}")
        if not etalon:
            etalon = lookup_etalon(ex.pdf_text, ex.part_name)
        if etalon:
            trace.step("база", f"найдена запись {etalon.get('drawing_no', '')}: "
                       f"{(etalon.get('result_line') or '').replace(chr(10), ' | ')}")
            db_name = etalon.get("part_name", "")
            if db_name and not result["part_name"]:
                result["part_name"] = db_name
            new_sortament, stock_size, stock_mass = parse_result_line(
                etalon.get("result_line", "")
            )
            result["new_sortament"]  = new_sortament
            result["stock_size"]     = stock_size
            result["stock_mass_kg"]  = stock_mass
            result["zagotovka_full"] = new_sortament
            result["source"]         = "CDW+база"
            # В файле нет массы детали: берём из записи базы (ответ технолога)
            if etalon.get("mass_clean_kg") and (
                    not result.get("clean_mass_kg") or etalon.get("source") == "excel_import"):
                result["clean_mass_kg"] = _fmt_mass_ru(etalon.get("mass_clean_kg"))
            # Обозначение из имени файла подтверждено базой (то же наименование):
            # пометку «проверьте по штампу» снимаем
            if ("взято из имени файла" in (result.get("note") or "") and db_name
                    and db_name.strip().lower() == (card.get("name") or "").strip().lower()):
                result["note"] = ""
            _crosscheck_with_db(result, card, etalon)
            return result
        trace.step("база", "записи по обозначению нет, ищу аналог/контур/размеры")

        # 2) Расчёт
        mark = normalize_mark(ex.material_mark or "")
        gost = normalize_gost(ex.material_gost or "")

        if not mark:
            result["status"] = "⚠ нет марки"
            result["error"]  = "Материал в штампе КОМПАСа пуст"
            result["source"] = "CDW"
            return result
        if not ex.length_mm or ex.length_mm <= 0:
            if _apply_analog(result, card, cdw_path):
                _register_case(cdw_path, ex, result, result["error"])
                return result
            if _apply_contour(result, card, cdw_path):
                _register_case(cdw_path, ex, result, result["error"])
                return result
            prop = _propose_from_dims(cdw_path, card)
            trace.step("размеры", (f"деталь {prop.part_length_mm:g} мм, заготовка {prop.blank_length_mm:g} мм, "
                                   f"{prop.confidence}") if (prop is not None and prop.blank_length_mm)
                       else "длину по размерам предложить не удалось")
            if prop is not None and prop.blank_length_mm:
                sec = cdw_dims.parse_section(card.get("material") or "")
                result["status"] = "⚠ проверить длину"
                result["new_sortament"] = (card.get("material") or "").split(";")[0].strip()
                result["zagotovka_full"] = result["new_sortament"]
                result["stock_size"] = f"{sec.kind} {'х'.join(f'{v:g}' for v in sec.sizes)}, L={prop.blank_length_mm:g}"
                result["part_length_mm"] = prop.part_length_mm
                result["stock_mass_kg"] = _fmt_mass_ru(round(prop.blank_mass_kg, 2))
                result["error"] = (f"Длина предложена по размерам чертежа ({prop.confidence} уверенность): "
                                   f"деталь {prop.part_length_mm:g} мм + припуск. {prop.note}").strip()
                result["source"] = "CDW+размеры"
                _register_case(cdw_path, ex, result, result["error"])
                return result
            # Паспортные данные всё равно годные — отдаём их, отметив пробел
            result["status"] = "⚠ нет длины"
            mat0 = (card.get("material") or "").split(";")[0].strip()
            if mat0.split(" ")[0].lower() in _STOCK_WORDS + ("профиль",):
                result["error"] = (f"В штампе указан сортамент «{mat0}»; "
                                   "габариты заготовки в файле не заданы")
                # Сортамент и марка из штампа точны: отдаём их технологу,
                # размер заготовки (для листа это контур) остаётся пустым.
                result["new_sortament"] = mat0
            else:
                result["error"] = ("Размеры не параметризованы в чертеже — "
                                   "длина заготовки не определена")
                if mat0:
                    result["new_sortament"] = mat0
            result["source"] = "CDW"
            return result

        # Паспортные данные уже прочитаны и верны. Если расчёт заготовки
        # не вышел — это НЕ ошибка чтения файла, а нехватка исходных данных.
        # Строку сохраняем целиком, помечая только незакрытую часть.
        try:
            res = calculate_missing_stock_line(ex, ex.length_mm, mark, gost or "")
        except Exception as calc_err:
            result["status"] = "⚠ заготовка не определена"
            result["error"]  = str(calc_err)[:120]
            result["source"] = "CDW"
            _register_case(cdw_path, ex, result, str(calc_err))
            logger.warn(f"CDW {name}: расчёт заготовки не удался: {calc_err}")
            return result

        new_sortament, stock_size, stock_mass = parse_result_line(res.result_line)
        trace.step("формулы", f"длина детали {ex.length_mm} мм → {res.result_line.replace(chr(10), ' | ')}")

        result["new_sortament"]  = new_sortament
        result["stock_size"]     = stock_size
        result["stock_mass_kg"]  = stock_mass
        result["zagotovka_full"] = new_sortament
        result["source"]         = "CDW+RAG (ждёт подтверждения)" if getattr(res, "needs_confirmation", False) else "CDW+расчёт"
        _enqueue_if_guessed(res, ex, cdw_path)
        _apply_mass_check(result, cdw_path, ex)

    except Exception as e:
        result["status"] = "❌ ошибка"
        result["error"]  = str(e)[:120]
        logger.error(f"Пакетная обработка CDW: ошибка {name}: {e}")

    return result


# ============================================================
# Обработка одного .m3d/.a3d (КОМПАС, модель)
# ============================================================
#
# В .m3d геометрия закрыта (формат C3D) — ни длины, ни диаметра оттуда не
# получить без КОМПАСа/экспорта в STEP (см. ui/screens/model3d_tool.py и
# integrations/kompas/adapter.py). Здесь — то же самое честное поведение,
# что и в живом КОМПАС-адаптере: если деталь нашлась в базе эталонов по
# обозначению — отдаём полный результат как для CDW; если нет — отдаём то,
# что реально прочитано (материал, масса), и пишем прямым текстом, что
# заготовка не определена, а не подставляем случайное число.

def _m3d_card(info) -> dict:
    """Карточка детали из свойств .m3d в том же виде, что у чертежа CDW."""
    mat = (info.material or "").replace("$d", " ").replace("$", "")
    mat = re.sub(r"\s+", " ", mat).strip()
    return {"marking": info.drawing_no, "name": info.part_name, "material": mat,
            "mass": info.mass_kg, "density": info.density, "roughness": ""}


# Точное совпадение по обозначению проверяется первым. Аналоги не превращаются
# в эталоны и остаются помеченными как требующие проверки.
M3D_USE_BASE = True


def _normalize_m3d_body_dims(value):
    """Accept an unwrapped dimension triple or the worker.body response mapping."""
    if isinstance(value, dict):
        value = value.get("dims")
    if not isinstance(value, (tuple, list)) or len(value) != 3:
        return None
    try:
        dims = tuple(float(v) for v in value)
    except (TypeError, ValueError):
        return None
    if any(not math.isfinite(v) or v <= 0 for v in dims):
        return None
    return dims


def _m3d_dims_text(dims) -> str:
    return "×".join(f"{float(v):g}" for v in dims) if dims else ""


def _m3d_recommendation_diag(message: str) -> None:
    """Write stock-selection diagnostics both to app log and KOMPAS batch log."""
    line = "M3D подбор: " + str(message)
    logger.info(line)
    try:
        from integrations.kompas.batch import _write_log_file
        _write_log_file(line)
    except Exception:                                      # noqa: BLE001
        pass


def _m3d_step_recommendation(m3d_path: str, info, result: dict, body=None) -> bool:
    """Временно экспортирует модель через фоновый КОМПАС и анализирует STEP.

    Материал не выводится из геометрии. Если плотность отсутствует, расчётная
    масса явно помечается как условная (7850 кг/м³) и результат требует проверки.
    """
    from integrations.kompas.client import KompasWorker
    from core.step_reader import read_step, DEFAULT_DENSITY
    from core.engine import compute_blank_from_step_model

    try:
        # On Windows, KOMPAS/OpenCASCADE may keep a handle to the exported STEP
        # briefly after analysis.  TemporaryDirectory's default cleanup raises
        # PermissionError in that case, which used to discard an otherwise
        # successful recommendation and replace it with the no-geometry fallback.
        # Ignore only cleanup failures; export/read errors still follow the normal
        # error path, and the OS can remove the leftover temp file later.
        with tempfile.TemporaryDirectory(
                prefix="otk_m3d_step_", ignore_cleanup_errors=True) as td:
            step_path = os.path.join(td, "recommendation.step")
            worker = KompasWorker()
            try:
                body_dims = _normalize_m3d_body_dims(
                    body if body is not None else result.get("_body_dims_mm")
                )
                body_source = result.get("_dimensions_source", "argument body")
                _m3d_recommendation_diag(
                    f"{os.path.basename(m3d_path)}: body input type={type(body).__name__}, "
                    f"value={body!r}; normalized={body_dims!r}; source={body_source}"
                )
                if body_dims is None:
                    try:
                        measured = worker.body(m3d_path)
                        body_dims = _normalize_m3d_body_dims(measured)
                        body_source = ("worker.body/GetGabarit" if body_dims
                                       else "worker.body: размеры недоступны")
                        _m3d_recommendation_diag(
                            f"{os.path.basename(m3d_path)}: worker.body response "
                            f"type={type(measured).__name__}, value={measured!r}; "
                            f"normalized={body_dims!r}"
                        )
                    except Exception as body_error:                  # noqa: BLE001
                        body_dims = None
                        body_source = "worker.body: exception"
                        _m3d_recommendation_diag(
                            f"{os.path.basename(m3d_path)}: worker.body raised "
                            f"{type(body_error).__name__}: {body_error}"
                        )
                if body_dims is not None:
                    result["_body_dims_mm"] = body_dims
                    result["_dimensions_source"] = body_source
                    result["dimensions_mm"] = _m3d_dims_text(body_dims)
                exported = worker.step(m3d_path, step_path)
            finally:
                worker.close()
            if not exported.get("ok") or not os.path.isfile(step_path):
                attempts = [str(x) for x in (exported.get("attempts") or [])]
                # Preserve the exact COM method failures in the user-data log so
                # an unsupported KOMPAS API route is diagnosable from the next run.
                try:
                    from integrations.kompas.batch import _write_log_file
                    detail = " | ".join(attempts) or str(exported.get("error") or "ошибка экспорта")
                    _write_log_file(
                        f"STEP экспорт не выполнен: {os.path.basename(m3d_path)}: {detail}"
                    )
                except Exception:
                    pass
                result["error"] = "STEP-анализ недоступен: " + str(
                    exported.get("error") or "ошибка экспорта"
                )
                return False
            density_known = bool(info.density)
            density = float(info.density) if density_known else DEFAULT_DENSITY
            model = read_step(step_path, density=density if density_known else None)
            if not model:
                result["error"] = "Временный STEP не удалось прочитать OpenCASCADE"
                _m3d_recommendation_diag(
                    f"{os.path.basename(m3d_path)}: no STEP model; "
                    f"body={result.get('_body_dims_mm')!r}; "
                    f"source={result.get('_dimensions_source')!r}"
                )
                return False
            body_dims = _normalize_m3d_body_dims(result.get("_body_dims_mm"))
            if body_dims is None:
                result["dimensions_mm"] = _m3d_dims_text((model.dx, model.dy, model.dz))
                result["_dimensions_source"] = "STEP/OpenCASCADE"
            _m3d_recommendation_diag(
                f"{os.path.basename(m3d_path)}: STEP shape={model.shape_type!r}; "
                f"STEP dims=({model.dx!r}, {model.dy!r}, {model.dz!r}) mm; "
                f"length={model.length_mm!r} mm; volume={model.volume_mm3!r} mm3; "
                f"blank volume={getattr(model, 'blank_volume_mm3', None)!r} mm3; hint={getattr(model, 'stock_size_hint', None)!r}; "
                f"evidence={getattr(model, 'shape_evidence', None)!r}; body={body_dims!r} mm from "
                f"{result.get('_dimensions_source')!r}"
            )
            # KOMPAS body bounds can retain end bosses/flats omitted from a
            # simplified STEP export. For round stock, never choose a bar smaller
            # than the measured cross-section of the actual M3D body.
            if model.shape_type == "Круг" and body_dims:
                model_dims = sorted((float(model.dx), float(model.dy), float(model.dz)), reverse=True)
                body_sorted = sorted(body_dims, reverse=True)
                if (model_dims[0] > 1.8 * model_dims[1]
                        and body_sorted[0] > 1.8 * body_sorted[1]):
                    if body_sorted[1] > model_dims[1]:
                        model.dx, model.dy, model.dz = body_dims
                        model.length_mm = body_sorted[0]
                        model.width_mm = body_sorted[1]
                        model.thickness_mm = body_sorted[2]
                        _m3d_recommendation_diag(
                            f"{os.path.basename(m3d_path)}: round STEP bounds reconciled "
                            f"with worker.body: STEP={model_dims!r} mm, body={body_dims!r} mm; "
                            f"round diameter axis={body_sorted[1]:g} mm"
                        )
            supported = {
                "Лист", "Круг", "Труба", "Квадрат", "ТрубаПроф",
                "Двутавр", "Швеллер", "Уголок", "УголокНеравн",
            }
            if model.shape_type not in supported:
                catalog_stock = m3d_stock.recommend_from_catalog_geometry(
                    result.get("part_name"), [model.dx, model.dy, model.dz],
                    info.material, info.mass_kg, info.density,
                    _m3d_side_allowance()
                )
                if catalog_stock is not None:
                    _fill_from_stock(result, _m3d_card(info), catalog_stock, info)
                    result["recommendation_source"] = catalog_stock.method
                    result["confidence"] = "средняя"
                    result["requires_confirmation"] = True
                    result["error"] = (
                        "Подобран стандартный профиль по габаритам и массе; "
                        "сверьте материал и наличие у поставщика."
                    )
                    return True
                # STEP bbox does not identify a purchasable assortment. Never
                # publish the bounding box as a rectangular stock recommendation.
                result["clean_mass_kg"] = (
                    result.get("clean_mass_kg")
                    or _fmt_mass_ru(info.mass_kg or model.mass_part_kg or 0)
                )
                result["recommendation_source"] = (
                    "Габарит STEP; точное сечение профиля не распознано"
                )
                result["recommendation_type"] = "Требуется определить профиль"
                result["confidence"] = "низкая"
                result["conditional_density"] = not density_known
                result["requires_confirmation"] = True
                result["dimensions_mm"] = (
                    f"{model.dx:g}×{model.dy:g}×{model.dz:g}"
                )
                result["standard_gost"] = ""
                result["error"] = (
                    f"Тип сечения «{model.shape_type or 'не определён'}» "
                    "не распознан. Габариты детали не являются размером проката; "
                    "стандартный типоразмер не назначен."
                    + (" Плотность 7850 кг/м³ условная." if not density_known else "")
                )
                return False
            calc = compute_blank_from_step_model(
                model, "", "", density, _m3d_side_allowance(), "STEP из временной копии M3D"
            )
            part_mass = float(info.mass_kg or calc.get("mass_part_kg") or 0)
            if part_mass > 0 and calc.get("mass_blank_kg", 0) < part_mass * 0.98:
                result["error"] = (
                    f"Масса стандартного проката ({calc.get('mass_blank_kg', 0):.3f} кг) "
                    f"меньше массы детали ({part_mass:.3f} кг); предложение отклонено."
                )
                detail = (
                    f"{os.path.basename(m3d_path)}: candidate rejected; "
                    f"shape={model.shape_type!r}; STEP dims=({model.dx:g}, {model.dy:g}, "
                    f"{model.dz:g}) mm; body={body_dims!r} mm; "
                    f"assortment={calc.get('stock_desc')!r}; size={calc.get('size_str')!r}; "
                    f"rho={density:g} kg/m3 (M3D density known={density_known}); "
                    f"blank mass={calc.get('mass_blank_kg', 0):.6f} kg; "
                    f"part mass={part_mass:.6f} kg; allowance={_m3d_side_allowance():g} mm"
                )
                if model.shape_type == "Круг":
                    match = re.search(
                        r"Круг\s*([0-9]+(?:[.,][0-9]+)?).*?L\s*=\s*([0-9]+(?:[.,][0-9]+)?)",
                        str(calc.get("size_str", "")), re.I
                    )
                    if match:
                        d_mm = float(match.group(1).replace(",", "."))
                        l_mm = float(match.group(2).replace(",", "."))
                        d_m, l_m = d_mm / 1000.0, l_mm / 1000.0
                        volume_m3 = math.pi * d_m ** 2 / 4.0 * l_m
                        formula_mass = volume_m3 * density
                        detail += (
                            f"; formula=pi*(D/1000)^2/4*(L/1000)*rho; "
                            f"D={d_mm:g} mm; L={l_mm:g} mm; rho={density:g} kg/m3; "
                            f"volume={volume_m3:.9f} m3; formula mass={formula_mass:.6f} kg"
                        )
                result["error"] += " Диагностика: " + detail
                _m3d_recommendation_diag(detail)
                return False
            if not calc.get("ok"):
                result["error"] = "Тип заготовки неоднозначен: " + calc.get("message", "")[:150]
                return False
            result["new_sortament"] = calc["stock_desc"]
            result["zagotovka_full"] = calc["stock_desc"]
            result["stock_size"] = calc["size_str"]
            result["stock_mass_kg"] = _fmt_blank_mass(calc["mass_blank_kg"])
            if not result.get("clean_mass_kg"):
                result["clean_mass_kg"] = _fmt_mass_ru(calc["mass_part_kg"])
            result["source"] = "M3D+STEP"
            result["status"] = "⚠ проверить"
            result["recommendation_source"] = (
                f"{getattr(model, 'shape_evidence', '') or 'Геометрия STEP, OpenCASCADE'}; "
                "семейство сортамента по ГОСТ"
            )
            confidence = getattr(model, "shape_confidence", "средняя") or "средняя"
            # Geometry may be classified with high confidence while the exact
            # nominal row is still absent from our structured GOST catalog.
            # Keep the recommendation confidence aligned with that limitation.
            if (model.shape_type in {"Двутавр", "Швеллер", "Уголок", "УголокНеравн", "ТрубаПроф"}
                    and confidence == "высокая"):
                confidence = "средняя"
            result["confidence"] = confidence
            result["conditional_density"] = not density_known
            result["requires_confirmation"] = True
            result["recommendation_type"] = {
                "УголокНеравн": "Уголок неравнополочный",
                "ТрубаПроф": "Труба профильная",
            }.get(model.shape_type, model.shape_type)
            result["dimensions_mm"] = _m3d_dims_text(body_dims or (model.dx, model.dy, model.dz))
            gost_match = re.search(r"ГОСТ\s*[0-9][0-9.\-]*", calc["stock_desc"], re.I)
            result["standard_gost"] = gost_match.group(0) if gost_match else ""
            result["allowance_mm"] = _m3d_side_allowance()
            density_note = "плотность условная 7850 кг/м³" if not density_known else f"плотность {density:g} кг/м³ из M3D"
            profile_note = (
                " Номер ГОСТ-сортамента по измеренному сечению автоматически не присвоен; "
                "сверьте номинальный профиль и припуски по таблице ГОСТ."
                if model.shape_type in {"Двутавр", "Швеллер", "Уголок", "УголокНеравн", "ТрубаПроф"}
                else ""
            )
            tube_rejected_note = (
                " Трубная гипотеза отклонена: кольцевой объём STEP меньше объёма детали; "
                "выбран сплошной круг, наружный цилиндр и расчётная масса заготовки "
                "проверены по STEP и плотности M3D."
                if "трубное сечение STEP отклонено" in str(getattr(model, "stock_size_hint", ""))
                else ""
            )
            result["error"] = (f"Рекомендация по геометрии STEP; уверенность: {result['confidence']}; "
                                f"обязательное подтверждение технологом; {density_note}. "
                                "Материал по геометрии не определялся." + profile_note + tube_rejected_note)
            return True
    except Exception as e:  # noqa: BLE001
        logger.warn(f"M3D STEP-анализ {os.path.basename(m3d_path)}: {e}")
        result["error"] = f"STEP-анализ недоступен: {str(e)[:120]}"
        return False


def _fmt_blank_mass(v) -> str:
    """Масса заготовки: два знака, округление половины вверх, без хвостовых нулей."""
    from decimal import Decimal, ROUND_HALF_UP
    q = Decimal(repr(round(float(v), 6))).quantize(Decimal("0.01"), ROUND_HALF_UP)
    return format(q.normalize(), "f").replace(".", ",") if q != q.to_integral() else str(int(q))


def _m3d_unavailable_fallback(result: dict, info, reason: str) -> None:
    """Оставляет в строке полезный следующий шаг, когда геометрию прочитать нельзя."""
    material = str(getattr(info, "material", "") or "").strip()
    part_mass = getattr(info, "mass_kg", None)
    # A material grade is not an assortment. Keep the assortment/size/mass
    # fields empty so Excel cannot present the grade as a duplicated stock pick.
    result["new_sortament"] = ""
    result["zagotovka_full"] = ""
    result["stock_size"] = ""
    result["stock_mass_kg"] = ""
    result["clean_mass_kg"] = result.get("clean_mass_kg") or _fmt_mass_ru(part_mass)
    result["source"] = "M3D: требуется подтверждение"
    result["status"] = "⚠ проверить"
    result["recommendation_source"] = "Свойства M3D; STEP-анализ недоступен"
    result["recommendation_type"] = "Уточнить по геометрии"
    result["confidence"] = "низкая"
    result["requires_confirmation"] = True
    result["error"] = (f"Материал из M3D: {material or 'не указан'}; сортамент, размер "
                        f"и масса заготовки не определены. Причина: {reason}")


def _fill_from_stock(result: dict, card: dict, stock, info) -> None:
    """Строка по заготовке, прочитанной из самой модели."""
    theoretical = str(stock.method or "").startswith("теоретическая рекомендация")
    mat_show = (stock.section if theoretical else
                re.sub(r"\s*;\s*", "/ ", (card.get("material") or "").strip()))
    result["new_sortament"] = mat_show
    result["zagotovka_full"] = mat_show
    result["drawing_sortament"] = ""          # то же самое уже в «Заготовка»
    result["stock_size"] = stock.size_text
    result["recommendation_type"] = stock.section or ("Лист" if stock.kind == "sheet" else "")
    result["recommendation_source"] = stock.method or "Свойства M3D и габариты модели"
    result["confidence"] = "средняя" if stock.method else "низкая"
    result["requires_confirmation"] = True
    result["allowance_mm"] = _m3d_side_allowance()
    gost_match = re.search(r"ГОСТ\s*[0-9][0-9.\-]*", mat_show, re.I)
    result["standard_gost"] = gost_match.group(0) if gost_match else ""
    if stock.blank_mass_kg is not None:
        result["stock_mass_kg"] = _fmt_blank_mass(stock.blank_mass_kg)
    result["source"] = "КОМПАС" if "КОМПАС" in (stock.method or "") else "M3D"
    if theoretical:
        result["status"] = "⚠ рекомендация: подтвердить"
        result["source"] = "M3D+КОМПАС+STEP (теоретический сортамент)"
        return
    if stock.method == "эскиз модели":
        result["status"] = STATUS_CONTOUR
        result["error"] = "Размер листа по эскизу модели (средняя уверенность): проверьте"
        return
    result["status"] = "ОК"
    result["error"] = ""
    mm, bm = info.mass_kg, stock.blank_mass_kg
    if mm and bm and mm > bm * 1.005:
        result["error"] = (f"Масса в модели ({_fmt_mass_ru(mm)}) больше массы заготовки "
                           f"({_fmt_mass_ru(round(bm, 3))})")


def _m3d_side_allowance() -> float:
    try:
        return max(0.0, float(str(settings.load_settings().get("m3d_allowance_side_mm", "5")).replace(",", ".")))
    except (TypeError, ValueError):
        return 5.0


def process_one_m3d(m3d_path: str, emb: dict = None, base=None, body=None, kmass=None,
                    stock_hint=None) -> dict:
    """Модель КОМПАС (.m3d) читается по своему содержимому: свойства (обозначение,
    наименование, сортамент, марка, масса) и габарит тела (core.m3d_stock).
    emb: одно из исполнений модели (-01, -02), base: заготовка основного
    исполнения, чья геометрия общая для всех. Результат: словарь строки; сама
    заготовка лежит в result["_stock"] для следующих исполнений."""
    from core.m3d_reader import read_m3d
    from core import m3d_stock

    name = os.path.basename(m3d_path)
    result = _blank_result(m3d_path)
    trace.step("начало", "модель .m3d: читаются свойства и габарит тела")

    try:
        info = read_m3d(m3d_path)
        if info is None:
            result["status"] = "❌ ошибка"
            result["error"]  = "Не удалось прочитать .m3d (не ZIP-контейнер КОМПАС, либо нет свойств детали)"
            return result
        if emb:
            info.drawing_no = emb.get("drawing_no") or info.drawing_no
            info.part_name = emb.get("part_name") or info.part_name
            info.material = emb.get("material") or info.material
            info.mass_kg = emb.get("mass_kg") or info.mass_kg
            info.density = emb.get("density") or info.density
        mass_note = ""
        if kmass and kmass > 0:
            # масса исполнения, пересчитанная самим КОМПАС при открытии модели, надёжнее сохранённой в файле
            if info.mass_kg and abs(kmass - info.mass_kg) > 0.01 * kmass:
                mass_note = (f"Масса по КОМПАС {_fmt_mass_ru(round(kmass, 3))} "
                             f"(в файле сохранена {_fmt_mass_ru(info.mass_kg)})")
            info.mass_kg = round(kmass, 4)

        body_dims = _normalize_m3d_body_dims(body)
        if body_dims is not None:
            result["_body_dims_mm"] = body_dims
            result["_dimensions_source"] = "worker.body/GetGabarit (batch pass)"
            result["dimensions_mm"] = _m3d_dims_text(body_dims)
            _m3d_recommendation_diag(
                f"{name}: process_one_m3d body type={type(body).__name__}, value={body!r}; "
                f"normalized={body_dims!r}"
            )
        card = _m3d_card(info)
        result["_raw_text"]     = info.protocol
        result["drawing_no"]    = info.drawing_no
        result["part_name"]     = info.part_name or os.path.splitext(name)[0]
        result["material"]      = card["material"]      # без служебных «$d…$» из КОМПАС
        result["clean_mass_kg"] = _fmt_mass_ru(info.mass_kg)
        result["drawing_sortament"] = card["material"]
        trace.step("чтение", f"обозначение {info.drawing_no}, «{info.part_name}», материал «{card['material']}», "
                   f"масса {info.mass_kg}, плотность {info.density}")

        etalon = None
        marking = (info.drawing_no or "").strip()
        if marking and M3D_USE_BASE:
            finder = getattr(drawing_db, "lookup_by_drawing_no_readonly", None)
            if finder:
                try:
                    etalon = finder(marking)
                except Exception as e:                       # noqa: BLE001
                    logger.warn(f"Поиск эталона по обозначению не удался: {e}")

        if etalon:
            trace.step("база", f"найдена запись {etalon.get('drawing_no', '')}: "
                       f"{(etalon.get('result_line') or '').replace(chr(10), ' | ')}")
            new_sortament, stock_size, stock_mass = parse_result_line(etalon.get("result_line", ""))
            result["new_sortament"]  = new_sortament
            result["stock_size"]     = stock_size
            result["stock_mass_kg"]  = stock_mass
            result["zagotovka_full"] = new_sortament
            result["source"]         = "M3D+база"
            result["recommendation_source"] = "Точное совпадение обозначения в drawing_db.json"
            result["confidence"] = "высокая"
            result["requires_confirmation"] = False
            gost_match = re.search(r"ГОСТ\s*[0-9][0-9.\-]*", new_sortament, re.I)
            result["standard_gost"] = gost_match.group(0) if gost_match else ""
            if etalon.get("source") == "excel_import" and etalon.get("mass_clean_kg"):
                result["clean_mass_kg"] = _fmt_mass_ru(etalon.get("mass_clean_kg"))
            return result

        mat0 = card["material"].split(";")[0].strip()
        has_sortament = bool(
            m3d_stock._linear_section(m3d_stock._head(mat0))
            or re.match(r"^\s*(лист|жесть|полоса|шестигранник)\b", mat0, re.I)
        )

        if M3D_USE_BASE and _apply_analog(result, card, m3d_path):
            result["source"] = "M3D+аналог"
            result["recommendation_source"] = "Похожая эталонная деталь (аналог)"
            result["confidence"] = "низкая"
            result["requires_confirmation"] = True
            return result

        stock = None
        est_note = ""
        if body_dims:
            stock = m3d_stock.stock_from_body(body_dims, info.material, info.mass_kg, info.density)
            if stock is None:
                # габарит не равен заготовке (гнутая или составная деталь): сначала чтение
                # по файлу, если оно сходится по массе, иначе оценка по габариту и массе
                try:
                    fst = m3d_stock.read_stock(m3d_path, info.material, info.mass_kg, info.density)
                except Exception:                                # noqa: BLE001
                    fst = None
                if m3d_stock.plausible(fst, info.mass_kg):
                    stock = fst
                else:
                    stock = m3d_stock.estimate_from_mass(body, info.material, info.mass_kg, info.density)
                    if stock is not None:
                        est_note = ("Гнутая или составная деталь: размер заготовки оценён по габариту "
                                    "КОМПАС и массе, проверьте")
        if stock is None and base is not None:
            stock = m3d_stock.with_material(base, info.material, info.density)
        if stock is None:
            stock = m3d_stock.read_stock(m3d_path, info.material, info.mass_kg, info.density)
        if stock is None and stock_hint:
            stock = m3d_stock.stock_from_step_hint(stock_hint, info.density)
        if (stock is not None and info.mass_kg and stock.blank_mass_kg):
            ratio = stock.blank_mass_kg / info.mass_kg
            if not 0.98 <= ratio <= 2.5:
                trace.step(
                    "проверка массы",
                    f"масса заготовки/детали {ratio:.2f} вне диапазона 0,98–2,50; "
                    "габаритная рекомендация отклонена"
                )
                stock = None
        # Когда в модели нет распознанного сортамента, используем цепочку COM → STEP → OCP.
        # Геометрия может подсказать форму и размер заготовки, но не марку материала.
        if stock is None and not has_sortament:
            if _m3d_step_recommendation(m3d_path, info, result, body=body_dims):
                return result
            _m3d_unavailable_fallback(
                result, info, result.get("error") or "Материал и сортамент не указаны"
            )
            return result
        if (stock is not None and stock.kind == "lin" and info.mass_kg
                and stock.blank_mass_kg and stock.blank_mass_kg < 0.3 * info.mass_kg):
            trace.step("габарит", f"{stock.size_text}: заготовка легче детали, отброшено")
            stock = None
        if stock is not None:
            trace.step("габарит", f"{stock.size_text} ({stock.method}); масса заготовки {stock.blank_mass_kg}",
                       alts=str(stock.alts))
            raw_stock = stock                      # геометрия без припуска: проверки и наследование
            side = _m3d_side_allowance()
            stock = m3d_stock.with_allowance(raw_stock, side)
            if side:
                trace.step("припуск", f"+{side:g} мм на сторону (+{2 * side:g} на размер): "
                           f"{raw_stock.size_text} -> {stock.size_text}")
            _fill_from_stock(result, card, stock, info)
            if stock_hint and str(raw_stock.method or "").startswith("теоретическая рекомендация"):
                result["recommendation_source"] = "Анализ топологии STEP, экспортированного из КОМПАС"
                result["confidence"] = stock_hint.get("confidence", "низкая")
                result["conditional_density"] = bool(stock_hint.get("density_assumed"))
                result["requires_confirmation"] = True
                result["error"] = "Теоретический тип проката предложен анализом геометрии; подтвердите сортамент и припуски у технолога."
            if body:
                result["dimensions_mm"] = "×".join(f"{float(v):g}" for v in body)
            mm, bm = info.mass_kg, raw_stock.blank_mass_kg
            if est_note:
                result["status"] = "⚠ проверить"
                result["error"] = est_note
            elif result["status"] == "ОК" and mm and bm:
                if mm > bm * 1.03:
                    result["status"] = "⚠ проверить"
                    result["error"] = (f"Масса детали ({_fmt_mass_ru(mm)}) больше массы заготовки "
                                       f"({_fmt_mass_ru(round(bm, 3))}): проверьте массу или сортамент")
                elif raw_stock.kind == "sheet" and bm > 2.5 * mm:
                    result["status"] = "⚠ проверить"
                    result["error"] = (f"Заготовка тяжелее детали в {bm / mm:.1f} раза: проверьте габарит "
                                       f"(в модели возможны лишние тела)")
            if mass_note:
                result["error"] = (result["error"] + "; " if result.get("error") else "") + mass_note
            result["_stock"] = raw_stock
            return result

        _m3d_unavailable_fallback(
            result, info, "Размер заготовки по модели однозначно не определён"
        )

    except Exception as e:
        result["status"] = "❌ ошибка"
        result["error"]  = str(e)[:120]
        logger.error(f"Пакетная обработка M3D: ошибка {name}: {e}")

    return result


def process_one_cdw_with_ai(cdw_path: str) -> dict:
    result = process_one_cdw(cdw_path)
    if result["status"] in ("ОК", STATUS_ASSEMBLY):
        return result

    try:
        ex = cdw_bridge.extract_from_cdw(cdw_path)
        _apply_ai(result, ex, ex.pdf_text[:1200], os.path.basename(cdw_path))
        if result["source"] == "ИИ":
            result["source"] = "CDW+ИИ"
    except Exception as e:
        result["error"] = f"ИИ: {str(e)[:80]}"
        logger.error(f"Пакет ИИ (CDW) ошибка {os.path.basename(cdw_path)}: {e}")

    return result


def _apply_ai(result: dict, ex, text_block: str, fname: str) -> None:
    """Общий ИИ-шаг для PDF и CDW. Меняет result на месте."""
    db_examples = build_etalon_examples_block("", "")
    gost_ctx    = get_gost_context_for_query(ex.pdf_text)

    prompt = (
        "Ты технолог ОТК. Определи недостающую заготовку для чертежа.\n\n"
        "ОТВЕТ строго 5 строк:\n"
        "Заготовка: [Тип Размер ГОСТ]\n"
        "Материал: [марка ГОСТ]\n"
        "Размер: [L=XXX или □XXX или BхL]\n"
        "Масса заготовки: [XX,XX кг]\n"
        "Сортамент: [Тип Размер ГОСТ]\n\n"
        f"{db_examples}\n{gost_ctx}\n"
        f"ЧЕРТЁЖ ({fname}):\n{text_block}\n\n"
        "Ответь строго по формату, только 5 строк."
    )

    answer = ai_ask(prompt, model="gpt-4o-mini")
    zagotovka = material = size = mass = sortament = ""

    for line in answer.strip().splitlines():
        line = line.strip()
        low  = line.lower()
        if   low.startswith("заготовка:"):  zagotovka = line.split(":", 1)[1].strip()
        elif low.startswith("материал:"):   material  = line.split(":", 1)[1].strip()
        elif low.startswith("размер:"):     size      = line.split(":", 1)[1].strip()
        elif low.startswith("масса заготовки:") or low.startswith("масса:"):
                                            mass      = line.split(":", 1)[1].strip()
        elif low.startswith("сортамент:"):  sortament = line.split(":", 1)[1].strip()

    # Страховка: ИИ видит только текст штампа, габаритов у него нет, поэтому
    # размеры он по сути придумывает. Ответ принимается как подсказка, только
    # если масса заготовки правдоподобна относительно массы детали; иначе
    # он отбрасывается и позиция остаётся с исходной ошибкой.
    ai_mass = re.sub(r"[^\d,\.]", "", mass)
    ok_mass, why = mass_check.check(ai_mass, result.get("clean_mass_kg"))
    if not ai_mass or not ok_mass:
        logger.info(f"ИИ: ответ отброшен ({fname}): {why or 'нет массы'}")
        return

    if zagotovka:
        result["new_sortament"]  = sortament or zagotovka
        result["stock_size"]     = size
        result["stock_mass_kg"]  = re.sub(r"[^\d,\.]", "", mass)
        result["zagotovka_full"] = zagotovka
    else:
        result["zagotovka_full"] = answer.strip()[:120]

    result["source"] = "ИИ"
    result["status"] = "⚠ ИИ: проверить"
    result["error"]  = "Предположение ИИ: габариты не подтверждены чертежом"
    logger.info(f"ИИ: {fname} → {result['zagotovka_full'][:50]}")


# ============================================================
# Диспетчер
# ============================================================

def _source_kind(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext == ".cdw":
        return "cdw"
    if ext in (".m3d", ".a3d"):
        return "m3d"
    return "pdf"


def process_one_file(path: str, use_ai: bool = False) -> dict:
    """Единая точка входа: .cdw читаем структурно, .m3d — по содержимому модели,
    остальное — через PDF."""
    return _process_file(path, use_ai)[0]


def _find_cdw_beside(m3d_path: str, drawing_no: str):
    """Чертёж .cdw с тем же обозначением в папке модели (точное, затем без -NN)."""
    folder = os.path.dirname(os.path.abspath(m3d_path))
    try:
        names = [n for n in os.listdir(folder) if n.lower().endswith(".cdw")]
    except OSError:
        return None
    base = re.sub(r"-\d+$", "", drawing_no or "")
    for key in (drawing_no, base):
        if not key:
            continue
        for n in sorted(names):
            if n.startswith(key + " ") or os.path.splitext(n)[0] == key:
                return os.path.join(folder, n)
    return None


def _cdw_fallback(m3d_path: str, row: dict) -> dict:
    """Размер заготовки модель не дала: берём его из чертежа той же детали, если он
    лежит рядом. Свойства модели (материал, масса) остаются как есть."""
    if row.get("stock_size") or not str(row.get("status", "")).startswith("⚠"):
        return row
    cdw = _find_cdw_beside(m3d_path, row.get("drawing_no", ""))
    if not cdw:
        return row
    try:
        d = _process_file(cdw, False)[0]
    except Exception as e:                                       # noqa: BLE001
        logger.warn(f"Чертёж {cdw} не прочитан: {e}")
        return row
    if not d.get("stock_size"):
        return row
    row["stock_size"] = d["stock_size"]
    row["stock_mass_kg"] = d.get("stock_mass_kg", "")
    row["source"] = "M3D+чертёж"
    row["status"] = "ОК" if d.get("status") == "ОК" else d.get("status", "ОК")
    row["error"] = d.get("error", "") if d.get("status") != "ОК" else ""
    return row


def _body_dims_from_hint(stock_hint):
    """Совместимость с вызывающим кодом вкладки КОМПАС.

    Принимаем только явно переданные три габарита; строковый сортамент или
    произвольный объект не интерпретируем как геометрию.
    """
    if isinstance(stock_hint, dict):
        for key in ("body", "dims", "dimensions", "gabarit"):
            if stock_hint.get(key) is not None:
                got = _body_dims_from_hint(stock_hint[key])
                if got:
                    return got
        return None
    if hasattr(stock_hint, "dims"):
        return _body_dims_from_hint(getattr(stock_hint, "dims"))
    if isinstance(stock_hint, (tuple, list)) and len(stock_hint) == 3:
        try:
            dims = tuple(float(v) for v in stock_hint)
            return dims if all(v > 0 for v in dims) else None
        except (TypeError, ValueError):
            return None
    if isinstance(stock_hint, str):
        m = re.fullmatch(
            r"\s*(\d+(?:[.,]\d+)?)\s*[xх×]\s*(\d+(?:[.,]\d+)?)\s*[xх×]\s*(\d+(?:[.,]\d+)?)\s*мм?\s*",
            stock_hint, re.I)
        if m:
            return tuple(float(v.replace(",", ".")) for v in m.groups())
    return None


def process_files(path: str, use_ai: bool = False, body=None, bodies=None,
                  stock_hint=None) -> list:
    """Строки таблицы для одного файла. Модель с исполнениями (-01, -02)
    даёт строку на каждое исполнение, остальные файлы одну строку."""
    if _source_kind(path) != "m3d":
        return [process_one_file(path, use_ai)]
    if body is None:
        body = _body_dims_from_hint(stock_hint)
    rows = [_cdw_fallback(path, r) for r in
            _process_m3d_rows(path, use_ai, body, bodies, stock_hint)]
    if use_ai:
        rows = [_ai_review(path, r) for r in rows]
    return rows


def _ai_review(path: str, row: dict) -> dict:
    """Строка без размера: Claude предлагает его по сводке из файла, код проверяет
    по массе. Строки с размером не трогаются. Результат всегда с пометкой."""
    if row.get("stock_size") or not str(row.get("status", "")).startswith("⚠"):
        return row
    try:
        from core import m3d_ai
        from core.m3d_reader import read_m3d
        info = read_m3d(path)
        if info is None:
            return row
        # массы и материал исполнения берутся из самой строки
        mass = None
        try:
            mass = float(str(row.get("clean_mass_kg", "")).replace(",", "."))
        except ValueError:
            mass = info.mass_kg
        got = m3d_ai.suggest(path, row, row.get("material") or info.material,
                             mass, info.density)
    except Exception as e:                                       # noqa: BLE001
        logger.warn(f"M3D-ИИ: {os.path.basename(path)}: {e}")
        return row
    if not got:
        return row
    st, why = got
    row["stock_size"] = st.size_text
    if st.blank_mass_kg is not None:
        row["stock_mass_kg"] = _fmt_blank_mass(st.blank_mass_kg)
    row["source"] = "M3D+ИИ"
    row["status"] = "⚠ проверить"
    row["error"] = "Размер предложен ИИ по данным модели (проверен по массе): проверьте" + (
        f". {why}" if why else "")
    return row


def _process_m3d_rows(path: str, use_ai: bool = False, body=None, bodies=None,
                      stock_hint=None) -> list:
    try:
        from core.m3d_reader import embodiments
        embs = embodiments(path)
    except Exception as e:                                       # noqa: BLE001
        logger.warn(f"Исполнения модели не прочитаны: {e}")
        embs = []
    one_mass = None
    if bodies and len(bodies) == 1 and bodies[0].get("mass_g"):
        one_mass = bodies[0]["mass_g"] / 1000.0
    if not embs:
        return [_process_file(path, use_ai, body=body, kmass=one_mass,
                              stock_hint=stock_hint)[0]]
    from core import m3d_stock
    # у каждого исполнения свой габарит: КОМПАС переключает исполнения и отдаёт размер каждого
    picks = m3d_stock.match_kompas(embs, bodies)
    if len(embs) == 1 and body and 0 not in picks:
        picks[0] = {"dims": tuple(body), "mass_kg": one_mass}
    rows, base = [], None
    for k, emb in enumerate(embs):
        pk = picks.get(k) or {}
        r, st = _process_file(path, use_ai, emb=emb, base=base, body=pk.get("dims"),
                              kmass=pk.get("mass_kg"), stock_hint=stock_hint)
        if k == 0 and st is not None and st.kind == "lin":
            base = st
        rows.append(r)
    return rows


def _show_sortament(r: dict) -> bool:
    """В колонке «Заготовка» стоит сортамент: у строки «ОК» и у любой строки,
    прочитанной из модели (там сортамент известен всегда)."""
    return r["status"] == "ОК" or (str(r.get("source", "")).startswith(("M3D", "КОМПАС"))
                                   and bool(r.get("zagotovka_full")))


def _process_file(path: str, use_ai: bool = False, emb: dict = None, base=None, body=None,
                  kmass=None, stock_hint=None):
    kind = _source_kind(path)
    trace.begin(path)
    trace.step("начало", f"тип {kind}, ИИ {'вкл' if use_ai else 'выкл'}")
    if kind == "cdw":
        result = process_one_cdw_with_ai(path) if use_ai else process_one_cdw(path)
    elif kind == "m3d":
        # У .m3d нет ИИ-добора: там нет ни текста чертежа, ни картинки,
        # чтобы модели было на чём угадывать — только структурные свойства.
        result = process_one_m3d(path, emb=emb, base=base, body=body, kmass=kmass,
                                 stock_hint=stock_hint)
    else:
        result = process_one_pdf_with_ai(path) if use_ai else process_one_pdf(path)

    raw_text = result.pop("_raw_text", "")
    stock = result.pop("_stock", None)
    try:
        from core import agent
        dec = agent.decide(result)
        result["agent_level"], result["agent_rule"] = dec["level"], dec["rule"]
        agent.log_decision(result.get("drawing_no", ""), dec)
        trace.step("агент", f"уровень «{dec['level']}», правило {dec['rule']}")
    except Exception as e:                                      # noqa: BLE001
        logger.warn(f"Агент: решение не принято: {e}")
    trace.step("итог", f"{result.get('status', '')} | источник {result.get('source', '')} | "
               f"{result.get('new_sortament', '')} | {result.get('stock_size', '')} | "
               f"масса {result.get('stock_mass_kg', '')}",
               error=result.get("error", ""))
    activity_log.log_processing(
        source_path=path,
        mode="batch",
        status=result.get("status", ""),
        source_kind=kind,
        message=result.get("error", ""),
        used_ai=use_ai,
        result=result,
        raw_text=raw_text,
    )
    return result, stock


SUPPORTED_PATTERNS = ("*.cdw", "*.CDW", "*.pdf", "*.PDF", "*.m3d", "*.M3D", "*.a3d", "*.A3D")

# Приоритет, если на одну деталь в папке лежит несколько форматов:
# .cdw читается точно и структурно (обозначение/материал/масса из файла,
# плюс размеры чертежа) — предпочитаем его всегда. .pdf — следующий
# (распознаётся текстом/ИИ, но хотя бы может нести готовый штамп).
# .m3d — последний: даёт только материал и массу, геометрии там нет.
_FORMAT_PRIORITY = {".cdw": 0, ".pdf": 1, ".m3d": 2, ".a3d": 2}


def scan_folder(folder: str) -> list:
    """
    Все чертежи/модели в папке. Если на одну деталь есть несколько
    форматов — берём наиболее точный (см. _FORMAT_PRIORITY).
    """
    from pathlib import Path
    found = []
    for pat in SUPPORTED_PATTERNS:
        found.extend(Path(folder).glob(pat))

    # Пропускаем служебные файлы-спутники macOS (AppleDouble, "._имя.cdw"),
    # которые появляются при копировании с Mac на флешку/сетевой диск —
    # это не чертежи, а метаданные, и чтение их как ZIP всегда падает.
    found = [f for f in found if not f.name.startswith("._")]

    by_stem = {}
    for f in sorted(found):
        prev = by_stem.get(f.stem)
        if prev is None or _FORMAT_PRIORITY.get(f.suffix.lower(), 9) < \
                _FORMAT_PRIORITY.get(prev.suffix.lower(), 9):
            by_stem[f.stem] = f
    return [str(p) for p in sorted(by_stem.values())]


# ============================================================
# Экспорт в Excel
# ============================================================

def _export_client(results: list, save_path: str) -> None:
    """Таблица в формате заказчика. Столбец «Ошибка» включается настройкой
    excel_with_errors (по умолчанию да; для передачи в PLM его можно отключить)."""
    with_err = str(settings.load_settings().get("excel_with_errors", "1")) not in ("0", "False", "false", "")
    client_format.export_client_xlsx(results, save_path, include_errors=with_err)


def export_to_excel(results: list, save_path: str) -> None:
    results = [r for r in results if r.get("status") != STATUS_ASSEMBLY]
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    except ImportError:
        raise ImportError("openpyxl не установлен. pip install openpyxl")

    # Сортировка строк по номеру чертежа (как в таблице заказчика)
    results = sorted(results, key=lambda r: _drawing_sort_key(r.get("drawing_no", "")))

    wb = Workbook()
    ws = wb.active
    ws.title = "Заготовки"

    # ── Стили ────────────────────────────────────────────────
    thin = Border(
        left=Side(style="thin", color="808080"),
        right=Side(style="thin", color="808080"),
        top=Side(style="thin", color="808080"),
        bottom=Side(style="thin", color="808080"),
    )

    hdr1_font  = Font(name="Times New Roman", bold=True, size=11, color="FFFFFF")
    hdr2_font  = Font(name="Times New Roman", bold=True, size=10, color="FFFFFF")
    body_font  = Font(name="Times New Roman", size=10)
    title_font = Font(name="Times New Roman", bold=True, size=12)

    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    left   = Alignment(horizontal="left",   vertical="center", wrap_text=True)

    hdr1_fill  = PatternFill("solid", fgColor="1E3A5F")   # тёмно-синий — группы
    hdr2_fill  = PatternFill("solid", fgColor="2D6A9F")   # синий — подзаголовки
    white      = PatternFill("solid", fgColor="FFFFFF")
    db_fill    = PatternFill("solid", fgColor="E3F2FD")
    ok_fill    = PatternFill("solid", fgColor="E8F5E9")
    ai_fill    = PatternFill("solid", fgColor="F3E8FF")
    cdw_fill   = PatternFill("solid", fgColor="E0F2F1")
    warn_fill  = PatternFill("solid", fgColor="FFF9C4")
    err_fill   = PatternFill("solid", fgColor="FFEBEE")

    # ── Заголовок документа ──────────────────────────────────
    ws.merge_cells("A1:H1")
    ws["A1"] = (f"OTK.AI — Ведомость заготовок   |   Дата: "
                f"{datetime.datetime.now().strftime('%d.%m.%Y %H:%M')}")
    ws["A1"].font      = title_font
    ws["A1"].alignment = center
    ws["A1"].fill      = white
    ws.row_dimensions[1].height = 24

    # ── Строка 2: группы столбцов ────────────────────────────
    ws.merge_cells("A2:A3")   # №
    ws.merge_cells("B2:C2")   # Чертёж
    ws.merge_cells("D2:G2")   # Заготовка
    ws.merge_cells("H2:H3")   # Источник

    for cell_ref, val in [("A2", "№"), ("B2", "Чертёж"),
                          ("D2", "Заготовка"), ("H2", "Источник\nданных")]:
        c = ws[cell_ref]
        c.value     = val
        c.font      = hdr1_font
        c.fill      = hdr1_fill
        c.alignment = center
        c.border    = thin

    for col in ["C2", "E2", "F2", "G2", "A3", "H3"]:
        ws[col].fill   = hdr1_fill
        ws[col].border = thin

    ws.row_dimensions[2].height = 22

    # ── Строка 3: подзаголовки ───────────────────────────────
    sub_headers = [
        ("B3", "№ чертежа"),
        ("C3", "Наименование"),
        ("D3", "Сортамент"),
        ("E3", "Размер\nзаготовки"),
        ("F3", "Масса\nзаг., кг"),
        ("G3", "Масса\nчист., кг"),
    ]
    for cell_ref, val in sub_headers:
        c = ws[cell_ref]
        c.value     = val
        c.font      = hdr2_font
        c.fill      = hdr2_fill
        c.alignment = center
        c.border    = thin

    ws.row_dimensions[3].height = 32

    # ── Данные ───────────────────────────────────────────────
    for i, r in enumerate(results, 1):
        row = i + 3
        src = r.get("source", "")

        if r["status"] == "ОК":
            if "RAG" in src or src.startswith("ИИ"):
                fill = ai_fill
            elif src.startswith("CDW"):
                fill = cdw_fill
            elif src == "расчёт":
                fill = ok_fill
            else:
                fill = db_fill
        elif "⚠" in r["status"]:
            fill = warn_fill
        else:
            fill = err_fill

        sortament = r.get("new_sortament", "") if _show_sortament(r) else r.get("error", "")

        unresolved = str(r.get("status", "")).startswith(("⚠", "❌"))
        size_value = r.get("stock_size", "")
        blank_mass_value = r.get("stock_mass_kg", "")
        if unresolved and not size_value:
            size_value = "Не определено"
        if unresolved and not blank_mass_value:
            blank_mass_value = "Не определена"

        values = {
            "A": i,
            "B": r.get("drawing_no", ""),
            "C": r.get("part_name", ""),
            "D": sortament,
            "E": size_value,
            "F": blank_mass_value,
            "G": r.get("clean_mass_kg", ""),
            "H": src if r["status"] == "ОК" else r["status"],
        }

        for col, val in values.items():
            cell = ws[f"{col}{row}"]
            cell.value     = val
            cell.font      = body_font
            cell.fill      = fill
            cell.border    = thin
            cell.alignment = left if col in ("B", "C", "D", "E") else center

        ws.row_dimensions[row].height = 22

    # ── Ширины столбцов ──────────────────────────────────────
    for col, w in {"A": 5, "B": 18, "C": 18, "D": 32,
                   "E": 18, "F": 12, "G": 12, "H": 14}.items():
        ws.column_dimensions[col].width = w

    ws.freeze_panes = "A4"

    # ── Легенда ──────────────────────────────────────────────
    lr = len(results) + 5
    ws.cell(row=lr, column=1, value="Легенда:").font = Font(name="Arial", bold=True)
    for j, (f_obj, label) in enumerate([
        (cdw_fill,  "Прочитано из файла КОМПАС (.cdw) — точные данные"),
        (db_fill,   "Из базы эталонов"),
        (ok_fill,   "Из расчёта по ГОСТ"),
        (ai_fill,   "Определено ИИ/RAG — поставлено в очередь подтверждения, "
                    "в базу эталонов попадёт только после проверки технологом"),
        (warn_fill, "Предупреждение — часть данных не определена"),
        (err_fill,  "Ошибка обработки"),
    ]):
        r2 = lr + 1 + j
        ws.cell(row=r2, column=1).fill   = f_obj
        ws.cell(row=r2, column=1).border = thin
        ws.cell(row=r2, column=2, value=label).font = Font(name="Arial", size=10)

    # ── Лист «Легенда столбцов» — заказчик просил видеть все параметры ──
    ws2 = wb.create_sheet("Легенда столбцов")
    ws2["A1"] = "Откуда берётся каждый столбец"
    ws2["A1"].font = Font(name="Arial", bold=True, size=13)

    for col, name in zip("ABCD", ["Столбец", "Что означает", "Источник", "Надёжность"]):
        c = ws2[f"{col}3"]
        c.value     = name
        c.font      = hdr2_font
        c.fill      = hdr2_fill
        c.alignment = center
        c.border    = thin

    legend_rows = [
        ("№ чертежа", "Обозначение детали",
         "CDW: свойство marking. PDF: распознавание штампа",
         "CDW — точно, PDF — распознавание"),
        ("Наименование", "Наименование детали",
         "CDW: свойство name. PDF: распознавание штампа",
         "CDW — точно, PDF — распознавание"),
        ("Сортамент", "Вид проката, размер профиля и ГОСТ",
         "База эталонов → расчёт по ГОСТ → ИИ",
         "По базе — проверено, иначе требует проверки"),
        ("Размер заготовки", "Габарит заготовки под отрезку",
         "Расчёт по длине детали + припуск",
         "Требует проверки технолога"),
        ("Масса заг., кг", "Масса заготовки до обработки",
         "Расчёт: объём заготовки × плотность материала",
         "Требует проверки технолога"),
        ("Масса чист., кг", "Масса готовой детали",
         "CDW: свойство mass. PDF: поле «Масса» штампа",
         "CDW — точно, из файла"),
        ("Источник данных", "Каким слоем получена строка",
         "CDW / база / расчёт / ИИ",
         "Служебный столбец"),
    ]
    rr = 4
    for a, b, c, d in legend_rows:
        for col, val in zip("ABCD", (a, b, c, d)):
            cell = ws2[f"{col}{rr}"]
            cell.value     = val
            cell.font      = Font(name="Arial", size=10)
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            cell.border    = thin
        rr += 1

    for col, w in {"A": 22, "B": 36, "C": 48, "D": 32}.items():
        ws2.column_dimensions[col].width = w

    wb.save(save_path)


def write_run_log(results: list, log_path: str, folder_in: str = "") -> None:
    """Текстовый протокол рядом с таблицей: что обработано, что нет."""
    ok  = [r for r in results if r["status"] == "ОК"]
    bad = [r for r in results if r["status"] != "ОК"]
    lines = [
        "OTK.AI — протокол пакетной обработки",
        f"Дата:   {datetime.datetime.now().strftime('%d.%m.%Y %H:%M:%S')}",
        f"Папка:  {folder_in or '(список файлов)'}",
        f"Всего:  {len(results)}   Успешно: {len(ok)}   С замечаниями: {len(bad)}",
        "",
        "ФАЙЛЫ:",
    ]
    for r in results:
        lines.append(
            f"  [{r['status']}] {r['file']}"
            f"  | {r.get('drawing_no','')}"
            f"  | источник: {r.get('source','-')}"
            + (f"  | {r['error']}" if r.get("error") else "")
        )
    with open(log_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))


# ============================================================
# ЭКРАН
# ============================================================

class BatchToolScreen(ctk.CTkFrame):
    def __init__(self, master):
        super().__init__(master, fg_color="transparent")
        self.grid_rowconfigure(3, weight=1)
        self.grid_columnconfigure(0, weight=1)

        self._files: list[str] = []
        self._results: list[dict] = []
        self._processing = False

        self._folder_in   = ctk.StringVar(value="")
        self._folder_out  = ctk.StringVar(value="")

        self._build_ui()
        self._load_folders()

    # ---------- построение интерфейса ----------

    def _build_ui(self):
        top = ctk.CTkFrame(self, corner_radius=12,
                           fg_color=("gray92", "#141416"),
                           border_width=1, border_color=("gray80", "#222226"))
        top.grid(row=0, column=0, sticky="ew", padx=12, pady=(12, 6))
        top.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(top, text="Пакетная обработка чертежей",
                     font=ctk.CTkFont(size=16, weight="bold"),
                     text_color=("gray10", "gray90")
                     ).grid(row=0, column=0, padx=16, pady=(14, 4), sticky="w")

        ctk.CTkLabel(top,
                     text="Поддерживаются .cdw (КОМПАС), .pdf и .m3d/.a3d (КОМПАС, модель). "
                          "Из .cdw и .m3d обозначение, материал и масса читаются из свойств. "
                          "Если материал/сортамент M3D отсутствует, Windows с КОМПАС-3D может "
                          "получить рекомендацию по геометрии STEP; её нужно подтвердить.",
                     font=ctk.CTkFont(size=12), text_color=("gray40", "#888888")
                     ).grid(row=1, column=0, columnspan=3, padx=16, pady=(0, 14), sticky="w")

        btn_frame = ctk.CTkFrame(top, fg_color="transparent")
        btn_frame.grid(row=0, column=2, padx=12, pady=12, sticky="e", rowspan=2)

        self.btn_add = ctk.CTkButton(
            btn_frame, text="Добавить файлы", height=34, corner_radius=10, width=140,
            fg_color=("gray88", "gray25"), hover_color=("gray80", "gray30"),
            text_color=("gray10", "gray90"), command=self.on_add_files)
        self.btn_add.pack(side="left", padx=4)

        self.btn_clear_files = ctk.CTkButton(
            btn_frame, text="Очистить список", height=34, corner_radius=10, width=130,
            fg_color=("gray88", "gray25"), hover_color=("gray80", "gray30"),
            text_color=("gray10", "gray90"), command=self.on_clear_files)
        self.btn_clear_files.pack(side="left", padx=4)

        self.btn_run = ctk.CTkButton(
            btn_frame, text="Запустить обработку", height=34, corner_radius=10, width=160,
            fg_color="#16a34a", hover_color="#15803d", text_color="white",
            command=self.on_run, state="disabled")
        self.btn_run.pack(side="left", padx=4)

        self.btn_export = ctk.CTkButton(
            btn_frame, text="Сохранить в Excel", height=34, corner_radius=10, width=150,
            fg_color=("gray88", "gray25"), hover_color=("gray80", "gray30"),
            text_color=("gray10", "gray90"), command=self.on_export, state="disabled")
        self.btn_export.pack(side="left", padx=4)

        self._use_ai = ctk.BooleanVar(value=False)
        ai_frame = ctk.CTkFrame(btn_frame, fg_color="transparent")
        ai_frame.pack(side="left", padx=(12, 4))
        ctk.CTkSwitch(ai_frame, text="ИИ для новых", variable=self._use_ai,
                      onvalue=True, offvalue=False, height=26,
                      font=ctk.CTkFont(size=12), text_color=("gray10", "gray90"),
                      progress_color="#16a34a").pack(side="left")
        ctk.CTkLabel(ai_frame, text="(медленнее)", font=ctk.CTkFont(size=10),
                     text_color=("gray50", "gray60")).pack(side="left", padx=(4, 0))

        # ---------- Режим папок ----------
        ff = ctk.CTkFrame(self, corner_radius=12,
                          fg_color=("gray92", "#141416"),
                          border_width=1, border_color=("gray80", "#222226"))
        ff.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 6))
        ff.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(ff, text="Обработка папки",
                     font=ctk.CTkFont(size=14, weight="bold"),
                     text_color=("gray10", "gray90")
                     ).grid(row=0, column=0, columnspan=3, padx=16, pady=(12, 2), sticky="w")

        ctk.CTkLabel(ff,
                     text="Читаем чертежи из Папки 1, сохраняем таблицу и протокол в Папку 2. "
                          "Оригиналы остаются без изменений.",
                     font=ctk.CTkFont(size=11), text_color=("gray40", "#888888")
                     ).grid(row=1, column=0, columnspan=3, padx=16, pady=(0, 8), sticky="w")

        rows = [
            ("Папка 1 — чертежи на вход",  self._folder_in),
            ("Папка 2 — куда таблицу",     self._folder_out),
        ]
        for i, (label, var) in enumerate(rows):
            r = i + 2
            ctk.CTkLabel(ff, text=label, font=ctk.CTkFont(size=12),
                         text_color=("gray30", "gray70"), width=190, anchor="w"
                         ).grid(row=r, column=0, padx=(16, 6), pady=3, sticky="w")
            ctk.CTkEntry(ff, textvariable=var, height=30, corner_radius=8
                         ).grid(row=r, column=1, padx=6, pady=3, sticky="ew")
            ctk.CTkButton(ff, text="Обзор", width=80, height=30, corner_radius=8,
                          fg_color=("gray88", "gray25"), hover_color=("gray80", "gray30"),
                          text_color=("gray10", "gray90"),
                          command=lambda v=var: self._pick_folder(v)
                          ).grid(row=r, column=2, padx=(6, 16), pady=3)

        self.btn_folder_run = ctk.CTkButton(
            ff, text="Обработать папку", height=34, corner_radius=10, width=180,
            fg_color="#2563eb", hover_color="#1d4ed8", text_color="white",
            command=self.on_run_folder)
        self.btn_folder_run.grid(row=4, column=0, columnspan=3, padx=16, pady=(8, 14), sticky="w")

        # ---------- Прогресс ----------
        pf = ctk.CTkFrame(self, corner_radius=12,
                          fg_color=("gray92", "#141416"),
                          border_width=1, border_color=("gray80", "#222226"))
        pf.grid(row=2, column=0, sticky="ew", padx=12, pady=(0, 6))
        pf.grid_columnconfigure(0, weight=1)

        self.lbl_status = ctk.CTkLabel(pf, text="Файлы не выбраны",
                                       font=ctk.CTkFont(size=12),
                                       text_color=("gray40", "#888888"), anchor="w")
        self.lbl_status.grid(row=0, column=0, padx=16, pady=(10, 4), sticky="w")
        self.progress = ctk.CTkProgressBar(pf, corner_radius=4, height=6,
                                           progress_color="#16a34a")
        self.progress.set(0)
        self.progress.grid(row=1, column=0, padx=16, pady=(0, 10), sticky="ew")

        # ---------- Таблица ----------
        tf = ctk.CTkFrame(self, corner_radius=12,
                          fg_color=("gray92", "#141416"),
                          border_width=1, border_color=("gray80", "#222226"))
        tf.grid(row=3, column=0, sticky="nsew", padx=12, pady=(0, 12))
        tf.grid_rowconfigure(1, weight=1)
        tf.grid_columnconfigure(0, weight=1)

        hdr = ctk.CTkFrame(tf, fg_color=("gray85", "#1a1a1f"), corner_radius=8)
        hdr.grid(row=0, column=0, sticky="ew", padx=10, pady=(10, 4))

        self._col_cfg = [
            ("№",                 4),
            ("№ чертежа",        16),
            ("Наименование",     16),
            ("Заготовка",        30),
            ("Новый сортамент",  20),
            ("Материал/штамп",   20),
            ("Размер",           14),
            ("Масса заг.",        9),
            ("Масса чист.",       9),
            ("Источник",         12),
            ("Габариты, мм",     15),
            ("Припуск, мм",       9),
            ("Уверенность",       9),
            ("Подтвердить",       9),
        ]
        for ci, (hname, _) in enumerate(self._col_cfg):
            ctk.CTkLabel(hdr, text=hname, font=ctk.CTkFont(size=11, weight="bold"),
                         text_color=("gray30", "gray70"), anchor="w"
                         ).grid(row=0, column=ci, padx=(10 if ci == 0 else 4, 4),
                                pady=6, sticky="w")
        for ci, (_, w) in enumerate(self._col_cfg):
            hdr.grid_columnconfigure(ci, minsize=w * 7)

        self.scroll = ctk.CTkScrollableFrame(tf, corner_radius=8,
                                             fg_color=("gray95", "#0f0f11"))
        self.scroll.grid(row=1, column=0, sticky="nsew", padx=10, pady=(0, 10))
        for ci, (_, w) in enumerate(self._col_cfg):
            self.scroll.grid_columnconfigure(ci, minsize=w * 7)

        self._show_empty_hint()

    # ---------- настройки папок ----------

    def _load_folders(self):
        try:
            from core.settings import load_settings
            s = load_settings()
            self._folder_in.set(s.get("folder_in", "") or "")
            self._folder_out.set(s.get("folder_out", "") or s.get("export_folder", "") or "")
        except Exception:
            pass

    def _save_folders(self):
        try:
            from core.settings import load_settings, save_settings
            s = load_settings()
            s["folder_in"]   = self._folder_in.get()
            s["folder_out"]  = self._folder_out.get()
            save_settings(s)
        except Exception as e:
            logger.warn(f"Не удалось сохранить пути папок: {e}")

    def _pick_folder(self, var):
        d = filedialog.askdirectory(title="Выберите папку", initialdir=var.get() or None)
        if d:
            var.set(d)
            self._save_folders()

    # ---------- список файлов ----------

    def _show_empty_hint(self):
        ctk.CTkLabel(self.scroll,
                     text="Добавьте чертежи (.cdw, .pdf, .m3d/.a3d) либо укажите Папку 1 и нажмите «Обработать папку»",
                     font=ctk.CTkFont(size=13), text_color=("gray60", "gray50")
                     ).grid(row=0, column=0, columnspan=10, pady=40)

    def _clear_scroll(self):
        for w in self.scroll.winfo_children():
            w.destroy()

    def on_add_files(self):
        paths = filedialog.askopenfilenames(
            title="Выберите чертежи",
            filetypes=[("Чертежи КОМПАС, PDF и модели КОМПАС", "*.cdw *.pdf *.m3d *.a3d"),
                       ("КОМПАС чертёж", "*.cdw"),
                       ("PDF", "*.pdf"),
                       ("КОМПАС модель", "*.m3d *.a3d")])
        if not paths:
            return
        added = 0
        for p in paths:
            if p not in self._files:
                self._files.append(p)
                added += 1
        self._update_file_status()
        logger.info(f"Пакет: добавлено {added} файлов, всего {len(self._files)}")

    def on_clear_files(self):
        self._files.clear()
        self._results.clear()
        self._clear_scroll()
        self._show_empty_hint()
        self.progress.set(0)
        self.btn_run.configure(state="disabled")
        self.btn_export.configure(state="disabled")
        self._update_file_status()

    def _update_file_status(self):
        n = len(self._files)
        if n == 0:
            self.lbl_status.configure(text="Файлы не выбраны")
            self.btn_run.configure(state="disabled")
        else:
            n_cdw = sum(1 for f in self._files if cdw_bridge.is_cdw(f))
            self.lbl_status.configure(
                text=f"Выбрано файлов: {n} (из них .cdw: {n_cdw}) — нажмите «Запустить обработку»")
            self.btn_run.configure(state="normal")

    # ---------- запуск: список файлов ----------

    def on_run(self):
        if not self._files or self._processing:
            return
        self._start_worker(list(self._files), folder_mode=False)

    # ---------- запуск: папка ----------

    def on_run_folder(self):
        if self._processing:
            return
        f_in   = self._folder_in.get().strip()
        f_out  = self._folder_out.get().strip()

        if not f_in or not os.path.isdir(f_in):
            messagebox.showwarning("Папка 1", "Укажите существующую папку с чертежами.")
            return
        if not f_out or not os.path.isdir(f_out):
            messagebox.showwarning("Папка 2", "Укажите существующую папку для таблицы.")
            return

        files = scan_folder(f_in)
        if not files:
            messagebox.showinfo("Пусто", f"В папке нет .cdw, .pdf или .m3d/.a3d файлов:\n{f_in}")
            return

        if not messagebox.askyesno(
                "Обработать папку",
                f"Найдено чертежей: {len(files)}\n\n"
                f"Таблица и протокол будут сохранены в:\n{f_out}\n\n"
                "Исходные .cdw, .pdf и .m3d останутся на своих местах.\n\nПродолжить?"):
            return

        self._save_folders()
        self._start_worker(files, folder_mode=True)

    # ---------- общий воркер ----------

    def _start_worker(self, files: list, folder_mode: bool):
        self._processing = True
        self._results = []
        self._clear_scroll()
        self.btn_run.configure(state="disabled", text="Обработка...")
        self.btn_add.configure(state="disabled")
        self.btn_folder_run.configure(state="disabled")
        self.btn_export.configure(state="disabled")
        self.progress.set(0)

        use_ai = self._use_ai.get()
        f_out  = self._folder_out.get().strip()
        f_in   = self._folder_in.get().strip()

        def worker():
            total = len(files)
            for i, path in enumerate(files):
                thread_bridge.post(self.lbl_status.configure,
                           {"text": f"Обработка {i + 1}/{total}: {os.path.basename(path)}"})
                thread_bridge.post(self.progress.set, i / total)
                try:
                    self._results.extend(process_files(path, use_ai=use_ai))
                except Exception as e:                          # noqa: BLE001
                    # Один сбойный файл не должен подвешивать всю обработку:
                    # строка с ошибкой, дальше идём по списку.
                    logger.error(f"Пакетная обработка: необработанная ошибка {path}: {e}")
                    r = _blank_result(path)
                    r["status"], r["error"] = "❌ ошибка", str(e)[:120]
                    self._results.append(r)

            saved_path = ""
            save_report = ""
            if folder_mode:
                try:
                    saved_path, save_report = self._finalize_folder(f_out, f_in)
                except Exception as e:
                    save_report = f"ОШИБКА сохранения: {e}"
                    logger.error(f"Режим папки: {e}")

            def finish():
                self._results.sort(key=lambda r: _drawing_sort_key(r.get("drawing_no", "")))
                self._clear_scroll()
                for idx, r in enumerate(self._results):
                    self._add_result_row(idx, r)
                self.progress.set(1.0)
                ok  = sum(1 for r in self._results if r["status"] == "ОК")
                err = len(self._results) - ok
                txt = f"Готово: {ok} успешно, {err} с замечаниями | Всего: {len(self._results)}"
                if save_report:
                    txt += f" | {save_report}"
                self.lbl_status.configure(text=txt)
                self.btn_run.configure(state="normal", text="Запустить обработку")
                self.btn_add.configure(state="normal")
                self.btn_folder_run.configure(state="normal")
                # Выгрузка нужна и когда нет ни одной строки «ОК»: по ТЗ работа
                # завершается таблицей даже при ошибках.
                if self._results:
                    self.btn_export.configure(state="normal")
                self._processing = False
                logger.info(f"Пакетная обработка завершена: {ok}/{len(self._results)} ОК")
                if folder_mode and saved_path:
                    messagebox.showinfo(
                        "Папка обработана",
                        f"Таблица сохранена:\n{saved_path}\n\n{save_report}")

            thread_bridge.post(finish)

        threading.Thread(target=worker, daemon=True).start()

    def _finalize_folder(self, f_out: str, f_in: str):
        """Сохраняет Excel и протокол. Исходные чертежи не изменяются."""
        stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        xlsx = os.path.join(f_out, f"OTK_заготовки_{stamp}.xlsx")
        log_path = os.path.join(f_out, f"OTK_протокол_{stamp}.txt")

        # Исключаем перезапись файлов отчёта при повторной обработке.
        suffix = 1
        while os.path.exists(xlsx) or os.path.exists(log_path):
            xlsx = os.path.join(f_out, f"OTK_заготовки_{stamp}_{suffix}.xlsx")
            log_path = os.path.join(f_out, f"OTK_протокол_{stamp}_{suffix}.txt")
            suffix += 1

        _export_client(self._results, xlsx)
        write_run_log(self._results, log_path, f_in)
        return xlsx, "Исходные чертежи сохранены без изменений"

    # ---------- строка таблицы ----------

    def _add_result_row(self, idx: int, r: dict):
        src = r.get("source", "")
        if r["status"] == "ОК":
            if src.startswith("CDW"):
                row_color = ("#e0f2f1", "#14302c"); status_color = ("#00695c", "#4db6ac")
            elif src == "расчёт":
                row_color = ("#e8f5e9", "#1e3a2e"); status_color = ("#2e7d32", "#4ade80")
            elif src.startswith("ИИ"):
                row_color = ("#f3e8ff", "#2a1a3d"); status_color = ("#7c3aed", "#c084fc")
            else:
                row_color = ("#e3f2fd", "#1a2a3d"); status_color = ("#1565c0", "#64b5f6")
            text_color = ("gray10", "gray90")
        elif "⚠" in r["status"]:
            row_color = ("#fff9c4", "#3a3210"); text_color = ("gray10", "gray90")
            status_color = ("#f57f17", "#ffd54f")
        else:
            row_color = ("#ffebee", "#3a1515"); text_color = ("gray10", "gray90")
            status_color = ("#c62828", "#ef9a9a")

        values = [
            str(idx + 1),
            r.get("drawing_no", ""),
            r.get("part_name", ""),
            r.get("zagotovka_full", "") if _show_sortament(r) else r.get("error", ""),
            r.get("new_sortament", ""),
            r.get("drawing_sortament", "") or r.get("material", ""),
            r.get("stock_size", ""),
            r.get("stock_mass_kg", ""),
            r.get("clean_mass_kg", ""),
            src if r["status"] == "ОК" else r["status"],
            r.get("dimensions_mm", ""),
            r.get("allowance_mm", ""),
            r.get("confidence", ""),
            "Да" if r.get("requires_confirmation") else "Нет",
        ]

        bg = ctk.CTkFrame(self.scroll, fg_color=row_color, corner_radius=6)
        bg.grid(row=idx, column=0, columnspan=len(self._col_cfg), sticky="ew", padx=4, pady=2)

        for ci, (val, (_, w)) in enumerate(zip(values, self._col_cfg)):
            ctk.CTkLabel(bg, text=val, font=ctk.CTkFont(size=11),
                         text_color=status_color if ci == 9 else text_color,
                         anchor="w", wraplength=w * 6
                         ).grid(row=0, column=ci, padx=(10 if ci == 0 else 4, 4),
                                pady=5, sticky="w")

        for ci, (_, w) in enumerate(self._col_cfg):
            bg.grid_columnconfigure(ci, minsize=w * 7)

    # ---------- ручной экспорт ----------

    def on_export(self):
        if not self._results:
            messagebox.showwarning("Нет данных", "Сначала запустите обработку.")
            return
        now = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M")
        default_name = f"OTK_заготовки_{now}.xlsx"

        default_dir = self._folder_out.get().strip() or None
        if not default_dir:
            try:
                from core.settings import load_settings
                default_dir = load_settings().get("export_folder", "") or None
            except Exception:
                default_dir = None

        path = filedialog.asksaveasfilename(
            title="Сохранить результаты", defaultextension=".xlsx",
            filetypes=[("Excel файл", "*.xlsx")],
            initialfile=default_name,
            initialdir=default_dir)
        if not path:
            return
        try:
            _export_client(self._results, path)
            messagebox.showinfo("Сохранено",
                                f"Файл сохранён:\n{path}\n\nЗаписей: {len(self._results)}")
            logger.info(f"Экспорт в Excel: {path}")
            if messagebox.askyesno("Открыть файл?", "Открыть Excel файл?"):
                import subprocess, sys
                if sys.platform == "darwin":
                    subprocess.call(["open", path])
                elif sys.platform == "win32":
                    os.startfile(path)
                else:
                    subprocess.call(["xdg-open", path])
        except Exception as e:
            messagebox.showerror("Ошибка экспорта", str(e))
            logger.error(f"Ошибка экспорта: {e}")
