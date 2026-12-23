"""离线测试：判分、mock 设备、音频切包与分位数，不调用任何外部服务。"""

import base64
import copy
import json
import queue
import threading
from pathlib import Path

from voice_s2s_lab.audio import CHUNK_BYTES, chunks, ms_after
from voice_s2s_lab.bench import percentile
from voice_s2s_lab.cases import Turn, load_cases, score, score_turn
from voice_s2s_lab.pricing import USD_TO_CNY, cascade_cost, realtime_cost
from voice_s2s_lab.trace import _redact, print_timeline
from voice_s2s_lab.synth import tts_input
from voice_s2s_lab.room import INITIAL_STATE, TOOL_NAMES, Room, apply_changes, parse_args
from voice_s2s_lab.demo import REPEAT_LIMIT as DEMO_REPEAT_LIMIT
from voice_s2s_lab.demo import MAX_RECOVER, DemoSession, classify_error
from voice_s2s_lab.e0_cascade import MAX_ROUNDS as E0_MAX_ROUNDS
from voice_s2s_lab.e0_cascade import CascadeRunner
from voice_s2s_lab.e1_omni import MAX_ROUNDS as E1_MAX_ROUNDS
from voice_s2s_lab.e1_omni import OmniRunner


def test_score_matches_regardless_of_order_and_allows_extra_args():
    expect = [{"name": "set_light", "args": {"on": True}}, {"name": "set_curtain", "args": {"action": "close"}}]
    calls = [
        {"name": "set_curtain", "args": {"action": "close"}},
        {"name": "set_light", "args": {"on": True, "brightness": 60}},
    ]
    assert score(expect, calls)


def test_score_rejects_wrong_arg_extra_call_and_missing_call():
    expect = [{"name": "set_ac", "args": {"temperature": 26}}]
    assert not score(expect, [{"name": "set_ac", "args": {"on": True, "temperature": 25}}])
    assert not score(expect, [{"name": "set_ac", "args": {"temperature": 26}}, {"name": "get_room_state", "args": {}}])
    assert not score(expect, [])


def test_score_no_tool_expected():
    assert score([], [])
    assert not score([], [{"name": "set_light", "args": {"on": False}}])


def _check_keys(changes, state, where):
    for key, value in changes.items():
        assert key in state, where
        if isinstance(value, dict):
            _check_keys(value, state[key], where)


def test_cases_reference_existing_tools_state_keys_and_unique_ids():
    cases = load_cases()
    assert len({c.id for c in cases}) == len(cases)
    for case in cases:
        for turn in case.turns:
            assert (turn.expect is None) != (turn.expect_state is None), case.id  # 每轮恰好一种判分方式
            assert turn.severity in (0, 1, 2), case.id
            for expected in turn.expect or []:
                assert expected["name"] in TOOL_NAMES, case.id
            _check_keys(turn.expect_state or {}, INITIAL_STATE, case.id)
        assert case.turns[0].severity in (0, 1, 2)
        _check_keys(case.initial, INITIAL_STATE, case.id)


def test_multiturn_case_audio_paths():
    m01 = next(c for c in load_cases() if c.id == "m01")
    assert [t.audio_path.name for t in m01.turns] == ["m01-1.wav", "m01-2.wav", "m01-3.wav"]
    assert next(c for c in load_cases() if c.id == "c01").turns[0].audio_path.name == "c01.wav"


def test_score_turn_by_state_rejects_extra_and_missing_changes():
    turn = Turn("音量调小二十", Path("x.wav"), expect_state={"volume": 30})
    before = copy.deepcopy(INITIAL_STATE)
    ok = apply_changes(before, {"volume": 30})
    assert score_turn(turn, [{"name": "get_room_state", "args": {}}], before, ok)  # 中间查状态不扣分
    assert not score_turn(turn, [], before, before)  # 没改
    assert not score_turn(turn, [], before, apply_changes(ok, {"light_on": True}))  # 多改了别的设备
    # 嵌套字段只改写出来的键，其余保持
    assert apply_changes(before, {"ac": {"temperature": 22}})["ac"] == {"on": False, "temperature": 22, "mode": "auto", "fan_speed": "auto"}
    # 空变化：状态不该动
    assert score_turn(Turn("你好", Path("x.wav"), expect_state={}), [], before, copy.deepcopy(before))
    # 同一句再说一遍：音量已经是目标值，不调用也通过；改成别的值不过
    again = Turn("把音量调到五十", Path("x.wav"), expect_state={"volume": 50})
    already = apply_changes(before, {"volume": 50})
    assert score_turn(again, [], already, copy.deepcopy(already))
    assert not score_turn(again, [], already, apply_changes(already, {"volume": 40}))


