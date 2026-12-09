# E1 与实时语音模型的交互细节

以 m02 这段 4 轮对话（签到 → 有线投屏 → 切回主机 → 签出）为例，说明文本提示词、用户语音和模型之间怎么交互、上下文存在哪里。
时间线来自 2026-12-08 用 `qwen3.8-omni-flash-realtime` 的真实一次运行，完整事件记录在 [data/e1-trace-m02-omni-flash.jsonl](data/e1-trace-m02-omni-flash.jsonl)（334 个事件，音频只记长度）；
同一用例在 `qwen-audio-3.1-realtime-flash` 上的记录见 [data/e1-trace-m02-qwen-audio-flash.jsonl](data/e1-trace-m02-qwen-audio-flash.jsonl)。

自己抓一次：

```bash
uv run python -m voice_s2s_lab.trace --case m02                     # 默认模型
OMNI_MODEL=qwen3.8-omni-flash-realtime OMNI_VOICE=Tina uv run python -m voice_s2s_lab.trace --case m02
```

## 一、三个概念

| 概念 | 是什么 | 对应 E0 的 |
|---|---|---|
| 会话配置（session） | 系统提示词、工具定义、音频格式、音色、判停方式；建连后设一次 | `system` 消息 + `tools=` |
| 对话条目（item） | **服务端**维护的历史：用户音频、模型回复、工具调用、工具结果 | 本地 `messages` 数组 |
| 响应（response） | 发一次 `response.create`，模型基于"配置 + 全部条目"生成一次输出 | 一次 `chat.completions.create` |

一条用例只用**一条 WebSocket 连接**，多轮都在里面；连接断开，服务端的历史就没了。我们本地不存历史，只往里追加。

"端到端"指语音进、语音出，中间没有外部 ASR / TTS；不是说模型只吃音频。模型核心是大语言模型，音频经编码器变成向量后和文本向量排在同一条序列里。

## 二、建会话：文本部分一次设好

1. 服务端先发 `session.created`，默认 `turn_detection: server_vad`（静音 800ms 判定说完并**自动回答**）。
2. 我们发 `session.update`（`e1_omni._session_config`）：

   ```json
   {"modalities": ["text", "audio"],
    "instructions": "你是会议室语音助手……（系统提示词）",
    "tools": [13 个工具的 JSON 定义],
    "turn_detection": null,
    "audio": {"input": {"format": {"type": "pcm", "sample_rate": 16000}},
              "output": {"format": {"type": "pcm", "sample_rate": 24000}, "voice": "Tina"}},
    "input_audio_transcription": {"model": "qwen3-asr-flash-realtime"}}
   ```

3. 服务端回 `session.updated`：13 个工具都在，`turn_detection` 字段消失。之后服务端从没自己提交音频或自己开始回答，说明自动判停确实关了。

提示词和工具定义是**文本**，之后每次 response 都会被重新计费（实时模型没有缓存折扣），这是 E1 成本的大头，见 [cost.md](cost.md)。

## 三、第 1 轮「帮我签个到」

| 时间 | 方向 | 事件 | 含义 |
|---|---|---|---|
| 1.87～3.28s | → | `input_audio_buffer.append` ×15 | 按真实语速每 100ms 发一包 16kHz PCM |
| 2.64s | ← | `conversation.item.created`（user，`input_audio`） | 还在发音频，服务端已建好用户条目：边收边处理 |
| 2.65～3.25s | ← | `input_audio_transcription.delta` ×5 | 旁路 ASR 边听边转写（只给人看） |
| 3.35s | → | `input_audio_buffer.commit` | 我们宣布说完（t0） |
| 3.40s | ← | `input_audio_buffer.committed` | 定稿成一条用户条目，带 `item_id` |
| 3.40s | → | `response.create` | 请模型回答 |
| 3.91s | ← | `output_item.added`（`function_call`，`check_in`） | 模型决定调工具 |
| 3.96s | ← | `function_call_arguments.done` | 工具名、参数 `{}`、`call_id` |
| 3.96s | ← | `response.done` | 第 1 次 response 结束，没出声音 |
| 3.96s | → | `conversation.item.create`（`function_call_output`，`{"ok": true}`） | 我们执行 mock 工具，把结果写回历史 |
| 3.96s | → | `response.create` | 请模型继续 |
| 4.25s | ← | `output_item.added`（assistant `message`）+ `audio_transcript.delta` | 回复文字先出 |
| 4.46s | ← | `response.audio.delta` | 第一包语音，首音约 1.1s |
| 4.54s | ← | `audio_transcript.done`「签到成功。」+ `response.done` | 第 2 次 response 结束 |

