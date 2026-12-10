# 端到端实时语音模型厂商对照

2026-12-10 查官方文档整理，只记文档里看到的；「—」表示没查到，不代表不支持。条款会变，签合同前以厂商最新文档和商务确认为准。

## 接入方式

| 厂商 / 产品 | WebSocket | WebRTC | 其他 | 工具调用 | 手动判停（关服务端 VAD） | 音频编码 |
|---|---|---|---|---|---|---|
| 阿里百炼 Qwen-Omni-Realtime、Qwen-Audio Realtime（含本项目用的 `qwen-audio-3.1-realtime-flash`） | 支持，有 Python / Java / C# SDK | **支持**，标准 SDP 交换，无专门 SDK | AOQ（基于 QUIC，专有 SDK，官方唯一明说做了弱网优化的方式） | 支持（WebRTC 下是否可用文档没写） | WebSocket 支持；**WebRTC 不支持**，只能 server_vad / semantic_vad | WebSocket 为 PCM；WebRTC 媒体编码文档没写 |
| OpenAI Realtime | 支持，定位服务端对服务端 | **支持**，官方建议浏览器、手机端用 | SIP（电话） | 支持 | 支持 | — |
| Azure OpenAI Realtime | 支持 | 支持 | SIP | 支持 | — | — |
| Google Gemini Live API（Vertex AI） | 支持，原生只有这一种 | 不直连，靠 LiveKit、Daily、Twilio 等合作方 | — | 支持 | — | — |
| 火山引擎 豆包实时语音（Seeduplex） | 支持，JSON 文本帧，音频 base64 | 走火山 RTC「实时对话式 AI」集成，不是直连 | Android / iOS SDK | 支持 | — | **输入可选 Opus**（`speech_opus`），输出可选 Ogg Opus |
| 智谱 GLM-Realtime | 支持，只有这一种 | — | — | 支持（只在语音模式） | 支持（默认 `client_vad`） | — |
| 阶跃星辰 StepFun Realtime | 支持，只有这一种 | — | LiveKit 插件 | 支持 | 支持（`turn_detection: null`） | — |

说明：

- 百炼 WebRTC：`POST https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/api/v1/webrtc/realtime?model=...`，`Content-Type: application/sdp`，Bearer 长期 Key，要求由业务服务端代理这一步（浏览器直连有 CORS 限制）。音频走 RTP，不再发 `input_audio_buffer.append`；事件走 DataChannel（客户端建 `oai-events`，服务端从 `txt` 推）。
- 百炼 WebRTC 不支持手动模式，所以本项目的 E1 评测（`turn_detection: null` + 手动 commit）不能换成 WebRTC；Demo 用的是服务端 VAD，可以换。
- OpenAI WebRTC：浏览器用服务端换来的临时凭证（client secret）连；服务端可以再挂一条 WebSocket 旁路连到同一会话。
- Gemini Live API 文档的思路是前端把音频交给后端，后端持有到模型的 WebSocket。
- OpenAI 的文档里还出现了新的 `/v1/live/sessions` 接口（GPT-Live），和 `/v1/realtime` 并存。

## 商用、数据与私有化

数据这一项只看「是否写明不用于训练」，对本项目已经够用；保留时长、零保留等细节不记。

| 厂商 | 国内能否用 / 商用条款 | 写明不用于训练 | 私有化 |
|---|---|---|---|
| 阿里百炼 | 国内云，可用 | 是（未经客户同意不用） | 文档提到有「专属部署」形态，是否覆盖实时模型没查到；开源 Qwen3-Omni（Apache-2.0）可自部署，但开源实时服务在工具调用、自动判停、打断上不完整 |
| OpenAI | **中国内地、香港不在支持地区**，在不支持地区使用可能被封号 | 是 | 没查到自己部署的方式 |
| Azure OpenAI | Azure 中国（世纪互联）的可用服务列表里**没看到** Azure OpenAI | 是 | — |
| Google Gemini | **中国内地、香港不在可用地区** | Vertex AI 是；**AI Studio 免费档会用于训练** | — |
| 火山引擎 | 许可**只限中国内地**；不能用于医疗、法律等需要资质的服务和「决策行为」；对公众提供生成式 AI 服务要做安全评估和算法备案 | 是（例外：书面同意、排障、合规、内容审核） | — |
| 智谱 | 国内云，可用 | — | — |
| 阶跃星辰 | 国内云，可用 | — | Step-Audio 2 代码仓库是 Apache-2.0；权重是否开放、许可是否相同没核实 |

## 来源

- 阿里：[实时多模态](https://help.aliyun.com/zh/model-studio/realtime)、[Omni WebRTC 接入](https://help.aliyun.com/en/model-studio/omni-realtime-webrtc-access)、[WebRTC 最佳实践](https://www.alibabacloud.com/help/zh/model-studio/best-practice-webrtc-omni-realtime)、[Realtime API 概述](https://help.aliyun.com/zh/model-studio/realtime-connect-model)、[数据保留政策（国际站）](https://www.alibabacloud.com/help/zh/model-studio/data-retention-policy)、[训练数据披露](https://www.alibabacloud.com/help/zh/model-studio/qwen-and-wan-training-data-disclosure)、[Qwen3-Omni](https://github.com/QwenLM/Qwen3-Omni)
- OpenAI：[Realtime WebRTC](https://developers.openai.com/api/docs/guides/realtime-webrtc)、[Realtime WebSocket](https://developers.openai.com/api/docs/guides/realtime-websocket)、[SIP](https://developers.openai.com/api/docs/guides/realtime-sip)、[Your data](https://developers.openai.com/api/docs/guides/your-data)、[支持地区](https://developers.openai.com/api/docs/supported-countries)
- Azure：[Realtime audio](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/realtime-audio)、[数据隐私](https://learn.microsoft.com/en-us/legal/cognitive-services/openai/data-privacy)、[Azure 中国服务可用性](https://learn.microsoft.com/en-us/azure/china/concepts-service-availability)
- Google：[Live API](https://docs.cloud.google.com/vertex-ai/generative-ai/docs/live-api)、[数据治理与零保留](https://docs.cloud.google.com/vertex-ai/generative-ai/docs/vertex-ai-zero-data-retention)、[Gemini API 条款](https://aistudio.google.com/docs/terms)、[可用地区](https://aistudio.google.com/docs/available-regions)
- 火山引擎：[端到端实时语音接入须知](https://docs.volcengine.com/docs/doubao-voice/access-must-read?lang=zh)、[Seeduplex API](https://docs.volcengine.com/docs/doubao-voice/end-to-end-real-time-voice-full-duplex-version?lang=zh)、[RTC 接入端到端模型](https://docs.volcengine.com/docs/real-time-communication/integrate-end-to-end-real-time-speech-llm?lang=zh)、[服务专用条款](https://docs.volcengine.com/docs/doubao-voice/generative-model-service-specific-terms?lang=zh)
- 智谱：[GLM-Realtime](https://docs.bigmodel.cn/cn/guide/models/sound-and-video/glm-realtime)、[Realtime 接口](https://docs.bigmodel.cn/cn/asyncapi/realtime)
- 阶跃星辰：[Realtime 指南](https://platform.stepfun.com/docs/zh/guides/developer/realtime)、[Step-Audio2](https://github.com/stepfun-ai/Step-Audio2)
