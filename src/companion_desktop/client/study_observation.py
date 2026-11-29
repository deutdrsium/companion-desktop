"""Ephemeral, text-only study observation."""

import asyncio
from os import getpid
import re
import sys
from unicodedata import category, normalize
from uuid import uuid4

from PyQt5.QtCore import QObject, QTimer, Qt, pyqtSignal

from ..contracts.wire import ProtocolError
from .protocol import desktop_locked, vts_running
from .study_together import REQUEST_TIMEOUT


NUDGE_INTERVAL = 900
SAMPLE_INTERVAL = 5
GUARD_INTERVAL_MS = 250
LOCKED_NOTICE = "系统已锁屏，学习观察已自动暂停"
SENSITIVE = re.compile(
    r"(?<![a-z0-9])(?:1password|bitwarden(?:portable)?|keepass(?:xc|2)?|lastpass|dashlane|roboform|nordpass|enpass|"
    r"bank(?:ing)?|payments?|paypal|alipay|venmo|stripe|revolut|wise|zelle|"
    r"wechat(?:work|appex)?|weixin|wxwork|qq(?:nt)?|telegram(?:desktop)?|discord(?:ptb|canary)?|"
    r"slack|whatsapp|signal|messenger|teams|ms-teams|skype|line|element|incognito|inprivate|"
    r"direct[\s_-]+messages?|private[\s_-]+(?:browsing|window|mode|tab|messages?))(?![a-z0-9])|"
    r"密码管理|银行|网银|支付|付款|微信|无痕|隐私浏览|私密浏览|隐身窗口|私聊|聊天记录"
)
BROWSERS = {
    "chrome", "chromium", "msedge", "firefox", "brave", "vivaldi", "opera", "opera gx",
    "iexplore", "waterfox", "librewolf", "tor browser", "arc", "browser", "zen", "safari",
    "google chrome", "microsoft edge", "mozilla firefox", "sogouexplorer", "360chrome", "qqbrowser",
}
APP_CATEGORIES = {
    "code": "coding", "code - insiders": "coding", "devenv": "coding", "cursor": "coding",
    "pycharm64": "coding", "idea64": "coding", "eclipse": "coding",
    "acrord32": "reading", "acrobat": "reading", "sumatrapdf": "reading", "kindle": "reading",
    "winword": "writing", "notepad": "writing", "notepad++": "writing", "obsidian": "writing",
}
PRIVATE_TEXT = re.compile(
    r"""(?ix)
    (?:\b[a-z][\w+.-]*://|(?<!\w)//(?=[a-z0-9])|
       \b(?:https?|about|blob|data|file|javascript|mailto|tel|urn):)[^\s<>"']*
    |[\w.+%+-]+@[\w.-]+
    |\b(?:(?:[\w-]+\.)+[a-z]{2,63}|(?:\d{1,3}\.){3}\d{1,3}|localhost(?=[:/]))(?::\d+)?(?:[/\?#][^\s<>"']*)?
    |(?:\b[a-z]:\\|\\\\)[^\s<>"']+
    |(?<![a-z0-9])(?:bearer|token|secret|password|api[_ -]?key|authorization)(?:\s*[:=]\s*|\s+)
       ["']?[\w./+=-]+
    |\b(?:gh[pousr]_|github_pat_|sk-(?:proj-)?|xox[baprs]-)[\w-]+
    |\d(?:[\s().-]*\d){5,}
    |(?<![a-z0-9_])[a-z0-9_+/-]{20,}={0,2}(?![a-z0-9_])
    """
)


def _normalized(text):
    return _without_controls(normalize("NFKC", text))


def _without_controls(text):
    return "".join(char for char in text if category(char) not in {"Cc", "Cf", "Cs"})


def summarize_window(app_name, window_title):
    app_name = _normalized(app_name).strip()
    if app_name.casefold().endswith(".exe"):
        app_name = app_name[:-4]
    window_title = _normalized(window_title)
    redacted = (app_name.casefold() in BROWSERS
                or bool(SENSITIVE.search(f"{app_name} {window_title}".casefold())))
    if redacted:
        return {"app_name": "", "window_title": "", "category": "redacted", "redacted": True}
    return {"app_name": PRIVATE_TEXT.sub("…", app_name).strip()[:64],
            "window_title": PRIVATE_TEXT.sub("…", window_title).strip()[:120],
            "category": APP_CATEGORIES.get(app_name.casefold(), "other"), "redacted": False}


def foreground_window():
    if sys.platform != "win32":
        return None
    from ctypes import WinDLL, byref, create_unicode_buffer, wintypes

    import psutil

    try:
        user32 = WinDLL("user32")
        user32.GetForegroundWindow.restype = wintypes.HWND
        handle = user32.GetForegroundWindow()
        if not handle:
            return None
        window = wintypes.HWND(handle)
        pid = wintypes.DWORD()
        if not user32.GetWindowThreadProcessId(window, byref(pid)) or pid.value in (0, getpid()):
            return None
        app_name = psutil.Process(pid.value).name()
        title = create_unicode_buffer(4096)
        length = user32.GetWindowTextW(window, title, len(title))
        if 0 < length < len(title) - 1 and user32.GetForegroundWindow() == handle:
            return app_name, title.value
    except (OSError, psutil.Error):
        pass
    return None


