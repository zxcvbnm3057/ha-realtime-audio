# Rose Assistant

这是面向 Home Assistant Core **2026.11.3** 的自定义集成，通过内置语音网页和独立 WebSocket 接入 `gpt-realtime` 或 `qwen-audio-3.0-realtime-plus`，也可作为文字对话代理使用。

## 配置

1. 将 `custom_components/rose_assistant` 放入 HA 配置目录并重启 HA。
2. 打开 **设置 → 设备与服务 → 添加集成**，搜索 **Rose Assistant**。
3. 选择通讯类型。文字模型直接填写完整 HTTPS 地址、密钥和模型 ID；语音模型仍需选择厂商，WebSocket 地址留空时使用厂商默认值。模型显示名和服务别名均可选。

后续可在各模型服务的菜单中选择 **重新配置**。通讯类型、接口地址和语音厂商（如适用）不变时，API Key 留空可保留原值。重新加载只会断开该模型的语音连接。旧版配置升级时会拆分为独立模型服务，原有 MCP 配置保留在原先启用的语音模型下。

已有的 `rose_assistant` YAML 配置会在没有集成条目时导入。看到新条目后可以删除旧 YAML 配置。

## 升级到 0.2.0

集成已更名为 **Rose Assistant**，domain 由 `realtime_voice` 改为 `rose_assistant`。旧配置条目无法自动迁移，请在「设备与服务」中删除原 **Realtime Voice** 条目并重新添加，MCP 服务器需要重新创建。YAML 键名、页面地址和接口路径也随之变化：`/realtime_voice` → `/rose_assistant`，`/api/realtime_voice/status|ws` → `/api/rose_assistant/status|ws`。

## 使用

集成加载后，从 HA 侧边栏打开 **Rose Assistant**，也可以直接访问 HA HTTPS 地址下的 `/rose_assistant`。页面仅支持语音对话，字幕用于显示转写和回复。点击「连接」即可开始。浏览器需授予麦克风权限并启用回声消除。

如果网页提示麦克风需要安全连接，请使用浏览器信任的 HTTPS 地址。以普通 `http://` 访问 HA 局域网 IP 时，浏览器通常不会提供 `getUserMedia`。如果内嵌页面无法访问麦克风，可在系统浏览器直接打开 `/rose_assistant` 并检查站点权限。

语音模型显示为服务设备，由 **Allow voice chat** 开关控制入口。开启时，任何可访问此入口的客户端均可使用配置的模型额度，并调用 HA 内置的 Assist **Device control** 工具，包括查询和控制已向 Assist 暴露的设备。同一时刻限一个连接。

语音模型的提示词可在语音页的 **调试助手提示词** 中现场读取和保存，也可在模型服务的 **重新配置 → 助手指令** 中编辑，两者都支持多行输入。保存后模型会重新加载并结束当前语音连接，新连接使用更新后的提示词。

重新配置语音或文字模型时，密钥留空会保留原值，填写新密钥才会替换。首次添加时仍需填写密钥；如果修改了接口地址，请确认新接口可信，再沿用原密钥。

网页在连接前选择语音模型。独立客户端可从 `GET /api/rose_assistant/status` 获取 `models` 列表，再直连 `/api/rose_assistant/ws`。第三方集成的接入细节见 [语音流 API](docs/voice-stream-api.md)，包括帧格式、事件字段、时序和错误码。首帧示例如下。

```json
{"type":"start","model_id":"<models 中的 id>","input_rate":16000,"format":"pcm_s16le","mode":"manual"}
```

收到 `ready` 后，以二进制帧发送单声道 PCM16LE。`manual` 模式用 `{"type":"commit"}` 提交一轮；`vad` 和千问专用的 `smart_turn_v2` 持续发送真实采集音频，由模型判断轮次。回复音频以二进制 PCM16LE 帧返回，采样率见 `ready.output_rate`。同一连接内保留模型上下文。自定义客户端应在收到 `clear_audio` 后清空本机播放缓冲，并在采集设备侧启用回声消除。字幕可用 `input_committed` 和 `user_text` 的 `item_id` 配对，助手字幕按 `response_id` 汇总。

