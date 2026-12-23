"""Live Demo 的离线测试：假模型和假会话，不联网，也不真等设备。

开电视的耗时在这里用 Event 卡住再放行，只为了测排队；真接口会自己阻塞，调用方事先不知道要等多久。
"""

import array
import base64
import json
import threading
import time

from voice_s2s_lab.demo import MAX_RECOVER, REPEAT_LIMIT
from voice_s2s_lab.demo_live import OUTPUT_IDLE_S, LiveDemoSession, is_silent
from voice_s2s_lab.live_agent import Hooks, LiveAgent, Task
from voice_s2s_lab.room import Room


class _Bag:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class _Call:
    def __init__(self, call_id, name, arguments):
        self.id = call_id
        self.function = _Bag(name=name, arguments=arguments)


def _text(content):
    return _Bag(content=content, tool_calls=None)


def _tool(call_id, name, arguments="{}"):
    return _Bag(content=None, tool_calls=[_Call(call_id, name, arguments)])


class _LLM:
    """按用户原话依次返回写好的回复。队列空了还来问，就当场失败，避免测试停不下来。"""

    def __init__(self):
        self.queues = {}
        self.seen = []
        self.lock = threading.Lock()

    def add(self, user_text, *steps):
        self.queues.setdefault(user_text, []).extend(steps)

    def create(self, **kwargs):
        content = kwargs["messages"][1]["content"]
        with self.lock:
            self.seen.append(content)
            queue = next((items for key, items in self.queues.items() if f"用户原话：{key}" in content), None)
            if not queue:
                raise AssertionError(f"没有为这次请求准备回复：{content[:160]}")
            step = queue.pop(0)
        if isinstance(step, Exception):
            raise step
        return _Bag(choices=[_Bag(message=step)])


class _Recorder:
    def __init__(self):
        self.tools = []
        self.finished = []
        self.events = {}
        self.lock = threading.Lock()

    def hooks(self):
        return Hooks(self._tool, self._finish)

    def _tool(self, name, args, result):
        with self.lock:
            self.tools.append((name, args, result))

    def _finish(self, task, reply, hangup):
        with self.lock:
            self.finished.append((task.id, reply, hangup))
            self.events.setdefault(task.id, threading.Event()).set()

    def wait(self, task_id, timeout=1):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.lock:
                event = self.events.get(task_id)
            if event is not None and event.wait(max(0.0, deadline - time.monotonic())):
                return
        raise AssertionError(f"任务 {task_id} 没有在 {timeout}s 内办完")

    def reply(self, task_id):
        return next(item for item in self.finished if item[0] == task_id)


def _agent(llm, room, hooks):
    agent = LiveAgent.__new__(LiveAgent)
    agent.model = "fake"
    agent.llm = _Bag(chat=_Bag(completions=llm))
    agent.room = room
    agent.hooks = hooks
    agent.lock = threading.Lock()
    agent.lanes = {}
    agent.tasks = []
    agent.pending = {}
    return agent


def _task(task_id, summary, user_text, utterance, dialog="用户：你好"):
    return Task(task_id, summary, user_text, dialog, f"item_{utterance}")


def _block_tv(monkeypatch):
    """替换 demo.time.sleep：开电视进到这里就停住，直到测试放行。"""
    gate = threading.Event()
    entered = threading.Event()

    def sleep(seconds):
        entered.set()
        gate.wait()

    monkeypatch.setattr("voice_s2s_lab.demo.time.sleep", sleep)
    return gate, entered


def _wait_until(pred, timeout=1):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        threading.Event().wait(0.005)  # 不用 time.sleep：它可能已被 _block_tv 换掉
    return False


class _FakeLive:
    def __init__(self, events=()):
        self._events = list(events)
        self.shut = False
        self.thinking = []
        self.commentary = []

    def events(self):
        yield from self._events

    def connect(self):
        pass

    def update_session(self, **kwargs):
        pass

    def close(self):
        self.shut = True

    def append_thinking(self, text, delegation_id):
        self.thinking.append((text, delegation_id))

    def append_commentary(self, text, delegation_id):
        self.commentary.append((text, delegation_id))


