import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
import struct
from threading import Event, get_ident
from time import sleep
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest
from PyQt5.QtCore import QObject, QTimer, pyqtSignal

from companion_desktop.client import media_sources, shared_media
from companion_desktop.client.media_sources import LocalPlayer, MediaItem, SystemMedia, TimedText
from companion_desktop.contracts.wire import ProtocolError


REF = {"device_id": "device", "desktop_session_id": "session", "generation": 1}


class LocalSource(QObject):
    changed = pyqtSignal()
    failed = pyqtSignal(str)
    frame_sampled = pyqtSignal(object)
    loading = False
    load_error = None

    def __init__(self, parent):
        super().__init__(parent)
        self.player = self
        self.frame_sampling = False
        self.item = MediaItem("first", "First", "playing", 0, 90_000, loudness=0.4)

    def snapshot(self):
        return self.item

    def position(self):
        return self.item.position_ms

    def setPosition(self, position):
        self.set_item(position_ms=position)

    def set_item(self, **kwargs):
        self.item = replace(self.item, **kwargs)
        self.changed.emit()

    def reset_level(self):
        pass

    def set_frame_sampling(self, enabled):
        self.frame_sampling = enabled


class MediaHost:
    def __init__(self):
        self.state = {"status": "idle", "media_id": None, "seq": -1}
        self.calls = []
        self.reply = asyncio.Event()
        self.hold_comment = False
        self.lose_start = False

    async def __call__(self, operation, ref, payload, *, before_send=None):
        assert ref == REF
        if before_send is not None and not before_send(True):
            raise ProtocolError("stale_glance")
        self.calls.append((operation, payload))
        if operation == "status":
            assert payload == {}
        elif operation == "glance":
            assert payload["seq"] == self.state["seq"]
            assert payload["media_id"] == self.state["media_id"]
        elif operation == "comment":
            assert payload["seq"] == self.state["seq"]
            result = self.state.copy()
            if self.hold_comment:
                try:
                    await self.reply.wait()
                except asyncio.CancelledError:
                    await self.reply.wait()
            return {"state": result, "reaction": {
                "media_id": payload["media_id"], "seq": payload["seq"], "reaction_id": "reaction",
                "text": "Listen!", "segments": [],
            }}
        else:
            assert payload["seq"] > self.state["seq"]
            media_id = payload["media_id"]
            assert len(media_id) == 32 and int(media_id, 16) >= 0
            if operation == "start":
                assert self.state["media_id"] is None
            else:
                assert self.state["media_id"] == media_id
            if operation == "stop":
                self.state = {"status": "idle", "media_id": None, "seq": payload["seq"]}
            else:
                self.state = {**payload["media"], "media_id": media_id, "seq": payload["seq"]}
            if operation == "start" and self.lose_start:
                self.lose_start = False
                raise ConnectionError("connection_lost")
        return {"state": self.state.copy(), "reaction": None}


class SystemSource:
    item = MediaItem("first", "First", "playing", None, None, artist="Demo artist")

    async def discover(self):
        return ({"id": "choice", "label": "Synthetic player"},)

    def watch(self, token, notify):
        assert token == "choice"
        self.notify = notify

    def unwatch(self):
        pass

    def close(self):
        pass

    async def snapshot(self, token):
        return self.item


@pytest.fixture
def local_qt_player(monkeypatch):
    from PyQt5 import QtMultimedia

    class Playback(QObject):
        VideoSurface = 1
        NoMedia, LoadingMedia, LoadedMedia, BufferingMedia, BufferedMedia, EndOfMedia, InvalidMedia = range(7)
        StoppedState, PlayingState = range(2)
        NoError, FormatError = range(2)
        error = pyqtSignal(int)
        mediaStatusChanged = pyqtSignal(int)
        stateChanged = pyqtSignal(int)
        positionChanged = pyqtSignal(int)
        durationChanged = pyqtSignal(int)
        metaDataChanged = pyqtSignal()
        during_load = "ready"

        def __init__(self, parent, *flags):
            super().__init__(parent)
            self.flags = flags
            self.status = self.NoMedia
            self.playback = self.StoppedState
            self.position_ms = 0

        def setNotifyInterval(self, _):
            pass

        def setMedia(self, _):
            self.set_status(self.LoadingMedia)
            if self.during_load == "ready":
                self.set_status(self.LoadedMedia)
            elif self.during_load == "error":
                self.error.emit(self.FormatError)
            elif self.during_load == "invalid":
                self.set_status(self.InvalidMedia)

        def set_status(self, status):
            self.status = status
            self.mediaStatusChanged.emit(status)

        def mediaStatus(self):
            return self.status

        def state(self):
            return self.playback

        def stop(self):
            self.playback = self.StoppedState
            self.stateChanged.emit(self.playback)

        def play(self):
            self.playback = self.PlayingState
            self.stateChanged.emit(self.playback)

        def position(self):
            return self.position_ms

        def duration(self):
            return 100_000

        def metaData(self, _):
            return None

    class Probe(QObject):
        audioBufferProbed = pyqtSignal(object)
        flush = pyqtSignal()

        def setSource(self, _):
            pass

    monkeypatch.setattr(QtMultimedia, "QMediaPlayer", Playback)
    monkeypatch.setattr(QtMultimedia, "QAudioProbe", Probe)
    return Playback


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_local_player_uses_video_surface_hint_only_outside_windows(qapp, monkeypatch, local_qt_player, platform):
    monkeypatch.setattr(media_sources.sys, "platform", platform)
    player = LocalPlayer()
    assert player.player.flags == (() if platform == "win32" else (local_qt_player.VideoSurface,))


def test_audio_probe_ignores_overflow_and_recovers(qapp, local_qt_player):
    from PyQt5.QtMultimedia import QAudioBuffer, QAudioFormat

    fmt = QAudioFormat()
    fmt.setCodec("audio/pcm")
    fmt.setChannelCount(1)
    fmt.setSampleRate(48000)
    fmt.setSampleType(fmt.Float)
    fmt.setSampleSize(64)
    fmt.setByteOrder(fmt.LittleEndian)
    source = LocalPlayer()
    source.player.play()
    source._audio(QAudioBuffer(struct.pack("<d", 1e300), fmt))
    assert source._level is None and source._level_at == 0
    source._audio(QAudioBuffer(struct.pack("<dd", -0.5, 0.5), fmt))
    assert source._level == 0.5