def test_room_execute_updates_state_and_reports_bad_input():
    room = Room()
    assert json.loads(room.execute_json("set_ac_power", '{"on": true}'))["ok"]
    assert json.loads(room.execute_json("set_ac_temperature", '{"temperature": 22}'))["ok"]
    assert room.state["ac"]["on"] is True and room.state["ac"]["temperature"] == 22
    room.execute("set_screen_source", {"source": "hdmi"})
    room.execute("report_issue", {"category": "screen"})
    assert room.state["tv"] == {"on": True, "source": "hdmi"} and room.state["issues"] == ["screen"]
    assert not json.loads(room.execute_json("set_ac_power", "{not json"))["ok"]
    assert not json.loads(room.execute_json("open_curtain", "{}"))["ok"]
    assert Room().state["ac"]["on"] is False and Room().state["issues"] == []  # 每个用例独立状态
    assert Room({"tv": {"on": False}}).state["tv"] == {"on": False, "source": "rooms"}  # 用例可指定初始差异


def test_room_queries_are_split_between_ac_and_room_status():
    room = Room()
    room.execute("set_volume", {"level": 30})
    ac = room.execute("get_ac_state", {})
    status = room.execute("get_room_status", {})
    assert ac["ac"]["temperature"] == 24 and "volume" not in ac
    assert status["volume"] == 30 and "ac" not in status  # 空调只能用 get_ac_state 查
    assert room.execute("set_light", {"on": True}) == {"ok": True}  # 设置类不回带状态，相对调节必须先查


def test_ac_settings_power_on_ac_when_off():
    room = Room()
    assert room.execute("set_ac_temperature", {"temperature": 26}) == {"ok": True, "powered_on": True}
    assert room.state["ac"]["on"] is True and room.state["ac"]["temperature"] == 26
    assert room.execute("set_ac_mode", {"mode": "cool"}) == {"ok": True}  # 已开着就不再提示
    room = Room()
    room.execute("set_ac_fan_speed", {"speed": "low"})
    assert room.state["ac"]["on"] is True and room.state["ac"]["fan_speed"] == "low"


def test_execute_json_rejects_bad_arguments_without_raising():
    room = Room()
    missing = json.loads(room.execute_json("set_light", "{}"))
    assert missing["ok"] is False and "on" in missing["error"]
    assert room.state["light_on"] is False
    bad_level = json.loads(room.execute_json("set_volume", '{"level": "abc"}'))
    assert bad_level["ok"] is False
    assert room.state["volume"] == 50
    not_object = json.loads(room.execute_json("set_light", "[]"))
    assert not_object["ok"] is False and "JSON object" in not_object["error"]
    assert room.state["light_on"] is False


def test_parse_args_keeps_raw_on_invalid():
    assert parse_args('{"on": true}') == {"on": True}
    assert parse_args("oops") == {"_raw": "oops"}
    assert parse_args("") == {}


def test_chunks_and_timing_helpers():
    pcm = b"\x01" * (CHUNK_BYTES * 2 + 10)
    parts = chunks(pcm)
    assert [len(p) for p in parts] == [CHUNK_BYTES, CHUNK_BYTES, 10]
    assert ms_after(None, 1.0) is None
    assert ms_after(1.25, 1.0) == 250


def test_percentile():
    assert percentile([], 50) is None
    assert percentile([300, 100, 200, 400], 50) == 200
    assert percentile(list(range(1, 101)), 95) == 95


def test_realtime_cost_bills_text_with_audio_only_for_omni():
    usage = [{
        "input_tokens_details": {"text_tokens": 1_000_000, "audio_tokens": 0},
        "output_tokens_details": {"text_tokens": 1_000_000, "audio_tokens": 1_000_000},
    }]
    assert realtime_cost("qwen3.8-omni-flash-realtime", usage) == 1.5 + 4.5 + 12  # 伴随文字另收
    assert realtime_cost("qwen-audio-3.1-realtime-flash", usage) == 1.5 + 12  # 伴随文字不收
    text_only = [{"input_tokens_details": {}, "output_tokens_details": {"text_tokens": 1_000_000}}]
    assert realtime_cost("qwen-audio-3.1-realtime-flash", text_only) == 4.5  # 只出文字（调工具那一轮）照常收
    assert realtime_cost("unknown-model", usage) is None


def test_cascade_cost_uses_cache_price_and_counts_asr_tts():
    row = {
        "llm_usage": [{"prompt_cache_miss_tokens": 1_000_000, "prompt_cache_hit_tokens": 1_000_000, "completion_tokens": 0}],
        "asr_audio_s": 100, "tts_chars": 10_000,
    }
    cost = cascade_cost("deepseek-v4-pro", "paraformer-realtime-v2", "qwen-audio-3.0-tts-flash", row)
    assert abs(cost - ((1.32 + 0.044) * USD_TO_CNY + 100 * 0.00024 + 1)) < 1e-9
    assert cascade_cost("deepseek-v4-pro", "other-asr", "qwen-audio-3.0-tts-flash", row) is None


