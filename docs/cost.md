# 成本记录

单价表在 `src/voice_s2s_lab/pricing.py`，bench 会按明细里记录的用量算出每轮成本（明细字段 `cost_yuan`，汇总表"每轮成本(分)"列）。
单价都是 2026-12-08 查到的北京地域**原价**，不含免费额度和折扣，实际以账单为准。价格变了只改 `pricing.py`，再用明细重算。

## 单价（2026-12-08）

| 项目 | 单价 | 计费口径 | 来源 / 可信度 |
|---|---|---|---|
| `qwen-audio-3.1-realtime-flash` | 文本入 1.5，音频入 6，文本出 4.5，音频出 12（元/百万 token） | 输出语音时伴随的文字**不收费** | [官方模型页](https://help.aliyun.com/zh/model-studio/qwen-audio-3-1-realtime-flash) |
| `qwen-audio-3.1-realtime-plus` | 5 / 40 / 40 / 150 | 同上 | [官方模型页](https://help.aliyun.com/zh/model-studio/qwen-audio-3-1-realtime-plus) |
| `qwen3.8-omni-flash-realtime` | 1.5 / 6 / 4.5 / 12 | 输出语音时伴随的文字**另外收费** | [官方价格页](https://help.aliyun.com/zh/model-studio/model-pricing) |
| 实时模型的缓存 | 无缓存折扣 | 每次 response 都按整段上下文计费 | [官方上下文缓存页](https://help.aliyun.com/zh/model-studio/context-cache)（支持列表里没有 realtime 模型） |
| `paraformer-realtime-v2`（ASR） | 0.00024 元/秒 | 按输入音频时长；每月送 10 小时 | [官方价格页](https://help.aliyun.com/zh/model-studio/model-pricing) |
| `qwen-audio-3.0-tts-flash`（TTS） | 1 元/万字符 | 按输入字符 | 二手资料，与官方旧价一致，**未在官方页直接核实**（3.1 版已改为按 token 计费） |
| `deepseek-flash`（V4.1-Flash-1017） | 未命中 0.30，命中 0.006，输出 1.20（美元/百万 token，高峰价） | 有缓存；**非高峰半价** | [官方价格页](https://api-docs.deepseek.com/quick_start/pricing)（2026-12-09 核实）；按 1 美元 = 7.1 元换算 |
| `deepseek-v4-pro`（V4-Pro-0813） | 1.32 / 0.044 / 3.96 | 同上 | 同上 |

DeepSeek 高峰时段是 UTC 工作日 01:00–04:00、06:00–10:00（北京时间 9:00–12:00、14:00–18:00），其余时间（含周末、中国法定假日）半价。
`pricing.py` 一律按高峰价算，非高峰时段跑的数据，E0 的 LLM 部分会高估一倍。

## 2026-12-08 冒烟对比（11 条用例、15 轮，每条 1 次）

原始明细在 `docs/data/20261208-smoke/`。样本小，只看方向。这批是北京时间 23:30 前后跑的（DeepSeek 非高峰），下表 E0 的 LLM 成本按高峰价算，实际约为一半。

| 方案 | 判对 | 首音 P50 | 每轮成本 | 每千轮 | 成本构成 |
|---|---|---|---|---|---|
| E0 · DeepSeek Flash | 13/15 | 2261ms | 0.38 分 | 3.8 元 | LLM 40%，TTS 45%，ASR 15% |
| E0 · DeepSeek Pro | 14/15 | 2830ms | 0.82 分 | 8.2 元 | LLM 69%，TTS 24%，ASR 7% |
| E1 · qwen-audio-3.1-realtime-flash | 14/15 | 1527ms | 0.59 分 | 5.9 元 | 文本输入约 87% |
| E1 · qwen-audio-3.1-realtime-plus | 14/15 | 1351ms | 2.65 分 | 26.5 元 | 文本输入约 64% |
| E1 · qwen3.8-omni-flash-realtime | 13/15 | 1293ms | 0.81 分 | 8.1 元 | 文本输入约 87% |

## 结论

- **E1 的钱主要花在反复计费的文本上**：每次请求带约 1600～2300 个文本 token（系统提示词 + 13 个工具定义 + 历史），用户音频只有十几到二十几个 token；一轮通常要 2～3 次 response，且实时模型没有缓存折扣。精简工具描述和提示词基本等比例省钱。
- **E0 的 LLM 很便宜，因为 DeepSeek 有缓存**：提示词约 1200 token 命中缓存，按约 2% 的价格收。E0 用 Flash 时成本大头是 TTS。
- **同单价下 qwen-audio-3.1-flash 比 omni-flash 实际更省约 28%**：它的上下文 token 更少（约 1640 对 2340），而且输出语音时伴随文字不另收费。
- 多轮对话时 E1 的成本会随轮数上涨（服务端历史每次都重新计费）；会议室多是一两句的短对话，影响有限。
