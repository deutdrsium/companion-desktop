import ctypes
import subprocess
import sys
from threading import Event, current_thread
from unittest.mock import Mock

import pytest
from PyQt5.QtWidgets import QApplication

from companion_desktop.client import config, connection, launcher
from companion_desktop.client.launcher import Launch, WindowsProcess, parse_args, posix_pid_alive
from companion_desktop.ui.paint import Character
from companion_desktop.ui.tray import Tray


@pytest.mark.parametrize(("platform", "override", "expected"), [
    ("win32", None, "windowsmediafoundation"),
    ("win32", "directshow", "directshow"),
    ("linux", None, None),
])
def test_launcher_sets_multimedia_backend_before_qapplication(monkeypatch, platform, override, expected):
    variable = "QT_MULTIMEDIA_PREFERRED_PLUGINS"
    monkeypatch.delenv(variable, raising=False)
    if override is not None:
        monkeypatch.setenv(variable, override)
    monkeypatch.setattr(launcher.sys, "platform", platform)
    monkeypatch.setattr(launcher, "QGuiApplication", Mock())

    class ApplicationCreated(Exception):
        pass

    def create(_):
        assert launcher.os.environ.get(variable) == expected
        raise ApplicationCreated

    monkeypatch.setattr(launcher, "QApplication", Mock(side_effect=create))
    with pytest.raises(ApplicationCreated):
        launcher.main([])


def test_exit_with_pid_is_optional():
    assert parse_args([]).exit_with_pid is None
    assert parse_args(["--steam-autostart", "--exit-with-pid", "123"]).exit_with_pid == 123
    assert parse_args(["--exit-with-pid", "4294967295"]).exit_with_pid == 4294967295


@pytest.mark.parametrize("value", ["0", "-4", "1.5", "abc", "", "1_23", "4294967296", "+123", " 123",
                                  "123 ", "１２３"])
def test_exit_with_pid_rejects_invalid_values(value):
    with pytest.raises(SystemExit) as error:
        parse_args(["--exit-with-pid", value])
    assert error.value.code == 2


def test_pid_probe_detects_real_process_exit():
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read(); sys.exit(259)"],
                          stdin=subprocess.PIPE) as process:
        tracked = WindowsProcess(process.pid) if sys.platform == "win32" else None
        probe = tracked.is_alive if tracked else lambda: posix_pid_alive(process.pid)
        try:
            assert probe()
            process.stdin.close()
            process.wait(timeout=3)
            assert not probe()
        finally:
            if tracked:
                tracked.close()


def test_windows_watchdog_tracks_original_handle_after_pid_reuse(qapp, monkeypatch):
    original, replacement = 0x123456789, 0x223456789
    kernel = Mock()
    kernel.OpenProcess.side_effect = [original, replacement]
    states = {original: 258, replacement: 258}
    kernel.WaitForSingleObject.side_effect = lambda handle, _timeout: states[handle]
    monkeypatch.setattr(ctypes, "WinDLL", Mock(return_value=kernel), raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    quit_app = Mock()
    monkeypatch.setattr(QApplication, "quit", quit_app)
    launch = Launch(parse_args(["--exit-with-pid", "123"]))
    try:
        assert launch.start_watchdog()
        launch.pid_timer.timeout.emit()
        quit_app.assert_not_called()

        states[original] = 0
        launch.pid_timer.timeout.emit()
        quit_app.assert_called_once_with()
        assert not launch.pid_timer.isActive()
    finally:
        launch.shutdown()
    kernel.OpenProcess.assert_called_once_with(0x101000, False, 123)
    assert all(call.args == (original, 0) for call in kernel.WaitForSingleObject.call_args_list)
    kernel.CloseHandle.assert_called_once_with(original)


@pytest.mark.parametrize(("error", "alive"), [(5, True), (87, False)])
def test_windows_probe_treats_inaccessible_process_as_unknown(monkeypatch, error, alive):
    kernel = Mock()
    kernel.OpenProcess.return_value = None
    monkeypatch.setattr(ctypes, "WinDLL", Mock(return_value=kernel), raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: error, raising=False)
    process = WindowsProcess(123)
    try:
        assert process.is_alive() is alive
    finally:
        process.close()
    kernel.WaitForSingleObject.assert_not_called()
    kernel.CloseHandle.assert_not_called()


def test_dead_pid_skips_startup(qapp):
    probe = Mock(return_value=False)
    launch = Launch(parse_args(["--exit-with-pid", "123"]), pid_probe=probe)
    assert not launch.start_watchdog()
    assert launch.pid_timer is None
    probe.assert_called_once_with(123)


def test_pid_exit_on_launch_card_closes_pending_tunnel(qapp, monkeypatch):
    class Process:
        def poll(self):
            return -1 if terminated.is_set() else None

        def terminate(self):
            terminated.set()

    listening, release, terminated = Event(), Event(), Event()
    threads = []

    def delayed_listening(_port):
        threads.append(current_thread())
        listening.set()
        return release.wait(5)

    monkeypatch.setattr(connection, "_listening", delayed_listening)
    monkeypatch.setattr(connection.subprocess, "Popen", Mock(return_value=Process()))
    monkeypatch.setattr(config, "api_key", Mock(return_value="synthetic"))
    quit_app = Mock()
    monkeypatch.setattr(QApplication, "quit", quit_app)
    probe = Mock(return_value=True)
    launch = Launch(parse_args(["--no-helpers", "--exit-with-pid", "123"]), pid_probe=probe)
    cfg = {**config.DEFAULTS, "server": {"ssh_target": "server.example", "api_path": "/desktop"},
           "account": {"username": "demo", "session_id": "demo"}}
    try:
        assert launch.start_watchdog()
        launch.begin(cfg, Character("Demo"))
        assert listening.wait(3)
        assert launch.card.isVisible() and launch.controller is None and launch.pid_timer.isActive()
        launch.pid_timer.timeout.emit()
        quit_app.assert_not_called()
        probe.return_value = False
        launch.pid_timer.timeout.emit()
        quit_app.assert_called_once_with()
    finally:
        launch.shutdown()
        release.set()
        for thread in threads:
            thread.join(timeout=3)
    assert launch.link.closed and terminated.is_set()
    assert not launch.card.isVisible() and not launch.pid_timer.isActive()


def test_manual_launch_keeps_close_to_tray(ctl, monkeypatch):
    probe = Mock(return_value=False)
    launch = Launch(parse_args([]), pid_probe=probe)
    launch.controller = ctl
    assert launch.start_watchdog() and launch.pid_timer is None
    probe.assert_not_called()

    ctl.prefs.set("close_to_tray", True)
    ctl.prefs.set("tray_hint_shown", True)
    ctl.attach_tray(Tray(ctl.character, ctl.title, ctl.state))
    monkeypatch.setattr(ctl.tray.icon, "isVisible", lambda: True)
    try:
        ctl.panel.show()
        assert ctl.panel.close() is False
        assert ctl.panel.isHidden() and not ctl.quitting
        assert not any(isinstance(call, tuple) and call[0] == "close" for call in ctl.backend.calls)
    finally:
        ctl.tray.hide()
