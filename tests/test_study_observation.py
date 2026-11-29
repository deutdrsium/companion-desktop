"""Offline coverage for opt-in study window summaries and nudges."""

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Event, Thread
from time import monotonic
from types import SimpleNamespace

import pytest

from companion_desktop.client.study_observation import summarize_window
from companion_desktop.games.stardew.adapter import StardewBridge
from companion_desktop.ui.settings import PAGES, Prefs
from test_study_together import REF, rig, subtitle_server


NUDGE = "请适时休息。"


@pytest.fixture
def observation(rig, monkeypatch):
    state = SimpleNamespace(now=0, locked=False, running=True, idle=True, window=("Code.exe", "Example project"),
                            reads=0, requests=[], cancelled=0, late=False, mismatch=None)
    state.release = asyncio.Event()
    state.release.set()
    observe = rig.backend.study_observation

    def sample():
        state.reads += 1
        return state.window

    async def request(operation, payload, *, before_send=None):
        if operation != "observe":
            return await rig.host(operation, payload, before_send=before_send)
        assert before_send(True)
        state.requests.append(payload)
        try:
            await state.release.wait()
        except asyncio.CancelledError:
            state.cancelled += 1
            assert not before_send(True)
            if not state.late:
                raise
        result = {"ok": True, "study_id": payload["study_id"], "nudge_id": payload["nudge_id"], "action": "nudge",
                  "reason": "eligible", "next_eligible_in_seconds": 900,
                  "nudge": {"nudge_id": payload["nudge_id"], "text": NUDGE, "segments": []}}
        if state.mismatch:
            result[state.mismatch] = "stale"
        return result

    monkeypatch.setattr(rig.study, "clock", lambda: state.now)
    monkeypatch.setattr(rig.study, "_new_request", lambda: request)
    monkeypatch.setattr(observe, "_sample", sample)
    monkeypatch.setattr(observe, "_locked", lambda: state.locked)
    monkeypatch.setattr(observe, "_running", lambda: state.running)
    monkeypatch.setattr(observe, "_idle", lambda: state.idle)
    rig.host.speak = False

    def tick(now):
        state.now = now
        observe.tick()
        rig.settle()

    def start():
        rig.enable()
        rig.controller.prefs.set("study_observation_enabled", True)
        assert rig.study.start()
        rig.settle()
        assert rig.study.state == "active"

    state.tick, state.start = tick, start
    return state


def test_observation_is_off_at_start_and_independent_of_screen_capture(rig, observation, monkeypatch):
    controller = rig.controller
    monkeypatch.setattr(rig.backend, "screen", lambda *args: pytest.fail("study requested screenshot capture"))
    controller.open_settings(PAGES.index("一起听看"))
    settings = controller.settings
    toggle = settings.study_observation_toggle
    assert not toggle.isEnabled() and not toggle.isChecked()
    assert settings.study_observation_note.text() == "请先开启一起学习后再启用此项。"
    assert toggle.accessibleName() == "学习观察与轻提醒"
    assert Prefs.DEFAULTS["study_observation_enabled"] is False
    rig.enable()
    assert toggle.isEnabled()
    assert rig.study.start()
    rig.settle()
    observation.tick(2000)
    assert not observation.requests and not observation.reads
    toggle.click()
    assert controller.panel.toast.text == "已开启学习观察（每 15 分钟至多提醒一次）"
    assert not controller.prefs.store.contains("study_observation_enabled")
    assert not controller.periodic and not controller.state.autonomous
    assert not settings.obs_periodic.isChecked() and not settings.obs_autonomous.isChecked()
    observation.tick(2899)
    assert observation.reads and not observation.requests
    toggle.click()
    assert controller.panel.toast.text == "已关闭学习观察"
    observation.tick(5000)
    assert not observation.requests
    controller.prefs.set("study_together_enabled", False)
    assert not toggle.isEnabled() and not toggle.isChecked()