def test_trace_redacts_audio_and_merges_deltas(capsys):
    assert _redact({"type": "input_audio_buffer.append", "audio": "x" * 100})["audio"] == "<base64 音频 100 字符>"
    assert _redact({"type": "response.done", "response": {}}) == {"type": "response.done", "response": {}}
    log = [
        {"t": 0.1, "dir": "→", "event": {"type": "input_audio_buffer.append", "audio": "<略>"}},
        {"t": 0.2, "dir": "→", "event": {"type": "input_audio_buffer.append", "audio": "<略>"}},
        {"t": 0.3, "dir": "→", "event": {"type": "input_audio_buffer.commit"}},
    ]
    print_timeline(log)
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2 and "×2" in lines[0] and "commit" in lines[1]


def test_tts_input_spells_out_terms_with_ssml_only_when_needed():
    assert tts_input("打开灯") == ("打开灯", False)
    text, ssml = tts_input("切到HDMI，再把灯打开")
    assert ssml and text == '<speak>切到<say-as interpret-as="characters">HDMI</say-as>，再把灯打开</speak>'


def test_runners_share_a_five_round_cap():
    assert E0_MAX_ROUNDS == E1_MAX_ROUNDS == 5


class _Bag:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


def _tool_chunks():
    function = _Bag(name="set_light", arguments='{"on": true}')
    call = _Bag(index=0, id="c1", function=function)
    return [_Bag(choices=[_Bag(delta=_Bag(content=None, tool_calls=[call]))], usage=None)]


def _speech_chunks():
    return [_Bag(choices=[_Bag(delta=_Bag(content="灯开了", tool_calls=None))], usage=None)]


class _Completions:
    def __init__(self, streams):
        self.streams = streams
        self.n = 0

    def create(self, **kwargs):
        stream = self.streams[min(self.n, len(self.streams) - 1)]
        self.n += 1
        return stream


def _cascade(streams):
    runner = CascadeRunner.__new__(CascadeRunner)
    runner.llm_cfg = _Bag(model="fake")
    runner.llm = _Bag(chat=_Bag(completions=_Completions(streams)))
    return runner


def test_cascade_does_not_call_the_model_past_max_rounds():
    runner = _cascade([_tool_chunks()])
    result = runner._llm_rounds("开灯", lambda text: None, 0.0, Room(), [])
    assert runner.llm.chat.completions.n == E0_MAX_ROUNDS
    assert result["hit_max_rounds"] is True
    assert result["llm_rounds"] == E0_MAX_ROUNDS
    assert len(result["calls"]) == E0_MAX_ROUNDS


def test_cascade_still_requests_the_spoken_followup_under_the_cap():
    runner = _cascade([_tool_chunks(), _speech_chunks()])
    result = runner._llm_rounds("开灯", lambda text: None, 0.0, Room(), [])
    assert runner.llm.chat.completions.n == 2
    assert result["hit_max_rounds"] is False
    assert result["reply_text"] == "灯开了"
    assert result["calls"] == [{"name": "set_light", "args": {"on": True}}]


def _tool_events(with_transcript=False):
    events = []
    if with_transcript:
        events.append({
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "in1",
            "transcript": "开灯",
        })
    events += [
        {
            "type": "response.function_call_arguments.done",
            "name": "set_light",
            "arguments": '{"on": true}',
            "call_id": "c1",
        },
        {"type": "response.done", "response": {"usage": {}}},
    ]
    return events


def _speech_events():
    return [
        {"type": "response.audio.delta", "delta": base64.b64encode(b"\x00\x00").decode()},
        {"type": "response.audio_transcript.delta", "delta": "灯开了"},
        {"type": "response.done", "response": {"usage": {}}},
    ]


class _ScriptedSession:
    def __init__(self, scripts):
        self.scripts = scripts
        self.responses = 0
        self.items = []
        self.queue = queue.Queue()

    def commit(self):
        self.queue.put((0.0, {"type": "input_audio_buffer.committed", "item_id": "in1"}))

    def append_audio(self, chunk):
        pass

    def create_item(self, item):
        self.items.append(item)

    def create_response(self):
        script = self.scripts[min(self.responses, len(self.scripts) - 1)]
        self.responses += 1
        for event in script:
            self.queue.put((1.0, event))


def _run_omni(session, monkeypatch):
    monkeypatch.setattr("voice_s2s_lab.e1_omni.read_pcm16k", lambda path: b"\x00\x00")
    monkeypatch.setattr("voice_s2s_lab.e1_omni.send_paced", lambda pcm, send: 0.0)

    def next_event():
        return session.queue.get(timeout=1)

    def wait_for(kind):
        while True:
            event = next_event()[1]
            if event.get("type") == kind:
                return event

    runner = OmniRunner.__new__(OmniRunner)
    return runner._run_turn(
        Turn("开灯", Path("x.wav")), session, Room(), session.queue, next_event, wait_for
    )


def test_omni_does_not_request_a_response_past_max_rounds(monkeypatch):
    session = _ScriptedSession([_tool_events(with_transcript=True)])
    result, _audio = _run_omni(session, monkeypatch)
    assert session.responses == E1_MAX_ROUNDS
    assert len(session.items) == E1_MAX_ROUNDS
    assert session.queue.empty()
    assert result["hit_max_rounds"] is True
    assert result["llm_rounds"] == E1_MAX_ROUNDS
    assert result["transcript"] == "开灯"


