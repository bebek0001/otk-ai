"""Заготовка по содержимому модели .m3d, без базы и без чертежа.

В потоке Contents рядом с телом лежит запись с габаритным параллелепипедом
(размеры по трём осям модели). Встречается в двух видах:
  A) (X/2, y, Z/2, X, Y, Z)    центр и размеры (файлы старых версий КОМПАС)
  B) (x0, y0, z0, x1, y1, z1)  два угла, один из углов в начале координат,
                               запись повторяется три раза
Для листа размер H x L берётся из этих размеров за вычетом толщины, для
линейного проката (круг, квадрат, труба, профиль, швеллер, уголок) длина L
это размер, не совпадающий с сечением из сортамента.
Параметры выдавливания (A, t, B) из core.cdw_contour остаются главным
источником для листа, габарит модели его проверяет и поправляет, когда
эскиз меньше тела (гибка, вырезы по краю).
"""
from __future__ import annotations

import collections
import math
import re
import struct
from dataclasses import dataclass, field, replace
from typing import List, Optional, Tuple

from core import cdw_geometry

LO, HI = 0.01, 1e5

# кг/м по таблицам ГОСТ 8240 (швеллер) и по встретившимся типоразмерам
KG_PER_M_CHANNEL = {5: 4.84, 6.5: 5.90, 8: 7.05, 10: 8.59, 12: 10.4, 14: 12.3, 16: 14.2,
                    18: 16.3, 20: 18.4, 22: 21.0, 24: 24.0, 27: 27.7, 30: 31.8,
                    33: 36.5, 36: 41.9, 40: 48.3}
KG_PER_M = {"труба 159x7": 26.27, "профиль 100x50x5": 10.483, "профиль 120x60x5": 12.84,
            "труба 60x60x3": 5.19, "уголок 160x100x10": 19.83,
            "двутавр 40б1": 56.6, "балка ipe 360": 57.1,
            "труба 30x30x3": 2.36,
            # равнополочные уголки ГОСТ 8509-93, кг/м
            "уголок 20x20x3": 0.89, "уголок 25x25x3": 1.12, "уголок 25x25x4": 1.46,
            "уголок 30x30x3": 1.36, "уголок 30x30x4": 1.78, "уголок 32x32x4": 1.91,
            "уголок 35x35x4": 2.10, "уголок 40x40x4": 2.42, "уголок 40x40x5": 2.97,
            "уголок 45x45x4": 2.73, "уголок 45x45x5": 3.37, "уголок 50x50x4": 3.05,
            "уголок 50x50x5": 3.77, "уголок 63x63x5": 4.81, "уголок 63x63x6": 5.72,
            "уголок 75x75x5": 5.80, "уголок 75x75x6": 6.89, "уголок 90x90x6": 8.33,
            "уголок 100x100x8": 12.2}
# водогазопроводные трубы ГОСТ 3262-75: условный проход DN -> наружный диаметр, мм
DN_OD = {10: 17.0, 15: 21.3, 20: 26.8, 25: 33.5, 32: 42.3, 40: 48.0, 50: 60.0,
         65: 75.5, 80: 88.5, 100: 114.0, 125: 140.0, 150: 165.0}


@dataclass
class Stock:
    kind: str                       # "sheet" | "lin"
    h_mm: float = 0.0               # лист: меньший размер
    l_mm: float = 0.0               # лист: больший размер; линейный: длина
    thickness_mm: float = 0.0
    section: str = ""               # линейный: «Круг 80», «Швеллер 12У»
    blank_mass_kg: Optional[float] = None
    method: str = ""
    alts: List[Tuple] = field(default_factory=list)

    @property
    def size_text(self) -> str:
        if self.kind == "sheet":
            return f"HxL = {self.h_mm:g}x{self.l_mm:g}"
        return f"{self.section}, L={self.l_mm:g}"


# --------------------------------------------------------------------------- #
#  Габаритные записи
# --------------------------------------------------------------------------- #

def _ok(v: float) -> bool:
    return v == v and LO <= v < HI


