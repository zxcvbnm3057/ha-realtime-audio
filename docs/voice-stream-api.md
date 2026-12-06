# 语音流 API

音频采集方（网页、自定义集成或卫星网关）向 Rose Assistant 推送麦克风 PCM，并在同一条 WebSocket 上接收模型语音。接入方负责录音、回声消除、播放和播放队列管理。每条连接使用一个模型并保留该连接内的对话上下文。

## 发现模型

向 Home Assistant 发送 `GET /api/rose_assistant/status`。成功时返回 `200` 和 JSON，例如：

```json
{
  "url": "/api/rose_assistant/ws",
  "models": [
    {"id": "01EXAMPLE", "title": "客厅语音", "provider": "qwen"}
  ],
  "providers": ["qwen"]
}
```

| 字段 | 含义 |
| --- | --- |
| `url` | 相对于 HA 的 WebSocket 路径。HTTPS 使用 `wss://`，HTTP 使用 `ws://`。 |
| `models` | 已启用语音入口的模型。`id` 是 HA 配置条目 ID，`title` 是条目名称，`provider` 为 `openai` 或 `qwen`。 |
| `providers` | 当前可用厂商的去重列表。 |

没有启用的语音模型时，返回 HTTP `503`。

## 建立会话

连接 `GET /api/rose_assistant/ws` 后，服务端等待首帧最多 10 秒。首帧为 JSON 文本帧。

```json
{"type":"start","model_id":"01EXAMPLE","input_rate":16000,"format":"pcm_s16le","mode":"manual"}
```

| 字段 | 要求 |
| --- | --- |
| `type` | 必填，固定为 `start`。 |
| `model_id` | `models[].id`。建议始终填写，以明确选择模型。 |
| `provider` | 可选。省略 `model_id` 时，只有该厂商恰好有一个已启用的语音模型才能连接。两个字段同时填写时须匹配。 |
| `input_rate` | 必填，实际采样率，整数，范围 8000–96000 Hz。 |
| `format` | 必填，固定为 `pcm_s16le`。 |
| `mode` | `manual`（默认）、`auto`（由所选模型的 Rose Assistant 配置决定）、`vad` 或 `smart_turn_v2`（仅千问）。 |
| `playback_ack` | 可选布尔值。设为 `true` 表示支持每轮播放完成回执。 |

等到 `ready` 再开始发送音频。插件允许免认证连接，全实例同一时刻只接受一条语音连接。若请求带有 `Origin`，其值须与请求的 HA 协议、主机和端口一致。开启 **Allow voice chat** 后，能访问此入口的客户端可使用配置的模型额度，并通过 Assist 工具查询和控制已暴露的设备。

## 音频帧与轮次

- 上传和下载均为原始单声道、16 位有符号、小端 PCM。每条上传二进制消息需包含完整样本，长度为偶数，应用层上限为 65536 字节。按实际采样节奏发送，例如 16 kHz 下每 20 毫秒发送 640 字节。插件负责将上传音频重采样为模型要求的采样率。
- 下载音频使用 `ready.output_rate` 播放。音频帧可与 JSON 文本帧交错到达。
- `manual` 模式由客户端在每轮录音结束时发送 `commit`。提交前至少累计 100 毫秒音频（按重采样后计算）。收到 `turn_done` 后可以开始上传下一轮，工具调用阶段的 `response_done` 仍属于当前轮。
- `vad` 和 `smart_turn_v2` 模式持续上传采集音频，由模型判断轮次。收到 `clear_audio` 时停止当前播放并清空待播队列。
- 千问 `smart_turn_v2` 模式下，如果到达设备配置的开场等待时间时千问尚未报告开口或开始回复，服务端会请求一次语音问候。默认 `5000 ms`，`0` 为关闭；从 `ready` 开始计时，不需要客户端发送额外命令。

## 客户端命令

以下命令均使用 JSON 文本帧。`start` 只在连接建立时发送一次。

| `type` | 其他字段 | 时机和行为 |
| --- | --- | --- |
| `commit` | 无 | 手动模式提交本轮音频并请求回复。 |
| `cancel` | 无 | 手动模式请求取消正在生成的回复，并触发 `clear_audio`。 |
| `playback_interrupted` | `item_id`、`content_index`、`audio_end_ms` | OpenAI Realtime 收到带音频项的 `clear_audio` 后回报进度。前两项原样复制，`audio_end_ms` 为从该音频项起点算起的已播毫秒数，取 `0` 到 `duration_ms` 之间的整数。服务端据此移除上下文中未播放的部分。 |
| `playback_finished` | 可选 `response_id` | 收到带 `playback_ack: true` 的 `turn_done` 且该轮音频播完后，带原 `response_id` 发送。收到 `session_ended` 且剩余音频播完后，发送不带 `response_id` 的回执，服务端随后关闭连接。 |

## 服务端事件

