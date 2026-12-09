# voice-s2s-lab：会议室语音助手，级联 vs 端到端

https://github.com/user-attachments/assets/e0f345bb-eb83-4d79-b61a-e0aec3b523c2

人对着设备说「开灯」「空调调到二十六度」「切到 HDMI」，助手要听懂、去操作、再用语音回一句。这里用同一间虚拟会议室、同一套工具和同一批录音，比较两种做法：

- **级联**：语音识别转成文字，文本大模型调用工具，再语音合成读出来。
- **端到端**：一个实时语音模型直接听、调用工具、说出回复。

设备是虚拟的，点一下就开始，不是完整产品。

## 试一下

### 交给 AI 编程助手

用 Claude Code、Cursor、Codex 的话，把下面这段复制给它：

```
请帮我在本机启动这个项目的语音 Demo：https://github.com/123kangning/voice-s2s-lab
先把项目克隆下来，然后按仓库里的 AGENTS.md 一步步做。
需要 API Key 的时候告诉我怎么申请、填在哪，我自己填，不要让我把 Key 发给你。
```

Key 自己填，不要发到对话里。

### 自己动手

只要一个百炼 Key。打开 [百炼控制台 · API Key 管理](https://bailian.console.aliyun.com/cn-beijing/model/settings/api-key)，登录并开通服务，地域选「华北2（北京）」，创建 API Key，复制 `sk-` 开头的那一串。新账号一般有免费额度，以控制台为准。Demo 每轮大约 0.6 分。

```bash
brew install uv          # macOS。没有 brew：curl -LsSf https://astral.sh/uv/install.sh | sh
# Windows：powershell -c "irm https://astral.sh/uv/install.ps1 | iex"

git clone https://github.com/123kangning/voice-s2s-lab && cd voice-s2s-lab
uv sync
cp .env.example .env     # Windows：copy .env.example .env
```

把 `.env` 第一行改成 `DASHSCOPE_API_KEY=sk-你复制的那一串`，然后：

```bash
uv run python -m voice_s2s_lab.demo
```

浏览器打开 http://localhost:8765。点「开始对话」，允许麦克风，直接说，停一下它就会答。它说话时可以插话。说「挂了」「再见」或点「挂断」结束。刷新页面，会议室回到初始状态。终端按 `Ctrl+C` 关掉。

可以试试：「开灯」「空调调到二十六度」「声音太小了」「切到 HDMI」「如果电视关着就把灯打开」，或者连着说「打开空调」「再低两度」「算了还是关掉吧」。

卡住了就运行 `uv run python -m voice_s2s_lab.doctor`。常见的：

- 提示缺少 `DASHSCOPE_API_KEY`：Key 要写在项目根目录 `.env` 的等号后面。填了还报错，多半是终端里有一个同名空变量，先 `unset DASHSCOPE_API_KEY`。
- 401：Key 不完整，或百炼没开通、地域不是北京。
- 8765 被占用：上一个 Demo 还没关。
- 页面没反应：看地址栏是否允许了麦克风。

## 结果

2026-12-09 全量。级联的文本模型是 `deepseek-v4-pro`，端到端是 `qwen-audio-3.1-realtime-flash`，两边都关了思考。49 条用例、64 轮、每轮 3 次，共 192 轮，没有跑挂。明细和回复录音在 `results/20261209-170101/`。表按现在的判分重算过，没有重跑，所以和目录里的 `summary.md` 差几轮。

| | 工具调用 | 首音中位数 | 首音 P95 | 说完到音频生成完（中位数） | 每轮成本 |
|---|---|---|---|---|---|
| E0 级联 Pro | 182/192 | 2764ms | 4272ms | 3308ms | 0.646 分 |
| E1 端到端 | 187/192 | 1775ms | 3081ms | 1914ms | 0.584 分 |

端到端首音快大约 1 秒，准确率和成本没有明显吃亏。它直接听语音，不吃识别错字：旁边的识别把「签出吧」转成「迁出吧」时，它仍正确签出。级联只能看转写，「音量调小二十」被识别成「音量调小二10」后，换成更强的模型也只调小了 10。

表里看不出来的：

- 在 `qwen3.8-omni` 上见过嘴上说灯开了、实际没调工具。这种错不容易发现。
- 实时模型没有缓存折扣，系统提示词和工具说明每次都重新计费，大约占端到端成本的 87%。对话历史在服务端，断线就没了。
- 界面上的用户原话来自旁边的识别，不是模型自己的理解。
- 这次端到端没过的 3 轮严重失败都是「空调要是没开的话，就打开调到二十五度」。

时延从说完那一刻算起，不含等用户说完的那几百毫秒，所以 Demo 里会比表上慢一点。输入是合成的标准普通话，比真人好认。没有测噪声、多人说话、长时间对话和打断。时延含公网往返。

## 想自己跑

再要一个 [DeepSeek Key](https://platform.deepseek.com/api_keys)，填进 `DEEPSEEK_API_KEY`。工作日北京时间 9–12 点、14–18 点是高峰价，其余半价。

```bash
uv run pytest -q
uv run python -m voice_s2s_lab.bench --exp e0 e1 --cases c06,x06,m02   # 先跑 3 条
uv run python -m voice_s2s_lab.bench --exp e0 e1 --repeat 3            # 全量，大约 1 小时
```

输入录音已经在 `data/audio/`，不用再合成。全量是把全部用例在两条路线上各跑 3 次，会调用模型、产生费用。结果写到 `results/<时间戳>/`，默认不进 Git。判分看这一轮结束后的设备状态，不规定必须调哪几个工具。同一句再说一遍时，状态已经是要的结果就算通过。
