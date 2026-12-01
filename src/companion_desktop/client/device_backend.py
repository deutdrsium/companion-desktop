"""Adapt the P1 device session to the existing Qt desktop controller."""

import asyncio
import json
import logging
import sys
from time import monotonic

from PyQt5.QtCore import QTimer, QUrl, pyqtSignal
from PyQt5.QtNetwork import QNetworkAccessManager, QNetworkProxy, QNetworkReply, QNetworkRequest

from ..avatar.local_vts import LocalVTS
from ..avatar.model_catalog import load_mapping
from ..avatar.motion import FRAME_PERIOD, cursor_offset
from ..avatar.procedural import ProceduralAvatar
from ..avatar.vts import VTSOutput
from ..contracts.wire import ProtocolError
from ..session.client import DesktopSession, HttpTransport
from .connection import frame_glance_allowed
from .legacy_backend import LegacyBackend, SHUTDOWN_BUDGET_SECONDS
from .shared_media import SYNC_OPERATIONS, SharedMedia
from .study_observation import StudyObservation
from .study_together import END_TIMEOUT, REQUEST_TIMEOUT, StudyTogether

log = logging.getLogger(__name__)
ASYNC_SHUTDOWN_BUDGET_SECONDS = 1.6
STUDY_OBSERVE_RESPONSE_LIMIT = 32 * 1024


def _vts_cursor(model_position):
    if sys.platform != "win32":
        return None
    from ctypes import byref, windll, wintypes

    user32 = windll.user32
    user32.FindWindowW.restype = wintypes.HWND
    handle = user32.FindWindowW(None, "VTube Studio")
    if not handle:
        return None
    window = wintypes.HWND(handle)
    rect, origin, cursor = wintypes.RECT(), wintypes.POINT(), wintypes.POINT()
    if (not user32.IsIconic(window) and user32.GetClientRect(window, byref(rect))
            and rect.right and rect.bottom and user32.ClientToScreen(window, byref(origin))
            and user32.GetCursorPos(byref(cursor))):
        # Read both the cursor and rectangle in the same native DPI coordinate space.
        return cursor_offset(cursor.x, cursor.y, origin.x, origin.y, rect.right, rect.bottom,
                             model_position["positionX"], model_position["positionY"])
    return None


