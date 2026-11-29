"""Short-lived, manually started study sessions."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from threading import Event
from time import monotonic
from unicodedata import category
from uuid import uuid4

from PyQt5.QtCore import QObject, pyqtSignal

from ..contracts.wire import ProtocolError


REQUEST_TIMEOUT = 5
END_TIMEOUT = 0.6
STATUS_INTERVAL = 15
COMPANION_MODES = {"reading", "available", "busy", "unavailable"}
STUDY_NOTICES = {
    "study_disabled": "服务端暂未启用一起学习功能。",
    "busy_other_activity": "当前正在进行其他活动，结束后即可开启一起学习。",
    "stale_session": "本次学习会话已失效，请重新开启。",
}


@dataclass(repr=False, eq=False)
class StudySession:
    study_session_id: str
    revision: int
    binding: dict
    goal: str | None
    started_at: float
    speak_granted: bool
    request: Callable
    cancelled: Event = field(default_factory=Event)
    greeting_allowed: bool = True
    end_reason: str | None = None

    @property
    def device_generation(self):
        return self.binding["generation"]

    def payload(self):
        return {"device_id": self.binding["device_id"], "session_id": self.binding["desktop_session_id"],
                "generation": self.device_generation, "study_session_id": self.study_session_id,
                "revision": self.revision}

    def matches(self, response):
        return (isinstance(response, dict) and response.get("study_session_id") == self.study_session_id
                and type(response.get("revision")) is int and response["revision"] == self.revision)


class StudyTogether(QObject):
    changed = pyqtSignal()
    notice = pyqtSignal(str)
    greeting = pyqtSignal(object, str)
    greeting_cancelled = pyqtSignal()

    def __init__(self, loop, new_request, bound_session, can_speak, occupied, enabled=False, parent=None,
                 *, clock=monotonic):
        super().__init__(parent)
        self.loop, self._new_request, self._bound_session = loop, new_request, bound_session
        self._can_speak, self._occupied, self.clock = can_speak, occupied, clock
        self.enabled = enabled
        self.state = "idle"
        self.revision = 0
        self.session = None
        self._companion_state = None
        self._task = None
        self._retiring = set()
        self._retired_starts = set()

    @property
    def companion_state(self):
        return self._companion_state.copy() if self._companion_state is not None else None

    def set_enabled(self, enabled):
        if self.enabled == enabled:
            return
        self.enabled = enabled
        if not enabled:
            self.end()
        self.changed.emit()

    def can_start(self):
        if not self.enabled or self.session is not None or self.loop.is_closed():
            return False
        reason = self._occupied()
        if reason == "yield_media":
            self.notice.emit("请先结束当前的一起听/看会话，再开启一起学习。")
        elif reason == "yield_game":
            self.notice.emit("请先停止星露谷联机桥接，再开启一起学习。")
        elif self._bound_session() is None:
            self.notice.emit("请等待服务器连接恢复后再开启一起学习。")
        else:
            return True
        return False

    def start(self, goal=None, *, quiet=False):
        if not self.can_start():
            return False
        if goal is not None:
            if not isinstance(goal, str) or any(category(char) in {"Cc", "Cf", "Cs"} for char in goal):
                self.notice.emit("学习目标不可包含控制字符或特殊格式字符。")
                return False
            goal = goal.strip() or None
            if goal is not None and len(goal) > 80:
                self.notice.emit("学习目标长度不可超过 80 个字符。")
                return False
        self.revision += 1
        speak_granted = self._can_speak()
        session = self.session = StudySession(uuid4().hex, self.revision, dict(self._bound_session()),
                                              goal, self.clock(), speak_granted, self._new_request(),
                                              greeting_allowed=speak_granted and not quiet)
        self.state = "starting"
        self._task = self.loop.create_task(self._run(session))
        self.changed.emit()
        return True

    def _current(self, session):
        return (self.enabled and self.session is session and self.revision == session.revision
                and self._bound_session() == session.binding
                and (not session.speak_granted or self._can_speak()) and self._occupied() is None)

    def is_active(self, session):
        return self.state == "active" and self._current(session)

    def allow_greeting(self, session):
        return (self.is_active(session) and session.greeting_allowed and session.speak_granted and self._can_speak())

    def suppress_greeting(self):
        if self.session is not None and self.session.greeting_allowed:
            self.session.greeting_allowed = False
            self.greeting_cancelled.emit()

    def session_changed(self):
        if self.session is None:
            return
        if not self._current(self.session):
            self.end(self._occupied() or "disconnect")
        elif self._can_speak():
            self.session.speak_granted = True

    def end(self, reason="user_end"):
        self._retire("yielded" if reason in {"yield_media", "yield_game"} else "idle", reason)

    def _retire(self, state, reason=None):
        session = self.session
        if session is None:
            if self.state != state:
                self.state = state
                self.changed.emit()
            return
        end_payload = {**session.payload(), "reason": reason} if reason is not None else None
        was_starting = self.state == "starting"
        self.revision += 1
        self.session, self._companion_state, self.state = None, None, state
        session.end_reason = reason
        session.cancelled.set()
        session.goal = None
        task, self._task = self._task, None
        if task is not asyncio.current_task(loop=self.loop):
            if was_starting:
                self._retired_starts.add(task)
                task.add_done_callback(self._retired_starts.discard)
            else:
                task.cancel()
        if end_payload is not None:
            request = session.request("end", end_payload)
            cleanup = self.loop.create_task(self._end_remote(request))
            self._retiring.add(cleanup)
            cleanup.add_done_callback(self._retiring.discard)
        self.greeting_cancelled.emit()
        self.changed.emit()

    async def close(self):
        self.end("shutdown")
        pending = self._retiring | self._retired_starts
        if pending:
            _, pending = await asyncio.wait(pending, timeout=END_TIMEOUT)
            for task in pending:
                task.cancel()

    async def _end_remote(self, request):
        try:
            await asyncio.wait_for(request, END_TIMEOUT)
        except (ProtocolError, ConnectionError, TimeoutError, asyncio.TimeoutError):
            pass

    async def _run(self, session):
        operation = "start"
        try:
            if self._retiring:
                await asyncio.wait(self._retiring, timeout=END_TIMEOUT)
            while self._current(session):
                payload = session.payload()
                if operation == "start":
                    payload["goal"] = session.goal
                response = await asyncio.wait_for(
                    session.request(operation, payload, before_send=lambda _: not session.cancelled.is_set()),
                    REQUEST_TIMEOUT)
                if not self._current(session):
                    if (operation == "start" and session.end_reason is not None
                            and session.matches(response) and response.get("ok") is True):
                        await self._end_remote(
                            session.request("end", {**session.payload(), "reason": session.end_reason}))
                    elif self.session is session:
                        self.session_changed()
                    return
                status, companion = self._parse_state(response, session, operation)
                if status != "active":
                    self._retire("yielded" if status == "yielded" else "idle")
                    return
                self.state, self._companion_state = status, companion
                self.changed.emit()
                if operation == "start":
                    greeting = response.get("greeting")
                    if (self.allow_greeting(session) and isinstance(greeting, dict)
                            and greeting.get("speak") is True and isinstance(greeting.get("text"), str)
                            and greeting["text"].strip()):
                        self.greeting.emit(session, greeting["text"].strip())
                    operation = "status"
                await asyncio.sleep(STATUS_INTERVAL)
            if self.session is session:
                self.session_changed()
        except (ProtocolError, ConnectionError, TimeoutError, asyncio.TimeoutError) as exc:
            if self.session is session:
                message = STUDY_NOTICES.get(str(exc)) if isinstance(exc, ProtocolError) else None
                if message is not None:
                    self._retire("idle")
                else:
                    self.end("disconnect")
                    message = "一起学习会话已结束，如需继续请手动重新开启。"
                self.notice.emit(message)

    @staticmethod
    def _parse_state(response, session, operation):
        if not session.matches(response) or response.get("ok") is not True:
            raise ProtocolError("invalid_response")
        status = response.get("status")
        companion = response.get("companion_state")
        statuses = ("active",) if operation == "start" else ("active", "yielded", "ended")
        if (status not in statuses or not isinstance(companion, dict)
                or not isinstance(companion.get("mode"), str) or companion["mode"] not in COMPANION_MODES
                or not isinstance(companion.get("label"), str)):
            raise ProtocolError("invalid_response")
        return status, {"mode": companion["mode"], "label": companion["label"]}