def test_omni_still_requests_the_spoken_followup_under_the_cap(monkeypatch):
    session = _ScriptedSession([_tool_events(with_transcript=True), _speech_events()])
    result, audio = _run_omni(session, monkeypatch)
    assert session.responses == 2
    assert len(session.items) == 1
    assert session.queue.empty()
    assert result["hit_max_rounds"] is False
    assert result["reply_text"] == "灯开了"
    assert audio == b"\x00\x00"
    assert result["calls"] == [{"name": "set_light", "args": {"on": True}}]


class _FakeRealtime:
    def __init__(self, events, on_end=None):
        self._events = events
        self.on_end = on_end  # 事件读完时调用；不设就相当于服务端意外关了会话
        self.responses = 0
        self.closed = False

    def events(self):
        yield from self._events
        if self.on_end:
            self.on_end()

    def create_response(self):
        self.responses += 1

    def create_item(self, item):
        pass

    def close(self):
        self.closed = True


def _demo(events, played=True, drop=False):
    """played=True 时模拟页面：收到 await_playout 立刻回报播完（相当于没有排队的语音）。
    drop=False 时事件读完就当用户挂断了；drop=True 时当作服务端意外关了会话，会触发重连（新会话不再有事件）。"""
    demo = DemoSession.__new__(DemoSession)
    demo.room = Room()
    demo.session = _FakeRealtime(events, on_end=None if drop else lambda: setattr(demo, "closed", True))
    demo.connect_session = lambda: _FakeRealtime([])
    demo.reopened = []
    demo._open = lambda: demo.reopened.append(demo.session)  # 不起读事件线程，只记下打开了哪个新会话
    demo.closed = False
    demo.failures = 0
    demo.ending = False
    demo.playout_seq = 0
    demo.lanes = {}
    demo._spawn = lambda work: work()  # 工具当场跑完；慢接口的测试换回真线程
    demo.lock = threading.RLock()
    demo._reset_turn_state()
    demo.log = None
    demo.speech_stopped_at = None
    demo.first_audio_sent = False
    demo.pushed = []

    def push(message):
        demo.pushed.append(message)
        if played and isinstance(message, dict) and message.get("type") == "await_playout":
            demo.on_played(message["id"])

    demo.push = push
    return demo


def _demo_tool(i, arguments='{"on": true}', name="set_light"):
    return [
        {
            "type": "response.function_call_arguments.done",
            "name": name,
            "arguments": arguments,
            "call_id": f"c{i}",
        },
        {"type": "response.done"},
    ]


def test_demo_stops_when_the_same_call_repeats():
    events = []
    for i in range(DEMO_REPEAT_LIMIT):
        events += _demo_tool(i)
    events += [{"type": "input_audio_buffer.speech_started"}, {"type": "response.created"}]
    events += _demo_tool(DEMO_REPEAT_LIMIT)
    events.append({"type": "response.done"})
    demo = _demo(events)
    demo._read_events(demo.session)
    # 同样的开灯连调 5 次：前 4 次会再请求；新的一句重置后，再开灯又请求一次
    assert DEMO_REPEAT_LIMIT == 5
    assert demo.session.responses == DEMO_REPEAT_LIMIT
    assert {"type": "assistant_done", "final": True} in demo.pushed
    assert not any(isinstance(m, dict) and m.get("type") == "error" for m in demo.pushed)


def test_demo_does_not_limit_a_long_chain_of_different_calls():
    # 「把功能都过一遍」：12 次各不相同的调用（含同一工具换参数），每次都继续请求，不会中途停下
    events = []
    for i in range(12):
        events += _demo_tool(i, json.dumps({"level": i}), "set_volume")
    demo = _demo(events)
    demo._read_events(demo.session)
    assert demo.session.responses == 12
    assert {"type": "assistant_done", "final": True} not in demo.pushed
    assert demo.room.state["volume"] == 11


def _demo_report(i, category="device"):
    return [
        {"type": "response.created"},
        {
            "type": "response.function_call_arguments.done",
            "name": "report_issue",
            "arguments": json.dumps({"category": category}),
            "call_id": f"r{i}",
        },
        {"type": "response.done"},
    ]


_SPEECH = {"type": "input_audio_buffer.committed"}  # 用户说完一句、进了对话历史


def test_demo_does_not_let_the_model_confirm_itself_in_one_answer():
    # 用户说一句「电视坏了报修」，模型在同一次回答里连调两次：都不执行
    demo = _demo([_SPEECH, *_demo_report(1), *_demo_report(2)])
    demo._read_events(demo.session)
    assert demo.room.state["issues"] == []
    tools = [m for m in demo.pushed if isinstance(m, dict) and m.get("type") == "tool"]
    assert [m["result"].get("need_confirm") for m in tools] == [True, True]
    assert demo.session.responses == 2  # 带着 need_confirm 让模型去问用户