@pytest.mark.parametrize(("app", "title"), [
    ("1Password.exe", "Test vault"), ("Bitwarden.exe", "Vault test"), ("KeePassXC.exe", "Example vault"),
    ("Editor.exe", "Example Online Banking"), ("Editor.exe", "支付确认"), ("PayPal.exe", "Example payment"),
    ("WeChatAppEx.exe", "Example chat"), ("QQNT.exe", "Example chat"), ("TelegramDesktop.exe", "Example chat"),
    ("DiscordPTB.exe", "Example chat"), ("Slack.exe", "Example chat"), ("Documents.exe", "Private Browsing"),
    ("Documents.exe", "无痕模式"), ("chrome.exe", "A title with no private-mode marker"),
    ("firefox.exe", "A title with no private-mode marker"), ("Ｂｉｔｗａｒｄｅｎ.exe", "Test vault"),
    ("Editor.exe", "ＡＬＩＰＡＹ\x00 example"), ("Editor.exe", "We\u200bChat example"),
])
def test_sensitive_window_never_leaves_app_or_title(app, title):
    assert summarize_window(app, title) == {"app_name": "", "window_title": "", "category": "redacted",
                                            "redacted": True}


def test_summary_filters_secrets_before_truncating():
    result = summarize_window("Code.exe", "Project\x00 https://example.test/hidden //example.test/relative "
                             "example.test/path test@example.test １２３４ ５６７８ ９０１２ "
                             "token=short-secret bearer alphaBeta123 ghp_synthetic 127.0.0.1:8000/hidden "
                             "abcdefghijklmnopqrst12345 " + "复" * 200)
    assert result["app_name"] == "Code" and result["category"] == "coding"
    assert not result["redacted"] and len(result["window_title"]) == 120
    assert not any(text in result["window_title"] for text in (
        "\x00", "test", "relative", "hidden", "1234", "9012", "short-secret", "alphaBeta", "ghp_",
        "127.", "abcdefghijklmnop"))
    assert len(summarize_window("复" * 100, "Example")["app_name"]) == 64


def test_warmup_cooldown_and_cloud_envelope(rig, observation):
    rig.controller.prefs.set("voice_enabled", False)
    observation.start()
    for now in (5, 10, 895, 899):
        observation.tick(now)
    assert not observation.requests
    observation.tick(900)
    payload, = observation.requests
    assert payload == {
        "session": REF, "study_id": rig.study.session.study_session_id, "revision": rig.study.session.revision,
        "nudge_id": payload["nudge_id"], "request_nudge": True,
        "observation": {"app_name": "Code", "window_title": "Example project", "category": "coding",
                        "focus_seconds": 20, "redacted": False},
    }
    observation.tick(1795)
    observation.tick(1799)
    assert observation.requests == [payload]
    observation.tick(1800)
    assert len(observation.requests) == 2
    assert observation.requests[-1]["nudge_id"] != payload["nudge_id"]


def test_redacted_request_cannot_present_a_nudge(rig, observation):
    observation.window = ("Telegram.exe", "Private title")
    observation.start()
    observation.tick(900)
    payload, = observation.requests
    assert not payload["request_nudge"]
    assert payload["observation"] == {"app_name": "", "window_title": "", "category": "redacted",
                                      "focus_seconds": 0, "redacted": True}
    assert not rig.speech
    assert rig.controller.panel.study_nudge.isHidden()


@pytest.mark.parametrize("block", ["lock", "vts", "desktop_input", "typing", "thinking", "dialogue", "speaking",
                                  "off", "end", "media", "game", "disconnect", "revoke"])
@pytest.mark.parametrize("phase", ["pending", "playing"])
def test_interrupt_cancels_request_or_playing_nudge(rig, observation, monkeypatch, block, phase):
    controller = rig.controller
    observe = rig.backend.study_observation
    observation.start()
    if phase == "pending":
        observation.release.clear()
        observation.late = True
    observation.tick(900)
    assert len(observation.requests) == 1
    if phase == "playing":
        generation, lines = rig.speech[0]
        assert lines == [NUDGE]
        rig.backend.audio.emit(generation, "nudge", 0, NUDGE, b"", False)
        controller.player.play_next()
        assert controller.subtitles.states[-1] == ("speaking", NUDGE)
    if block == "lock":
        observation.locked = True
        observe.tick()
        assert controller.panel.toast.text == "系统已锁屏，学习观察已自动暂停"
    elif block == "vts":
        observation.running = False
        observe.tick()
    elif block == "desktop_input":
        observation.idle = False
        observe.tick()
    elif block == "typing":
        controller._typing(True)
    elif block == "thinking":
        controller.state.turn_sent("other")
    elif block == "dialogue":
        controller.send("Test message")
    elif block == "speaking":
        if phase == "playing":
            controller.stop()
        controller.state.segment_started(0, 1, "Other speech")
    elif block == "off":
        controller.prefs.set("study_observation_enabled", False)
    elif block == "end":
        rig.study.end()
    elif block == "media":
        rig.backend.shared_media.can_present = lambda: False
        assert rig.backend.shared_media.start("local_player", "music")
    elif block == "game":
        async def idle_game(*args):
            await asyncio.Event().wait()

        monkeypatch.setattr(rig.backend.session, "game_state_session", rig.backend.session.bound_session)
        monkeypatch.setattr(StardewBridge, "_observe", idle_game)
        assert rig.backend.start_stardew()
    elif block == "disconnect":
        rig.disconnect()
    elif block == "revoke":
        rig.withdraw()
    assert observe._task is None
    assert controller.panel.study_nudge.isHidden() and controller.panel.study_nudge.text() == ""
    if phase == "playing":
        assert not controller.player.active
        assert ("interrupted", None) in controller.subtitles.states
        rig.backend.audio.emit(generation, "late", 0, NUDGE, b"", False)
        assert not controller.player.active
    rig.settle()
    if phase == "pending":
        assert observation.cancelled == 1
        assert not rig.speech


