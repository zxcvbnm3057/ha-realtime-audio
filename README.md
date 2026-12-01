# Home Assistant Realtime Voice

这是面向 Home Assistant Core **2026.11.3** 的自定义集成，通过内置语音网页和独立 WebSocket 接入 `gpt-realtime` 或 `qwen-audio-3.0-realtime-plus`。

## 配置

1. 将 `custom_components/realtime_voice` 放入 HA 配置目录并重启 HA。
2. 打开 **设置 → 设备与服务 → 添加集成**，搜索 **Realtime Voice**。
3. 用单选按钮选择语音提供方，并填写 API Key、模型和音色。助手指令和回复超时是共用设置。

后续可在集成条目的菜单中选择 **重新配置**。已经保存的 API Key 可留空，切换提供方会保留原凭据和模型设置。旧配置会默认使用第一个已保存的提供方。保存后 HA 会重新加载集成并断开现有语音连接。千问使用[千问 AI 平台](https://platform.qianwenai.com/docs/developer-guides/speech/qwen-audio-realtime)的 Key。

已有的 `realtime_voice` YAML 配置会在没有集成条目时导入。看到新条目后可以删除旧 YAML 配置。

## 使用

集成加载后，从 HA 侧边栏打开 **Realtime Voice**，也可以直接访问 HA HTTPS 地址下的 `/realtime_voice`。页面仅支持语音对话，字幕用于显示转写和回复。点击「连接」即可开始。浏览器需授予麦克风权限并启用回声消除。

语音模型显示为服务设备，由 **Allow voice chat** 开关控制入口。开启时，任何可访问此入口的客户端均可使用配置的模型额度，同一时刻限一个连接。

独立语音客户端可直接连接 `/api/realtime_voice/ws`。首帧格式如下。

```json
{"type":"start","provider":"qwen","input_rate":16000,"format":"pcm_s16le","mode":"manual"}
```

收到 `ready` 后，以二进制帧发送单声道 PCM16LE。`manual` 模式用 `{"type":"commit"}` 提交一轮；`vad` 和千问专用的 `smart_turn_v2` 持续发送真实采集音频，由模型判断轮次。回复音频以二进制 PCM16LE 帧返回，采样率见 `ready.output_rate`。同一连接内保留模型上下文。自定义客户端应在收到 `clear_audio` 后清空本机播放缓冲，并在采集设备侧启用回声消除。字幕可用 `input_committed` 和 `user_text` 的 `item_id` 配对，助手字幕按 `response_id` 汇总。

`conversation_idle_seconds` 默认 60 秒，从连接就绪开始计时，每段非空模型回复音频刷新时限。到期时服务端发送 `model_reply_timeout` 并结束 WebSocket 会话。

### Assist 文字模型

在 **重新配置 → Assist 文字模型** 中填写提供方、模型和 API Key，并按需选择 HA 已注册的 AI 工具集。保存后，在 **设置 → 语音助手** 中选择 **Realtime Voice Text** 作为对话代理。该模型注册为一个服务设备和一个 `conversation` 实体，可在 HA 中启停此实体。其他集成注册的 MCP 工具可通过 HA 的 AI 工具集选用。

## 外部 MCP 工具

打开 **重新配置 → 添加或替换 MCP 服务器**。第一页按所选认证方式显示连接字段。连接测试和工具发现成功后，第二页勾选允许调用的工具。第三页填写服务器名称并保存。使用已有名称会替换对应配置。HA 执行工具，并将结果交给模型生成回复。

直连支持 `streamable_http`（默认）和 `sse`。认证支持 `none`、`bearer`、`api_key` 和 `basic`。带凭据的直连端点使用 HTTPS。

OAuth 服务先在 HA 的「设备与服务」中添加 [Model Context Protocol Client](https://www.home-assistant.io/integrations/mcp/) 并完成授权。随后在插件中选择 `ha_api`，将 HA 注册的 MCP 工具集 ID 填入端点。手动添加的集成使用 `mcp-<配置条目 ID>`。HA 负责令牌刷新和重新授权。

每个语音 MCP 服务显示为语音模型的子设备，包含连通性诊断和 **Allow unauthenticated voice calls** 开关。开关默认关闭，替换服务器配置后也需要重新开启。开启后，免认证语音会话可使用服务器的凭据调用已勾选的工具。关闭会结束现有语音连接。连通性诊断检查所选工具是否可用。使用本机 HA MCP Server 时，可选择其 **Device control** HTTPS 地址和相应凭据。[HA MCP Server 文档](https://www.home-assistant.io/integrations/mcp_server/)

## 原生 Assist 兼容性

HA 官方 App 的原生 Assist 按钮和现有 Assist 卫星仍使用各自的 Assist 管线。移动设备可以用浏览器打开插件网页，App 或卫星要直接使用插件语音流则需要接入上述 WebSocket。HA 的官方会话音频接口可跟踪 [Core #188283](https://github.com/home-assistant/core/pull/188283)。

## 千问本地语音 Demo

`qwen_demo.py` 可单独复制运行。需要 Python 3.11+、`sounddevice` 和 `websockets`，无需安装 Home Assistant 或复制 `custom_components`。在项目目录打开 PowerShell，运行：

```powershell
conda activate homeassistant
python -m pip install -r .\requirements-demo.txt
python .\qwen_demo.py
```

如果没有设置 `DASHSCOPE_API_KEY`，程序会提示隐藏输入 API Key。按一次回车后，`smart_turn_v2` 自动判断谁该说话。可以先告诉千问一个昵称，再问「我刚才让你叫我什么」来测试多轮上下文。说「结束对话」后，千问可调用 `end_conversation`。程序随后停止上传麦克风音频，播放完告别语再退出。

默认使用系统输入和输出设备。运行 `python .\qwen_demo.py --list-devices` 可查看设备编号，然后用 `--input-device` 和 `--output-device` 选择设备。使用耳机可减少扬声器回声触发语音检测。

默认使用外放模式：回复生成、播放和尾音期间不上传有效录音，避免把模型的声音当作新输入。戴耳机后可加 `--headphones` 开启全双工打断；`smart_turn_v2` 识别到插话时会清空旧回复的播放队列。若无声，可用 `--test-output` 播放本地测试音，或用 `--debug` 查看音频状态。详见[千问 S2S 与回声处理笔记](docs/qwen-s2s-notes.md)。