def test_demo_runs_a_risky_tool_after_the_user_confirms():
    demo = _demo([_SPEECH, *_demo_report(1), _SPEECH, *_demo_report(2)])
    demo._read_events(demo.session)
    assert demo.room.state["issues"] == ["device"]


def test_demo_confirms_check_out_and_report_raised_together():
    # 2026-12-21 实测：模型在同一次回答里同时调签出和报修，只记一个待确认时两者互相覆盖，永远确认不了
    def both(i):
        return [
            {"type": "response.created"},
            {"type": "response.function_call_arguments.done", "name": "check_out", "arguments": "{}", "call_id": f"o{i}"},
            {"type": "response.function_call_arguments.done", "name": "report_issue",
             "arguments": '{"category": "other"}', "call_id": f"r{i}"},
            {"type": "response.done"},
        ]

    demo = _demo([_SPEECH, *both(1), _SPEECH, *both(2)])
    demo.room.state["checked_in"] = True
    demo._read_events(demo.session)
    assert demo.room.state["checked_in"] is False
    assert demo.room.state["issues"] == ["other"]


def test_demo_confirms_repeated_reports_in_one_go():
    # 2026-12-22 实测：电视、空调各报一次修，类别都是 device；一次确认应两条都提交。另测不同类别同时提出
    def reports(i, categories):
        return [
            {"type": "response.created"},
            *[{"type": "response.function_call_arguments.done", "name": "report_issue",
               "arguments": json.dumps({"category": c}), "call_id": f"r{i}{k}"} for k, c in enumerate(categories)],
            {"type": "response.done"},
        ]

    for categories in (["device", "device"], ["screen", "device"]):
        demo = _demo([_SPEECH, *reports(1, categories), _SPEECH, *reports(2, categories)])
        demo._read_events(demo.session)
        assert demo.room.state["issues"] == categories


def test_demo_needs_a_new_confirmation_for_a_later_report():
    # 确认过的报修，用户又说了一句之后再报，要重新确认
    demo = _demo([_SPEECH, *_demo_report(1), _SPEECH, *_demo_report(2), _SPEECH, *_demo_report(3)])
    demo._read_events(demo.session)
    assert demo.room.state["issues"] == ["device"]


def test_demo_drops_a_pending_confirmation_when_the_user_moves_on():
    # 问确认后用户说了别的（又一句话），再调报修时要重新确认
    demo = _demo([_SPEECH, *_demo_report(1), _SPEECH, _SPEECH, *_demo_report(2)])
    demo._read_events(demo.session)
    assert demo.room.state["issues"] == []


def test_demo_ignores_a_repeat_from_an_answer_that_started_before_the_user_spoke():
    # 我们带着 need_confirm 发起的回答先开始，用户的话后进历史；这次回答里再调报修不算确认
    first, second = _demo_report(1), _demo_report(2)
    demo = _demo([_SPEECH, *first, second[0], _SPEECH, *second[1:]])
    demo._read_events(demo.session)
    assert demo.room.state["issues"] == []


def test_demo_asks_again_when_the_confirmed_arguments_differ():
    demo = _demo([_SPEECH, *_demo_report(1, "device"), _SPEECH, *_demo_report(2, "network")])
    demo._read_events(demo.session)
    assert demo.room.state["issues"] == []


def test_demo_runs_tools_only_after_the_page_reports_playout():
    # 2026-12-22 实测：生成比播放快，按生成完执行时「话还没说到，电视先开了」
    demo = _demo([{"type": "response.audio.delta", "delta": "AAAA"}, *_demo_tool(1)], played=False)
    demo._read_events(demo.session)
    assert demo.room.state["light_on"] is False  # 页面还在播：不执行，也不请求下一轮
    assert demo.session.responses == 0
    assert {"type": "await_playout", "id": 1} in demo.pushed
    demo.closed = False  # 事件读完不算挂断，通话还在
    demo.on_played(1)
    assert demo.room.state["light_on"] is True
    assert demo.session.responses == 1


def test_demo_still_runs_tools_when_the_user_speaks_before_playout():
    # 2026-12-24 真实通话：「正在打开电视」差 0.2 秒播完时用户开口，调用被丢掉，模型还以为在办
    demo = _demo([*_demo_tool(1), {"type": "input_audio_buffer.speech_started"}], played=False)
    items = []
    demo.session.create_item = items.append
    demo._read_events(demo.session)
    assert demo.room.state["light_on"] is True
    assert demo.session.responses == 0  # 用户正在说，说完服务端会自己回答
    demo.on_played(1)  # 打断后页面那边迟到的回报，不会再执行一遍
    assert [item["call_id"] for item in items] == ["c1"]


def test_demo_does_not_hang_up_when_the_user_speaks_over_the_goodbye():
    # 道别还没播完用户又开口：不挂断，并告诉模型没挂
    demo = _demo([])
    items = []
    demo.session.create_item = items.append
    demo.awaiting = (1, [{"name": "end_call", "arguments": "{}", "call_id": "bye"}], True)
    demo.user_talking = True
    demo._run_awaiting_now()
    assert demo.ending is False and {"type": "hangup"} not in demo.pushed
    assert [item["call_id"] for item in items] == ["bye"] and json.loads(items[0]["output"])["ok"] is False


