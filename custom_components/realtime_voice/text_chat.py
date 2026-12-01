"""Text model transport for the Assist conversation entity."""

import asyncio

from aiohttp import ClientError

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .providers import Json, ProviderError
from .text_protocols import TEXT_ENDPOINTS, TEXT_PROTOCOLS, default_text_protocol


async def respond(hass: HomeAssistant, settings: Json, messages: list[Json], tools: list[Json]) -> list[Json]:
    protocol = settings.get("protocol", default_text_protocol(settings["provider"]))
    adapter = TEXT_PROTOCOLS[protocol]
    payload = adapter.request(settings["model"], messages, tools)
    if settings["provider"] == "deepseek":
        payload["thinking"] = {"type": "disabled"}
    try:
        async with asyncio.timeout(30):
            async with async_get_clientsession(hass).post(
                settings.get("endpoint") or TEXT_ENDPOINTS[protocol][settings["provider"]],
                headers={"Authorization": f"Bearer {settings['api_key']}"},
                json=payload,
                allow_redirects=False,
            ) as response:
                response.raise_for_status()
                result = await response.json()
    except (ClientError, TimeoutError, ValueError) as exc:
        raise ProviderError("text_provider_failed") from exc
    if not isinstance(result, dict):
        raise ProviderError("invalid_text_provider_reply")
    return adapter.output(result)