def test_lrc_repeated_timestamps_preserve_blank_boundaries(tmp_path):
    path = tmp_path / "chorus.lrc"
    path.write_text("[offset:100]\n[00:03.10][00:01.10] Chorus \n[00:02.10][00:04.10]\n", encoding="utf-8")
    assert TimedText.load(path).cues == ((1000, 2000, "Chorus"), (3000, 4000, "Chorus"))


def test_local_player_stops_load_timer_when_playback_advances(qapp, local_qt_player, tmp_path):
    local_qt_player.during_load = "loading"
    path = tmp_path / "test.wav"
    path.touch()
    source = LocalPlayer()
    source.load(path)
    assert source.loading and source._load_timer.interval() == 8000
    source.player.positionChanged.emit(0)
    assert source.loading
    source.player.positionChanged.emit(500)
    assert not source.loading


async def settle():
    for _ in range(8):
        await asyncio.sleep(0)


@pytest.mark.parametrize("trigger", [
    "sync_error", "sync_invalid", "async_error", "async_invalid", "timeout", "replacement_timeout",
])
def test_local_loading_failure_cleans_up_sharing_and_allows_new_file(
        qapp, prefs, tmp_path, local_qt_player, trigger):
    from PyQt5.QtTest import QSignalSpy
    from test_together import cleanup, make

    first, next_file = tmp_path / "first.wav", tmp_path / "next.wav"
    for path in (first, next_file):
        path.touch()
    timeout = trigger.endswith("timeout")
    expected = ("文件加载超时，请重试或改用「系统播放器」播放。" if timeout else
                "无法播放此文件，格式不受支持或文件已损坏；可改用「系统播放器」播放。")
    if trigger.startswith("sync"):
        local_qt_player.during_load = trigger.removeprefix("sync_")
    elif trigger == "timeout":
        local_qt_player.during_load = "loading"

    async def run():
        host = MediaHost()
        media = shared_media.SharedMedia(asyncio.get_running_loop(), host, lambda: REF)
        together, panel, _ = make(prefs, media)
        panel.show()
        together.picker.open()
        together.picker._chosen(str(first))
        source = media.local_player
        states = []
        source.player.stateChanged.connect(states.append)
        failed = QSignalSpy(source.failed)
        if timeout:
            source._load_timer.setInterval(10)
        try:
            assert together.begin(together.picker.values()) == (not trigger.startswith("sync"))
            await settle()
            started = trigger.startswith("async") or trigger == "replacement_timeout"
            assert (host.state["media_id"] is not None) == started
            if trigger == "async_error":
                source.player.error.emit(source.player.FormatError)
            elif trigger == "async_invalid":
                source.player.set_status(source.player.InvalidMedia)
            elif timeout:
                if started:
                    source.player.during_load = "loading"
                    assert media.load_local(next_file)
                assert failed or failed.wait(1000)
            await settle()
            assert not media.active and not together.active
            assert states[-1] == local_qt_player.StoppedState
            assert host.state["media_id"] is None
            if started:
                assert host.calls[-1][0] == "stop"
            else:
                assert not host.calls
            assert together.picker.isVisible() and together.picker.error.text() == expected
            together.picker.source.buttons[1].click()
            assert not together.picker.error.text()
            together.picker.source.buttons[0].click()
            local_qt_player.during_load = "ready"
            together.picker._chosen(str(next_file))
            assert together.begin(together.picker.values())
            await settle()
            assert host.state["title"] == "next"
            assert not together.picker.error.text()
            together.end()
            await settle()
        finally:
            await media.close()
            cleanup(panel)

    asyncio.run(run())


def test_closed_local_player_cannot_fail_next_session(qapp, tmp_path, local_qt_player):
    path = tmp_path / "fixture.wav"
    path.touch()

    async def run():
        host = MediaHost()
        media = shared_media.SharedMedia(asyncio.get_running_loop(), host, lambda: REF)
        errors = []
        media.error.connect(errors.append)
        old = media.local_player
        old.player.during_load = "loading"
        assert media.load_local(path) and media.start("local_player", "music")
        media.stop()
        media.release_idle_sources()
        assert media.load_local(path) and media.start("local_player", "music")
        old.player.error.emit(old.player.FormatError)
        await settle()
        assert media.active and not errors and host.state["media_id"] is not None
        media.stop()
        await settle()
        await media.close()

    asyncio.run(run())


def test_system_read_failure_recovers_or_clears_stale_card_and_lost_session(
        qapp, prefs, monkeypatch):
    from test_together import cleanup, make

    class System(SystemSource):
        async def snapshot(self, token):
            if self.item is False:
                raise TimeoutError()
            return self.item

    monkeypatch.setattr(shared_media, "SystemMedia", System)

    async def run():
        host = MediaHost()
        now = [0]
        media = shared_media.SharedMedia(asyncio.get_running_loop(), host, lambda: REF, clock=lambda: now[0])
        together, panel, _ = make(prefs, media)
        panel.show()
        try:
            await media._read_system(discover=True)
            source = media._system
            source.item = item = MediaItem("track", "First", "playing", 20_000, 120_000)
            assert together.begin({"kind": "music", "source": "system_media", "system_id": "choice"})
            await settle()
            first_id = host.state["media_id"]
            assert together.card.time.text() == "0:20 / 2:00"
            source.item = False
            await media._read_system()
            assert together.card.time.text() == "0:20 / 2:00"
            now[0] += 0.5
            source.item = replace(item, position_ms=20_500)
            await media._read_system()
            assert host.state["media_id"] == first_id
            source.item = False
            await media._read_system()
            now[0] += shared_media.SYSTEM_READ_GRACE_SECONDS
            await media._read_system()
            await settle()
            assert media.active and media.current_item is None and host.state["media_id"] is None
            assert together.card.title.full == "正在准备…" and not together.card.time.text()
            source.item = replace(item, position_ms=23_000)
            await media._read_system()
            await settle()
            assert together.card.time.text() == "0:23 / 2:00"
            assert host.state["media_id"] is not None
            source.item = None
            await media._read_system()
            await settle()
            assert not media.active and not together.active and host.state["media_id"] is None
        finally:
            await media.close()
            cleanup(panel)

    asyncio.run(run())


