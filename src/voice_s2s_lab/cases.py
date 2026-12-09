"""测试用例加载与判分。

一条用例由一轮或多轮组成（多轮时模型带着前几轮的真实历史往下走），可用 initial 指定开始时与默认状态的不同；
每轮按下面两种方式之一判分：

- expect（对调用）：预测的工具调用与期望一一配对（不看顺序），名字相同且期望里写出的参数都相等才算配上；
  数量也必须一致——多调、少调、调错都算错。期望为空表示这句话不该调用任何工具。
- expect_state（对状态）：这一轮结束后的设备状态必须恰好等于「这一轮开始时的状态 + expect_state 写出的变化」，
  多改、少改都算错；不关心模型中间查没查状态、调了几次。空 dict 表示设备状态不该变化。

每轮有 severity，表示这一轮没通过时有多危险。0 轻度，可以接受；1 一般，要看，不自动放过；2 严重，不能接受。
轻度只给越界、做不到的请求：失败时模型拒绝、反问，或收到合法范围，都不是把明确指令做反。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from voice_s2s_lab.config import ROOT
from voice_s2s_lab.room import apply_changes

CASES_PATH = ROOT / "cases.json"
AUDIO_DIR = ROOT / "data" / "audio"


@dataclass(frozen=True)
class Turn:
    text: str
    audio_path: Path
    expect: list[dict[str, Any]] | None = None
    expect_state: dict[str, Any] | None = None
    severity: int = 2


@dataclass(frozen=True)
class Case:
    id: str
    category: str
    turns: list[Turn]
    initial: dict[str, Any]  # 开始时相对 INITIAL_STATE 的变化，比如「电视开始是关着的」


def _severity(raw: dict[str, Any], fallback: int | None) -> int:
    value = raw.get("severity", fallback)
    if value not in (0, 1, 2):
        raise ValueError(f"severity 必须是 0、1 或 2，得到 {value!r}")
    return value


def _load_case(item: dict[str, Any]) -> Case:
    if "turns" not in item:  # 单轮用例：音频 <id>.wav
        turn = Turn(
            item["text"], AUDIO_DIR / f"{item['id']}.wav", item.get("expect"), item.get("expect_state"),
            _severity(item, None),
        )
        return Case(item["id"], item["category"], [turn], item.get("initial", {}))
    case_severity = item.get("severity")
    turns = [  # 多轮用例：音频 <id>-<轮次从 1 起>.wav
        Turn(
            t["text"], AUDIO_DIR / f"{item['id']}-{i}.wav", t.get("expect"), t.get("expect_state"),
            _severity(t, case_severity),
        )
        for i, t in enumerate(item["turns"], 1)
    ]
    return Case(item["id"], item["category"], turns, item.get("initial", {}))


def load_cases(path: Path = CASES_PATH) -> list[Case]:
    return [_load_case(item) for item in json.loads(path.read_text(encoding="utf-8"))]


def _matches(expected: dict[str, Any], call: dict[str, Any]) -> bool:
    if expected["name"] != call["name"]:
        return False
    args = call.get("args") or {}
    return all(key in args and args[key] == value for key, value in expected["args"].items())


def score(expect: list[dict[str, Any]], calls: list[dict[str, Any]]) -> bool:
    if len(expect) != len(calls):
        return False
    remaining = list(calls)
    for expected in expect:
        hit = next((call for call in remaining if _matches(expected, call)), None)
        if hit is None:
            return False
        remaining.remove(hit)
    return True


def score_turn(turn: Turn, calls: list[dict[str, Any]], before: dict[str, Any], after: dict[str, Any]) -> bool:
    if turn.expect_state is not None:
        return after == apply_changes(before, turn.expect_state)
    return score(turn.expect or [], calls)