def _live():
    demo = LiveDemoSession.__new__(LiveDemoSession)
    demo.room = Room()
    demo.session = _FakeLive()
    demo.connect_session = lambda: _FakeLive()
    demo.agent = None
    demo.lock = threading.RLock()
    demo.closed = False
    demo.ending = False
    demo.failures = 0
    demo.quiet_s = OUTPUT_IDLE_S
    demo.dialog = []
    demo.reader = None
    demo.tasks = {}
    demo.log = None
    demo.pushed = []
    demo.push = lambda message: demo.pushed.append(message)
    return demo


def _pcm(*samples):
    return array.array("h", samples).tobytes()


def _audio(demo, *samples):
    pcm = _pcm(*samples)
    demo._on_event(demo.session, {"type": "session.output_audio.delta", "delta": base64.b64encode(pcm).decode()})
    return pcm


def test_live_blocking_tv_does_not_hold_up_another_delegation(monkeypatch):
    # 开电视卡住时，另一个委托照样把灯关掉；电视要等接口放行才打开
    gate, entered = _block_tv(monkeypatch)
    room = Room()
    room.state["light_on"] = True
    room.state["tv"]["on"] = False
    llm = _LLM()
    llm.add("打开电视", _tool("tv1", "set_tv_power", '{"on": true}'), _text("电视开好了"))
    llm.add("把灯关掉", _tool("l1", "set_light", '{"on": false}'), _text("灯关了"))
    rec = _Recorder()
    agent = _agent(llm, room, rec.hooks())
    tv = agent.submit(_task("tv", "开电视", "打开电视", 1))
    try:
        assert entered.wait(1)
        light = agent.submit(_task("light", "关灯", "把灯关掉", 2))
        rec.wait("light")
        assert room.state["light_on"] is False and room.state["tv"]["on"] is False
        assert rec.reply("light") == ("light", "灯关了", False)
        assert not any(item[0] == "tv" for item in rec.finished)
    finally:
        gate.set()
    tv.join(2)
    light.join(2)
    assert not tv.is_alive() and not light.is_alive()
    assert room.state["tv"]["on"] is True
    assert rec.reply("tv") == ("tv", "电视开好了", False)


def test_live_device_that_never_returns_ends_the_delegation(monkeypatch):
    # 设备一直不返回：到点把「不知道有没有成功」交给后台，委托照样能办完
    monkeypatch.setattr("voice_s2s_lab.demo.DEVICE_TIMEOUT_S", 0.05)
    gate, _ = _block_tv(monkeypatch)
    room = Room()
    room.state["tv"]["on"] = False
    llm = _LLM()
    llm.add("打开电视", _tool("tv1", "set_tv_power", '{"on": true}'), _text("电视没有响应"))
    rec = _Recorder()
    agent = _agent(llm, room, rec.hooks())
    try:
        agent.submit(_task("tv", "开电视", "打开电视", 1))
        rec.wait("tv")
        assert rec.tools[0][2]["error"] == "timeout"
        assert rec.reply("tv") == ("tv", "电视没有响应", False)
    finally:
        gate.set()


