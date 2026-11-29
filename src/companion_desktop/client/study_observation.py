"""Ephemeral, text-only study observation."""

import asyncio
from os import getpid
import re
import sys
from unicodedata import category, normalize
from uuid import uuid4

from PyQt5.QtCore import QObject, QTimer, Qt, pyqtSignal

from ..contracts.wire import ProtocolError, uint, utterance
from .protocol import desktop_locked, vts_running
from .study_together import REQUEST_TIMEOUT


NUDGE_INTERVAL = 900
SAMPLE_INTERVAL = 5
GUARD_INTERVAL_MS = 250
LOCKED_NOTICE = "系统已锁屏，学习观察已自动暂停"
OBSERVATION_STOP_REASONS = {
    "disabled", "study_disabled", "study_nudges_disabled", "unauthorized", "unsupported",
    "not_supported", "unsupported_protocol", "unsupported_operation", "unsupported_action",
    "unknown_operation", "unknown_action", "unsupported_endpoint", "not_implemented",
    "stale_session", "stale_study_session", "stale_revision", "ended", "yielded",
}
SENSITIVE = re.compile(
    r"(?<![a-z0-9])(?:1password|bitwarden(?:portable)?|keepass(?:xc|2)?|lastpass|dashlane|"
    r"roboform|nordpass|enpass|icloud[\s_-]*passwords?|proton[\s_-]*pass|"
    r"bank(?:ing)?|payments?|paypal|alipay|venmo|stripe|revolut|wise|zelle|"
    r"wechat(?:work|appex)?|weixin|wxwork|qq(?:nt)?|telegram(?:desktop)?|discord(?:ptb|canary)?|"
    r"slack|whatsapp(?:beta)?|signal|messenger|teams|ms-teams|skype|line|zalo(?:pc)?|kakaotalk|"
    r"feishu|lark|dingtalk|element|incognito|inprivate|otp|"
    r"direct[\s_-]+messages?|private[\s_-]+(?:browsing|window|mode|tab|messages?))(?![a-z0-9])|"
    r"银行|銀行|账户|帳戶|余额|餘額|密码|密碼|支付|付款|转账|轉帳|网银|網銀|钱包|錢包|验证码|驗證碼|"
    r"微信|飞书|飛書|钉钉|釘釘|无痕|無痕|隐私浏览|隱私瀏覽|私密浏览|私密瀏覽|隐身窗口|隱身視窗|私聊|聊天记录|聊天記錄"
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
REDACTED_WINDOW = {"app_name": "", "window_title": "", "category": "redacted", "redacted": True}
QUOTE_PAIRS = ('""', "''", "「」", "『』", "“”", "‘’", "《》", "〈〉", "«»", "‹›", "【】", "<>")
QUOTE_START = re.escape("".join(opener for opener, _ in QUOTE_PAIRS))
QUOTE_END = re.escape("".join(closer for _, closer in QUOTE_PAIRS))
QUOTED_VALUE = "|".join(
    rf"{opener}(?:\\.|[^{closer}\\])*(?:{closer}|\\?$)"
    for opener, closer in (tuple(map(re.escape, pair)) for pair in QUOTE_PAIRS)
)
SECRET_VALUE = rf"(?:{QUOTED_VALUE}|[^\s;,|{QUOTE_START}{QUOTE_END}]+)"
CREDENTIAL_SEPARATOR = rf"[{QUOTE_END}]?(?:\s*[:=]\s*|\s+)"
COOKIE_PAIR = rf"[\w.-]+=\s*{SECRET_VALUE}"
CREDENTIALS = re.compile(
    rf"""(?ix)
    (?<![a-z0-9])[{QUOTE_START}]?
    (?:(?:set-)?cookie{CREDENTIAL_SEPARATOR}(?:{COOKIE_PAIR}(?:\s*;\s*{COOKIE_PAIR})*|{SECRET_VALUE})
      |(?:(?:access|refresh|id|auth|session|csrf)[_ -]?)?
       (?:token|secret|password|passwd|api[_ -]?key|authorization|auth|bearer|session(?:[_ -]?id)?)
       {CREDENTIAL_SEPARATOR}(?:(?:bearer|basic)\s+)?{SECRET_VALUE})
    """
)
PRIVATE_TEXT = re.compile(
    r"""(?ix)
    (?:\b[a-z][\w+.-]*://|(?<!\w)//(?=[a-z0-9\[])|
       \b(?:https?|about|blob|data|file|javascript|mailto|tel|urn):)[^\s<>"']*
    |[\w.+%+-]+@[\w.-]+
    |(?<![a-z0-9:])
       (?:\[(?=[0-9a-f:.]*:)[0-9a-f:.]+(?:%[\w.~%-]+)?\](?::\d+)?
          |(?=[0-9a-f:.]*:[0-9a-f:.]*:)[0-9a-f:]+(?:\.\d{1,3}\.\d{1,3}\.\d{1,3})?(?:%[\w.~%-]+)?)
       (?:[/\?#][^\s<>"']*)?(?![a-f0-9:])
    |\b(?:(?:[\w-]+\.)+[a-z]{2,63}|(?:\d{1,3}\.){3}\d{1,3}|localhost(?=[:/]))(?::\d+)?(?:[/\?#][^\s<>"']*)?
    |(?:\b[a-z]:\\|\\\\)[^\s<>"']+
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
        return REDACTED_WINDOW.copy()
    return {"app_name": _mask_private_text(app_name)[:64],
            "window_title": _mask_private_text(window_title)[:120],
            "category": APP_CATEGORIES.get(app_name.casefold(), "other"), "redacted": False}


def _mask_private_text(text):
    return PRIVATE_TEXT.sub("…", CREDENTIALS.sub("…", text)).strip()


def _nudge_text(nudge, nudge_id):
    if not isinstance(nudge, dict) or nudge.get("nudge_id") != nudge_id:
        return None
    segments = nudge.get("segments")
    if not isinstance(segments, list) or not segments:
        return None
    for segment in segments:
        if (not utterance(segment) or segment["turn_id"] != nudge_id or segment["utterance_id"] != nudge_id
                or not _short_text(segment["text"])):
            return None
    if len({segment["segment_id"] for segment in segments}) != len(segments):
        return None
    text = nudge.get("text")
    return text.strip() if _short_text(text) else None


def _short_text(text):
    return isinstance(text, str) and 0 < len(text) <= 120 and bool(text.strip()) and text == _without_controls(text)


def _check_observe_error(response):
    for field in ("error", "reason", "message", "status"):
        error = response.get(field)
        if isinstance(error, str):
            code = re.sub(r"[\s-]+", "_", error.strip().rstrip(".").casefold())
            if code in OBSERVATION_STOP_REASONS:
                raise ProtocolError(code)
    if response.get("status") == "error":
        raise ProtocolError("unsupported_protocol")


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
        self.presenting = lambda: False
        self.enabled = False
        self._session = self._task = self._clear_task = None
        self._observe_seq = 0
        self._next_eligible_at = float("-inf")
        self._presented = self._rejected = self._may_have_summary = False
        self._reset_samples()
        self.timer = QTimer(self, interval=GUARD_INTERVAL_MS, timerType=Qt.PreciseTimer)
        self.timer.timeout.connect(self.tick)
        study.changed.connect(self.session_changed)

    def set_enabled(self, enabled):
        enabled = bool(enabled and self.study.enabled)
        session = self._session
        should_clear = (self.enabled and not enabled and self._may_have_summary
                        and self._session_available(session))
        self.enabled = enabled
        self.session_changed()
        if should_clear and self._clear_task is None:
            observation = {**REDACTED_WINDOW, "focus_seconds": 0}
            self._clear_task = self.study.loop.create_task(self._observe(session, observation, clearing=True))

    def session_changed(self):
        session = self.study.session if self.study.state == "active" else None
        if self._session is not session:
            self._session = session
            self._observe_seq = 0
            self._reset_samples()
            self._next_eligible_at = float("-inf")
            self._rejected = self._may_have_summary = False
            self.interrupt()
        if self._clear_task is not None and not self._session_available(session):
            task, self._clear_task = self._clear_task, None
            task.cancel()
        if not self._active(session):
            self.timer.stop()
            self._reset_samples()
            self.interrupt()
        elif self._started_at is None:
            self._started_at = self.study.clock()
            self.timer.start()
            self.tick()

    def _reset_samples(self):
        self.focus_seconds = 0
        self._started_at = self._sampled_at = None
        self._focused = self._locked_notice = False

    def _active(self, session):
        return self.enabled and self._session_available(session)

    def _session_available(self, session):
        return (session is not None and self._session is session and self.study.is_active(session)
                and not self._rejected and self._authorized() and not self.study.loop.is_closed())

    def _ready(self, session):
        return self._active(session) and self.ready() and not self._locked() and self._idle() and self._running()

    def _foreground(self):
        window = self._sample()
        return summarize_window(*window) if window else None

    def allows(self, session):
        if not self._ready(session):
            return False
        observation = self._foreground()
        return observation is not None and not observation["redacted"]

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
        sample_due = self._sampled_at is None or now - self._sampled_at >= SAMPLE_INTERVAL
        if not (sample_due or self.presenting() or (self._task is not None and self._focused)):
            return
        observation = self._foreground()
        focused = observation is not None and not observation["redacted"]
        if not focused and (self._focused or self._presented):
            self.interrupt()
        if not sample_due:
            self._focused = self._focused and focused
            return
        if self._sampled_at is not None and self._focused:
            self.focus_seconds += min(SAMPLE_INTERVAL, now - self._sampled_at)
        self._sampled_at = now
        self._focused = focused
        if (not idle or observation is None or self._task is not None or self._clear_task is not None
                or now - self._started_at < NUDGE_INTERVAL or now < self._next_eligible_at):
            return
        observation["focus_seconds"] = int(self.focus_seconds)
        self._task = self.study.loop.create_task(self._observe(session, observation))

    async def _observe(self, session, observation, *, clearing=False):
        task = asyncio.current_task()
        self._observe_seq += 1
        nudge_id = uuid4().hex
        payload = {"session": dict(session.binding), "study_id": session.study_session_id,
                   "revision": session.revision, "nudge_id": nudge_id, "observation_seq": self._observe_seq,
                   "observation": observation, "request_nudge": not observation["redacted"]}

        def pending():
            return task is (self._clear_task if clearing else self._task)

        def current(writing_body):
            if not pending():
                return False
            if clearing:
                return self._session_available(session)
            if not payload["request_nudge"]:
                return self._ready(session)
            if not self.allows(session):
                return False
            if writing_body:
                self._may_have_summary = True
            return True

        rejected = False
        try:
            if not current(False):
                return
            if not clearing:
                self._next_eligible_at = self.study.clock() + NUDGE_INTERVAL
            response = await asyncio.wait_for(
                session.request("observe", payload, before_send=current), REQUEST_TIMEOUT)
            if not pending() or not self._session_available(session) or not isinstance(response, dict):
                return
            if response.get("ok") is not True:
                _check_observe_error(response)
                return
            if response.get("study_id") != session.study_session_id or response.get("nudge_id") != nudge_id:
                return
            reason = response.get("reason")
            if isinstance(reason, str) and reason in OBSERVATION_STOP_REASONS:
                raise ProtocolError(reason)
            if observation["redacted"] and reason == "redacted":
                self._may_have_summary = False
            if clearing:
                return
            wait = response.get("next_eligible_in_seconds")
            delay = max(NUDGE_INTERVAL, min(wait, 2**53 - 1)) if uint(wait) else NUDGE_INTERVAL
            self._next_eligible_at = self.study.clock() + delay
            if not payload["request_nudge"] or response.get("action") != "nudge":
                return
            text = _nudge_text(response.get("nudge"), nudge_id)
            if text and current(False):
                self._task = None
                self._presented = True
                self.nudge.emit(session, text)
        except ProtocolError as error:
            rejected = pending() and str(error) in OBSERVATION_STOP_REASONS
        except (ConnectionError, TimeoutError, asyncio.TimeoutError):
            pass
        finally:
            if self._clear_task is task:
                self._clear_task = None
            if self._task is task:
                self._task = None
            if rejected:
                self._rejected = True
                self.session_changed()
