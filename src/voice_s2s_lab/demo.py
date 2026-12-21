"""实时体验 Demo：浏览器说话，E1 实时模型回答，并在页面上看到虚拟会议室被工具操控的效果。

  uv run python -m voice_s2s_lab.demo        # 会自动打开 http://localhost:8765；加 --no-open 则不打开

工具、系统提示词、会议室状态都复用实验代码（room.py、e1_omni 的会话配置），区别有四处：
1. 开启服务端自动判停（像打电话），评测时是关掉的。所以这里看到的时延多了判停等待，不能和评测数据直接比。
2. 多一个 end_call 工具和一句提示词，用户说「挂了 / 再见」时模型道别后挂断。评测的工具和提示词不变。
3. 签出、报修要二次确认：第一次调用不执行，等用户下一句话之后同名同参再调一次才执行。评测里不确认。
4. 不限连续生成次数（评测是 5 次），只在同一工具同样参数连续调用 5 次时停下，演示「把功能都过一遍」时不会中途停下。

浏览器 ←→ 本服务（WebSocket）：上行是 16kHz PCM 二进制帧；下行是 24kHz PCM 二进制帧（回复语音）和 JSON 消息
（state / user / speech_stopped / assistant_delta / assistant_done / tool / interrupt / latency / hangup / error）。
页面的 3D 会议室用 three.js（static/three/，MIT 协议），由本服务直接提供。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any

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

PORT = 8765
PAGE = Path(__file__).with_name("demo.html")
THREE = Path(__file__).with_name("static") / "three"  # 页面 3D 场景用的 three.js，随仓库分发，不走 CDN
STATIC = {f"/static/three/{name}": THREE / name for name in ("three.module.js", "three.core.js", "OrbitControls.js")}
KEY_HINT = "请检查 .env 里的 DASHSCOPE_API_KEY 是否正确，以及阿里云百炼是否已开通（北京地域）。"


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
        self.session = client.audio.realtime.connect(model=cfg.omni_model)
        config = OmniRunner(client, cfg)._session_config()
        config.pop("turn_detection")  # 用服务端默认的自动判停
        config["tools"] = [*config["tools"], END_CALL]
        config["instructions"] += END_CALL_PROMPT
        self.config = config
        self.ending = False  # 模型已调用 end_call，等道别那一轮说完就挂断
        self.user_turn = 0  # 用户说完、进了对话历史的句数，用来判断两次调用之间用户有没有说过话
        self.response_turn = 0  # 当前这次回答开始生成时的 user_turn，即模型生成它时看到了几句用户的话
        # 待确认的调用：(工具名, 参数) → 提出时的 response_turn。按调用分开记，签出和报修、不同类别的报修同时提出时互不覆盖
        self.pending: dict[tuple[str, str], int] = {}
        self.last_call: tuple[str, dict[str, Any]] | None = None  # 这次用户开口后最近一次工具调用 (工具名, 参数)
        self.repeats = 0  # last_call 连续出现的次数；到 REPEAT_LIMIT 就不再 response.create
        self.owe_reply = False  # 用户的话在我们手动发起的 response 进行中被判停，服务端没自动回答，要补一次
        self.response_open = 0  # 已收到 response.created、还没收到 response.done 的个数
        self.create_inflight = False  # 已发出 response.create，服务端还没确认
        self.log: SessionLog | None = None
        self.speech_stopped_at: float | None = None
        self.first_audio_sent = False

    def push(self, message: dict[str, Any] | bytes) -> None:
        data = message if isinstance(message, bytes) else json.dumps(message, ensure_ascii=False)
        asyncio.run_coroutine_threadsafe(self.ws.send(data), self.loop)

    def start(self) -> None:
        self.log = SessionLog.open()
        print(f"排查日志：{self.log.display}", flush=True)
        self.session.connect()
        self.session.send_event({"type": "session.update", "session": self.config})
        self._log("→", "session.update")
        threading.Thread(target=self._read_events, daemon=True).start()
        self.push({"type": "state", "state": self.room.state})

    def close(self) -> None:
        self.session.close()
        self._log("·", "close")
        if self.log is not None:
            self.log.close()
            self.log = None

    def _log(self, direction: str, kind: str, **fields: Any) -> None:
        if self.log is not None:
            self.log.write(direction, kind, **fields)

    def _read_events(self) -> None:
        calls: list[dict[str, Any]] = []
        spoke = False  # 这一轮 response 是否已经出过声音
        try:
            for event in self._events():
                if self.log is not None:
                    self.log.server(event)
                kind = event.get("type")
                if kind == "input_audio_buffer.speech_started":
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
                    self.push({"type": "assistant_done"})
                    if self.ending:  # 道别那一轮说完了
                        self.push({"type": "hangup"})  # 页面等道别播完再断开
                        return
                    if calls:
                        self._run_tools(calls)
                        calls = []
                        if self.ending and spoke:  # 调 end_call 的同时已经道过别，不再多说一轮
                            self.push({"type": "hangup"})
                            return
                        if self.repeats >= REPEAT_LIMIT and not self.ending and not self.owe_reply:
                            # 工具结果已回填，但不再请求下一轮，避免同一个调用一直重复停不下来
                            self.push({"type": "assistant_done", "final": True})
                        else:
                            self._respond()  # 带着工具结果再说一轮
                    elif self.owe_reply:
                        self._respond()
                    spoke = False
        except Exception as exc:  # 连接断开或读事件时自己的代码出错：告诉页面，并关掉实时会话
            message = f"{type(exc).__name__}: {exc}"
            self._log("·", "reader_error", name=type(exc).__name__, message=str(exc)[:300])
            lowered = message.lower()
            # 只有鉴权失败才提示去查 Key；限流等其他错误不要带上这句
            if "401" in lowered or "auth" in lowered or "apikey" in lowered:
                message += "\n" + KEY_HINT
            self.push({"type": "error", "message": message})
            self.session.close()  # 浏览器下一包音频会发送失败，页面显示「连接已断开」，而不是一直停在思考中

    def _events(self):
        """读服务端事件。请求类错误（invalid_request_error）SDK 会抛出但不断开连接，处理后接着读。"""
        while True:
            try:
                yield from self.session.events()
                return
            except DashScopeError as exc:
                error = (exc.body if isinstance(exc.body, dict) else {}).get("error") or {}
                self._log("←", "_sdk_error", **sdk_error_fields(exc.body))
                if error.get("type") != "invalid_request_error":
                    raise
                if error.get("param") == "input_audio_buffer.speech_stopped":
                    # 我们手动发起的 response 还没说完时用户又说了一句：这句已经进了历史，但服务端没自动回答
                    self.owe_reply = True
                    self._answer_if_owed()  # 当前 response 已经结束时，不会再有 response.done 来触发补答
                else:
                    self.push({"type": "error", "message": json.dumps(error, ensure_ascii=False)})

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

    def _run_tools(self, calls: list[dict[str, Any]]) -> None:
        for call in calls:
            if call["name"] == "end_call":
                self.ending = True
                self._log("·", "tool", name="end_call", ok=True)
                self.push({"type": "tool", "name": "end_call", "args": {}, "result": {"ok": True}, "ms": self._since_stop()})
                self.session.create_item({"type": "function_call_output", "call_id": call["call_id"], "output": '{"ok": true}'})
                continue
            arguments = call.get("arguments") or "{}"
            current = (call["name"], parse_args(arguments))
            self.repeats = self.repeats + 1 if current == self.last_call else 1
            self.last_call = current
            if call["name"] in CONFIRM_TOOLS and not self._confirmed(*current):
                output = json.dumps(NEED_CONFIRM, ensure_ascii=False)
            else:
                output = self.room.execute_json(call["name"], arguments)
            result = json.loads(output)
            self._log("·", "tool", name=call["name"], ok=result.get("ok"), error=result.get("error"))
            self.push({"type": "tool", "name": call["name"], "args": parse_args(arguments),
                       "result": result, "ms": self._since_stop()})
            self.session.create_item({"type": "function_call_output", "call_id": call["call_id"], "output": output})
        self.push({"type": "state", "state": self.room.state})

    def _confirmed(self, name: str, args: dict[str, Any]) -> bool:
        """上一句话里提出、看到下一句用户的话后同名同参再调才放行；否则记为待确认（用户中间说了别的，旧的自然作废）。"""
        key = (name, json.dumps(args, sort_keys=True, ensure_ascii=False))
        if self.pending.get(key) == self.response_turn - 1:
            # 不删：这次回答里同样的调用一起放行（比如电视、空调各报一次 device）；用户再说一句后自然失效
            return True
        self.pending[key] = self.response_turn
        return False


async def main(open_browser: bool) -> None:
    cfg = dashscope_config()
    client = dashscope_client(cfg)
    loop = asyncio.get_running_loop()

    async def handle(ws: ServerConnection) -> None:
        demo = DemoSession(ws, loop, client, cfg)
        try:
            await asyncio.to_thread(demo.start)
        except Exception as exc:  # 多半是 key 不对或服务没开通：把原因告诉页面
            reason = "API Key 无效或没有权限（401）" if "401" in str(exc) else str(exc)[:200]
            await ws.send(json.dumps({"type": "error", "message": f"连接模型失败：{reason}。{KEY_HINT}"}, ensure_ascii=False))
            return
        try:
            async for message in ws:
                if isinstance(message, bytes):
                    await asyncio.to_thread(demo.session.append_audio, message)
        finally:
            await asyncio.to_thread(demo.close)

    async with serve(handle, "localhost", PORT, process_request=_serve_page, max_size=None):
        url = f"http://localhost:{PORT}"
        print(f"Demo 已启动：{url}  （模型 {cfg.omni_model}，排查日志在 logs/demo/，Ctrl+C 退出）")
        if open_browser:
            webbrowser.open(url)
        await asyncio.Future()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    asyncio.run(main(open_browser=not parser.parse_args().no_open))