def body_boxes(path) -> Tuple[collections.Counter, collections.Counter]:
    """Счётчики записей вида A и B: {(dx, dy, dz): повторов}."""
    a_form: collections.Counter = collections.Counter()
    b_form: collections.Counter = collections.Counter()
    try:
        chunks = cdw_geometry.unpack_contents(path)
    except Exception:                                        # noqa: BLE001
        return a_form, b_form
    for chunk in chunks:
        for sh in range(8):
            n = (len(chunk) - sh) // 8
            if n < 6:
                continue
            a = struct.unpack_from("<%dd" % n, chunk, sh)
            for i in range(n - 5):
                x0, y0, z0, x1, y1, z1 = a[i:i + 6]
                if x0 != x0 or y0 != y0 or z0 != z0 or x1 != x1 or y1 != y1 or z1 != z1:
                    continue
                if (x0 >= 0.005 and z0 >= 0.005 and _ok(x1) and _ok(y1) and _ok(z1)
                        and abs(x0 * 2 - x1) < 1e-6 and abs(z0 * 2 - z1) < 1e-6
                        and -1e-6 <= y0 <= y1 + 1e-6):
                    a_form[(round(x1, 2), round(y1, 2), round(z1, 2))] += 1
                d = (x1 - x0, y1 - y0, z1 - z0)
                if _ok(d[0]) and _ok(d[1]) and _ok(d[2]):
                    if (min(abs(x0), abs(x1)) < 1e-6 and min(abs(y0), abs(y1)) < 1e-6
                            and min(abs(z0), abs(z1)) < 1e-6
                            and max(abs(x0), abs(y0), abs(z0), abs(x1), abs(y1), abs(z1)) < HI):
                        b_form[tuple(round(v, 2) for v in d)] += 1
    return a_form, b_form


def strong_boxes(path) -> List[Tuple[Tuple[float, float, float], int]]:
    """Надёжные габариты тела: вид A или вид B с тремя и более повторами.
    Список ((dx, dy, dz), вес), вес выше у более надёжных."""
    a, b = body_boxes(path)
    out = [(k, v + 10) for k, v in a.items()]
    out += [(k, v) for k, v in b.items() if v >= 3]
    return out


# --------------------------------------------------------------------------- #
#  Разбор сортамента
# --------------------------------------------------------------------------- #

def _head(material: str) -> str:
    m = (material or "").replace("$d", " ").replace("$", " ")
    m = re.split(r";|\s+ГОСТ", m)[0]
    return re.sub(r"\s+", " ", m).strip()


def _nums(s: str) -> List[float]:
    return [float(x.replace(",", ".")) for x in re.findall(r"\d+(?:[.,]\d+)?", s)]


def _near(a: float, b: float, tol: float = 0.6) -> bool:
    return abs(a - b) <= tol


def _norm(head: str) -> str:
    return head.lower().replace("х", "x").replace("×", "x")


def _sheet_thickness(head: str) -> Optional[float]:
    from core import cdw_contour
    w = head.lower()
    if w.startswith("жесть"):
        n = _nums(head)
        return n[0] / 100.0 if n else None
    return cdw_contour.sheet_thickness(head)


def _linear_section(head: str):
    """(вид, подпись, список размеров сечения) или None."""
    w = _norm(head)
    n = _nums(w)
    if not n:
        return None
    if w.startswith("пруток") or w.startswith("круг"):
        return "round", f"Круг {n[0]:g}", [n[0]]
    if w.startswith("квадрат"):
        return "square", f"Квадрат {n[0]:g}", [n[0]]
    if w.startswith("труба"):
        need = [n[0], n[0]] if len(n) == 2 else n[:2]
        return "tube", head, need
    if w.startswith(("профиль", "уголок")) and len(n) >= 2:
        return "profile", head, n[:2]
    if w.startswith("швеллер"):
        return "channel", head, [n[0] * 10]
    if w.startswith("двутавр"):
        return "beam", head, [n[0] * 10]
    if w.startswith("балка") and "ipe" in w:
        return "beam", head, [n[0]]
    return None


def _length_from(kind: str, need: List[float], dims) -> Optional[float]:
    ds = list(dims)
    if kind in ("round", "square"):
        D = need[0]
        for i in range(3):
            for j in range(i + 1, 3):
                if _near(ds[i], ds[j], 0.05) and ds[i] <= D + 0.5 and ds[i] >= 0.3 * D:
                    return ds[3 - i - j]
        return None
    rest = list(ds)
    for s in need:
        idx = [i for i, d in enumerate(rest) if d is not None and _near(d, s)]
        if not idx:
            return None
        rest[idx[0]] = None
    left = [d for d in rest if d is not None]
    return max(left) if left else None


# --------------------------------------------------------------------------- #
#  Основная функция
# --------------------------------------------------------------------------- #

