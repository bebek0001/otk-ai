"""Единый мультимодальный вызов Claude/OpenAI с retry и usage accounting."""

from __future__ import annotations

import base64
import json
import os
import random
import time
from typing import Any

from core import logger

DEFAULT_MODELS = {
    "openai": "gpt-4o-mini",
    "claude": "claude-sonnet-5-5",
}

SYSTEM = """Ты ассистент технолога машиностроения. Предложи обоснованный вариант заготовки по данным, изображениям, локальным нормативным выдержкам и примерам. Не считай примеры автоматическим шаблоном. Не определяй материал по форме: если исходные данные его не задают, верни null. Не выдумывай ГОСТ, типоразмер, номер чертежа, припуск или массу. Если выдержки недостаточно для проверки стандарта, так и укажи. Размеры обязательно указывай в мм, массу — в кг; неизвестные значения — null. Числовые размеры детали и заготовки должны соответствовать источникам геометрии. Различай нормативный факт и собственную технологическую рекомендацию. Ответь только JSON-объектом строго по переданной схеме."""


def _json_text(text: str) -> dict:
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("Провайдер не вернул JSON-объект")
    result = json.loads(text[start:end + 1])
    if not isinstance(result, dict):
        raise ValueError("JSON-ответ должен быть объектом")
    return result


def _call_openai(prompt: str, images: list[bytes], model: str, max_tokens: int, client=None) -> tuple[dict, dict]:
    if not os.environ.get("OPENAI_API_KEY"):
        raise RuntimeError("Не задан OPENAI_API_KEY")
    if client is None:
        from openai import OpenAI
        client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])
    content: list[dict] = [{"type": "text", "text": prompt}]
    for data in images:
        content.append({"type": "image_url", "image_url": {
            "url": "data:image/png;base64," + base64.b64encode(data).decode("ascii"), "detail": "high"}})
    response = client.chat.completions.create(
        model=model, messages=[{"role": "system", "content": SYSTEM}, {"role": "user", "content": content}],
        response_format={"type": "json_object"}, max_tokens=max_tokens, temperature=0.1,
    )
    text = response.choices[0].message.content
    usage = getattr(response, "usage", None)
    return _json_text(text), {
        "input_tokens": int(getattr(usage, "prompt_tokens", 0) or 0),
        "output_tokens": int(getattr(usage, "completion_tokens", 0) or 0),
        "model": model, "provider": "openai",
    }


def _call_claude(prompt: str, images: list[bytes], model: str, max_tokens: int, client=None) -> tuple[dict, dict]:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise RuntimeError("Не задан ANTHROPIC_API_KEY")
    if client is None:
        import anthropic
        client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    content: list[dict] = [{"type": "text", "text": prompt}]
    for data in images:
        content.append({"type": "image", "source": {
            "type": "base64", "media_type": "image/png", "data": base64.b64encode(data).decode("ascii")}})
    response = client.messages.create(model=model, system=SYSTEM, max_tokens=max_tokens,
                                      messages=[{"role": "user", "content": content}])
    text = "".join(getattr(block, "text", "") for block in response.content)
    usage = getattr(response, "usage", None)
    return _json_text(text), {
        "input_tokens": int(getattr(usage, "input_tokens", 0) or 0),
        "output_tokens": int(getattr(usage, "output_tokens", 0) or 0),
        "model": model, "provider": "claude",
    }


def _retryable(error: Exception) -> bool:
    status = getattr(error, "status_code", None)
    if status in (408, 409, 425, 429):
        return True
    if isinstance(status, int) and status >= 500:
        return True
    return isinstance(error, (TimeoutError, ConnectionError)) or error.__class__.__name__ in {
        "APIConnectionError", "APITimeoutError", "RateLimitError", "InternalServerError",
    }


def analyze(provider: str, model: str, prompt: str, images: list[bytes] | None = None,
            max_tokens: int = 1800, client=None, sleeper=time.sleep) -> tuple[dict, dict]:
    provider = (provider or "").lower()
    if provider not in ("openai", "claude"):
        raise ValueError("Провайдер должен быть openai или claude")
    if not model or len(model) > 100:
        raise ValueError("Укажите модель")
    if max_tokens < 256 or max_tokens > 8000:
        raise ValueError("Лимит ответа должен быть 256–8000 токенов")
    call = _call_openai if provider == "openai" else _call_claude
    last = None
    for attempt in range(3):
        try:
            logger.info(f"Тех. ИИ: запрос {provider}/{model}, изображений={len(images or [])}, попытка={attempt + 1}")
            return call(prompt, images or [], model, max_tokens, client=client)
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt >= 2 or not _retryable(e):
                break
            delay = min(8.0, 0.8 * (2 ** attempt) + random.random() * 0.25)
            logger.warn(f"Тех. ИИ: временная ошибка {provider}: {e}; повтор через {delay:.1f} с")
            sleeper(delay)
    logger.error(f"Тех. ИИ: ошибка запроса {provider}/{model}: {last}")
    raise RuntimeError(f"Ошибка {provider}: {last}") from last


def check_connection(provider: str, model: str, client=None) -> dict:
    """Небольшой реальный запрос по кнопке проверки; расход токенов показывается UI."""
    data, usage = analyze(provider, model,
                          'Проверь доступность API. Верни только JSON-объект: {"ok": true}',
                          images=[], max_tokens=256, client=client)
    if not data.get("ok"):
        raise RuntimeError("API ответил, но проверочный JSON не подтвердил доступность")
    return usage
