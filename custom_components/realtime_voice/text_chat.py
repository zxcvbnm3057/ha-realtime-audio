"""Text model transport for the Assist conversation entity."""

import asyncio

from aiohttp import ClientError, ContentTypeError

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .providers import Json, ProviderError
from .text_protocols import TEXT_PROTOCOLS


async def respond(
    hass: HomeAssistant, settings: Json, messages: list[Json], tools: list[Json],
    *, previous_response_id: str | None = None,
) -> tuple[list[Json], str | None]:
    protocol = settings["protocol"]
    adapter = TEXT_PROTOCOLS[protocol]
    payload = adapter.request(settings["model"], messages, tools)
    if protocol == "responses" and previous_response_id:
        payload["previous_response_id"] = previous_response_id
    if settings.get("disable_thinking"):
        payload["thinking"] = {"type": "disabled"}
    try:
        async with asyncio.timeout(30):
            async with async_get_clientsession(hass).post(
                settings["endpoint"],
                headers={"Authorization": f"Bearer {settings['api_key']}"},
                json=payload,
                allow_redirects=False,
            ) as response:
                if not 200 <= response.status < 300:
                    raise ProviderError(f"text_provider_http_error status={response.status}")
                try:
                    result = await response.json()
                except (ContentTypeError, ValueError) as exc:
                    raise ProviderError("text_provider_invalid_json") from exc
    except TimeoutError as exc:
        raise ProviderError("text_provider_timeout") from exc
    except ClientError as exc:
        raise ProviderError(f"text_provider_connection_error type={type(exc).__name__}") from exc
    if not isinstance(result, dict):
        raise ProviderError("invalid_text_provider_reply")
    response_id = result.get("id") if protocol == "responses" else None
    return adapter.output(result), response_id if isinstance(response_id, str) and response_id else None