def _rho(density) -> float:
    d = float(density) if density else 7850.0
    return d / 1000.0 if d > 100 else d          # г/см3


def read_stock(path, material: str, mass_kg: Optional[float], density=None) -> Optional[Stock]:
    """Заготовка по модели. None, если по содержимому файла размер не определить."""
    head = _head(material)
    w = head.lower()
    rho = _rho(density)
    if w.startswith(("лист", "жесть")):
        return _sheet(path, head, mass_kg, density, rho)
    sec = _linear_section(head)
    if sec is None:
        return None
    kind, label, need = sec
    cands = strong_boxes(path)
    vmin = (mass_kg or 0) / rho * 1e6 * 0.98            # мм3
    ok = [c for c in cands if c[0][0] * c[0][1] * c[0][2] >= vmin] or cands
    good = []
    for dims, wgt in ok:
        L = _length_from(kind, need, dims)
        if L:
            good.append((wgt, dims, L))
    if not good:
        L = _dominant_length(cands, kind, head, need, mass_kg)
        method = "габарит модели"
        if not L:
            L = _frequent_length(path, kind, head, need, mass_kg, rho)
            method = "размеры модели"
        if not L:
            return None
        st = Stock("lin", l_mm=L, section=label, method=method)
        st.blank_mass_kg = _lin_mass(kind, head, need, L, rho)
        return st
    good.sort(key=lambda g: (-g[0], g[1][0] * g[1][1] * g[1][2]))
    L = good[0][2]
    alts = sorted({g[2] for g in good if abs(g[2] - L) > 0.5})
    st = Stock("lin", l_mm=L, section=label, method="габарит модели", alts=[(a,) for a in alts])
    st.blank_mass_kg = _lin_mass(kind, head, need, L, rho)
    return st


_POW2 = {128.0, 256.0, 512.0, 1024.0, 2048.0, 4096.0, 8192.0, 16384.0}


def _frequent_length(path, kind: str, head: str, need: List[float], mass_kg, rho: float) -> Optional[float]:
    """Габаритной записи тела нет (деталь собрана из эскизов), но длина проката
    входит в координаты многих точек и поэтому встречается в файле намного чаще
    остальных размеров. Берётся самое частое круглое значение длиннее сечения;
    принимается, только если оно заметно впереди второго и масса детали сходится
    с массой заготовки такой длины (0.6-1.02)."""
    if kind in ("round", "square") or not mass_kg:
        return None
    try:
        chunks = cdw_geometry.unpack_contents(path)
    except Exception:                                        # noqa: BLE001
        return None
    cnt: collections.Counter = collections.Counter()
    for chunk in chunks:
        for sh in range(8):
            n = (len(chunk) - sh) // 8
            if n < 1:
                continue
            for x in struct.unpack_from("<%dd" % n, chunk, sh):
                if x == x and 15.0 <= x <= 20000.0 and abs(x - round(x, 1)) < 1e-6:
                    cnt[round(x, 1)] += 1
    floor = 1.5 * max(need)
    cand = [(c, v) for v, c in cnt.items() if v >= floor and v not in _POW2]
    cand.sort(reverse=True)
    if not cand or cand[0][0] < 20:
        return None
    if len(cand) > 1 and cand[0][0] < 1.3 * cand[1][0]:
        return None
    L = cand[0][1]
    bm = _lin_mass(kind, head, need, L, rho)
    if not bm or not (0.6 <= mass_kg / bm <= 1.02):
        return None
    return L


def _dominant_length(cands, kind: str, head: str, need: List[float], mass_kg) -> Optional[float]:
    """Сечение в записях не нашлось (деталь собрана из эскизов): длина это размер,
    общий почти для всех габаритных записей. Принимается, только если масса
    детали не больше массы заготовки такой длины."""
    if kind in ("round", "square") or not cands:
        return None
    weight: collections.Counter = collections.Counter()
    for dims, wgt in cands:
        for v in set(dims):
            if v >= 20:
                weight[v] += wgt
    if not weight:
        return None
    ranked = sorted(weight.items(), key=lambda kv: (kv[1], kv[0]), reverse=True)
    best = ranked[0]
    if len(ranked) > 1 and best[1] < 1.5 * ranked[1][1]:
        return None                     # явного лидера нет, длину не угадываем
    L = best[0]
    mass_blank = _lin_mass(kind, head, need, L, 7.85)
    if mass_kg and mass_blank and mass_kg > mass_blank * 1.01:
        return None
    return L


