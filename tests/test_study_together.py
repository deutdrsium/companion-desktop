"""Offline study protocol, presentation, and activity arbitration."""

import asyncio
from contextlib import closing
import io
import json
from time import monotonic
from urllib.error import HTTPError
from uuid import UUID

import pytest

from companion_desktop.client import shared_media, study_together
from companion_desktop.client.config import DEFAULTS
from companion_desktop.client.controller import Controller
from companion_desktop.client.device_backend import DeviceBackend
from companion_desktop.client.subtitle_server import SubtitleServer
from companion_desktop.contracts.wire import ProtocolError
from companion_desktop.games.stardew.adapter import StardewBridge
from companion_desktop.session import client
from companion_desktop.ui.paint import Character
from companion_desktop.ui.settings import PAGES
from fakes import FakePlayer, FakeSubtitles
from test_shared_media import LocalSource, MediaHost


REF = {"device_id": "device", "desktop_session_id": "session", "generation": 1}
GREETING = "一起开始吧。"
GOAL = "练习题"


class StudyHost:
    def __init__(self):
        self.calls = []
        self.label = "<em>测试读物</em>"
        self.mode = "reading"
        self.status = "active"
        self.speak = True
        self.release_start = asyncio.Event()
        self.release_start.set()
        self.release_end = asyncio.Event()
        self.release_end.set()
        self.cancelled_start = False
        self.cancelled_end = False
        self.active_binding = None
        self.activate_on_reply = False

    async def __call__(self, operation, payload, *, before_send=None):
        if before_send is not None and not before_send(True):
            raise AssertionError("retired request reached the host")
        self.calls.append((operation, payload))
        response = {"ok": True, "study_session_id": payload["study_session_id"]}
        if operation == "end":
            try:
                await self.release_end.wait()
            except asyncio.CancelledError:
                self.cancelled_end = True
                raise
            if {key: value for key, value in payload.items() if key != "reason"} != self.active_binding:
                raise ProtocolError("stale_session")
            self.active_binding = None
            return {**response, "status": "ended"}
        if operation == "start":
            if self.active_binding is not None:
                raise ProtocolError("study_active")
            binding = {key: value for key, value in payload.items() if key != "goal"}
            if not self.activate_on_reply:
                self.active_binding = binding
            try:
                await self.release_start.wait()
            except asyncio.CancelledError:
                self.cancelled_start = True
                raise
            if self.activate_on_reply:
                self.active_binding = binding
        elif self.status != "active":
            self.active_binding = None
        return {**response, "revision": payload["revision"], "status": self.status,
                "companion_state": {"mode": self.mode, "label": self.label},
                "greeting": {"text": GREETING, "speak": self.speak}}


class Rig:
    def __init__(self, backend, controller, host, speech):
        self.backend, self.controller, self.host, self.speech = backend, controller, host, speech
        self.study = backend.study_together

    def settle(self, delay=0):
        self.backend.loop.run_until_complete(asyncio.sleep(delay))
        for _ in range(8):
            self.backend._pump()

    def wait_for(self, condition):
        async def until():
            while not condition():
                await asyncio.sleep(0.005)

        self.backend.loop.run_until_complete(asyncio.wait_for(until(), timeout=2))

    def enable(self):
        self.controller.prefs.set("study_together_enabled", True)

    def withdraw(self):
        session = self.backend.session
        session._grant = frozenset()
        session._set_capabilities(permissions=[])

    def disconnect(self):
        self.backend.session._set_connection("reconnecting", generation=REF["generation"])

    def connect(self, generation=REF["generation"], *, speak=True):
        session = self.backend.session
        session.session = {**REF, "generation": generation}
        session._grant = frozenset({"speak"}) if speak else frozenset()
        session._set_capabilities(tts=speak, permissions=sorted(session._grant))
        session._set_connection("connected", generation=generation)