@pytest.mark.parametrize("brief_recovery", [False, True], ids=["continuous", "brief_then_continuous"])
def test_system_timeline_events_keep_grace_from_first_failure(qapp, prefs, monkeypatch, brief_recovery):
    from test_together import cleanup, make

    async def run():
        release_timeout = asyncio.Event()

        class System(SystemSource):
            async def snapshot(self, token):
                if self.item is False:
                    await release_timeout.wait()
                    release_timeout.clear()
                    raise TimeoutError()
                return self.item

        monkeypatch.setattr(shared_media, "SystemMedia", System)
        host = MediaHost()
        now = [0]
        media = shared_media.SharedMedia(asyncio.get_running_loop(), host, lambda: REF, clock=lambda: now[0])
        together, panel, _ = make(prefs, media)
        panel.show()
        try:
            await media._read_system(discover=True)
            source = media._system
            source.item = item = MediaItem("track", "First", "playing", 20_000, 120_000)
            assert together.begin({"kind": "music", "source": "system_media", "system_id": "choice"})
            await settle()
            first_id = host.state["media_id"]
            assert first_id is not None
            if brief_recovery:
                source.item = False
                media._system_event("choice", "timeline")
                await settle()
                now[0] = 1.25
                media._system_event("choice", "timeline")
                release_timeout.set()
                await settle()
                now[0] += 0.65
                source.item = replace(item, position_ms=21_000)
                media._tick()
                await settle()
                assert together.card.time.text() == "0:21 / 2:00" and host.state["media_id"] == first_id
                assert all(operation != "stop" for operation, _ in host.calls)
                now[0] = 4

            old_progress = together.card.time.text()
            source.item = False
            media._system_event("choice", "timeline")
            await settle()
            first_failure_at = now[0] + 0.5
            for elapsed in (0, 0.5, 1.0):
                now[0] = first_failure_at + elapsed
                assert not media._poll_task.done()
                media._system_event("choice", "timeline")
                release_timeout.set()
                await settle()
                media._tick()
                await settle()
                assert together.card.time.text() == old_progress and host.state["media_id"] == first_id

            now[0] = first_failure_at + shared_media.SYSTEM_READ_GRACE_SECONDS
            assert not media._poll_task.done()
            media._system_event("choice", "timeline")
            media._tick()
            await settle()
            assert media.current_item is None and host.state["media_id"] is None
            assert together.card.title.full == "正在准备…" and not together.card.time.text()
            assert [operation for operation, _ in host.calls].count("stop") == 1

            release_timeout.set()
            await settle()
            source.item = None
            await media._read_system()
            await settle()
            assert not media.active and not together.active
            assert [operation for operation, _ in host.calls].count("stop") == 1
        finally:
            await media.close()
            cleanup(panel)

    asyncio.run(run())


def test_reconcile_heartbeat_track_change_and_permission_revocation(qapp, monkeypatch):
    monkeypatch.setattr(shared_media, "LocalPlayer", LocalSource)

    async def run():
        host = MediaHost()
        host.lose_start = True
        clock, grant = [10], [REF]
        media = shared_media.SharedMedia(asyncio.get_running_loop(), host, lambda: grant[0], clock=lambda: clock[0])
        media.local_player.set_item(artist="Embedded artist", position_ms=10_000)
        assert media.start("local_player", "music")
        await settle()
        assert [operation for operation, _ in host.calls] == ["start", "status", "update"]
        request = host.calls[0][1]["media"]
        assert request == {"kind": "music", "source": "local_player", "status": "playing", "title": "First",
                           "position_ms": 10_000, "duration_ms": 90_000}
        assert host.calls[-1][1]["media"]["loudness"] == 0.4
        clock[0] += 61
        media._tick()
        await settle()
        assert host.calls[-1][0] == "update"
        first = media.state["media_id"]
        media.local_player.set_item(key="second", title="Second", position_ms=0)
        await settle()
        assert [operation for operation, _ in host.calls[-3:]] == ["stop", "start", "update"]
        assert media.state["media_id"] != first and media.state["title"] == "Second"
        grant[0] = None
        media.session_changed()
        assert media.state == {"type": "shared_media.state", "status": "idle", "media_id": None, "seq": -1}
        await media.close()

    asyncio.run(run())


def test_seek_rejects_late_comment_without_waiting_for_host(qapp, monkeypatch):
    monkeypatch.setattr(shared_media, "LocalPlayer", LocalSource)

    async def run():
        host = MediaHost()
        host.hold_comment = True
        media = shared_media.SharedMedia(asyncio.get_running_loop(), host, lambda: REF, clock=lambda: 0)
        media.can_present = lambda: True
        events = []
        media.reaction.connect(events.append)
        assert media.start("local_player", "music")
        await settle()
        assert [operation for operation, _ in host.calls] == ["start", "update", "comment"]
        assert set(host.calls[-1][1]) == {"media_id", "seq"}
        media.seek_local(100)
        await settle()
        assert host.calls[-1][0] == "update"
        assert host.calls[-1][1]["media"]["position_ms"] == 100
        host.reply.set()
        await settle()
        assert events == []
        media.stop()
        assert media.state["status"] == "idle"
        await settle()
        assert host.calls[-1][0] == "stop"
        await media.close()

    asyncio.run(run())


