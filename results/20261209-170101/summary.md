| 实验 | 条数 | 出错 | 工具调用正确 | TTFA P50(ms) | TTFA P95(ms) | 音频生成完 P50(ms) | 每轮成本(分) | 分类正确数 |
|---|---|---|---|---|---|---|---|---|
| e0-deepseek-v4-pro | 192 | 0 | 181/192 | 2764 | 4272 | 3308 | 0.646 | chat 6/6，colloquial 12/12，complex 43/51，multi 6/6，multiturn 70/72，negative 9/9，query 6/6，report 8/9，single 12/12，unsupported 9/9；多轮整段对话全对 25/27 |
| e1-qwen-audio-3.1-realtime-flash | 192 | 0 | 184/192 | 1775 | 3081 | 1914 | 0.584 | chat 6/6，colloquial 12/12，complex 48/51，multi 6/6，multiturn 69/72，negative 9/9，query 6/6，report 9/9，single 12/12，unsupported 7/9；多轮整段对话全对 24/27 |
