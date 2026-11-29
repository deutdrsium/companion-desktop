"""Offline coverage for opt-in study window summaries and nudges."""

import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Event, Thread
from time import monotonic
from types import SimpleNamespace

import pytest

from companion_desktop.client.device_backend import STUDY_OBSERVE_RESPONSE_LIMIT
from companion_desktop.client.study_observation import summarize_window
from companion_desktop.contracts.wire import ProtocolError
from companion_desktop.games.stardew.adapter import StardewBridge
from companion_desktop.ui.settings import PAGES, Prefs
from test_study_together import REF, rig, subtitle_server


NUDGE = "请适时休息。"


@pytest.fixture
def observation(rig, monkeypatch):
    state = SimpleNamespace(now=0, locked=False, running=True, idle=True, window=("Code.exe", "Example project"),
                            reads=0, requests=[], cancelled=0, late=False, mismatch=None, clears_cancelled=0,
                            transform=lambda result: result)
    state.release = asyncio.Event()
    state.release.set()
    state.release_clear = asyncio.Event()
    state.release_clear.set()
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
            if payload["request_nudge"]:
                await state.release.wait()
            else:
                await state.release_clear.wait()
        except asyncio.CancelledError:
            assert not before_send(True)
            if not payload["request_nudge"]:
                state.clears_cancelled += 1
                raise
            state.cancelled += 1
            if not state.late:
                raise
        identifier = payload["nudge_id"]
        segment = {"turn_id": identifier, "utterance_id": identifier, "segment_id": "0",
                   "text": NUDGE, "audio_id": None, "cues": []}
        result = {"ok": True, "study_id": payload["study_id"], "nudge_id": identifier, "action": "nudge",
                  "reason": "eligible", "next_eligible_in_seconds": 900,
                  "nudge": {"nudge_id": identifier, "text": NUDGE, "segments": [segment]}}
        if state.mismatch:
            result[state.mismatch] = "stale"
        return state.transform(result)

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
    ("Zalo.exe", "Example chat"), ("iCloudPasswords.exe", "Example vault"),
    ("KakaoTalk.exe", "Example chat"), ("Signal.exe", "Example chat"), ("WhatsApp.exe", "Example chat"),
    ("Line.exe", "Example chat"), ("Messenger.exe", "Example chat"), ("Feishu.exe", "Example chat"),
    ("DingTalk.exe", "Example chat"), ("Teams.exe", "Example chat"), ("ProtonPass.exe", "Example vault"),
    ("Enpass.exe", "Example vault"), ("Dashlane.exe", "Example vault"), ("RoboForm.exe", "Example vault"),
    ("NordPass.exe", "Example vault"), ("LastPass.exe", "Example vault"), ("KeePass.exe", "Example vault"),
    ("Editor.exe", "銀行帳戶餘額"), ("Editor.exe", "帳戶"), ("Editor.exe", "餘額"),
    ("Editor.exe", "密碼"), ("Editor.exe", "驗證碼"), ("Editor.exe", "密码"),
    ("Editor.exe", "轉帳"), ("Editor.exe", "錢包"), ("Editor.exe", "網銀"), ("Editor.exe", "OTP"),
    ("Editor.exe", "转账"), ("Editor.exe", "钱包"), ("Editor.exe", "网银"),
    ("Editor.exe", "账户"), ("Editor.exe", "余额"), ("Editor.exe", "验证码"),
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


