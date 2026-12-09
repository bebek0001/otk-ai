"""Извлечение доступных фактов и видов из M3D/STEP без изменения исходника."""

from __future__ import annotations

import io
import os
import tempfile
from typing import Any

from core import logger


def _png(image) -> bytes:
    out = io.BytesIO()
    image.save(out, format="PNG", optimize=True)
    return out.getvalue()


def _mesh_views(path: str) -> list[tuple[str, bytes]]:
    """Строит изометрический и три ортогональных вида из STEP-триангуляции."""
    try:
        from PIL import Image, ImageDraw
        from core.step_mesh import tessellate_step
        mesh = tessellate_step(path, linear_deflection=0.8, angular_deflection=0.6)
        if not mesh:
            return []
        data = mesh.vertex_data
        triangles = []
        for i in range(0, len(data), 18):
            if i + 17 >= len(data):
                break
            pts = [(data[i+j], data[i+j+1], data[i+j+2]) for j in (0, 6, 12)]
            triangles.append(pts)
        if not triangles:
            return []
        center = tuple((mesh.bbox_min[i] + mesh.bbox_max[i]) / 2 for i in range(3))
        projectors = [
            ("Вид спереди", lambda p: (p[0], p[2], p[1])),
            ("Вид сбоку", lambda p: (p[1], p[2], p[0])),
            ("Вид сверху", lambda p: (p[0], p[1], p[2])),
            ("Изометрия", lambda p: ((p[0]-p[1])*0.707, (p[0]+p[1])*0.408-p[2]*0.816,
                                      (p[0]+p[1])*0.577+p[2]*0.577)),
        ]
        result = []
        for label, fn in projectors:
            projected = []
            bounds = []
            for tri in triangles:
                transformed = [fn(tuple(p[j] - center[j] for j in range(3))) for p in tri]
                projected.append(transformed)
                bounds.extend((p[0], p[1]) for p in transformed)
            minx, maxx = min(p[0] for p in bounds), max(p[0] for p in bounds)
            miny, maxy = min(p[1] for p in bounds), max(p[1] for p in bounds)
            width, height = max(maxx-minx, 1e-6), max(maxy-miny, 1e-6)
            scale = min(420 / width, 300 / height)
            image = Image.new("RGB", (480, 360), "white")
            draw = ImageDraw.Draw(image)
            draw.text((14, 12), label, fill="#20252c")
            painted = []
            for tri in projected:
                pts = [(round(240+(p[0]-(minx+maxx)/2)*scale),
                        round(190-(p[1]-(miny+maxy)/2)*scale)) for p in tri]
                depth = sum(p[2] for p in tri) / 3
                painted.append((depth, pts))
            for _, pts in sorted(painted, key=lambda x: x[0]):
                draw.polygon(pts, fill="#b9c7d7", outline="#25364a")
            result.append((label, _png(image)))
        return result
    except Exception as e:  # noqa: BLE001
        logger.warn(f"Мультимодальный анализ: виды STEP не построены: {e}")
        return []


def _m3d_info(path: str) -> dict:
    from core.m3d_reader import read_m3d
    info = read_m3d(path)
    if info is None:
        raise ValueError("Не удалось прочитать свойства M3D")
    return {
        "drawing_number": info.drawing_no or None,
        "part_name": info.part_name or None,
        "material_mark": info.material_mark or None,
        "material_standard": info.material_gost or None,
        "material_text": info.material or None,
        "density_kg_m3": info.density,
        "mass_kg": info.mass_kg,
        "property_source": "Свойства M3D",
    }


