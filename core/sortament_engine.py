"""Перебор стандартных сортаментов по точному габариту тела из КОМПАС.

Все совпадения предварительные: габаритный параллелепипед не доказывает
форму сечения, технологию изготовления или соответствие допускам.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import pi, sqrt


@dataclass(frozen=True)
class Candidate:
    kind: str
    sortament: str
    gost: str
    size: str
    length_mm: float
    blank_mass_kg: float | None
    status: str = "Требует проверки"
    note: str = "Совпадение по габаритам; подтвердите форму сечения, материал и припуски"


SHEET_THICKNESSES = [1.5, 2, 2.5, 3, 4, 5, 6, 8, 10, 12, 14, 16, 18, 20, 25, 30, 32, 36, 40]
ROUND_D = [5, 6, 8, 10, 12, 14, 16, 18, 20, 22, 24, 25, 27, 30, 32, 35, 36, 40, 45, 50, 55, 60, 65, 70, 75, 80, 85, 90, 100, 110, 120, 130, 140, 150, 160, 180, 200]
SQUARE_D = [6, 8, 10, 12, 14, 16, 18, 20, 22, 25, 30, 32, 35, 36, 40, 45, 50, 55, 60, 70, 80, 90, 100, 110, 120, 140, 150, 160, 180, 200]
HEX_D = [8, 9, 10, 11, 12, 13, 14, 17, 19, 22, 24, 27, 30, 32, 36, 41, 46, 50, 55, 60, 65, 70, 75, 80, 85, 90, 95, 100]
CHANNEL_H = [50, 65, 80, 100, 120, 140, 160, 180, 200, 220, 240, 270, 300, 330, 360, 400]
BEAM_H = [100, 120, 140, 160, 180, 200, 220, 240, 270, 300, 330, 360, 400, 450, 500, 550, 600]
TUBE_D = [10, 12, 14, 16, 18, 20, 22, 25, 27, 30, 32, 35, 38, 40, 42, 45, 48, 50, 57, 60, 63.5, 70, 76, 80, 89, оль, 108, 114, 127, 133, 140, 159, 168, 219]
WALLS = [1, 1.5, 2, 2.5, 3, 3.5, 4, 5, 6, 7, 8, 9, 10, 12]
PROFILE_SIDES = [10, 15, 20, 25, 30, 40, 50, 60, 70, 80, 100, 120, 140, 150, 160, 180, 200]


def _mass(area_mm2: float, length_mm: float, density: float) -> float:
    return round(area_mm2 * length_mm * density / 1e9, 4)


def _candidate(kind, label, gost, size, length, area, density):
    return Candidate(kind, label, gost, size, round(length, 2),
                     _mass(area, length, density) if area and density else None)


def find_candidates(dims, density=None, allowance_mm=0.0):
    """Возвращает все каталожные сечения, чьи габариты укладываются в модель."""
    try:
        ds = sorted(float(x) for x in dims)
        rho = float(density or 7850.0)
        allowance = max(0.0, float(allowance_mm))
    except (TypeError, ValueError):
        return []
    if len(ds) != 3 or ds[0] <= 0 or ds[-1] > 100000 or not 500 <= rho <= 25000:
        return []
    a, b, length = ds[0] + allowance, ds[1] + allowance, ds[2] + allowance
    out = []

    # Лист: толщина не меньше минимального размера; стороны листа покрывают план.
    for t in SHEET_THICKNESSES:
        if t + 0.05 >= ds[0] and t <= ds[0] * 1.25 + 1.0:
            out.append(_candidate("Лист", "Лист горячекатаный", "ГОСТ 19903-2015",
                                  f"{t:g} × {b:g} × {length:g} мм", length,
                                  b * length, rho))

    # Плоские профили по поперечному габариту.
    for d in ROUND_D:
        if d >= a and d <= b * 1.001:
            out.append(_candidate("Круг", "Круглый прокат", "ГОСТ 2590-2006",
                                  f"Ø{d} мм; L={length:g} мм", length,
                                  pi * d * d / 4, rho))
    for d in SQUARE_D:
        if d >= a and d <= b:
            out.append(_candidate("Квадрат", "Квадрат", "ГОСТ 2591-2006",
                                  f"{d} × {d} мм; L={length:g} мм", length, d*d, rho))
    for d in HEX_D:
        across = d * 2 / sqrt(3)
        if across >= a and across <= b:
            out.append(_candidate("Шестигранник", "Шестигранник", "ГОСТ 2879-2006",
                                  f"S={d} мм; L={length:g} мм", length,
                                  sqrt(3) * d*d / 2, rho))

    # Круглая труба. Наружный диаметр должен вписываться в обе поперечные оси.
    for d in TUBE_D:
        for wall in WALLS:
            if 2*wall >= d:
                continue
            if d >= b and d <= min(a, b) * 1.05:
                area = pi * (d*d - (d-2*wall)**2) / 4
                out.append(_candidate("Труба", "Труба круглая", "ГОСТ 8732-78",
                                      f"Ø{d} × {wall} мм; L={length:g} мм", length, area, rho))

    # Профильная труба: наружные стороны, затем толщина стенки.
    for h in PROFILE_SIDES:
        for w in PROFILE_SIDES:
            if h < w or h < a or w < a or h > b or w > b:
                continue
            for wall in WALLS:
                if 2*wall >= w:
                    continue
                area = h*w - (h-2*wall)*(w-2*wall)
                out.append(_candidate("Труба профильная", "Профильная труба",
                                      "ГОСТ 30245-2003", f"{h} × {w} × {wall} мм; L={length:g} мм",
                                      length, area, rho))

    # Полоса: поперечник B×t, все стандартные размеры.
    strip_t = [4,5,6,7,8,9,10,12,14,16,18,20,25,30,32,36,40,45,50,56,60]
    strip_b = [10,12,14,16,18,20,22,25,28,30,32,36,40,45,50,56,60,63,65,70,75,80,90,100,110,120,125,140,150,160,180,200]
    for t in strip_t:
        for w in strip_b:
            if t >= a and w >= b:
                out.append(_candidate("Полоса", "Полоса", "ГОСТ 103-2006",
                                      f"{t} × {w} мм; L={length:g} мм", length, t*w, rho))

    # Уголки, швеллеры и двутавры: проверка только по габаритному прямоугольнику.
    for leg in [20,25,28,30,32,35,40,45,50,56,63, ಏ,75,80,90,100,110,125,140,160,180,200]:
        for wall in [3,4,5,6,7,8,9,10,12,14,16]:
            if leg >= b and wall >= a:
                area = (2*leg-wall)*wall
                out.append(_candidate("Уголок", "Уголок равнополочный", "ГОСТ 8509-93",
                                      f"{leg} × {leg} × {wall} мм; L={length:g} мм", length, area, rho))
    for h in CHANNEL_H:
        if h >= b and h/2 >= a:
            out.append(_candidate("Швеллер", "Швеллер", "ГОСТ 8240-97",
                                  f"№{h}; L={length:g} мм", length, h*8, rho))
    for h in BEAM_H:
        if h >= b and h/2 >= a:
            out.append(_candidate("Двутавр", "Двутавр", "ГОСТ 8239-89",
                                  f"№{h}; L={length:g} мм", length, h*10, rho))

    # Стабильная сортировка по типу и возрастанию размера; дубликаты удаляются.
    unique = {}
    for item in out:
        unique[(item.kind, item.size, item.gost)] = item
    return sorted(unique.values(), key=lambda x: (x.kind, x.size))
