"""Text model transport for the Assist conversation entity."""

import asyncio

from aiohttp import ClientError

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .providers import Json, ProviderError

TEXT_ENDPOINTS = {
    "openai": "https://api.openai.com/v1/responses",
    "qwen": "https://maas.qianwenaiapi.com/compatible-mode/v1/responses",
}


async def respond(hass: HomeAssistant, settings: Json, messages: list[Json], tools: list[Json]) -> list[Json]:
    try:
        async with asyncio.timeout(30):
            async with async_get_clientsession(hass).post(
                settings.get("endpoint") or TEXT_ENDPOINTS[settings["provider"]],
                headers={"Authorization": f"Bearer {settings['api_key']}"},
                json={"model": settings["model"], "input": messages, "tools": tools,
                      "store": False, "max_output_tokens": 2048},
                allow_redirects=False,
            ) as response:
                response.raise_for_status()
                result = await response.json()
    except (ClientError, TimeoutError, ValueError) as exc:
        raise ProviderError("text_provider_failed") from exc
    if not isinstance(result, dict) or result.get("status") != "completed" or not isinstance(result.get("output"), list):
        raise ProviderError("text_provider_incomplete")
    return result["output"]