一轮请求了模型 2 次，每次都重读"配置 + 全部历史"。

## 四、第 2～4 轮的两个现象

**先说话再调工具（omni 第 2～4 轮）**：同一次 response 里 `output_index=0` 是语音消息「没问题，这就帮你把画面切到有线投屏。」，`output_index=1` 是 `set_screen_source({"source":"hdmi"})`。第一包语音在 commit 后 0.63s 就到了，靠这句话掩盖调工具的时间。qwen-audio 在同一用例上没有这样做，都是先调工具再说话。

**旁路转写错、模型对（第 4 轮，两个模型都是）**：旁路 ASR 转成「会开完了，**迁出**吧。」，模型调用的是 `check_out`。旁路转写不代表模型听到了什么，不能拿它判断模型理解对没对。

## 五、服务端最终的历史（按 `previous_item_id` 串起来，19 条）

```
[会话配置] instructions + tools（文本）
 1. user          input_audio   「帮我签个到」原始音频
 2. function_call check_in {}
 3. function_call_output {"ok": true}                    ← 我们写入
 4. assistant     audio         「签到成功。」
 5. user          input_audio   「我要投个屏，用线连的」
 6. assistant     audio         「没问题，这就帮你把画面切到有线投屏。」
 7. function_call set_screen_source {"source":"hdmi"}
 8. function_call_output {"ok": true}                    ← 我们写入
 9. assistant     audio         「已经切到有线投屏了，画面应该马上出来。」
10. user          input_audio   「好了，切回主机画面」
11. assistant     audio         「这就把画面切回主机。」
12. function_call set_screen_source {"source":"rooms"}
13. function_call_output {"ok": true}                    ← 我们写入
14. assistant     audio         「已经切回主机画面了。」
15. user          input_audio   「会开完了，签出吧」
16. assistant     audio         「这就帮你签出。」
17. function_call check_out {}
18. function_call_output {"ok": true}                    ← 我们写入
19. assistant     audio         「签出成功。」
```

只有 4 条是我们写入的；用户条目在 commit 时由服务端生成，模型回复和工具调用由服务端自己记。

模型看到的是文本和音频混排的序列：提示词、工具定义、工具调用和结果是文本；用户的话是**原始音频**。
模型自己之前的回复条目类型是 audio，但从计费看，后续请求里输入音频 token 只随用户的话增长（omni：14 → 35 → 56 → 77），说明模型的历史回复大概率以**文字**进入上下文（推断，文档没写明）。

## 六、能控制和不能控制的

- 能：限制历史长度（qwen-audio 的 `max_history_turns`，1～50，默认 20；omni 文档写音频历史最多 100 轮、累计 600 秒），按 id 读取或删除条目（SDK 的 `retrieve_item` / `delete_item`），追加条目（`create_item`）。
- 不能或不方便：像改数组一样随意改写历史；跨连接延续（断线后历史丢失，只能自己记下来再补回去，原始语音补不回）；看到模型对用户语音的理解（历史里只有音频）。

## 七、代码用到的事件

| 事件 | 用途 |
|---|---|
| `session.updated` | 配置生效后才开始发音频 |
| `input_audio_buffer.committed` | 拿本轮用户条目的 `item_id`，对上旁路转写 |
| `response.audio.delta` | 收集回复音频；第一包的时间即首音时延 |
| `response.audio_transcript.delta` | 拼回复文字 |
| `response.function_call_arguments.done` | 工具名、参数、`call_id`，执行工具 |
| `response.done` | 一次 response 结束，记录用量，决定是否回填结果再请求 |
| `conversation.item.input_audio_transcription.completed` | 旁路转写，只用于排查 |

其余（`output_item.added`、`content_part.*` 等）是更细的进度通知，没用到。
