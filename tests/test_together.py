"""Listen / watch together UI, driven by a synthetic shared_media (offscreen, no audio, no network)."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from PyQt5.QtCore import QCoreApplication, QEvent
from PyQt5.QtWidgets import QWidget

from companion_desktop.ui.chat_view import ReactionBubble
from companion_desktop.ui.paint import Character, Toggle
from companion_desktop.ui.panel import Panel
from companion_desktop.ui.session_state import SessionState
from companion_desktop.ui.settings import GLANCE_LABEL, GLANCE_PRIVACY, PAGES, SettingsWindow, together_privacy
from companion_desktop.ui.together import Together, app_name, progress_text
from companion_desktop.ui.tray import Tray
from fakes import FakeMedia


class FakeVideo(QWidget):
    made = []

    def __init__(self, title):
        super().__init__()
        self.title, self.video, self.on_close = title, QWidget(self), None
        FakeVideo.made.append(self)


def make(prefs, media=None, unavailable=None, presented=None, connected=True, permissions=None):
    state = SessionState()
    if connected:
        state.set_connection("connected")
    if permissions is not None:
        state.set_permissions(permissions)
    panel = Panel(Character("测试"), "测试面板", state)
    panel.resize(440, 760)
    picks = []
    t = Together(media, panel, prefs, state, "测试", unavailable, presented, video_window=FakeVideo,
                 pick=lambda _title, _filter, done: done(picks.pop(0) if picks else None))
    return t, panel, picks


def shown(w, root):
    return w.isVisibleTo(root)


def cleanup(panel):
    panel.close()
    panel.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def test_unavailable_backend_explains_why_in_picker(qapp, prefs):
    reason = "此功能当前不可用，请检查桌面会话连接状态。"
    t, panel, _ = make(prefs, None, reason)
    panel.show()
    panel.header.together.click()
    p = t.picker
    assert p.isVisible() and shown(p.blocked, p) and not shown(p.form, p)
    assert p.blocked_text.text() == reason
    assert not p.go.isEnabled()
    assert not t.begin({"kind": "music", "source": "local_player", "path": "a.mp3", "system_id": None})
    cleanup(panel)


def test_missing_speak_permission_and_offline_and_pref_off(qapp, prefs):
    media = FakeMedia()
    t, panel, _ = make(prefs, media, permissions={"avatar"})
    assert t.reason() == ("当前设备尚未获得对话授权，暂无法与测试一起听/看。"
                          "请在管理端授权后，前往“设置 → 连接”点击“重新连接”。")
    t.state.set_permissions({"speak"})
    assert t.reason() is None
    t.state.set_connection("offline", 1, 3000)
    assert t.reason() == "请等待服务器连接恢复后再开始。"
    t.state.set_connection("connected")
    prefs.set("together_enabled", False)
    assert "设置" in t.picker.blocked_text.text()
    assert t.reason(ignore_pref=True) is None
    cleanup(panel)


def test_controller_without_device_session_says_so(ctl):
    reason = "当前未启用新版桌面会话，暂不可使用一起听/看。"
    ctl.panel.show()
    ctl.panel.header.together.click()
    assert ctl.together.picker.blocked_text.text() == reason
    ctl.open_settings(PAGES.index("一起听看"))
    assert ctl.settings.together_note.text() == reason
    assert not ctl.settings.together_toggle.isEnabled()
    ctl.settings.close()


def test_local_music_flow(qapp, prefs):
    media = FakeMedia()
    t, panel, picks = make(prefs, media)
    panel.show()
    t.open()
    assert media.refreshed == 1 and t.picker.isVisible()
    assert not t.picker.go.isEnabled()          # no file chosen yet
    picks.extend(["C:/音乐/晚风.mp3", "C:/音乐/晚风.lrc"])
    t.picker.choose.click()
    t.picker.choose_text.click()
    assert t.picker.go.isEnabled() and t.picker.go.text() == "一起听"
    t.picker.go.click()
    assert media.loaded == ("C:/音乐/晚风.mp3", "C:/音乐/晚风.lrc")
    assert media.started == [("local_player", "music")]
    assert not t.picker.isVisible() and shown(t.card, panel)
    assert t.card.title.full == "正在准备…"
    assert media.local_player.player.calls == ["play"] and not FakeVideo.made
    media.current_line = "晚风吹过山岗"
    media.push()
    assert t.card.title.full == "晚风" and t.card.time.text() == "0:30 / 3:00"
    assert t.card.line.text() == "晚风吹过山岗" and shown(t.card.line, panel)
    assert t.card.bar.fraction == 30_000 / 180_000
    assert shown(t.card.play, panel) and t.card.play.toolTip() == "暂停"
    t.card.play.click()
    assert media.local_player.player.calls[-1] == "pause" and t.card.status.text() == "已暂停"
    t.card.halt.click()
    assert media.local_player.player.calls[-1] == "stop" and media.active
    assert panel.header.together.active
    t.card.close_button.click()
    assert not media.active and not shown(t.card, panel) and not panel.header.together.active
    assert prefs.get("together_source") == "local_player"
    panel.grab()
    cleanup(panel)


def test_bad_file_shows_inline_error(qapp, prefs):
    media = FakeMedia()
    t, panel, picks = make(prefs, media)
    panel.show()
    t.open()
    picks.append("C:/x.bad")
    t.picker.choose.click()
    t.picker.go.click()
    assert t.picker.isVisible() and not media.started
    assert t.picker.error.text() == "无法读取所选文件，请更换有效的本地音视频或字幕文件。"
    cleanup(panel)


def test_system_media_shows_state_only_and_unknown_progress(qapp, prefs):
    media = FakeMedia()
    prefs.set("together_source", "system_media")
    t, panel, _ = make(prefs, media)
    panel.show()
    t.open()
    p = t.picker
    assert shown(p.system, p) and not shown(p.local, p)
    assert [b.text() for b in p.choices] == ["Spotify"]
    assert p.go.isEnabled()                      # a single source is preselected
    p.go.click()
    assert media.selected == "s1" and media.started == [("system_media", "music")]
    media.push(position_ms=None, duration_ms=None, artist="某乐队")
    c = t.card
    assert c.time.text() == "进度未知" and c.bar.fraction is None
    assert not shown(c.play, panel) and not shown(c.halt, panel)
    assert c.status.text() == "正在播放 · 请在原播放器中控制播放" and c.source_label.text() == "Spotify"
    assert c.title.full == "晚风 — 某乐队"
    c.close_button.click()
    assert media.local_player.player.calls == []   # never touches another app's playback
    cleanup(panel)


def test_empty_system_list_message(qapp, prefs):
    media = FakeMedia()
    media.system = []
    prefs.set("together_source", "system_media")
    t, panel, _ = make(prefs, media)
    panel.show()
    t.open()
    assert shown(t.picker.empty, t.picker) and not t.picker.go.isEnabled()
    cleanup(panel)


def test_movie_is_minimal_and_reactions_are_small_bubbles(qapp, prefs):
    FakeVideo.made.clear()
    media = FakeMedia()
    current = {"id": None}
    t, panel, picks = make(prefs, media, presented=lambda rid: rid == current["id"])
    panel.show()
    t.open()
    t.picker.kind.buttons[1].click()
    picks.append("C:/片/夜航.mp4")
    t.picker.choose.click()
    assert t.picker.go.text() == "一起看" and t.picker.choose_text.text() == "附加字幕（可选）"
    t.picker.go.click()
    assert media.started == [("local_player", "movie")]
    assert len(FakeVideo.made) == 1 and media.local_player.player.output is FakeVideo.made[0].video
    assert t.card.collapsed and not shown(t.card.detail, panel) and shown(t.card.compact_title, panel)
    media.push(title="夜航", position_ms=65_000, duration_ms=5_400_000)
    assert t.card.compact_time.text() == "1:05 / 1:30:00"
    before = len(panel.chat.items)
    current["id"] = "r1"
    media.reaction.emit({"reaction_id": "r1", "text": "这里好安静。", "segments": []})
    bubble = panel.chat.items[-1]
    assert isinstance(bubble, ReactionBubble) and bubble.meta.text().startswith("一起看")
    assert bubble.body.width() < panel.chat.viewport().width() * 0.7
    media.reaction.emit({"reaction_id": "r2", "text": "没被播出的", "segments": []})
    assert len(panel.chat.items) == before + 1      # not presented by the controller -> not shown
    # nothing pops up over the video
    assert not t.picker.isVisible() and not panel.popover.isVisible()
    media.reaction_cancelled.emit("r1")
    assert bubble not in panel.chat.items and len(panel.chat.items) == before
    t.card.fold.click()
    assert shown(t.card.detail, panel)
    FakeVideo.made[0].on_close()                     # closing the video window ends sharing
    assert not media.active and not shown(t.card, panel)
    assert media.local_player.player.calls[-1] == "stop"
    cleanup(panel)


def test_errors_flash_and_end_cleanly(qapp, prefs):
    media = FakeMedia()
    t, panel, picks = make(prefs, media)
    panel.show()
    t.open()
    picks.append("C:/a.mp3")
    t.picker.choose.click()
    t.picker.go.click()
    media.push()
    media.reaction.emit({"reaction_id": "r1", "text": "好听。", "segments": []})
    media.stop()
    media.error.emit("connection_lost")
    assert not shown(t.card, panel)
    assert panel.toast.isVisible() and panel.toast.text == "服务器连接已断开，当前会话已结束。"
    assert not any(isinstance(i, ReactionBubble) for i in panel.chat.items)
    cleanup(panel)


def test_start_refused_keeps_picker_open(qapp, prefs):
    media = FakeMedia(start_ok=False)
    t, panel, picks = make(prefs, media)
    panel.show()
    t.open()
    picks.append("C:/a.mp3")
    t.picker.choose.click()
    t.picker.go.click()
    assert t.picker.isVisible() and t.picker.error.text() and not shown(t.card, panel)
    cleanup(panel)


def test_turning_off_in_settings_ends_session(qapp, prefs):
    media = FakeMedia()
    t, panel, picks = make(prefs, media)
    t.begin({"kind": "music", "source": "local_player", "path": "C:/a.mp3", "system_id": None})
    assert media.active
    prefs.set("together_enabled", False)
    assert not media.active and not t.active
    cleanup(panel)


@pytest.fixture
def device_together(prefs, tmp_path, monkeypatch):
    from companion_desktop.client.config import DEFAULTS
    from companion_desktop.client.controller import Controller
    from companion_desktop.client.device_backend import DeviceBackend
    from test_shared_media import REF, MediaHost

    host = MediaHost()
    monkeypatch.setattr(DeviceBackend, "_end_screen", Mock())
    monkeypatch.setattr(DeviceBackend, "_shared_media_request", host)
    backend = DeviceBackend("http://127.0.0.1", "synthetic", DEFAULTS, tmp_path)
    controller = Controller(Character("测试"), "测试", prefs, backend, device=True)
    backend.history_ready = True
    backend.session.session = REF.copy()
    backend.session._grant = frozenset({"speak"})
    backend.session._set_capabilities(permissions=["speak"])
    backend.session._set_connection("connected", generation=REF["generation"])
    try:
        yield controller, backend.shared_media, host
    finally:
        controller.quitting = True
        if controller.settings is not None:
            controller.settings.close()
        backend.close(0)
        cleanup(controller.panel)


def test_close_to_tray_dismisses_picker_and_releases_system_worker(device_together, qapp, monkeypatch):
    controller, media, host = device_together
    system = media._system

    def discover_on_worker():
        system.manager = object()
        system.sessions["choice"] = object()
        return ({"id": "choice", "label": "Synthetic player"},)

    async def discover():
        return await system._submit(discover_on_worker)

    async def wait_for_discovery():
        while not media._poll_task.done():
            qapp.processEvents()
            await asyncio.sleep(0.005)

    monkeypatch.setattr(system, "discover", discover)
    controller.prefs.set("tray_hint_shown", True)
    controller.tray = SimpleNamespace(icon=SimpleNamespace(isVisible=lambda: True))
    controller.panel.show()
    controller.together.open()
    media.loop.run_until_complete(asyncio.wait_for(wait_for_discovery(), 2))
    picker = controller.together.picker
    worker = system._worker
    assert picker.isVisible() and picker.sources and worker.is_alive() and system.manager is not None

    controller.panel.close()
    assert controller.panel.isHidden() and picker.isHidden()
    assert media._poll_task is None and not host.calls
    worker.join(timeout=2)
    assert not worker.is_alive() and system.manager is None and not system.sessions
    controller.panel.show()
    assert not picker.isVisible()


def test_switch_off_cancels_system_start_before_first_snapshot(device_together, monkeypatch):
    from test_shared_media import SystemSource, settle

    controller, media, host = device_together
    system = SystemSource()
    snapshot_ready = asyncio.Event()

    async def wait_for_snapshot(_token):
        await snapshot_ready.wait()
        return system.item

    snapshot = AsyncMock(side_effect=wait_for_snapshot)
    monkeypatch.setattr(system, "snapshot", snapshot)
    monkeypatch.setattr(media, "_system", system)
    controller.open_settings(PAGES.index("一起听看"))
    toggle = controller.settings.together_toggle
    media.refresh_sources()
    media.loop.run_until_complete(settle())
    media.select_system("choice")
    assert media.start("system_media", "music")
    media.loop.run_until_complete(settle())
    snapshot.assert_awaited_once()
    poll = media._poll_task
    assert not poll.done() and media.active and not controller.together.active and not host.calls

    toggle.click()
    assert not toggle.isChecked() and not media.active and not media._timer.isActive()
    assert media._poll_task is None
    snapshot_ready.set()
    media.loop.run_until_complete(settle())
    assert poll.cancelled() and not host.calls

    toggle.click()
    media._system = system
    media.refresh_sources()
    media.loop.run_until_complete(settle())
    media.select_system("choice")
    media.started.connect(toggle.click)
    assert not media.start("system_media", "music")
    assert not toggle.isChecked() and not media.active and not media._timer.isActive()
    assert media._poll_task is None and not host.calls


@pytest.mark.parametrize(("config_enabled", "saved_enabled", "initial_enabled"), [
    (None, None, True),
    (False, None, False),
    (False, True, True),
    (None, False, False),
])
def test_device_launch_and_settings_share_one_media_switch(
        prefs, tmp_path, monkeypatch, config_enabled, saved_enabled, initial_enabled):
    from companion_desktop.client import audio, config, launcher, shared_media
    from companion_desktop.client.connection import Link
    from companion_desktop.client.controller import Controller
    from companion_desktop.client.device_backend import DeviceBackend
    from companion_desktop.ui.settings import Prefs
    from test_shared_media import REF, LocalSource, MediaHost, settle

    class Source(LocalSource):
        def load(self, _path):
            self.set_item(position_ms=0, status="paused")

        def play(self):
            self.set_item(status="playing")

        def stop(self):
            self.set_item(status="paused", position_ms=0)

    local_player = Mock(side_effect=Source)
    host = MediaHost()
    monkeypatch.setattr(shared_media, "LocalPlayer", local_player)
    monkeypatch.setattr(DeviceBackend, "_shared_media_request", host)
    monkeypatch.setattr(DeviceBackend, "_end_screen", Mock())
    monkeypatch.setattr(Controller, "start", Mock())
    monkeypatch.setattr(audio, "Player", Mock(return_value=None))
    if saved_enabled is not None:
        prefs.set("together_enabled", saved_enabled)

    def isolated_prefs(**kwargs):
        result = Prefs("CompanionDesktopTest", tmp_path.name, **kwargs)
        result.store = prefs.store
        return result

    monkeypatch.setattr(launcher, "Prefs", isolated_prefs)
    client_file = tmp_path / "client.json"
    local_config = {"server": {"device_session": True, "api_path": "/desktop"},
                    "subtitle": {"enabled": False}, "data_dir": str(tmp_path)}
    if config_enabled is not None:
        local_config["shared_media_enabled"] = config_enabled
    client_file.write_text(json.dumps(local_config), encoding="utf-8")

    launch = launcher.Launch(None)
    launch.cfg = config.load(client_file)
    assert launch.cfg["shared_media_enabled"] is (config_enabled is None)
    launch.character = Character("测试")
    launch.card = SimpleNamespace(set_step=Mock())
    launch.link = Link(launch.cfg["server"], Mock())
    launch._key = "synthetic"
    launch._connected("http://127.0.0.1", None)
    controller = launch.controller
    backend = controller.backend
    media = backend.shared_media
    discover = AsyncMock(return_value=())
    monkeypatch.setattr(media._system, "discover", discover)

    try:
        backend.history_ready = True
        backend.session.session = REF.copy()
        backend.session._grant = frozenset({"speak"})
        backend.session._set_capabilities(permissions=["speak"])
        backend.session._set_connection("connected", generation=REF["generation"])
        controller.open_settings(PAGES.index("一起听看"))
        settings, together = controller.settings, controller.together
        toggle = settings.together_toggle
        assert toggle.isEnabled() and toggle.isChecked() is initial_enabled
        assert together.media is media
        assert settings.together_note.isHidden() and not settings.together_note.text()
        assert (together.reason() is None) is initial_enabled
        backend.loop.run_until_complete(settle())
        assert not host.calls and not media._timer.isActive() and media._poll_task is None
        assert backend.media_transport is None and media._system._worker is None
        local_player.assert_not_called()
        discover.assert_not_called()

        if not initial_enabled:
            toggle.click()
        controller.panel.show()
        together.open()
        backend.loop.run_until_complete(settle())
        discover.assert_awaited_once()
        together.picker.close_layer()
        assert media._poll_task is None and media._system._worker is None
        local_player.assert_not_called()
        choice = {"kind": "music", "source": "local_player", "path": "test.mp3", "system_id": None}
        assert together.begin(choice)
        backend.loop.run_until_complete(settle())
        assert media.active and host.calls[0][0] == "start"
        toggle.click()
        assert not media.active and not together.active and not media._timer.isActive()
        assert media._local_player is None
        assert not together.begin(choice)
        assert together.picker.blocked_text.text() == "此功能已在设置中关闭，请前往“设置 → 一起听看”开启。"
        backend.loop.run_until_complete(settle())
        assert host.calls[-1][0] == "stop"

        toggle.click()
        assert toggle.isChecked() and controller.prefs.get("together_enabled")
        assert together.reason() is None and not together.picker.blocked_text.text()
        assert settings.together_note.isHidden() and not settings.together_note.text()
        assert together.begin(choice)
        backend.loop.run_until_complete(settle())
        assert [operation for operation, _ in host.calls].count("start") == 2
        assert local_player.call_count == 2
    finally:
        controller.quitting = True
        controller.settings.close()
        backend.close(0)
        cleanup(controller.panel)


def test_tray_and_settings_entries(ctl):
    tray = Tray(ctl.character, ctl.title, ctl.state)
    ctl.attach_tray(tray)
    tray.a_together.trigger()
    assert ctl.together.picker.isVisible()
    ctl.together.active = True
    ctl._together_active(True)
    assert tray.a_together.text() == "一起听中 · 显示主面板"
    w = SettingsWindow(ctl.character, ctl.prefs, ctl.state)
    w.show_page(PAGES.index("一起听看"))
    texts = [lab.text() for lab in w.stack.currentWidget().findChildren(type(w.version))]
    assert together_privacy(False) in texts and "一起听看" in texts
    w.together_source.buttons[1].click()
    assert ctl.prefs.get("together_source") == "system_media"
    assert PAGES[-1] == "连接"
    tray.hide()


def test_helpers():
    assert progress_text({"position_ms": None}) == "进度未知"
    assert progress_text({"position_ms": 5_000, "duration_ms": None}) == "0:05"
    assert app_name("Microsoft.ZuneMusic_8wekyb3d8bbwe!Microsoft.ZuneMusic") == "ZuneMusic"
    assert app_name("Spotify.exe") == "Spotify" and app_name("") == "未知播放器"


def test_binds_to_real_shared_media(qapp, prefs, monkeypatch, tmp_path):
    import asyncio

    from companion_desktop.client import shared_media
    from test_shared_media import REF, LocalSource, MediaHost, settle

    class Source(LocalSource):
        def load(self, path):
            self.set_item(position_ms=0, status="paused")

        def play(self):
            self.set_item(status="playing")

        def pause(self):
            self.set_item(status="paused")

        def stop(self):
            self.set_item(status="paused", position_ms=0)

    monkeypatch.setattr(shared_media, "LocalPlayer", Source)
    lyrics = tmp_path / "fixture.lrc"
    lyrics.write_text("[00:03]First words\n[00:08]\n[00:10]Last words", encoding="utf-8")
    media_file = tmp_path / "fixture.mp3"
    media_file.write_bytes(b"")

    async def run():
        host = MediaHost()
        media = shared_media.SharedMedia(asyncio.get_running_loop(), host, lambda: REF, clock=lambda: 0)
        media.can_present = lambda: True
        t, panel, _ = make(prefs, media)
        panel.show()
        assert t.begin({"kind": "music", "source": "local_player", "path": str(media_file),
                        "timed_text": str(lyrics), "system_id": None})
        await settle()
        assert t.active and shown(t.card, panel)
        assert t.card.title.full == "First" and t.card.time.text() == "0:00 / 1:30"
        bubbles = [i for i in panel.chat.items if isinstance(i, ReactionBubble)]
        assert [b.text for b in bubbles] == ["Listen!"]
        media.local_player.set_item(position_ms=3500)
        media._tick()
        assert bubbles[0] not in panel.chat.items          # the seek cancelled it
        assert t.card.line.text() == "First words"
        t.card.close_button.click()
        assert not media.active and not shown(t.card, panel)
        await settle()
        assert host.calls[-1][0] == "stop"
        await media.close()
        cleanup(panel)

    asyncio.run(run())


def test_deleting_panel_mid_film_stops_player_and_disconnects(qapp, prefs):
    from PyQt5 import sip
    FakeVideo.made.clear()
    media = FakeMedia()
    t, panel, _ = make(prefs, media)
    panel.show()
    assert t.begin({"kind": "movie", "source": "local_player", "path": "C:/片/夜航.mp4", "system_id": None})
    media.push(title="夜航")
    video = FakeVideo.made[0]
    panel.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    assert sip.isdeleted(panel)
    assert media.local_player.player.calls[-1] == "stop" and not media.active
    assert media.local_player.player.output is None and t.video is None
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    assert sip.isdeleted(video)
    for signal in (media.state_changed, media.item_changed, media.sources_changed, media.reaction,
                   media.reaction_cancelled, media.error):
        assert media.receivers(signal) == 0
    calls = []
    t._sync = t._item = t._reaction = lambda *a: calls.append(a)
    media.push(title="later")
    media.reaction.emit({"reaction_id": "late", "text": "x", "segments": []})
    media.error.emit("connection_lost")
    assert calls == []


def _together_with_bubble(prefs):
    media = FakeMedia()
    t, panel, _ = make(prefs, media)
    panel.show()
    t.begin({"kind": "music", "source": "local_player", "path": "C:/a.mp3", "system_id": None})
    media.reaction.emit({"reaction_id": "r1", "text": "好听。", "segments": []})
    bubble = t.reactions["r1"]
    assert bubble in panel.chat.items
    return t, panel, media, bubble


def test_cancel_from_shared_media_first_then_controller(qapp, prefs):
    t, panel, media, bubble = _together_with_bubble(prefs)
    media.reaction_cancelled.emit("r1")
    assert bubble not in panel.chat.items
    t.cancel_reaction("r1")                      # the controller's later notice is a no-op
    assert bubble not in panel.chat.items and t.cancelled == ["r1"]
    media.reaction.emit({"reaction_id": "r1", "text": "好听。", "segments": []})
    assert not any(isinstance(i, ReactionBubble) for i in panel.chat.items)
    cleanup(panel)


def test_cancel_from_controller_first_without_shared_media_signal(qapp, prefs):
    t, panel, media, bubble = _together_with_bubble(prefs)
    t.cancel_reaction("r1")                      # presentation tick saw the lyric boundary first
    assert bubble not in panel.chat.items
    media.reaction_cancelled.emit("r1")
    assert t.cancelled == ["r1"]
    cleanup(panel)


def test_cancel_before_show_ignores_late_reaction(qapp, prefs):
    media = FakeMedia()
    t, panel, _ = make(prefs, media)
    t.begin({"kind": "music", "source": "local_player", "path": "C:/a.mp3", "system_id": None})
    t.cancel_reaction("r9")
    media.reaction.emit({"reaction_id": "r9", "text": "迟到的", "segments": []})
    assert not any(isinstance(i, ReactionBubble) for i in panel.chat.items)
    cleanup(panel)


def test_controller_cancel_path_reaches_the_panel(ctl):
    ctl._cancel_media_reaction("r1")
    assert "r1" in ctl.together.cancelled


def test_file_dialog_does_not_block_timers(qapp, prefs):
    from PyQt5.QtCore import QEventLoop, QTimer
    media = FakeMedia()
    state = SessionState()
    state.set_connection("connected")
    panel = Panel(Character("测试"), "测试面板", state)
    t = Together(media, panel, prefs, state, "测试", video_window=FakeVideo)   # real file dialog
    panel.show()
    t.open()
    ticks = []
    t.picker.choose.click()                      # returns at once; the dialog stays open
    dialog = t.picker.dialog
    assert dialog is not None and dialog.isVisible()
    loop = QEventLoop()
    timer = QTimer(interval=10)
    watchdog = QTimer(interval=2000, singleShot=True)

    def tick():
        ticks.append(1)
        if len(ticks) == 5:
            loop.quit()

    timer.timeout.connect(tick)
    watchdog.timeout.connect(loop.quit)
    timer.start()
    watchdog.start()
    try:
        loop.exec_()
    finally:
        watchdog.stop()
        timer.stop()
    assert len(ticks) >= 5 and dialog.isVisible()
    dialog.fileSelected.emit("C:/音乐/晚风.mp3")
    assert t.picker.path == "C:/音乐/晚风.mp3" and t.picker.go.isEnabled()
    dialog.close()
    cleanup(panel)


def test_privacy_line_lists_what_is_sent():
    base = ("仅发送标题、媒体类型、播放来源、播放状态、当前进度、当前字幕或歌词（已过滤网址）及音量数值；"
            "系统播放器会附加歌手信息。音频与视频文件本身均保留在本地。")
    assert together_privacy(False) == base + "画面内容亦保留在本地，不作上传。"
    assert together_privacy(True) == base + "使用桌面播放器观看影片时，在画面切换、暂停或您发言后，可能附加发送一张低分辨率截帧。"


def test_frame_glance_setting_updates_privacy(ctl):
    window = SettingsWindow(ctl.character, ctl.prefs, ctl.state)
    window.show_page(PAGES.index("一起听看"))
    page = window.stack.currentWidget()
    labels = page.findChildren(type(window.version))
    toggle = next(child for child in page.findChildren(Toggle) if child.accessibleName() == GLANCE_LABEL)
    assert not toggle.isChecked()
    assert GLANCE_PRIVACY in [label.text() for label in labels]
    for enabled in (True, False):
        toggle.click()
        assert ctl.prefs.get("together_frame_glance") is enabled
        assert together_privacy(enabled) in [label.text() for label in labels]
        assert ctl.together.picker.privacy.text() == together_privacy(enabled)


def test_frame_glance_settings_disable_remote_cleartext(ctl):
    ctl.prefs.set("together_frame_glance", True)
    ctl.backend.base = "http://192.0.2.1"
    ctl.open_settings(PAGES.index("一起听看"))
    assert not ctl.settings.glance_toggle.isEnabled()
    assert ctl.settings.glance_note.isVisible()
    assert ctl.settings.glance_note.text() == "参考画面功能需通过加密或本机连接使用，当前连接方式已自动禁用此项。"
    assert ctl.settings.glance_privacy.text() == together_privacy(False)
    ctl._link_up("https://example.test")
    assert ctl.settings.glance_toggle.isEnabled() and ctl.settings.glance_toggle.isChecked()
    assert not ctl.settings.glance_note.isVisible()
    ctl.settings.close()
