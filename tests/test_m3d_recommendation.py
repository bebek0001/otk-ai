from types import SimpleNamespace

from core import step_reader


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

    def recommend(path, actual_info, result):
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

    def recommend(path, actual_info, result):
        called.append(path)
        result.update(status="⚠ проверить", source="M3D+STEP", requires_confirmation=True)
        return True

    monkeypatch.setattr(bt, "_m3d_step_recommendation", recommend)
    result = bt.process_one_m3d(str(tmp_path / "part.m3d"))
    assert called and result["source"] == "M3D+STEP"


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