千问的输入转写在说话时通过 `user_text_partial` 更新，随后用 `user_text` 替换为最终字幕。被语义轮次判定无效的临时字幕通过 `user_text_discard` 移除。

千问语音设备的 **配置** 区域中，与 **Allow voice chat** 同组的 **开场问候等待时间** 默认是 `5000 ms`，可按 `1 ms` 调整，`0` 为关闭。新建 `smart_turn_v2` 会话使用保存的值；等待期间持续上传音频，千问检测到用户开口后会取消问候。手动模式和 OpenAI 不受影响。

`conversation_idle_seconds` 默认 60 秒，从连接就绪开始计时，每段非空模型回复音频刷新时限。到期时服务端发送 `model_reply_timeout` 并结束 WebSocket 会话。开场等待时间应短于这个超时，并为模型生成语音留出余量。

Home Assistant 的模型设备页 Activity 会记录语音对话开始、用户开始说话、模型开始说话和对话结束。每条记录带有 Home Assistant 的事件时间，同一条连接共用一个六位对话 ID。用户开口时间来自上游的轮次开始事件，模型开口时间取该回复首段音频到达 Rose Assistant 的时间。开启该模型的「在活动记录中显示转写」后，Activity 也会保存用户的最终转写和模型的回复转写。开关默认关闭，关闭后已经写入的历史转写会继续保留，直到 Home Assistant 清理历史记录。

在自带语音网页的「提示词与语音设置」中，可为所选模型设置自动轮次模式、开场问候等待时间和播放后空闲断开时间。自动轮次默认让 Qwen 使用 Smart Turn V2，OpenAI 使用服务端 VAD。两个时间也可在 HA 的模型设备页调整（开场问候仅适用于 Qwen 的 Smart Turn V2）。开场等待默认 5000 毫秒，播放后空闲断开默认 10000 毫秒，任一设置为 0 会关闭对应行为。播放后倒计时从客户端确认该轮音频播完时开始。网页保存的设置在下次连接时生效。

语音模型默认加载与文本模型选择 **Device control** 时相同的 HA Assist 内置工具集。外部 MCP 是可选扩展，可通过相应子设备的 **Allow unauthenticated voice calls** 开关启用，开启后需重新连接语音页。页面显示发送给模型的工具名、MCP 加载状态和结构化调用的执行状态。只有协议层的函数调用事件可以触发工具，字幕中的 `<invoke>` 或 `<function>` 只是模型输出。

任务完成并经用户确认，或用户明确要求结束时，模型会调用内置 `end_conversation` 工具。该调用不再把结果回传给模型，也没有告别轮：服务端直接发送 `session_ending` 和 `session_ended`，页面停止录音，播完已缓存的音频后发送 `{"type":"playback_finished"}`，服务端随即关闭连接。

OpenAI Realtime 被打断时，网页会报告实际播放进度，以便服务端从对话上下文裁掉未播出的音频。自定义客户端可在带音频项信息的 `clear_audio` 后发送 `playback_interrupted`，包含 `item_id`、`content_index` 和已播放的 `audio_end_ms`。

### Assist 文字模型

添加集成时选择 **Responses** 或 **Chat Completions**，不需要选择厂商。插件将密钥作为 Bearer Token，直接向填写的完整地址发送请求，不追加路径。保存后，在 **设置 → 语音助手** 中选择对应模型的 `conversation` 实体作为对话代理，并按需配置 HA AI 工具集。

两种协议每次请求都发送当前 HA 会话保留的聊天记录，包括用户消息、助手回复及工具调用和结果。Responses 在 `input` 中携带完整历史，有上一次响应 ID 时同时发送 `previous_response_id`。`store` 及两种上下文如何合并由服务端决定。

