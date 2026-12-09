from __future__ import annotations

import csv
import json
from types import SimpleNamespace

import pytest

from core.technologist_ai import schema


def _answer(**overrides):
    value = {
        "file_name": "shaft.step", "drawing_number": "A.1", "detected_geometry": "Круглая ось",
        "stock_type": "Круг", "stock_profile": "Ø10", "stock_standard": "ГОСТ 2590-2006",
        "stock_dimensions": [{"name": "D", "value": 10, "unit": "mm"},
                             {"name": "L", "value": 30, "unit": "mm"}],
        "part_dimensions": [{"name": "X", "value": 8, "unit": "mm"},
                            {"name": "Y", "value": 8, "unit": "mm"},
                            {"name": "Z", "value": 25, "unit": "mm"}],
        "blank_dimensions": [{"name": "D", "value": 10, "unit": "mm"},
                             {"name": "L", "value": 30, "unit": "mm"}],
        "allowances": [{"name": "на длину", "value": 5, "unit": "mm"}],
        "material_mark": "Ст3", "material_standard": "ГОСТ 380-2005",
        "part_mass": {"value": 0.012, "unit": "kg", "basis": "AI"},
        "blank_mass": {"value": 0.02, "unit": "kg", "basis": "AI"},
        "manufacturing_method": "Точение", "reasoning": "Пруток допускает обработку детали.",
        "reference_examples": [], "gost_references": [{"standard": "ГОСТ 2590-2006", "page": "1", "size_claim": "D10"}],
        "confidence": 0.74, "uncertainties": [], "requires_technologist_review": True,
        "recommendation_status": "нормативно подтверждено",
    }
    value.update(overrides)
    return value


def test_schema_requires_complete_json_and_explicit_units():
    with pytest.raises(schema.InvalidRecommendation, match="отсутствуют поля"):
        schema.validate_result({"stock_type": "Круг"})
    invalid = _answer(stock_dimensions=[{"name": "D", "value": 10, "unit": "cm"}])
    with pytest.raises(schema.InvalidRecommendation, match="Некорректный размер"):
        schema.validate_result(invalid)


def test_unknown_material_and_density_are_not_inferred():
    got = schema.validate_result(_answer(), source={"material_mark": None, "density_kg_m3": None})
    assert got["material_mark"] is None and got["material_standard"] is None
    assert got["part_mass"]["value"] is None and got["blank_mass"]["value"] is None
    assert got["recommendation_status"] == "рекомендация ИИ"
    assert got["requires_technologist_review"] is True


def test_blank_mass_is_recalculated_from_stock_geometry_and_known_density():
    got = schema.validate_result(_answer(), source={"material_mark": "Ст3", "material_standard": "ГОСТ 380-2005",
                                                     "density_kg_m3": 7850})
    assert got["blank_mass"]["basis"].startswith("Расчёт объёма")
    assert got["blank_mass"]["value"] == pytest.approx(3.141592653589793 * 100 / 4 * 30 * 7850 / 1e9)
    assert got["material_mark"] == "Ст3"


def test_gost_claim_only_gets_normative_status_with_local_size_evidence():
    evidence = [{"file_name": "GOST_2590-2006.pdf", "standard": "2590-2006", "page": "7",
                 "text": "ГОСТ2590-2006\n[Страница 7]\nдиаметр 10 длина 30"}]
    got = schema.validate_result(_answer(), source={"density_kg_m3": 7850}, gost_evidence=evidence)
    assert got["recommendation_status"] == "нормативно подтверждено"
    assert got["gost_references"][0]["source_page"] == "7"
    unsupported = schema.validate_result(_answer(), source={"density_kg_m3": 7850}, gost_evidence=[])
    assert unsupported["recommendation_status"] == "рекомендация ИИ"
    assert unsupported["gost_references"] == []


def test_blank_smaller_than_part_is_marked_for_review():
    raw = _answer(blank_dimensions=[{"name": "D", "value": 5, "unit": "mm"},
                                   {"name": "L", "value": 20, "unit": "mm"}])
    got = schema.validate_result(raw, source={"geometry": {"bbox_xyz_mm": [8, 8, 25]}})
    assert got["recommendation_status"] == "проверить"
    assert got["requires_technologist_review"]


def test_openai_and_claude_adapters_send_images_and_return_same_usage(monkeypatch):
    from core.technologist_ai import providers
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok":true}'))],
                               usage=SimpleNamespace(prompt_tokens=21, completion_tokens=4))

    class OpenAIClient:
        def __init__(self):
            self.chat = SimpleNamespace(completions=self)
            self.kw = None

        def create(self, **kw):
            self.kw = kw
            return response

    oc = OpenAIClient()
    data, usage = providers._call_openai("analyze", [b"png-bytes"], "gpt-test", 300, oc)
    assert data == {"ok": True} and usage["input_tokens"] == 21
    content = oc.kw["messages"][1]["content"]
    assert any(p.get("type") == "image_url" for p in content)
    assert oc.kw["response_format"] == {"type": "json_object"}

    class ClaudeClient:
        def __init__(self):
            self.messages = self
            self.kw = None

        def create(self, **kw):
            self.kw = kw
            return SimpleNamespace(content=[SimpleNamespace(type="text", text='{"ok":true}')],
                                   usage=SimpleNamespace(input_tokens=18, output_tokens=5))

    cc = ClaudeClient()
    data, usage = providers._call_claude("analyze", [b"png-bytes"], "claude-test", 300, cc)
    assert data == {"ok": True} and usage["output_tokens"] == 5
    assert any(p.get("type") == "image" for p in cc.kw["messages"][0]["content"])


