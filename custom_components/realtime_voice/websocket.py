"""Authenticated voice WebSocket and Home Assistant tool access."""

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
import logging
from pathlib import Path

from aiohttp import ClientError as HTTPClientError, WSMsgType, web
import voluptuous as vol

from homeassistant.components.http import KEY_HASS_REFRESH_TOKEN_ID, KEY_HASS_USER, HomeAssistantView
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Context, Event, HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .bridge import ClientError, MAX_FRAME_BYTES, VoiceBridge, json_object
from .connection import connect
from .providers import Json, ProviderError, QwenRealtime, RealtimeProvider
from .tools import prepare_tools

WS_URL = "/api/realtime_voice/ws"
_LOGGER = logging.getLogger(__name__)
_START = vol.Schema({
    vol.Required("type"): "start",
    vol.Required("provider"): str,
    vol.Required("input_rate"): vol.All(int, vol.Range(min=8000, max=96000)),
    vol.Required("format"): "pcm_s16le",
    vol.Optional("mode", default="manual"): vol.In(("manual", "vad", "smart_turn_v2")),
})


class VoiceTicketView(HomeAssistantView):
    url = "/api/realtime_voice/ticket"
    name = "api:realtime_voice:ticket"

    def __init__(self, sign: Callable[[str], str], providers: Callable[[], list[str]]) -> None:
        self.sign = sign
        self.providers = providers

    async def post(self, request: web.Request) -> web.Response:
        if not request[KEY_HASS_USER].is_admin:
            raise web.HTTPForbidden()
        refresh_id = request.get(KEY_HASS_REFRESH_TOKEN_ID)
        if not refresh_id:
            raise web.HTTPForbidden()
        providers = self.providers()
        if not providers:
            raise web.HTTPServiceUnavailable()
        return web.json_response(
            {"url": self.sign(refresh_id), "providers": providers},
            headers={"Cache-Control": "no-store"},
        )


class VoiceWebView(HomeAssistantView):
    url = "/realtime_voice"
    extra_urls = ["/realtime_voice/client.js", "/realtime_voice/capture.js"]
    name = "realtime_voice:web"
    requires_auth = False

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    async def get(self, request: web.Request) -> web.FileResponse:
        filename = request.path.rsplit("/", 1)[-1]
        if filename not in ("client.js", "capture.js"):
            filename = "index.html"
        return web.FileResponse(self.directory / filename, headers={
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        })


@dataclass(frozen=True)
class VoiceSettings:
    providers: dict[str, RealtimeProvider]
    instructions: str
    device_control: bool
    mcp_servers: dict[str, Json]
    reply_idle_seconds: int


class VoiceSocketView(HomeAssistantView):
    url = WS_URL
    name = "api:realtime_voice:ws"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.settings: VoiceSettings | None = None
        self.active_users: set[str] = set()
        self.sockets: set[web.WebSocketResponse] = set()
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._stop)

    async def _stop(self, event: Event) -> None:
        self.settings = None
        await self.close_connections()

    async def close_connections(self) -> None:
        await asyncio.gather(*(ws.close(code=1001) for ws in tuple(self.sockets)))

    async def get(self, request: web.Request) -> web.WebSocketResponse:
        user = request[KEY_HASS_USER]
        if not user.is_admin:
            raise web.HTTPForbidden()
        settings = self.settings
        if settings is None:
            raise web.HTTPServiceUnavailable()
        if user.id in self.active_users:
            raise web.HTTPConflict(text="Realtime voice session already active for this user")
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=MAX_FRAME_BYTES, compress=False)
        self.active_users.add(user.id)
        self.sockets.add(ws)
        provider_name = "unselected"
        code = "session_failed"
        try:
            await ws.prepare(request)
            async with asyncio.timeout(10):
                first = await ws.receive()
            if first.type != WSMsgType.TEXT:
                raise ClientError("expected_start")
            try:
                start = _START(json_object(first.data))
                provider_name = start["provider"]
                provider = settings.providers.get(provider_name)
                if provider is None:
                    raise ClientError("provider_not_configured")
                if start["mode"] == "smart_turn_v2" and not isinstance(provider, QwenRealtime):
                    raise ClientError("unsupported_turn_mode")
            except vol.Invalid as exc:
                raise ClientError("invalid_start") from exc
            async with asyncio.timeout(30 * 60):
                await self._run(ws, settings, provider, start, user.id)
            return ws
        except ClientError as exc:
            code = str(exc)
        except ProviderError as exc:
            code = str(exc)
            _LOGGER.warning("Realtime voice provider %s: %s", provider_name, code)
        except HTTPClientError as exc:
            code = "provider_connection_failed"
            _LOGGER.warning("Realtime voice provider %s connection: %s", provider_name, type(exc).__name__)
        except TimeoutError:
            code = "session_timeout"
        except ConnectionError:
            return ws
        except HomeAssistantError as exc:
            _LOGGER.warning("Realtime voice Home Assistant API failure: %s", type(exc).__name__)
        finally:
            self.active_users.discard(user.id)
            self.sockets.discard(ws)
        if ws.prepared and not ws.closed:
            try:
                await ws.send_json({"type": "error", "code": code})
            except ConnectionError:
                pass
            await ws.close(code=1011)
        return ws

    async def _run(
        self, ws: web.WebSocketResponse, settings: VoiceSettings,
        provider: RealtimeProvider, start: Json, user_id: str,
    ) -> None:
        instructions, tools, call_tool = await prepare_tools(
            self.hass, Context(user_id=user_id), self.hass.config.language, None,
            settings.instructions, settings.device_control, settings.mcp_servers,
        )
        if ws.closed or self.settings is not settings:
            return
        async with connect(self.hass, provider, instructions, tools, start["mode"]) as session:
            if ws.closed or self.settings is not settings:
                return
            await ws.send_json({"type": "ready", "output_rate": provider.output_rate, "format": "pcm_s16le"})
            bridge = VoiceBridge(session, start["input_rate"], start["mode"])
            await bridge.run(
                _client_messages(ws), ws.send_json, ws.send_bytes, call_tool,
                settings.reply_idle_seconds,
            )


async def _client_messages(ws: web.WebSocketResponse) -> AsyncIterator[Json | bytes]:
    async for message in ws:
        if message.type == WSMsgType.BINARY:
            yield message.data
        elif message.type == WSMsgType.TEXT:
            yield json_object(message.data)
        else:
            raise ClientError("invalid_client_message")
