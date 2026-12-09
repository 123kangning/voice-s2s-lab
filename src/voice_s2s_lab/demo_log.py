"""Demo 排查日志。一行的格式见 docs/demo-event-log.md。"""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from voice_s2s_lab.config import ROOT

_DROP = frozenset({
    "input_audio_buffer.append",
    "response.audio.delta",
    "response.audio_transcript.delta",
    "response.function_call_arguments.delta",
    "conversation.item.input_audio_transcription.delta",
})
_KEY = re.compile(r"sk-[A-Za-z0-9]+")


def redact(value: Any) -> Any:
    if isinstance(value, str):
        return _KEY.sub("sk-***", value)
    if isinstance(value, dict):
        return {key: redact(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


def summarize_server(event: dict[str, Any]) -> dict[str, Any] | None:
    """服务端事件压成日志行。音频和增量返回 None，表示不记。"""
    kind = event.get("type")
    if not kind or kind in _DROP:
        return None
    if kind == "conversation.item.input_audio_transcription.completed":
        return {"type": kind, "transcript": event.get("transcript", "")}
    if kind == "response.audio_transcript.done":
        return {"type": kind, "transcript": event.get("transcript", "")}
    if kind == "response.created":
        return {"type": kind, "response_id": (event.get("response") or {}).get("id")}
    if kind == "response.function_call_arguments.done":
        return {
            "type": kind,
            "name": event.get("name"),
            "call_id": event.get("call_id"),
            "arguments": event.get("arguments"),
        }
    if kind == "response.done":
        response = event.get("response") or {}
        output = []
        for item in response.get("output") or []:
            if isinstance(item, dict):
                output.append({key: item.get(key) for key in ("type", "status", "name", "call_id", "arguments")})
        return {
            "type": kind,
            "response_id": response.get("id"),
            "status": response.get("status"),
            "status_details": response.get("status_details"),
            "output": output,
        }
    if kind == "error":
        return {"type": kind, "error": event.get("error")}
    return {"type": kind}


def sdk_error_fields(body: Any) -> dict[str, Any]:
    error = (body if isinstance(body, dict) else {}).get("error") or {}
    if not isinstance(error, dict):
        return {"error": {"message": str(body)[:300]}}
    return {"error": {key: error.get(key) for key in ("type", "code", "param", "message")}}


class SessionLog:
    """一次浏览器连接一个 jsonl。写失败不影响通话。"""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._fp = path.open("a", encoding="utf-8")
        self._t0 = time.monotonic()
        self._lock = threading.Lock()

    @classmethod
    def open(cls) -> SessionLog:
        directory = ROOT / "logs" / "demo"
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        path = directory / f"{stamp}.jsonl"
        n = 2
        while path.exists():
            path = directory / f"{stamp}-{n}.jsonl"
            n += 1
        return cls(path)

    @property
    def display(self) -> str:
        try:
            return str(self.path.relative_to(ROOT))
        except ValueError:
            return str(self.path)

    def write(self, direction: str, kind: str, **fields: Any) -> None:
        row = redact({"t": int((time.monotonic() - self._t0) * 1000), "dir": direction, "type": kind, **fields})
        line = json.dumps(row, ensure_ascii=False)
        try:
            with self._lock:
                self._fp.write(line + "\n")
                self._fp.flush()
        except OSError:
            return

    def server(self, event: dict[str, Any]) -> None:
        fields = summarize_server(event)
        if fields is None:
            return
        kind = fields.pop("type")
        self.write("←", kind, **fields)

    def close(self) -> None:
        try:
            with self._lock:
                self._fp.close()
        except OSError:
            return
