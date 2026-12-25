def test_axial_hollow_geometry_falls_back_to_solid_round_only_when_tube_volume_is_too_small():
    # The STEP has an outer axial cylinder and a bore. Its annular volume is
    # smaller than the measured part, so a tube blank cannot make this solid.
    # A solid round blank fits the measured volume and remains subject to mass checks.
    volume_mm3 = 518_990.728
    faces = {"cylinders": [
        {"r": 29.0, "axis": (1.0, 0.0, 0.0)},
        {"r": 20.0, "axis": (1.0, 0.0, 0.0)},
    ]}
    shape, hint, blank_volume = step_reader._detect_shape_type(
        295.0, 58.0, 58.0, faces, volume_mm3,
        oriented_dims=[295.0, 58.0, 58.0],
    )
    assert shape == "Круг"
    assert "трубное сечение STEP отклонено" in hint
    assert blank_volume > volume_mm3


def test_rejected_round_candidate_keeps_dims_and_logs_mass_inputs(monkeypatch, tmp_path):
    from pathlib import Path
    from ui.screens import batch_tool as bt
    from integrations.kompas import client
    from core import step_reader

    class FakeWorker:
        def body(self, _source):
            return {"dims": [295.0, 36.0, 36.0]}

        def step(self, _source, destination):
            Path(destination).write_bytes(b"step")
            return {"ok": True}

        def close(self):
            pass

    monkeypatch.setattr(client, "KompasWorker", FakeWorker)
    density = 7850.0
    clean_mass = 4.062
    monkeypatch.setattr(step_reader, "read_step", lambda *_a, **_kw: SimpleNamespace(
        shape_type="Круг", dx=36.0, dy=295.0, dz=36.0,
        length_mm=295.0, width_mm=36.0, thickness_mm=36.0,
        volume_mm3=clean_mass * 1e9 / density, blank_volume_mm3=0,
        mass_part_kg=clean_mass, stock_size_hint="Круг 36, L=295",
        shape_confidence="высокая", shape_evidence="STEP цилиндр",
    ))
    result = bt._blank_result(str(tmp_path / "pinole.m3d"))
    info = SimpleNamespace(density=density, material="Сталь 45 ГОСТ 1050-2013",
                           mass_kg=clean_mass, part_name="Пиноль")

    assert bt._m3d_step_recommendation(
        str(tmp_path / "pinole.m3d"), info, result
    ) is False
    assert result["dimensions_mm"] == "295×36×36"
    assert result["stock_size"] == ""
    assert "D=36 mm" in result["error"]
    assert "L=300 mm" in result["error"]
    assert "rho=7850 kg/m3" in result["error"]
    assert "formula mass=2.397" in result["error"]


def test_pinole_round_uses_kompas_body_cross_section(monkeypatch, tmp_path):
    from pathlib import Path
    from ui.screens import batch_tool as bt
    from integrations.kompas import client
    from core import step_reader

    class FakeWorker:
        def body(self, _source):
            return {"dims": [295.0, 58.0, 58.0]}

        def step(self, _source, destination):
            Path(destination).write_bytes(b"step")
            return {"ok": True}

        def close(self):
            pass

    monkeypatch.setattr(client, "KompasWorker", FakeWorker)
    density = 7850.0
    clean_mass = 4.062
    monkeypatch.setattr(step_reader, "read_step", lambda *_a, **_kw: SimpleNamespace(
        shape_type="Круг", dx=36.0, dy=295.0, dz=36.0,
        length_mm=295.0, width_mm=36.0, thickness_mm=36.0,
        volume_mm3=clean_mass * 1e9 / density, blank_volume_mm3=0,
        mass_part_kg=clean_mass, stock_size_hint="Круг 36, L=295",
        shape_confidence="высокая", shape_evidence="STEP цилиндр",
    ))
    result = bt._blank_result(str(tmp_path / "pinole.m3d"))
    info = SimpleNamespace(density=density, material="Сталь 45 ГОСТ 1050-2013",
                           mass_kg=clean_mass, part_name="Пиноль")

    assert bt._m3d_step_recommendation(
        str(tmp_path / "pinole.m3d"), info, result
    ) is True
    assert "Круг 60" in result["new_sortament"]
    assert result["stock_size"] == "Круг 60, L=300"
    assert result["dimensions_mm"] == "295×58×58"
    blank_mass = float(result["stock_mass_kg"].replace(",", "."))
    assert blank_mass >= clean_mass
    expected_mass = 3.141592653589793 * (0.060 ** 2) / 4 * 0.300 * density
    assert abs(blank_mass - expected_mass) < 0.02

    result.update(drawing_no="918079.02.00.001", part_name="Пиноль")
    from core.client_format import export_client_xlsx
    from openpyxl import load_workbook
    target = tmp_path / "pinole.xlsx"
    export_client_xlsx([result], str(target))
    book = load_workbook(target, data_only=True)
    assert book["Анализ M3D"].cell(2, 5).value == "295×58×58"
    assert book["Анализ M3D"].cell(2, 9).value == "Круг 60, L=300"