def test_live_calls_to_the_same_device_queue_up(monkeypatch):
    # 开机途中要求关：先开完再关，最后一定是关着的
    gate, entered = _block_tv(monkeypatch)
    room = Room()
    room.state["tv"]["on"] = False
    llm = _LLM()
    llm.add("打开电视", _tool("tv1", "set_tv_power", '{"on": true}'), _text("开了"))
    llm.add("关掉电视", _tool("tv2", "set_tv_power", '{"on": false}'), _text("关了"))
    rec = _Recorder()
    agent = _agent(llm, room, rec.hooks())
    opening = agent.submit(_task("open", "开电视", "打开电视", 1))
    try:
        assert entered.wait(1)
        first = agent.lanes["tv"]
        closing = agent.submit(_task("close", "关电视", "关掉电视", 2))
        assert _wait_until(lambda: agent.lanes["tv"] is not first)
        queued = agent.lanes["tv"]
        assert _wait_until(queued.is_alive)
        queued.join(0.2)
        assert queued.is_alive() and rec.tools == []  # 关的那次还排在开机后面，两个都没返回
    finally:
        gate.set()
    opening.join(2)
    closing.join(2)
    assert not opening.is_alive() and not closing.is_alive()
    assert [(name, args.get("on")) for name, args, _ in rec.tools] == [("set_tv_power", True), ("set_tv_power", False)]
    assert room.state["tv"]["on"] is False


def test_live_checkout_runs_only_after_the_user_speaks_again():
    # 签出第一次不执行；同一个委托里再调一次也不执行。用户又说了一句之后，新委托同参再调才执行
    room = Room()
    room.state["checked_in"] = True
    llm = _LLM()
    llm.add("我要签出", _tool("o1", "check_out"), _tool("o2", "check_out"), _text("签出需要再确认一次"))
    llm.add("确认签出", _tool("o3", "check_out"), _text("已经签出"))
    rec = _Recorder()
    agent = _agent(llm, room, rec.hooks())
    first = agent.submit(_task("ask", "签出", "我要签出", 1))
    first.join(2)
    assert not first.is_alive()
    assert room.state["checked_in"] is True
    assert [result.get("need_confirm") for _, _, result in rec.tools] == [True, True]
    second = agent.submit(_task("confirm", "确认签出", "确认签出", 2))
    second.join(2)
    assert not second.is_alive()
    assert room.state["checked_in"] is False
    assert rec.tools[-1][2] == {"ok": True}


def test_live_checkout_is_voided_when_the_user_does_something_else():
    # 问过之后用户改口办了别的事：原来的签出作废，再提要重新问，不能直接执行
    room = Room()
    room.state["checked_in"] = True
    llm = _LLM()
    llm.add("我要签出", _tool("o1", "check_out"), _text("请确认是否签出"))
    llm.add("把灯打开", _tool("l1", "set_light", '{"on": true}'), _text("灯开了"))
    llm.add("还是签出", _tool("o2", "check_out"), _text("那要再确认一次"))
    rec = _Recorder()
    agent = _agent(llm, room, rec.hooks())
    ask = agent.submit(_task("ask", "签出", "我要签出", 1))
    ask.join(2)
    other = agent.submit(_task("other", "开灯", "把灯打开", 2))
    other.join(2)
    assert room.state["light_on"] is True and room.state["checked_in"] is True
    again = agent.submit(_task("again", "签出", "还是签出", 2))
    again.join(2)
    assert not again.is_alive()
    assert room.state["checked_in"] is True
    assert rec.tools[-1][2].get("need_confirm") is True


def test_live_checkout_is_not_released_by_a_task_in_the_same_utterance():
    # 用户没再说话：另一个新委托即使参数相同，也不算确认
    room = Room()
    room.state["checked_in"] = True
    llm = _LLM()
    llm.add("我要签出", _tool("o1", "check_out"), _text("请确认"))
    llm.add("我要签出", _tool("o2", "check_out"), _text("还是要确认"))
    rec = _Recorder()
    agent = _agent(llm, room, rec.hooks())
    first = agent.submit(_task("ask", "签出", "我要签出", 1))
    first.join(2)
    second = agent.submit(_task("again", "签出", "我要签出", 1))
    second.join(2)
    assert not second.is_alive()
    assert room.state["checked_in"] is True
    assert [result.get("need_confirm") for _, _, result in rec.tools] == [True, True]