def input_idle():
    if sys.platform != "win32":
        return False
    from ctypes import Structure, WinDLL, byref, sizeof, wintypes

    class LastInput(Structure):
        _fields_ = [("size", wintypes.UINT), ("tick", wintypes.DWORD)]

    try:
        last = LastInput(sizeof(LastInput), 0)
        user32, kernel32 = WinDLL("user32"), WinDLL("kernel32")
        kernel32.GetTickCount.restype = wintypes.DWORD
        return bool(user32.GetLastInputInfo(byref(last))) and (kernel32.GetTickCount() - last.tick) % 2**32 >= 1500
    except OSError:
        return False


class StudyObservation(QObject):
    notice = pyqtSignal(str)
    nudge = pyqtSignal(object, str)
    cancelled = pyqtSignal()

    def __init__(self, study, authorized, parent=None, *, sample=foreground_window,
                 locked=desktop_locked, running=vts_running, idle=input_idle):
        super().__init__(parent)
        self.study, self._authorized = study, authorized
        self._sample, self._locked, self._running, self._idle = sample, locked, running, idle
        self.ready = lambda: False
        self.enabled = False
        self.focus_seconds = 0
        self._session = self._task = self._attempted_at = self._sampled_at = None
        self._started_at = None
        self._locked_notice = self._focused = self._presented = self._rejected = False
        self.timer = QTimer(self, interval=GUARD_INTERVAL_MS, timerType=Qt.PreciseTimer)
        self.timer.timeout.connect(self.tick)
        study.changed.connect(self.session_changed)

    def set_enabled(self, enabled):
        self.enabled = bool(enabled and self.study.enabled)
        if not self.enabled:
            self.focus_seconds = 0
        self.session_changed()

    def session_changed(self):
        session = self.study.session if self.study.state == "active" else None
        if self._session is not session:
            self._session = session
            self.focus_seconds = 0
            self._started_at = self._attempted_at = self._sampled_at = None
            self._focused = self._rejected = False
            self.interrupt()
        if not self._active(session):
            self.timer.stop()
            self._started_at = self._sampled_at = None
            self._focused = self._locked_notice = False
            self.interrupt()
        elif not self.timer.isActive():
            self._started_at = self.study.clock()
            self.timer.start()
            self.tick()

    def _active(self, session):
        return (self.enabled and session is not None and self.study.is_active(session)
                and self._authorized() and not self._rejected)

    def allows(self, session, *, check_running=True):
        return (self._active(session) and self.ready() and not self._locked()
                and self._idle() and (not check_running or self._running()))

    def interrupt(self):
        if self._task is not None:
            task, self._task = self._task, None
            task.cancel()
        if self._presented:
            self._presented = False
            self.cancelled.emit()

    def tick(self):
        session = self._session
        if not self._active(session):
            self.session_changed()
            return
        if self._locked():
            self.interrupt()
            self._sampled_at = None
            if not self._locked_notice:
                self._locked_notice = True
                self.notice.emit(LOCKED_NOTICE)
            return
        self._locked_notice = False
        if not self._running():
            self.interrupt()
            self._sampled_at = None
            return
        idle = self.ready() and self._idle()
        if not idle:
            self.interrupt()
        now = self.study.clock()
        if self._sampled_at is not None and now - self._sampled_at < SAMPLE_INTERVAL:
            return
        window = self._sample()
        observation = summarize_window(*window) if window else None
        if self._sampled_at is not None and self._focused:
            self.focus_seconds += min(SAMPLE_INTERVAL, now - self._sampled_at)
        self._sampled_at = now
        self._focused = observation is not None and not observation["redacted"]
        if (not idle or observation is None or self._task is not None or now - self._started_at < NUDGE_INTERVAL
                or (self._attempted_at is not None and now - self._attempted_at < NUDGE_INTERVAL)):
            return
        observation["focus_seconds"] = int(self.focus_seconds)
        self._task = self.study.loop.create_task(self._observe(session, observation))

    async def _observe(self, session, observation):
        task = asyncio.current_task()
        nudge_id = uuid4().hex
        payload = {"session": dict(session.binding), "study_id": session.study_session_id,
                   "revision": session.revision, "nudge_id": nudge_id, "observation": observation,
                   "request_nudge": not observation["redacted"]}

        def current(_):
            return self._task is task and self.allows(session)

        try:
            if not current(True):
                return
            self._attempted_at = self.study.clock()
            response = await asyncio.wait_for(
                session.request("observe", payload, before_send=current), REQUEST_TIMEOUT)
            if (current(True) and isinstance(response, dict) and response.get("ok") is True
                    and response.get("study_id") == session.study_session_id and response.get("nudge_id") == nudge_id):
                self._attempted_at = self.study.clock()
                nudge = response.get("nudge")
                if (payload["request_nudge"] and response.get("action") == "nudge" and isinstance(nudge, dict)
                        and nudge.get("nudge_id") == nudge_id and isinstance(nudge.get("text"), str)
                        and (text := _without_controls(nudge["text"]).strip()) and len(text) <= 120):
                    self._task = None
                    self._presented = True
                    self.nudge.emit(session, text)
        except ProtocolError as error:
            if self._task is task and str(error) in {"unauthorized", "unsupported_protocol", "stale_session"}:
                self._rejected = True
                self.session_changed()
        except (ConnectionError, TimeoutError, asyncio.TimeoutError):
            pass
        finally:
            if self._task is task:
                self._task = None