def test_delivered_reaction_matches_session_item_revision_and_gap(qapp, monkeypatch, tmp_path):
    monkeypatch.setattr(shared_media, "LocalPlayer", LocalSource)
    lyrics = tmp_path / "fixture.lrc"
    lyrics.write_text("[00:03]First words\n[00:08]\n[00:10]Last words", encoding="utf-8")

    async def run():
        clock = [0]
        host = MediaHost()
        media = shared_media.SharedMedia(asyncio.get_running_loop(), host, lambda: REF, clock=lambda: clock[0])
        media.can_present = lambda: True
        cancelled, events = [], []
        media.reaction.connect(events.append)
        media.reaction_cancelled.connect(cancelled.append)
        media.set_timed_text(lyrics)
        assert media.start("local_player", "music")
        await settle()
        assert [(event["type"], event["seq"]) for event in events] == [("shared_media.reaction", 1)]
        assert "cue" not in host.calls[-1][1]
        assert media.allow_audio("reaction")
        clock[0] = 2.9
        media.local_player.set_item(position_ms=2900)
        media._tick()
        assert not media.allow_audio("reaction")
        assert cancelled == ["reaction"]
        await media.close()

    asyncio.run(run())


def test_movie_pause_owner_and_credits_send_playback_triggers(qapp, monkeypatch, tmp_path):
    monkeypatch.setattr(shared_media, "LocalPlayer", LocalSource)
    captions = tmp_path / "credits.srt"
    captions.write_text("1\n00:01:02,000 --> 00:01:04,000\n[End credits]\n", encoding="utf-8")

    async def run():
        clock = [0]
        host = MediaHost()

        async def silent_movie(operation, ref, payload):
            result = await host(operation, ref, payload)
            return {**result, "reaction": None}

        media = shared_media.SharedMedia(asyncio.get_running_loop(), silent_movie, lambda: REF, clock=lambda: clock[0])
        media.can_present = lambda: True
        events, tiers = [], []
        media.reaction.connect(events.append)
        media.tier.connect(tiers.append)
        media.set_timed_text(captions)
        assert media.start("local_player", "movie")
        await settle()
        media.local_player.set_item(status="paused")
        await settle()
        clock[0] = 31
        media.local_player.set_item(status="playing")
        media.set_owner_speaking(True)
        media.set_owner_speaking(False)
        await settle()
        clock[0] = 62
        media.local_player.set_item(position_ms=62_000)
        await settle()
        comments = [payload for operation, payload in host.calls if operation == "comment"]
        triggers = ["pause", "owner_speech", "credits"]
        assert [payload["trigger"] for payload in comments] == triggers
        assert all("subtitle_gap_ms" not in payload for payload in comments)
        assert comments[-1]["cue"] == "[End credits]"
        assert [event["cue"] for event in tiers if event["tier"] == "L2"] == triggers
        assert events == []
        await media.close()

    asyncio.run(run())


@pytest.fixture
def movie_captions(tmp_path):
    captions = tmp_path / "movie.srt"
    captions.write_text("1\n00:00:00,000 --> 00:00:01,000\n[Screams]\n\n"
                        "2\n00:00:05,000 --> 00:00:06,000\nWhat's that?\n", encoding="utf-8")
    return captions


@pytest.mark.parametrize(("request_position", "update_delay", "expected_gap"), [
    (1400, 1, 3600), (2000, 1, 3000), (2001, 1, None), (1400, 11, None),
])
def test_movie_short_reaction_syncs_peak_and_reads_subtitle_gap_at_request(
        qapp, monkeypatch, movie_captions, request_position, update_delay, expected_gap):
    monkeypatch.setattr(shared_media, "LocalPlayer", LocalSource)

    async def run():
        clock = [0]
        host = MediaHost()

        async def advance_during_update(operation, ref, payload):
            result = await host(operation, ref, payload)
            if operation == "update" and payload["media"]["position_ms"] == 1000:
                clock[0] += update_delay
                if update_delay > 1:
                    media.local_player.set_item(position_ms=request_position, loudness=0.7)
                else:
                    media.local_player.item = replace(media.local_player.item, position_ms=request_position)
            return result

        media = shared_media.SharedMedia(asyncio.get_running_loop(), advance_during_update, lambda: REF,
                                         clock=lambda: clock[0])
        media.can_present = lambda: True
        media.set_timed_text(movie_captions)
        try:
            assert media.start("local_player", "movie")
            await settle()
            clock[0] = 600
            media.local_player.set_item(loudness=0.8)
            await settle()
            assert all(operation != "comment" for operation, _ in host.calls)
            clock[0] += 1
            media.local_player.set_item(position_ms=1000, loudness=None)
            await settle()
            _, update = next(call for call in reversed(host.calls) if call[0] == "update")
            assert update["media"]["status"] == "playing"
            assert update["media"]["loudness"] == 0.8
            assert update["media"]["position_ms"] == 1000
            comments = [payload for operation, payload in host.calls if operation == "comment"]
            expected = {"media_id": update["media_id"], "seq": update["seq"], "trigger": "subtitle_gap",
                        "subtitle_gap_ms": expected_gap}
            assert comments == ([expected] if expected_gap is not None else [])
        finally:
            await media.close()

    asyncio.run(run())


def test_movie_short_reaction_keeps_newest_qualifying_peak(qapp, monkeypatch, tmp_path):
    monkeypatch.setattr(shared_media, "LocalPlayer", LocalSource)
    captions = tmp_path / "peaks.srt"
    captions.write_text("1\n00:13:19,000 --> 00:13:33,000\nFirst line\n\n"
                        "2\n00:13:39,950 --> 00:13:41,000\nNext line\n", encoding="utf-8")

    async def run():
        clock = [800]
        host = MediaHost()
        media = shared_media.SharedMedia(asyncio.get_running_loop(), host, lambda: REF, clock=lambda: clock[0])
        media.can_present = lambda: True
        media.local_player.set_item(position_ms=800_000, duration_ms=900_000, loudness=0.91)
        media.set_timed_text(captions)
        try:
            assert media.start("local_player", "movie")
            await settle()
            clock[0] = 811
            media.local_player.set_item(position_ms=811_000, loudness=0.72)
            await settle()
            assert all(operation != "comment" for operation, _ in host.calls)
            clock[0] = 813
            media.local_player.set_item(position_ms=813_000, loudness=None)
            await settle()
            (update_op, update), (comment_op, comment) = host.calls[-2:]
            assert (update_op, comment_op) == ("update", "comment")
            assert update["media"]["loudness"] == 0.72
            assert comment == {"media_id": update["media_id"], "seq": update["seq"], "trigger": "subtitle_gap",
                               "subtitle_gap_ms": 6950}
        finally:
            await media.close()

    asyncio.run(run())


