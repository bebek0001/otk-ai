from types import SimpleNamespace

from core.m3d_recommendation import (
    exact_etalon_recommendation,
    explicit_material_mark,
    has_explicit_material,
)


def _info(**changes):
    values = {
        "drawing_no": "123.45.67.890",
        "material": "",
        "material_mark": "",
    }
    values.update(changes)
    return SimpleNamespace(**values)


def _etalon(**changes):
    values = {
        "drawing_no": "123.45.67.890",
        "result_line": "Круг 40 ГОСТ2590-2006;\nL=120;\nМасса заготовки, кг: 1,20",
        "material_mark": "Сталь45",
        "material_gost": "ГОСТ1050-2013",
    }
    values.update(changes)
    return values


def test_exact_drawing_match_returns_reviewable_stock_and_material():
    got = exact_etalon_recommendation(_info(), _etalon())
    assert got["available"] is True
    assert got["confidence"] == "высокая"
    assert got["stock"] == "Круг 40 ГОСТ2590-2006"
    assert got["stock_size"] == "L=120"
    assert got["material"] == "Сталь45 ГОСТ1050-2013"
    assert "подтвердите у технолога" in got["reason"]


def test_no_exact_identity_does_not_propose_material_from_geometry():
    got = exact_etalon_recommendation(_info(), _etalon(drawing_no="other"))
    assert got["available"] is False
    assert got["material"] == ""
    assert "габаритная коробка" in got["reason"]


def test_etalon_without_material_does_not_claim_to_recommend_one():
    etalon = _etalon(material_mark="", material_gost="")
    got = exact_etalon_recommendation(_info(), etalon)
    assert got["available"] is True
    assert got["stock"]
    assert got["material"] == ""
    assert "сортамент" in got["reason"]
    assert "материал" not in got["reason"]


def test_conflicting_model_sortament_stops_database_recommendation():
    info = _info(material="Лист 10 ГОСТ19903-2015", material_mark="Сталь45")
    got = exact_etalon_recommendation(info, _etalon())
    assert got["available"] is False
    assert "расходится с сортаментом" in got["reason"]


def test_stock_label_is_not_mistaken_for_material_when_model_has_both():
    info = _info(material="Круг 40 ГОСТ2590-2006;Ст3пс ГОСТ14637-89",
                 material_mark="Круг 40")
    got = exact_etalon_recommendation(info, _etalon(material_mark="Ст3пс"))
    assert got["available"] is False
    assert "указаны в модели" in got["reason"]


def test_material_detection_does_not_mistake_stock_for_material():
    assert explicit_material_mark("Круг 40 ГОСТ2590-2006") == ""
    assert not has_explicit_material("Лист 4 ГОСТ19903-2015")
    assert has_explicit_material("Лист 4 ГОСТ19903-2015;Ст3пс ГОСТ14637-89")
    assert explicit_material_mark("Лист 4 ГОСТ19903-2015;Ст3пс ГОСТ14637-89").startswith("Ст3")


def test_recommendation_is_exported_as_a_proposal_with_explanation():
    from core.client_format import rows_for_client

    row = {
        "drawing_no": "1.2.3", "part_name": "Деталь",
        "status": "⚠ рекомендация: подтвердить", "source": "M3D+эталон (рекомендация)",
        "new_sortament": "Круг 40 ГОСТ2590-2006", "stock_size": "L=120",
        "stock_mass_kg": "1,2", "clean_mass_kg": "0,9",
        "error": "Высокая уверенность по точному эталону; требуется подтверждение.",
    }
    exported = rows_for_client([row])[0]
    assert exported[3] == "Круг 40 ГОСТ 2590-2006"
    assert exported[4] == "Круг 40, L=120"
    assert "требуется подтверждение" in exported[-1]