| `type` | 其他字段 | 客户端处理 |
| --- | --- | --- |
| `ready` | `output_rate`（Hz）、`format`、`tools`、`mcp_status` | 会话已就绪。`tools` 是本次会话发送给模型的工具名列表。 |
| `speech_started` / `speech_stopped` | 无 | 上游报告语音开始或停止，可用于更新录音状态。 |
| `input_committed` | `item_id` | 输入音频对话项已提交。可按 ID 为最终转写预留显示位置。 |
| `user_text_partial` | `item_id`、`text`、`response_id` | 千问的临时转写。按 `item_id` 更新整行，`text` 包含当前已确认和暂存的文本。 |
| `user_text` | `item_id`、`text`、`response_id` | 用最终转写替换临时字幕。转写失败时 `text` 为空。 |
| `user_text_discard` | `item_id` | 千问判定输入轮次无效，移除对应临时字幕。 |
| `response_started` | `response_id` | 模型开始生成回复。 |
| `assistant_text` | `response_id`、`text`、`item_id` | 助手字幕增量，按 `response_id` 追加。 |
| `audio_item` | `item_id`、`content_index` | OpenAI Realtime 的音频项标识，后续二进制帧可据此跟踪播放进度。 |
| `clear_audio` | 可带 `item_id`、`content_index`、`duration_ms` | 停止并清空待播音频。带音频项字段时可回报 `playback_interrupted`。 |
| `tool_result` | `name`、`ok` | 结构化工具调用的执行状态。 |
| `response_done` | `response_id` | 当前模型响应请求了工具，插件回传结果后继续生成。 |
| `turn_done` | `response_id`、`status`（`completed` 或 `cancelled`）、可选 `playback_ack` | 当前回复结束。若请求了播放完成回执，请等已缓冲的音频播完再确认。 |
| `session_idle` | 无 | 上一轮播完后未检测到新轮次，服务端将关闭连接。 |
| `session_ending` | 无 | 模型调用了结束工具。停止上传录音，继续播放已缓冲的音频。 |
| `session_ended` | 无 | 会话不再生成新回复。播完缓存队列后发送 `playback_finished`。 |
| `error` | `code` | 见下文。 |

字幕事件使用统一字段。用户转写的 `response_id` 和助手字幕的 `item_id` 可能为空。输入转写可能晚于回复到达。

`ready.mcp_status` 为数组，每项至少包含 `name` 和 `status`。`disabled` 表示调用开关关闭，`failed` 带 `reason`，`ready` 和 `missing_tools` 带 `loaded` 与 `expected`。语音会话还会加载 HA 内置的 Assist 工具集。

## 时序示例

```mermaid
sequenceDiagram
    participant C as 自定义集成或卫星网关
    participant H as Rose Assistant
    C->>H: GET /api/rose_assistant/status
    H-->>C: models
    C->>H: WebSocket start
    H-->>C: ready
    C->>H: PCM 二进制帧
    C->>H: commit（手动模式）
    H-->>C: 字幕事件和回复 PCM
    H-->>C: turn_done
    C->>H: 下一轮录音（任务已完成或用户要求结束）
    C->>H: commit（手动模式）
    H-->>C: session_ending（模型调用结束工具）
    H-->>C: session_ended
    C->>H: playback_finished（播放器已播完）
    H-->>C: WebSocket Close
```

## 错误与断开

| 阶段 | 状态或代码 | 含义 |
| --- | --- | --- |
| 升级前 | HTTP `403` | 请求的 `Origin` 与 HA 不匹配。 |
| 升级前 | HTTP `409` | 已有语音连接。 |
| 升级前 | HTTP `503` | 无已启用的语音模型。 |
| 会话启动 | `expected_start`、`invalid_start`、`model_id_required`、`model_unavailable`、`provider_mismatch`、`unsupported_turn_mode` | 首帧、模型或模式选择有误。 |
| 手动轮次 | `audio_too_short`、`response_in_progress` | 可恢复。累计足够音频再提交，或等待当前轮结束。 |
| 数据或命令 | `invalid_json`、`expected_json_object`、`invalid_audio_frame`、`invalid_client_message`、`invalid_command`、`invalid_playback_progress` | 帧格式或命令有误。 |
| 会话运行 | `model_reply_timeout`、`session_timeout`、`provider_connection_failed`、`session_failed` 等 | 会话失败或超时。 |

不可恢复的错误通常会先发送 `error`，再以 WebSocket `1011` 关闭。客户端应同时处理 WebSocket 自身的关闭事件，例如帧太大或网络断开。HA 停止、模型卸载或关闭相关调用开关时，服务端可用 `1001` 关闭连接。客户端也可以直接关闭连接。

服务端使用 20 秒 WebSocket 心跳。语音处理开始后，`conversation_idle_seconds` 默认 60 秒，每段非空模型音频刷新计时。此超时独立于心跳。调用结束工具后，服务端不再回传结果或请求告别轮，只发送 `session_ending` 和 `session_ended`，并最多等待客户端确认播放完成 120 秒。选定模型并开始初始化会话后，另有 30 分钟总时限，包含初始化、对话和结束等待。两个时限中先到期的生效。