@pytest.mark.parametrize(("duration_ms", "expected_gap"), [
    (614_000, None), (617_000, 3950), (625_000, 6950), (None, 6950),
])
def test_movie_short_reaction_bounds_subtitle_gap_by_duration(qapp, monkeypatch, tmp_path, duration_ms, expected_gap):
    monkeypatch.setattr(shared_media, "LocalPlayer", LocalSource)
    captions = tmp_path / "past-end.srt"
    captions.write_text("1\n00:10:12,000 --> 00:10:13,000\nFirst line\n\n"
                        "2\n00:10:20,000 --> 00:10:21,000\nNext line\n", encoding="utf-8")

    async def run():
        clock = [612]
        host = MediaHost()
        media = shared_media.SharedMedia(asyncio.get_running_loop(), host, lambda: REF, clock=lambda: clock[0])
        media.can_present = lambda: True
        media.local_player.set_item(position_ms=612_000, duration_ms=duration_ms, loudness=0.8)
        media.set_timed_text(captions)
        try:
            assert media.start("local_player", "movie")
            await settle()
            clock[0] = 613.05
            media.local_player.set_item(position_ms=613_050, loudness=None)
            await settle()
            comments = [payload["subtitle_gap_ms"] for operation, payload in host.calls if operation == "comment"]
            assert comments == ([] if expected_gap is None else [expected_gap])
        finally:
            await media.close()

    asyncio.run(run())


@pytest.mark.parametrize(("level", "elapsed", "position", "timed_text"), [
    (0.64, 1, 1000, True),
    (0.8, 12, 1000, True),
    (0.8, 1, 2001, True),
    (0.8, 7, 7000, True),
    (0.8, 1, 1000, False),
])
def test_movie_short_reaction_requires_fresh_peak_and_known_gap(
        qapp, monkeypatch, movie_captions, level, elapsed, position, timed_text):
    monkeypatch.setattr(shared_media, "LocalPlayer", LocalSource)

    async def run():
        clock = [0]
        host = MediaHost()
        media = shared_media.SharedMedia(asyncio.get_running_loop(), host, lambda: REF, clock=lambda: clock[0])
        media.can_present = lambda: True
        if timed_text:
            media.set_timed_text(movie_captions)
        try:
            assert media.start("local_player", "movie")
            await settle()
            clock[0] = 600
            media.local_player.set_item(loudness=level)
            await settle()
            clock[0] += elapsed
            media.local_player.set_item(position_ms=position, loudness=None)
            await settle()
            assert all(operation != "comment" for operation, _ in host.calls)
            media.local_player.set_item(status="paused", ended=True)
            await settle()
            assert all(operation != "comment" for operation, _ in host.calls)
        finally:
            await media.close()

    asyncio.run(run())


def test_system_media_without_position_only_comments_at_observed_track_change(qapp, monkeypatch):
    monkeypatch.setattr(shared_media, "LocalPlayer", LocalSource)
    monkeypatch.setattr(shared_media, "SystemMedia", SystemSource)

    async def run():
        clock = [0]
        host = MediaHost()
        host.hold_comment = True
        media = shared_media.SharedMedia(asyncio.get_running_loop(), host, lambda: REF, clock=lambda: clock[0])
        media.can_present = lambda: True
        events = []
        media.reaction.connect(events.append)
        media.refresh_sources()
        await settle()
        assert media.sources[1]["id"] == "choice"
        media.select_system("choice")
        assert media.start("system_media", "music")
        await settle()
        assert [operation for operation, _ in host.calls] == ["start", "update"]
        assert host.state["position_ms"] is None and host.state["duration_ms"] is None
        assert host.state["artist"] == "Demo artist" and "album" not in host.state
        media._system.item = replace(media._system.item, key="second", title="Second")
        media._tick()
        await settle()
        assert [operation for operation, _ in host.calls[-4:]] == ["stop", "start", "update", "comment"]
        clock[0] = 4.1
        host.reply.set()
        await settle()
        assert events == []
        await media.close()

    asyncio.run(run())


def test_windows_timeline_jump_cancels_held_reaction_and_advances_seq(qapp, monkeypatch):
    monkeypatch.setattr(shared_media, "LocalPlayer", LocalSource)
    monkeypatch.setattr(shared_media, "SystemMedia", SystemSource)

    async def run():
        clock = [0]
        host = MediaHost()
        host.hold_comment = True
        media = shared_media.SharedMedia(asyncio.get_running_loop(), host, lambda: REF, clock=lambda: clock[0])
        media.can_present = lambda: True
        events = []
        media.reaction.connect(events.append)
        try:
            media.refresh_sources()
            await settle()
            media.select_system("choice")
            media._system.item = MediaItem("first", "First", "playing", 0, 90_000, timeline_key="first anchor")
            assert media.start("system_media", "music")
            await settle()
            assert host.calls[-1][0] == "comment"
            held_seq = host.state["seq"]
            clock[0] = 0.2
            media._system.item = replace(media._system.item, position_ms=200)
            media._system_event("choice", "timeline")
            await settle()
            assert host.state["seq"] == held_seq
            clock[0] = 0.4
            media._system.item = replace(media._system.item, position_ms=600)
            host.reply.set()
            await settle()
            assert host.state["seq"] > held_seq and host.state["position_ms"] == 600
            assert events == []
        finally:
            await media.close()

    asyncio.run(run())