def analyze_input(path: str, geometry: bool = True, visual: bool = True, worker=None) -> dict:
    """Вытаскивает свойства, bbox/массу из STEP, габарит COM и доступные виды."""
    ext = os.path.splitext(path)[1].lower()
    result: dict[str, Any] = {
        "file_name": os.path.basename(path), "file_path": os.path.abspath(path),
        "file_type": ext.lstrip("."), "drawing_number": None, "part_name": None,
        "material_mark": None, "material_standard": None, "density_kg_m3": None,
        "mass_kg": None, "geometry": {}, "images": [], "image_labels": [], "warnings": [],
    }
    if ext in (".m3d", ".a3d"):
        result.update(_m3d_info(path))
        if geometry:
            try:
                from core.m3d_stock import strong_boxes
                boxes = strong_boxes(path)
                if boxes:
                    result["geometry"]["m3d_body_boxes_mm"] = [
                        {"dimensions": list(dims), "support": weight} for dims, weight in boxes[:12]
                    ]
            except Exception as e:  # noqa: BLE001
                result["warnings"].append(f"Параметрические габариты M3D недоступны: {e}")
        if visual:
            try:
                from core.m3d_preview import read_preview
                preview = read_preview(path, max_side=900)
                if preview is not None:
                    result["images"].append(_png(preview))
                    result["image_labels"].append("Миниатюра из M3D")
            except Exception as e:  # noqa: BLE001
                result["warnings"].append(f"Миниатюра M3D недоступна: {e}")
        if geometry and worker is not None:
            try:
                body = worker.body(path)
                if body.get("dims"):
                    result["geometry"]["kompas_bbox_mm"] = body["dims"]
                    result["geometry"]["kompas_bbox_exact"] = bool(body.get("exact"))
                if body.get("error"):
                    result["warnings"].append("КОМПАС: " + body["error"])
            except Exception as e:  # noqa: BLE001
                result["warnings"].append(f"COM-габарит не получен: {e}")
        if geometry and worker is not None:
            try:
                with tempfile.TemporaryDirectory(prefix="otk_ai_views_") as td:
                    step_path = os.path.join(td, "model.step")
                    exported = worker.step(path, step_path)
                    if exported.get("ok") and os.path.isfile(step_path):
                        try:
                            result.update(_step_facts(step_path))
                        except Exception as e:  # noqa: BLE001
                            result["warnings"].append(f"Точные параметры STEP недоступны: {e}")
                        if visual:
                            views = _mesh_views(step_path)
                            result["images"] = [b for _, b in views]
                            result["image_labels"] = [n for n, _ in views]
                    else:
                        result["warnings"].append("Фоновый КОМПАС не смог экспортировать M3D в STEP")
            except Exception as e:  # noqa: BLE001
                result["warnings"].append(f"STEP для M3D недоступен: {e}")
    elif ext in (".step", ".stp"):
        if geometry:
            try:
                result.update(_step_facts(path))
            except Exception as e:  # noqa: BLE001
                result["warnings"].append(f"OpenCASCADE не прочитал геометрию: {e}")
        if visual:
            views = _mesh_views(path)
            result["images"] = [b for _, b in views]
            result["image_labels"] = [n for n, _ in views]
            if not views:
                result["warnings"].append("Изображения STEP не получены; передаются доступные геометрические параметры")
    else:
        raise ValueError("Поддерживаются только .m3d, .a3d, .stp и .step")
    if visual and not result["images"]:
        result["warnings"].append("Визуальное представление недоступно; пакетная обработка продолжена по числовым данным")
    if not geometry:
        result["warnings"].append("Геометрический анализ отключён настройкой партии")
    return result


def _step_facts(path: str) -> dict:
    from core.step_reader import read_step
    model = read_step(path)
    if model is None:
        return {"warnings": ["OpenCASCADE не прочитал STEP"]}
    return {
        "drawing_number": model.drawing_no or None,
        "part_name": model.part_name or None,
        "geometry": {
            "bbox_xyz_mm": [model.dx, model.dy, model.dz],
            "sorted_dimensions_mm": [model.length_mm, model.width_mm, model.thickness_mm],
            "volume_mm3": model.volume_mm3,
            "surface_area_mm2": model.surface_area_mm2,
            "shape_hint": model.shape_type,
            "shape_description": model.stock_size_hint,
            "face_counts": {"plane": model.n_planar, "cylinder": model.n_cylindrical, "other": model.n_other},
        },
        "warnings": [],
    }
