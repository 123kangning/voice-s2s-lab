"""Live 体验 Demo：全双工语音模型在前台听和说，办事全部委托给后台的 DeepSeek（live_agent.py）。

  uv run python -m voice_s2s_lab.demo_live   # http://localhost:8766，可以和 demo（8765）同时开着对比

和 demo.py（Realtime）的区别：
1. 模型边说边听，何时开口、停下由它自己决定。没有轮次，也没有「这次回答结束」的事件，所以设备可能在它说话时就动了。
2. 前台不带工具。2026-12-23 实测让前台直接调工具，普通指令 21 次有 11 次没调，所以全部委托。
3. 插话只影响说话，不会取消后台正在办的事。
4. 对话字幕由我们保存，只用于页面显示和断线重连后写进新会话的提示词；交给后台的对话用百炼随委托带来的。
需要 .env 里的 DASHSCOPE_WORKSPACE_ID（Live 只支持业务空间专属域名）和 DEEPSEEK_API_KEY。按连接时长计费，静音也算。
"""

from __future__ import annotations

import argparse
import array
import asyncio
import base64
import json
import threading
from typing import Any

from websockets.asyncio.server import ServerConnection

from voice_s2s_lab.config import dashscope_config, deepseek_config
from voice_s2s_lab.demo import MAX_RECOVER, _close_quietly, classify_error, main
from voice_s2s_lab.demo_log import SessionLog
from voice_s2s_lab.live_agent import Hooks, LiveAgent, Task
from voice_s2s_lab.room import Room

PORT = 8766
FRONT_MODEL = "qwen-audio-4.0-realtime-preview"  # 全双工固定用它；连接地址里的模型名是 LiveDemoSession.MODEL
# 结构照 OpenAI 的 GPT-Live 提示词模板（保留它建议的三个英文标题），只填会议室的内容：
# https://developers.openai.com/api/docs/guides/live-prompting
FRONT_PROMPT = """\
你是会议室的语音助手，态度沉着、友好。
说话亲切自然，用简短的中文口语，一般一到两句话。表达清楚直接，避免过分热情。
如果用户感到沮丧，先简短表示理解，再着重说明下一步可以怎么做。

Backchannel policy: 适度给出倾听反馈。自然地表示自己在听，避免干扰主要回复。

Interruption policy: 用户打断时，停止说话，听对方说。

Delegation policy:
Backend tools:
- 设备：控制灯、电视、投屏和画面来源、空调、音量，查询它们的状态
- 会议：签到、签出、报修
- 通话：挂断电话

遇到以下情况时，将任务委派给后端：
- 处理请求需要用到后端功能或进行仔细推理。
- 用户的更正改变了先前要求处理的任务。
- 用户回答了后端提出的问题，比如确认或取消。
- 用户告别或要结束通话：由你简短道别，同时委派后端挂断。

遇到以下情况时，不要委派：
- 用户打招呼或闲聊，直接回应。
- 根据对话内容或仍然有效的结果就能回答。
- 需要先简短追问，才能弄清用户的请求。

如果回答依赖后端处理结果，请先将任务委派给后端，再作答。委派时完整保留用户的原话和条件。
等待期间不要猜测结果，也不要说已经做好。"""
SILENCE_PEAK = 100  # 峰值低于它的算静音帧
# 服务端不说话时也一直推静音帧。说话中间的停顿要照播，否则会卡；连续静音这么久才算说完，之后的不发给页面，否则页面一直显示「正在回答」。
# 做法和 1.5 秒都来自阿里开源的 qwen-audio-agent（qwen-live-protocol.mjs 的 outputIdleMs）
OUTPUT_IDLE_S = 1.5
CLOSE_TIMEOUT_S = 2  # 发出 session.close 后最多等这么久，和百炼官方示例一致


def is_silent(pcm: bytes) -> bool:
    samples = array.array("h", pcm)
    return not samples or max(max(samples), -min(samples)) < SILENCE_PEAK