def with_material(stock: "Stock", material: str, density=None) -> Optional["Stock"]:
    """Тот же габарит модели для другого исполнения (другой сортамент у той же
    геометрии): длина остаётся, меняются подпись сечения и масса заготовки."""
    if stock is None or stock.kind != "lin":
        return None
    head = _head(material)
    sec = _linear_section(head)
    if sec is None:
        return None
    kind, label, need = sec
    st = Stock("lin", l_mm=stock.l_mm, section=label, method=stock.method)
    st.blank_mass_kg = _lin_mass(kind, head, need, stock.l_mm, _rho(density))
    return st


def _per_m(kind: str, head: str, need: List[float], rho: float, od: Optional[float] = None) -> Optional[float]:
    """Масса погонного метра сортамента, кг/м (None, если неизвестна)."""
    per_m = KG_PER_M.get(_norm(head))
    if per_m is None and kind == "beam":                  # «Балка IPE 360 DIN 1025»
        nh = _norm(head)
        per_m = next((v for k, v in KG_PER_M.items() if nh.startswith(k)), None)
    if kind == "channel":
        per_m = KG_PER_M_CHANNEL.get(need[0] / 10)
        if per_m is None and need[0] / 10 == int(need[0] / 10):
            per_m = KG_PER_M_CHANNEL.get(int(need[0] / 10))
    if not per_m and kind == "tube":
        n = _nums(head)
        if len(n) == 2 and n[1] * 2 < n[0]:               # труба D x s
            d = od or n[0]
            per_m = math.pi * n[1] * (d - n[1]) * rho / 1000.0
    if per_m:
        return per_m
    if kind == "round":
        return math.pi * need[0] ** 2 / 4 * rho * 1e-3
    if kind == "square":
        return need[0] ** 2 * rho * 1e-3
    return None


def _lin_mass(kind: str, head: str, need: List[float], L: float, rho: float,
              od: Optional[float] = None) -> Optional[float]:
    per_m = _per_m(kind, head, need, rho, od)
    return round(per_m * L / 1000.0, 6) if per_m else None


def _up(x: float, tol: float = 0.06) -> float:
    """Размер заготовки вверх до целого мм (с допуском на вычислительный шум)."""
    return float(math.ceil(x - tol))


def _up5(x: float) -> float:
    return float(math.ceil(x / 5.0 - 1e-9) * 5)


