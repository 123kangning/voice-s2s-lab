# 给 AI 编程助手的启动手册

你在帮用户把本项目跑起来。目标：**让用户在浏览器里用语音操控虚拟会议室（Demo）**。
项目背景见 README.md；这份手册只讲怎么一步步做、怎么确认做对了、哪些事必须交给用户。

## 规则

- **不要让用户把 API Key 发到对话里，也不要读取、打印、复述 Key 的内容。** 让用户自己把 Key 填进项目根目录的 `.env` 文件，填完告诉你一声即可。
- 每做完一步，用 `uv run python -m voice_s2s_lab.doctor` 确认状态，不要凭感觉判断成功。它会逐项输出 [通过] / [失败] / [提示]，失败项后面写着怎么修。
- 只做体验 Demo 需要的事。**不要主动跑评测**（`bench`），它要额外的 DeepSeek Key、跑 40 分钟左右、会产生费用；用户明确要求时再做。
- 不要修改项目代码，也不要 git commit。

## 步骤

### 1. 确认有 uv

运行 `uv --version`。没有就帮用户安装：

- macOS / Linux：`curl -LsSf https://astral.sh/uv/install.sh | sh`（或 macOS 上 `brew install uv`）
- Windows：`powershell -c "irm https://astral.sh/uv/install.ps1 | iex"`

uv 会自动准备 Python 3.11，不需要另装 Python。

### 2. 安装依赖

在项目根目录运行 `uv sync`。

### 3. 准备 .env

如果项目根目录没有 `.env`，运行 `cp .env.example .env`（Windows：`copy .env.example .env`）。已经有了就不要覆盖。

### 4. 请用户申请并填写百炼 Key（这一步必须用户自己做）

把下面这段原样转告用户：

> 请打开 https://bailian.console.aliyun.com/cn-beijing/model/settings/api-key ，用阿里云账号登录（没有就注册，需要实名认证），第一次进入按提示开通百炼服务；确认左上角地域是「华北2（北京）」，点「创建 API Key」，复制 sk- 开头的那串。
> 然后用编辑器打开项目根目录的 `.env`，把第一行改成 `DASHSCOPE_API_KEY=sk-你复制的那串`，保存后告诉我"填好了"。
> 只体验 Demo 不需要 DeepSeek Key，那几行留空即可。

等用户说填好了再继续。

### 5. 自检

运行 `uv run python -m voice_s2s_lab.doctor`：

- 百炼 Key 一项是 [通过]、最后一行是"必需项全部通过"，就继续下一步；
- 提示"终端里有一个同名的空环境变量"：在同一个终端里先 `unset DASHSCOPE_API_KEY` 再运行后续命令；
- 提示"Key 无效或没有权限（401）"：请用户检查 Key 是否复制完整、百炼是否已开通、地域是否是北京，改好后再自检；
- DeepSeek Key 显示 [提示] 是正常的，体验 Demo 不需要它；
- Demo 端口显示"已被占用"：多半是 Demo 已经在运行，让用户直接打开 http://localhost:8765 。

### 6. 启动 Demo

运行 `uv run python -m voice_s2s_lab.demo`。这是一个常驻服务，要在后台或单独的终端里运行，不要等它结束。
启动后会自动打开浏览器；如果你的环境打不开浏览器，就让用户手动访问 http://localhost:8765 （推荐 Chrome / Edge / Safari）。

然后告诉用户：

> 点圆球开始通话，并允许使用麦克风。直接说话，停顿一下它就会回答；会议室会随你的指令变化。
> 可以试试：「开灯」「空调调到二十六度」「声音太小了」「切到 HDMI」，或者连着说「打开空调」「再低两度」「算了还是关掉吧」。
> 说「挂了」「再见」或点"挂断"结束；刷新页面会议室恢复初始状态。

### 启动 Live Demo

Live Demo 和上面的 Demo 可以同时开着对比。除了百炼 Key，还需要下面两项，缺少任何一项都无法启动：

- `DASHSCOPE_WORKSPACE_ID`：业务空间 ID，地域是北京。
- `DEEPSEEK_API_KEY`：后台的 DeepSeek 要用。申请方式见文末「如果用户还想跑评测」。上面第 4 步说的「只体验 Demo 可以不填」只对普通 Demo 成立。

运行 `uv run python -m voice_s2s_lab.demo_live`。这是常驻服务，不要等它结束。浏览器没自动打开就访问 http://localhost:8766 。

按连接时长计费，没人说话也会计费。用完让用户点挂断（说「再见」不一定会自动挂断），再停掉这个进程。

### 7. 收尾

用户体验完想关掉时，停止 Demo 进程即可（前台运行就是 Ctrl+C）。

## 如果用户还想跑评测

需要 DeepSeek Key：请用户在 https://platform.deepseek.com/api_keys 创建（需要先充少量余额），自己填到 `.env` 的 `DEEPSEEK_API_KEY`。自检通过后，按 `results/README.md` 的「自己重跑」运行，先用 `--cases c06,x06,m02` 跑几条确认没问题，再问用户要不要跑全量。