class DeviceBackend(LegacyBackend):
    connection = pyqtSignal(object)
    utterance_cancelled = pyqtSignal(str)
    voice_revoked = pyqtSignal()
    permissions_changed = pyqtSignal(object)

    def __init__(self, base, key, cfg, folder, *, tts=True, subtitle=False):
        super().__init__(base, key, cfg)
        self.loop = asyncio.new_event_loop()
        self.timer = QTimer(self)
        self.timer.setInterval(10)
        self.timer.timeout.connect(self._pump)
        self.cursor_timer = QTimer(self)
        self.cursor_timer.setInterval(40)
        self.cursor_timer.timeout.connect(self._cursor)
        self.avatar = self.vts = self.catalog = None
        self.revision = 1
        self._idle_revision = None
        self.cues = {}
        self.turn_ids = {}
        self.cancel_pending = set()
        self.tasks = []
        mapping = cfg["avatar"].get("mapping")
        if mapping:
            try:
                self.catalog = load_mapping(mapping)
                self.vts = LocalVTS(int(cfg["avatar"]["port"]), folder / "vts-token")
                output = VTSOutput(self.vts.request, owned=cfg["avatar"]["inputs"])
                self.avatar = ProceduralAvatar(output, wardrobe_report=self._report_wardrobe)
                self.avatar.set_enabled(False)
            except (OSError, ValueError):
                log.warning("Local avatar mapping unavailable")
        self.tts, self.subtitle = tts, subtitle
        self.had_voice = False
        self.history_ready = False
        self.history.connect(self._history_loaded)
        self.history_failed.connect(self._history_loaded)
        self.transport = None
        self.stardew = None
        self._stardew_disabled = "disabled"
        permissions = ["speak", "avatar"] if self.avatar else ["speak"]
        stardew = cfg.get("stardew")
        if isinstance(stardew, dict) and stardew.get("enabled") is True:
            from ..games.stardew.adapter import StardewBridge
            from ..games.stardew.mcp_client import DEFAULT_MCP_URL

            try:
                self.stardew = StardewBridge(stardew.get("mcp_url", DEFAULT_MCP_URL), stardew.get("watering_tiles", []))
                permissions.append("game")
            except ValueError:
                self._stardew_disabled = "invalid_config"
                log.warning("Stardew bridge configuration unavailable")
        self.session = DesktopSession(self._transport, permissions=permissions, avatar=self.avatar, game=self.stardew,
                                      game_state=self.stardew is not None)
        self.media_transport = None
        self.shared_media = SharedMedia(self.loop, self._shared_media_request,
                                        lambda: self.session.granted_session("speak"), self)
        self.shared_media.glance_transport_allowed = lambda: frame_glance_allowed(self.base + self.api)
        if self.avatar is not None:
            self.shared_media.tier.connect(self._media_pose)
        self.study_together = StudyTogether(
            self.loop, self._study_request, self.session.bound_session,
            lambda: self.session.granted_session("speak") is not None, self._study_occupied,
            cfg.get("study_together_enabled") is True, self)
        self.study_observation = StudyObservation(
            self.study_together, lambda: (self.session.granted_session("speak") is not None
                                         and frame_glance_allowed(self.base + self.api)), self)
        self._study_network = None
        self.shared_media.started.connect(self.study_together.session_changed)
        self.session.subscribe(self._event)

    def _study_occupied(self):
        if self.shared_media.active:
            return "yield_media"
        if self.stardew is not None and self.stardew.status["state"] in {"connecting", "active"}:
            return "yield_game"
        return None

    def _study_request(self):
        prefix, key = self.base + self.api + "/study/", self.key

        def request(operation, payload, *, before_send=None):
            data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            if operation == "observe":
                return self._observe_request(prefix + operation, key, data, before_send)
            timeout = END_TIMEOUT if operation == "end" else REQUEST_TIMEOUT
            return HttpTransport(prefix + operation, key, timeout=timeout, wrapped=False).request(
                data, before_send=before_send)

        return request

    async def _observe_request(self, endpoint, key, data, before_send):
        if (endpoint != self.base + self.api + "/study/observe" or not frame_glance_allowed(endpoint)
                or before_send is None or not before_send(True)):
            raise ProtocolError("stale_session")
        if self._study_network is None:
            self._study_network = QNetworkAccessManager(self)
            self._study_network.setProxy(QNetworkProxy(QNetworkProxy.NoProxy))
        request = QNetworkRequest(QUrl(endpoint))
        request.setRawHeader(b"Authorization", f"Bearer {key}".encode("utf-8"))
        request.setHeader(QNetworkRequest.ContentTypeHeader, "application/json")
        request.setAttribute(QNetworkRequest.RedirectPolicyAttribute, QNetworkRequest.ManualRedirectPolicy)
        reply = self._study_network.post(request, data)
        reply.setReadBufferSize(STUDY_OBSERVE_RESPONSE_LIMIT + 1)
        finished = self.loop.create_future()
        oversized = False

        def complete():
            if not finished.done():
                finished.set_result(None)

        def check_size():
            nonlocal oversized
            size = reply.header(QNetworkRequest.ContentLengthHeader)
            if (reply.bytesAvailable() > STUDY_OBSERVE_RESPONSE_LIMIT
                    or (isinstance(size, int) and size > STUDY_OBSERVE_RESPONSE_LIMIT)):
                oversized = True
                if not reply.isFinished():
                    reply.abort()

        reply.metaDataChanged.connect(check_size)
        reply.readyRead.connect(check_size)
        reply.finished.connect(complete)
        try:
            if not reply.isFinished():
                await finished
            check_size()
            if oversized:
                raise ProtocolError("response_too_large")
            status = reply.attribute(QNetworkRequest.HttpStatusCodeAttribute)
            if status in (401, 403, 404):
                raise ProtocolError("unsupported_protocol" if status == 404 else "unauthorized")
            if status != 409 and (status != 200 or reply.error() != QNetworkReply.NoError):
                raise ConnectionError("connection_lost")
            try:
                response = json.loads(reply.read(STUDY_OBSERVE_RESPONSE_LIMIT))
            except (ValueError, RecursionError):
                raise ProtocolError("invalid_response") from None
            if status == 409:
                error = response.get("error") if isinstance(response, dict) else None
                raise ProtocolError(error if isinstance(error, str) and error else "invalid_response")
            return response
        finally:
            if not reply.isFinished():
                reply.abort()
            reply.deleteLater()

    def set_base(self, base):
        if base.rstrip("/") != self.base:
            self.study_together.end("disconnect")
        super().set_base(base)

    async def _transport(self, operation, payload):
        endpoint = self.base + self.api + "/session"
        if self.transport is None or self.transport.endpoint != endpoint:
            # Allow for multi-second stalls on the host event loop.
            self.transport = HttpTransport(endpoint, self.key, timeout=30)
        return await self.transport(operation, payload)

    async def _shared_media_request(self, operation, ref, payload, *, before_send=None):
        endpoint = self.base + self.api + "/shared-media"
        limit = 8192
        if operation == "glance":
            endpoint += "/glance"
            if not frame_glance_allowed(endpoint) or before_send is None:
                raise ProtocolError("glance_unavailable")
            limit = 128 * 1024
        if self.media_transport is None or self.media_transport.endpoint != endpoint:
            self.media_transport = HttpTransport(endpoint, self.key, timeout=12)
        data = json.dumps({"operation": operation, "session": ref, "payload": payload},
                          ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(data) > limit:
            raise ProtocolError("invalid_request")
        if operation == "glance":
            def current(writing_body):
                return endpoint == self.base + self.api + "/shared-media/glance" and before_send(writing_body)

            return await self.media_transport.request(data, before_send=current)
        if operation in SYNC_OPERATIONS:
            def log_status(status):
                category = f"{status // 100}xx" if type(status) is int and 100 <= status <= 599 else "unavailable"
                log.info("shared_media operation=%s seq=%d http=%s", operation, payload["seq"], category)

            return await self.media_transport.request(data, on_status=log_status)
        return await self.media_transport.request(data)

    def _media_pose(self, event):
        if event["tier"] == "L0":
            self.avatar.set_media_pose(event["cue"], event["strength"])

    def _publish(self):
        self.revision += 1
        avatar = self.avatar.capabilities(self.revision) if self.avatar else {
            "revision": self.revision, "model_id": None, "asset_version": None,
            "avatar": {"actions": [], "inputs": [], "hotkeys": []}, "mouth": False,
        }
        self.session.publish_capabilities({**avatar, "observations": [], "games": self.session.device_capabilities["games"],
                                           "tts": self.tts, "subtitle": self.subtitle})

    def _report_wardrobe(self, body):
        self.session.report("wardrobe_applied", body, session=self.session.session)

    def _update_avatar_output(self):
        connection = self.session.connection
        if connection["state"] == "connected":
            if ("avatar" in self.session.dispatcher.permissions
                    and self.session.capabilities_published(self.revision)):
                self._idle_revision = self.revision
            else:
                self._idle_revision = None
        elif connection["state"] != "reconnecting" or connection["reason"] not in {"connection_lost", "stale_session"}:
            self._idle_revision = None
        self.avatar.set_enabled(self._idle_revision == self.revision and self.avatar.output.observed is not None)

    async def _frames(self):
        try:
            while True:
                before = self.loop.time()
                self._update_avatar_output()
                await self.avatar.tick()
                await asyncio.sleep(max(0, FRAME_PERIOD - (self.loop.time() - before)))
        finally:
            await self.avatar.stop_model_tasks()

    def _pump(self):
        self.loop.call_soon(self.loop.stop)
        self.loop.run_forever()

    async def _start(self):
        self._publish()
        self.session.start()
        if self.avatar:
            self.tasks.append(asyncio.create_task(self.vts.run(self.catalog, self.avatar, self._publish)))
            self.tasks.append(asyncio.create_task(self._frames()))

    def load_history(self):
        self.tasks.append(self.loop.create_task(self._start()))
        self.timer.start()
        if self.avatar:
            self.cursor_timer.start()
        super().load_history()

    def reconnect_session(self):
        def reconnect():
            if not self.closed:
                if self.stardew is not None:
                    self.stardew.stop("disconnected")
                self.session.reconnect()

        if not self.closed:
            self.study_together.end("disconnect")
            self.loop.call_soon(reconnect)

    def stardew_status(self):
        if self.stardew is None:
            return {"state": self._stardew_disabled, "public_chat": False, "last_result": None,
                    "authorized": False, "map": None}
        return {**self.stardew.status, "authorized": self.session.game_state_session() is not None}

    def start_stardew(self):
        if self.closed or self.stardew is None or self.session.game_state_session() is None:
            return False
        self.study_observation.interrupt()
        self.loop.call_soon(self._open_stardew)
        return True

    def _open_stardew(self):
        if not self.closed and self.stardew.open(self.session):
            self.study_together.session_changed()

    def stop_stardew(self):
        if not self.closed and self.stardew is not None:
            self.loop.call_soon(self.stardew.stop)

    def _history_loaded(self, *_):
        self.history_ready = True
        if self.session.connection["state"] == "connected":
            self.connection.emit({"type": "connection", **self.session.connection})

    @property
    def can_speak(self):
        return self.session.capabilities["tts"]

    def chat(self, text, turn_id):
        self.cues.clear()
        self.turn_ids[turn_id] = None
        self.session.send_message(turn_id, text)

    def cancel(self, turn_id):
        if turn_id in self.turn_ids:
            server_id = self.turn_ids[turn_id]
            if server_id is None:
                self.cancel_pending.add(turn_id)
            else:
                self.session.cancel_turn(server_id)
        return "unknown"

    def _event(self, event):
        kind = event["type"]
        if kind in {"connection", "capabilities"}:
            self.shared_media.session_changed()
            self.study_together.session_changed()
            self.study_observation.session_changed()
        if kind == "connection":
            if self.avatar is not None:
                self._update_avatar_output()
            if event["state"] != "connected":
                self.cues.clear()
            if self.history_ready or event["state"] != "connected":
                self.connection.emit(event)
        elif kind == "capabilities":
            if event["permissions"] is not None:
                if self.avatar is not None:
                    self._update_avatar_output()
                self.permissions_changed.emit(event["permissions"])
            had_voice, self.had_voice = self.had_voice, event["tts"]
            if had_voice and not self.had_voice:
                self.voice_revoked.emit()
        elif kind == "utterance":
            if event["turn_id"] in self.turn_ids.values():
                self.cues.setdefault(event["turn_id"], []).append(event)
        elif kind == "cancel":
            self.cues.pop(event["utterance_id"], None)
            self.utterance_cancelled.emit(event["utterance_id"])
        elif kind == "turn.accepted":
            client_id, turn_id = event["client_msg_id"], event["turn_id"]
            self.turn_ids[client_id] = turn_id
            if client_id in self.cancel_pending:
                self.cancel_pending.remove(client_id)
                self.session.cancel_turn(turn_id)
            else:
                self.turn_accepted.emit(client_id)
        elif kind == "turn.completed":
            # P1 emits completion and the cue frames in the same exchange.
            self.loop.call_soon(self._complete, event)
        elif kind == "turn.failed":
            client_id = event["client_msg_id"]
            accepted = self.turn_ids.pop(client_id, None) is not None
            self.cancel_pending.discard(client_id)
            reason = event["reason"]
            if reason not in {"busy", "unauthorized", "invalid_request", "invalid_config",
                              "result_unknown", "generation_failed"}:
                reason = "interrupted" if accepted else "rejected"
            self.chat_failed.emit(client_id, reason, "")
        elif kind == "turn.cancelled" and event["status"] == "cancelled":
            for client_id, turn_id in tuple(self.turn_ids.items()):
                if turn_id == event["turn_id"]:
                    self.turn_ids.pop(client_id, None)
                    self.cues.pop(turn_id, None)
                    self.chat_failed.emit(client_id, "cancelled", "")

    def _complete(self, event):
        self.chat_done.emit(event["client_msg_id"], event["text"])
        self.turn_ids.pop(event["client_msg_id"], None)
        self.cues.pop(event["turn_id"], None)

    def take_cues(self, client_id):
        turn_id = self.turn_ids.get(client_id)
        return turn_id, self.cues.pop(turn_id, ())

    def _cursor(self):
        """Use the live VTS model origin, falling back to the cursor's screen."""
        from PyQt5.QtGui import QCursor, QGuiApplication

        observed = self.avatar.output.observed
        model = self.vts.model_position
        if observed is not None and model is not None and model[0] == observed.model_id:
            aim = _vts_cursor(model[1])
            if aim is not None:
                self.avatar.pointer(aim)
                return
        position = QCursor.pos()
        screen = QGuiApplication.screenAt(position)
        if screen is None:
            self.avatar.pointer(None)
            return
        rect = screen.geometry()
        self.avatar.pointer(cursor_offset(position.x(), position.y(), rect.x(), rect.y(),
                                          rect.width(), rect.height()))

    def close(self, generation):
        if self.closed:
            return
        deadline = monotonic() + SHUTDOWN_BUDGET_SECONDS
        self._stop_workers()
        self.timer.stop()
        self.cursor_timer.stop()
        worker = self._start_screen_end(generation)
        try:
            self.study_together.end("shutdown")
            self.session.request_close()
            if not self.loop.is_closed():
                for task in self.tasks:
                    task.cancel()

                async def finish():
                    cleanup = [self.shared_media.close(), self.session.close(), self.study_together.close()]
                    if self.stardew is not None:
                        cleanup.append(self.stardew.close())
                    await asyncio.gather(*cleanup, asyncio.gather(*self.tasks, return_exceptions=True))

                remaining = max(0, min(deadline - monotonic(), ASYNC_SHUTDOWN_BUDGET_SECONDS))
                try:
                    self.loop.run_until_complete(asyncio.wait_for(finish(), remaining))
                except asyncio.TimeoutError:
                    log.info("Desktop session cleanup timed out during shutdown")
                finally:
                    self.loop.close()
        finally:
            worker.join(timeout=max(0, deadline - monotonic()))