def stock_from_step_hint(hint: dict, density=None) -> Optional[Stock]:
    """Turn STEP topology evidence into a standard, explicitly theoretical blank."""
    if not isinstance(hint, dict):
        return None
    shape = str(hint.get("shape_type") or "").strip().casefold()
    nums = _nums(str(hint.get("stock_size_hint") or ""))
    rho = _rho(density or hint.get("density_used"))
    if not nums:
        return None
    method = "теоретическая рекомендация по топологии STEP"

    if shape == "лист" and len(nums) >= 3:
        raw_t, d1, d2 = nums[:3]
        from core.engine import pick_standard_sheet_thickness
        t = float(pick_standard_sheet_thickness(raw_t))
        if t < raw_t:
            return None
        h, l = sorted((_up(d1), _up(d2)))
        st = Stock("sheet", h_mm=h, l_mm=l, thickness_mm=t,
                   section=f"Лист {t:g} ГОСТ 19903-2015", method=method)
        st.blank_mass_kg = round(h * l * t * rho * 1e-6, 6)
        return st

    if shape == "труба" and len(nums) >= 3:
        d, wall, length = nums[:3]
        d_std = next((v for v in (10,12,14,16,18,20,22,25,28,30,32,34,35,38,40,42,45,48,50,53,54,57,60,63.5,68,70,73,76,83,89,95,102,108,114,127,133,140,146,152,159,168,180,194,203,219,245,273,299,325) if v >= d - .05), None)
        wall_std = next((v for v in (1.5,2,2.5,3,3.5,4,5,6,7,8,10,12) if v >= wall - .05), None)
        if d_std is None or wall_std is None:
            return None
        length = _up(length)
        label = f"Труба {d_std:g}x{wall_std:g} ГОСТ 8732-78"
        st = Stock("lin", l_mm=length, section=label, method=method)
        st.blank_mass_kg = _lin_mass("tube", f"Труба {d_std:g}x{wall_std:g}", [d_std, wall_std], length, rho, d_std)
        return st

    if shape in ("трубапроф", "труба проф") and len(nums) >= 4:
        a, b, wall, length = nums[:4]
        pairs = ((15,10),(20,10),(20,15),(25,10),(25,15),(25,20),(30,10),(30,15),(30,20),(30,25),(40,20),(40,25),(40,30),(40,40),(50,25),(50,30),(50,40),(50,50),(60,30),(60,40),(60,50),(60,60),(70,50),(80,40),(80,60),(80,80),(100,50),(100,60),(100,80),(100,100),(120,80),(120,100),(120,120),(140,100),(140,120),(150,100),(150,150),(180,100),(180,150),(200,100),(200,160),(200,200))
        a, b = max(a, b), min(a, b)
        section = next(((x,y) for x,y in pairs if x >= a and y >= b), None)
        wall_std = next((v for v in (1.5,2,2.5,3,3.5,4,5,6,7,8,10,12) if v >= wall - .05), None)
        if section is None or wall_std is None:
            return None
        a_std, b_std = section
        length = _up(length)
        label = f"Труба профильная {a_std:g}x{b_std:g}x{wall_std:g} ГОСТ 8639-82"
        area = a_std*b_std - max(0,a_std-2*wall_std)*max(0,b_std-2*wall_std)
        st = Stock("lin", l_mm=length, section=label, method=method)
        st.blank_mass_kg = round(area*rho*length*1e-6, 6)
        return st

    if shape == "квадрат" and len(nums) >= 2:
        side, length = nums[:2]
        side_std = next((v for v in (6,8,10,12,14,16,18,20,22,25,28,30,32,36,40,45,50,55,60,65,70,75,80,90,100,110,120,130,140,150,160,180,200) if v >= side - .05), None)
        if side_std is None:
            return None
        length = _up(length)
        label = f"Квадрат {side_std:g} ГОСТ 2591-2006"
        st = Stock("lin", l_mm=length, section=label, method=method)
        st.blank_mass_kg = _lin_mass("square", label, [side_std], length, rho)
        return st
    return None


def _tube_od(n: List[float], ds) -> float:
    """Наружный диаметр круглой трубы. «Труба 25х3,2 ГОСТ 3262» это условный проход DN25
    (наружный диаметр 33,5): выбирается тот диаметр, который виден в габарите модели."""
    d0 = n[0]
    dn = DN_OD.get(int(d0)) if float(d0).is_integer() else None
    if dn and any(_near(d, dn) for d in ds) and not any(_near(d, d0) for d in ds):
        return dn
    return d0


def stock_from_body(dims, material: str, mass_kg: Optional[float], density=None) -> Optional[Stock]:
    """Заготовка по габариту тела, который отдал сам КОМПАС (три размера, мм).
    То же правило, что и по записям файла, но без выбора среди кандидатов.
    None, если размер не получается (гнутая деталь без размера, не тот сортамент)."""
    try:
        ds = [float(d) for d in dims]
    except (TypeError, ValueError):
        return None
    if len(ds) != 3 or min(ds) <= 0:
        return None
    head = _head(material)
    w = head.lower()
    rho = _rho(density)
    if w.startswith(("лист", "жесть")):
        t = _sheet_thickness(head)
        if not t:
            return None
        # толщина листа или чуть больше (бобышка, фаска, допуск проката): лист плоский
        idx = [i for i, d in enumerate(ds)
               if abs(d - t) < 0.011 + 0.001 * t or t < d <= 1.1 * t + 1.0]
        if len(idx) != 1:
            return None                       # гнутая или нестандартная толщина: оценка по массе
        h, l = sorted(d for i, d in enumerate(ds) if i != idx[0])
        h, l = _up(h), _up(l)
        if mass_kg and h * l < 0.95 * (mass_kg / (t * rho * 1e-6)):
            return None
        st = Stock("sheet", h_mm=h, l_mm=l, thickness_mm=t, method="габарит КОМПАС")
        st.blank_mass_kg = round(h * l * t * rho * 1e-6, 6)
        return st
    sec = _linear_section(head)
    if sec is None:
        return None
    kind, label, need = sec
    od = None
    if kind == "tube" and len(_nums(head)) == 2:
        od = _tube_od(_nums(head), ds)
        need = [od, od]
    L = _length_from(kind, need, ds)
    if not L:
        return None
    L = _up(L)
    st = Stock("lin", l_mm=L, section=label, method="габарит КОМПАС")
    st.blank_mass_kg = _lin_mass(kind, head, need, L, rho, od)
    return st


