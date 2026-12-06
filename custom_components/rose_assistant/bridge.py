"""Transport-neutral voice stream and tool dispatch."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
import json

from .audio import Resampler
from .providers import Json, OpenAIRealtime, ProviderError, QwenRealtime, RealtimeSession, ToolCall

MIN_INPUT_MS = 100
MAX_FRAME_BYTES = 65536
MAX_TOOL_CALLS = 32
END_TOOL_NAME = "end_conversation"
END_TOOL = {
    "name": END_TOOL_NAME,
    "description": (
        "End this voice session once the user's request is done and confirmed, or when the user asks to stop. "
        "Do not wait for the user to say goodbye. The session closes right after this call."
    ),
    "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
}


class ClientError(Exception):
    """A voice client protocol error."""


class VoiceBridge:
    def __init__(self, session: RealtimeSession, rate: int, mode: str) -> None:
        self.session = session
        self.mode = mode
        self.minimum_bytes = 2 * session.provider.input_rate * MIN_INPUT_MS // 1000
        self.resampler = Resampler(rate, session.provider.input_rate)
        self.buffered = 0
        self.busy = False
        self.active_response = ""
        self.interrupted: set[str] = set()
        self.last_audio_response = ""

    async def run(
        self,
        incoming: AsyncIterator[Json | bytes],
        send_json: Callable[[Json], Awaitable[None]],
        send_audio: Callable[[bytes], Awaitable[None]],
        call_tool: Callable[[ToolCall], Awaitable[Json]],
        reply_idle_seconds: float,
        *,
        opening_delay_ms: int = 0,
        playback_idle_ms: int = 0,
        on_speech_started: Callable[[str], None] | None = None,
    ) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + reply_idle_seconds
        timeout = asyncio.timeout_at(deadline)
        audio_item: tuple[str, int] | None = None
        audio_bytes = 0
        pending_truncation: tuple[str, int, int] | None = None
        ending = False
        awaiting_playback = False
        pending_playback = None
        playback_acknowledged = False
        user_speaking = False
        idle_after_playback = False
        response_audio = set()
        opening_activity = asyncio.Event()
        opening_confirmed = asyncio.Event()
        opening_deadline = loop.time() + opening_delay_ms / 1000

        def still_idle() -> bool:
            return not opening_activity.is_set()

        async def greet_if_idle() -> None:
            while still_idle() and loop.time() < opening_deadline:
                try:
                    async with asyncio.timeout_at(opening_deadline):
                        await opening_activity.wait()
                except TimeoutError:
                    continue
            if still_idle() and await self.session.add_opening_prompt(still_idle):
                try:
                    async with asyncio.timeout(15):
                        await opening_confirmed.wait()
                except TimeoutError as exc:
                    if still_idle():
                        raise ProviderError("opening_confirmation_timeout") from exc
                await self.session.request_opening_reply(still_idle)

        async def clear_audio() -> None:
            nonlocal audio_item, pending_truncation
            message: Json = {"type": "clear_audio"}
            if audio_item is not None:
                item_id, index = audio_item
                duration = audio_bytes * 500 // self.session.provider.output_rate
                pending_truncation = item_id, index, duration
                message.update(item_id=item_id, content_index=index, duration_ms=duration)
                audio_item = None
            await send_json(message)

        async def upload() -> None:
            nonlocal pending_truncation, playback_acknowledged, idle_after_playback
            async for message in incoming:
                if isinstance(message, bytes):
                    if not message or len(message) % 2 or len(message) > MAX_FRAME_BYTES:
                        raise ClientError("invalid_audio_frame")
                    if ending:
                        continue
                    if self.mode == "manual" and self.busy:
                        await send_json({"type": "error", "code": "response_in_progress"})
                        continue
                    if self.mode == "manual" and pending_playback is not None:
                        reset_playback_wait()
                    if data := self.resampler.convert(message):
                        await self.session.audio(data)
                        if self.mode == "manual":
                            self.buffered += len(data)
                    continue
                command = message.get("type")
                if ending:
                    if command == "playback_finished" and awaiting_playback and "response_id" not in message:
                        return
                    continue
                if command == "playback_finished" and isinstance(message.get("response_id"), str):
                    if pending_playback == message["response_id"] and not playback_acknowledged:
                        playback_acknowledged = True
                        if not user_speaking:
                            idle_after_playback = True
                            timeout.reschedule(loop.time() + playback_idle_ms / 1000)
                elif command == "commit" and self.mode == "manual":
                    if self.busy or self.buffered < self.minimum_bytes:
                        code = "response_in_progress" if self.busy else "audio_too_short"
                        await send_json({"type": "error", "code": code})
                        continue
                    self.busy = True
                    self.buffered = 0
                    self.resampler = Resampler(self.resampler.source_rate, self.resampler.target_rate)
                    reset_playback_wait()
                    await self.session.commit()
                elif command == "cancel" and self.mode == "manual":
                    if self.active_response and self.active_response not in self.interrupted:
                        self.interrupted.add(self.active_response)
                        await self.session.cancel()
                    self.last_audio_response = ""
                    await clear_audio()
                elif command == "playback_interrupted" and isinstance(self.session.provider, OpenAIRealtime):
                    if pending_truncation is None:
                        continue
                    item_id, index, duration = pending_truncation
                    played = message.get("audio_end_ms")
                    if (message.get("item_id") != item_id or message.get("content_index") != index
                            or type(played) is not int or not 0 <= played <= duration):
                        raise ClientError("invalid_playback_progress")
                    pending_truncation = None
                    if played < duration:
                        await self.session.truncate(item_id, index, played)
                else:
                    raise ClientError("invalid_command")

        def reset_playback_wait() -> None:
            nonlocal pending_playback, playback_acknowledged, idle_after_playback
            pending_playback = None
            playback_acknowledged = idle_after_playback = False
            timeout.reschedule(loop.time() + reply_idle_seconds)

        async def download() -> None:
            nonlocal audio_item, audio_bytes, ending, awaiting_playback
            nonlocal pending_playback, playback_acknowledged, user_speaking, idle_after_playback
            seen: set[str] = set()
            pending_calls: dict[str, dict[str, ToolCall]] = {}
            async for event in self.session.events():
                if event.kind in ("speech_started", "input_committed", "response_started", "audio", "completed"):
                    opening_activity.set()
                    opening_confirmed.set()
                elif event.kind == "opening_confirmed":
                    opening_confirmed.set()
                if event.kind == "audio" and isinstance(event.data, bytes) and event.data and not ending:
                    now = loop.time()
                    expires_at = timeout.when()
                    if expires_at is not None and now >= expires_at:
                        raise ProviderError("model_reply_timeout")
                    timeout.reschedule(now + reply_idle_seconds)
                    if event.response_id not in self.interrupted:
                        if event.response_id not in response_audio:
                            response_audio.add(event.response_id)
                            if on_speech_started is not None:
                                on_speech_started("model_speech_started")
                        self.last_audio_response = event.response_id
                        if event.item_id and isinstance(self.session.provider, OpenAIRealtime):
                            key = event.item_id, event.content_index
                            if key != audio_item:
                                audio_item = key
                                audio_bytes = 0
                                await send_json({"type": "audio_item", "item_id": event.item_id,
                                                 "content_index": event.content_index})
                            audio_bytes += len(event.data)
                        await send_audio(event.data)
                elif event.kind in ("user_text", "user_text_partial", "assistant_text"):
                    if event.response_id not in self.interrupted:
                        await send_json({"type": event.kind, "text": event.data,
                                         "response_id": event.response_id, "item_id": event.item_id})
                elif event.kind in ("input_committed", "user_text_discard"):
                    if event.kind == "input_committed":
                        user_speaking = False
                        if pending_playback is not None:
                            reset_playback_wait()
                    elif user_speaking:
                        user_speaking = False
                        if playback_acknowledged:
                            idle_after_playback = True
                            timeout.reschedule(loop.time() + playback_idle_ms / 1000)
                    await send_json({"type": event.kind, "item_id": event.item_id})
                elif event.kind == "response_started":
                    user_speaking = False
                    if pending_playback is not None:
                        reset_playback_wait()
                    self.active_response = event.response_id
                    await send_json({"type": event.kind, "response_id": event.response_id})
                elif event.kind == "tool_arguments_done" and isinstance(event.data, tuple):
                    staged = pending_calls.setdefault(event.response_id, {})
                    for call in event.data:
                        staged[call.call_id] = call
                    if len(staged) > MAX_TOOL_CALLS:
                        raise ProviderError("tool_call_limit_or_duplicate")
                elif event.kind == "speech_started" and not ending:
                    if not user_speaking and on_speech_started is not None:
                        on_speech_started("user_speech_started")
                    user_speaking = True
                    if pending_playback is not None and self.last_audio_response:
                        # The client will discard the interrupted playback and its ACK.
                        playback_acknowledged = True
                    if idle_after_playback:
                        idle_after_playback = False
                        timeout.reschedule(loop.time() + reply_idle_seconds)
                    if self.active_response:
                        self.interrupted.add(self.active_response)
                    if self.last_audio_response:
                        self.last_audio_response = ""
                        await clear_audio()
                    await send_json({"type": event.kind})
                elif event.kind == "speech_stopped":
                    user_speaking = False
                    if playback_acknowledged:
                        idle_after_playback = True
                        timeout.reschedule(loop.time() + playback_idle_ms / 1000)
                    await send_json({"type": event.kind})
                elif event.kind in ("completed", "cancelled"):
                    had_audio = event.response_id in response_audio
                    response_audio.discard(event.response_id)
                    if self.active_response == event.response_id:
                        self.active_response = ""
                    interrupted = event.response_id in self.interrupted
                    self.interrupted.discard(event.response_id)
                    calls = pending_calls.pop(event.response_id, {})
                    if interrupted or event.kind == "cancelled":
                        if self.last_audio_response == event.response_id:
                            self.last_audio_response = ""
                            await clear_audio()
                        if self.mode == "manual":
                            self.busy = False
                        await send_json({"type": "turn_done", "status": "cancelled",
                                         "response_id": event.response_id})
                        continue
                    if isinstance(event.data, tuple):
                        for call in event.data:
                            calls[call.call_id] = call
                    if calls:
                        results = []
                        end_requested = any(
                            call.name == END_TOOL_NAME and _valid_end_arguments(call.arguments)
                            for call in calls.values()
                        )
                        for call in calls.values():
                            if call.call_id in seen or len(seen) >= MAX_TOOL_CALLS:
                                raise ProviderError("tool_call_limit_or_duplicate")
                            seen.add(call.call_id)
                            if call.name == END_TOOL_NAME:
                                result = ({"ending": True}
                                          if _valid_end_arguments(call.arguments) else {"error": "invalid_arguments"})
                            elif end_requested:
                                result = {"error": "session_ending"}
                            else:
                                result = await call_tool(call)
                            await send_json({"type": "tool_result", "name": call.name,
                                             "ok": not bool(result.get("error"))})
                            results.append((call.call_id, result))
                        if end_requested:
                            # No tool result goes back to the model: the conversation is over. Stop
                            # recording now and close once the client has played what it buffered.
                            ending = awaiting_playback = True
                            idle_after_playback = False
                            timeout.reschedule(loop.time() + 120)
                            await send_json({"type": "session_ending"})
                            await send_json({"type": "session_ended"})
                            await asyncio.Future()
                        await send_json({"type": "response_done", "response_id": event.response_id})
                        await self.session.tool_results(results)
                        continue
                    self.busy = False
                    done = {"type": "turn_done", "status": event.kind, "response_id": event.response_id}
                    if playback_idle_ms and had_audio and event.response_id:
                        pending_playback = event.response_id
                        playback_acknowledged = idle_after_playback = False
                        timeout.reschedule(loop.time() + max(120, reply_idle_seconds))
                        done["playback_ack"] = True
                    await send_json(done)

        tasks = [asyncio.create_task(upload()), asyncio.create_task(download())]
        opening_task = None
        if opening_delay_ms > 0 and self.mode == "smart_turn_v2" and isinstance(self.session.provider, QwenRealtime):
            opening_task = asyncio.create_task(greet_if_idle())
            tasks.append(opening_task)
        try:
            async with timeout:
                pending = set(tasks)
                while pending:
                    done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                    if done - {opening_task}:
                        break
        except TimeoutError as exc:
            if timeout.expired():
                if idle_after_playback:
                    await send_json({"type": "session_idle"})
                    return
                raise ProviderError("model_reply_timeout") from exc
            raise
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def json_object(data: str) -> Json:
    try:
        result = json.loads(data)
    except (ValueError, RecursionError) as exc:
        raise ClientError("invalid_json") from exc
    if not isinstance(result, dict):
        raise ClientError("expected_json_object")
    return result


def _valid_end_arguments(data: str) -> bool:
    try:
        return json_object(data) == {}
    except ClientError:
        return False