from types import SimpleNamespace

import pytest

from core import step_reader


def test_pinole_round_uses_middle_axis_and_correct_blank_mass():
    from core.engine import compute_blank_from_step_model

    density = 7850.0
    clean_mass = 4.062
    model = SimpleNamespace(
        shape_type="Круг",
        dx=36.0, dy=295.0, dz=58.0,
        length_mm=295.0, width_mm=58.0, thickness_mm=36.0,
        volume_mm3=clean_mass * 1e9 / density,
    )
    result = compute_blank_from_step_model(
        model, "Сталь 45", "ГОСТ 1050-2013", density, 5.0, "test STEP"
    )

    assert result["ok"] is True
    assert "Круг 60" in result["stock_desc"]
    assert "L=300" in result["size_str"]
    assert result["mass_blank_kg"] >= clean_mass
    assert abs(result["mass_blank_kg"] - 6.66) < 0.02

def test_step_reader_marks_default_density_conditional():
    # Без плотности используется явно условная плотность стали.
    assert step_reader._effective_density(None) == (7850.0, True)
    assert step_reader._effective_density(2700) == (2700.0, False)


def test_step_geometry_classifier_handles_basic_shapes_and_keeps_profiles_generic():
    circle = {"cylinders": [{"r": 25.0, "axis": (0.0, 0.0, 1.0)}]}
    kind, _, _ = step_reader._detect_shape_type(50, 50, 100, circle, 196350)
    assert kind == "Круг"

    tube = {"cylinders": [
        {"r": 25.0, "axis": (0.0, 0.0, 1.0)},
        {"r": 20.0, "axis": (0.0, 0.0, 1.0)},
    ]}
    kind, _, _ = step_reader._detect_shape_type(50, 50, 100, tube, 70686)
    assert kind == "Труба"

    kind, _, _ = step_reader._detect_shape_type(200, 100, 5, {"cylinders": []}, 100000)
    assert kind == "Лист"
    kind, _, _ = step_reader._detect_shape_type(20, 20, 100, {"cylinders": []}, 40000)
    assert kind == "Квадрат"

    # Открытые профили без анализа их поперечного контура не называют
    # двутавром/швеллером/уголком по одним габаритам.
    kind, _, _ = step_reader._detect_shape_type(100, 50, 1000, {"cylinders": []}, 1_000_000)
    assert kind == "Профиль"


def test_thick_block_is_not_mislabeled_as_sheet():
    # Старое правило смотрело только на отношение толщины к самой длинной
    # стороне и ошибочно называло такие габариты листом.
    kind, _, _ = step_reader._detect_shape_type(
        300, 140, 80, {"cylinders": []}, 300 * 140 * 80
    )
    assert kind != "Лист"