@pytest.mark.parametrize("secret", [
    "2001:0db8:abcd:0012:0000:0000:0000:00ff", "2001:db8::f", "::1", "::", "2001:db8::",
    "::ffff:192.0.2.1", "fe80::1%ethernet", "[2001:db8::12]:8080/path", "//[2001:db8::12]:8080/path",
    'token="foo bar"', "secret='a b'", 'Bearer "some phrase"', "Bearer 'some phrase'",
    "Bearer abc.def.ghi", 'Authorization: Bearer "two words"', "auth=short", "token=aa=bb",
    'passwd="two words"', "password=two-words", 'apikey="two words"', "api_key='two words'",
    'session_id="two words"', 'cookie="first=value; second=other"',
    "Cookie: first=one; second=two", 'Cookie: session="foo bar"; theme=other',
    '"session":"two words"', 'refresh_token="two words"', r'token="escaped \" phrase"',
    "secret=“two words”", 'https://example.test/?token="foo bar"',
    "token=「demo token」", "token=『demo token』", "Bearer ‘demo token’",
    "api_key=《demo token》", "secret=«demo token»", "token=‹demo token›", "auth=【demo token】",
    "ｔｏｋｅｎ＝＂demo token＂", "token＝＇demo token＇", "token＝＜demo token＞",
    "token=〈demo token〉", "「token」=『demo token』",
    "token=「incomplete demo token｜End", "Cookie: first=【demo token】; second=«two words»",
])
def test_summary_masks_entire_sensitive_value(secret):
    result = summarize_window("Code.exe", f"Start {secret} | End")
    assert not result["redacted"]
    expected = "Start …" if "incomplete" in secret else "Start … | End"
    assert result["window_title"] == expected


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
        "nudge_id": payload["nudge_id"], "observation_seq": 1, "request_nudge": True,
        "observation": {"app_name": "Code", "window_title": "Example project", "category": "coding",
                        "focus_seconds": 20, "redacted": False},
    }
    observation.tick(1795)
    observation.tick(1799)
    assert observation.requests == [payload]
    observation.tick(1800)
    assert len(observation.requests) == 2
    assert observation.requests[-1]["nudge_id"] != payload["nudge_id"]
    assert observation.requests[-1]["observation_seq"] == 2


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