class LiveDemoSession:
    """一个浏览器连接对应一个 Live 会话、一个后台 agent 和一个虚拟会议室。"""

    MODEL = "qwen-audio-3.1-live"

    def __init__(self, ws: ServerConnection, loop: asyncio.AbstractEventLoop, client, cfg) -> None:
        self.ws, self.loop = ws, loop
        self.room = Room()
        self.connect_session = lambda: client.audio.live.connect(model=self.MODEL)
        self.session = self.connect_session()
        self.agent = LiveAgent(deepseek_config(), self.room, Hooks(self._progress, self._tool_done, self._finished, self._log))
        self.lock = threading.RLock()
        self.closed = self.ending = False
        self.failures = 0
        self.quiet_s = OUTPUT_IDLE_S  # 助手已经连续静音多久；到 OUTPUT_IDLE_S 就是没在说话
        self.dialog: list[list[str]] = []  # [说话人, 文字]，同一个人连续说的合并成一条
        self.reader: threading.Thread | None = None  # 读当前会话事件的线程
        self.tasks: dict[str, Any] = {}  # 正在办的委托 → 它所属的会话；重连后旧委托的编号就失效了
        self.log: SessionLog | None = None

    def push(self, message: dict[str, Any] | bytes) -> None:
        data = message if isinstance(message, bytes) else json.dumps(message, ensure_ascii=False)
        asyncio.run_coroutine_threadsafe(self.ws.send(data), self.loop)

    def _log(self, direction: str, kind: str, **fields: Any) -> None:
        if self.log is not None:
            self.log.write(direction, kind, **fields)

    def start(self) -> None:
        self.log = SessionLog.open()
        print(f"排查日志：{self.log.display}", flush=True)
        self._open()
        self.push({"type": "state", "state": self.room.state})

    def _open(self) -> None:
        self.session.connect()
        instructions = FRONT_PROMPT
        if self.dialog:
            instructions += "\n刚才断线重连过，这是之前的对话，接着聊，不要重复办已经办过的事：\n" + self._transcript()
        self.session.update_session(
            model=FRONT_MODEL, instructions=instructions, modalities=["text", "audio"],
            turn_detection={"type": "duplex"}, delegation={"type": "client"},
        )
        self._log("→", "session.update")
        self.reader = threading.Thread(target=self._read_events, args=(self.session,), daemon=True)
        self.reader.start()

    def close(self) -> None:
        """按官方流程结束：发 session.close，等服务端回 session.closed（带最终计费时长）再断开。"""
        self.closed = True
        self._send(self.session.end_session)
        self.reader.join(CLOSE_TIMEOUT_S)
        _close_quietly(self.session)
        self._log("·", "close")
        if self.log is not None:
            self.log.close()
            self.log = None

    def on_played(self, seq: int) -> None:
        """Realtime 版页面协议里的「播完了」；Live 不等播完，用不到。"""

    def _transcript(self) -> str:
        return "\n".join(f"{who}：{text}" for who, text in self.dialog)

    def _read_events(self, session) -> None:
        reason = "Live 会话被服务端关闭"
        try:
            for event in session.events():
                with self.lock:
                    if session is not self.session:
                        return
                    self._on_event(session, event)
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"
            self._log("·", "reader_error", name=type(exc).__name__, message=str(exc)[:300])
        self._recover(session, reason)

    def _on_event(self, session, event: dict[str, Any]) -> None:
        kind = event["type"]
        if kind in ("session.usage.updated", "session.closed"):
            self._log("←", kind, seconds=(event.get("usage") or {}).get("seconds"))
        elif self.closed:  # 页面已断开，只等 session.closed
            return
        elif kind == "session.output_audio.delta":
            pcm = base64.b64decode(event["delta"])
            self.quiet_s = self.quiet_s + len(pcm) / 2 / 24000 if is_silent(pcm) else 0.0
            if self.quiet_s < OUTPUT_IDLE_S:
                self.push(pcm)
        elif kind == "session.output_audio.interrupted":
            self._log("←", kind)
            self.quiet_s = OUTPUT_IDLE_S
            self.push({"type": "interrupt"})
        elif kind == "session.input_transcript.delta":
            self._on_heard(event.get("delta", ""))
        elif kind == "session.output_transcript.delta":
            self.failures = 0  # 能开口说话，说明会话是好的
            self._add_dialog("助手", event.get("delta", ""))
            self._log("←", kind, text=event.get("delta", ""))
            self.push({"type": "assistant_delta", "text": event.get("delta", "")})
        elif kind == "session.delegation.created":
            self._on_delegation(session, event)
        elif kind == "error":
            error = event.get("error") or {}
            self._log("←", kind, error=error)
            message = classify_error(error)[1]
            if message:
                self.push({"type": "error", "message": message})
        else:
            self._log("←", kind)

    def _on_heard(self, text: str) -> None:
        if not self.dialog or self.dialog[-1][0] != "用户":
            self.push({"type": "new_turn"})
        self._add_dialog("用户", text)
        self._log("←", "session.input_transcript.delta", text=text)
        self.push({"type": "user", "text": self.dialog[-1][1]})

    def _add_dialog(self, who: str, text: str) -> None:
        if self.dialog and self.dialog[-1][0] == who:
            self.dialog[-1][1] += text
        else:
            self.dialog.append([who, text])

    def _on_delegation(self, session, event: dict[str, Any]) -> None:
        messages = (event.get("context") or {}).get("messages") or []
        said = [m for m in messages if m.get("role") == "user"]
        last = said[-1] if said else {}
        task = Task(
            id=event["delegation_id"], summary=event.get("summary") or "", user_text=last.get("content") or "",
            dialog="\n".join(f"{'用户' if m.get('role') == 'user' else '助手'}：{m.get('content') or ''}" for m in messages),
            utterance=last.get("item_id") or "",
        )
        self._log("←", event["type"], delegation_id=task.id, summary=task.summary, user_text=task.user_text, item_id=task.utterance)
        self.tasks[task.id] = session
        self.push({"type": "speech_stopped"})  # 页面不说话时显示「思考中」
        self.agent.submit(task)

    # —— 以下三个由后台线程调用 ——

    def _progress(self, task: Task, text: str) -> None:
        with self.lock:
            if not self.closed and self.tasks.get(task.id) is self.session:
                self._send(lambda: self.session.append_thinking(text, delegation_id=task.id))

    def _tool_done(self, name: str, args: dict[str, Any], result: dict[str, Any]) -> None:
        with self.lock:
            if self.closed:
                return
            self._log("·", "tool", name=name, ok=result.get("ok"), error=result.get("error"))
            self.push({"type": "tool", "name": name, "args": args, "result": result, "ms": None})
            self.push({"type": "state", "state": self.room.state})

    def _finished(self, task: Task, reply: str, hangup: bool) -> None:
        with self.lock:
            session = self.tasks.pop(task.id, None)
            if self.closed:
                return
            if not self.tasks:
                self.push({"type": "assistant_done", "final": True})
            if hangup:  # 道别由前台说；页面把手头的声音播完再断开
                self.ending = True
                self.push({"type": "hangup"})
            elif session is self.session:
                self._log("→", "session.commentary.append", delegation_id=task.id, content=reply)
                self._send(lambda: self.session.append_commentary(reply, delegation_id=task.id))

    def _send(self, send) -> None:
        """会话刚好断开时发送会报错：这里只记下来，重连由读事件线程处理。"""
        try:
            send()
        except Exception as exc:
            self._log("·", "send_error", name=type(exc).__name__, message=str(exc)[:300])

    def _recover(self, session, reason: str) -> None:
        """会话意外结束时换一个接着聊；连续 MAX_RECOVER 次没恢复才挂断，能正常说话就清零。"""
        with self.lock:
            if self.closed or self.ending or session is not self.session:
                return
            self._log("·", "recover", failures=self.failures, reason=reason[:300])
            _close_quietly(session)
            self.push({"type": "assistant_done", "final": True})
            while self.failures < MAX_RECOVER:
                self.failures += 1
                try:
                    self.session = self.connect_session()
                    self._open()
                    self.push({"type": "error", "message": "连接中断，已自动重新连上，可以接着说。"})
                    return
                except Exception as exc:
                    _close_quietly(self.session)
                    reason = f"{type(exc).__name__}: {exc}"
                    self._log("·", "recover_failed", failures=self.failures, message=reason[:300])
            self.push({"type": "error", "message": f"连接中断，重连也没有成功：{reason}"})
            self.ending = True
            self.push({"type": "hangup"})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    args = parser.parse_args()
    if not dashscope_config().workspace:
        raise SystemExit("缺少 DASHSCOPE_WORKSPACE_ID：Live 只支持业务空间专属域名，请在 .env 中配置（北京地域）")
    deepseek_config()  # 缺 key 时启动就报错，不等到第一次办事
    asyncio.run(main(open_browser=not args.no_open, session_class=LiveDemoSession, port=PORT))