def test_step_cross_section_classifier_recognizes_structural_profiles(tmp_path):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.GProp import GProp_GProps
    from OCP.BRepGProp import BRepGProp
    from OCP.gp import gp_Pnt
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from OCP.IFSelect import IFSelect_RetDone

    def box(x, y, z, dx, dy, dz):
        return BRepPrimAPI_MakeBox(gp_Pnt(x, y, z), dx, dy, dz).Shape()

    def fuse(*shapes):
        shape = shapes[0]
        for other in shapes[1:]:
            operation = BRepAlgoAPI_Fuse(shape, other)
            operation.Build()
            shape = operation.Shape()
        return shape

    samples = {
        "Двутавр": fuse(
            box(0, 0, 0, 100, 10, 500), box(0, 90, 0, 100, 10, 500),
            box(45, 10, 0, 10, 80, 500),
        ),
        "Швеллер": fuse(
            box(0, 0, 0, 10, 100, 500), box(10, 0, 0, 40, 10, 500),
            box(10, 90, 0, 40, 10, 500),
        ),
        "УголокНеравн": fuse(box(0, 0, 0, 10, 80, 500), box(0, 0, 0, 50, 10, 500)),
        "Уголок": fuse(box(0, 0, 0, 10, 50, 500), box(0, 0, 0, 50, 10, 500)),
        "ТрубаПроф": BRepAlgoAPI_Cut(
            box(0, 0, 0, 60, 40, 500), box(5, 5, -1, 50, 30, 502)
        ).Shape(),
    }
    for expected, shape in samples.items():
        section = step_reader._analyze_cross_sections(shape)
        assert section["shape_type"] == expected
        assert section["count"] >= 3
        assert section["confidence"] in {"средняя", "высокая"}

        volume_props = GProp_GProps()
        BRepGProp.VolumeProperties_s(shape, volume_props)
        dx, dy, dz = section["width"], section["height"], section["length"]
        kind, hint, blank_volume = step_reader._detect_shape_type(
            dx, dy, dz, {"cylinders": []}, volume_props.Mass(), section=section,
            oriented_dims=sorted((dx, dy, dz), reverse=True),
        )
        assert kind == expected
        assert "STEP" in hint
        assert blank_volume > 0

    # End-to-end STEP write/read proves the new classifier is wired into the
    # normal reader and returns the section measurements used by the UI.
    writer = STEPControl_Writer()
    writer.Transfer(samples["Двутавр"], STEPControl_AsIs)
    step_path = tmp_path / "synthetic_beam.step"
    assert writer.Write(str(step_path)) == IFSelect_RetDone
    model = step_reader.read_step(str(step_path), density=7850)
    assert model.shape_type == "Двутавр"
    assert model.section_count >= 3
    assert model.shape_confidence == "высокая"
    assert model.section_area_mm2 > 0
    assert "без присвоения номера сортамента" in model.stock_size_hint


def test_missing_material_reaches_step_recommendation(monkeypatch, tmp_path):
    from ui.screens import batch_tool as bt
    from core import m3d_reader, m3d_stock

    info = SimpleNamespace(
        drawing_no="A.1", part_name="Пластина", material="", mass_kg=1.0,
        density=None, protocol="M3D properties",
    )
    monkeypatch.setattr(m3d_reader, "read_m3d", lambda _path: info)
    monkeypatch.setattr(m3d_stock, "read_stock", lambda *a: None)
    monkeypatch.setattr(bt.drawing_db, "lookup_by_drawing_no_readonly", lambda _no: None)
    called = []

    def recommend(path, actual_info, result, body=None):
        called.append((path, actual_info))
        result.update(status="⚠ проверить", source="M3D+STEP", requires_confirmation=True)
        return True

    monkeypatch.setattr(bt, "_m3d_step_recommendation", recommend)
    result = bt.process_one_m3d(str(tmp_path / "part.m3d"))
    assert called and result["source"] == "M3D+STEP"
    assert result["requires_confirmation"] is True


