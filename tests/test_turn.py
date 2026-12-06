import asyncio
import importlib
from pathlib import Path
import sys
from types import ModuleType
import unittest
from unittest.mock import patch

package = ModuleType("rose_assistant_test")
package.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components" / "rose_assistant")]
sys.modules[package.__name__] = package
providers = importlib.import_module(f"{package.__name__}.providers")
bridge = importlib.import_module(f"{package.__name__}.bridge")


class ModelEndpointTests(unittest.TestCase):
    def test_independent_model_endpoints_keep_query_and_use_configured_model(self):
        first = providers.QwenRealtime(providers.Settings(
            "key1", "model-a", "voice", "wss://one.example/ws?region=local&model=old",
        ))
        second = providers.QwenRealtime(providers.Settings(
            "key2", "model-b", "voice", "wss://two.example/ws",
        ))
        self.assertEqual(first.url, "wss://one.example/ws?region=local&model=model-a")
        self.assertEqual(second.url, "wss://two.example/ws?model=model-b")


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_speech_activity_uses_turn_events_and_first_audio(self):
        activity = []
        finished = asyncio.Event()

        async def upstream():
            yield {"type": "input_audio_buffer.speech_started"}
            yield {"type": "input_audio_buffer.speech_started"}
            yield {"type": "input_audio_buffer.speech_stopped"}
            yield {"type": "response.created", "response": {"id": "text-only"}}
            yield {"type": "response.done", "response": {"id": "text-only", "status": "completed"}}
            yield {"type": "response.created", "response": {"id": "spoken"}}
            for _ in range(2):
                yield {"type": "response.audio.delta", "response_id": "spoken", "delta": "AQI="}
            yield {"type": "response.done", "response": {"id": "spoken", "status": "completed"}}
            await asyncio.Future()

        async def incoming():
            await finished.wait()
            for message in ():
                yield message

        async def ignore(_):
            pass

        async def notify(message):
            if message["type"] == "turn_done" and message["response_id"] == "spoken":
                finished.set()

        provider = providers.QwenRealtime(providers.Settings("test", "qwen", "voice"))
        session = providers.RealtimeSession(provider, ignore, upstream())
        await asyncio.wait_for(bridge.VoiceBridge(session, 16000, "smart_turn_v2").run(
            incoming(), notify, ignore, ignore, 1, on_speech_started=activity.append,
        ), 2)
        self.assertEqual(activity, ["user_speech_started", "model_speech_started"])

    async def test_idle_deadline_starts_after_playback_ack_and_yields_to_new_turn(self):
        for followup in (None, "committed", "invalid"):
            with self.subTest(followup=followup):
                await self.check_playback_idle(followup)

    async def check_playback_idle(self, followup):
        events = asyncio.Queue()
        done = asyncio.Event()
        followup_committed = asyncio.Event()
        session_idle = asyncio.Event()

        async def upstream():
            yield {"type": "response.audio.delta", "response_id": "r1", "delta": "AQI="}
            yield {"type": "response.done", "response": {"id": "r1", "status": "completed"}}
            while True:
                yield await events.get()

        async def incoming():
            await done.wait()
            yield {"type": "playback_finished", "response_id": "stale"}
            await asyncio.sleep(0.06)
            self.assertFalse(session_idle.is_set())
            yield {"type": "playback_finished", "response_id": "r1"}
            if followup:
                events.put_nowait({"type": "input_audio_buffer.speech_started"})
                if followup == "invalid":
                    await asyncio.sleep(0.06)
                    self.assertFalse(session_idle.is_set())
                    events.put_nowait({"type": "input_audio_buffer.speech_stopped", "reason": "turn_invalid", "item_id": "turn"})
                    await asyncio.Future()
                events.put_nowait({"type": "input_audio_buffer.committed", "item_id": "turn"})
                await followup_committed.wait()
                await asyncio.sleep(0.06)
                self.assertFalse(session_idle.is_set())
            else:
                await asyncio.Future()

        async def notify(message):
            if message["type"] == "turn_done":
                self.assertTrue(message["playback_ack"])
                done.set()
            elif message["type"] == "session_idle":
                session_idle.set()
            elif message["type"] == "input_committed":
                followup_committed.set()

        async def ignore(_):
            pass

        provider = providers.QwenRealtime(providers.Settings("test", "qwen", "voice"))
        session = providers.RealtimeSession(provider, ignore, upstream())
        await asyncio.wait_for(bridge.VoiceBridge(session, 16000, "smart_turn_v2").run(
            incoming(), notify, ignore, ignore, 1, playback_idle_ms=30,
        ), 2)
        self.assertEqual(session_idle.is_set(), followup != "committed")

    async def test_qwen_opening_waits_for_deadline_and_server_confirmation(self):
        for scenario in ("idle", "speech", "speech_before_confirmation", "disabled", "manual"):
            with self.subTest(scenario=scenario):
                await self.check_qwen_opening(scenario)

    async def check_qwen_opening(self, scenario):
        sent = []
        events = asyncio.Queue()
        received = asyncio.Event()
        loop = asyncio.get_running_loop()
        delay_ms = 35
        started = loop.time()
        speech = {"type": "input_audio_buffer.speech_started"}

        async def upstream():
            while True:
                yield await events.get()

        async def send(message):
            sent.append(message["type"])
            if message["type"] == "input_audio_buffer.append" and scenario == "speech":
                events.put_nowait(speech)
            if message["type"] == "conversation.item.create":
                self.assertGreaterEqual(loop.time() - started, delay_ms / 1000)
                events.put_nowait({"type": "conversation.item.created", "item": {"id": "unrelated"}})
                if scenario == "speech_before_confirmation":
                    events.put_nowait(speech)
                events.put_nowait({"type": "conversation.item.created", "item": message["item"]})
            if message["type"] == "response.create":
                self.assertEqual(message["response"]["modalities"], ["text", "audio"])
                events.put_nowait({"type": "response.audio.delta", "response_id": "greeting", "delta": "AQI="})

        async def incoming():
            yield b"\x01\x02"
            if scenario == "idle":
                await asyncio.wait_for(received.wait(), 1)
            else:
                await asyncio.sleep(0.12)

        async def audio(data):
            self.assertEqual(data, b"\x01\x02")
            received.set()

        async def notify(_):
            pass

        provider = providers.QwenRealtime(providers.Settings("test", "qwen", "voice"))
        session = providers.RealtimeSession(provider, send, upstream())
        mode = "manual" if scenario == "manual" else "smart_turn_v2"
        await bridge.VoiceBridge(session, 16000, mode).run(
            incoming(), notify, audio, notify, 1, opening_delay_ms=0 if scenario == "disabled" else delay_ms,
        )
        expected = ["input_audio_buffer.append"]
        if scenario in ("idle", "speech_before_confirmation"):
            expected.append("conversation.item.create")
        if scenario == "idle":
            expected.append("response.create")
        self.assertEqual(sent, expected)

    async def test_structured_end_call_closes_without_model_follow_up(self):
        ending = asyncio.Event()
        output = []

        async def incoming():
            await ending.wait()
            yield b"\x01\x02"
            yield {"type": "playback_finished"}

        async def upstream():
            yield {"type": "response.audio_transcript.delta", "response_id": "r1", "delta": '<invoke name="climate.turn_on">{}</invoke>'}
            yield {"type": "response.function_call_arguments.done", "response_id": "r1", "call_id": "c1",
                   "name": "end_conversation", "arguments": "{}"}
            yield {"type": "response.done", "response": {"id": "r1", "status": "completed", "output": []}}
            await asyncio.Event().wait()

        async def record(message):
            output.append(message)
            if isinstance(message, dict) and message["type"] == "session_ending":
                ending.set()

        async def unexpected(_):
            self.fail("No external tool should run")

        provider = providers.QwenRealtime(providers.Settings("test", "qwen", "voice"))
        self.assertEqual(provider.session("test", [bridge.END_TOOL], "smart_turn_v2")["tools"], [
            {"type": "function", "function": bridge.END_TOOL},
        ])
        session = providers.RealtimeSession(provider, record, upstream())
        await bridge.VoiceBridge(session, 16000, "smart_turn_v2").run(incoming(), record, record, unexpected, 1)
        self.assertEqual(
            [item["type"] for item in output
             if isinstance(item, dict) and item["type"] in ("conversation.item.create", "response.create")],
            [],
        )
        self.assertLess(output.index({"type": "session_ending"}), output.index({"type": "session_ended"}))
        self.assertTrue(ending.is_set())
        self.assertNotIn(b"\x01\x02", output)

    async def test_openai_barge_in_truncates_to_client_playback_position(self):
        interrupted = asyncio.Event()
        truncated = asyncio.Event()
        pcm = b"\0\0" * 2400
        output = []

        async def incoming():
            await interrupted.wait()
            yield {"type": "playback_interrupted", "item_id": "audio1", "content_index": 0, "audio_end_ms": 24}
            await truncated.wait()

        async def upstream():
            yield {"type": "response.created", "response": {"id": "r1"}}
            yield {"type": "response.output_audio.delta", "response_id": "r1", "item_id": "audio1",
                   "content_index": 0, "delta": providers.b64encode(pcm).decode("ascii")}
            yield {"type": "input_audio_buffer.speech_started"}
            await asyncio.Event().wait()

        async def record(message):
            output.append(message)
            if isinstance(message, dict) and message["type"] == "clear_audio":
                interrupted.set()
            if isinstance(message, dict) and message["type"] == "conversation.item.truncate":
                truncated.set()

        provider = providers.OpenAIRealtime(providers.Settings("test", "gpt-realtime", "marin"))
        session = providers.RealtimeSession(provider, record, upstream())
        await bridge.VoiceBridge(session, 24000, "vad").run(incoming(), record, record, record, 1)
        self.assertIn({"type": "audio_item", "item_id": "audio1", "content_index": 0}, output)
        self.assertIn({"type": "clear_audio", "item_id": "audio1", "content_index": 0, "duration_ms": 100}, output)
        self.assertIn({"type": "conversation.item.truncate", "item_id": "audio1",
                       "content_index": 0, "audio_end_ms": 24}, output)

    async def test_barge_in_clears_playback_without_discarding_next_reply(self):
        finished = asyncio.Event()
        output = []

        async def incoming():
            yield b"\0\0"
            await finished.wait()

        async def upstream():
            for event in (
                {"type": "conversation.item.input_audio_transcription.delta", "item_id": "u1", "text": "he", "stash": "llo"},
                {"type": "input_audio_buffer.committed", "item_id": "u1"},
                {"type": "response.created", "response": {"id": "old"}},
                {"type": "response.audio.delta", "response_id": "old", "delta": "AQI="},
                {"type": "input_audio_buffer.speech_started"},
                {"type": "response.created", "response": {"id": "new"}},
                {"type": "response.audio.delta", "response_id": "new", "delta": "AwQ="},
                {"type": "response.audio.delta", "response_id": "old", "delta": "BQY="},
                {"type": "response.done", "response": {"id": "old", "status": "cancelled"}},
                {"type": "conversation.item.input_audio_transcription.completed", "item_id": "u1", "transcript": "hello"},
            ):
                yield event
            finished.set()
            await asyncio.Event().wait()

        async def record(message):
            output.append(message)

        async def unexpected(_):
            self.fail("Unexpected tool call")

        provider = providers.QwenRealtime(providers.Settings("test", "qwen", "voice"))
        session = providers.RealtimeSession(provider, record, upstream())
        await bridge.VoiceBridge(session, 16000, "smart_turn_v2").run(
            incoming(), record, record, unexpected, 5,
        )
        self.assertEqual(
            [x for x in output if isinstance(x, bytes) or x["type"] == "clear_audio"],
            [b"\x01\x02", {"type": "clear_audio"}, b"\x03\x04"],
        )
        self.assertIn({"type": "input_committed", "item_id": "u1"}, output)
        self.assertLess(output.index({"type": "user_text_partial", "text": "hello", "response_id": "", "item_id": "u1"}),
                        output.index({"type": "input_committed", "item_id": "u1"}))
        self.assertIn({"type": "user_text", "text": "hello", "response_id": "", "item_id": "u1"}, output)

    async def test_input_and_text_do_not_extend_model_deadline(self):
        async def incoming():
            yield b"\0\0" * 1600
            yield {"type": "commit"}
            await asyncio.Event().wait()

        async def upstream():
            yield {"type": "response.audio_transcript.delta", "response_id": "r", "delta": "hi"}
            await asyncio.Event().wait()

        sent = []

        async def record(message):
            sent.append(message)

        provider = providers.QwenRealtime(providers.Settings("test", "qwen", "voice"))
        session = providers.RealtimeSession(provider, record, upstream())
        with self.assertRaisesRegex(providers.ProviderError, "model_reply_timeout"):
            await bridge.VoiceBridge(session, 16000, "manual").run(
                incoming(), record, record, record, 0.05,
            )
        self.assertIn({"type": "response.create"}, sent)

    async def test_reply_audio_extends_deadline_and_tool_result_uses_same_session(self):
        finished = asyncio.Event()
        deadlines = []
        timeout_at = asyncio.timeout_at

        def record_timeout(deadline):
            timeout = timeout_at(deadline)
            reschedule = timeout.reschedule

            def record_reschedule(new_deadline):
                deadlines.append(new_deadline)
                reschedule(new_deadline)

            timeout.reschedule = record_reschedule
            return timeout

        async def incoming():
            yield b"\x00\x00"
            await finished.wait()

        async def upstream():
            yield {"type": "response.done", "response": {"id": "r1", "status": "completed", "output": [
                {"type": "function_call", "call_id": "c1", "name": "lamp", "arguments": "{}"},
            ]}}
            yield {"type": "response.output_audio.delta", "response_id": "r2", "delta": "AQI="}
            yield {"type": "response.output_audio.delta", "response_id": "r2", "delta": "AwQ="}
            finished.set()
            await asyncio.Event().wait()

        sent = []

        async def record(message):
            sent.append(message)

        async def call_tool(call):
            self.assertEqual(call.name, "lamp")
            return {"ok": True}

        provider = providers.OpenAIRealtime(providers.Settings("test", "gpt-realtime", "marin"))
        session = providers.RealtimeSession(provider, record, upstream())
        with patch.object(asyncio, "timeout_at", record_timeout):
            await bridge.VoiceBridge(session, 16000, "manual").run(
                incoming(), record, record, call_tool, 5,
            )
        self.assertEqual(len(deadlines), 3)
        self.assertGreaterEqual(deadlines[2], deadlines[1])
        self.assertGreaterEqual(deadlines[1], deadlines[0])
        self.assertEqual(sent[0], {"type": "input_audio_buffer.append", "audio": "AAA="})
        self.assertEqual(sent[1], {"type": "tool_result", "name": "lamp", "ok": True})
        self.assertEqual(sent[2], {"type": "response_done", "response_id": "r1"})
        self.assertEqual(sent[3], {"type": "conversation.item.create", "item": {
            "type": "function_call_output", "call_id": "c1", "output": '{"ok": true}',
        }})
        self.assertEqual(sent[4:], [
            {"type": "response.create"},
            b"\x01\x02", b"\x03\x04",
        ])
