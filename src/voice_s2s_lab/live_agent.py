"""Live 的后台：前台语音模型把活委托过来，这里用 DeepSeek 循环调工具，办完把结果交回前台去说。

每次委托一个线程，互不等待（电视开机期间照样能关灯）；发给同一台设备的调用按顺序排队。
按 OpenAI「接入已有 agent」的官方写法，每次委托单独调一次后台，请求里带上最近的对话（百炼随委托给的）和任务状态（我们记的）：
https://developers.openai.com/api/docs/guides/live-migration#connect-your-existing-agent
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from typing import Any, Callable

from openai import OpenAI

from voice_s2s_lab.config import DeepSeekConfig
from voice_s2s_lab.demo import CONFIRM_TOOLS, END_CALL, NEED_CONFIRM, REPEAT_LIMIT, TV_TOOLS, call_device
from voice_s2s_lab.room import TOOLS, Room, parse_args

SWITCHES = {"set_light": "灯", "set_tv_power": "电视", "set_ac_power": "空调"}
BACKEND_PROMPT = (
    "你是会议室控制的后台。前台语音助手负责听和说，把任务转给你；你调用工具办事，最后的回复由前台说给用户听。\n"
    "只办「这次的任务」。任务摘要可能漏掉条件，和用户原话不一致时以原话为准。\n"
    "互不相关的操作一起调用。用户说了先后顺序时，一次只调用一步，等它返回再调用下一步。\n"
    "带条件的请求，先查状态再判断；条件不满足就什么都不改，并告诉用户原因。\n"
    "「其他任务」是这通电话里已经交给你的：「正在办」的会自己继续办完，包括还没列出来的步骤。"
    "这次的任务如果和它是同一件事，或只是补充要求、问进度，就不要调用工具，直接回答它办到哪一步、还差什么。\n"
    "用户反悔时，再调用一次相反的操作；已发给设备的操作收不回来，设备会按顺序执行。\n"
    "没有对应工具的功能，直接说明暂不支持。\n"
    "用户要结束通话时调用 end_call。道别由前台说，不用你说。\n"
    "回复用简短自然的中文口语，一般一到两句话，不用列表和符号。只说工具已经返回的结果；还没返回的，说还在进行中。"
)


def _spoken(name: str, args: dict[str, Any]) -> str:
    """操作的自然语言说法，发给前台的进度用它：前台可能照着念，不能出现函数名。"""
    if name in SWITCHES:
        return ("打开" if args.get("on") else "关闭") + SWITCHES[name]
    description = next((tool["function"]["description"] for tool in TOOLS if tool["function"]["name"] == name), "未知操作")
    return description.split("。")[0]


@dataclass
class Task:
    """前台的一次委托。"""

    id: str
    summary: str
    user_text: str  # 用户原话
    dialog: str  # 最近的对话，百炼随委托给的
    utterance: str  # 这句原话的编号（服务端给的 item_id），用来判断确认是不是提问之后新说的一句
    steps: list[list[str | None]] = field(default_factory=list)  # 做过的操作：[说明, 结果]，结果为 None 表示还没返回
    reply: str | None = None  # 办完后给用户的话；None 表示还在办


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
        self.tasks: list[Task] = []  # 这通电话里的所有任务
        self.pending: dict[tuple[str, str], Task] = {}  # 待用户确认的调用 → 提出它的任务

    def submit(self, task: Task) -> threading.Thread:
        thread = threading.Thread(target=self._run, args=(task,), daemon=True)
        thread.start()
        return thread

    def _run(self, task: Task) -> None:
        with self.lock:
            self.tasks.append(task)
            asked_before = [key for key, asked in self.pending.items() if asked.utterance != task.utterance]
        try:
            reply, hangup = self._loop(task)
        except Exception as exc:  # 后台出错也要给前台一个交代，否则用户一直等不到结果
            self.hooks.log("·", "backend_error", name=type(exc).__name__, message=str(exc)[:300])
            reply, hangup = "后台处理出错，这次没有办完，请用户再说一遍。", False
        with self.lock:
            task.reply = reply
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
            others = "\n".join(self._describe(other) for other in self.tasks if other is not task)
            pending = [f"{name}({args})" for (name, args), asked in self.pending.items() if asked.utterance != task.utterance]
        parts = [f"最近的对话：\n{task.dialog}"]
        if others:
            parts.append(f"其他任务：\n{others}")
        if pending:
            parts.append("已经问过用户、等待确认的操作：" + "；".join(pending) + "。用户这次同意了，就用同样的参数再调用一次。")
        parts.append(f"用户原话：{task.user_text}\n这次的任务：{task.summary}")
        if others:  # 紧跟任务再说一遍：2026-12-23 实测只写在系统提示词里，补充要求仍会重复办（2/6），两处都写是 0/12
            parts.append(
                "先看「其他任务」里正在办的，它们会自己办完，包括还没列出来的步骤。"
                "这次如果是同一件事，或只是补充要求、问进度，不要调用工具，直接回答进度；是新的事才去办。"
            )
        return "\n\n".join(parts)

    @staticmethod
    def _describe(task: Task) -> str:
        lines = [f"- 「{task.user_text}」（{task.summary}）{'正在办' if task.reply is None else '已办完'}"]
        if task.reply is None and not task.steps:
            lines.append("  - 刚接手，马上开始第一步")
        lines += [f"  - {label}：{'已发给设备，还没返回' if output is None else output}" for label, output in task.steps]
        if task.reply:
            lines.append(f"  - 已告诉用户：{task.reply}")
        return "\n".join(lines)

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
                with self.lock:
                    task.steps.append([f"{name}({arguments})", "还没执行，等用户确认"])
                self.hooks.tool_done(name, parse_args(arguments), NEED_CONFIRM)
            else:
                threads.append(self._start_device_call(task, call_id, name, arguments, outputs))
        for thread in threads:
            thread.join()
        return outputs

    def _start_device_call(
        self, task: Task, call_id: str, name: str, arguments: str, outputs: dict[str, str]
    ) -> threading.Thread:
        label, spoken = f"{name}({arguments})", _spoken(name, parse_args(arguments))
        step: list[str | None] = [label, None]
        lane = "tv" if name in TV_TOOLS else "other"

        def work(previous: threading.Thread | None) -> None:
            if previous is not None:
                previous.join()
            self.hooks.log("·", "tool_call", name=name, call_id=call_id)
            output = call_device(self.room, name, arguments)
            with self.lock:
                step[1] = output
            outputs[call_id] = output
            self.hooks.tool_done(name, parse_args(arguments), json.loads(output))
            self.hooks.progress(task, f"{spoken}：{'已完成' if json.loads(output).get('ok') else '失败'}。")

        with self.lock:
            task.steps.append(step)
            thread = threading.Thread(target=work, args=(self.lanes.get(lane),), daemon=True)
            self.lanes[lane] = thread
        self.hooks.progress(task, f"{spoken}：正在进行，还没有完成。")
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