def test_demo_ignores_a_playout_report_for_another_reply():
    demo = _demo(_demo_tool(1), played=False)
    demo._read_events(demo.session)
    demo.closed = False  # 事件读完不算挂断，通话还在
    demo.on_played(2)
    assert demo.room.state["light_on"] is False
    demo.on_played(1)
    demo.on_played(1)  # 重复的回报只执行一次
    assert demo.room.state["light_on"] is True
    assert demo.session.responses == 1


def _call(i, name, **args):
    return {"name": name, "arguments": json.dumps(args), "call_id": f"c{i}"}


class _SlowTv:
    """电视接口像真的一样卡住不返回，直到 boot()；工具在真线程里跑。"""

    def __init__(self, monkeypatch):
        self.gate = threading.Event()
        self.slept = []

        def sleep(seconds):
            self.slept.append(seconds)
            assert self.gate.wait(5)

        monkeypatch.setattr("voice_s2s_lab.demo.time.sleep", sleep)
        self.demo = _demo([])
        self.demo._spawn = DemoSession._spawn
        self.demo.room.state["tv"]["on"] = False
        self.items = []
        self.demo.session.create_item = self.items.append

    def say(self, *calls):
        """模型回了一次带工具的话，页面播完了。"""
        self.demo.awaiting = (1, list(calls), False)
        self.demo.on_played(1)
        if "other" in self.demo.lanes:
            self.demo.lanes["other"].join(5)

    def boot(self):
        self.gate.set()
        self.demo.lanes["tv"].join(5)

    @property
    def done(self):
        return [item["call_id"] for item in self.items]


def test_demo_tv_hint_does_not_leak_into_the_eval_tools():
    from voice_s2s_lab.demo import TV_ON_HINT, _demo_tools
    from voice_s2s_lab.room import TOOLS

    assert TV_ON_HINT in json.dumps(_demo_tools(TOOLS), ensure_ascii=False)
    assert TV_ON_HINT not in json.dumps(TOOLS, ensure_ascii=False)


def test_demo_blocking_tv_call_does_not_hold_up_the_conversation(monkeypatch):
    tv = _SlowTv(monkeypatch)
    demo = tv.demo
    tv.say(_call(1, "set_tv_power", on=True), _call(2, "set_light", on=True))
    assert demo.room.state["light_on"] is True and demo.room.state["tv"]["on"] is False  # 灯不用等电视
    assert tv.done == ["c2"] and demo.session.responses == 0  # 这次回答的工具没全部返回，先不说结果
    # 接口还卡着，用户插话关灯：照常执行、照常回答
    tv.say(_call(3, "set_light", on=False))
    assert demo.room.state["light_on"] is False and tv.done == ["c2", "c3"] and demo.session.responses == 1
    demo.create_inflight = False  # 关灯那次已经答完
    tv.boot()
    assert demo.room.state["tv"]["on"] is True and tv.done == ["c2", "c3", "c1"] and demo.session.responses == 2
    assert "已经打开" in tv.items[-1]["output"]  # 写明已打开，模型才不会说「正在打开」


def test_demo_device_that_never_returns_times_out_and_frees_the_queue(monkeypatch):
    # 一直不返回：到点回填一次「不知道有没有成功」并请模型说明；同一台设备后面的操作接着做
    monkeypatch.setattr("voice_s2s_lab.demo.DEVICE_TIMEOUT_S", 0.05)
    tv = _SlowTv(monkeypatch)
    tv.say(_call(1, "set_tv_power", on=True), _call(2, "set_screen_source", source="hdmi"))
    tv.demo.lanes["tv"].join(5)
    outputs = {item["call_id"]: json.loads(item["output"]) for item in tv.items}
    assert outputs["c1"]["error"] == "timeout" and outputs["c2"]["ok"] is True
    assert tv.demo.session.responses == 1
    tv.gate.set()  # 迟到的返回不再回填第二次
    threading.Event().wait(0.05)
    assert tv.done == ["c1", "c2"]


def test_demo_tool_result_does_not_collide_with_another_answer(monkeypatch):
    tv = _SlowTv(monkeypatch)
    tv.say(_call(1, "set_tv_power", on=True))
    tv.demo.user_talking = True  # 用户正在说：说完服务端会自己回答
    tv.boot()
    assert tv.done == ["c1"] and tv.demo.session.responses == 0 and not tv.demo.owe_reply

    tv = _SlowTv(monkeypatch)
    tv.say(_call(1, "set_tv_power", on=True))
    tv.demo.response_open = 1  # 模型正在回答别的：等它结束再补
    tv.boot()
    assert tv.done == ["c1"] and tv.demo.session.responses == 0 and tv.demo.owe_reply


