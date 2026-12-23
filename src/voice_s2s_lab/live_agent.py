"""Live 的后台：前台语音模型把活委托过来，这里用 DeepSeek 循环调工具，办完把结果交回前台去说。

每次委托一个线程，互不等待（电视开机期间照样能关灯）；发给同一台设备的调用按顺序排队。
委托之间不共享消息历史：每次都把最近的对话、还没办完的操作、待确认的操作写进请求，设备状态由模型自己查。
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from typing import Any, Callable

from openai import OpenAI

from voice_s2s_lab.config import DeepSeekConfig
from voice_s2s_lab.demo import CONFIRM_TOOLS, END_CALL, NEED_CONFIRM, REPEAT_LIMIT, TV_TOOLS, call_device
from voice_s2s_lab.room import SYSTEM_PROMPT, TOOLS, Room, parse_args

BACKEND_PROMPT = SYSTEM_PROMPT + (
    "\n你在后台办事，听和说由前台语音助手负责：你收到的是前台转来的任务，你最后的回复会由前台说给用户听。"
    "\n任务摘要可能漏掉条件，和用户原话不一致时以原话为准。只办这次任务，不要重复办对话里已经办过的事。"
    "\n带条件的请求，先查状态再判断；条件不满足就什么都不改，并告诉用户原因。"
    "\n「还没办完的操作」已经发给设备、正在执行，不要重复调用；用户问进度时，不调工具，直接回答还在进行中。"
    "这些操作收不回来；用户反悔时，再调用一次相反的操作，设备会按顺序执行。"
    "\n用户要结束通话时调用 end_call。道别由前台说，不用你说。"
)


@dataclass
class Task:
    """前台的一次委托。"""

    id: str
    summary: str
    user_text: str  # 用户原话
    dialog: str  # 最近的对话
    utterance: str  # 这句原话的编号（服务端给的 item_id），用来判断确认是不是提问之后新说的一句


@dataclass
class Hooks:
    """后台告诉会话发生了什么；都可能在后台线程里被调用。"""

    progress: Callable[[Task, str], None]  # 进度：让前台知道，不用说出来
    tool_done: Callable[[str, dict[str, Any], dict[str, Any]], None]  # 工具返回：(名字, 参数, 结果)
    finished: Callable[[Task, str, bool], None]  # 办完：(任务, 要说的话, 是否挂断)
    log: Callable[..., None] = field(default=lambda *args, **fields: None)


class LiveAgent:
    def __init__(self, cfg: DeepSeekConfig, room: Room, hooks: Hooks) -> None:
        self.model = cfg.model
        self.llm = OpenAI(api_key=cfg.api_key, base_url=cfg.base_url)
        self.room, self.hooks = room, hooks
        self.lock = threading.Lock()
        self.lanes: dict[str, threading.Thread] = {}  # 每台设备最近一次调用的线程，后来的排在它后面
        self.running: dict[object, str] = {}  # 还没返回的调用 → 说明；不用 call_id 做键，不同委托的可能重名
        self.pending: dict[tuple[str, str], Task] = {}  # 待用户确认的调用 → 提出它的任务

    def submit(self, task: Task) -> threading.Thread:
        thread = threading.Thread(target=self._run, args=(task,), daemon=True)
        thread.start()
        return thread

    def _run(self, task: Task) -> None:
        with self.lock:
            asked_before = [key for key, asked in self.pending.items() if asked.utterance != task.utterance]
        try:
            reply, hangup = self._loop(task)
        except Exception as exc:  # 后台出错也要给前台一个交代，否则用户一直等不到结果
            self.hooks.log("·", "backend_error", name=type(exc).__name__, message=str(exc)[:300])
            reply, hangup = "后台处理出错，这次没有办完，请用户再说一遍。", False
        with self.lock:
            for key in asked_before:  # 问过之后用户办了别的事、没有确认：作废，下次重新问
                if key in self.pending and self.pending[key].id != task.id:
                    del self.pending[key]
        self.hooks.finished(task, reply, hangup)

    def _loop(self, task: Task) -> tuple[str, bool]:
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": BACKEND_PROMPT},
            {"role": "user", "content": self._request(task)},
        ]
        last, repeats, hangup = None, 0, False
        while True:
            message = self.llm.chat.completions.create(
                model=self.model, messages=messages, tools=[*TOOLS, END_CALL],
                extra_body={"thinking": {"type": "disabled"}},
            ).choices[0].message
            if not message.tool_calls:
                return message.content or "", hangup
            calls = [(c.id, c.function.name, c.function.arguments or "{}") for c in message.tool_calls]
            messages.append({
                "role": "assistant", "content": message.content,
                "tool_calls": [{"id": i, "type": "function", "function": {"name": n, "arguments": a}} for i, n, a in calls],
            })
            outputs = self._call_tools(task, calls)
            messages += [{"role": "tool", "tool_call_id": i, "content": outputs[i]} for i, _, _ in calls]
            hangup = hangup or any(name == "end_call" for _, name, _ in calls)
            for _, name, arguments in calls:
                current = (name, parse_args(arguments))
                repeats = repeats + 1 if current == last else 1
                last = current
            if repeats >= REPEAT_LIMIT:
                return "同一个操作反复执行没有进展，已经停下。", hangup

    def _request(self, task: Task) -> str:
        with self.lock:
            running = list(self.running.values())
            pending = [f"{name}({args})" for (name, args), asked in self.pending.items() if asked.utterance != task.utterance]
        parts = [f"最近的对话：\n{task.dialog}"]
        if running:
            parts.append("还没办完的操作：" + "；".join(running))
        if pending:
            parts.append("已经问过用户、等待确认的操作：" + "；".join(pending) + "。用户这次同意了，就用同样的参数再调用一次。")
        parts.append(f"用户原话：{task.user_text}\n这次的任务：{task.summary}")
        return "\n\n".join(parts)

    def _call_tools(self, task: Task, calls: list[tuple[str, str, str]]) -> dict[str, str]:
        """同一批调用一起发出去，都返回后才继续；不同设备互不等待。"""
        outputs: dict[str, str] = {}
        threads = []
        for call_id, name, arguments in calls:
            if name == "end_call":
                outputs[call_id] = '{"ok": true}'
                self.hooks.tool_done(name, {}, {"ok": True})
            elif name in CONFIRM_TOOLS and not self._confirmed(task, name, arguments):
                outputs[call_id] = json.dumps(NEED_CONFIRM, ensure_ascii=False)
                self.hooks.tool_done(name, parse_args(arguments), NEED_CONFIRM)
            else:
                threads.append(self._start_device_call(task, call_id, name, arguments, outputs))
        for thread in threads:
            thread.join()
        return outputs

    def _start_device_call(
        self, task: Task, call_id: str, name: str, arguments: str, outputs: dict[str, str]
    ) -> threading.Thread:
        label = f"{name}({arguments})"
        key = object()
        lane = "tv" if name in TV_TOOLS else "other"

        def work(previous: threading.Thread | None) -> None:
            if previous is not None:
                previous.join()
            self.hooks.log("·", "tool_call", name=name, call_id=call_id)
            output = call_device(self.room, name, arguments)
            with self.lock:
                del self.running[key]
            outputs[call_id] = output
            self.hooks.tool_done(name, parse_args(arguments), json.loads(output))
            self.hooks.progress(task, f"{label} 已返回：{output}")

        with self.lock:
            self.running[key] = label
            thread = threading.Thread(target=work, args=(self.lanes.get(lane),), daemon=True)
            self.lanes[lane] = thread
        self.hooks.progress(task, f"{label} 已发给设备，还没有完成。")
        thread.start()
        return thread

    def _confirmed(self, task: Task, name: str, arguments: str) -> bool:
        """提出之后用户又说了一句，并且因此再次委托、再调同样的操作，才放行；否则记为待确认。"""
        key = (name, json.dumps(parse_args(arguments), sort_keys=True, ensure_ascii=False))
        with self.lock:
            asked = self.pending.get(key)
            if asked is not None and asked.utterance != task.utterance:
                del self.pending[key]
                return True
            self.pending[key] = task
            return False