| 协议 | 完整地址示例 |
| --- | --- |
| Chat Completions | `https://api.deepseek.com/chat/completions` |
| Responses | `https://api.openai.com/v1/responses` |
| Responses | `https://maas.qianwenaiapi.com/compatible-mode/v1/responses` |

使用 DeepSeek 工具调用时，请开启「关闭思考（仅 DeepSeek 兼容接口）」。其他接口默认不发送此扩展参数。旧版文本配置在升级时转换为完整请求地址，已经保存的自定义完整地址保持不变。如果请求失败，请查看 HA 日志中的 `protocol` 和 `reason`。

## 外部 MCP 工具

在语音模型服务下点击 **添加 MCP**。第一页填写连接信息，第二页勾选发现的工具，第三页填写名称。现有连接通过对应 MCP 子条目的 **编辑 MCP** 或 **删除** 管理。原生实体编辑器仍只编辑实体的名称、图标等属性；MCP 地址和认证在子条目中编辑。

直连支持 `streamable_http`（默认）和 `sse`。认证支持 `none`、`bearer`、`api_key` 和 `basic`。带凭据的直连端点使用 HTTPS。

OAuth 服务先在 HA 的「设备与服务」中添加 [Model Context Protocol Client](https://www.home-assistant.io/integrations/mcp/) 并完成授权。随后在插件中选择 `ha_api`，将 HA 注册的 MCP 工具集 ID 填入端点。手动添加的集成使用 `mcp-<配置条目 ID>`。HA 负责令牌刷新和重新授权。

每个 MCP 子条目拥有独立的服务设备，关联到语音模型设备，并包含连通性诊断和 **Allow unauthenticated voice calls** 开关。开关默认关闭，编辑服务器配置后也需要重新开启。开启后，免认证语音会话可使用服务器的凭据调用已勾选的工具。关闭会结束该模型的语音连接。连通性诊断检查所选工具是否可用。使用本机 HA MCP Server 时，可选择其 **Device control** HTTPS 地址和相应凭据。[HA MCP Server 文档](https://www.home-assistant.io/integrations/mcp_server/)

## 原生 Assist 兼容性

HA 官方 App 的原生 Assist 按钮和现有 Assist 卫星仍使用各自的 Assist 管线。移动设备可以用浏览器打开插件网页，App 或卫星要直接使用插件语音流则需要接入上述 WebSocket。HA 的官方会话音频接口可跟踪 [Core #188283](https://github.com/home-assistant/core/pull/188283)。

## 千问本地语音 Demo

`qwen_demo.py` 可单独复制运行。需要 Python 3.11+、`sounddevice` 和 `websockets`，无需安装 Home Assistant 或复制 `custom_components`。在项目目录打开 PowerShell，运行：

```powershell
conda activate homeassistant
python -m pip install -r .\requirements-demo.txt
python .\qwen_demo.py
```

如果没有设置 `DASHSCOPE_API_KEY`，程序会提示隐藏输入 API Key。按回车建立会话后可以直接说话；如果会话就绪后的 5 秒内千问的 `smart_turn_v2` 没有报告用户开口，程序会请求千问主动问候一次。可以先告诉千问一个昵称，再问「我刚才让你叫我什么」来测试多轮上下文。说「结束对话」后，千问可调用 `end_conversation`。程序随后停止上传麦克风音频，播放完告别语再退出。

默认使用系统输入和输出设备。运行 `python .\qwen_demo.py --list-devices` 可查看设备编号，然后用 `--input-device` 和 `--output-device` 选择设备。使用耳机可减少扬声器回声触发语音检测。

默认使用外放模式：回复生成、播放和尾音期间不上传有效录音，避免把模型的声音当作新输入。戴耳机后可加 `--headphones` 开启全双工打断；`smart_turn_v2` 识别到插话时会清空旧回复的播放队列。若无声，可用 `--test-output` 播放本地测试音，或用 `--debug` 查看音频状态。详见[千问 S2S 与回声处理笔记](docs/qwen-s2s-notes.md)。