def test_live_request_includes_user_text_running_work_and_pending_confirms(monkeypatch):
    # 发给后台的请求要带上用户原话、还没办完的操作、等确认的操作
    gate, entered = _block_tv(monkeypatch)
    room = Room()
    room.state["tv"]["on"] = False
    room.state["checked_in"] = True
    llm = _LLM()
    llm.add("我要签出", _tool("o1", "check_out"), _text("请确认签出"))
    llm.add("打开电视", _tool("tv1", "set_tv_power", '{"on": true}'), _text("电视开了"))
    llm.add("原话在这里", _text("知道了"))
    rec = _Recorder()
    agent = _agent(llm, room, rec.hooks())
    checkout = agent.submit(_task("ask", "签出", "我要签出", 1))
    checkout.join(2)
    opening = agent.submit(_task("tv", "开电视", "打开电视", 2))
    try:
        assert entered.wait(1)
        look = agent.submit(_task("look", "看一下", "原话在这里", 3, dialog="用户：先签出"))
        rec.wait("look")
        request = next(content for content in llm.seen if "原话在这里" in content)
        assert "用户原话：原话在这里" in request
        assert '- 「打开电视」（开电视）正在办\n  - set_tv_power({"on": true})：已发给设备，还没返回' in request
        assert "- 「我要签出」（签出）已办完\n  - check_out({})：还没执行，等用户确认\n  - 已告诉用户：请确认签出" in request
        assert "已经问过用户、等待确认的操作：check_out({})" in request
    finally:
        gate.set()
    opening.join(2)
    look.join(2)


def test_live_stops_when_the_same_operation_repeats():
    # 同一个操作连续做到 REPEAT_LIMIT 次就停，不再问模型
    room = Room()
    llm = _LLM()
    steps = [_tool(f"c{i}", "set_light", '{"on": true}') for i in range(REPEAT_LIMIT + 2)]
    steps.append(_text("不该再问到这里"))
    llm.add("开灯", *steps)
    rec = _Recorder()
    agent = _agent(llm, room, rec.hooks())
    thread = agent.submit(_task("repeat", "开灯", "开灯", 1))
    thread.join(2)
    assert not thread.is_alive()
    assert len(rec.tools) == REPEAT_LIMIT
    assert rec.reply("repeat")[1] == "同一个操作反复执行没有进展，已经停下。"
    assert room.state["light_on"] is True


def test_live_does_not_stop_a_chain_of_different_calls():
    # 参数一直在变就不算同一个操作，超过 REPEAT_LIMIT 次也继续，直到模型自己说完
    room = Room()
    llm = _LLM()
    steps = [_tool(f"c{i}", "set_volume", json.dumps({"level": i})) for i in range(REPEAT_LIMIT + 2)]
    steps.append(_text("都弄好了"))
    llm.add("调音量", *steps)
    rec = _Recorder()
    agent = _agent(llm, room, rec.hooks())
    thread = agent.submit(_task("volume", "调音量", "调音量", 1))
    thread.join(2)
    assert not thread.is_alive()
    assert rec.reply("volume") == ("volume", "都弄好了", False)
    assert len(rec.tools) == REPEAT_LIMIT + 2
    assert room.state["volume"] == REPEAT_LIMIT + 1


def test_live_tells_the_front_when_the_llm_fails():
    # 模型抛异常也要给前台一个交代，不能让这次委托一直没有结果
    room = Room()
    llm = _LLM()
    llm.add("开灯", RuntimeError("boom"))
    rec = _Recorder()
    agent = _agent(llm, room, rec.hooks())
    thread = agent.submit(_task("bad", "开灯", "开灯", 1))
    thread.join(2)
    assert not thread.is_alive()
    assert rec.reply("bad") == ("bad", "后台处理出错，这次没有办完，请用户再说一遍。", False)
    assert room.state["light_on"] is False


def test_is_silent_compares_the_peak_to_the_threshold():
    # 空帧、峰值低于门槛的是静音；刚好到门槛（正或负）算有声音
    assert is_silent(b"")
    assert is_silent(_pcm(0, 50, -99))
    assert not is_silent(_pcm(100))
    assert not is_silent(_pcm(-100))


