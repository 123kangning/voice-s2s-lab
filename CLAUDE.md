# voice-s2s-lab 协作说明

会议室语音控制场景下，级联（ASR → LLM → TTS）与端到端语音模型的对照实验。结论见 `README.md`，复现步骤见 `results/README.md`，新手启动步骤见 `AGENTS.md`。

## 约定（不要违反）

- **准备公开到 GitHub**：不得引入私有代码、内部接口地址或任何 token。会议室是虚构的（`room.py`）。
- **计时口径**：所有时延都从 t0 算起，t0 是输入音频真实播完的时刻（`audio.send_paced` 的返回值）。两边都不让服务端判断用户是否说完：E0 到 t0 就 stop ASR，E1 设 `turn_detection: null` 后手动 commit。连接都在 t0 之前建好。改动计时相关代码时必须保持两边口径一致。
- **公平性**：E0/E1 共用同一套工具、系统提示词、用例和输入音频。改提示词或工具时两边同时生效，不要只给一边调。
- **刻意不用 LangGraph**：手写最小循环，便于精确计时；E1 的对话状态在服务端，也套不进图框架。E2 或接入业务时再考虑。
- **刻意不加兜底逻辑**（人工二次确认、参数白名单校验、"不支持就拦截"之类）：实验测的是模型本身的能力。
- **保持轻量**：不做语音唤醒（2026-12-09 讨论过流式 ASR 听唤醒词 / 本地唤醒模型两种方案，用户决定不做）。
- key 放在 `.env`（已加入 gitignore），缺 key 时直接报错退出。
- **对外文章**（README、公司内推文档）要通俗、有趣、让读者有成就感，读者是程序员，不解释常识。没用到的技术不提，不绑死某个厂商的专有方案，细节留在本文件。不显得在要 Star，也不自满。

## 已确定的决策

1. E1 默认 `qwen-audio-3.1-realtime-flash`（2026-12-08 冒烟对比后从 `qwen3.8-omni-flash-realtime` 换过来：同单价、更稳、实际更省）；omni 用 `OMNI_MODEL=qwen3.8-omni-flash-realtime OMNI_VOICE=Tina` 可切回对比。
2. E0 的文本模型默认 `deepseek-v4-pro`（2026-12-09）；Flash 只做对照。
3. 第一阶段只做 E0 + E1。E2（半级联：端到端模型做前台，需要办事时委托文本 LLM）等有了数据再决定。
4. DeepSeek 用官方 API。
5. 部署位置（2026-12-09 定）：Agent 放云端还是会议室主机都可行，和级联 / 端到端无关，不争对错。真正要想的是发布维护（一份 vs 每台主机一份）和密钥、提示词放不放心。旧项目（级联 + 云端 LangGraph 多实例 + Redis）搬到端侧 LangGraph 照样能用，单进程内存存会话即可；端到端的对话历史由模型服务按会话保存，本地不用存。Demo 是主机形态只为能独立跑起来。若放主机：只放临时 Key，长期 Key 单独建、只开实时模型权限，临时 Key 有效期 60 秒；连接用 WebSocket、换凭证做成独立环节，不推荐 AOQ（百炼专有 SDK）。私有化（内网部署 Qwen3-Omni）先不做，开源实时服务在工具调用、自动判停、打断上不完整。README「部署在哪」和 `docs/deployment.svg` 是对外说法：只讲 Agent 放哪，不扯工具和设备在哪执行；没实测、说不准的不写；不提 WebRTC / AOQ / 私有化。

## 现状