def test_demo_tool_returning_after_reconnect_only_changes_the_room(monkeypatch):
    tv = _SlowTv(monkeypatch)
    tv.say(_call(1, "set_tv_power", on=True))
    tv.demo._recover(tv.demo.session, "断开")
    new_items = []
    tv.demo.session.create_item = new_items.append
    tv.boot()
    assert tv.demo.room.state["tv"]["on"] is True
    assert tv.items == new_items == [] and tv.demo.session.responses == 0


def test_demo_only_turning_the_tv_on_is_slow(monkeypatch):
    tv = _SlowTv(monkeypatch)
    tv.gate.set()
    for on, slow in ((False, 0), (True, 1), (True, 1), (False, 1)):  # 关→关、关→开、开→开、开→关
        tv.say(_call(1, "set_tv_power", on=on))
        tv.demo.lanes["tv"].join(5)
        assert len(tv.slept) == slow and tv.demo.room.state["tv"]["on"] is on
    assert "本来就开着" in tv.items[2]["output"]


def test_demo_calls_to_the_same_device_queue_up(monkeypatch):
    # 接口已经发出去就收不回来：开机途中要求关，等开完再关，最后一定是关着的
    tv = _SlowTv(monkeypatch)
    tv.say(_call(1, "set_tv_power", on=True))
    tv.say(_call(2, "set_tv_power", on=False))
    assert tv.done == []
    tv.boot()
    assert tv.done == ["c1", "c2"] and tv.demo.room.state["tv"]["on"] is False


def test_demo_skips_tools_of_a_cancelled_response():
    demo = _demo([
        {"type": "input_audio_buffer.speech_stopped"},
        {
            "type": "response.function_call_arguments.done",
            "name": "set_light",
            "arguments": '{"on": true}',
            "call_id": "c1",
        },
        {
            "type": "response.done",
            "response": {
                "status": "cancelled",
                "status_details": {"type": "cancelled", "reason": "turn_detected"},
            },
        },
        {
            "type": "response.function_call_arguments.done",
            "name": "set_volume",
            "arguments": '{"level": 40}',
            "call_id": "c2",
        },
        {"type": "response.done", "response": {"status": "completed"}},
    ])
    demo._read_events(demo.session)
    assert demo.room.state["light_on"] is False  # 被打断的开灯没有执行
    assert demo.room.state["volume"] == 40  # 之后服务端自动回答的那一轮照常执行
    assert demo.session.responses == 1
    tools = [m for m in demo.pushed if isinstance(m, dict) and m.get("type") == "tool"]
    assert [m["name"] for m in tools] == ["set_volume"]
    assert not any(isinstance(m, dict) and m.get("type") == "error" for m in demo.pushed)


def test_demo_answers_when_the_server_drops_a_turn_after_the_response_ended():
    from dashscope.errors import DashScopeError

    demo = _demo([
        {"type": "response.created", "response": {"id": "r1"}},
        {"type": "response.done", "response": {"status": "completed"}},
    ])

    raised = False

    def events():
        nonlocal raised
        if raised:
            demo.closed = True  # 读完即用户挂断，不触发重连
            return
        yield from demo.session._events
        raised = True
        raise DashScopeError(
            "speech stopped",
            body={"error": {"type": "invalid_request_error", "param": "input_audio_buffer.speech_stopped"}},
        )

    demo.session.events = events
    demo._read_events(demo.session)
    assert demo.session.responses == 1  # 上一轮已经结束，错误到来后立刻补答
    assert not any(isinstance(m, dict) and m.get("type") == "error" for m in demo.pushed)


def test_demo_still_answers_an_owed_turn_when_the_followup_is_cancelled():
    demo = _demo([
        {
            "type": "response.function_call_arguments.done",
            "name": "set_light",
            "arguments": '{"on": true}',
            "call_id": "c1",
        },
        {"type": "response.created", "response": {"id": "r1"}},
        {"type": "response.done", "response": {"status": "cancelled"}},
    ])
    demo.owe_reply = True
    demo._read_events(demo.session)
    assert demo.room.state["light_on"] is False
    assert demo.session.responses == 1
    assert not any(isinstance(m, dict) and m.get("type") == "error" for m in demo.pushed)


def _errors(demo):
    return [m["message"] for m in demo.pushed if isinstance(m, dict) and m.get("type") == "error"]


def test_classify_error_keeps_provider_codes_in_one_place():
    assert classify_error({"type": "invalid_request_error", "param": "input_audio_buffer.speech_stopped"}) == (
        "retry_turn", None)
    action, message = classify_error({"type": "invalid_request_error", "code": "data_inspection_failed"})
    assert action == "notify" and "内容安全审核" in message
    assert classify_error({"type": "server_error"})[0] == "fatal"