def estimate_from_mass(dims, material: str, mass_kg: Optional[float], density=None) -> Optional[Stock]:
    """Оценка заготовки для гнутой или составной детали, у которой габарит не равен
    заготовке: лист (развёртка) или пруток/труба/профиль (длина по массе). Длина или
    большая сторона берётся из габарита КОМПАС, второй размер или длина считаются
    по массе детали. Всегда предварительная: строка помечается «проверить»."""
    try:
        ds = [float(d) for d in dims]
    except (TypeError, ValueError):
        return None
    if len(ds) != 3 or min(ds) <= 0 or not mass_kg or mass_kg <= 0:
        return None
    head = _head(material)
    w = head.lower()
    rho = _rho(density)
    if w.startswith(("лист", "жесть")):
        t = _sheet_thickness(head)
        if not t:
            return None
        L = _up(max(ds))
        width = _up5(mass_kg / (t * rho * 1e-6) / L)
        h, l = sorted((width, L))
        st = Stock("sheet", h_mm=h, l_mm=l, thickness_mm=t, method="оценка по габариту КОМПАС и массе")
        st.blank_mass_kg = round(h * l * t * rho * 1e-6, 6)
        return st
    sec = _linear_section(head)
    if sec is None:
        return None
    kind, label, need = sec
    od = None
    if kind == "tube" and len(_nums(head)) == 2:
        od = _tube_od(_nums(head), ds)
        need = [od, od]
    per_m = _per_m(kind, head, need, rho, od)
    if not per_m:
        return None
    L = _up5(mass_kg / per_m * 1000.0)
    st = Stock("lin", l_mm=L, section=label, method="оценка по габариту КОМПАС и массе")
    st.blank_mass_kg = round(per_m * L / 1000.0, 6)
    return st


