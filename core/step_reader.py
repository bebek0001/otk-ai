# ===========================
# STEP_READER.PY — чтение 3D-моделей (STEP/STP)
# ===========================
#
# Читает 3D-модели в формате STEP (.stp/.step), экспортированные из КОМПАС,
# и извлекает всё нужное для определения заготовки:
#   • обозначение и наименование детали (из метаданных STEP)
#   • габариты по осям X/Y/Z
#   • объём детали и габаритный объём
#   • массу заготовки и массу чистовую
#   • тип формы (плоская → лист, тело вращения → круг/труба, призма → квадрат)
#
# ВАЖНО: формат КОМПАС .m3d — закрытый, напрямую не читается.
# Нужен экспорт в STEP (КОМПАС умеет, в т.ч. пакетно).
#
# МАТЕРИАЛ: при экспорте КОМПАС→STEP марка материала ТЕРЯЕТСЯ.
# Её нужно брать из чертежа, спецификации или вводить вручную.

import os
import re
import math
from dataclasses import dataclass, field
from typing import Optional, List, Dict, Any, Tuple

from core import logger

# Плотности материалов (кг/м³)
DENSITY = {
    "сталь": 7850,
    "нержавейка": 7900,
    "алюминий": 2700,
    "медь": 8900,
    "латунь": 8500,
    "чугун": 7200,
}
DEFAULT_DENSITY = 7850.0


def _effective_density(density: Optional[float]) -> Tuple[float, bool]:
    """Returns density and whether it is an explicitly conditional default."""
    return (DEFAULT_DENSITY, True) if density is None else (float(density), False)


def ocp_available() -> tuple:
    """
    Проверяет, установлена ли библиотека OpenCASCADE (cadquery-ocp),
    без которой STEP читать нельзя.
    Возвращает (True, "") или (False, текст_ошибки).
    """
    try:
        from OCP.STEPControl import STEPControl_Reader  # noqa: F401
        return True, ""
    except Exception as e:
        return False, str(e)


@dataclass
class StepModel:
    """Результат разбора 3D-модели."""
    file_path: str
    drawing_no: str = ""          # обозначение (135517.03.00.051)
    part_name: str = ""           # наименование (Платик)

    # Габариты по осям, мм
    dx: float = 0.0
    dy: float = 0.0
    dz: float = 0.0

    # Отсортированные: длина >= ширина >= толщина
    length_mm: float = 0.0
    width_mm: float = 0.0
    thickness_mm: float = 0.0

    volume_mm3: float = 0.0        # реальный объём детали
    bbox_volume_mm3: float = 0.0   # габаритный объём (коробка)
    blank_volume_mm3: float = 0.0  # объём заготовки (по типу проката)

    mass_part_kg: float = 0.0     # масса чистовая (деталь)
    mass_blank_kg: float = 0.0    # масса заготовки (габарит)

    center_of_mass: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    surface_area_mm2: float = 0.0

    n_planar: int = 0             # плоских граней
    n_cylindrical: int = 0        # цилиндрических граней
    n_other: int = 0

    shape_type: str = ""          # "Лист" / "Круг" / "Труба" / "Квадрат" / "?"
    stock_size_hint: str = ""     # подсказка размера заготовки
    shape_confidence: str = "низкая"
    shape_evidence: str = ""
    section_width_mm: float = 0.0
    section_height_mm: float = 0.0
    section_area_mm2: float = 0.0
    section_wall_mm: float = 0.0
    section_count: int = 0

    material_mark: Optional[str] = None   # НЕ извлекается из STEP (теряется)
    density_used: float = DEFAULT_DENSITY
    density_is_assumed: bool = False

    protocol: str = ""


# ============================================================
# МЕТАДАННЫЕ ИЗ ТЕКСТА STEP
# ============================================================

def _decode_step_unicode(s: str) -> str:
    """Раскодирует STEP-юникод вида \\X2\\041F043B...\\X0\\ → 'Платик'."""
    def rep(m):
        h = m.group(1)
        try:
            return "".join(chr(int(h[i:i + 4], 16)) for i in range(0, len(h), 4))
        except Exception:
            return m.group(0)
    return re.sub(r"\\X2\\([0-9A-Fa-f]+)\\X0\\", rep, s)