def test_missing_sortament_with_material_reaches_step_recommendation(monkeypatch, tmp_path):
    from ui.screens import batch_tool as bt
    from core import m3d_reader, m3d_stock

    info = SimpleNamespace(
        drawing_no="A.2", part_name="Кронштейн", material="Ст3 ГОСТ 380-2005",
        mass_kg=1.0, density=7850, protocol="M3D properties",
    )
    monkeypatch.setattr(m3d_reader, "read_m3d", lambda _path: info)
    monkeypatch.setattr(bt.drawing_db, "lookup_by_drawing_no_readonly", lambda _no: None)
    monkeypatch.setattr(m3d_stock, "read_stock", lambda *a: None)
    called = []

    def recommend(path, actual_info, result, body=None):
        called.append(path)
        result.update(status="⚠ проверить", source="M3D+STEP", requires_confirmation=True)
        return True

    monkeypatch.setattr(bt, "_m3d_step_recommendation", recommend)
    result = bt.process_one_m3d(str(tmp_path / "part.m3d"))
    assert called and result["source"] == "M3D+STEP"


def test_unavailable_step_still_fills_result_row():
    from ui.screens import batch_tool as bt

    result = bt._blank_result("missing.m3d")
    info = SimpleNamespace(material="", mass_kg=0.8)
    bt._m3d_unavailable_fallback(result, info, "КОМПАС доступен только на Windows")

    assert result["new_sortament"] == ""
    assert result["stock_size"] == ""
    assert result["stock_mass_kg"] == ""
    assert result["requires_confirmation"] is True
    assert result["confidence"] == "низкая"
    assert "КОМПАС" in result["error"]


def test_unknown_step_profile_is_not_reported_as_rectangular_stock(monkeypatch):
    from pathlib import Path
    from ui.screens import batch_tool as bt
    from core import step_reader
    from integrations.kompas import client

    class FakeWorker:
        def step(self, _source, destination):
            Path(destination).write_bytes(b"step")
            return {"ok": True}

        def close(self):
            pass

    monkeypatch.setattr(client, "KompasWorker", FakeWorker)
    monkeypatch.setattr(step_reader, "read_step", lambda *_a, **_kw: SimpleNamespace(
        shape_type="Профиль", dx=100.0, dy=50.0, dz=500.0,
        length_mm=500.0, width_mm=100.0, thickness_mm=50.0,
        volume_mm3=1_000_000.0, mass_part_kg=0.1
    ))
    result = bt._blank_result("profile.m3d")
    info = SimpleNamespace(density=None, material="", mass_kg=None)

    assert bt._m3d_step_recommendation("profile.m3d", info, result) is False
    assert not result.get("stock_size")
    assert "не распознан" in result["error"].lower()
    assert not result.get("stock_mass_kg")
    assert result["conditional_density"] is True
    assert result["requires_confirmation"] is True


def test_classified_profile_reaches_m3d_table_with_gost_and_confirmation(monkeypatch, tmp_path):
    from pathlib import Path
    from ui.screens import batch_tool as bt
    from core import step_reader
    from integrations.kompas import client

    class FakeWorker:
        def step(self, _source, destination):
            Path(destination).write_bytes(b"step")
            return {"ok": True}

        def close(self):
            pass

    monkeypatch.setattr(client, "KompasWorker", FakeWorker)
    monkeypatch.setattr(step_reader, "read_step", lambda *_a, **_kw: SimpleNamespace(
        shape_type="Двутавр", dx=100.0, dy=100.0, dz=500.0,
        length_mm=500.0, width_mm=100.0, thickness_mm=100.0,
        volume_mm3=100_000.0, blank_volume_mm3=100_000.0,
        stock_size_hint="Двутавр 100×100 мм по сечению STEP, без номера, A≈200 мм², L=500",
        shape_confidence="высокая", shape_evidence="Поперечный STEP-срез: 5 из 5 проверок",
    ))
    result = bt._blank_result("beam.m3d")
    info = SimpleNamespace(density=7850, material="Ст3", mass_kg=None)

    assert bt._m3d_step_recommendation("beam.m3d", info, result) is True
    assert "Двутавр" in result["new_sortament"]
    assert result["standard_gost"] == "ГОСТ35087-2024"
    assert result["confidence"] == "средняя"  # nominal size still needs a catalog match
    assert result["requires_confirmation"] is True
    assert "номер гост-сортамента" in result["error"].lower()


