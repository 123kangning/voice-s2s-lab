# Demo 排查日志

只给排查用。不进页面，不进评测，不替代 `trace` 抓的完整协议记录。

一次浏览器连接一个文件。终端会打印路径，例如：

```text
排查日志：logs/demo/20261210-004530.jsonl
```

`logs/` 不进 git。文件在通话过程中逐行刷出，卡住时可以直接 `tail -f` 这一份。

## 一行是什么

UTF-8 JSONL，一行一个事件。必有三个字段：

| 字段 | 含义 |
|---|---|
| `t` | 这次连接开始后的毫秒数 |
| `dir` | `←` 服务端到我们，`→` 我们到服务端，`·` 本地决定 |
| `type` | 事件名。服务端事件用原名；SDK 抛出的错误记为 `_sdk_error` |

其余字段见下表。没有列到的事件只记 `type`，不把整个原文写进去。

## 记什么

| type | dir | 额外字段 |
|---|---|---|
| `input_audio_buffer.speech_started` / `speech_stopped` | `←` | 无 |
| `conversation.item.input_audio_transcription.completed` | `←` | `transcript` 用户原文 |
| `response.audio_transcript.done` | `←` | `transcript` 模型说完的那句 |
| `response.created` | `←` | `response_id` |
| `response.done` | `←` | `response_id`，`status`，`status_details`，`output`（只留 `type` / `status` / `name` / `call_id` / `arguments`） |
| `response.function_call_arguments.done` | `←` | `name`，`call_id`，`arguments` |
| `_sdk_error` | `←` | `error`：`type`，`code`，`param`，`message` |
| `session.update` | `→` | 无。不写系统提示词和工具定义 |
| `response.create` | `→` | 无 |
| `owe_reply` | `·` | `action` 为 `create` 或 `wait`，以及当时的 `response_open`、`create_inflight` |
| `tool_call` | `·` | `name`，`call_id`；开始调用设备接口，和后面的 `tool` 之间就是接口耗时 |
| `tool` | `·` | `name`，`ok`，失败时还有 `error`；接口返回了 |
| `reader_error` | `·` | `name` 异常类名，`message` |
| `close` | `·` | 无 |

## 不记什么

音频正文、逐字增量、参数增量：

- `input_audio_buffer.append`
- `response.audio.delta`、`response.audio_transcript.delta`
- `response.function_call_arguments.delta`
- `conversation.item.input_audio_transcription.delta`

任何字段里出现 `sk-` 开头的密钥都换成 `sk-***`。

## 怎么对上刚才那种卡住

看这三行的先后，不要看页面卡片。页面一听到你开口就换卡片，上一句迟到的话会写到下一张上。

1. `← response.done` 的 `status` 是 `completed` 还是 `cancelled`，`output` 里有没有工具。
2. `← _sdk_error` 的 `param` 是不是 `input_audio_buffer.speech_stopped`。
3. `· owe_reply` 的 `action`：`create` 是立刻补了 `→ response.create`；`wait` 是当时还有回答占着名额，要等后面的 `response.done` 再补。

`speech_stopped` 错误在 `response.done` 之后，并且没有随后的 `owe_reply` / `response.create`，这句就是被晾住了。

## Live Demo

`demo_live.py` 和 `live_agent.py` 里，上面已经写过的 `session.update`、`close`、`reader_error`、`tool_call`、`tool` 字段相同。下面是 Live 会记、上一节表里没有的事件。`error`、`recover`、`recover_failed` 普通 Demo 也会写，只是上面没列。

| type | dir | 额外字段 |
|---|---|---|
| `session.input_transcript.delta` | `←` | `text` 这一小段用户转写 |
| `session.output_transcript.delta` | `←` | `text` 这一小段模型说的话 |
| `session.output_audio.interrupted` | `←` | 无 |
| `session.usage.updated`、`session.closed` | `←` | `seconds` 累计计费时长，以 `session.closed` 的为准 |
| `error` | `←` | `error` |
| `session.delegation.created` | `←` | `delegation_id`，`summary`，`user_text`，`item_id` 用户这句话的编号 |
| `session.commentary.append` | `→` | `delegation_id`，`content` 交给前台去说的结果 |
| `backend_error` | `·` | `name` 异常类名，`message` |
| `send_error` | `·` | `name`，`message` |
| `recover` | `·` | `failures`，`reason` |
| `recover_failed` | `·` | `failures`，`message` |

其余没单独列出的服务端事件只记 `type`。不记 `session.output_audio.delta`。