def test_live_keeps_pauses_inside_speech_and_drops_silence_after_it():
    # 没开口时的静音不推；开口后的停顿照推；连续静音满 1.5 秒算说完，之后不推；再开口又恢复
    demo = _live()
    half_second = [0] * 12000
    _audio(demo, *half_second)
    assert demo.pushed == []
    voiced = _audio(demo, 0, 100)
    pause = _audio(demo, *half_second)
    again = _audio(demo, 0, 100)
    assert demo.pushed == [voiced, pause, again]
    for _ in range(5):
        _audio(demo, *half_second)
    assert demo.pushed == [voiced, pause, again, pause, pause]
    _audio(demo, 0, 100)
    assert demo.pushed == [voiced, pause, again, pause, pause, voiced]


def test_live_drops_silence_right_after_an_interruption():
    # 被打断就是不说了，后面的静音不用再推
    demo = _live()
    voiced = _audio(demo, 0, 100)
    demo._on_event(demo.session, {"type": "session.output_audio.interrupted"})
    _audio(demo, 0, 0)
    assert demo.pushed == [voiced, {"type": "interrupt"}]


def test_live_delegation_task_keeps_summary_user_text_and_recent_dialog():
    # 委托事件变成后台任务：摘要用事件里的，原话用上下文最后一条用户的话，最近对话直接用百炼随委托带来的
    demo = _live()
    captured = []
    demo.agent = _Bag(submit=lambda task: captured.append(task))
    demo._on_delegation(demo.session, {
        "type": "session.delegation.created",
        "delegation_id": "del-1",
        "summary": "关掉灯光",
        "context": {"messages": [
            {"role": "assistant", "content": "在听"},
            {"role": "user", "content": "昨天说的不算"},
            {"role": "user", "content": "把灯关掉", "item_id": "item_7"},
        ]},
    })
    task = captured[0]
    assert task.id == "del-1" and task.summary == "关掉灯光"
    assert task.user_text == "把灯关掉"
    assert task.dialog == "助手：在听\n用户：昨天说的不算\n用户：把灯关掉"
    assert task.utterance == "item_7"  # 用服务端给的编号认是哪一句话
    assert demo.tasks["del-1"] is demo.session
    assert {"type": "speech_stopped"} in demo.pushed


def test_live_sends_each_result_once_as_commentary_and_no_progress():
    # 办完的结果走 append_commentary，每个委托只发一次；进度不发，前台会照着念
    demo = _live()
    llm = _LLM()
    llm.add("把灯打开", _tool("c1", "set_light", '{"on": true}'), _text("灯已经打开"))
    llm.add("把灯关掉", _tool("c2", "set_light", '{"on": false}'), _text("灯已经关掉"))
    agent = _agent(llm, demo.room, Hooks(demo._tool_done, demo._finished, demo._log))
    first = _task("del-9", "开灯", "把灯打开", 1)
    demo.tasks[first.id] = demo.session
    thread = agent.submit(first)
    thread.join(2)
    second = _task("del-10", "关灯", "把灯关掉", 2)
    demo.tasks[second.id] = demo.session
    thread = agent.submit(second)
    thread.join(2)
    assert demo.session.commentary == [("灯已经打开", "del-9"), ("灯已经关掉", "del-10")]
    assert demo.session.thinking == []
    assert demo.room.state["light_on"] is False


