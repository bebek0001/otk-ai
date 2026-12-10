from types import SimpleNamespace

from core.m3d_recommendation import (
    exact_etalon_recommendation,
    explicit_material_mark,
    has_explicit_material,
    mark_stock_unresolved,
    recommendation_summary,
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


def test_kompas_tab_summary_separates_proposal_material_confidence_and_source():
    summary = recommendation_summary({
        "new_sortament": "Круг 40 ГОСТ2590-2006",
        "stock_size": "L=120",
        "recommended_material": "Сталь 45 ГОСТ1050-2013",
        "recommendation_confidence": "высокая",
        "recommendation_source": "Точный эталон по обозначению 123.45.67.890",
        "error": "Сверьте ревизию и подтвердите у технолога.",
    })
    assert summary.startswith("Предварительная рекомендация (требует подтверждения)")
    assert "сортамент: Круг 40" in summary
    assert "кандидат материала: Сталь 45" in summary
    assert "уверенность: высокая" in summary
    assert "источник: Точный эталон" in summary
    assert "Сверьте ревизию" in summary


def test_kompas_tab_does_not_render_empty_recommendation_as_a_fact():
    assert recommendation_summary({"new_sortament": "Круг 40"}) == ""


def test_unresolved_stock_keeps_material_out_of_blank_column_and_export():
    from core.client_format import rows_for_client

    row = {
        "drawing_no": "181126.99.01.101", "part_name": "Балка",
        "material": "Сталь С255 ГОСТ 27772-2015",
        "new_sortament": "Сталь С255 ГОСТ 27772-2015",
        "zagotovka_full": "Сталь С255 ГОСТ 27772-2015",
        "stock_size": "", "stock_mass_kg": "", "clean_mass_kg": "588,658",
    }
    mark_stock_unresolved(row)
    exported = rows_for_client([row])[0]
    assert row["material"] == "Сталь С255 ГОСТ 27772-2015"
    assert row["new_sortament"] == row["zagotovka_full"] == ""
    assert row["stock_size"] == row["stock_mass_kg"] == ""
    assert exported[3] == ""
    assert exported[4] == ""
    assert exported[5] == ""
    assert exported[6] == "588,658"
    assert "габаритной коробке" in row["error"]


def test_live_kompas_result_keeps_exact_etalon_as_unconfirmed_proposal():
    from integrations.kompas.adapter import KompasReadResult, _apply_etalon_recommendation

    result = KompasReadResult(ok=True, status="ОК", source="КОМПАС(live)+база")
    _apply_etalon_recommendation(result, "123.45.67.890", "", _etalon())
    assert result.status == "⚠ рекомендация: подтвердить"
    assert result.source.endswith("(рекомендация)")
    assert result.recommendation["available"] is True
    assert result.recommendation["material"] == "Сталь45 ГОСТ1050-2013"


def test_kompas_batch_process_files_accepts_stock_hint(monkeypatch, tmp_path):
    from ui.screens import batch_tool as bt

    received = {}
    monkeypatch.setattr(
        bt, "_process_m3d_rows",
        lambda path, use_ai, body, bodies, stock_hint: received.update(stock_hint=stock_hint) or [],
    )
    rows = bt.process_files(
        str(tmp_path / "part.m3d"), stock_hint={"shape_type": "Квадрат"}
    )
    assert rows == []
    assert received["stock_hint"] == {"shape_type": "Квадрат"}