def recommend_from_catalog_geometry(part_name, dims, material, mass_kg, density=None,
                                   side_allowance_mm: float = 5.0) -> Optional[Stock]:
    """Conservative candidate search for round bars and channels.

    Catalog ranges act as filters; exact sizes come from the GOST nominal table
    already used by the app. A candidate is returned only when geometry and
    mass both fit. Market availability remains unconfirmed.
    """
    try:
        ds = [float(v) for v in dims]
    except (TypeError, ValueError):
        return None
    if len(ds) != 3 or min(ds) <= 0 or not mass_kg or mass_kg <= 0:
        return None

    try:
        from core.paths import PROJECT_ROOT
        import json
        catalog_path = PROJECT_ROOT / "data" / "purchasing_catalog.json"
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
        entries = catalog.get("sheets", {}).get("Позиции каталога", [])
    except Exception:  # noqa: BLE001
        return None

    def market_entry(stock_type):
        return next((row for row in entries
                     if row.get("stock_type") == stock_type
                     and row.get("record_status") == "market_range"), None)

    def range_has_grade(entry, value):
        grades = str((entry or {}).get("material_mark") or "").casefold()
        if not grades:
            return True
        key = re.sub(r"[^0-9а-яa-z]", "", str(value or "").casefold())
        if not key:
            return False
        return any(re.sub(r"[^0-9а-яa-z]", "", token.casefold()) in key
                   for token in grades.split(";") if token.strip())

    name = str(part_name or "").casefold().replace("ё", "е")
    rho = _rho(density)
    side = max(0.0, float(side_allowance_mm or 0.0))
    long_dim = max(ds)
    cross = sorted(d for d in ds if d != long_dim)
    if len(cross) != 2:
        cross = sorted(ds)[:2]
    candidates = []

    # Rotational parts: use the nominal round size that covers the measured
    # diameter, then add allowance only to cut length.
    round_words = ("винт", "пинол", "вал", "ось", "болт", "шпилька", "палец")
    round_range = market_entry("Круг")
    if (any(word in name for word in round_words)
            and max(cross) > 0
            and abs(cross[0] - cross[1]) / max(cross) <= 0.05
            and long_dim >= 1.8 * max(cross)):
        try:
            from core.engine import pick_round_diameter
            grade_match = re.search(
                r"(?<![а-яa-z0-9])(?:ст3(?:сп|пс|кп)?|09г2с|45)(?![а-яa-z0-9])",
                str(material or "").casefold()
            )
            if round_range and grade_match and range_has_grade(round_range, grade_match.group(0)):
                diameter = float(pick_round_diameter(max(cross)))
                length = _up(long_dim + 2.0 * side)
                mass = _lin_mass("round", f"Круг {diameter:g}", [diameter], length, rho)
                ratio = mass / float(mass_kg) if mass else 0.0
                if 0.98 <= ratio <= 2.5:
                    candidates.append((ratio, Stock(
                        "lin", l_mm=length,
                        section=f"Круг {diameter:g} ГОСТ 2590-2006",
                        blank_mass_kg=mass,
                        method=("теоретическая рекомендация: диапазон каталога "
                                f"{round_range.get('supplier_or_source', 'рынка')} + "
                                "номинал ГОСТ 2590-2006; точный SKU не подтверждён")
                    ))))
        except Exception:  # noqa: BLE001
            pass

    # Channel candidates require an exact height match and a mass per metre
    # compatible with the measured part. Never use a generic bounding box.
    channel_range = market_entry("Швеллер")
    if ("попереч" in name and channel_range and 32 <= min(cross) <= 115
            and 50 <= max(cross) <= 400):
        h = max(cross)
        try:
            from core.engine import SHVELLER_KG_PER_M
            profile_no = min(SHVELLER_KG_PER_M, key=lambda n: abs(n * 10.0 - h))
            if abs(profile_no * 10.0 - h) <= max(3.0, h * 0.02):
                length = _up(long_dim + 2.0 * side)
                per_m = SHVELLER_KG_PER_M[profile_no]
                mass = round(per_m * length / 1000.0, 6)
                ratio = mass / float(mass_kg) if mass else 0.0
                if 0.98 <= ratio <= 2.5:
                    nearby = [row for row in entries
                              if row.get("stock_type") == "Швеллер"
                              and row.get("record_status") == "observed_in_app_data"
                              and str(profile_no) in str(row.get("section_or_size", ""))]
                    series = "У" if nearby and "У" in str(nearby[0].get("section_or_size", "")) else "П"
                    candidates.append((ratio, Stock(
                        "lin", l_mm=length,
                        section=f"Швеллер {profile_no:g}{series} ГОСТ 8240-97",
                        blank_mass_kg=mass,
                        method=("теоретическая рекомендация: геометрия и масса детали; "
                                f"диапазон каталога {channel_range.get('supplier_or_source', 'рынка')} "
                                "+ номинал ГОСТ 8240-97; наличие типоразмера не подтверждено")
                    ))))
        except Exception:  # noqa: BLE001
            pass

    return min(candidates, key=lambda item: (item[0], item[1].blank_mass_kg))[1] if candidates else None


def with_allowance(stock: Optional[Stock], side_mm: float) -> Optional[Stock]:
    """Заготовка с припуском на обработку: side_mm на каждую обрабатываемую поверхность,
    то есть +2*side_mm к каждому размеру (длине L и ширине H листа, длине сортового проката).
    Сечение сортамента и толщина листа не меняются. Масса заготовки пересчитывается."""
    if stock is None or not side_mm or side_mm <= 0:
        return stock
    a = 2.0 * side_mm
    if stock.kind == "sheet":
        h, l = stock.h_mm + a, stock.l_mm + a
        k = (h * l) / (stock.h_mm * stock.l_mm) if stock.h_mm and stock.l_mm else 1.0
        new = replace(stock, h_mm=h, l_mm=l)
    else:
        l = stock.l_mm + a
        k = l / stock.l_mm if stock.l_mm else 1.0
        new = replace(stock, l_mm=l)
    if stock.blank_mass_kg is not None:
        new.blank_mass_kg = round(stock.blank_mass_kg * k, 6)
    return new


def plausible(stock: Optional[Stock], mass_kg: Optional[float]) -> bool:
    """Заготовка не легче детали и не тяжелее её в разы: так выглядит нормальная заготовка."""
    if stock is None:
        return False
    if not mass_kg or not stock.blank_mass_kg:
        return True
    return 0.98 <= stock.blank_mass_kg / mass_kg <= 1.35


