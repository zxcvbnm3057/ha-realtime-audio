"""Home Assistant HTTP transport for the provider session."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from aiohttp import ClientWebSocketResponse, WSMsgType

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .bridge import ClientError, json_object
from .providers import Json, ProviderError, RealtimeProvider, RealtimeSession


@asynccontextmanager
async def connect(
    hass: HomeAssistant, provider: RealtimeProvider, instructions: str,
    tools: list[Json], mode: str,
) -> AsyncIterator[RealtimeSession]:
    async with async_get_clientsession(hass).ws_connect(
        provider.url, headers={"Authorization": f"Bearer {provider.settings.api_key}"},
        heartbeat=20, max_msg_size=2 * 1024 * 1024,
    ) as upstream:
        queue: asyncio.Queue[Json | ProviderError] = asyncio.Queue(maxsize=128)

        async def receive() -> None:
            try:
                async for message in _messages(upstream):
                    await queue.put(message)
            except ProviderError as exc:
                await queue.put(exc)
            else:
                await queue.put(ProviderError("provider_disconnected"))

        async def incoming() -> AsyncIterator[Json]:
            while True:
                message = await queue.get()
                if isinstance(message, ProviderError):
                    raise message
                yield message

        reader = asyncio.create_task(receive())
        session = RealtimeSession(provider, upstream.send_json, incoming())
        try:
            async with asyncio.timeout(15):
                await session.start(instructions, tools, mode)
            yield session
        finally:
            reader.cancel()
            with suppress(asyncio.CancelledError):
                await reader


async def _messages(upstream: ClientWebSocketResponse) -> AsyncIterator[Json]:
    async for message in upstream:
        if message.type != WSMsgType.TEXT:
            raise ProviderError("invalid_provider_message")
        try:
            yield json_object(message.data)
        except ClientError as exc:
            raise ProviderError("invalid_provider_json") from exc