def test_exact_drawing_match_precedes_step(monkeypatch, tmp_path):
    from ui.screens import batch_tool as bt
    from core import m3d_reader

    info = SimpleNamespace(
        drawing_no="EXACT.1", part_name="Втулка", material="", mass_kg=1.0,
        density=None, protocol="M3D properties",
    )
    monkeypatch.setattr(m3d_reader, "read_m3d", lambda _path: info)
    monkeypatch.setattr(bt.drawing_db, "lookup_by_drawing_no_readonly", lambda no: {
        "drawing_no": no, "result_line": "Круг 20 ГОСТ 2590-2006;\nL=100;\nМасса заготовки, кг: 0,25"
    })
    monkeypatch.setattr(bt, "_m3d_step_recommendation", lambda *_: (_ for _ in ()).throw(AssertionError("STEP should not run")))
    result = bt.process_one_m3d(str(tmp_path / "part.m3d"))
    assert result["source"] == "M3D+база"
    assert result["stock_size"] == "L=100"
    assert result["confidence"] == "высокая"
    assert result["requires_confirmation"] is False
    assert result["standard_gost"] == "ГОСТ 2590-2006"


def test_m3d_excel_has_detailed_recommendation_sheet(tmp_path):
    from openpyxl import load_workbook
    from core.client_format import export_client_xlsx

    target = tmp_path / "m3d.xlsx"
    export_client_xlsx([{
        "file": "part.m3d", "drawing_no": "1.2", "part_name": "Пластина",
        "status": "⚠ проверить", "source": "M3D+STEP", "new_sortament": "Лист 5 ГОСТ 19903-2015",
        "stock_size": "100x200", "stock_mass_kg": "0,9", "clean_mass_kg": "0,7",
        "dimensions_mm": "200×100×5", "recommendation_type": "Лист",
        "standard_gost": "ГОСТ 19903-2015", "allowance_mm": 5,
        "recommendation_source": "OpenCASCADE", "confidence": "средняя",
        "requires_confirmation": True, "conditional_density": True,
        "error": "Плотность условная",
    }], str(target))

    book = load_workbook(target, data_only=True)
    sheet = book["Анализ M3D"]
    assert sheet.max_column == 17
    assert sheet.cell(2, 5).value == "200×100×5"
    assert sheet.cell(2, 15).value == "Да"
    assert sheet.cell(2, 16).value == "Да"


def test_readonly_exact_lookup_does_not_change_base(monkeypatch, tmp_path):
    import json
    from core import drawing_db

    path = tmp_path / "drawing_db.json"
    original = json.dumps([{"drawing_no": "AB.1", "result_line": "stock"}], ensure_ascii=False)
    path.write_text(original, encoding="utf-8")
    monkeypatch.setattr(drawing_db, "DB_PATH", str(path))
    assert drawing_db.lookup_by_drawing_no_readonly(" ab.1 ")["result_line"] == "stock"
    assert path.read_text(encoding="utf-8") == original


def test_step_export_command_is_part_of_worker_protocol():
    from integrations.kompas import worker

    # Serve-level protocol routes the new operation; COM itself is validated
    # separately on Windows with an installed KOMPAS-3D.
    import io
    import json

    seen = []
    inp = io.StringIO('{"id":1,"cmd":"step"}\n{"id":2,"cmd":"quit"}\n')
    out = io.StringIO()
    worker.serve(inp, out, {
        "step": lambda req: seen.append(req["cmd"]) or {"ok": True},
        "quit": lambda _req: {},
    })
    assert seen == ["step"]
    assert json.loads(out.getvalue().splitlines()[0])["ok"] is True


def test_kompas_stock_hint_argument_is_accepted_and_forwarded(monkeypatch, tmp_path):
    from ui.screens import batch_tool as bt

    received = []
    monkeypatch.setattr(bt, "_process_m3d_rows", lambda path, ai, body, bodies, stock_hint=None: (
        received.append(body) or []))
    assert bt.process_files(str(tmp_path / "part.m3d"), stock_hint=(100, 50, 25)) == []
    assert received == [(100.0, 50.0, 25.0)]
    assert bt._body_dims_from_hint("100×50×25 мм") == (100.0, 50.0, 25.0)
    assert bt._body_dims_from_hint("Профиль 60x60x5 ГОСТ 30245-2003") is None
