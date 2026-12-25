"""LLM provider "ollama": local OpenAI-compatible endpoint, thinking off, $0 usage."""

import asyncio
from types import SimpleNamespace

from app.services import app_config
from app.services.description_generator import DescriptionGenerator


def test_schema_offers_ollama_and_base_url():
    assert "ollama" in app_config.SCHEMA_BY_KEY["llm_provider"].choices
    assert app_config.SCHEMA_BY_KEY["llm_base_url"].type == "str"


def test_openai_is_still_the_default():
    gen = DescriptionGenerator({"openai_api_key": "sk-test"})
    assert gen._provider == "openai" and gen._extra_body == {}
    assert "api.openai.com" in str(gen._client.base_url)


def test_ollama_uses_local_base_url_and_turns_thinking_off():
    gen = DescriptionGenerator({"llm_provider": "ollama", "llm_model": "qwen3.5:35b-a3b",
                                "llm_base_url": "http://llm.local:11434/v1"})
    assert str(gen._client.base_url).startswith("http://llm.local:11434/v1")
    assert gen._extra_body == {"reasoning_effort": "none"} and gen._model == "qwen3.5:35b-a3b"

    seen = {}

    async def create(**kw):
        seen.update(kw)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Desert Dawn"))])

    gen._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    _, text = asyncio.run(gen._create_completion("title please", 50, 0.7))
    assert text == "Desert Dawn" and seen["extra_body"] == {"reasoning_effort": "none"}


def test_ollama_usage_is_recorded_at_zero_cost():
    gen = DescriptionGenerator({"llm_provider": "ollama", "llm_model": "qwen3.5:35b-a3b"})
    added = []
    session = SimpleNamespace(add=added.append)
    asyncio.run(gen._track_usage(session, "mix-1", "youtube_title", 1000, 50))
    assert added[0].provider == "ollama" and added[0].cost_usd == 0.0
