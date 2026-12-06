"""Talk to Qwen using the local microphone and speakers."""

import argparse
from array import array
import asyncio
from base64 import b64decode, b64encode
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from getpass import getpass
import json
import math
import os
import sys
from typing import Any

import sounddevice as sd
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

URL = "wss://maas.qianwenaiapi.com/api-ws/v1/realtime?model=qwen-audio-3.1-realtime-plus"
INPUT_RATE = 16000
OUTPUT_RATE = 24000
ECHO_TAIL_SECONDS = 0.5

END_TOOL = {
    "name": "end_conversation",
    "description": "Only call when the user clearly wants to end this conversation or says goodbye.",
    "parameters": {
        "type": "object",
        "properties": {},
        "additionalProperties": False
    },
}
INSTRUCTIONS = ("Converse naturally in the user's language. If the user clearly asks to end the conversation, "
                "call end_conversation. After that tool confirms the request, speak one short goodbye "
                "in the user's language without calling any tool again.")
OPENING_ITEM_ID = "item_opening_greeting"
OPENING_DELAY_SECONDS = 5.0


class ProviderError(Exception):
    pass


@dataclass
class Reply:
    item_id: str | None
    text: list[str] = field(default_factory=list)
    audio_bytes: int = 0


class Resampler:

    def __init__(self, source: int, target: int) -> None:
        self.source = source
        self.target = target
        self.reset()

    def reset(self) -> None:
        self.remaining = self.source
        self.total = 0

    def convert(self, data: bytes) -> bytes:
        if self.source == self.target:
            return data
        output = array("h")
        for sample in array("h", data):
            width = self.target
            while width >= self.remaining:
                self.total += sample * self.remaining
                output.append(self.total // self.source)
                width -= self.remaining
                self.remaining = self.source
                self.total = 0
            self.total += sample * width
            self.remaining -= width
        return output.tobytes()


async def receive_replies(
    messages: AsyncIterator[dict[str, Any]],
    send: Callable[[dict[str, Any]], Awaitable[None]],
    mic_stopped: asyncio.Event,
    play: Callable[[bytes], Awaitable[None]],
    debug: bool = False,
    interrupt: Callable[[], None] | None = None,
) -> None:
    committed: deque[str] = deque()
    transcripts: dict[str, str] = {}
    pending: deque[Reply] = deque()
    replies: dict[str, Reply] = {}
    active_response: str | None = None
    last_audio_response: str | None = None
    interrupted: set[str] = set()

    def render(force: bool = False) -> None:
        while pending:
            reply = pending[0]
            if reply.item_id is not None and reply.item_id not in transcripts and not force:
                break
            pending.popleft()
            if reply.item_id is not None:
                text = transcripts.pop(reply.item_id, "")
                print(f"你：{text or '（转写不可用）'}", flush=True)
            if reply.text:
                print(f"千问：{''.join(reply.text)}", flush=True)

    async for event in messages:
        kind = event["type"]
        if debug and kind in {"input_audio_buffer.speech_started", "input_audio_buffer.committed", "response.created"}:
            print(f"[千问] {kind}", file=sys.stderr, flush=True)
        if kind == "input_audio_buffer.speech_started" and not mic_stopped.is_set():
            if active_response is not None:
                interrupted.add(active_response)
            if last_audio_response is not None and interrupt is not None:
                interrupt()
            last_audio_response = None
        elif kind == "input_audio_buffer.committed":
            committed.append(event["item_id"])
        elif kind == "conversation.item.input_audio_transcription.completed":
            transcripts[event["item_id"]] = event["transcript"]
            render()
        elif kind == "conversation.item.input_audio_transcription.failed":
            transcripts[event["item_id"]] = ""
            render()
        elif kind == "response.created":
            active_response = event["response"]["id"]
            replies[active_response] = Reply(committed.popleft() if committed else None)
        elif kind in ("response.audio_transcript.delta", "response.text.delta"):
            reply = replies.setdefault(event["response_id"], Reply(None))
            reply.text.append(event["delta"])
        elif kind == "response.audio_transcript.done":
            reply = replies.setdefault(event["response_id"], Reply(None))
            reply.text = [event["transcript"]]
        elif kind == "response.audio.delta":
            pcm = b64decode(event["delta"], validate=True)
            if len(pcm) % 2:
                raise ProviderError("千问返回了无效的 PCM16 音频")
            if pcm and event["response_id"] not in interrupted:
                last_audio_response = event["response_id"]
                reply = replies.setdefault(event["response_id"], Reply(None))
                if debug and not reply.audio_bytes:
                    print("[千问] 已收到首段 PCM 音频", file=sys.stderr, flush=True)
                reply.audio_bytes += len(pcm)
                await play(pcm)
        elif kind == "response.done":
            response = event["response"]
            status = response["status"]
            response_id = response["id"]
            was_interrupted = response_id in interrupted
            interrupted.discard(response_id)
            if active_response == response_id:
                active_response = None
            reply = replies.pop(response["id"], None) or Reply(committed.popleft() if committed else None)
            if debug:
                reason = (response.get("status_details") or {}).get("reason")
                print(f"[千问] {status}, PCM={reply.audio_bytes} 字节, reason={reason}", file=sys.stderr, flush=True)
            pending.append(reply)
            render()
            if not mic_stopped.is_set() and (status == "cancelled" or was_interrupted):
                if last_audio_response == response_id and interrupt is not None:
                    interrupt()
                    last_audio_response = None
                continue
            if status != "completed":
                raise ProviderError(f"千问回复未完成（{status}）")
            calls = [item for item in response.get("output", []) if item["type"] == "function_call"]
            if not calls and not reply.audio_bytes:
                print("[千问] 本轮未返回 PCM 音频", file=sys.stderr, flush=True)
            if mic_stopped.is_set():
                render(force=True)
                if not reply.audio_bytes or calls:
                    raise ProviderError("千问未返回完整的告别语音")
                return
            if calls:
                if len(calls) != 1 or calls[0]["name"] != END_TOOL["name"]:
                    raise ProviderError("千问请求了意外的工具调用")
                mic_stopped.set()
                await send({
                    "type": "conversation.item.create",
                    "item": {
                        "type": "function_call_output",
                        "call_id": calls[0]["call_id"],
                        "output": '{"ending": true, "instruction": "Say a brief audible goodbye now."}',
                    }
                })
                await send({"type": "response.create"})
    render(force=True)
    raise ProviderError("千问连接已关闭，未完成对话")


def device_rate(device: int | None, kind: str, preferred: int) -> int:
    check = sd.check_input_settings if kind == "input" else sd.check_output_settings
    try:
        check(device=device, channels=1, dtype="int16", samplerate=preferred)
    except sd.PortAudioError:
        return int(sd.query_devices(device, kind)["default_samplerate"])
    return preferred


async def converse(
    api_key: str,
    input_device: int | None,
    output_device: int | None,
    *,
    speaker_mode: bool = True,
    debug: bool = False,
) -> None:
    input_rate = device_rate(input_device, "input", INPUT_RATE)
    output_rate = device_rate(output_device, "output", OUTPUT_RATE)
    capture_rate = Resampler(input_rate, INPUT_RATE)

    async with connect(URL, additional_headers={"Authorization": f"Bearer {api_key}"}) as ws:

        generating: set[str] = set()
        opening_changed = asyncio.Event()
        opening_skipped = False

        async def messages():
            nonlocal opening_skipped
            async for frame in ws:
                message = json.loads(frame)
                if message.get("type") == "error":
                    error = message.get("error", {})
                    code = error.get("code", "unknown")
                    detail = "：".join(str(error[field]) for field in ("param", "message") if error.get(field))
                    summary = f"千问服务返回错误（{code}）" + (f"：{detail}" if detail else "")
                    raise ProviderError(summary.replace(api_key, "[已隐藏]") if api_key else summary)
                kind = message["type"]
                if kind in {"input_audio_buffer.speech_started", "input_audio_buffer.committed", "response.created"}:
                    opening_skipped = True
                    opening_changed.set()
                elif kind == "conversation.item.created" and message["item"]["id"] == OPENING_ITEM_ID:
                    opening_changed.set()
                if kind == "response.created":
                    generating.add(message["response"]["id"])
                elif kind == "response.done":
                    generating.discard(message["response"]["id"])
                yield message

        async def send(message):
            await ws.send(json.dumps(message, ensure_ascii=False))

        incoming = messages()

        async def wait_for(kind: str) -> None:
            async for event in incoming:
                if event["type"] == kind:
                    return
            raise ProviderError(f"千问连接已关闭，未收到 {kind}")

        async with asyncio.timeout(15):
            await wait_for("session.created")
            await send({
                "type": "session.update",
                "session": {
                    "modalities": ["text", "audio"],
                    "instructions": INSTRUCTIONS,
                    "voice": "longanqian",
                    "input_audio_format": "pcm",
                    "output_audio_format": "pcm",
                    "turn_detection": {
                        "type": "smart_turn_v2"
                    },
                    "tools": [{
                        "type": "function",
                        "function": END_TOOL
                    }],
                }
            })
            await wait_for("session.updated")
        loop = asyncio.get_running_loop()
        opening_deadline = loop.time() + OPENING_DELAY_SECONDS

        async def greet_if_idle() -> None:
            while not opening_changed.is_set() and loop.time() < opening_deadline:
                # Event loop timers may fire before the monotonic deadline.
                try:
                    async with asyncio.timeout_at(opening_deadline):
                        await opening_changed.wait()
                except TimeoutError:
                    continue
            if opening_skipped:
                return
            await send({
                "type": "conversation.item.create",
                "item": {
                    "id": OPENING_ITEM_ID,
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "请用中文简短打个招呼，并邀请我说话。"}],
                },
            })
            try:
                async with asyncio.timeout(15):
                    await opening_changed.wait()
            except TimeoutError as exc:
                raise ProviderError("等待千问确认开场指令超时") from exc
            if not opening_skipped:
                await send({"type": "response.create", "response": {"modalities": ["text", "audio"]}})

        with (
                sd.RawInputStream(device=input_device, samplerate=input_rate, channels=1, dtype="int16") as mic,
                sd.RawOutputStream(device=output_device, samplerate=output_rate, channels=1, dtype="int16") as speaker,
        ):
            print('可以直接说话。千问若在 5 秒内未检测到你开口，会主动问候。说“结束对话”可退出。', flush=True)
            if speaker_mode:
                print("外放模式：回复期间麦克风静音。佩戴耳机后可用 --headphones 启用打断。", flush=True)
            mic_stopped = asyncio.Event()
            playback: asyncio.Queue[bytes | None] = asyncio.Queue()
            playing = False
            mute_until = 0.0
            playback_generation = 0

            def interrupt() -> None:
                nonlocal playback_generation
                playback_generation += 1
                while not playback.empty():
                    playback.get_nowait()
                playback.put_nowait(b"")

            async def upload() -> None:
                muted = False
                while not mic_stopped.is_set():
                    frames = min(mic.read_available, input_rate // 50)
                    if frames:
                        data, overflow = mic.read(frames)
                        if overflow:
                            print("\n麦克风缓冲溢出，部分音频丢失。", file=sys.stderr)
                        mute = speaker_mode and (bool(generating) or playing or not playback.empty()
                                                 or loop.time() < mute_until)
                        if mute != muted:
                            capture_rate.reset()
                            muted = mute
                            if debug:
                                print(f"[本机] 麦克风{'静音' if muted else '恢复'}", file=sys.stderr, flush=True)
                        if mute:
                            data = bytes(len(data))
                        if pcm := capture_rate.convert(bytes(data)):
                            await send({"type": "input_audio_buffer.append", "audio": b64encode(pcm).decode("ascii")})
                    else:
                        await asyncio.sleep(0.01)

            async def play() -> None:
                nonlocal playing, mute_until
                playback_rate = Resampler(OUTPUT_RATE, output_rate)
                block = 2 * (output_rate // 50)
                while (chunk := await playback.get()) is not None:
                    if not chunk:
                        await asyncio.to_thread(speaker.abort)
                        await asyncio.to_thread(speaker.start)
                        playback_rate = Resampler(OUTPUT_RATE, output_rate)
                        continue
                    if pcm := playback_rate.convert(chunk):
                        playing = True
                        generation = playback_generation
                        for offset in range(0, len(pcm), block):
                            if generation != playback_generation:
                                break
                            underflow = await asyncio.to_thread(speaker.write, pcm[offset:offset + block])
                            if debug and underflow:
                                print("[本机] 播放缓冲欠载", file=sys.stderr, flush=True)
                        mute_until = loop.time() + speaker.latency + ECHO_TAIL_SECONDS
                        playing = False
                await asyncio.to_thread(speaker.stop)

            async def receive_and_finish() -> None:
                await receive_replies(incoming, send, mic_stopped, playback.put, debug, interrupt)
                await playback.put(None)

            try:
                async with asyncio.TaskGroup() as tasks:
                    tasks.create_task(upload())
                    tasks.create_task(receive_and_finish())
                    tasks.create_task(play())
                    tasks.create_task(greet_if_idle())
            except * (ProviderError, OSError, ValueError, sd.PortAudioError, WebSocketException) as errors:
                raise ProviderError(str(errors.exceptions[0])) from errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list-devices", action="store_true", help="list audio devices and exit")
    parser.add_argument("--input-device", type=int, help="microphone device index")
    parser.add_argument("--output-device", type=int, help="speaker device index")
    audio_mode = parser.add_mutually_exclusive_group()
    audio_mode.add_argument("--headphones",
                            dest="speaker_mode",
                            action="store_false",
                            help="enable full duplex with headphones")
    audio_mode.add_argument("--speaker-mode",
                            action="store_true",
                            help="mute input during replies to avoid speaker echo (default)")
    parser.set_defaults(speaker_mode=True)
    parser.add_argument("--debug", action="store_true", help="show audio bytes and response status")
    parser.add_argument("--test-output", action="store_true", help="play a local test tone without connecting to Qwen")
    args = parser.parse_args()
    if args.list_devices:
        print(sd.query_devices())
        return 0
    try:
        if args.test_output:
            rate = device_rate(args.output_device, "output", OUTPUT_RATE)
            tone = array("h", (int(5000 * math.sin(2 * math.pi * 440 * i / rate)) for i in range(rate // 2)))
            with sd.RawOutputStream(device=args.output_device, samplerate=rate, channels=1, dtype="int16") as speaker:
                speaker.write(tone.tobytes())
            return 0
        api_key = (os.environ.get("DASHSCOPE_API_KEY") or getpass("千问 API Key：")).strip()
        if not api_key:
            raise ValueError("请提供千问 API Key")
        input("按回车开始会话…")
        asyncio.run(
            converse(api_key, args.input_device, args.output_device, speaker_mode=args.speaker_mode, debug=args.debug))
    except KeyboardInterrupt:
        return 130
    except TimeoutError:
        print("\n会话失败：等待千问连接或会话确认超时。", file=sys.stderr)
        return 1
    except (ProviderError, OSError, EOFError, ValueError, sd.PortAudioError, WebSocketException) as exc:
        print(f"\n会话失败：{exc}", file=sys.stderr)
        return 1
    print("\n会话结束。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
