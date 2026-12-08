from core.step_reader import _detect_shape_type


def _faces(cylinders=()):
    return {"cylinders": list(cylinders), "n_plane": 6, "n_cyl": len(cylinders), "n_other": 0}


def test_step_classifier_distinguishes_supported_stock_shapes_from_topology():
    tube_faces = [
        {"axis": (0, 0, 1), "r": 30.0},
        {"axis": (0, 0, 1), "r": 27.0},
    ]
    shape, hint, _ = _detect_shape_type(60, 60, 500, _faces(tube_faces), 3.14159 * (30**2 - 27**2) * 500)
    assert shape == "Труба"
    assert "Труба 60x3" in hint

    square_tube_faces = [{"axis": (0, 0, 1), "r": r} for r in (3, 3, 3, 3, 30, 30, 30, 30)]
    square_tube_volume = (4 * 3 * (60 - 3) * 500)
    shape, hint, _ = _detect_shape_type(60, 60, 500, _faces(square_tube_faces), square_tube_volume)
    assert shape == "ТрубаПроф"
    assert "Труба проф." in hint

    shape, hint, _ = _detect_shape_type(60, 60, 500, _faces(), 60 * 60 * 500 * 0.99)
    assert shape == "Квадрат"
    assert "Квадрат 60" in hint

    shape, hint, _ = _detect_shape_type(1200, 500, 4, _faces(), 1200 * 500 * 4 * 0.9)
    assert shape == "Лист"
    assert "Лист 4" in hint