@pytest.mark.parametrize("block", ["lock", "vts", "sensitive", "desktop_input", "typing", "thinking", "dialogue", "speaking",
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
    elif block == "sensitive":
        observation.window = ("Zalo.exe", "Example chat")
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


def test_response_rechecks_foreground_even_before_the_guard_tick(rig, observation):
    observation.start()
    observation.release.clear()
    observation.tick(900)
    observation.window = ("iCloudPasswords.exe", "Example vault")
    observation.release.set()
    rig.settle()
    assert len(observation.requests) == 1
    assert not rig.speech and rig.controller.panel.study_nudge.isHidden()


@pytest.mark.parametrize("guard", ["vts", "sensitive"])
def test_pcm_checks_vts_and_foreground_before_next_poll(rig, observation, monkeypatch, guard):
    observation.start()
    observation.tick(900)
    generation, _ = rig.speech[0]
    if guard == "vts":
        observation.running = False
    else:
        observation.window = ("Editor.exe", "銀行帳戶餘額")
    queued = []
    monkeypatch.setattr(rig.controller.player, "enqueue_pcm", queued.append, raising=False)
    rig.backend.pcm.emit(generation, object())
    assert not queued
    assert rig.controller.panel.study_nudge.isHidden()
    assert rig.controller.subtitles.states == [("interrupted", None)]


@pytest.mark.parametrize("segments", [None, [], "invalid", [{}], [{"segment_id": "0"}],
                                       {"text": " "}, {"segment_id": None}, {"cues": [{"text_offset": 0}]},
                                       {"utterance_id": "different"}, {"audio_id": 3}])
def test_malformed_nudge_segments_are_rejected(rig, observation, segments):
    def transform(result):
        nudge = result["nudge"]
        if isinstance(segments, dict):
            nudge["segments"][0].update(segments)
        else:
            nudge["segments"] = segments
        return result

    observation.transform = transform
    observation.start()
    observation.tick(900)
    assert not rig.speech and rig.controller.panel.study_nudge.isHidden()


@pytest.mark.parametrize(("reason", "wait", "next_tick"), [
    ("warmup", 1200, 2100), ("cooldown", 1350, 2250), ("cooldown", 1, 1800),
    ("cooldown", 0, 1800), ("cooldown", True, 1800), ("cooldown", "1800", 1800),
])
def test_cloud_backoff_never_shortens_local_cooldown(rig, observation, reason, wait, next_tick):
    observation.transform = lambda result: {**result, "action": "silent", "nudge": None,
                                             "reason": reason, "next_eligible_in_seconds": wait}
    observation.start()
    observation.tick(900)
    observation.tick(next_tick - 5)
    assert len(observation.requests) == 1
    observation.tick(next_tick)
    assert len(observation.requests) == 2
    assert not rig.speech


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


def test_dismissed_text_resumes_normal_sampling_cadence(rig, observation):
    controller = rig.controller
    controller.prefs.set("voice_enabled", False)
    observation.start()
    observation.tick(900)
    controller.panel.clear_study_nudge()
    reads = observation.reads
    observation.tick(901)
    assert observation.reads == reads
    observation.tick(905)
    assert observation.reads == reads + 1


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
    observe = rig.backend.study_observation
    assert observe.focus_seconds > 0
    controller.prefs.set("study_observation_enabled", False)
    rig.backend.audio.emit(generation, "late", 0, NUDGE, b"", False)
    assert not controller.player.active
    assert controller.panel.study_nudge.isHidden()
    assert controller.subtitles.states == [("interrupted", None)]
    assert rig.study.state == "active"
    assert observe.focus_seconds == 0 and observe._sampled_at is None and not observe.timer.isActive()


def test_switch_off_attempts_single_clear_during_pending_observation(rig, observation):
    observation.start()
    observation.release.clear()
    observation.late = True
    observation.tick(900)
    observation.idle = False
    observation.locked = True
    observation.running = False
    reads = observation.reads
    rig.controller.prefs.set("study_observation_enabled", False)
    rig.controller.prefs.set("study_observation_enabled", False)
    assert rig.study.state == "active"
    observe = rig.backend.study_observation
    assert not observe.timer.isActive() and observe._task is None and observe.focus_seconds == 0
    rig.settle()
    original, cleared = observation.requests
    assert observation.cancelled == 1
    assert cleared == {
        "session": original["session"], "study_id": original["study_id"], "revision": original["revision"],
        "nudge_id": cleared["nudge_id"], "observation_seq": original["observation_seq"] + 1, "request_nudge": False,
        "observation": {"app_name": "", "window_title": "", "category": "redacted",
                        "focus_seconds": 0, "redacted": True},
    }
    assert original["nudge_id"] != cleared["nudge_id"]
    assert observation.reads == reads and not rig.speech


def test_observation_sequence_survives_switch_toggle_and_resets_for_new_session(rig, observation):
    prefs = rig.controller.prefs
    observation.start()
    observation.tick(900)
    prefs.set("study_observation_enabled", False)
    rig.settle()
    prefs.set("study_observation_enabled", True)
    observation.tick(1800)
    rig.study.end()
    rig.settle()
    assert rig.study.start()
    rig.settle()
    observation.tick(2700)

    first, cleared, resumed, restarted = observation.requests
    assert [payload["observation_seq"] for payload in observation.requests] == [1, 2, 3, 1]
    assert first["study_id"] == cleared["study_id"] == resumed["study_id"] != restarted["study_id"]
    assert cleared["observation"]["redacted"] and not cleared["request_nudge"]


def test_switch_off_does_not_clear_after_authorization_is_lost(rig, observation):
    observation.start()
    observation.tick(900)
    rig.withdraw()
    rig.controller.prefs.set("study_observation_enabled", False)
    rig.settle()
    assert len(observation.requests) == 1


def test_shutdown_cancels_pending_clear_without_waiting(rig, observation):
    observation.start()
    observation.tick(900)
    observation.release_clear.clear()
    rig.controller.prefs.set("study_observation_enabled", False)
    rig.settle()
    assert len(observation.requests) == 2
    started = monotonic()
    rig.backend.close(0)
    assert monotonic() - started < 2
    assert observation.clears_cancelled == 1 and rig.backend.loop.is_closed()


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


@contextmanager
def local_server(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            worker.join()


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

    with local_server(Handler) as url:
        rig.backend.set_base(url)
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


@pytest.fixture
def observe_http(rig, qapp):
    @contextmanager
    def serve(build_response):
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                status, body, declare_size = build_response(payload)
                self.send_response(status)
                if declare_size:
                    self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                    pass

        with local_server(Handler) as url:
            rig.backend.set_base(url)
            yield rig.backend._study_request()

    def wait_for(condition):
        def process():
            qapp.processEvents()
            return condition()

        rig.wait_for(process)

    return serve, wait_for


@pytest.mark.parametrize(("size", "declared"), [(32768, True), (32769, True), (2**20, True), (2**20, False)])
def test_observe_transport_enforces_response_size(rig, observe_http, size, declared):
    serve, wait_for = observe_http
    json_body = b'{"ok":true}'
    with serve(lambda _: (200, json_body.ljust(size), declared)) as request:
        task = rig.backend.loop.create_task(request("observe", {}, before_send=lambda _: True))
        wait_for(task.done)
        if size <= STUDY_OBSERVE_RESPONSE_LIMIT:
            assert task.result() == {"ok": True}
        else:
            with pytest.raises(ProtocolError, match="^response_too_large$"):
                task.result()


@pytest.mark.parametrize("scenario", ["stale", "disabled", "legacy", "astrbot", "astrbot_en"])
def test_observe_server_stop_signals_erase_state_and_stop_sampling(rig, observation, observe_http, monkeypatch, scenario):
    serve, wait_for = observe_http
    calls = []

    def response(payload):
        calls.append(payload)
        if scenario == "stale":
            return 409, b'{"ok":false,"error":"stale_session"}', True
        if scenario == "legacy":
            return 200, b'{"status":"error","message":"Unsupported operation"}', True
        if scenario == "astrbot":
            return 200, '{"status":"error","message":"未找到该路由"}'.encode(), True
        if scenario == "astrbot_en":
            return 200, b'{"status":"error","message":"Plugin route not found","data":{}}', True
        result = {"ok": True, "action": "silent", "reason": "disabled", "study_id": payload["study_id"],
                  "nudge_id": payload["nudge_id"], "next_eligible_in_seconds": None, "nudge": None}
        return 200, json.dumps(result).encode(), True

    with serve(response) as request:
        def either(operation, payload, **kwargs):
            transport = request if operation == "observe" else rig.host
            return transport(operation, payload, **kwargs)

        monkeypatch.setattr(rig.study, "_new_request", lambda: either)
        observation.start()
        observation.tick(900)
        observe = rig.backend.study_observation
        wait_for(lambda: not observe.timer.isActive())
        assert observe.focus_seconds == 0 and observe._sampled_at is None
        assert rig.study.state == "active" and not rig.speech
        reads = observation.reads
        rig.controller.prefs.set("study_observation_enabled", False)
        rig.controller.prefs.set("study_observation_enabled", True)
        observation.tick(5000)
        assert len(calls) == 1 and observation.reads == reads
        rig.study.end()
        rig.settle()
        assert rig.study.start()
        rig.settle()
        assert observe.timer.isActive()
        observation.tick(5900)
        wait_for(lambda: not observe.timer.isActive())
        assert len(calls) == 2 and calls[0]["study_id"] != calls[1]["study_id"]


def test_observe_http_masks_chinese_quoted_token_and_clears_remote_summary(rig, observation, observe_http, monkeypatch):
    serve, wait_for = observe_http
    calls = []
    cloud = {"summary": None}

    def response(payload):
        calls.append(payload)
        summary = payload["observation"]
        cloud["summary"] = None if summary["redacted"] else summary["window_title"]
        result = {"ok": True, "action": "silent", "reason": "busy" if cloud["summary"] else "redacted",
                  "study_id": payload["study_id"], "nudge_id": payload["nudge_id"],
                  "next_eligible_in_seconds": None, "nudge": None}
        return 200, json.dumps(result).encode(), True

    with serve(response) as request:
        def either(operation, payload, **kwargs):
            transport = request if operation == "observe" else rig.host
            return transport(operation, payload, **kwargs)

        monkeypatch.setattr(rig.study, "_new_request", lambda: either)
        observation.window = ("Code.exe", "Example token=「demo token」 | End")
        observation.start()
        observation.tick(900)
        observe = rig.backend.study_observation
        wait_for(lambda: observe._task is None)
        assert cloud["summary"] == "Example … | End"
        rig.controller.prefs.set("study_observation_enabled", False)
        wait_for(lambda: observe._clear_task is None)
        assert cloud["summary"] is None
        assert len(calls) == 2 and not calls[-1]["request_nudge"]
        assert rig.study.state == "active"