@pytest.fixture
def rig(qapp, prefs, tmp_path, monkeypatch):
    host = StudyHost()
    monkeypatch.setattr(DeviceBackend, "_end_screen", lambda *args, **kwargs: None)
    monkeypatch.setattr(DeviceBackend, "_shared_media_request", MediaHost())
    monkeypatch.setattr(shared_media, "LocalPlayer", LocalSource)
    cfg = {**DEFAULTS, "server": {**DEFAULTS["server"], "api_path": "/desktop"},
           "stardew": {**DEFAULTS["stardew"], "enabled": True}}
    backend = DeviceBackend("http://127.0.0.1", "synthetic", cfg, tmp_path)
    monkeypatch.setattr(backend.study_together, "_new_request", lambda: host)
    speech = []

    def enqueue(segments, start=0):
        speech.append((backend.generation, segments[start:]))
        return backend.generation

    monkeypatch.setattr(backend, "enqueue_speech", enqueue)
    controller = Controller(Character("Test"), "Test", prefs, backend, player=FakePlayer(),
                            subtitles=FakeSubtitles(), device=True)
    backend.history_ready = True
    result = Rig(backend, controller, host, speech)
    result.connect()
    yield result
    if not backend.closed:
        host.release_start.set()
        result.settle()
        backend.close(0)
    controller.quitting = True
    controller.panel.close()
    if controller.settings is not None:
        controller.settings.close()


@pytest.fixture
def subtitle_server(rig, tmp_path, monkeypatch):
    with closing(SubtitleServer(tmp_path / "subtitle-test", port=0)) as server:
        monkeypatch.setattr(rig.controller, "subtitles", server)
        yield server


def test_feature_defaults_off_and_settings_enable_both_actions(rig, monkeypatch):
    panel = rig.controller.panel
    assert DEFAULTS["study_together_enabled"] is False
    assert not rig.study.enabled
    assert not panel.study_action.isVisible()
    assert panel.study_bar.isHidden()
    assert not rig.study.start(GOAL)
    rig.controller._toggle_study()
    rig.settle()
    assert rig.host.calls == []
    rig.controller.open_settings(PAGES.index("一起听看"))
    toggle = rig.controller.settings.study_toggle
    assert not toggle.isChecked()
    toggle.setChecked(True)
    assert panel.study_action.isVisible()
    assert panel.study_action in panel.more_menu().actions()
    monkeypatch.setattr("companion_desktop.client.controller.QInputDialog.getText",
                        lambda *args: (GOAL, True))
    panel.study_action.trigger()
    rig.settle()
    assert rig.study.state == "active"
    toggle.setChecked(False)
    assert not panel.study_action.isVisible()
    assert panel.study_bar.isHidden()


def test_manual_round_trip_and_read_only_status(rig, caplog, monkeypatch):
    rig.enable()
    monkeypatch.setattr(study_together, "STATUS_INTERVAL", 0.01)
    assert rig.study.start(f"  {GOAL}  ")
    session = rig.study.session
    assert rig.study.state == "starting"
    assert UUID(hex=session.study_session_id).hex == session.study_session_id
    assert session.device_generation == 1
    rig.settle()
    binding = {"device_id": "device", "session_id": "session", "generation": 1,
               "study_session_id": session.study_session_id, "revision": session.revision}
    assert rig.host.calls[0] == ("start", {**binding, "goal": GOAL})
    panel = rig.controller.panel
    assert "正在阅读 · <em>测试读物</em>" in panel.study_status.text()
    assert panel.study_status.text().startswith("已学习 00:")
    assert not panel.study_bar.isHidden()
    grant = rig.study.companion_state
    grant["label"] = "Modified locally"
    assert rig.study.companion_state["label"] == rig.host.label
    generation, segments = rig.speech[0]
    assert segments == [GREETING]
    rig.backend.audio.emit(generation, "first", 0, GREETING, b"", False)
    rig.controller.player.play_next()
    assert rig.controller.subtitles.states[-1] == ("speaking", GREETING)
    rig.controller.player.finish()
    assert rig.controller.subtitles.states[-1] == ("idle", None)
    rig.host.mode, rig.host.label = "busy", ""
    rig.settle(0.035)
    assert rig.host.calls[1] == ("status", binding)
    assert "伴侣忙碌" in panel.study_status.text()
    assert len(rig.speech) == 1
    panel.study_end.click()
    assert rig.study.session is None and session.goal is None
    assert panel.study_bar.isHidden()
    rig.settle()
    assert rig.host.calls[-1] == ("end", {**binding, "reason": "user_end"})
    assert rig.study.revision > binding["revision"]
    assert GOAL not in caplog.text
    store = rig.controller.prefs.store
    assert all(GOAL not in str(store.value(key)) for key in store.allKeys())
    assert not rig.controller.periodic and not rig.controller.one_shot_active
    assert not rig.backend.shared_media.active and not rig.backend.shared_media.local_player.frame_sampling


