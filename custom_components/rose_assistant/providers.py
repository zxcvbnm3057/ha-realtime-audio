"""Realtime provider contracts and protocol implementations."""

from abc import ABC, abstractmethod
import asyncio
from base64 import b64decode, b64encode
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
import json
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

Json = dict[str, Any]
OPENING_ITEM_ID = "item_opening_greeting"


class ProviderError(Exception):
    """A provider connection or protocol failure safe to report by code."""


@dataclass(frozen=True)
class Settings:
    api_key: str
    model: str
    voice: str
    endpoint: str | None = None


@dataclass(frozen=True)
class ToolCall:
    call_id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class Event:
    kind: str
    data: str | bytes | tuple[ToolCall, ...] = ""
    response_id: str = ""
    item_id: str = ""
    content_index: int = 0


class RealtimeProvider(ABC):
    """Vendor-specific session settings and normalized events."""

    endpoint: str
    model: str
    voice: str
    input_rate: int
    output_rate = 24000
    audio_event: str
    transcript_event: str

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @property
    def url(self) -> str:
        url = urlsplit(self.settings.endpoint or self.endpoint)
        params = [(key, value) for key, value in parse_qsl(url.query, keep_blank_values=True) if key != "model"]
        return urlunsplit(url._replace(query=urlencode([*params, ("model", self.settings.model)])))

    @abstractmethod
    def session(self, instructions: str, tools: list[Json], mode: str) -> Json:
        """Build a session.update payload."""

    def parse(self, message: Json) -> Event | None:
        kind = message.get("type")
        if kind == "error":
            raise ProviderError("provider_error")
        if kind == "response.created":
            return Event("response_started", response_id=message["response"]["id"])
        if kind == self.audio_event:
            audio = b64decode(message["delta"], validate=True)
            if len(audio) % 2:
                raise ProviderError("invalid_provider_audio")
            return Event("audio", audio, message["response_id"], message.get("item_id", ""),
                         message.get("content_index", 0))
        if kind == self.transcript_event:
            return Event("assistant_text", message["delta"], message["response_id"])
        if kind == "conversation.item.input_audio_transcription.completed":
            return Event("user_text", message["transcript"], item_id=message["item_id"])
        if kind == "conversation.item.input_audio_transcription.failed":
            return Event("user_text", item_id=message["item_id"])
        if kind == "input_audio_buffer.committed":
            return Event("input_committed", item_id=message["item_id"])
        if kind in ("input_audio_buffer.speech_started", "input_audio_buffer.speech_stopped"):
            return Event(kind.rsplit(".", 1)[1])
        if kind == "response.done":
            response = message["response"]
            status = response["status"]
            if status not in ("completed", "cancelled"):
                raise ProviderError("provider_response_failed")
            calls = ()
            if status == "completed":
                calls = tuple(
                    ToolCall(item["call_id"], item["name"], item["arguments"])
                    for item in response.get("output", [])
                    if item["type"] == "function_call"
                )
            return Event(status, calls, response["id"])
        return None


class OpenAIRealtime(RealtimeProvider):
    endpoint = "wss://api.openai.com/v1/realtime"
    model = "gpt-realtime"
    voice = "marin"
    input_rate = 24000
    audio_event = "response.output_audio.delta"
    transcript_event = "response.output_audio_transcript.delta"

    def session(self, instructions: str, tools: list[Json], mode: str) -> Json:
        pcm = {"type": "audio/pcm", "rate": self.input_rate}
        return {
            "type": "realtime",
            "output_modalities": ["audio"],
            "instructions": instructions,
            "tools": [{"type": "function", **tool} for tool in tools],
            "audio": {
                "input": {
                    "format": pcm,
                    "transcription": {"model": "gpt-4o-mini-transcribe"},
                    "turn_detection": {"type": "server_vad"} if mode == "vad" else None,
                },
                "output": {"format": pcm, "voice": self.settings.voice},
            },
        }