- 虚拟会议室 13 个工具：灯（只有开关）、电视开关、画面来源 rooms / hdmi（无线投屏是主机自带方式，走 rooms；不支持 AirPlay、Miracast、Chromecast）、空调拆成查询 / 开关 / 温度 / 模式 / 风速（调温度、模式、风速时空调没开会自动打开）、签到、签出、主机音量只有 set_volume（相对调节要先查）、两个查询工具（空调单独查）、报修。设置类工具只返回 ok，不回带状态。
- 用例 49 条 / 64 轮（x21、x22、x23 和 x03 是同一个意思，2026-12-24 从题库删掉，历史记录还在 `results/`）。多数对设备状态判分；查询对调用判分。`severity`：0 轻度可接受（越界请求），1 一般不自动放过，2 严重不能接受。`initial` 指定用例的初始设备状态。多轮时 E0 共用 messages、E1 共用一个 Realtime 会话，Room 跨轮保留。
- 已知缺陷，先不改：空调已开时说「没开才打开并调到二十五度」，E1 会查到开着仍把温度设成 25。x03、x21、x22、x23 都复现过；把两个动作都放进「才 / 只有」里也没用。2026-12-11 换 `qwen-audio-3.1-realtime-plus` 各跑 3 次：x03、x21、x22 仍 0/3，x23 2/3，c37 2/3（Flash 1/3；2026-12-24 改进工具说明后 Flash 3/3），每轮成本约为 Flash 的 4 倍（`results/20261212-004645`）。页面上先开过空调再说这句，有时会做对，因为会话里有上一句。m11 第二遍状态已是目标值算通过，不要求再调一次。
- 已知现象，先不改：E1 收到「把会议室所有操作一个一个执行一遍」第一次几乎总是拒绝（借口「有些操作互斥」）。2026-12-21 用文字输入对照：根源是系统提示词第一行的「简短」要求（留着它约 0/40；整段提示词去掉 8/8、只去第一行 4/4、只留身份 3/6），工具描述里「仅在明确要求」等几句无关（去掉仍 0/8）。脚本 `logs/probe_refusal.py`（不提交）。
- 明细记录了用量（E1 `usage`；E0 `llm_usage`、`asr_audio_s`、`tts_chars`），`pricing.py` 按单价算出每轮 `cost_yuan`。单价来源和历次成本对比见 `docs/cost.md`。
- Live Demo（`demo_live.py`、`live_agent.py`，端口 8766）：全双工前台只听和说，办事委托后台 DeepSeek，和 Realtime Demo 并排保留、只做对照，主线仍是 Realtime。对比见 `docs/live-vs-realtime.md`，工具异步和插话规则见 `docs/async-tools.md`。
- 原理笔记：级联和端到端在模型内部差在哪（分词、音频编码、Thinker–Talker）见 `docs/how-omni-works.md`。
- 工具：`trace` 抓 E1 的完整事件时间线（协议细节整理在 `docs/e1-protocol.md`）；`doctor` 做环境自检；`demo` 是浏览器实时体验（只做 E1、开服务端自动判停、有挂断按钮和只在 Demo 里的 `end_call` 工具；签出、报修要语音二次确认，第一次调用返回 `need_confirm`，用户再说过话后同名同参再调才执行，犹豫、先说不确认都不作废，执行过才作废（2026-12-24 改）（按 `committed` 计句数，按 `response.created` 时的句数判断，防止我们发起的回答在用户开口后才开始、却被当成确认），问的时候要说明「重要操作需要二次确认」，免得用户以为模型在重复。确认规则只在代码里、说明只放在 `need_confirm` 的工具结果里，系统提示词不提（2026-12-21 实测：提示词里预告「重要操作」会让模型连普通操作一起拒绝）；模型发起工具调用后马上执行，插话只停语音、不影响工具（2026-12-24：原来等语音播完才执行，播完前插话会丢调用，已去掉；代价是动作快的设备可能比话先动）；实时会话意外结束（服务端断开、内容审核、自己代码出错）统一走 `_recover` 换新会话接着聊，设备状态保留、对话历史丢失，连续失败 2 次才说明原因并挂断。Demo 不限连续生成次数，只在同一工具同样参数连续调用 5 次时停下（2026-12-21 实测按总步数限 5、10 次都会截断正常的「把功能都过一遍」；评测仍是总共 5 次）。评测工具不变、不确认）。

## 已核实的外部接口细节

