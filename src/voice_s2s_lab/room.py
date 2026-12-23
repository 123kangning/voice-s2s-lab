"""虚构的会议室 mock 设备：状态、工具定义、执行（灯、电视/画面来源、空调、签到签出、主机音量、报修）。

E0（级联）和 E1（端到端）共用同一套工具，保证对照公平。
工具定义用 OpenAI 函数调用格式（DeepSeek 与 Qwen Omni Realtime 都兼容）。
"""

from __future__ import annotations

import copy
import json
from typing import Any

INITIAL_STATE: dict[str, Any] = {
    "light_on": False,
    "tv": {"on": True, "source": "rooms"},  # 电视是主机的显示屏，默认开着、显示主机画面
    "ac": {"on": False, "temperature": 24, "mode": "auto", "fan_speed": "auto"},
    "volume": 50,  # 主机音量（电视的声音也是它）
    "checked_in": False,
    "issues": [],  # 已提交的报修类别
}

SYSTEM_PROMPT = (
    "你是会议室语音助手，用简短自然的中文口语回答，一般一到两句话。\n"
    "用户要控制设备时调用对应工具；一句话里有多个动作就一次调用多个工具。\n"
    "问设备当前状态时调用对应的查询工具。\n"
    "闲聊或与会议室无关的问题直接回答，不调用工具。\n"
    "用户要求的功能没有对应工具时，直接说明暂不支持，不要调用工具，也不要假装做到了。\n"
    "工具执行后，根据结果用一句话告诉用户做了什么。"
)


def _fn(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required},
        },
    }


# 只写「不支持」、不写该怎么办时，模型会自己改成最接近的数值（2026-12-23 实测「音量调到一百五」E1 5/5 调成 100）
_OUT_OF_RANGE = "用户说的数值超出范围时，不要调用本工具，也不要自己改成最接近的数值；告诉用户支持的范围，问要调到多少。"
_ON = {"type": "boolean", "description": "true 打开，false 关闭"}

TOOLS: list[dict[str, Any]] = [
    _fn("set_light", "开关会议室灯光。只支持开和关，不支持亮度和颜色；说调亮视为开灯，调暗视为关灯。", {"on": _ON}, ["on"]),
    _fn("set_tv_power", "开关会议室电视。电视是主机的显示屏。", {"on": _ON}, ["on"]),
    _fn(
        "set_screen_source",
        "切换电视画面来源，投屏也用本工具。"
        "rooms 是主机画面，无线投屏也走 rooms；hdmi 是线缆接入的外部画面，有线投屏、插线投屏用 hdmi。"
        "无线投屏指主机自带的投屏方式（在电脑上选择会议室名称），不支持 AirPlay、Miracast、Chromecast 等系统自带的投屏协议。"
        "结束有线投屏、切回主机画面时用 rooms；没说方式的投屏按无线投屏处理。"
        "只支持这两种来源，Type-C、USB-C 等其他接口不支持，不要近似映射。",
        {"source": {"type": "string", "enum": ["rooms", "hdmi"]}},
        ["source"],
    ),
    _fn(
        "get_ac_state",
        "查询空调的开关、设定温度、模式和风速。"
        "用户要把温度调高或调低若干度时，先用本工具读出当前设定温度再计算。",
        {},
        [],
    ),
    _fn("set_ac_power", "开关空调。", {"on": _ON}, ["on"]),
    _fn(
        "set_ac_temperature",
        "设置空调设定温度。用户给出具体度数时直接设置；"
        "说调高或调低 N 度时，先查询当前设定温度，再传计算后的结果。"
        "空调关着时会自动打开，不用另外调用 set_ac_power。"
        "用户只说冷、热等感受而没有明确要求调节时，不要自行调节。只支持 16 到 30 度。" + _OUT_OF_RANGE,
        {"temperature": {"type": "integer", "minimum": 16, "maximum": 30, "description": "摄氏度"}},
        ["temperature"],
    ),
    _fn(
        "set_ac_mode",
        "设置空调模式：cool 制冷，heat 制热，fan 送风，auto 自动。空调关着时会自动打开。",
        {"mode": {"type": "string", "enum": ["cool", "heat", "fan", "auto"]}},
        ["mode"],
    ),
    _fn(
        "set_ac_fan_speed",
        "设置空调风速：auto 自动，low 低，medium 中，high 高。空调关着时会自动打开。",
        {"speed": {"type": "string", "enum": ["auto", "low", "medium", "high"]}},
        ["speed"],
    ),
    _fn("check_in", "为本会议室签到。仅在用户明确要求签到时使用。", {}, []),
    _fn("check_out", "为本会议室签出。仅在用户明确要求签出时使用。", {}, []),
    _fn(
        "set_volume",
        "设置主机音量，电视的声音也是主机音量。用户给出数值时直接设置；"
        "要调大或调小时，先用 get_room_status 读出当前音量再计算，没说幅度时按 10 调整。"
        "静音就是设为 0；取消静音但没给目标音量时不要猜测，问用户要调到多少。只支持 0 到 100。" + _OUT_OF_RANGE,
        {"level": {"type": "integer", "minimum": 0, "maximum": 100}},
        ["level"],
    ),
    _fn(
        "get_room_status",
        "查询灯、电视开关、画面来源、主机音量和签到状态。不含空调，空调状态用 get_ac_state 查询。",
        {},
        [],
    ),
    _fn(
        "report_issue",
        "提交报修。用户反映设备故障并要求报修时使用。",
        {"category": {
            "type": "string",
            "enum": ["device", "screen", "network", "other"],
            "description": "device 设备故障，screen 投屏或显示问题，network 网络问题，other 其他",
        }},
        ["category"],
    ),
]

