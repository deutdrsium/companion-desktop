import os
import subprocess
import sys
from threading import Event, current_thread
from unittest.mock import Mock

import pytest
from PyQt5.QtWidgets import QApplication

from companion_desktop.client import config, connection
from companion_desktop.client.launcher import Launch, parse_args, pid_alive
from companion_desktop.ui.paint import Character
from companion_desktop.ui.tray import Tray


def test_exit_with_pid_is_optional():
    assert parse_args([]).exit_with_pid is None
    assert parse_args(["--steam-autostart", "--exit-with-pid", "123"]).exit_with_pid == 123


@pytest.mark.parametrize("value", ["0", "-4", "1.5", "abc", ""])
def test_exit_with_pid_rejects_invalid_values(value):
    with pytest.raises(SystemExit) as error:
        parse_args(["--exit-with-pid", value])
    assert error.value.code == 2


def test_pid_probe_detects_real_process_exit():
    assert pid_alive(os.getpid())
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read(); sys.exit(259)"],
                          stdin=subprocess.PIPE) as process:
        assert pid_alive(process.pid)
        process.stdin.close()
        process.wait(timeout=3)
        assert not pid_alive(process.pid)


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