- dashscope SDK 2.1.5：`client.audio.asr.recognize(...)`、`client.audio.tts.connect(...)`、`client.audio.realtime.connect(model=...)`，事件用迭代器读（`results()` / `audio_chunks()` / `events()`），读放在单独线程、主线程发送。
- workspace 可选：不填时 SDK 回退公共网关 `dashscope.aliyuncs.com` 并打一条 warning，omni 和 qwen-audio 实时模型都能用。
- E1 的 `session.update` 按原始事件格式直接发送（`e1_omni._session_config`），服务端接受 `audio.input/output.format`、`turn_detection: null` 和 OpenAI 格式的 tools。工具调用看 `response.function_call_arguments.done`，回填 `function_call_output` 后再 `response.create`。调用工具的那一轮也可能出语音（omni 常先说"好的，这就……"）。
- Demo 的服务端 VAD（2026-12-09 实测）：不传 `turn_detection` 时为 `{type: server_vad, threshold: 0.5, silence_duration_ms: 800}`。用户开口（`speech_started`）时服务端会结束正在进行的 response；调工具后服务端不会自己继续，必须 `response.create`。手动 `response.create` 若在用户开口后才到，用户说完时服务端报 `invalid_request_error`（`param: input_audio_buffer.speech_stopped`）且不回答，`demo.py` 用 `owe_reply` 补答。
- 临时 API Key（2026-12-09 实测）：`POST https://dashscope.aliyuncs.com/api/v1/tokens?expire_in_seconds=N`（Bearer 长期 Key，N 取 1～1800，默认 60）返回 `st-` 开头的 `token`。它放进 Realtime WebSocket 握手的 `Authorization: Bearer` 能正常建连对话；只在建连时校验，5 秒过期后等 20 秒再发请求仍正常。官方文档只说临时 Key 用于不可信环境、WebSocket 页只写「不要把长期 Key 放进客户端」并链到临时 Key 页，没明写可用于 WebSocket；官方客户端方案有标准 WebRTC（`/api/v1/webrtc/realtime` 交换 SDP，无专门 SDK，只支持服务端 VAD）和 AOQ（同一地址换 token + AOQ SDK，官方唯一明说做了弱网优化的方式）。各厂商 WebSocket / WebRTC 支持、商用、数据和私有化对照见 `docs/providers.md`（2026-12-10）。临时 Key 继承长期 Key 全部权限、不能提前作废。
- SDK 收到服务端 `error` 事件会抛 `DashScopeError`（事件不会交给循环）；`invalid_request_error` 一般不断开连接，其他类型会断开。例外（2026-12-22 实测）：内容安全审核 `code: data_inspection_failed` 也是 `invalid_request_error`，但之后会话不可用（`append_audio` 报 `realtime session is not open`）。Demo 里服务商错误码只在 `demo.classify_error` 一处解读。SDK 读超时默认 300 秒，无心跳、无重连。
- DeepSeek：`base_url=https://api.deepseek.com`。`deepseek-flash` = DeepSeek-V4.1-Flash-1017（旧名 `deepseek-v4-flash` 仍可用，会路由到它）；`deepseek-v4-pro` 官方公告说会改走 V4.1-Flash，但价格页仍单列 V4-Pro-0813，2026-12-09 实测两个名字的 `system_fingerprint`、temperature=0 的输出、速度都不同，确实是两个模型。非高峰半价（北京时间工作日 9–12、14–18 点为高峰）。思考模式默认开启，关闭：`extra_body={"thinking": {"type": "disabled"}}`。
- 输入音频：TTS 会把「HDMI」读成「HD MI」，`synth.SPELL_OUT` 合成时用 SSML `<say-as interpret-as="characters">` 连读（用户人耳确认）。「报修」→「报销」（c45）、「签出」→「迁出」（m02-4）、「无线」→「无限」（x14）、「二十」→「二10」（x17）是 ASR 识别错，用户听过读音正常，属于 ASR 的真实弱点，保留。分析 E0 失败时先看转写。

## 本机环境注意

- 在 cc-remote 里跑时，环境里有空的 `DASHSCOPE_API_KEY` / `DEEPSEEK_API_KEY` / `DASHSCOPE_WORKSPACE_ID`，还有 `DEEPSEEK_MODEL=deepseek-flash`；`load_dotenv` 不覆盖已有变量，要先 `unset DASHSCOPE_API_KEY DASHSCOPE_WORKSPACE_ID DEEPSEEK_API_KEY DEEPSEEK_MODEL` 再跑。用户自己的 shell 配置里没有这些。