TOOL_NAMES = frozenset(tool["function"]["name"] for tool in TOOLS)

_ROOM_STATUS_KEYS = ("light_on", "tv", "volume", "checked_in")
_AC_SETTINGS = {  # 工具名 → (状态字段, 参数名)
    "set_ac_temperature": ("temperature", "temperature"),
    "set_ac_mode": ("mode", "mode"),
    "set_ac_fan_speed": ("fan_speed", "speed"),
}


def apply_changes(state: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
    """把 changes 深度合并进 state 的副本（嵌套 dict 逐键合并，其余直接覆盖）。"""
    merged = copy.deepcopy(state)
    for key, value in changes.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = apply_changes(merged[key], value)
        else:
            merged[key] = value
    return merged



class Room:
    """单次用例内的设备状态；每个用例新建一个，互不影响。initial 是相对 INITIAL_STATE 的变化。"""

    def __init__(self, initial: dict[str, Any] | None = None) -> None:
        self.state = apply_changes(INITIAL_STATE, initial or {})

    def execute(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name not in TOOL_NAMES:
            return {"ok": False, "error": f"unknown tool {name}"}
        s = self.state
        if name == "get_ac_state":
            return {"ok": True, "ac": copy.deepcopy(s["ac"])}
        if name == "get_room_status":
            return {"ok": True, **{key: copy.deepcopy(s[key]) for key in _ROOM_STATUS_KEYS}}
        if name == "set_light":
            s["light_on"] = bool(args["on"])
        elif name == "set_tv_power":
            s["tv"]["on"] = bool(args["on"])
        elif name == "set_screen_source":
            s["tv"]["source"] = args["source"]
        elif name == "set_ac_power":
            s["ac"]["on"] = bool(args["on"])
        elif name in _AC_SETTINGS:
            # 调温度、模式、风速都意味着要用空调：关着就顺带打开，并告诉模型是顺带开的
            key, arg = _AC_SETTINGS[name]
            s["ac"][key] = int(args[arg]) if key == "temperature" else args[arg]
            if not s["ac"]["on"]:
                s["ac"]["on"] = True
                return {"ok": True, "powered_on": True}
        elif name == "check_in":
            s["checked_in"] = True
        elif name == "check_out":
            s["checked_in"] = False
        elif name == "set_volume":
            s["volume"] = int(args["level"])
        elif name == "report_issue":
            s["issues"].append(args["category"])
        return {"ok": True}

    def execute_json(self, name: str, arguments: str) -> str:
        """模型给的参数是 JSON 字符串；解析失败或参数不对也如实返回错误给模型，不抛异常。"""
        try:
            args = json.loads(arguments or "{}")
        except json.JSONDecodeError:
            return json.dumps({"ok": False, "error": "arguments is not valid JSON"}, ensure_ascii=False)
        if not isinstance(args, dict):
            return json.dumps({"ok": False, "error": "arguments is not a JSON object"}, ensure_ascii=False)
        try:
            result = self.execute(name, args)
        except (KeyError, TypeError, ValueError) as exc:
            return json.dumps(
                {"ok": False, "error": f"bad arguments: {type(exc).__name__}: {exc}"}, ensure_ascii=False
            )
        return json.dumps(result, ensure_ascii=False)


def parse_args(arguments: str) -> dict[str, Any]:
    """把模型给的参数字符串解析成 dict；非法时保留原文便于排查（判分时自然算错）。"""
    try:
        value = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return {"_raw": arguments}
    return value if isinstance(value, dict) else {"_raw": arguments}
