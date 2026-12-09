"""E1 端到端：百炼实时语音模型（默认 Qwen-Audio-Realtime，也可换 Qwen Omni Realtime）直接听音频、调工具、说话。

关掉服务端 VAD（turn_detection=null），说完后手动 commit + response.create，
让「用户何时说完」与 E0 一致，都由测试脚本在 t0 时刻决定，只比较模型侧的时延。
模型调用工具后，要回填工具结果再 response.create 一轮，才会说出结果（调工具的同一轮也可能先说一句「好的，这就……」）。

时间线（相对 t0）：
  llm_first_token_ms  每一轮 response 的首个内容事件（音频 / 文字 / 工具参数增量）
  ttfa_ms             第一包回复音频
  audio_done_ms       最后一包回复音频
"""

from __future__ import annotations

import base64
import copy
import json
import queue
import threading
import time
from typing import Any

from voice_s2s_lab.audio import SAMPLE_RATE, ms_after, read_pcm16k, send_paced
from voice_s2s_lab.cases import Case, Turn
from voice_s2s_lab.config import DashScopeConfig
from voice_s2s_lab.room import SYSTEM_PROMPT, TOOLS, Room, parse_args

OUTPUT_RATE = 24000
MAX_ROUNDS = 5  # 一层依赖是「查→改→说」3 步，再叠一层是 5 步；再多视为死循环
EVENT_TIMEOUT_S = 30
_CONTENT_EVENTS = {
    "response.audio.delta",
    "response.audio_transcript.delta",
    "response.function_call_arguments.delta",
}



class OmniError(RuntimeError):
    pass


class OmniRunner:
    def __init__(self, ds_client, ds_cfg: DashScopeConfig) -> None:
        self.ds = ds_client
        self.cfg = ds_cfg

    def run(self, case: Case) -> list[tuple[dict[str, Any], bytes]]:
        """整段对话共用一个 Realtime 会话和一个 Room；对话历史在服务端，多轮时自然带上前几轮。"""
        room = Room(case.initial)
        events: queue.Queue[tuple[float, dict[str, Any] | None]] = queue.Queue()
        with self.ds.audio.realtime.connect(model=self.cfg.omni_model) as session:

            def read_events() -> None:
                try:
                    for event in session.events():
                        events.put((time.monotonic(), event))
                finally:
                    events.put((time.monotonic(), None))

            threading.Thread(target=read_events, daemon=True).start()

            def next_event() -> tuple[float, dict[str, Any]]:
                try:
                    at, event = events.get(timeout=EVENT_TIMEOUT_S)
                except queue.Empty:
                    raise OmniError("等待服务端事件超时") from None
                if event is None:
                    raise OmniError("连接已关闭")
                if event.get("type") == "error":
                    raise OmniError(json.dumps(event.get("error"), ensure_ascii=False))
                return at, event

            def wait_for(event_type: str) -> dict[str, Any]:
                while True:
                    event = next_event()[1]
                    if event.get("type") == event_type:
                        return event

            session.send_event({"type": "session.update", "session": self._session_config()})
            wait_for("session.updated")

            outputs = []
            for turn in case.turns:
                before = copy.deepcopy(room.state)
                result, audio = self._run_turn(turn, session, room, events, next_event, wait_for)
                outputs.append(({**result, "state_before": before, "state_after": copy.deepcopy(room.state)}, audio))
        return outputs

    def _run_turn(self, turn: Turn, session, room: Room, events, next_event, wait_for) -> tuple[dict[str, Any], bytes]:
        pcm = read_pcm16k(turn.audio_path)
        t0 = send_paced(pcm, session.append_audio)
        session.commit()
        item_id = wait_for("input_audio_buffer.committed").get("item_id")
        session.create_response()

        def own_transcript(event: dict[str, Any]) -> str | None:
            # 只认本轮输入音频的转写；上一轮迟到的转写按 item_id 过滤掉
            if event.get("type") == "conversation.item.input_audio_transcription.completed" and (
                item_id is None or event.get("item_id") == item_id
            ):
                return event.get("transcript")
            return None

        transcript: str | None = None
        calls: list[dict[str, Any]] = []
        model_first: list[int | None] = []
        reply: list[str] = []
        audio: list[bytes] = []
        audio_times: list[float] = []
        usage: list[dict[str, Any]] = []  # 每轮 response.done 里服务端返回的用量，原样保存，用于算成本
        hit_max_rounds = False
        for round_i in range(MAX_ROUNDS):
            first: float | None = None
            round_calls: list[dict[str, Any]] = []
            while True:
                at, event = next_event()
                kind = event.get("type")
                if kind in _CONTENT_EVENTS and first is None:
                    first = at
                if kind == "response.audio.delta":
                    audio_times.append(at)
                    audio.append(base64.b64decode(event["delta"]))
                elif kind == "response.audio_transcript.delta":
                    reply.append(event.get("delta", ""))
                elif kind == "response.function_call_arguments.done":
                    round_calls.append(event)
                elif kind == "response.done":
                    usage.append((event.get("response") or {}).get("usage") or {})
                    break
                else:
                    transcript = own_transcript(event) or transcript
            model_first.append(ms_after(first, t0))
            if not round_calls:
                break
            for call in round_calls:
                arguments = call.get("arguments") or "{}"
                output = room.execute_json(call["name"], arguments)
                calls.append({"name": call["name"], "args": parse_args(arguments)})
                session.create_item(
                    {"type": "function_call_output", "call_id": call["call_id"], "output": output}
                )
            if round_i + 1 == MAX_ROUNDS:
                # 工具结果已回填，但不再 response.create：这次生成没人接收，会残留到下一轮
                hit_max_rounds = True
                break
            session.create_response()

        # 输入转写是旁路的，可能晚于 response.done 到达；最多再等 2 秒，只用于排查，不计入时延。
        deadline = time.monotonic() + 2
        while transcript is None and time.monotonic() < deadline:
            try:
                _, event = events.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                break
            if event:
                transcript = own_transcript(event)

        result = {
            "transcript": transcript,
            "calls": calls,
            "reply_text": "".join(reply),
            "llm_rounds": len(model_first),
            "hit_max_rounds": hit_max_rounds,
            "llm_first_token_ms": model_first,
            "ttfa_ms": ms_after(audio_times[0], t0) if audio_times else None,
            "audio_done_ms": ms_after(audio_times[-1], t0) if audio_times else None,
            "usage": usage,
        }
        return result, b"".join(audio)

    def _session_config(self) -> dict[str, Any]:
        return {
            "modalities": ["text", "audio"],
            "voice": self.cfg.omni_voice,
            "audio": {
                "input": {"format": {"type": "pcm", "sample_rate": SAMPLE_RATE}},
                "output": {"format": {"type": "pcm", "sample_rate": OUTPUT_RATE}, "voice": self.cfg.omni_voice},
            },
            "instructions": SYSTEM_PROMPT,
            "turn_detection": None,
            "input_audio_transcription": {"model": "qwen3-asr-flash-realtime"},
            "tools": TOOLS,
        }
