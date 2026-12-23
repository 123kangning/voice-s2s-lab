"""实时体验 Demo：浏览器说话，E1 实时模型回答，并在页面上看到虚拟会议室被工具操控的效果。

  uv run python -m voice_s2s_lab.demo        # 会自动打开 http://localhost:8765；加 --no-open 则不打开

工具、系统提示词、会议室状态都复用实验代码（room.py、e1_omni 的会话配置），区别有五处：
1. 开启服务端自动判停（像打电话），评测时是关掉的。所以这里看到的时延多了判停等待，不能和评测数据直接比。
2. 多一个 end_call 工具和一句提示词，用户说「挂了 / 再见」时模型道别后挂断。评测的工具和提示词不变。
3. 签出、报修要二次确认：第一次调用不执行，等用户下一句话之后同名同参再调一次才执行。评测里不确认。
4. 不限连续生成次数（评测是 5 次），只在同一工具同样参数连续调用 5 次时停下，演示「把功能都过一遍」时不会中途停下。
5. 设备接口按真实情况模拟：电视从关到开时，接口要卡 TV_ON_SECONDS 秒才返回（本来就开着、或者关电视都很快）。
   所有工具都在后台线程调用，返回了才回填结果，期间照常对话；工具描述里要求模型开电视前先说一声，免得用户以为卡住了。
   评测里立刻返回、描述不变。

浏览器 ←→ 本服务（WebSocket）：上行是 16kHz PCM 二进制帧和 played 消息（某段回复播完了）；下行是 24kHz PCM 二进制帧
（回复语音）和 JSON 消息（state / user / speech_stopped / assistant_delta / assistant_done / tool / interrupt / latency /
await_playout / hangup / error）。带工具的回复等页面回报播完才执行工具，播放进度以页面为准，服务端不估算。
页面的 3D 会议室用 three.js（static/three/，MIT 协议），由本服务直接提供。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import copy
import json
import random
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any, Callable, Literal

from dashscope.errors import DashScopeError
from websockets.asyncio.server import ServerConnection, serve
from websockets.datastructures import Headers
from websockets.http11 import Request, Response

from voice_s2s_lab.config import dashscope_client, dashscope_config
from voice_s2s_lab.demo_log import SessionLog, sdk_error_fields
from voice_s2s_lab.e1_omni import OmniRunner
from voice_s2s_lab.room import Room, parse_args

END_CALL = {
    "type": "function",
    "function": {
        "name": "end_call",
        "description": "结束本次通话。用户表示要挂断、说再见或没有其他事了时调用。",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
}
END_CALL_PROMPT = "\n用户表示要结束通话（比如挂了吧、再见、没事了）时，调用 end_call，调用后会让你说一句简短的道别。"

# 只能语音交互，确认也靠语音：代码要求两次调用之间隔着一句用户的话，模型没法在同一次回答里自己确认自己。
# 规则只在代码里，提示词不提：提前告诉模型「有重要操作」会让它对整个请求都变谨慎，说明等它真调到时由工具结果给。
CONFIRM_TOOLS = ("check_out", "report_issue")
NEED_CONFIRM = {
    "ok": False,
    "need_confirm": True,
    "message": "还没执行。这是重要操作，需要二次确认：请告诉用户需要二次确认，再复述要做的事并询问是否确认；"
    "用户同意后再用同样的参数调用一次。以后遇到签出、报修也直接调用工具，确认由系统发起，调用前不要自己先问。"
    "其他操作不受影响，照常执行。",
}

# 不限总步数（「把功能都过一遍」很长但正常，用户开口也能随时打断）；只防死循环：同一工具同样参数连续调这么多次就不再请求
REPEAT_LIMIT = 5
MAX_RECOVER = 2  # 会话意外断开时连续重连的次数上限，超过就挂断

TV_ON_SECONDS = (10, 15)  # 模拟真实电视从关到开的耗时范围，每次随机，调用方事先不知道要多久
TV_TOOLS = ("set_tv_power", "set_screen_source")  # 都发给电视，要排队
# 工具等电视真正打开才返回，期间模型不会说话，所以要它调用前先说一声。不说明原因、只写「先告诉用户」时，
# 一句话里有多个动作就常常不说（2026-12-22 实测 5/10，这样写 10/10）
TV_ON_HINT = (
    "打开电视比较慢，要等电视真正打开才有结果，期间用户听不到任何声音，会以为卡住了。"
    "所以打开电视时，必须先说一句话告诉用户正在打开电视、请稍等，再在同一次回答里调用本工具。"
    "每次耗时不一样，不要说需要多长时间。"
    "工具返回结果之前，电视都还没打开：这期间用户说别的事就照常处理，提到电视只能说还在打开，不能说已经打开。"
    "关闭电视很快，直接调用。"
)
# 结果只有 ok 时，模型会当成「指令已收到」，电视亮了还说「正在打开，请稍等」（2026-12-22 实测）
TV_ON_DONE = "电视已经打开，不用再等。"
TV_ALREADY_ON = "电视本来就开着，不用等。"
DEVICE_TIMEOUT_S = 60  # 从真正发给设备算起，排队的时间不算
# 超时只说明没等到结果，设备可能做了也可能没做，所以不自动重试
DEVICE_TIMEOUT = {
    "ok": False, "error": "timeout",
    # 不写明「已经不再等」，模型会接着说「正在打开，请稍等」（2026-12-23 实测 3/3）
    "message": "等待已经结束：设备没有响应，不确定有没有成功。现在告诉用户设备没有响应、不确定是否成功，并问要不要查一下状态或再试一次。"
    "不要说正在进行或请稍等，也不要说已经做好；用户同意前不要重试。",
}

PORT = 8765
PAGE = Path(__file__).with_name("demo.html")
THREE = Path(__file__).with_name("static") / "three"  # 页面 3D 场景用的 three.js，随仓库分发，不走 CDN
STATIC = {f"/static/three/{name}": THREE / name for name in ("three.module.js", "three.core.js", "OrbitControls.js")}
KEY_HINT = "请检查 .env 里的 DASHSCOPE_API_KEY 是否正确，以及阿里云百炼是否已开通（北京地域）。"


def classify_error(error: dict[str, Any]) -> tuple[Literal["retry_turn", "notify", "fatal"], str | None]:
    """把服务商（百炼）的错误翻译成 Demo 的处理方式。服务商特有的错误码只出现在这里，换服务商只改这一处。

    返回 (动作, 给用户看的话)：
      retry_turn  用户的话进了历史，但服务端没回答，补答一次
      notify      告诉用户，会话照常；如果服务端随后关了会话，由 _recover 重连兜底
      fatal       会话不可用，交给 _recover 重连
    """
    if error.get("type") != "invalid_request_error":
        return "fatal", None
    if error.get("param") == "input_audio_buffer.speech_stopped":
        # 我们手动发起的回复还没说完时用户又说了一句（2026-12-09 实测）
        return "retry_turn", None
    if error.get("code") == "data_inspection_failed":
        # 内容安全审核拦下了用户的话，之后会话不可用（2026-12-22 实测）
        return "notify", "这句话没通过服务商的内容安全审核。"
    return "notify", json.dumps(error, ensure_ascii=False)


def call_device(room: Room, name: str, arguments: str) -> str:
    """模拟设备接口：和真实接口一样，设备做完才返回，慢的时候会一直卡着。换成真实设备时替换这里。"""
    turning_on = name == "set_tv_power" and bool(parse_args(arguments).get("on"))
    was_on = room.state["tv"]["on"]
    if turning_on and not was_on:
        time.sleep(random.uniform(*TV_ON_SECONDS))
    result = json.loads(room.execute_json(name, arguments))
    if turning_on and result["ok"]:
        result["message"] = TV_ALREADY_ON if was_on else TV_ON_DONE
    return json.dumps(result, ensure_ascii=False)


def call_device_or_timeout(room: Room, name: str, arguments: str) -> str:
    """最多等 DEVICE_TIMEOUT_S 秒。超时后那次调用没法中止，只是不再等它，同一台设备后面的操作接着做。"""
    outputs: list[str] = []
    thread = threading.Thread(target=lambda: outputs.append(call_device(room, name, arguments)), daemon=True)
    thread.start()
    thread.join(DEVICE_TIMEOUT_S)
    return outputs[0] if outputs else json.dumps(DEVICE_TIMEOUT, ensure_ascii=False)


def _demo_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """评测工具加上 Demo 自己的：开电视的描述补一段说明，多一个 end_call。不改动评测共用的 TOOLS。"""
    tools = copy.deepcopy(tools)
    for tool in tools:
        if tool["function"]["name"] == "set_tv_power":
            tool["function"]["description"] += TV_ON_HINT
    return [*tools, END_CALL]


def _close_quietly(session) -> None:
    """关掉一个已经断了或只开了一半的实时会话；它本来就坏了，关的时候再报错也不用管。"""
    try:
        session.close()
    except Exception:
        pass


def _serve_page(connection: ServerConnection, request: Request) -> Response | None:
    if request.headers.get("Upgrade", "").lower() == "websocket":
        return None  # 交给 WebSocket 处理
    if request.path in STATIC:
        body = STATIC[request.path].read_bytes()
        return Response(200, "OK", Headers([("Content-Type", "text/javascript; charset=utf-8")]), body)
    body = PAGE.read_bytes()
    return Response(200, "OK", Headers([("Content-Type", "text/html; charset=utf-8")]), body)


class DemoSession:
    """一个浏览器连接对应一个实时会话和一个虚拟会议室；读事件在后台线程，结果推回浏览器。"""

    def __init__(self, ws: ServerConnection, loop: asyncio.AbstractEventLoop, client, cfg) -> None:
        self.ws, self.loop = ws, loop
        self.room = Room()
        self.connect_session = lambda: client.audio.realtime.connect(model=cfg.omni_model)
        self.session = self.connect_session()
        self.closed = False  # 页面断开：实时会话随之关闭，不再重连
        self.failures = 0  # 连续意外断开的次数；一轮对话正常完成就清零
        config = OmniRunner(client, cfg)._session_config()
        config.pop("turn_detection")  # 用服务端默认的自动判停
        config["tools"] = _demo_tools(config["tools"])
        config["instructions"] += END_CALL_PROMPT
        self.config = config
        self.ending = False  # 模型已调用 end_call，等道别那一轮说完就挂断
        self.playout_seq = 0  # await_playout 的编号，跨会话递增，旧会话迟到的「播完了」对不上
        self.lanes: dict[str, threading.Thread] = {}  # 每台设备最近一次调用的线程，后来的排在它后面；重连不影响
        self.lock = threading.RLock()  # 读事件线程、页面「播完了」消息、工具线程都会改会话状态
        self._reset_turn_state()
        self.log: SessionLog | None = None
        self.speech_stopped_at: float | None = None
        self.first_audio_sent = False

    def push(self, message: dict[str, Any] | bytes) -> None:
        data = message if isinstance(message, bytes) else json.dumps(message, ensure_ascii=False)
        asyncio.run_coroutine_threadsafe(self.ws.send(data), self.loop)

    def start(self) -> None:
        self.log = SessionLog.open()
        print(f"排查日志：{self.log.display}", flush=True)
        self._open()
        self.push({"type": "state", "state": self.room.state})

    def _open(self) -> None:
        """连上实时会话并开始读事件；首次连接和断线重连都走这里。"""
        self.session.connect()
        self.session.send_event({"type": "session.update", "session": self.config})
        self._log("→", "session.update")
        threading.Thread(target=self._read_events, args=(self.session,), daemon=True).start()

    def close(self) -> None:
        self.closed = True
        self.session.close()
        self._log("·", "close")
        if self.log is not None:
            self.log.close()
            self.log = None

    def _log(self, direction: str, kind: str, **fields: Any) -> None:
        if self.log is not None:
            self.log.write(direction, kind, **fields)

    def _read_events(self, session) -> None:
        calls: list[dict[str, Any]] = []
        spoke = False  # 这一轮 response 是否已经出过声音
        try:
            for event in self._events(session):
                with self.lock:
                    if session is not self.session:  # 已经重连换了新会话，旧会话迟到的事件不处理
                        return
                    if self.log is not None:
                        self.log.server(event)
                    kind = event.get("type")
                    if kind == "input_audio_buffer.speech_started":
                        self.user_talking = True
                        self._run_awaiting_now()
                        self.last_call, self.repeats = None, 0  # 新的一句，重复次数重新算
                        self.push({"type": "interrupt"})  # 用户开口：页面立刻停掉正在播的回复
                    elif kind == "input_audio_buffer.speech_stopped":
                        self.speech_stopped_at, self.first_audio_sent = time.monotonic(), False
                        self.push({"type": "speech_stopped"})  # 页面切到「思考中」，开始这一轮的时间线
                    elif kind == "conversation.item.input_audio_transcription.completed":
                        self.push({"type": "user", "text": event.get("transcript", "")})
                    elif kind == "response.audio.delta":
                        if not self.first_audio_sent and self.speech_stopped_at is not None:
                            self.first_audio_sent = True
                            self.push({"type": "latency", "ms": self._since_stop()})
                        self.push(base64.b64decode(event["delta"]))
                        spoke = True
                    elif kind == "response.audio_transcript.delta":
                        self.push({"type": "assistant_delta", "text": event.get("delta", "")})
                    elif kind == "response.function_call_arguments.done":
                        calls.append(event)
                    elif kind == "input_audio_buffer.committed":
                        self.user_turn += 1  # 用开口计数不行：我们发起的回答可能在用户开口后才开始、却看不到这句话
                    elif kind == "response.created":
                        self.response_turn = self.user_turn
                        self.create_inflight = False
                        self.user_talking = False
                        self.response_open += 1
                    elif kind == "response.done":
                        self._note_response_closed()
                        if (event.get("response") or {}).get("status") == "cancelled":
                            # 用户开口打断。calls 里可能已有工具：不执行、不回填。
                            # 若这句新的话服务端没自动回答，再补一次。
                            calls = []
                            spoke = False
                            self._answer_if_owed()
                            continue
                        self.failures = 0  # 正常答完一轮，说明会话是好的
                        self.push({"type": "assistant_done"})
                        if self.ending:  # 道别那一轮说完了
                            self.push({"type": "hangup"})  # 页面等道别播完再断开
                            return
                        if calls:
                            # 播放进度只有页面知道：让页面这段播完回一句「播完了」，那时再执行（on_played）
                            self.playout_seq += 1
                            self.awaiting = (self.playout_seq, calls, spoke)
                            self._log("→", "await_playout", id=self.playout_seq)
                            self.push({"type": "await_playout", "id": self.playout_seq})
                            calls = []
                        elif self.owe_reply:
                            self._respond()
                        spoke = False
        except Exception as exc:  # 连接断开、服务端报错，或读事件时自己的代码出错
            reason = f"{type(exc).__name__}: {exc}"
            self._log("·", "reader_error", name=type(exc).__name__, message=str(exc)[:300])
        else:
            reason = "实时会话被服务端关闭"
        self._recover(session, reason)

    def _recover(self, session, reason: str) -> None:
        """会话意外结束时不让通话跟着断：换一个新会话接着聊，设备状态保留（对话历史在服务端，没法带过去）。
        连续 MAX_RECOVER 次没恢复（建连失败、或连上后又马上断，比如 Key 失效）才说明原因并挂断；正常答完一轮清零。"""
        with self.lock:
            if self.closed or self.ending or session is not self.session:
                return  # 用户挂断、道别后挂断，或已经换了新会话：断开是预期的
            self._log("·", "recover", failures=self.failures, reason=reason[:300])
            _close_quietly(session)
            self._reset_turn_state()
            # 页面可能停在「思考中」（被中断的那次回答永远等不到结束）：不管重连成不成，都先让它回到可说话的状态
            self.push({"type": "assistant_done", "final": True})
            while self.failures < MAX_RECOVER:  # 连上后又马上断，会再进来，和建连失败一起计数
                self.failures += 1
                try:
                    self.session = self.connect_session()
                    self._open()
                    self.push({"type": "error", "message": "连接中断，已自动重新连上，可以接着说。之前聊的内容模型不记得了，会议室设备状态保留。"})
                    return
                except Exception as exc:
                    _close_quietly(self.session)
                    reason = f"{type(exc).__name__}: {exc}"
                    self._log("·", "recover_failed", failures=self.failures, message=reason[:300])
            lowered = reason.lower()
            # 只有鉴权失败才提示去查 Key；限流等其他错误不要带上这句
            if "401" in lowered or "auth" in lowered or "apikey" in lowered:
                reason += "\n" + KEY_HINT
            self.push({"type": "error", "message": f"连接中断，重连也没有成功：{reason}"})
            self.ending = True
            self.push({"type": "hangup"})  # 页面播完已有的语音再断开，显示「通话已结束」

    def _reset_turn_state(self) -> None:
        """跟着实时会话走的状态。会话一换（重连）就从头开始：旧会话里的计数、待确认、待播完的工具都作废。"""
        self.user_turn = 0  # 用户说完、进了对话历史的句数，用来判断两次调用之间用户有没有说过话
        self.response_turn = 0  # 当前这次回答开始生成时的 user_turn，即模型生成它时看到了几句用户的话
        # 待确认的调用：(工具名, 参数) → 提出时的 response_turn。按调用分开记，签出和报修、不同类别的报修同时提出时互不覆盖
        self.pending: dict[tuple[str, str], int] = {}
        self.last_call: tuple[str, dict[str, Any]] | None = None  # 这次用户开口后最近一次工具调用 (工具名, 参数)
        self.repeats = 0  # last_call 连续出现的次数；到 REPEAT_LIMIT 就不再 response.create
        self.owe_reply = False  # 用户的话在我们手动发起的 response 进行中被判停，服务端没自动回答，要补一次
        self.response_open = 0  # 已收到 response.created、还没收到 response.done 的个数
        self.create_inflight = False  # 已发出 response.create，服务端还没确认
        self.user_talking = False  # 用户已开口、服务端还没开始回答这句
        # 带工具的回复要等页面播完才执行：(编号, 工具调用, 这段是否出过声音)。生成比播放快，按生成完执行会「话没说到、设备先动」
        self.awaiting: tuple[int, list[dict[str, Any]], bool] | None = None

    def _events(self, session):
        """读服务端事件。请求类错误（invalid_request_error）SDK 会抛出，处理后接着读；会话因此关闭时由 _recover 重连。"""
        while True:
            try:
                yield from session.events()
                return
            except DashScopeError as exc:
                self._log("←", "_sdk_error", **sdk_error_fields(exc.body))
                action, message = classify_error((exc.body if isinstance(exc.body, dict) else {}).get("error") or {})
                if action == "fatal":
                    raise  # 交给 _read_events → _recover 重连
                if message:
                    self.push({"type": "error", "message": message})
                if action == "retry_turn":
                    with self.lock:
                        self.owe_reply = True
                        self._answer_if_owed()  # 当前 response 已经结束时，不会再有 response.done 来触发补答

    def on_played(self, seq: int) -> None:
        """页面报告第 seq 段回复已播完：这时才执行它带的工具，再请求下一轮。用户插话时已经提前执行过的，迟到的报告忽略。"""
        with self.lock:
            self._log("←", "played", id=seq)
            if self.awaiting is None or self.awaiting[0] != seq:
                return
            _, calls, spoke = self.awaiting
            self.awaiting = None
            self._run_tools(calls, spoke)

    def _run_awaiting_now(self) -> None:
        """话还没播完用户就开口：只停语音，已经发起的工具马上执行，不能丢。丢了模型也不知道，会一直以为在办
        （2026-12-24 真实通话：说了正在打开电视，其实没执行）。挂断例外：用户还要说话就不挂，并告诉模型。"""
        if self.awaiting is None:
            return
        _, calls, spoke = self.awaiting
        self.awaiting = None
        for call in calls:
            if call["name"] == "end_call":
                output = json.dumps({"ok": False, "message": "用户又开口了，没有挂断，继续通话。"}, ensure_ascii=False)
                self.session.create_item({"type": "function_call_output", "call_id": call["call_id"], "output": output})
        self._run_tools([call for call in calls if call["name"] != "end_call"], spoke)

    def _after_tools(self, spoke: bool) -> None:
        if self.ending and spoke:  # 调 end_call 的同时已经道过别，不再多说一轮
            self.push({"type": "hangup"})
            return
        if self.repeats >= REPEAT_LIMIT and not self.ending and not self.owe_reply:
            # 工具结果已回填，但不再请求下一轮，避免同一个调用一直重复停不下来
            self.push({"type": "assistant_done", "final": True})
        else:
            self._respond()  # 带着工具结果再说一轮

    def _respond(self) -> None:
        self.owe_reply = False  # 新的 response 会带上历史里所有用户的话
        self.create_inflight = True
        self._log("→", "response.create")
        self.session.create_response()

    def _note_response_closed(self) -> None:
        self.create_inflight = False
        if self.response_open:
            self.response_open -= 1

    def _answer_if_owed(self) -> None:
        """服务端没自动回答这句，且当前没有进行中的 response 时立刻补。"""
        if not self.owe_reply:
            return
        action = "create" if self.response_open == 0 and not self.create_inflight else "wait"
        self._log("·", "owe_reply", action=action, response_open=self.response_open, create_inflight=self.create_inflight)
        if action == "create":
            self._respond()

    def _since_stop(self) -> int | None:
        """距离判定用户说完过了多少毫秒，给页面画时间线。"""
        return None if self.speech_stopped_at is None else int((time.monotonic() - self.speech_stopped_at) * 1000)

    def _run_tools(self, calls: list[dict[str, Any]], spoke: bool) -> None:
        """发起一次回答里的所有工具调用，不等结果；每个返回时由 _finish_tool 回填。"""
        batch = {"left": len(calls), "spoke": spoke, "session": self.session}
        for call in calls:
            if call["name"] == "end_call":
                self.ending = True
                self._finish_tool(batch, call, '{"ok": true}')
                continue
            current = (call["name"], parse_args(call.get("arguments") or "{}"))
            self.repeats = self.repeats + 1 if current == self.last_call else 1
            self.last_call = current
            if call["name"] in CONFIRM_TOOLS and not self._confirmed(*current):
                self._finish_tool(batch, call, json.dumps(NEED_CONFIRM, ensure_ascii=False))
            else:
                self._start_device_call(batch, call)

    def _start_device_call(self, batch: dict[str, Any], call: dict[str, Any]) -> None:
        """接口可能卡很久，放到后台线程调，不占锁，对话照常。发给同一台设备的按顺序来，不同设备互不等待。"""
        lane = "tv" if call["name"] in TV_TOOLS else "other"
        previous = self.lanes.get(lane)

        def work() -> None:
            if previous is not None:
                previous.join()
            self._log("·", "tool_call", name=call["name"], call_id=call["call_id"])
            self._finish_tool(batch, call, call_device_or_timeout(self.room, call["name"], call.get("arguments") or "{}"))

        self.lanes[lane] = self._spawn(work)

    @staticmethod
    def _spawn(work: Callable[[], None]) -> threading.Thread:
        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        return thread

    def _finish_tool(self, batch: dict[str, Any], call: dict[str, Any], output: str) -> None:
        """一个工具返回了：回填结果；同一次回答里的都返回后，请模型说结果。"""
        with self.lock:
            if self.closed:
                return
            self.push({"type": "state", "state": self.room.state})
            if batch["session"] is not self.session:  # 等待期间重连过：设备照样变了，但新会话不认识这次调用
                return
            result = json.loads(output)
            self._log("·", "tool", name=call["name"], ok=result.get("ok"), error=result.get("error"))
            self.push({"type": "tool", "name": call["name"], "args": parse_args(call.get("arguments") or "{}"),
                       "result": result, "ms": self._since_stop()})
            self.session.create_item({"type": "function_call_output", "call_id": call["call_id"], "output": output})
            batch["left"] -= 1
            if batch["left"]:
                return
            if self.user_talking or self.awaiting is not None:
                return  # 用户这句说完服务端会回答，或另一批工具执行完会再请求，那时都能看到这次的结果
            if self.response_open or self.create_inflight:
                self.owe_reply = True  # 模型正在说别的，等它结束再说
                return
            self._after_tools(batch["spoke"])

    def _confirmed(self, name: str, args: dict[str, Any]) -> bool:
        """上一句话里提出、看到下一句用户的话后同名同参再调才放行；否则记为待确认（用户中间说了别的，旧的自然作废）。"""
        key = (name, json.dumps(args, sort_keys=True, ensure_ascii=False))
        if self.pending.get(key) == self.response_turn - 1:
            # 不删：这次回答里同样的调用一起放行（比如电视、空调各报一次 device）；用户再说一句后自然失效
            return True
        self.pending[key] = self.response_turn
        return False


async def main(open_browser: bool, session_class: Callable[..., Any] = DemoSession, port: int = PORT) -> None:
    """起页面服务。demo_live 传入自己的会话类和端口，共用同一个页面。"""
    cfg = dashscope_config()
    client = dashscope_client(cfg)
    loop = asyncio.get_running_loop()

    async def handle(ws: ServerConnection) -> None:
        demo = session_class(ws, loop, client, cfg)
        try:
            await asyncio.to_thread(demo.start)
        except Exception as exc:  # 多半是 key 不对或服务没开通：把原因告诉页面
            reason = "API Key 无效或没有权限（401）" if "401" in str(exc) else str(exc)[:200]
            await ws.send(json.dumps({"type": "error", "message": f"连接模型失败：{reason}。{KEY_HINT}"}, ensure_ascii=False))
            return
        try:
            async for message in ws:
                try:
                    if isinstance(message, bytes):
                        await asyncio.to_thread(demo.session.append_audio, message)
                    elif (m := json.loads(message)).get("type") == "played":
                        await asyncio.to_thread(demo.on_played, m["id"])
                except Exception as exc:  # 单条消息出错不结束通话：重连期间的音频丢掉即可，会话真断了由读事件那边重连
                    await asyncio.to_thread(demo._log, "·", "page_message_error", name=type(exc).__name__, message=str(exc)[:300])
        finally:
            await asyncio.to_thread(demo.close)

    async with serve(handle, "localhost", port, process_request=_serve_page, max_size=None):
        url = f"http://localhost:{port}"
        print(f"Demo 已启动：{url}  （模型 {getattr(session_class, 'MODEL', cfg.omni_model)}，排查日志在 logs/demo/，Ctrl+C 退出）")
        if open_browser:
            webbrowser.open(url)
        await asyncio.Future()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    asyncio.run(main(open_browser=not parser.parse_args().no_open))