def test_demo_reconnects_when_the_session_drops_and_keeps_the_room():
    # 2026-12-22 实测：内容审核拦下一句话后会话被关，原来整个通话直接断掉
    from dashscope.errors import DashScopeError

    demo = _demo(_demo_tool(1), drop=True)
    first = demo.session
    raised = False

    def events():
        nonlocal raised
        if raised:  # 按 20261222-021003 的日志：审核报错后再读，SDK 抛一个字段全空的连接错误
            raise DashScopeError("realtime connection closed before response.done", body={"error": {"type": None}})
        yield from first._events
        raised = True
        raise DashScopeError("blocked", body={"error": {"type": "invalid_request_error", "code": "data_inspection_failed"}})

    first.events = events
    demo._read_events(demo.session)
    assert demo.room.state["light_on"] is True  # 设备状态保留
    assert first.closed and demo.session is not first and demo.reopened == [demo.session]
    assert any("内容安全审核" in m for m in _errors(demo)) and any("重新连上" in m for m in _errors(demo))
    assert {"type": "hangup"} not in demo.pushed
    # 2026-12-22 实测：被中断的那次回答等不到结束，页面一直停在「思考中」
    assert {"type": "assistant_done", "final": True} in demo.pushed


def test_demo_retries_when_reconnecting_fails_once():
    demo = _demo([], drop=True)
    attempts = []

    def flaky():
        attempts.append(1)
        if len(attempts) == 1:
            raise ConnectionError("网络抖了一下")
        return _FakeRealtime([])

    demo.connect_session = flaky
    demo._read_events(demo.session)
    assert len(attempts) == 2 and len(demo.reopened) == 1
    assert {"type": "hangup"} not in demo.pushed


def test_demo_hangs_up_when_new_sessions_keep_dropping():
    # 连上后又马上断（比如会话配置被拒）也计入失败；正常答完一轮才清零
    demo = _demo([], drop=True)
    for _ in range(MAX_RECOVER + 1):
        demo._read_events(demo.session)  # 每个新会话一读就断
    assert len(demo.reopened) == MAX_RECOVER
    assert {"type": "hangup"} in demo.pushed and demo.ending


def test_demo_recovers_from_its_own_bug_instead_of_ending_the_call():
    demo = _demo([{"type": "response.audio.delta", "delta": "不是 base64"}], drop=True)
    demo._read_events(demo.session)
    assert demo.reopened and {"type": "hangup"} not in demo.pushed


def test_demo_hangs_up_with_a_reason_when_reconnecting_keeps_failing():
    demo = _demo([], drop=True)

    def refuse():
        raise RuntimeError("401 Unauthorized")

    demo.connect_session = refuse
    for _ in range(3):
        demo._recover(demo.session, "实时会话被服务端关闭")
    assert {"type": "hangup"} in demo.pushed
    assert any("401" in m and "DASHSCOPE_API_KEY" in m for m in _errors(demo))


def test_demo_does_not_reconnect_after_the_page_hangs_up():
    demo = _demo([], drop=True)
    demo.closed = True
    demo._read_events(demo.session)
    assert demo.reopened == [] and _errors(demo) == []


def test_demo_log_records_a_dropped_turn(tmp_path):
    from dashscope.errors import DashScopeError

    from voice_s2s_lab.demo_log import SessionLog, summarize_server

    assert summarize_server({"type": "response.audio.delta", "delta": "aaaa"}) is None
    done = summarize_server({
        "type": "response.done",
        "response": {
            "id": "resp_1",
            "status": "cancelled",
            "status_details": {"type": "cancelled", "reason": "turn_detected"},
            "output": [{"type": "function_call", "name": "set_light", "arguments": '{"on": true}', "audio": "secret"}],
        },
    })
    assert done["status"] == "cancelled"
    assert "audio" not in done["output"][0]
    assert SessionLog(tmp_path / "redact.jsonl").write("·", "note", message="sk-secretkey") or True
    assert "sk-***" in (tmp_path / "redact.jsonl").read_text(encoding="utf-8")
    assert "sk-secretkey" not in (tmp_path / "redact.jsonl").read_text(encoding="utf-8")

    demo = _demo([
        {"type": "response.audio.delta", "delta": "aaaa"},
        {"type": "response.created", "response": {"id": "r1"}},
        {"type": "response.done", "response": {"id": "r1", "status": "completed", "output": []}},
    ])
    demo.log = SessionLog(tmp_path / "session.jsonl")
    raised = False

    def events():
        nonlocal raised
        if raised:
            demo.closed = True  # 读完即用户挂断，不触发重连
            return
        yield from demo.session._events
        raised = True
        raise DashScopeError(
            "speech stopped",
            body={"error": {
                "type": "invalid_request_error",
                "param": "input_audio_buffer.speech_stopped",
                "message": "no response was created",
            }},
        )

    demo.session.events = events
    demo._read_events(demo.session)
    demo.log.close()
    rows = [json.loads(line) for line in (tmp_path / "session.jsonl").read_text(encoding="utf-8").splitlines()]
    assert not any(row["type"] == "response.audio.delta" for row in rows)
    assert any(row["dir"] == "←" and row["type"] == "_sdk_error" and row["error"]["param"] == "input_audio_buffer.speech_stopped" for row in rows)
    assert any(row["dir"] == "·" and row["type"] == "owe_reply" and row["action"] == "create" for row in rows)
    assert any(row["dir"] == "→" and row["type"] == "response.create" for row in rows)
