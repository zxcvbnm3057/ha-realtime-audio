import json
import unittest
import asyncio
from collections.abc import AsyncIterator
from collections import deque
from contextlib import asynccontextmanager, redirect_stdout
from io import StringIO
from unittest.mock import MagicMock, patch

try:
    import qwen_demo
except ModuleNotFoundError as exc:
    if exc.name not in {"sounddevice", "websockets"}:
        raise
    raise unittest.SkipTest("Install requirements-demo.txt to test the local demo") from exc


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
                for event in (
                    {"type": "session.created"},
                    {"type": "session.updated"},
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
