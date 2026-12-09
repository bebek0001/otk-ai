"""Пакетный оркестратор: файлы → источники → мультимодальный JSON → проверки."""

from __future__ import annotations

import json
import os
from typing import Callable

from core import logger
from core.technologist_ai import geometry, knowledge
from core.technologist_ai.providers import DEFAULT_MODELS, analyze as call_ai
from core.technologist_ai.schema import RESULT_SCHEMA, InvalidRecommendation, validate_result


class TokenBudgetExceeded(RuntimeError):
    pass


def _prompt(payload: dict, examples: list[dict], gost_text: str, options: dict) -> str:
    context = {
        "instructions": [
            "Предложи один основной вариант заготовки и до двух альтернатив, если они технологически обоснованы.",
            "Сверяй размеры с исходными числовыми данными и локальной выдержкой ГОСТ.",
            "Используй эталоны как справочные примеры; не копируй их автоматически.",
            "Не считай номер ГОСТ подтверждённым, если локальный источник его не подтверждает.",
            "Если данных недостаточно, оставь неизвестные поля null и перечисли неопределённости.",
            "Не определяй материал по форме или фотографии.",
        ],
        "input_facts": {k: v for k, v in payload.items() if k not in ("images", "file_path")},
        "reference_examples": examples,
        "local_gost_evidence": gost_text,
        "options": {"use_visual": options.get("use_visual", True),
                    "use_geometry": options.get("use_geometry", True)},
        "required_json_schema": RESULT_SCHEMA,
    }
    return json.dumps(context, ensure_ascii=False, separators=(",", ":"))


def _empty_result(file_name: str, error: str, facts: dict | None = None, estimate: int = 0) -> dict:
    facts = facts or {}
    return {
        "file_name": file_name, "drawing_number": facts.get("drawing_number"),
        "detected_geometry": facts.get("geometry", {}).get("shape_hint"),
        "stock_type": None, "stock_profile": None, "stock_standard": None,
        "stock_dimensions": [], "part_dimensions": [], "blank_dimensions": [], "allowances": [],
        "material_mark": facts.get("material_mark"), "material_standard": facts.get("material_standard"),
        "part_mass": {"value": facts.get("mass_kg"), "unit": "kg", "basis": "Свойство M3D" if facts.get("mass_kg") else None},
        "blank_mass": {"value": None, "unit": "kg", "basis": None},
        "manufacturing_method": None, "reasoning": error, "reference_examples": [], "gost_references": [],
        "confidence": 0.0, "uncertainties": [error], "requires_technologist_review": True,
        "recommendation_status": "недостаточно данных",
        "_source_file": facts.get("file_path", ""), "_input_facts": facts,
        "_usage": {"input_tokens": 0, "output_tokens": 0}, "_images": facts.get("images", []),
        "_estimated_input_tokens": estimate,
        "_error": error,
    }


def analyze_one(path: str, provider: str = "openai", model: str | None = None,
                options: dict | None = None, worker=None, client=None,
                ai_call: Callable = call_ai, token_budget: int | None = None,
                tokens_used: int = 0) -> dict:
    options = dict(options or {})
    options.setdefault("use_etalon", True)
    options.setdefault("use_gost", True)
    options.setdefault("use_visual", True)
    options.setdefault("use_geometry", True)
    model = model or DEFAULT_MODELS.get(provider, DEFAULT_MODELS["openai"])
    try:
        facts = geometry.analyze_input(path, geometry=options["use_geometry"],
                                       visual=options["use_visual"], worker=worker)
    except Exception as e:  # noqa: BLE001
        return _empty_result(os.path.basename(path), f"Не удалось извлечь исходные данные: {e}",
                             {"file_path": os.path.abspath(path)})
    examples = knowledge.relevant_examples(facts, options["use_etalon"],
                                          options.get("use_confirmed", True))
    gost_text, evidence = knowledge.local_gost_evidence(facts.get("geometry", {}), options["use_gost"])
    prompt = _prompt(facts, examples, gost_text, options)
    # Грубая верхняя оценка до отправки: текст/4 + 1800 токенов на каждое изображение.
    estimate = max(1, len(prompt) // 3) + len(facts.get("images", [])) * 1800 + int(options.get("max_output_tokens", 1800))
    if token_budget is not None and tokens_used + estimate > token_budget:
        return _empty_result(facts["file_name"],
                             f"Не отправлено: лимит партии {token_budget} токенов; оценка запроса {estimate}, уже использовано {tokens_used}", facts, estimate)
    try:
        answer, usage = ai_call(provider, model, prompt, facts.get("images", []),
                                max_tokens=int(options.get("max_output_tokens", 1800)), client=client)
        result = validate_result(answer, facts, evidence)
        # Метаданные детали берём из источника, если они там есть.
        result["file_name"] = facts["file_name"]
        result["drawing_number"] = facts.get("drawing_number") or answer.get("drawing_number")
        result["material_mark"] = facts.get("material_mark") or None
        result["material_standard"] = facts.get("material_standard") or None
        if facts.get("mass_kg") is not None:
            result["part_mass"] = {"value": facts["mass_kg"], "unit": "kg", "basis": "Свойство исходной M3D"}
        # Рекомендации и похожие примеры всегда ожидают проверки технолога.
        if result["recommendation_status"] != "недостаточно данных":
            result["requires_technologist_review"] = True
        result["reference_examples"] = examples
        result["_source_file"] = facts["file_path"]
        result["_input_facts"] = facts
        result["_usage"] = usage
        result["_images"] = facts.get("images", [])
        result["_estimated_input_tokens"] = estimate
        logger.info(f"Тех. ИИ: {facts['file_name']} → {result['recommendation_status']}; "
                    f"usage={usage.get('input_tokens',0)}+{usage.get('output_tokens',0)}")
        return result
    except Exception as e:  # noqa: BLE001
        logger.warn(f"Тех. ИИ: ответ для {facts['file_name']} не принят: {e}")
        return _empty_result(facts["file_name"], str(e), facts, estimate)


def analyze_batch(paths: list[str], provider: str = "openai", model: str | None = None,
                  options: dict | None = None, progress: Callable | None = None,
                  worker=None, client=None, token_budget: int = 100_000) -> list[dict]:
    """Обрабатывает каждый файл независимо, ошибки одной детали не прерывают партию."""
    paths = list(paths or [])
    if len(paths) > 100:
        raise ValueError("В одной партии можно анализировать не более 100 файлов")
    out, reserved = [], 0
    for i, path in enumerate(paths):
        row = analyze_one(path, provider, model, options, worker, client,
                          token_budget=token_budget, tokens_used=reserved)
        usage = row.get("_usage", {})
        reserved += int(row.get("_estimated_input_tokens", 0) or 0)
        row["_batch_usage"] = reserved
        out.append(row)
        if progress:
            progress(i + 1, len(paths), row)
    return out