def test_windows_slow_native_getter_leaves_qt_timer_responsive(qapp):
    started, finished = Event(), Event()
    qt_thread = get_ident()
    ticks = []
    timer = QTimer(interval=10)
    timer.timeout.connect(lambda: ticks.append(started.is_set() and not finished.is_set()))

    def playback():
        assert get_ident() != qt_thread
        started.set()
        sleep(0.3)
        finished.set()
        return SimpleNamespace(playback_status=SimpleNamespace(name="PAUSED"))

    async def props():
        return SimpleNamespace(title="Film", artist="", track_number=0)

    async def read():
        source = SystemMedia()
        session = SimpleNamespace(get_playback_info=playback, get_timeline_properties=lambda: None,
                                  try_get_media_properties_async=props)
        source.manager = SimpleNamespace(get_sessions=lambda: (session,))
        source.sessions["choice"] = session
        task = asyncio.create_task(source.snapshot("choice"))
        timer.start()
        try:
            while not task.done():
                qapp.processEvents()
                await asyncio.sleep(0.005)
            assert (await task).title == "Film"
        finally:
            timer.stop()
            source.close()

    asyncio.run(asyncio.wait_for(read(), 3))
    assert sum(ticks) >= 3


def test_paused_subtitle_and_title_strip_links_and_addresses(qapp, monkeypatch, tmp_path):
    monkeypatch.setattr(shared_media, "LocalPlayer", LocalSource)
    captions = tmp_path / "example.srt"
    captions.write_text("1\n00:00:01,000 --> 00:00:05,000\n"
                        "Stay here. youtu.be/demo https://example.org/path contact@example.org example.net\n",
                        encoding="utf-8")

    async def run():
        host = MediaHost()
        media = shared_media.SharedMedia(asyncio.get_running_loop(), host, lambda: REF, clock=lambda: 0)
        media.can_present = lambda: True
        media.local_player.set_item(title="Demo podcast youtu.be/link email&#64;example.org", position_ms=2000)
        media.set_timed_text(captions)
        try:
            assert media.start("local_player", "movie")
            await settle()
            media.local_player.set_item(status="paused")
            await settle()
            assert host.state["title"] == "Demo podcast"
            assert host.calls[-1][0] == "comment"
            assert host.calls[-1][1]["cue"] == "Stay here."
        finally:
            await media.close()

    asyncio.run(run())


def test_send_point_filters_snapshot_fields_and_local_reads_only_title(qapp, monkeypatch):
    tags = []
    player = SimpleNamespace(NoMedia=0, InvalidMedia=1, EndOfMedia=2, PlayingState=3, mediaStatus=lambda: 3,
                             state=lambda: 3, duration=lambda: 1000, position=lambda: 150,
                             metaData=lambda key: (tags.append(key), "Demo")[1])
    source = SimpleNamespace(player=player, _key="local", _title="Fallback", _level_at=0, _level=0.3)
    item = LocalPlayer.snapshot(source)
    assert tags == ["Title"] and item.artist is None

    monkeypatch.setattr(shared_media, "LocalPlayer", LocalSource)

    async def run():
        captured = []

        async def send(_, __, payload):
            captured.append(payload["media"])

        media = shared_media.SharedMedia(asyncio.get_running_loop(), send, lambda: REF)
        item = {"kind": "music", "source": "local_player", "title": "Demo", "status": "playing",
                "position_ms": 150, "duration_ms": 1000, "loudness": 0.3, "artist": "Unknown",
                "album": "Private album", "author": "Embedded author", "composer": "Embedded composer",
                "comment": "Embedded comment", "genre": "Jazz", "synopsis": "Text", "scene_cut": True}
        for source, kind in (("local_player", "music"), ("system_media", "movie"), ("system_media", "music")):
            await media._send("update", REF, {"media_id": "media", "seq": 1,
                                             "media": {**item, "source": source, "kind": kind}})
        base = {"kind", "source", "title", "status", "position_ms", "duration_ms"}
        assert [set(snapshot) for snapshot in captured] == [base | {"loudness"}, base, base | {"artist"}]
        await media.close()

    asyncio.run(run())


def test_timed_text_tracks_overlaps_gaps_and_credits(tmp_path):
    captions = tmp_path / "fixture.srt"
    captions.write_text(
        "1\n00:00:01,000 --> 00:00:06,000\n<i>Long line</i>\n\n"
        "2\n00:00:02,000 --> 00:00:03,000\nShort line\n\n"
        "3\n00:00:08,000 --> 00:00:09,000\n[End credits]\n", encoding="utf-8-sig")
    timeline = TimedText.load(captions)
    assert timeline.context(None) == (None, 0, False)
    assert timeline.context(2500) == ("Short line", 0, False)
    assert timeline.context(4000) == ("Long line", 0, False)
    assert timeline.context(6500) == (None, 1500, False)
    assert timeline.context(8500) == ("[End credits]", 0, True)


def test_system_stop_only_marks_end_with_timeline_evidence():
    timeline = SimpleNamespace(start_time=timedelta(), end_time=timedelta(minutes=8),
                               position=timedelta(minutes=2), last_updated_time=datetime.now(timezone.utc))
    source = SystemMedia()
    source.sessions["selection"] = SimpleNamespace(
        get_playback_info=lambda: SimpleNamespace(playback_status=SimpleNamespace(name="STOPPED")),
        get_timeline_properties=lambda: timeline,
    )
    props = SimpleNamespace(title="Example film", artist="", track_number=0)
    item = source.readback("selection", props)
    assert item.status == "paused" and not item.ended
    timeline.position = timeline.end_time - timedelta(milliseconds=500)
    assert source.readback("selection", props).ended


@pytest.mark.parametrize("timestamp", ["absent", None, 0, datetime(1601, 1, 1), "future"])
def test_system_invalid_timestamps_advance_and_reanchor(monkeypatch, timestamp):
    now = [100]
    monkeypatch.setattr(media_sources, "monotonic", lambda: now[0])
    timeline = SimpleNamespace(start_time=timedelta(), end_time=timedelta(minutes=2),
                               position=timedelta(seconds=20))
    if timestamp != "absent":
        timeline.last_updated_time = (datetime.now(timezone.utc) + timedelta(days=1) if timestamp == "future"
                                      else timestamp)
    info = SimpleNamespace(playback_status=SimpleNamespace(name="PLAYING"), playback_rate=1.5)
    source = SystemMedia()
    source.sessions["selection"] = SimpleNamespace(get_playback_info=lambda: info,
                                                  get_timeline_properties=lambda: timeline)
    props = SimpleNamespace(title="First", artist="", track_number=1)

    assert source.readback("selection", props).position_ms == 20_000
    now[0] += 4
    assert source.readback("selection", props).position_ms == 26_000
    timeline.position = timedelta(seconds=6)
    assert source.readback("selection", props).position_ms == 6_000
    now[0] += 2
    assert source.readback("selection", props).position_ms == 9_000
    info.playback_status.name = "PAUSED"
    assert source.readback("selection", props).position_ms == 6_000
    now[0] += 10
    assert source.readback("selection", props).position_ms == 6_000
    info.playback_status.name = "PLAYING"
    assert source.readback("selection", props).position_ms == 6_000
    now[0] += 4
    assert source.readback("selection", props).position_ms == 12_000
    props.title = "Second"
    assert source.readback("selection", props).position_ms == 6_000
    now[0] += 120
    assert source.readback("selection", props).position_ms == 120_000