def _sheet_by_edges(boxes, t: float, enough) -> Optional[tuple]:
    """Запасной путь: целого габарита листа в модели нет, но обе его стороны
    записаны отдельными кромками (t x d x t), по 5-6 раз каждая. Берутся две
    наибольшие такие стороны, если площадь не меньше площади детали."""
    edges = {}
    for dims, wgt in boxes:
        idx = [i for i, d in enumerate(dims) if abs(d - t) < 0.011 + 0.001 * t]
        if len(idx) == 2 and wgt >= 5:
            d = max(dims)
            if d > t * 3:
                edges[round(d, 2)] = max(edges.get(round(d, 2), 0), wgt)
    if len(edges) < 2:
        return None
    a, b = sorted(edges, reverse=True)[:2]
    h, l = min(a, b), max(a, b)
    return (h, l) if enough(h, l) else None


def _sheet(path, head: str, mass_kg, density, rho: float) -> Optional[Stock]:
    from core import cdw_contour
    t = _sheet_thickness(head)
    if not t:
        return None
    tri = None
    try:
        g = cdw_contour.part_gabarit_m3d(path, head, mass_kg, density) if mass_kg else None
    except Exception:                                        # noqa: BLE001
        g = None
    # заготовка не может быть меньше детали: площадь H x L >= площади, взятой из массы
    area_part = (mass_kg / (t * rho * 1e-6)) if mass_kg else 0.0

    def enough(h, l, k=0.99):
        return h * l >= k * area_part

    if g:
        tri = (min(g[0], g[1]), max(g[0], g[1]))
        if not enough(*tri):
            tri = None
    method = g[2] if g else ""
    strong = []
    for dims, wgt in strong_boxes(path):
        idx = [i for i, d in enumerate(dims) if abs(d - t) < 0.011 + 0.001 * t]
        if idx:
            rest = sorted(d for i, d in enumerate(dims) if i != idx[0])
            if enough(rest[0], rest[1], 0.95):       # масса может быть задана вручную
                strong.append((wgt, (rest[0], rest[1])))
    pick = tri
    if tri:
        dom = [c for c in strong if c[1][0] >= tri[0] - 0.5 and c[1][1] >= tri[1] - 0.5
               and (abs(c[1][0] - tri[0]) > 0.5 or abs(c[1][1] - tri[1]) > 0.5)]
        if dom:
            dom.sort(key=lambda c: c[1][0] * c[1][1])
            pick, method = dom[0][1], "габарит модели"
    elif strong:
        strong.sort(key=lambda c: (-c[0], c[1][0] * c[1][1]))
        pick, method = strong[0][1], "габарит модели"
    if not pick:
        pick = _sheet_by_edges(strong_boxes(path), t, enough)
        method = "габарит модели"
    if not pick:
        return None
    h, l = pick
    st = Stock("sheet", h_mm=h, l_mm=l, thickness_mm=t, method=method)
    st.blank_mass_kg = round(h * l * t * rho * 1e-6, 6)
    return st


def _norm_mark(s) -> str:
    return re.sub(r"[\s\u00a0]+", "", str(s or "")).lower()


def match_bodies(embs: list, bodies) -> dict:
    """Габарит КОМПАС для каждого исполнения: {индекс строки: (a, b, c)}.
    Сопоставление по обозначению; если обозначения не сошлись, а число исполнений
    одинаково, то по порядку (индекс 0 это основное исполнение без суффикса)."""
    out = {}
    if not bodies:
        return out
    by_mark = {_norm_mark(b.get("marking")): b for b in bodies if b.get("marking")}
    for k, emb in enumerate(embs):
        b = by_mark.get(_norm_mark(emb.get("drawing_no")))
        if b and b.get("dims"):
            out[k] = tuple(b["dims"])
    if not out and len(bodies) == len(embs):
        for k, b in enumerate(bodies):
            if b.get("dims"):
                out[k] = tuple(b["dims"])
    return out


def match_kompas(embs: list, bodies) -> dict:
    """То же, что match_bodies, но с массой: {индекс: {"dims": (...), "mass_kg": x или None}}."""
    out = {}
    if not bodies:
        return out
    by_mark = {_norm_mark(b.get("marking")): b for b in bodies if b.get("marking")}

    def pack(b):
        m = b.get("mass_g")
        return {"dims": tuple(b["dims"]), "mass_kg": (m / 1000.0 if m else None)}

    for k, emb in enumerate(embs):
        b = by_mark.get(_norm_mark(emb.get("drawing_no")))
        if b and b.get("dims"):
            out[k] = pack(b)
    if not out and len(bodies) == len(embs):
        for k, b in enumerate(bodies):
            if b.get("dims"):
                out[k] = pack(b)
    return out
