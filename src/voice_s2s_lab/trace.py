"""调试用：跑一条用例的 E1，记录与服务端往来的每个事件，并打印合并后的时间线。

  uv run python -m voice_s2s_lab.trace --case m02
  OMNI_MODEL=qwen3.8-omni-flash-realtime OMNI_VOICE=Tina uv run python -m voice_s2s_lab.trace --case m02

事件记录写到 results/trace-<模型>-<用例>-<时间戳>.jsonl（音频 base64 只记长度）。
连续的音频包、增量事件在打印时合并成一行，jsonl 里保留全部。不计时延、不判分，只看协议细节。
"""

from __future__ import annotations

import argparse
import json
import time
from datetime import datetime
from typing import Any

from voice_s2s_lab.bench import build_runner
from voice_s2s_lab.cases import load_cases
from voice_s2s_lab.config import ROOT

_AUDIO_EVENTS = {"input_audio_buffer.append": "audio", "response.audio.delta": "delta"}
_MERGED = {
    "input_audio_buffer.append",
    "response.audio.delta",
    "response.audio_transcript.delta",
    "response.function_call_arguments.delta",
    "conversation.item.input_audio_transcription.delta",
}


def _redact(event: dict[str, Any]) -> dict[str, Any]:
    key = _AUDIO_EVENTS.get(event.get("type", ""))
    if key and isinstance(event.get(key), str):
        return {**event, key: f"<base64 音频 {len(event[key])} 字符>"}
    return event


def _trace_session(session, log: list[dict[str, Any]], start: float):
    """包住 SDK 会话的 send_event / events：所有发送（append、commit、create_item 等都走 send_event）和接收都记一笔。"""
    send, events = session.send_event, session.events

    def traced_send(event: dict[str, Any]) -> None:
        log.append({"t": round(time.monotonic() - start, 3), "dir": "→", "event": _redact(event)})
        send(event)

    def traced_events():
        for event in events():
            log.append({"t": round(time.monotonic() - start, 3), "dir": "←", "event": _redact(event)})
            yield event

    session.send_event, session.events = traced_send, traced_events
    return session


def print_timeline(log: list[dict[str, Any]], width: int = 220) -> None:
    i = 0
    while i < len(log):
        item = log[i]
        kind = item["event"].get("type")
        if kind in _MERGED:  # 连续同类事件合并成一行
            j = i
            while j + 1 < len(log) and log[j + 1]["dir"] == item["dir"] and log[j + 1]["event"].get("type") == kind:
                j += 1
            count = f"  ×{j - i + 1}" if j > i else ""
            print(f"{item['t']:7.2f}s {item['dir']} {kind}{count}")
            i = j + 1
            continue
        detail = json.dumps({k: v for k, v in item["event"].items() if k not in ("type", "event_id")}, ensure_ascii=False)
        print(f"{item['t']:7.2f}s {item['dir']} {kind}  {detail[:width]}")
        i += 1


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--case", required=True, help="用例 id，例如 m02")
    args = parser.parse_args()

    case = next((c for c in load_cases() if c.id == args.case), None)
    if case is None:
        raise SystemExit(f"找不到用例 {args.case}")
    label, runner, _, _ = build_runner("e1", None)
    log: list[dict[str, Any]] = []
    start = time.monotonic()
    connect = runner.ds.audio.realtime.connect
    runner.ds.audio.realtime.connect = lambda **kw: _trace_session(connect(**kw), log, start)
    outputs = runner.run(case)

    out = ROOT / "results" / f"trace-{label}-{case.id}-{datetime.now():%Y%m%d-%H%M%S}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("".join(json.dumps(item, ensure_ascii=False) + "\n" for item in log), encoding="utf-8")
    print_timeline(log)
    for i, (result, _) in enumerate(outputs, 1):
        print(f"\n第 {i} 轮 calls={result['calls']} reply={result['reply_text']!r}")
    print(f"\n共 {len(log)} 个事件，记录：{out}")


if __name__ == "__main__":
    main()
