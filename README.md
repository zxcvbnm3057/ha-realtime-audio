# Home Assistant Realtime Voice

这是面向 Home Assistant Core **2026.11.3** 的自定义集成，通过内置语音网页和独立 WebSocket 接入 `gpt-realtime` 或 `qwen-audio-3.0-realtime-plus`。

## 配置

1. 将 `custom_components/realtime_voice` 放入 HA 配置目录并重启 HA。
2. 打开 **设置 → 设备与服务 → 添加集成**，搜索 **Realtime Voice**。
3. 用单选按钮选择当前提供方，填写显示的 API Key、模型和音色。切换提供方后会显示对应字段。助手指令、设备控制和回复超时是共用设置。

后续可在集成条目的菜单中选择 **重新配置**。已经保存的 API Key 可留空，切换提供方会保留原凭据和模型设置。旧配置会默认使用第一个已保存的提供方。保存后 HA 会重新加载集成并断开现有语音连接。千问使用[千问 AI 平台](https://platform.qianwenai.com/docs/developer-guides/speech/qwen-audio-realtime)的 Key。

已有的 `realtime_voice` YAML 配置会在没有集成条目时导入。看到新条目后可以删除旧 YAML 配置。

## 使用

集成条目加载成功后，可从配置完成提示或「重新配置」菜单打开语音聊天，也可直接在 HA 的 HTTPS 地址后加 `/realtime_voice`。输入 HA 管理员访问令牌，点击「获取模型」，选择对话模式后连接。自动轮次由模型判断说话边界，检测到插话后网页会停止播放旧回复；手动提交模式使用「开始说话」和「结束说话」提交一轮。「断开」会结束会话。网页要求浏览器在麦克风采集时启用回声消除，并直接上传处理后的 PCM 帧。浏览器无法确认回声消除已启用时，网页会提示错误。

自定义客户端可用 HA 管理员 Bearer 令牌 `POST /api/realtime_voice/ticket`，再连接返回的短时签名 WebSocket URL。也可直接连接 `/api/realtime_voice/ws` 并传入 HA 管理员 Bearer 令牌。首帧示例：

```json
{"type":"start","provider":"qwen","input_rate":16000,"format":"pcm_s16le","mode":"manual"}
```

收到 `ready` 后，以二进制帧发送单声道 PCM16LE。`manual` 模式用 `{"type":"commit"}` 提交一轮；`vad` 和千问专用的 `smart_turn_v2` 持续发送真实采集音频，由模型判断轮次。回复音频以二进制 PCM16LE 帧返回，采样率见 `ready.output_rate`。同一连接内保留模型上下文。自定义客户端应在收到 `clear_audio` 后清空本机播放缓冲，并在采集设备侧启用回声消除。字幕可用 `input_committed` 和 `user_text` 的 `item_id` 配对，助手字幕按 `response_id` 汇总。

`conversation_idle_seconds` 默认 60 秒，从连接就绪开始计时，每段非空模型回复音频刷新时限。到期时服务端发送 `model_reply_timeout` 并结束 WebSocket 会话。

## 外部 MCP 工具

打开 **重新配置 → 添加或替换 MCP 服务器**。第一页按所选认证方式显示连接字段。连接测试和工具发现成功后，第二页勾选允许调用的工具。第三页填写服务器名称并保存。使用已有名称会替换对应配置。HA 执行工具，并将结果交给模型生成回复。

直连支持 `streamable_http`（默认）和 `sse`。认证支持 `none`、`bearer`、`api_key` 和 `basic`。带凭据的直连端点使用 HTTPS。

OAuth 服务先在 HA 的「设备与服务」中添加 [Model Context Protocol Client](https://www.home-assistant.io/integrations/mcp/) 并完成授权。随后在插件中选择 `ha_api`，将 HA 注册的 MCP 工具集 ID 填入端点。手动添加的集成使用 `mcp-<配置条目 ID>`。HA 负责令牌刷新和重新授权。

如果要通过本机 HA 的内置 MCP Server 控制设备，先在 **设置 → 系统 → AI** 启用 Model Context Protocol，复制 **Device control** 工具集的 HTTPS 地址（通常以 `/api/mcp/assist` 结尾）。在 Realtime Voice 中以 `streamable_http` 和 `bearer` 添加该地址，使用 HA 长期访问令牌，勾选所需工具。然后在「模型与语音设置」关闭「启用 Assist 直接控制设备」，让设备操作只经已配置的 MCP 工具执行。[HA MCP Server 文档](https://www.home-assistant.io/integrations/mcp_server/)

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