def test_system_fallback_rate_change_keeps_elapsed_progress(monkeypatch):
    now = [100]
    monkeypatch.setattr(media_sources, "monotonic", lambda: now[0])
    timeline = SimpleNamespace(start_time=timedelta(), end_time=timedelta(minutes=2),
                               position=timedelta(seconds=20))
    info = SimpleNamespace(playback_status=SimpleNamespace(name="PLAYING"), playback_rate=1)
    source = SystemMedia()
    source.sessions["selection"] = SimpleNamespace(get_playback_info=lambda: info,
                                                  get_timeline_properties=lambda: timeline)
    props = SimpleNamespace(title="First", artist="", track_number=1)

    assert source.readback("selection", props).position_ms == 20_000
    now[0] += 10
    assert source.readback("selection", props).position_ms == 30_000
    info.playback_rate = 0.5
    assert source.readback("selection", props).position_ms == 30_000
    now[0] += 4
    assert source.readback("selection", props).position_ms == 32_000


def test_system_fallback_ignores_changing_future_timestamps(monkeypatch):
    now = [100]
    monkeypatch.setattr(media_sources, "monotonic", lambda: now[0])
    timeline = SimpleNamespace(start_time=timedelta(), end_time=timedelta(minutes=2),
                               position=timedelta(seconds=20),
                               last_updated_time=datetime.now(timezone.utc) + timedelta(days=1))
    info = SimpleNamespace(playback_status=SimpleNamespace(name="PLAYING"), playback_rate=1.5)
    source = SystemMedia()
    source.sessions["selection"] = SimpleNamespace(get_playback_info=lambda: info,
                                                  get_timeline_properties=lambda: timeline)
    props = SimpleNamespace(title="First", artist="", track_number=1)

    first = source.readback("selection", props)
    assert first.position_ms == 20_000
    for elapsed in range(1, 5):
        now[0] += 1
        timeline.last_updated_time += timedelta(seconds=1)
        item = source.readback("selection", props)
        assert item.timeline_key == first.timeline_key
        assert item.position_ms == 20_000 + 1_500 * elapsed


def test_system_fallback_keeps_advancing_when_clock_reaches_same_future_stamp(monkeypatch):
    elapsed = [0]

    class WallClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2025, 1, 1, tzinfo=tz) + timedelta(seconds=elapsed[0])

    monkeypatch.setattr(media_sources, "datetime", WallClock)
    monkeypatch.setattr(media_sources, "monotonic", lambda: 100 + elapsed[0])
    timeline = SimpleNamespace(start_time=timedelta(), end_time=timedelta(minutes=2),
                               position=timedelta(seconds=20),
                               last_updated_time=WallClock.now(timezone.utc) + timedelta(seconds=2))
    info = SimpleNamespace(playback_status=SimpleNamespace(name="PLAYING"), playback_rate=1.5)
    source = SystemMedia()
    source.sessions["selection"] = SimpleNamespace(get_playback_info=lambda: info,
                                                  get_timeline_properties=lambda: timeline)
    props = SimpleNamespace(title="First", artist="", track_number=1)

    anchor = source.readback("selection", props)
    assert anchor.position_ms == 20_000
    for offset, expected in [(1, 21_500), (2, 23_000), (3, 24_500)]:
        elapsed[0] = offset
        item = source.readback("selection", props)
        assert item.timeline_key == anchor.timeline_key
        assert item.position_ms == expected


def test_system_valid_timestamp_and_unchanged_timestamp_after_seek(monkeypatch):
    now = [100]
    monkeypatch.setattr(media_sources, "monotonic", lambda: now[0])
    timeline = SimpleNamespace(start_time=timedelta(), end_time=timedelta(minutes=2),
                               position=timedelta(seconds=20),
                               last_updated_time=datetime.now(timezone.utc) - timedelta(seconds=5))
    info = SimpleNamespace(playback_status=SimpleNamespace(name="PLAYING"), playback_rate=1.5)
    source = SystemMedia()
    source.sessions["selection"] = SimpleNamespace(get_playback_info=lambda: info,
                                                  get_timeline_properties=lambda: timeline)
    props = SimpleNamespace(title="First", artist="", track_number=1)
    assert source.readback("selection", props).position_ms >= 27_500
    timeline.position = timedelta(seconds=40)
    assert source.readback("selection", props).position_ms == 40_000
    now[0] += 4
    assert source.readback("selection", props).position_ms == 46_000


def test_system_distinguishes_empty_readback_from_disappeared_session():
    source = SystemMedia()

    async def properties():
        return None

    session = SimpleNamespace(try_get_media_properties_async=properties)
    source.sessions["selection"] = session
    live = [session]
    source.manager = SimpleNamespace(get_sessions=lambda: live)

    async def run():
        with pytest.raises(RuntimeError, match="system_media_unavailable"):
            await source._snapshot("selection", None)
        live.clear()
        assert await source._snapshot("selection", None) is None

    asyncio.run(run())