def test_live_reconnect_drops_old_results_but_still_pushes_state(monkeypatch):
    # 重连之后，旧委托的结果不发给新会话；设备状态照样推给页面
    gate, entered = _block_tv(monkeypatch)
    demo = _live()
    old = demo.session
    demo.room.state["tv"]["on"] = False
    llm = _LLM()
    llm.add("打开电视", _tool("tv1", "set_tv_power", '{"on": true}'), _text("电视开好了"))
    agent = _agent(llm, demo.room, Hooks(demo._tool_done, demo._finished, demo._log))
    task = _task("old", "开电视", "打开电视", 1)
    demo.tasks[task.id] = old
    thread = agent.submit(task)
    try:
        assert entered.wait(1)
        new = _FakeLive()
        demo._open = lambda: None
        demo.connect_session = lambda: new
        demo._recover(old, "断开")
        assert demo.session is new and old.shut
        assert new.thinking == [] and new.commentary == []
    finally:
        gate.set()
    thread.join(2)
    assert not thread.is_alive()
    assert demo.room.state["tv"]["on"] is True
    assert new.thinking == [] and new.commentary == []
    assert old.commentary == []
    states = [item for item in demo.pushed if isinstance(item, dict) and item.get("type") == "state"]
    assert states and states[-1]["state"]["tv"]["on"] is True


def test_live_hangs_up_only_when_recover_failures_reach_the_limit():
    # 建连失败还没到上限就再试，不挂断；每一次都失败，试满才挂断
    demo = _live()
    opened = []
    demo._open = lambda: opened.append(demo.session)
    tries = []

    def flaky():
        tries.append(1)
        if len(tries) < MAX_RECOVER:
            raise ConnectionError("网络抖了一下")
        return _FakeLive()

    demo.connect_session = flaky
    demo._recover(demo.session, "断开")
    assert len(tries) == MAX_RECOVER and len(opened) == 1
    assert {"type": "hangup"} not in demo.pushed

    demo = _live()
    tries = []
    demo._open = lambda: None

    def refuse():
        tries.append(1)
        if len(tries) > MAX_RECOVER:
            return _FakeLive()
        raise RuntimeError("连不上")

    demo.connect_session = refuse
    demo._recover(demo.session, "又断了")
    assert len(tries) == MAX_RECOVER
    assert {"type": "hangup"} in demo.pushed and demo.ending
    assert any(item.get("type") == "error" and "连不上" in item["message"] for item in demo.pushed)


def test_live_does_not_reconnect_after_the_page_disconnects():
    # 页面主动断开：会话跟着结束，不再重连，也不报连接中断
    demo = _live()
    calls = []
    demo.connect_session = lambda: calls.append(1) or _FakeLive()
    demo.closed = True
    demo._read_events(demo.session)
    assert calls == []
    assert not any(isinstance(item, dict) and item.get("type") == "error" for item in demo.pushed)
    assert {"type": "hangup"} not in demo.pushed


def test_live_hangs_up_right_after_the_backend_ends_the_call():
    # 道别由前台说：后台办完挂断就通知页面，不再给前台塞一句话；页面自己等声音播完
    demo = _live()
    llm = _LLM()
    llm.add("再见", _tool("c1", "end_call", "{}"), _text(""))
    agent = _agent(llm, demo.room, Hooks(demo._tool_done, demo._finished, demo._log))
    task = _task("bye", "挂断", "再见", 1)
    demo.tasks[task.id] = demo.session
    agent.submit(task).join(2)
    assert demo.pushed[-1] == {"type": "hangup"} and demo.ending
    assert demo.session.commentary == []


def test_live_close_waits_for_the_server_to_confirm():
    # 官方流程：先发 session.close，收到 session.closed 再断开连接
    demo = _live()
    order = []
    asked = threading.Event()

    def events():
        assert asked.wait(1)
        order.append("session.closed")
        yield {"type": "session.closed", "usage": {"seconds": 12}}

    demo.session.events = events
    demo.session.end_session = lambda: (order.append("session.close"), asked.set())
    demo.session.close = lambda: order.append("断开")
    demo.reader = threading.Thread(target=demo._read_events, args=(demo.session,), daemon=True)
    demo.reader.start()
    demo.close()
    assert order == ["session.close", "session.closed", "断开"]
    assert demo.pushed == []  # 页面已经走了，不再推消息，也不重连
