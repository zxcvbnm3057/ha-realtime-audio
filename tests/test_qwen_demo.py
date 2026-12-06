import json
import unittest
import asyncio
from collections.abc import AsyncIterator
from collections import deque
from contextlib import asynccontextmanager, redirect_stdout
from io import StringIO
from typing import Any
from unittest.mock import MagicMock, patch

try:
    import qwen_demo
except ModuleNotFoundError as exc:
    if exc.name not in {"sounddevice", "websockets"}:
        raise
    raise unittest.SkipTest("Install requirements-demo.txt to test the local demo") from exc


def opening_item_created(sent: list[dict[str, Any]]) -> dict[str, Any]:
    request, = [event for event in sent if event["type"] == "conversation.item.create"]
    assert request["item"]["role"] == "user"
    assert request["item"]["content"][0]["type"] == "input_text"
    return {"type": "conversation.item.created", "item": request["item"]}


class DemoTests(unittest.IsolatedAsyncioTestCase):
    async def test_speaker_mode_mutes_capture_but_headphones_keep_it_live(self) -> None:
        for kwargs, expected in (({}, "AAA="), ({"speaker_mode": False}, "AQI=")):
            with self.subTest(kwargs=kwargs):
                await self.check_capture_during_reply(kwargs, expected)

    async def check_capture_during_reply(self, kwargs, expected) -> None:
        captured = asyncio.Event()
        frames = deque()
        uploads = []

        class Socket:
            async def send(self, raw):
                event = json.loads(raw)
                if event["type"] == "input_audio_buffer.append":
                    uploads.append(event["audio"])
                    captured.set()

            async def __aiter__(self):
                yield json.dumps({"type": "session.created"})
                yield json.dumps({"type": "session.updated"})
                for event in (
                    {"type": "response.created", "response": {"id": "r1"}},
                ):
                    yield json.dumps(event)
                frames.append(b"\x01\x02")
                await asyncio.wait_for(captured.wait(), 1)
                yield json.dumps({"type": "response.done", "response": {
                    "id": "r1", "status": "completed", "output": [
                        {"type": "function_call", "name": "end_conversation", "call_id": "c1"},
                    ],
                }})
                yield json.dumps({"type": "response.audio.delta", "response_id": "r2", "delta": "AwQ="})
                yield json.dumps({"type": "response.done", "response": {"id": "r2", "status": "completed"}})

        @asynccontextmanager
        async def connect(*args, **kwargs):
            yield Socket()

        class Mic:
            @property
            def read_available(self):
                return len(frames)

            def read(self, count):
                return frames.popleft(), False

        mic = MagicMock()
        mic.__enter__.return_value = Mic()
        speaker = MagicMock()
        speaker.__enter__.return_value.latency = 0.01
        with (
            redirect_stdout(StringIO()),
            patch.object(qwen_demo, "connect", connect),
            patch.object(qwen_demo, "device_rate", side_effect=[16000, 24000]),
            patch.object(qwen_demo.sd, "RawInputStream", return_value=mic),
            patch.object(qwen_demo.sd, "RawOutputStream", return_value=speaker),
        ):
            await qwen_demo.converse("test-key", None, None, **kwargs)
        self.assertEqual(uploads, [expected])

    async def test_barge_in_discards_late_audio_and_keeps_next_reply(self) -> None:
        played = []

        async def events():
            yield {"type": "response.created", "response": {"id": "old"}}
            yield {"type": "response.audio.delta", "response_id": "old", "delta": "AQI="}
            yield {"type": "input_audio_buffer.speech_started", "item_id": "new-input"}
            yield {"type": "response.audio.delta", "response_id": "old", "delta": "AwQ="}
            yield {"type": "response.done", "response": {"id": "old", "status": "cancelled"}}
            yield {"type": "response.created", "response": {"id": "new"}}
            yield {"type": "response.audio.delta", "response_id": "new", "delta": "BQY="}

        async def play(pcm):
            played.append(pcm)

        async def send(_):
            self.fail("Qwen handles cancellation in smart_turn_v2")

        with redirect_stdout(StringIO()), self.assertRaisesRegex(qwen_demo.ProviderError, "未完成对话"):
            await qwen_demo.receive_replies(
                events(), send, asyncio.Event(), play, interrupt=lambda: played.append("interrupt"),
            )
        self.assertEqual(played, [b"\x01\x02", "interrupt", b"\x05\x06"])

    async def test_end_tool_drains_farewell_before_closing(self) -> None:
        sent = []
        played = []
        old_audio_started = asyncio.Event()
        loop = asyncio.get_running_loop()

        class Socket:
            async def send(self, raw: str) -> None:
                sent.append(json.loads(raw))

            async def __aiter__(self) -> AsyncIterator[str]:
                yield json.dumps({"type": "session.created"})
                yield json.dumps({"type": "session.updated"})
                yield json.dumps({"type": "response.created", "response": {"id": "old"}})
                yield json.dumps({"type": "response.audio.delta", "response_id": "old", "delta": "Bwg="})
                await asyncio.wait_for(old_audio_started.wait(), 1)
                for event in (
                    {"type": "input_audio_buffer.speech_started", "item_id": "u1"},
                    {"type": "response.done", "response": {"id": "old", "status": "cancelled"}},
                    {"type": "response.done", "response": {"id": "r1", "status": "completed", "output": [
                        {"type": "function_call", "name": "end_conversation", "call_id": "c1", "arguments": "{}"},
                    ]}},
                    {"type": "response.audio.delta", "response_id": "r2", "delta": "AQI="},
                    {"type": "response.audio.delta", "response_id": "r2", "delta": "AwQ="},
                    {"type": "response.done", "response": {"id": "r2", "status": "completed"}},
                ):
                    yield json.dumps(event)

        @asynccontextmanager
        async def connect(*args, **kwargs):
            yield Socket()
            played.append("closed")

        mic = MagicMock()
        mic.__enter__.return_value.read_available = 0
        speaker = MagicMock()
        speaker.__enter__.return_value.latency = 0.01
        def write(pcm):
            played.append(pcm)
            if pcm == b"\x07\x08":
                loop.call_soon_threadsafe(old_audio_started.set)

        speaker.__enter__.return_value.write.side_effect = write
        speaker.__enter__.return_value.abort.side_effect = lambda: played.append("aborted")
        speaker.__enter__.return_value.start.side_effect = lambda: played.append("restarted")
        speaker.__enter__.return_value.stop.side_effect = lambda: played.append("drained")
        with (
            patch.object(qwen_demo, "connect", connect),
            patch.object(qwen_demo, "device_rate", side_effect=[16000, 24000]),
            patch.object(qwen_demo.sd, "RawInputStream", return_value=mic),
            patch.object(qwen_demo.sd, "RawOutputStream", return_value=speaker),
        ):
            await qwen_demo.converse("test-key", None, None)

        self.assertEqual(sent[0]["session"]["turn_detection"], {"type": "smart_turn_v2"})
        self.assertEqual(sent[1]["item"]["call_id"], "c1")
        self.assertEqual(sent[2:], [{"type": "response.create"}])
        self.assertEqual(played, [b"\x07\x08", "aborted", "restarted", b"\x01\x02", b"\x03\x04", "drained", "closed"])

    async def test_opening_depends_on_server_speech_events(self) -> None:
        for speech in (None, "before_deadline", "before_confirmation"):
            with self.subTest(speech=speech):
                await self.check_opening(speech)

    async def check_opening(self, speech: str | None) -> None:
        sent = []
        played = []
        output = StringIO()
        assert_equal = self.assertEqual
        assert_greater_equal = self.assertGreaterEqual
        captured = asyncio.Event()
        opening_sent = asyncio.Event()
        greeting_sent = asyncio.Event()
        loop = asyncio.get_running_loop()
        delay = 0.05
        opening_sent_at = 0.0

        class Socket:
            async def send(self, raw: str) -> None:
                nonlocal opening_sent_at
                event = json.loads(raw)
                sent.append(event)
                if event["type"] == "input_audio_buffer.append":
                    captured.set()
                elif event["type"] == "conversation.item.create" and event["item"]["type"] == "message":
                    opening_sent_at = loop.time()
                    opening_sent.set()
                elif event["type"] == "response.create" and "response" in event:
                    greeting_sent.set()

            async def __aiter__(self) -> AsyncIterator[str]:
                yield json.dumps({"type": "session.created"})
                ready_at = loop.time()
                yield json.dumps({"type": "session.updated"})
                await asyncio.wait_for(captured.wait(), 1)
                speech_started = {"type": "input_audio_buffer.speech_started", "item_id": "u1"}
                if speech == "before_deadline":
                    yield json.dumps(speech_started)
                    await asyncio.sleep(delay)
                    assert_equal(opening_sent.is_set(), False)
                else:
                    yield json.dumps({"type": "conversation.item.ambient_audio_transcription.delta"})
                    await asyncio.wait_for(opening_sent.wait(), 1)
                    assert_greater_equal(opening_sent_at - ready_at, delay)
                    confirmation = opening_item_created(sent)
                    yield json.dumps({"type": "conversation.item.created", "item": {"id": "unrelated"}})
                    assert_equal(greeting_sent.is_set(), False)
                    if speech == "before_confirmation":
                        yield json.dumps(speech_started)
                    yield json.dumps(confirmation)
                    if speech is None:
                        await asyncio.wait_for(greeting_sent.wait(), 1)
                        yield json.dumps({"type": "response.created", "response": {"id": "greet"}})
                        yield json.dumps({"type": "response.audio_transcript.delta",
                                          "response_id": "greet", "delta": "你好"})
                        yield json.dumps({"type": "response.audio.delta", "response_id": "greet", "delta": "AQI="})
                        yield json.dumps({"type": "response.done", "response": {"id": "greet", "status": "completed"}})
                yield json.dumps({"type": "response.done", "response": {
                    "id": "r1", "status": "completed", "output": [
                        {"type": "function_call", "name": "end_conversation", "call_id": "c1", "arguments": "{}"},
                    ],
                }})
                yield json.dumps({"type": "response.audio.delta", "response_id": "r2", "delta": "AwQ="})
                yield json.dumps({"type": "response.done", "response": {"id": "r2", "status": "completed"}})

        @asynccontextmanager
        async def connect(*args, **kwargs):
            yield Socket()

        mic = MagicMock()
        mic.__enter__.return_value.read_available = 1

        def read(_):
            mic.__enter__.return_value.read_available = 0
            return b"\x01\x02", False

        mic.__enter__.return_value.read.side_effect = read
        speaker = MagicMock()
        speaker.__enter__.return_value.latency = 0.01
        speaker.__enter__.return_value.write.side_effect = lambda pcm: played.append(pcm)
        with (
            redirect_stdout(output),
            patch.object(qwen_demo, "OPENING_DELAY_SECONDS", delay),
            patch.object(qwen_demo, "connect", connect),
            patch.object(qwen_demo, "device_rate", side_effect=[16000, 24000]),
            patch.object(qwen_demo.sd, "RawInputStream", return_value=mic),
            patch.object(qwen_demo.sd, "RawOutputStream", return_value=speaker),
        ):
            await qwen_demo.converse("test-key", None, None)

        self.assertEqual(sent[0]["type"], "session.update")
        self.assertEqual(sent[1], {"type": "input_audio_buffer.append", "audio": "AQI="})
        self.assertEqual(greeting_sent.is_set(), speech is None)
        self.assertEqual(played, [b"\x01\x02", b"\x03\x04"] if speech is None else [b"\x03\x04"])
        self.assertNotIn("你：", output.getvalue())

    async def test_provider_error_includes_details_without_api_key(self) -> None:
        class Socket:
            async def __aiter__(self) -> AsyncIterator[str]:
                yield json.dumps({"type": "error", "error": {
                    "code": "invalid_value", "param": "response.create",
                    "message": "Opening request rejected (test-key)",
                }})

        @asynccontextmanager
        async def connect(*args, **kwargs):
            yield Socket()

        with (
            patch.object(qwen_demo, "connect", connect),
            patch.object(qwen_demo, "device_rate", side_effect=[16000, 24000]),
            self.assertRaisesRegex(qwen_demo.ProviderError, "invalid_value.*response.create.*Opening request rejected")
            as error,
        ):
            await qwen_demo.converse("test-key", None, None)
        self.assertNotIn("test-key", str(error.exception))

    async def test_late_user_transcript_prints_before_reply_without_delaying_audio(self) -> None:
        output = StringIO()
        played = []

        async def events():
            yield {"type": "input_audio_buffer.committed", "item_id": "u1"}
            yield {"type": "response.created", "response": {"id": "r1"}}
            yield {"type": "response.audio_transcript.delta", "response_id": "r1", "delta": "你好"}
            yield {"type": "response.audio.delta", "response_id": "r1", "delta": "AQI="}
            yield {"type": "response.done", "response": {"id": "r1", "status": "completed"}}
            self.assertEqual(played, [b"\x01\x02"])
            self.assertEqual(output.getvalue(), "")
            yield {"type": "conversation.item.input_audio_transcription.completed", "item_id": "u1", "transcript": "嗨"}

        async def play(pcm):
            played.append(pcm)

        async def send(_):
            self.fail("Unexpected client event")

        with redirect_stdout(output), self.assertRaises(qwen_demo.ProviderError):
            await qwen_demo.receive_replies(events(), send, asyncio.Event(), play)
        self.assertEqual(output.getvalue().splitlines(), ["你：嗨", "千问：你好"])