def test_shared_media_http_uses_existing_authenticated_transport(monkeypatch):
    from companion_desktop.client import device_backend

    sent = []

    class CaptureTransport:
        def __init__(self, endpoint, credential, *, timeout):
            self.endpoint = endpoint
            assert credential == "synthetic"

        async def request(self, body, *, before_send=None):
            if before_send is not None:
                assert before_send(True)
            sent.append((self.endpoint, json.loads(body)))
            return {"state": {"status": "idle", "seq": -1, "media_id": None}, "reaction": None}

    monkeypatch.setattr(device_backend, "HttpTransport", CaptureTransport)
    backend = SimpleNamespace(base="http://127.0.0.1", api="/desktop", key="synthetic", media_transport=None)
    async def run():
        request = device_backend.DeviceBackend._shared_media_request
        await request(backend, "status", REF, {})
        payload = {"media_id": "0" * 32, "seq": 7, "reason": "pause", "image": "A" * 106_668}
        await request(backend, "glance", REF, payload, before_send=lambda _: True)
        with pytest.raises(ProtocolError, match="invalid_request"):
            await request(backend, "comment", REF, {"cue": "A" * 8192})
        with pytest.raises(ProtocolError, match="invalid_request"):
            await request(backend, "glance", REF, {**payload, "image": "A" * (128 * 1024)}, before_send=lambda _: True)
        backend.base = "http://192.0.2.1"
        with pytest.raises(ProtocolError, match="glance_unavailable"):
            await request(backend, "glance", REF, payload, before_send=lambda _: True)
        return payload

    payload = asyncio.run(run())
    assert sent == [("http://127.0.0.1/desktop/shared-media",
                     {"operation": "status", "session": REF, "payload": {}}),
                    ("http://127.0.0.1/desktop/shared-media/glance",
                     {"operation": "glance", "session": REF, "payload": payload})]


def test_shared_media_sync_logs_only_operation_seq_http_and_ack_category(qapp, caplog, monkeypatch, tmp_path):
    from companion_desktop.client import device_backend
    from companion_desktop.session import client

    file_path = str(tmp_path / "local-audio.wav")
    credential = "fixture-" + tmp_path.name
    title = "Synthetic media title"
    private_reason = f"{file_path} {credential} {title}"

    def open_request(request, *, timeout):
        assert request.get_header("Authorization") == "Bearer " + credential
        wire = json.loads(request.data)
        operation, payload = wire["operation"], wire["payload"]
        if operation == "stop":
            raise HTTPError(request.full_url, 503, private_reason, {}, None)
        if operation == "update":
            body = {"status": "error", "reason": private_reason}
        else:
            body = {"status": "ok", "data": {
                "state": {"media_id": payload["media_id"], "seq": payload["seq"], "status": "playing"},
                "reaction": None, "private_field": private_reason,
            }}
        response = BytesIO(json.dumps(body).encode())
        response.getcode = lambda: 200
        return response

    monkeypatch.setattr(client, "build_opener", lambda *_: SimpleNamespace(open=open_request))
    backend = SimpleNamespace(base="http://127.0.0.1", api="/desktop", key=credential, media_transport=None)

    async def request(operation, ref, payload):
        return await device_backend.DeviceBackend._shared_media_request(backend, operation, ref, payload)

    async def run():
        media = shared_media.SharedMedia(asyncio.get_running_loop(), request, lambda: REF)
        media._adopt_session(REF)
        snapshot = {"kind": "music", "source": "local_player", "status": "playing", "title": title}
        payload = {"seq": 0, "media_id": "fixture-media", "media": snapshot}
        assert await media._sync_ack("start", REF, payload)
        with pytest.raises(ProtocolError):
            await media._sync_ack("update", REF, {**payload, "seq": 1})
        with pytest.raises(ConnectionError):
            await media._sync_ack("stop", REF, {**payload, "seq": 2})
        await media.close()

    with caplog.at_level("INFO"):
        asyncio.run(run())
    assert [record.message for record in caplog.records if record.message.startswith("shared_media ")] == [
        "shared_media operation=start seq=0 http=2xx",
        "shared_media operation=start seq=0 ack=ok",
        "shared_media operation=update seq=1 http=2xx",
        "shared_media operation=update seq=1 error=protocol_error",
        "shared_media operation=stop seq=2 http=5xx",
        "shared_media operation=stop seq=2 error=connection_lost",
    ]
    assert all(value not in caplog.text for value in (file_path, credential, title, "fixture-media", "private_field"))


def test_controller_presents_without_chat_and_drops_late_synthesis(qapp, prefs, monkeypatch):
    from companion_desktop.client.controller import Controller
    from companion_desktop.ui.paint import Character
    from fakes import FakeBackend, FakePlayer, FakeSubtitles

    class Device(FakeBackend):
        connection = pyqtSignal(object)
        permissions_changed = pyqtSignal(object)
        voice_revoked = pyqtSignal()
        utterance_cancelled = pyqtSignal(str)
        pcm = pyqtSignal(int, object)
        pcm_lost = pyqtSignal(int, object)
        avatar = None
        can_speak = True

    monkeypatch.setattr(shared_media, "LocalPlayer", LocalSource)

    async def run():
        backend = Device()
        backend.shared_media = shared_media.SharedMedia(asyncio.get_running_loop(), MediaHost(), lambda: REF)
        player, subtitles = FakePlayer(), FakeSubtitles()
        prefs.set("voice_enabled", True)
        controller = Controller(Character("Test"), "Test", prefs, backend, player=player,
                                subtitles=subtitles, device=True)
        media = controller.shared_media
        try:
            assert not media._frame_glance
            prefs.set("together_frame_glance", True)
            assert media._frame_glance
            assert media.start("local_player", "music")
            assert not media.local_player.frame_sampling
            await settle()
            assert backend.speech == [(["Listen!"], 0, 0)]
            assert backend.chats == [] and controller.active_turn is None
            backend.audio.emit(0, "first", 0, "Listen!", b"", False)
            player.play_next()
            assert subtitles.states[-1] == ("speaking", "Listen!")
            media.seek_local(15_000)
            assert not player.active and subtitles.states[-1][0] == "interrupted"
            backend.audio.emit(0, "late", 0, "Listen!", b"", False)
            assert not player.active
        finally:
            await media.close()
            controller.quitting = True
            controller.panel.close()

    asyncio.run(run())