def test_same_lease_reopens_after_end_with_original_revision(rig):
    rig.enable()
    assert rig.study.start()
    rig.settle()
    original = rig.host.active_binding.copy()
    rig.host.release_end.clear()
    rig.study.end()
    assert rig.study.start()
    rig.settle()
    assert rig.host.calls[-1] == ("end", {**original, "reason": "user_end"})
    assert rig.study.state == "starting"
    rig.host.release_end.set()
    rig.settle()
    assert rig.study.state == "active"
    current = rig.host.active_binding
    assert current["session_id"] == original["session_id"]
    assert current["generation"] == original["generation"]
    assert current["study_session_id"] != original["study_session_id"]
    assert current["revision"] > original["revision"]


@pytest.mark.parametrize("goal", ["\U0001f7e2" * 81, "line\nbreak", "null\x00", "\ttrim", "end\r",
                                  "extra\x85", "\u200b", "format\u202e", "\ud800"])
def test_rejects_invalid_goal_without_recording_it(rig, caplog, goal):
    rig.enable()
    notices = []
    rig.study.notice.connect(notices.append)
    assert not rig.study.start(goal)
    rig.settle()
    assert rig.host.calls == [] and notices
    assert goal not in notices[0] and goal not in caplog.text


@pytest.mark.parametrize(("goal", "expected"), [(None, None), ("", None), (" \u3000 ", None),
                                                (" \u3000" + "\U0001f7e2" * 80 + " ", "\U0001f7e2" * 80)])
def test_normalizes_optional_goal_by_unicode_code_point(rig, goal, expected):
    rig.enable()
    assert rig.study.start(goal)
    rig.settle()
    assert rig.host.calls[0][1]["goal"] == expected


@pytest.mark.parametrize("retire", ["manual", "generation", "offline", "revoke", "reconnect"])
def test_late_start_cannot_play_after_invalidation(rig, retire):
    rig.enable()
    rig.host.release_start.clear()
    assert rig.study.start(GOAL)
    rig.settle()
    old = rig.study.session.study_session_id
    if retire == "manual":
        rig.study.end()
    elif retire == "generation":
        rig.connect(2)
    elif retire == "offline":
        rig.disconnect()
    elif retire == "revoke":
        rig.withdraw()
    else:
        rig.backend.session.reconnect = lambda: None
        rig.backend.reconnect_session()
    assert rig.study.session is None
    rig.settle()
    assert not rig.host.cancelled_start
    assert [operation for operation, _ in rig.host.calls] == ["start", "end"]
    rig.connect(2)
    rig.host.release_start.set()
    rig.wait_for(lambda: len(rig.host.calls) == 3)
    assert rig.speech == []
    assert rig.study.state == "idle"
    assert [operation for operation, _ in rig.host.calls] == ["start", "end", "end"]
    assert rig.host.calls[1] == rig.host.calls[2]
    assert rig.host.calls[-1][-1]["reason"] == ("user_end" if retire == "manual" else "disconnect")
    assert rig.study.start()
    rig.settle()
    assert rig.study.session.study_session_id != old
    assert len(rig.speech) == 1


@pytest.mark.parametrize("out_of_order", [True, False])
def test_late_start_cleanup_preserves_same_lease_restart(rig, out_of_order):
    rig.enable()
    rig.host.activate_on_reply = out_of_order
    first_reply = rig.host.release_start
    first_reply.clear()
    assert rig.study.start()
    rig.wait_for(lambda: len(rig.host.calls) == 1)
    original = rig.study.session.payload()
    rig.study.end()
    rig.wait_for(lambda: len(rig.host.calls) == 2)
    assert rig.host.active_binding is None
    assert rig.speech == []
    if not out_of_order:
        rig.host.release_start = asyncio.Event()
        rig.host.release_start.set()
        assert rig.study.start()
        rig.wait_for(lambda: rig.study.state == "active")
    first_reply.set()
    rig.wait_for(lambda: sum(operation == "end" for operation, _ in rig.host.calls) == 2)
    ends = [payload for operation, payload in rig.host.calls if operation == "end"]
    assert ends == [{**original, "reason": "user_end"}] * 2
    if out_of_order:
        assert rig.host.active_binding is None and rig.speech == []
        assert rig.study.start()
        rig.wait_for(lambda: rig.study.state == "active")
    assert rig.host.active_binding == rig.study.session.payload()
    assert rig.study.session.binding == REF
    assert rig.study.session.study_session_id != original["study_session_id"]
    assert len(rig.speech) == 1


