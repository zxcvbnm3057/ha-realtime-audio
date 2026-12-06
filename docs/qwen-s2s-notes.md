# 千问语音到语音：选型与 Demo 笔记

## 官方选型页

[语音到语音模型](https://platform.qianwenai.com/docs/developer-guides/speech/s2s-models)比较了端到端 S2S 与 ASR → LLM → TTS。前者适合低延迟交互并保留语气等音频信息，后者适合分别选型。实时场景使用流式 API，文件场景走 HTTP；具体传输支持按型号查阅。

- 语音助手和语义 VAD：选型页推荐 Qwen-Audio 3.1 Realtime Plus；低成本用 Flash。当前 Demo 保持 3.0 Realtime Plus，仍支持语义轮次和 Function Calling，不因回声问题更换模型。
- 工具运行时仍要对话，可考察 Qwen-Audio Live；需要视觉输入可考察 Omni Realtime；实时翻译或离线配音应参考 Livetranslate。选型页区分翻译语种和实际支持语音输出的语种。思考模式不生成语音。

## 当前 WebSocket Demo

依据 [Realtime 指南及官方示例](https://platform.qianwenai.com/docs/developer-guides/speech/qwen-audio-realtime)、[接入流程](https://platform.qianwenai.com/docs/api-reference/qwen-audio-realtime/websocket-access)及[服务端事件](https://platform.qianwenai.com/docs/api-reference/qwen-audio-realtime/server-events)：

- 上行是 16 kHz 单声道 PCM16，经 `input_audio_buffer.append` 发送；下行是 24 kHz 单声道 PCM16，从 `response.audio.delta` 解码后只用于播放。输入转写与输出字幕分别来自不同事件，且可能交错到达。
- 本地 Demo 收到 `session.updated` 后开始上传麦克风音频并计时 5 秒。是否开口以千问 `smart_turn_v2` 返回的 `input_audio_buffer.speech_started` 为准，不在本地检测。到期仍无用户轮次或模型回复时才写入开场文字；确认对话项后，如果仍未收到开口事件，再用 `response.create` 请求一次语音问候。
- `smart_turn_v2` 判断是否形成有效轮次，过滤部分附和；不是声学回声消除（AEC）。说话人增强可通过预录音引导模型关注目标说话人，同样不能替代 AEC。
- 官方示例有两条不同策略：外放时在回复生成和播放期间抑制麦克风，关闭语音打断；耳机隔离声路后，才保持收音并允许打断。外放全双工需要额外的 AEC，例如采用提供 AEC 的媒体客户端，而不是仅打开 `smart_turn_v2`。
- 结束工具应先回传工具结果，等待最后一次生成和本地播放结束，再关闭 WebSocket。`response.done` 不是扬声器播放完成事件。

## 本次问题与复测

截图中模型回复随后出现在输入转写中，与麦克风拾取外放或选中回环输入相符；截图无法区分这两条物理路径。Demo 和 HA 网页都不应把回复 PCM 直接作为录音上传。HA 网页必须让浏览器输入设备的 `echoCancellation` 处理回声，持续上传真实采集帧；不能用静音帧替代输入，也不能把捕获节点连接到 `AudioContext.destination`。测试外放时选择物理麦克风，避免立体声混音或虚拟回环设备。