def _read_step_text(path: str) -> str:
    """Читает STEP как текст (КОМПАС пишет в cp1251)."""
    raw = open(path, "rb").read()
    for enc in ("utf-8", "cp1251", "latin-1"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("latin-1", errors="replace")


def extract_step_metadata(path: str) -> Dict[str, str]:
    """
    Достаёт обозначение и наименование из сущности PRODUCT.
    Пример: PRODUCT('135517.03.00.051','Платик','NONE',(#27))
    """
    out = {"drawing_no": "", "part_name": ""}
    try:
        txt = _read_step_text(path)
        m = re.search(r"PRODUCT\(\s*'([^']*)'\s*,\s*'([^']*)'", txt)
        if m:
            out["drawing_no"] = _decode_step_unicode(m.group(1)).strip()
            out["part_name"] = _decode_step_unicode(m.group(2)).strip()
        # запасной вариант — из FILE_NAME
        if not out["drawing_no"]:
            m2 = re.search(r"FILE_NAME\(\s*'([^']*)'", txt)
            if m2:
                val = _decode_step_unicode(m2.group(1)).strip()
                mm = re.match(r"([\d.]+)\s+(.*)", val)
                if mm:
                    out["drawing_no"] = mm.group(1)
                    out["part_name"] = mm.group(2)
    except Exception as e:
        logger.warn(f"STEP: не удалось прочитать метаданные: {e}")
    return out


# ============================================================
# ГЕОМЕТРИЯ ЧЕРЕЗ OpenCASCADE
# ============================================================

def _analyze_faces(shape) -> Dict[str, Any]:
    """
    Считает типы граней и собирает цилиндры с радиусом И осью.
    Ось важна: скругления профиля идут ВДОЛЬ детали, отверстия — поперёк.
    """
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopAbs import TopAbs_FACE
    from OCP.TopoDS import TopoDS
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane, GeomAbs_Cylinder

    n_plane = n_cyl = n_other = 0
    cylinders: List[Dict[str, Any]] = []

    exp = TopExp_Explorer(shape, TopAbs_FACE)
    while exp.More():
        try:
            surf = BRepAdaptor_Surface(TopoDS.Face_s(exp.Current()))
            t = surf.GetType()
            if t == GeomAbs_Plane:
                n_plane += 1
            elif t == GeomAbs_Cylinder:
                n_cyl += 1
                cyl = surf.Cylinder()
                d = cyl.Axis().Direction()
                loc = cyl.Axis().Location()
                cylinders.append({
                    "r": round(cyl.Radius(), 3),
                    "axis": (round(abs(d.X()), 3), round(abs(d.Y()), 3), round(abs(d.Z()), 3)),
                    "loc": (loc.X(), loc.Y(), loc.Z()),
                })
            else:
                n_other += 1
        except Exception:
            n_other += 1
        exp.Next()

    return {"n_plane": n_plane, "n_cyl": n_cyl, "n_other": n_other,
            "cylinders": cylinders,
            "radii": [c["r"] for c in cylinders]}


def _axis_index(dx: float, dy: float, dz: float) -> int:
    """Индекс оси наибольшего габарита (0=X, 1=Y, 2=Z) — ось длины детали."""
    dims = [dx, dy, dz]
    return dims.index(max(dims))


def _is_along(axis_tuple, idx: int, tol: float = 0.05) -> bool:
    """Цилиндр направлен вдоль оси idx?"""
    return abs(axis_tuple[idx] - 1.0) < tol


def _point_in_polygon(x: float, y: float, polygon: List[Tuple[float, float]]) -> bool:
    """Ray casting point-in-polygon test used by the section classifier."""
    inside = False
    j = len(polygon) - 1
    for i, (xi, yi) in enumerate(polygon):
        xj, yj = polygon[j]
        if (yi > y) != (yj > y):
            crossing_x = (xj - xi) * (y - yi) / ((yj - yi) or 1e-30) + xi
            if x < crossing_x:
                inside = not inside
        j = i
    return inside


def _clean_polygon(points: List[Tuple[float, float]]) -> List[Tuple[float, float]]:
    clean: List[Tuple[float, float]] = []
    for point in points:
        if not clean or math.hypot(point[0] - clean[-1][0], point[1] - clean[-1][1]) > 1e-5:
            clean.append(point)
    if len(clean) > 2 and math.hypot(clean[0][0] - clean[-1][0], clean[0][1] - clean[-1][1]) < 1e-4:
        clean.pop()
    return clean


def _polygon_area_perimeter(polygon: List[Tuple[float, float]]) -> Tuple[float, float]:
    if len(polygon) < 3:
        return 0.0, 0.0
    area2 = perimeter = 0.0
    for i, (x1, y1) in enumerate(polygon):
        x2, y2 = polygon[(i + 1) % len(polygon)]
        area2 += x1 * y2 - x2 * y1
        perimeter += math.hypot(x2 - x1, y2 - y1)
    return abs(area2) / 2.0, perimeter


def _section_mask(loops: List[List[Tuple[float, float]]], grid: int = 41):
    """Rasterize nested section loops with even/odd fill (holes stay empty)."""
    if not loops:
        return None
    xs = [p[0] for loop in loops for p in loop]
    ys = [p[1] for loop in loops for p in loop]
    xmin, xmax, ymin, ymax = min(xs), max(xs), min(ys), max(ys)
    width, height = xmax - xmin, ymax - ymin
    if width <= 1e-6 or height <= 1e-6:
        return None
    mask = [[False] * grid for _ in range(grid)]
    for iy in range(grid):
        y = ymin + (iy + 0.5) * height / grid
        for ix in range(grid):
            x = xmin + (ix + 0.5) * width / grid
            if sum(_point_in_polygon(x, y, loop) for loop in loops) % 2:
                mask[iy][ix] = True
    return mask, width, height


def _classify_section_loops(loops: List[List[Tuple[float, float]]]) -> Dict[str, Any]:
    """Classify one transverse contour without assigning a nominal size."""
    valid = [loop for loop in loops if len(loop) >= 6]
    if not valid:
        return {}
    areas_perimeters = [_polygon_area_perimeter(loop) for loop in valid]
    outer_index = max(range(len(valid)), key=lambda i: areas_perimeters[i][0])
    outer = valid[outer_index]
    ox = [p[0] for p in outer]
    oy = [p[1] for p in outer]
    xmin, xmax, ymin, ymax = min(ox), max(ox), min(oy), max(oy)
    width, height = xmax - xmin, ymax - ymin
    if width <= 0 or height <= 0:
        return {}

    # A nested contour is a through-hole. Only call it a hollow section when
    # the inner contour is centered and leaves a plausible, nonzero wall.
    inner_dims = []
    for idx, loop in enumerate(valid):
        if idx == outer_index:
            continue
        ix = [p[0] for p in loop]
        iy = [p[1] for p in loop]
        iw, ih = max(ix) - min(ix), max(iy) - min(iy)
        centered = (abs((min(ix) + max(ix)) / 2 - (xmin + xmax) / 2) <= width * 0.12
                    and abs((min(iy) + max(iy)) / 2 - (ymin + ymax) / 2) <= height * 0.12)
        if centered and iw >= width * 0.25 and ih >= height * 0.25 and iw < width * 0.98 and ih < height * 0.98:
            inner_dims.append((iw, ih, loop))
    if inner_dims:
        iw, ih, inner = max(inner_dims, key=lambda item: _polygon_area_perimeter(item[2])[0])
        outer_area, outer_perimeter = areas_perimeters[outer_index]
        inner_area, inner_perimeter = _polygon_area_perimeter(inner)
        outer_roundness = 4 * math.pi * outer_area / (outer_perimeter ** 2) if outer_perimeter else 0
        inner_roundness = 4 * math.pi * inner_area / (inner_perimeter ** 2) if inner_perimeter else 0
        wall = ((width - iw) + (height - ih)) / 4.0
        kind = "Труба" if (max(width, height) / min(width, height) < 1.12
                           and outer_roundness > 0.78 and inner_roundness > 0.72) else "ТрубаПроф"
        return {"shape_type": kind, "width": width, "height": height,
                "wall": wall, "loop_count": len(valid)}

    raster = _section_mask(valid)
    if not raster:
        return {}
    mask, width, height = raster

    def fractions(matrix):
        return [sum(row) / len(row) for row in matrix]

    def oriented_features(matrix):
        # matrix rows run from bottom to top; evaluate stable bands rather than
        # individual pixels so small fillets and raster aliasing do not decide.
        rows = fractions(matrix)
        cols = fractions([list(col) for col in zip(*matrix)])
        n = len(rows)
        edge = max(2, n // 6)
        mid = slice(n * 2 // 5, n * 3 // 5)
        bottom = sum(rows[:edge]) / edge
        top = sum(rows[-edge:]) / edge
        center = sum(rows[mid]) / len(rows[mid])
        left = sum(cols[:edge]) / edge
        right = sum(cols[-edge:]) / edge
        center_col = sum(cols[n * 2 // 5:n * 3 // 5]) / len(cols[n * 2 // 5:n * 3 // 5])
        return bottom, top, center, left, right, center_col

    # First orientation, then its transpose, so profiles may be rotated in the
    # section plane without changing the result.
    for matrix, w, h in ((mask, width, height),
                         ([list(col) for col in zip(*mask)], height, width)):
        bottom, top, center, left, right, center_col = oriented_features(matrix)
        # I section: two broad flanges and a continuous, narrow central web.
        if min(bottom, top) >= 0.56 and center <= 0.48 and center_col >= 0.62 and max(left, right) <= 0.62:
            return {"shape_type": "Двутавр", "width": w, "height": h,
                    "wall": 0.0, "loop_count": len(valid)}
        # Channel/U section: both flange ends are present, while only one side
        # has a full-height web. This distinguishes it from an I section.
        if min(bottom, top) >= 0.22 and center <= 0.62 and max(left, right) >= 0.68 and min(left, right) <= 0.55:
            return {"shape_type": "Швеллер", "width": w, "height": h,
                    "wall": 0.0, "loop_count": len(valid)}
        # Angle/L section: one edge flange in each direction, with the opposite
        # edges mostly empty.
        if ((bottom >= 0.62 and left >= 0.62 and top <= 0.55 and right <= 0.55)
                or (bottom >= 0.62 and right >= 0.62 and top <= 0.55 and left <= 0.55)
                or (top >= 0.62 and left >= 0.62 and bottom <= 0.55 and right <= 0.55)
                or (top >= 0.62 and right >= 0.62 and bottom <= 0.55 and left <= 0.55)):
            angle_type = ("Уголок" if abs(w - h) <= max(w, h) * 0.04
                          else "УголокНеравн")
            return {"shape_type": angle_type, "width": w, "height": h,
                    "wall": 0.0, "loop_count": len(valid)}
    return {}


def _analyze_cross_sections(shape) -> Dict[str, Any]:
    """Take five transverse STEP cuts and classify stable extruded sections."""
    try:
        from OCP.Bnd import Bnd_OBB
        from OCP.BRepBndLib import BRepBndLib
        from OCP.BRepAlgoAPI import BRepAlgoAPI_Section
        from OCP.BRepAdaptor import BRepAdaptor_Curve
        from OCP.GeomAbs import GeomAbs_Circle
        from OCP.gp import gp_Pnt, gp_Dir, gp_Pln
        from OCP.TopAbs import TopAbs_EDGE, TopAbs_REVERSED
        from OCP.TopExp import TopExp_Explorer
        from OCP.TopoDS import TopoDS
        from OCP.TopTools import TopTools_HSequenceOfShape
        from OCP.ShapeAnalysis import ShapeAnalysis_FreeBounds
        from OCP.BRepTools import BRepTools_WireExplorer
    except Exception as exc:
        return {"error": f"OCP section API unavailable: {exc}"}

    try:
        obb = Bnd_OBB()
        BRepBndLib.AddOBB_s(shape, obb, False, True, True)
        half = [float(obb.XHSize()), float(obb.YHSize()), float(obb.ZHSize())]
        dirs = [obb.XDirection(), obb.YDirection(), obb.ZDirection()]
        center = obb.Center()
        long_axis = max(range(3), key=lambda i: half[i])
        length = half[long_axis] * 2.0
        if length <= 1e-6:
            return {}
        cross_axes = [i for i in range(3) if i != long_axis]
        axis = dirs[long_axis]
        axis_vec = (axis.X(), axis.Y(), axis.Z())
        u, v = dirs[cross_axes[0]], dirs[cross_axes[1]]
        uv = ((u.X(), u.Y(), u.Z()), (v.X(), v.Y(), v.Z()))
        stations = (0.20, 0.35, 0.50, 0.65, 0.80)
        detected = []
        measurements = []

        for fraction in stations:
            offset = (fraction - 0.5) * length
            origin = gp_Pnt(center.X() + axis_vec[0] * offset,
                            center.Y() + axis_vec[1] * offset,
                            center.Z() + axis_vec[2] * offset)
            section = BRepAlgoAPI_Section(shape, gp_Pln(origin, gp_Dir(*axis_vec)), False)
            section.Build()
            if not section.IsDone():
                continue
            edges = TopTools_HSequenceOfShape()
            explorer = TopExp_Explorer(section.Shape(), TopAbs_EDGE)
            while explorer.More():
                edges.Append(explorer.Current())
                explorer.Next()
            if edges.Length() == 0:
                continue
            wires = TopTools_HSequenceOfShape()
            ShapeAnalysis_FreeBounds.ConnectEdgesToWires_s(edges, 1e-4, False, wires)
            loops = []
            for wi in range(1, wires.Length() + 1):
                wire = TopoDS.Wire_s(wires.Value(wi))
                wire_exp = BRepTools_WireExplorer(wire)
                points: List[Tuple[float, float]] = []
                while wire_exp.More():
                    edge = TopoDS.Edge_s(wire_exp.Current())
                    curve = BRepAdaptor_Curve(edge)
                    first, last = curve.FirstParameter(), curve.LastParameter()
                    samples = 16 if curve.GetType() == GeomAbs_Circle else 3
                    params = [first + (last - first) * i / samples for i in range(samples + 1)]
                    if edge.Orientation() == TopAbs_REVERSED:
                        params.reverse()
                    for t in params:
                        point = curve.Value(t)
                        rel = (point.X() - origin.X(), point.Y() - origin.Y(), point.Z() - origin.Z())
                        points.append((sum(rel[k] * uv[0][k] for k in range(3)),
                                       sum(rel[k] * uv[1][k] for k in range(3))))
                    wire_exp.Next()
                polygon = _clean_polygon(points)
                area, _perimeter = _polygon_area_perimeter(polygon)
                if len(polygon) >= 6 and area > 1e-3:
                    loops.append(polygon)
            summary = _classify_section_loops(loops)
            if summary:
                summary["station"] = fraction
                detected.append(summary)
                measurements.append((summary["width"], summary["height"]))

        if not detected:
            return {"length": length, "stations": len(stations), "detected": []}
        by_type: Dict[str, int] = {}
        for item in detected:
            by_type[item["shape_type"]] = by_type.get(item["shape_type"], 0) + 1
        shape_type, count = max(by_type.items(), key=lambda pair: pair[1])
        if count < 3:
            return {"length": length, "stations": len(stations), "detected": detected}
        matching = [item for item in detected if item["shape_type"] == shape_type]
        widths = [item["width"] for item in matching]
        heights = [item["height"] for item in matching]
        spread = max((max(widths) - min(widths)) / max(max(widths), 1e-6),
                     (max(heights) - min(heights)) / max(max(heights), 1e-6))
        if spread > 0.08:
            return {"length": length, "stations": len(stations), "detected": detected}
        confidence = "высокая" if count >= 4 and spread <= 0.03 else (
            "средняя" if count >= 3 and spread <= 0.08 else "низкая")
        out = dict(matching[len(matching) // 2])
        out.update({"shape_type": shape_type, "length": length, "count": count,
                    "stations": len(stations), "confidence": confidence,
                    "spread": spread, "detected": detected})
        return out
    except Exception as exc:  # noqa: BLE001 - malformed/unsupported STEP sections fall back safely
        logger.warn(f"STEP: анализ поперечных сечений не выполнен: {exc}")
        return {"error": str(exc)}


def _section_shape_hint(section: Dict[str, Any], volume_mm3: float) -> str:
    """Make a geometry-based size description without inventing a GOST number."""
    kind = section["shape_type"]
    width, height = sorted((float(section["width"]), float(section["height"])), reverse=True)
    length = float(section["length"])
    area = volume_mm3 / length if length > 0 else 0.0
    if kind == "ТрубаПроф":
        return (f"Труба проф. {width:.1f}×{height:.1f}×{section['wall']:.1f} мм по сечению STEP, "
                f"L={length:.0f}")
    if kind == "Труба":
        diameter = (width + height) / 2.0
        return (f"Труба {diameter:.1f}×{section['wall']:.1f} мм по сечению STEP, "
                f"L={length:.0f}")
    if kind == "Уголок":
        # For an ideal L contour A=t(a+b-t); this is only an estimated wall,
        # and deliberately is not rounded to a nominal GOST series.
        discriminant = (width + height) ** 2 - 4.0 * area
        wall = ((width + height) - math.sqrt(discriminant)) / 2.0 if discriminant >= 0 else 0.0
        family = ("Уголок" if abs(width - height) <= max(width, height) * 0.04
                  else "Уголок неравнополочный")
        return (f"{family} {height:.1f}×{width:.1f}×{wall:.1f} мм по сечению STEP, "
                f"A≈{area:.0f} мм², L={length:.0f}")
    family = {"Двутавр": "Двутавр", "Швеллер": "Швеллер"}.get(kind, kind)
    return (f"{family} {height:.1f}×{width:.1f} мм по сечению STEP, "
            f"без присвоения номера сортамента, A≈{area:.0f} мм², L={length:.0f}")


def _detect_shape_type(dx: float, dy: float, dz: float, faces: Dict[str, Any],
                       volume_mm3: float, section: Optional[Dict[str, Any]] = None,
                       oriented_dims: Optional[List[float]] = None) -> Tuple[str, str, float]:
    """
    Определяет тип заготовки по геометрии.

    Порядок проверок важен:
      1) тело вращения (труба/круг) — по коаксиальным цилиндрам вдоль оси длины
      2) профиль (низкая заполненность + скругления вдоль оси)
      3) лист (плоская, заполненность высокая)
      4) квадрат (два поперечных габарита равны, заполненность высокая)

    Возвращает (тип, подсказка_размера, объём_заготовки_мм3).

    Объём заготовки считается ПО ТИПУ проката, а не по габаритному ящику:
    для листа заготовка = габарит, для трубы = кольцо, для профиля = сечение×длина.
    """
    dims = [dx, dy, dz]
    ax = _axis_index(dx, dy, dz)          # ось длины
    L = dims[ax]
    cross = [d for i, d in enumerate(dims) if i != ax]   # два поперечных габарита
    c1, c2 = max(cross), min(cross)

    bbox_vol = dx * dy * dz
    fill = volume_mm3 / bbox_vol if bbox_vol > 0 else 0.0

    cyls = faces.get("cylinders", [])
    # цилиндры, идущие ВДОЛЬ длины (скругления профиля / тело вращения)
    axial = [c for c in cyls if _is_along(c["axis"], ax)]
    axial_r = sorted({c["r"] for c in axial}, reverse=True)

    cross_equal = (c1 > 0) and (abs(c1 - c2) / c1 < 0.02)

    # ── 1) Тело вращения: крупный осевой цилиндр ≈ поперечный габарит ──
    if axial_r and cross_equal:
        r_out = axial_r[0]
        if r_out * 2 >= c1 * 0.9:
            D = c1
            inner = [r for r in axial_r if r < r_out * 0.95]
            if inner:
                r_in = inner[0]
                wall = r_out - r_in
                ring_vol = math.pi * (r_out ** 2 - r_in ** 2) * L
                solid_vol = math.pi * r_out ** 2 * L
                # A hollow stock candidate must contain the finished part's
                # actual volume. The old 35% relative tolerance accepted an
                # undersized tube whose mass was below the finished M3D mass.
                if (ring_vol > 0 and ring_vol >= volume_mm3 * 0.98
                        and abs(ring_vol - volume_mm3) / ring_vol < 0.35):
                    return "Труба", f"Труба {D:.0f}x{wall:.0f}, L={L:.0f}", ring_vol
                # If the hollow-ring hypothesis cannot contain the STEP solid,
                # but the measured outer axial cylinder can, a solid round bar
                # is a physically feasible parent blank. Keep this generic and
                # geometry-based; the normal mass check still decides acceptance.
                if ring_vol > 0 and ring_vol < volume_mm3 * 0.98 and solid_vol >= volume_mm3 * 1.02:
                    logger.warn(
                        "STEP: трубная гипотеза отклонена по объёму: "
                        f"кольцевая заготовка D={D:.3f}, стенка={wall:.3f}, L={L:.3f} "
                        f"имеет V={ring_vol:.3f} мм3 при V детали={volume_mm3:.3f} мм3; "
                        f"сплошной осевой круг D={D:.3f}, L={L:.3f} имеет V={solid_vol:.3f} мм3"
                    )
                    hint = (
                        f"Круг {D:.0f}, L={L:.0f}; трубное сечение STEP отклонено: "
                        f"кольцевая заготовка D={D:.1f}×{wall:.1f} меньше объёма детали; "
                        "сплошной круг допустим по объёму"
                    )
                    return "Круг", hint, solid_vol
            # Сплошной круг: без осевой полости заполненность близка к π/4 ≈ 0.785.
            if fill > 0.55:
                return "Круг", f"Круг {D:.0f}, L={L:.0f}", math.pi * (D ** 2) / 4 * L

    # A stable cross-section across several interior stations is stronger
    # evidence than bbox fill ratio or rounded side faces alone.
    if section and section.get("shape_type") in {
            "Труба", "ТрубаПроф", "Двутавр", "Швеллер", "Уголок", "УголокНеравн"}:
        return section["shape_type"], _section_shape_hint(section, volume_mm3), volume_mm3

    # ── 2) Профиль: низкая заполненность + вытянутость + осевые скругления ──
    if fill < 0.45 and L > c1 * 1.5:
        area_cm2 = (volume_mm3 / L) / 100.0 if L else 0.0
        n_fillets = len(axial)
        if cross_equal and n_fillets >= 4:
            # Квадратная профильная труба: 4 наружных + 4 внутренних скругления.
            # Толщину стенки оцениваем из площади сечения: A ≈ 4·s·(a − s)
            s_est = None
            a = c1
            disc = a * a - (volume_mm3 / L) if L else -1
            if disc >= 0:
                s_est = (a - math.sqrt(disc)) / 2.0
            if s_est and s_est > 0:
                # округляем до стандартной стенки профтрубы
                std_walls = [1, 1.5, 2, 2.5, 3, 4, 5, 6, 7, 8, 10, 12]
                s_std = min(std_walls, key=lambda w: abs(w - s_est))
                hint = (f"Труба проф. {c1:.0f}x{c2:.0f}x{s_std:g}, L={L:.0f} "
                        f"(сечение {area_cm2:.2f} см², стенка ≈{s_est:.1f})")
            else:
                hint = f"Труба проф. {c1:.0f}x{c2:.0f}, L={L:.0f} (сечение {area_cm2:.2f} см²)"
            blank_v = (4 * s_std * (a - s_std) * L) if s_est else volume_mm3
            return "ТрубаПроф", hint, blank_v
        return "Профиль", (f"Сечение {c1:.0f}x{c2:.0f}, L={L:.0f}, "
                           f"площадь {area_cm2:.2f} см² — уточнить сортамент"), volume_mm3

    # ── 3) Лист: плоская деталь, заполненность приличная ──
    sd = sorted(oriented_dims or dims, reverse=True)
    Lmax, Wmid, Tmin = sd[0], sd[1], sd[2]
    # A plate must be thin compared with both in-plane dimensions. The former
    # single Lmax ratio mislabeled chunky blocks as sheet stock.
    if (Lmax > 0 and Tmin <= 200 and Tmin <= min(Lmax, Wmid) * 0.25
            and fill >= 0.4 and not cross_equal):
        return "Лист", f"Лист {Tmin:.0f}, {Lmax:.0f}х{Wmid:.0f}", Tmin * Wmid * Lmax

    # ── 4) Квадрат: два поперечных равны, почти полностью заполняет ──
    if cross_equal and fill > 0.85:
        return "Квадрат", f"Квадрат {c1:.0f}, L={L:.0f}", c1 * c1 * L

    # ── 5) Лист (запасной путь, если поперечные равны, но деталь плоская) ──
    if Lmax > 0 and Tmin <= min(Lmax, Wmid) * 0.25 and fill >= 0.4:
        return "Лист", f"Лист {Tmin:.0f}, {Lmax:.0f}х{Wmid:.0f}", Tmin * Wmid * Lmax

    return "?", f"{Lmax:.0f}х{Wmid:.0f}х{Tmin:.0f} (заполненность {fill*100:.0f}%)", bbox_vol


def read_step(path: str, density: Optional[float] = None) -> Optional[StepModel]:
    """
    Читает STEP-файл и возвращает StepModel со всей геометрией.
    density — плотность материала (кг/м³). Если не задана, используется
    условная плотность 7850 кг/м³; материал по геометрии не определяется.
    """
    density, density_is_assumed = _effective_density(density)
    if not path or not os.path.exists(path):
        logger.warn(f"STEP: файл не найден: {path}")
        return None

    try:
        from OCP.STEPControl import STEPControl_Reader
        from OCP.IFSelect import IFSelect_RetDone
        from OCP.BRepBndLib import BRepBndLib
        from OCP.Bnd import Bnd_Box
        from OCP.GProp import GProp_GProps
        from OCP.BRepGProp import BRepGProp
    except Exception as e:
        logger.error(f"STEP: OpenCASCADE (cadquery-ocp) не установлен: {e}")
        return None

    logger.info(f"STEP: читаю модель {os.path.basename(path)}")

    reader = STEPControl_Reader()
    if reader.ReadFile(path) != IFSelect_RetDone:
        logger.error(f"STEP: не удалось прочитать файл {path}")
        return None
    reader.TransferRoots()
    shape = reader.OneShape()

    # Габариты (оптимальный bbox + округление: OpenCASCADE добавляет
    # микроскопический зазор ~2e-7 мм, из-за него 10.0 превращается в 10.0000002
    # и толщина листа уезжает на следующий стандарт)
    bbox = Bnd_Box()
    try:
        BRepBndLib.AddOptimal_s(shape, bbox, True, False)
    except Exception:
        BRepBndLib.Add_s(shape, bbox)
    xmin, ymin, zmin, xmax, ymax, zmax = bbox.Get()
    dx = round(xmax - xmin, 3)
    dy = round(ymax - ymin, 3)
    dz = round(zmax - zmin, 3)

    # Объём и центр масс
    vprops = GProp_GProps()
    BRepGProp.VolumeProperties_s(shape, vprops)
    volume = vprops.Mass()
    com = vprops.CentreOfMass()

    # Площадь поверхности
    sprops = GProp_GProps()
    BRepGProp.SurfaceProperties_s(shape, sprops)
    area = sprops.Mass()

    faces = _analyze_faces(shape)
    section = _analyze_cross_sections(shape)
    oriented_dims = None
    try:
        from OCP.Bnd import Bnd_OBB
        obb = Bnd_OBB()
        BRepBndLib.AddOBB_s(shape, obb, False, True, True)
        oriented_dims = sorted([2 * float(obb.XHSize()), 2 * float(obb.YHSize()),
                                2 * float(obb.ZHSize())], reverse=True)
    except Exception:
        pass
    shape_type, size_hint, blank_vol = _detect_shape_type(
        dx, dy, dz, faces, volume, section=section, oriented_dims=oriented_dims
    )

    dims = oriented_dims or sorted([dx, dy, dz], reverse=True)
    bbox_vol = dx * dy * dz

    meta = extract_step_metadata(path)

    m = StepModel(
        file_path=path,
        drawing_no=meta.get("drawing_no", ""),
        part_name=meta.get("part_name", ""),
        dx=dx, dy=dy, dz=dz,
        length_mm=dims[0], width_mm=dims[1], thickness_mm=dims[2],
        volume_mm3=volume,
        bbox_volume_mm3=bbox_vol,
        mass_part_kg=round(volume / 1e9 * density, 3),
        mass_blank_kg=round(blank_vol / 1e9 * density, 3),
        blank_volume_mm3=blank_vol,
        center_of_mass=(com.X(), com.Y(), com.Z()),
        surface_area_mm2=area,
        n_planar=faces["n_plane"],
        n_cylindrical=faces["n_cyl"],
        n_other=faces["n_other"],
        shape_type=shape_type,
        stock_size_hint=size_hint,
        shape_confidence=(section.get("confidence", "низкая")
                          if section.get("shape_type") == shape_type else
                          ("средняя" if shape_type in {"Лист", "Круг", "Труба", "Квадрат"} else "низкая")),
        shape_evidence=(f"Поперечный STEP-срез: {section.get('count', 0)} из "
                        f"{section.get('stations', 5)} проверок" if section.get("shape_type") == shape_type
                        else "Габариты, объём и типы граней STEP"),
        section_width_mm=float(section.get("width", 0.0) or 0.0),
        section_height_mm=float(section.get("height", 0.0) or 0.0),
        section_area_mm2=(volume / float(section["length"]) if section.get("length") else 0.0),
        section_wall_mm=float(section.get("wall", 0.0) or 0.0),
        section_count=int(section.get("count", 0) or 0),
        material_mark=None,     # STEP от КОМПАС не несёт материал
        density_used=density,
        density_is_assumed=density_is_assumed,
    )

    prot = [
        "Протокол чтения 3D-модели (STEP)",
        f"- Файл: {os.path.basename(path)}",
        f"- Обозначение: {m.drawing_no or '—'}",
        f"- Наименование: {m.part_name or '—'}",
        f"- Габариты X×Y×Z: {dx:.1f} × {dy:.1f} × {dz:.1f} мм",
        f"- Длина/ширина/толщина: {m.length_mm:.1f} / {m.width_mm:.1f} / {m.thickness_mm:.1f} мм",
        f"- Объём детали: {volume/1000:.2f} см³",
        f"- Габаритный объём (коробка): {bbox_vol/1000:.2f} см³",
        f"- Объём заготовки ({shape_type}): {blank_vol/1000:.2f} см³",
        f"- Плотность: {density} кг/м³" + (" (условная, материал не определён)" if density_is_assumed else ""),
        f"- Масса заготовки (габарит): {m.mass_blank_kg:.3f} кг",
        f"- Масса чистовая (деталь): {m.mass_part_kg:.3f} кг",
        f"- Грани: плоских {m.n_planar}, цилиндрических {m.n_cylindrical}, прочих {m.n_other}",
        f"- Определённый тип заготовки: {shape_type}",
        f"- Уверенность геометрической классификации: {m.shape_confidence}",
        f"- Основание классификации: {m.shape_evidence}",
        f"- Подсказка размера: {size_hint}",
        "- Материал: в STEP отсутствует (берётся из чертежа/спецификации/ввода)",
    ]
    m.protocol = "\n".join(prot)

    logger.info(f"STEP: {m.part_name} → {shape_type}, {size_hint}, "
                f"масса заг. {m.mass_blank_kg} кг")
    return m


def density_for_material(material_mark: str) -> float:
    """Подбирает плотность по марке материала (грубо, по префиксу)."""
    s = (material_mark or "").upper().replace(" ", "")
    if not s:
        return DEFAULT_DENSITY
    # алюминиевые сплавы
    if s.startswith(("АД", "АМГ", "АМЦ", "АВ", "Д16", "В95")):
        return DENSITY["алюминий"]
    # нержавеющие
    if re.match(r"^\d{2}Х\d{2}", s) or "Х18Н" in s or "Х17Н" in s:
        return DENSITY["нержавейка"]
    # латунь / медь
    if s.startswith("Л") and len(s) <= 4:
        return DENSITY["латунь"]
    if s.startswith("М") and len(s) <= 3:
        return DENSITY["медь"]
    # чугун
    if s.startswith(("СЧ", "ВЧ", "КЧ")):
        return DENSITY["чугун"]
    return DENSITY["сталь"]