@pytest.mark.parametrize("mismatch", ["study_id", "nudge_id"])
def test_unmatched_response_cannot_present(rig, observation, mismatch):
    observation.mismatch = mismatch
    observation.start()
    observation.tick(900)
    assert not rig.speech and rig.controller.panel.study_nudge.isHidden()


def test_voice_disabled_presents_only_temporary_text(rig, observation):
    controller = rig.controller
    controller.prefs.set("voice_enabled", False)
    observation.start()
    observation.tick(900)
    label = controller.panel.study_nudge
    assert not label.isHidden() and label.text() == f"学习提醒 · {NUDGE}"
    assert not rig.speech and not controller.subtitles.states
    rig.study.end()
    assert label.isHidden() and not label.text()


def test_busy_at_first_eligible_tick_defers_request_until_idle(rig, observation):
    observation.start()
    rig.controller._typing(True)
    observation.tick(900)
    assert not observation.requests
    rig.controller._typing(False)
    observation.tick(905)
    assert len(observation.requests) == 1


def test_switch_off_cancels_queued_voice_before_audio_arrives(rig, observation):
    controller = rig.controller
    observation.start()
    observation.tick(900)
    generation, _ = rig.speech[0]
    controller.prefs.set("study_observation_enabled", False)
    rig.backend.audio.emit(generation, "late", 0, NUDGE, b"", False)
    assert not controller.player.active
    assert controller.panel.study_nudge.isHidden()
    assert controller.subtitles.states == [("interrupted", None)]
    assert rig.study.state == "active"


def test_lock_stops_sampling_and_clears_held_nudge_subtitle(rig, observation, subtitle_server):
    observation.start()
    observation.tick(900)
    generation, _ = rig.speech[0]
    rig.backend.audio.emit(generation, "nudge", 0, NUDGE, b"", False)
    rig.controller.player.play_next()
    rig.controller.player.finish()
    assert subtitle_server.snapshot()["text"] == NUDGE
    observation.locked = True
    reads = observation.reads
    observation.tick(1800)
    assert observation.reads == reads and len(observation.requests) == 1
    assert subtitle_server.snapshot()["text"] == ""
    assert rig.study.state == "active"


def test_pending_observation_shutdown_is_bounded(rig, observation):
    observation.release.clear()
    observation.start()
    observation.tick(900)
    rig.host.release_end.clear()
    started = monotonic()
    rig.backend.close(0)
    assert monotonic() - started < 2
    assert observation.cancelled == 1 and rig.backend.loop.is_closed()


def test_observe_transport_aborts_in_progress_http_request(rig, qapp):
    received, disconnected = Event(), Event()
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            data = self.rfile.read(int(self.headers["Content-Length"]))
            requests.append((self.path, self.headers["Authorization"], json.loads(data)))
            received.set()
            self.connection.settimeout(3)
            try:
                if not self.connection.recv(1):
                    disconnected.set()
            except ConnectionResetError:
                disconnected.set()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            rig.backend.set_base(f"http://127.0.0.1:{server.server_port}")
            request = rig.backend._study_request()
            data = {"request_nudge": True}
            task = rig.backend.loop.create_task(request("observe", data, before_send=lambda _: True))

            def arrived():
                qapp.processEvents()
                return received.is_set()

            rig.wait_for(arrived)
            assert requests == [("/desktop/study/observe", "Bearer synthetic", data)]
            task.cancel()
            rig.settle()
            assert task.cancelled()
            assert disconnected.wait(1)
        finally:
            server.shutdown()
            worker.join()
