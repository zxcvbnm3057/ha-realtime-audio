"""Voice-only WebSocket and explicitly enabled MCP tools."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
import logging
from pathlib import Path
from secrets import token_hex

from aiohttp import ClientError as HTTPClientError, WSMsgType, web
import voluptuous as vol

from homeassistant.components.http import HomeAssistantView
from homeassistant.const import ATTR_DEVICE_ID, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Context, Event, HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .bridge import ClientError, END_TOOL, MAX_FRAME_BYTES, VoiceBridge, json_object
from .connection import connect
from .logbook import EVENT_VOICE_ACTIVITY
from .providers import Json, ProviderError, QwenRealtime, RealtimeProvider
from .tools import prepare_tools

WS_URL = "/api/rose_assistant/ws"
VOICE_TIMERS = {"opening_delay_ms": 5000, "playback_idle_ms": 10000}
MAX_VOICE_TIMER_MS = 60000
_LOGGER = logging.getLogger(__name__)
_START = vol.Schema({
    vol.Required("type"): "start",
    vol.Optional("provider"): str,
    vol.Optional("model_id"): str,
    vol.Required("input_rate"): vol.All(int, vol.Range(min=8000, max=96000)),
    vol.Required("format"): "pcm_s16le",
    vol.Optional("mode", default="manual"): vol.In(("manual", "auto", "vad", "smart_turn_v2")),
    vol.Optional("playback_ack", default=False): bool,
})


class VoiceStatusView(HomeAssistantView):
    url = "/api/rose_assistant/status"
    name = "api:rose_assistant:status"
    requires_auth = False

    def __init__(self, socket: "VoiceSocketView") -> None:
        self.socket = socket

    async def get(self, request: web.Request) -> web.Response:
        models = [{"id": key, "title": settings.title, "provider": next(iter(settings.providers))}
                  for key, settings in self.socket.models.items() if settings.enabled]
        if not models:
            raise web.HTTPServiceUnavailable()
        return web.json_response(
            {"url": WS_URL, "models": models, "providers": sorted({model["provider"] for model in models})},
            headers={"Cache-Control": "no-store"},
        )


class VoiceWebView(HomeAssistantView):
    url = "/rose_assistant"
    extra_urls = ["/rose_assistant/client.js", "/rose_assistant/capture.js", "/rose_assistant/panel.js"]
    name = "rose_assistant:web"
    requires_auth = False

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    async def get(self, request: web.Request) -> web.FileResponse:
        filename = request.path.rsplit("/", 1)[-1]
        if filename not in ("client.js", "capture.js", "panel.js"):
            filename = "index.html"
        return web.FileResponse(self.directory / filename, headers={
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        })


class VoiceInstructionsView(HomeAssistantView):
    url = "/api/rose_assistant/models/{model_id}/instructions"
    name = "api:rose_assistant:instructions"
    requires_auth = False
    max_body_size = 256 * 1024

    def __init__(self, socket: "VoiceSocketView") -> None:
        self.socket = socket

    def _model(self, request: web.Request, model_id: str) -> "VoiceSettings":
        if (settings := self.socket.models.get(model_id)) is None:
            raise web.HTTPNotFound()
        return settings

    async def get(self, request: web.Request, model_id: str) -> web.Response:
        settings = self._model(request, model_id)
        return web.json_response({"instructions": settings.instructions, "turn_mode": settings.turn_mode,
                                  **{key: getattr(settings, key) for key in VOICE_TIMERS}},
                                 headers={"Cache-Control": "no-store"})

    async def put(self, request: web.Request, model_id: str) -> web.Response:
        settings = self._model(request, model_id)
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            data = json_object(await request.text())
        except (ClientError, UnicodeError) as exc:
            raise web.HTTPBadRequest() from exc
        if (not isinstance(data.get("instructions"), str)
                or data.keys() - {"instructions", "turn_mode", *VOICE_TIMERS}
                or any(type(data[key]) is not int or not 0 <= data[key] <= MAX_VOICE_TIMER_MS
                       for key in data.keys() & VOICE_TIMERS)
                or ("turn_mode" in data and data["turn_mode"] not in settings.turn_modes)):
            raise web.HTTPBadRequest()
        entries = self.socket.hass.config_entries
        if (entry := entries.async_get_entry(model_id)) is None:
            raise web.HTTPNotFound()
        entries.async_update_entry(entry, data={**entry.data, **data})
        return web.json_response({"saved": True})


@dataclass
class VoiceSettings:
    providers: dict[str, RealtimeProvider]
    instructions: str
    mcp_servers: dict[str, Json]
    reply_idle_seconds: int
    title: str
    mcp_titles: dict[str, str] = field(default_factory=dict)
    enabled: bool = True
    enabled_mcp: set[str] = field(default_factory=set)
    opening_delay_ms: int = VOICE_TIMERS["opening_delay_ms"]
    playback_idle_ms: int = VOICE_TIMERS["playback_idle_ms"]
    turn_mode: str = "auto"
    device_id: str = ""
    log_transcripts: bool = False

    @property
    def turn_modes(self) -> tuple[str, ...]:
        return ("auto", "vad", "smart_turn_v2") if "qwen" in self.providers else ("auto", "vad")


class VoiceSocketView(HomeAssistantView):
    url = WS_URL
    name = "api:rose_assistant:ws"
    requires_auth = False

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.models: dict[str, VoiceSettings] = {}
        self.sockets: dict[web.WebSocketResponse, str | None] = {}
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._stop)

    async def _stop(self, event: Event) -> None:
        self.models.clear()
        await self.close_connections()

    async def close_connections(self, model_id: str | None = None) -> None:
        await asyncio.gather(*(ws.close(code=1001) for ws, key in tuple(self.sockets.items())
                               if model_id is None or key == model_id))

    async def get(self, request: web.Request) -> web.WebSocketResponse:
        origin = request.headers.get("Origin")
        if origin is not None and origin != f"{request.scheme}://{request.host}":
            raise web.HTTPForbidden()
        if not any(settings.enabled for settings in self.models.values()):
            raise web.HTTPServiceUnavailable()
        if self.sockets:
            raise web.HTTPConflict(text="Rose Assistant session already active")
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=MAX_FRAME_BYTES, compress=False)
        self.sockets[ws] = None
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
                model_id = start.get("model_id")
                if model_id is None:
                    matches = [key for key, settings in self.models.items()
                               if settings.enabled and start.get("provider") in settings.providers]
                    if len(matches) != 1:
                        raise ClientError("model_id_required")
                    model_id = matches[0]
                settings = self.models.get(model_id)
                if settings is None or not settings.enabled:
                    raise ClientError("model_unavailable")
                provider_name, provider = next(iter(settings.providers.items()))
                if start.get("provider", provider_name) != provider_name:
                    raise ClientError("provider_mismatch")
                if start["mode"] == "auto":
                    start["mode"] = settings.turn_mode
                    if start["mode"] == "auto":
                        start["mode"] = "smart_turn_v2" if isinstance(provider, QwenRealtime) else "vad"
                if start["mode"] == "smart_turn_v2" and not isinstance(provider, QwenRealtime):
                    raise ClientError("unsupported_turn_mode")
            except vol.Invalid as exc:
                raise ClientError("invalid_start") from exc
            async with asyncio.timeout(30 * 60):
                self.sockets[ws] = model_id
                await self._run(ws, model_id, settings, provider, start)
            await ws.close()
            return ws
        except ClientError as exc:
            code = str(exc)
        except ProviderError as exc:
            code = str(exc)
            _LOGGER.warning("Rose Assistant provider %s: %s", provider_name, code)
        except HTTPClientError as exc:
            code = "provider_connection_failed"
            _LOGGER.warning("Rose Assistant provider %s connection: %s", provider_name, type(exc).__name__)
        except TimeoutError:
            code = "session_timeout"
        except ConnectionError:
            return ws
        except HomeAssistantError as exc:
            _LOGGER.warning("Rose Assistant Home Assistant API failure: %s", type(exc).__name__)
        finally:
            self.sockets.pop(ws, None)
        if ws.prepared and not ws.closed:
            try:
                await ws.send_json({"type": "error", "code": code})
            except ConnectionError:
                pass
            await ws.close(code=1011)
        return ws

    async def _run(
        self, ws: web.WebSocketResponse, model_id: str, settings: VoiceSettings,
        provider: RealtimeProvider, start: Json,
    ) -> None:
        context = Context()
        conversation_id = token_hex(3)
        model_transcripts: dict[str, str] = {}

        def record_activity(event: str, text: str | None = None) -> None:
            self.hass.bus.async_fire(EVENT_VOICE_ACTIVITY, {
                ATTR_DEVICE_ID: settings.device_id,
                "name": settings.title,
                "event": event,
                "conversation_id": conversation_id,
                **({"text": text} if text is not None else {}),
            }, context=context)

        async def send_event(message: Json) -> None:
            if settings.log_transcripts:
                kind = message["type"]
                text = message.get("text")
                if kind == "user_text" and isinstance(text, str) and text.strip():
                    record_activity("user_transcript", text.strip()[:8192])
                elif kind == "assistant_text" and isinstance(text, str) and text:
                    response_id = message["response_id"]
                    model_transcripts[response_id] = (model_transcripts.get(response_id, "") + text)[:8192]
                elif kind in ("turn_done", "response_done"):
                    text = model_transcripts.pop(message["response_id"], "").strip()
                    if text and message.get("status") != "cancelled":
                        record_activity("model_transcript", text)
                elif kind == "session_ending":
                    for text in model_transcripts.values():
                        if text := text.strip():
                            record_activity("model_transcript", text)
                    model_transcripts.clear()
            else:
                model_transcripts.clear()
            await ws.send_json(message)

        instructions, tools, call_tool, reports = await prepare_tools(
            self.hass, context, self.hass.config.language, None,
            settings.instructions,
            {name: config for name, config in settings.mcp_servers.items() if name in settings.enabled_mcp},
            lambda name: self.models.get(model_id) is settings and settings.enabled and name in settings.enabled_mcp,
        )
        if ws.closed or self.models.get(model_id) is not settings or not settings.enabled:
            return
        tools.append(END_TOOL)
        names = [tool["name"] for tool in tools]
        mcp_status = [
            {"name": settings.mcp_titles.get(key, key), **reports.get(key, {"status": "disabled"})}
            for key in settings.mcp_servers
        ]
        instructions += (
            "\nThe only callable functions for this session are: " + ", ".join(names) + ". "
            "If asked what tools are available, list these exact names. Use structured function calls. "
            "Never print or speak <invoke> or <function> markup. If a tool is unavailable, say so. "
            "Call end_conversation as soon as the user's request is fulfilled and the user confirms it is done, "
            "or when the user asks to stop or says goodbye; do not wait for the user to say goodbye first. "
            "The connection closes immediately after that call with no follow-up turn, "
            "so say anything the user should hear before calling it."
        )
        async with connect(self.hass, provider, instructions, tools, start["mode"]) as session:
            if ws.closed or self.models.get(model_id) is not settings or not settings.enabled:
                return
            record_activity("conversation_started")
            try:
                await ws.send_json({"type": "ready", "output_rate": provider.output_rate, "format": "pcm_s16le",
                                    "tools": names, "mcp_status": mcp_status})
                bridge = VoiceBridge(session, start["input_rate"], start["mode"])
                await bridge.run(
                    _client_messages(ws), send_event, ws.send_bytes, call_tool,
                    settings.reply_idle_seconds,
                    opening_delay_ms=settings.opening_delay_ms,
                    playback_idle_ms=settings.playback_idle_ms if start["playback_ack"] else 0,
                    on_speech_started=record_activity,
                )
            finally:
                record_activity("conversation_ended")


async def _client_messages(ws: web.WebSocketResponse) -> AsyncIterator[Json | bytes]:
    async for message in ws:
        if message.type == WSMsgType.BINARY:
            yield message.data
        elif message.type == WSMsgType.TEXT:
            yield json_object(message.data)
        else:
            raise ClientError("invalid_client_message")