@pytest.mark.parametrize("silence", ["host", "permission", "voice", "volume", "chat"])
def test_quiet_start_displays_only_status(rig, silence):
    rig.enable()
    rig.host.release_start.clear()
    if silence == "host":
        rig.host.speak = False
    elif silence == "permission":
        rig.connect(speak=False)
    elif silence == "voice":
        rig.controller.prefs.set("voice_enabled", False)
    elif silence == "volume":
        rig.controller.prefs.set("volume", 0)
    assert rig.study.start()
    rig.settle()
    if silence == "chat":
        rig.controller._typing(True)
        rig.controller._typing(False)
    rig.host.release_start.set()
    rig.settle()
    assert rig.study.state == "active"
    assert rig.speech == [] and rig.controller.subtitles.states == []


@pytest.mark.parametrize("occupant", ["media", "game"])
def test_activity_yields_and_blocks_study(rig, monkeypatch, occupant):
    async def idle_game(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr(rig.backend.session, "game_state_session", rig.backend.session.bound_session)
    monkeypatch.setattr(StardewBridge, "_observe", idle_game)
    rig.enable()
    assert rig.study.start()
    rig.settle()
    generation, _ = rig.speech[0]
    rig.backend.audio.emit(generation, "first", 0, GREETING, b"", False)
    rig.controller.player.play_next()
    rig.backend.shared_media.can_present = lambda: False
    if occupant == "media":
        assert rig.backend.shared_media.start("local_player", "music")
    else:
        assert rig.backend.start_stardew()
    rig.settle()
    assert rig.study.state == "yielded"
    assert not rig.controller.player.active
    assert rig.controller.subtitles.states[-1] == ("interrupted", None)
    assert rig.host.calls[-1][-1]["reason"] == f"yield_{occupant}"
    rig.backend.audio.emit(generation, "late", 0, GREETING, b"", False)
    assert not rig.controller.player.active
    notices = []
    rig.study.notice.connect(notices.append)
    assert not rig.study.start()
    assert notices == [{"media": "请先结束当前的一起听/看会话，再开启一起学习。",
                        "game": "请先停止星露谷联机桥接，再开启一起学习。"}[occupant]]
    assert [operation for operation, _ in rig.host.calls] == ["start", "end"]


@pytest.mark.parametrize("status", ["ended", "yielded"])
def test_remote_status_retires_current_session(rig, monkeypatch, status):
    rig.enable()
    rig.host.speak = False
    monkeypatch.setattr(study_together, "STATUS_INTERVAL", 0.01)
    assert rig.study.start()
    rig.settle()
    rig.host.status = status
    rig.settle(0.03)
    assert rig.study.session is None
    assert rig.study.state == ("idle" if status == "ended" else "yielded")
    operations = [operation for operation, _ in rig.host.calls]
    assert operations[0] == "start" and set(operations[1:]) == {"status"}
    rig.settle(0.02)
    assert len(rig.host.calls) == len(operations)


def test_queued_audio_checks_binding_again_before_player(rig):
    rig.enable()
    assert rig.study.start()
    rig.settle()
    generation, _ = rig.speech[0]
    rig.backend.session.session = {**REF, "generation": 2}
    rig.backend.audio.emit(generation, "stale", 0, GREETING, b"", False)
    assert not rig.controller.player.active
    assert rig.controller.subtitles.states == [("interrupted", None)]


def test_revocation_after_a_grant_ends_an_initially_silent_study(rig):
    rig.enable()
    rig.connect(speak=False)
    assert rig.study.start()
    rig.settle()
    rig.connect()
    rig.withdraw()
    rig.settle()
    assert rig.study.session is None and rig.speech == []
    assert rig.host.calls[-1][-1]["reason"] == "disconnect"


@pytest.mark.parametrize("reason", ["manual", "media", "offline", "generation", "revoke"])
def test_finished_study_greeting_subtitle_clears_without_waiting(rig, subtitle_server, reason):
    rig.enable()
    assert rig.study.start()
    rig.settle()
    generation, _ = rig.speech[0]
    player = rig.controller.player
    rig.backend.audio.emit(generation, "first", 0, GREETING, b"", False)
    player.play_next()
    player.finish()
    held = subtitle_server.snapshot()
    assert (held["state"], held["text"], held["hold_ms"]) == ("idle", GREETING, 1800)
    if reason == "manual":
        rig.controller.panel.study_end.click()
    elif reason == "media":
        assert rig.backend.shared_media.start("local_player", "music")
    elif reason == "offline":
        rig.disconnect()
    elif reason == "generation":
        rig.connect(2)
    else:
        rig.withdraw()
    cleared = subtitle_server.snapshot()
    assert (cleared["state"], cleared["text"], cleared["progress"]) == ("interrupted", "", 0.0)


def test_ending_study_preserves_held_chat_subtitle(rig, subtitle_server):
    rig.enable()
    assert rig.study.start()
    rig.settle()
    generation, _ = rig.speech[0]
    player = rig.controller.player
    rig.backend.audio.emit(generation, "first", 0, GREETING, b"", False)
    player.play_next()
    player.finish()
    reply = "这是一条聊天回复。"
    rig.controller.send("测试消息")
    rig.backend.chat_done.emit(rig.controller.active_turn, reply)
    rig.backend.audio.emit(rig.backend.generation, "reply", 0, reply, b"", False)
    player.play_next()
    player.finish()
    held = subtitle_server.snapshot()
    assert (held["state"], held["text"]) == ("idle", reply)
    rig.study.end()
    assert subtitle_server.snapshot() == held


@pytest.mark.parametrize("pending", ["end", "start", "compensation"])
def test_shutdown_bounds_cleanup_with_unresponsive_endpoint(rig, pending):
    rig.enable()
    if pending != "end":
        rig.host.release_start.clear()
    assert rig.study.start(GOAL)
    rig.wait_for(lambda: len(rig.host.calls) == 1)
    if pending == "compensation":
        rig.study.end()
        rig.wait_for(lambda: len(rig.host.calls) == 2)
        rig.host.release_start.set()
        rig.host.release_end.clear()
        rig.wait_for(lambda: len(rig.host.calls) == 3)
    elif pending == "end":
        rig.wait_for(lambda: rig.study.state == "active")
        rig.host.release_end.clear()
    started = monotonic()
    rig.backend.close(0)
    assert monotonic() - started < 2
    assert rig.study.session is None and rig.backend.loop.is_closed()
    if pending == "start":
        assert rig.host.cancelled_start
    else:
        assert rig.host.cancelled_end
    assert rig.host.calls[-1][-1]["reason"] == ("user_end" if pending == "compensation" else "shutdown")


def test_study_transport_uses_bearer_and_direct_json(rig, monkeypatch):
    requests = []

    class Opener:
        def open(self, request, *, timeout):
            requests.append((request, timeout))
            return io.BytesIO(b'{"ok": true, "status": "ended"}')

    monkeypatch.setattr(client, "build_opener", lambda *args: Opener())
    payload = {"device_id": "device", "session_id": "session", "generation": 1,
               "study_session_id": "0" * 32, "revision": 2, "reason": "user_end"}
    request_for_lease = rig.backend._study_request()
    rig.backend.set_base("http://127.0.0.1:2")
    result = rig.backend.loop.run_until_complete(request_for_lease("end", payload))
    assert result == {"ok": True, "status": "ended"}
    request, timeout = requests[0]
    assert request.full_url == "http://127.0.0.1/desktop/study/end" and request.get_method() == "POST"
    assert request.get_header("Authorization") == "Bearer synthetic"
    assert request.get_header("Content-type") == "application/json"
    assert json.loads(request.data) == payload and timeout == study_together.END_TIMEOUT


@pytest.mark.parametrize(("status", "error", "notice"), [
    (403, "study_disabled", "服务端暂未启用一起学习功能。"),
    (409, "busy_other_activity", "当前正在进行其他活动，结束后即可开启一起学习。"),
    (409, "stale_session", "本次学习会话已失效，请重新开启。"),
])
def test_structured_study_rejection_keeps_device_connected(rig, monkeypatch, status, error, notice):
    requests, notices, connections = [], [], []

    class Opener:
        def open(self, request, *, timeout):
            requests.append(request.full_url)
            body = io.BytesIO(json.dumps({"ok": False, "error": error}).encode())
            raise HTTPError(request.full_url, status, "Rejected", None, body)

    monkeypatch.setattr(client, "build_opener", lambda *args: Opener())
    monkeypatch.setattr(rig.study, "_new_request", rig.backend._study_request)
    rig.study.notice.connect(notices.append)
    rig.backend.connection.connect(connections.append)
    rig.enable()
    binding = rig.backend.session.bound_session()
    assert rig.study.start()
    rig.wait_for(lambda: bool(notices))
    assert requests == ["http://127.0.0.1/desktop/study/start"]
    assert notices == [notice]
    assert rig.study.state == "idle" and rig.study.session is None
    assert rig.backend.session.bound_session() == binding
    assert rig.backend.session.granted_session("speak") == binding
    assert connections == []