def test_transient_api_error_is_retried(monkeypatch):
    from core.technologist_ai import providers
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    calls = []

    class RateLimit(Exception):
        status_code = 429

    class Client:
        def __init__(self):
            self.chat = SimpleNamespace(completions=self)

        def create(self, **_kw):
            calls.append(1)
            if len(calls) == 1:
                raise RateLimit("try again")
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok":true}'))],
                                   usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1))

    sleeps = []
    value, _ = providers.analyze("openai", "model", "request", client=Client(), sleeper=sleeps.append)
    assert value["ok"] and len(calls) == 2 and len(sleeps) == 1


def test_analysis_orchestrator_combines_readonly_examples_and_validates(monkeypatch, tmp_path):
    from core.technologist_ai import analysis, geometry, knowledge
    facts = {
        "file_name": "shaft.step", "file_path": str(tmp_path / "shaft.step"),
        "drawing_number": "A.1", "part_name": "Ось", "material_mark": None,
        "material_standard": None, "density_kg_m3": None, "mass_kg": None,
        "geometry": {"shape_hint": "Круг", "bbox_xyz_mm": [8, 8, 25], "volume_mm3": 700},
        "images": [b"image"], "image_labels": ["Изометрия"], "warnings": [],
    }
    monkeypatch.setattr(geometry, "analyze_input", lambda *a, **k: facts)
    monkeypatch.setattr(knowledge, "relevant_examples", lambda *a, **k: [{
        "source": "drawing_db.json", "drawing_number": "REF.1", "reference_only": True,
    }])
    monkeypatch.setattr(knowledge, "local_gost_evidence", lambda *a, **k: ("local table", []))
    seen = {}

    def fake_ai(provider, model, prompt, images, **kw):
        seen.update(provider=provider, model=model, prompt=prompt, images=images)
        return _answer(), {"provider": provider, "model": model, "input_tokens": 30, "output_tokens": 10}

    result = analysis.analyze_one("shaft.step", provider="claude", model="test-model",
                                  options={"use_visual": True}, ai_call=fake_ai)
    assert result["drawing_number"] == "A.1" and result["material_mark"] is None
    assert result["reference_examples"][0]["reference_only"] is True
    assert seen["provider"] == "claude" and seen["images"] == [b"image"]
    assert "local table" in seen["prompt"]
    assert result["recommendation_status"] == "рекомендация ИИ"


def test_confirmed_knowledge_keeps_revision_history(monkeypatch, tmp_path):
    from core.assistant import store
    monkeypatch.setattr(store, "ASSISTANT_DIR", tmp_path)
    first = store.add_technologist_solution({"drawing_number": "A.1", "part_name": "Ось",
                                             "recommendation": {"stock_type": "Круг"}})
    second = store.add_technologist_solution({"drawing_number": "A.1", "part_name": "Ось",
                                              "recommendation": {"stock_type": "Шестигранник"}})
    assert first["status"] == "confirmed_by_technologist"
    assert second["recommendation"]["stock_type"] == "Шестигранник"
    assert len(second["history"]) == 1
    assert store.load_technologist_solutions()[0]["drawing_number"] == "A.1"


def test_csv_and_xlsx_exports(tmp_path):
    from core.technologist_ai.export import export_csv, export_xlsx, HEADERS
    row = _answer(file_name="part.step")
    row.update({"_source_file": "/tmp/part.step", "_usage": {}})
    edited = {"/tmp/part.step": {"stock_type": "Круг", "stock_profile": "Ø12",
                                  "stock_standard": "ГОСТ 2590-2006",
                                  "stock_dimensions_text": "D=12 мм; L=35 мм"}}
    csv_path, xlsx_path = tmp_path / "result.csv", tmp_path / "result.xlsx"
    export_csv(str(csv_path), [row], edited)
    export_xlsx(str(xlsx_path), [row], edited)
    with csv_path.open(encoding="utf-8-sig", newline="") as f:
        parsed = list(csv.reader(f, delimiter=";"))
    assert parsed[0] == HEADERS and "D=12 мм; L=35 мм" in parsed[1]
    from openpyxl import load_workbook
    assert load_workbook(xlsx_path, read_only=True).active.max_row == 2


def test_step_analysis_builds_four_real_views(tmp_path):
    pytest.importorskip("OCP.STEPControl")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from core.technologist_ai.geometry import analyze_input
    path = tmp_path / "box.step"
    writer = STEPControl_Writer()
    writer.Transfer(BRepPrimAPI_MakeBox(10, 20, 30).Shape(), STEPControl_AsIs)
    writer.Write(str(path))
    result = analyze_input(str(path), geometry=True, visual=True)
    assert result["geometry"]["bbox_xyz_mm"] == [10.0, 20.0, 30.0]
    assert len(result["images"]) == 4
    assert result["image_labels"] == ["Вид спереди", "Вид сбоку", "Вид сверху", "Изометрия"]