class QwenRealtime(RealtimeProvider):
    endpoint = "wss://maas.qianwenaiapi.com/api-ws/v1/realtime"
    model = "qwen-audio-3.0-realtime-plus"
    voice = "longanqian"
    input_rate = 16000
    audio_event = "response.audio.delta"
    transcript_event = "response.audio_transcript.delta"

    def parse(self, message: Json) -> Event | None:
        if message.get("type") == "conversation.item.created" and message["item"]["id"] == OPENING_ITEM_ID:
            return Event("opening_confirmed")
        if message.get("type") == "conversation.item.input_audio_transcription.delta":
            return Event("user_text_partial", message.get("text", "") + message.get("stash", ""),
                         item_id=message["item_id"])
        if message.get("type") == "input_audio_buffer.speech_stopped" and message.get("reason") == "turn_invalid":
            return Event("user_text_discard", item_id=message["item_id"])
        if message.get("type") == "response.function_call_arguments.done":
            call = ToolCall(message["call_id"], message["name"], message["arguments"])
            return Event("tool_arguments_done", (call,), message["response_id"])
        return super().parse(message)

    def session(self, instructions: str, tools: list[Json], mode: str) -> Json:
        turn_type = {"vad": "server_vad", "smart_turn_v2": "smart_turn_v2"}.get(mode)
        return {
            "modalities": ["text", "audio"],
            "instructions": instructions,
            "voice": self.settings.voice,
            "input_audio_format": "pcm",
            "output_audio_format": "pcm",
            "turn_detection": {"type": turn_type} if turn_type else None,
            "tools": [{"type": "function", "function": tool} for tool in tools],
        }


PROVIDERS = {"openai": OpenAIRealtime, "qwen": QwenRealtime}


class RealtimeSession:
    def __init__(
        self,
        provider: RealtimeProvider,
        send: Callable[[Json], Awaitable[None]],
        incoming: AsyncIterator[Json],
    ) -> None:
        self.provider = provider
        self.send = send
        self.incoming = incoming
        self._send_lock = asyncio.Lock()

    async def start(self, instructions: str, tools: list[Json], mode: str) -> None:
        await self._wait_for("session.created")
        await self.send({"type": "session.update", "session": self.provider.session(instructions, tools, mode)})
        await self._wait_for("session.updated")

    async def _wait_for(self, kind: str) -> None:
        async for message in self.incoming:
            if message.get("type") == kind:
                return
            if message.get("type") == "error":
                raise ProviderError("provider_setup_failed")
        raise ProviderError("provider_disconnected")

    async def events(self) -> AsyncIterator[Event]:
        async for message in self.incoming:
            try:
                event = self.provider.parse(message)
            except (KeyError, ValueError, TypeError, AttributeError) as exc:
                raise ProviderError("invalid_provider_event") from exc
            if event is not None:
                yield event
        raise ProviderError("provider_disconnected")

    async def audio(self, data: bytes) -> None:
        async with self._send_lock:
            await self.send({"type": "input_audio_buffer.append", "audio": b64encode(data).decode("ascii")})

    async def commit(self) -> None:
        async with self._send_lock:
            await self.send({"type": "input_audio_buffer.commit"})
            await self.send({"type": "response.create"})

    async def add_opening_prompt(self, still_idle: Callable[[], bool]) -> bool:
        async with self._send_lock:
            if not still_idle():
                return False
            await self.send({"type": "conversation.item.create", "item": {
                "id": OPENING_ITEM_ID, "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": (
                    "请用中文简短打个招呼并邀请我说话，不要调用工具。"
                )}],
            }})
            return True

    async def request_opening_reply(self, still_idle: Callable[[], bool]) -> None:
        async with self._send_lock:
            if still_idle():
                await self.send({"type": "response.create", "response": {"modalities": ["text", "audio"]}})

    async def cancel(self) -> None:
        async with self._send_lock:
            await self.send({"type": "response.cancel"})

    async def truncate(self, item_id: str, content_index: int, audio_end_ms: int) -> None:
        async with self._send_lock:
            await self.send({"type": "conversation.item.truncate", "item_id": item_id,
                             "content_index": content_index, "audio_end_ms": audio_end_ms})

    async def tool_results(self, results: list[tuple[str, Json]]) -> None:
        async with self._send_lock:
            for call_id, result in results:
                await self.send({"type": "conversation.item.create", "item": {
                    "type": "function_call_output", "call_id": call_id,
                    "output": json.dumps(result, ensure_ascii=False),
                }})
            await self.send({"type": "response.create"})
