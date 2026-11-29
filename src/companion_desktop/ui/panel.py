"""Main panel: header / banner / conversation / composer. Pure view, driven by SessionState."""

from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QGuiApplication
from PyQt5.QtWidgets import QAction, QHBoxLayout, QMenu, QVBoxLayout, QWidget

from .chat_view import ChatView
from .composer import Composer
from .observe import ObservePopover
from .paint import Dot, IconButton, StateAvatar
from .theme import STATE
from .widgets import Banner, Toast, button, hline, label, set_label_color

try:
    from PyQt5.QtGui import QAccessible, QAccessibleEvent
except ImportError:  # pragma: no cover
    QAccessible = None


class Header(QWidget):
    def __init__(self, character, parent=None):
        super().__init__(parent)
        h = QHBoxLayout(self)
        h.setContentsMargins(16, 14, 12, 10)
        h.setSpacing(12)
        self.avatar = StateAvatar(character, "connecting", 46)
        h.addWidget(self.avatar)
        v = QVBoxLayout()
        v.setSpacing(3)
        v.addStretch(1)
        v.addWidget(label(character.name, "name", "ink", voice=True))
        status = QWidget()
        sh = QHBoxLayout(status)
        sh.setContentsMargins(0, 0, 0, 0)
        sh.setSpacing(6)
        self.dot = Dot(STATE["connecting"]["ring"])
        sh.addWidget(self.dot)
        self.status = label("", "label")
        sh.addWidget(self.status)
        sh.addStretch(1)
        v.addWidget(status)
        v.addStretch(1)
        h.addLayout(v, 1)
        self.eye = IconButton("eye", "屏幕观察", tint=STATE["observing"]["ring"])
        self.together = IconButton("note", "一起听 / 一起看")
        self.pin = IconButton("pin", "窗口置顶")
        self.more = IconButton("more", "更多")
        for b in (self.eye, self.together, self.pin, self.more):
            h.addWidget(b)
        self.setAccessibleName(character.name)

    def set_state(self, state):
        s = state.state
        st = STATE[s]
        self.avatar.set_state(s)
        self.dot.set_color(st["ring"])
        text = state.status_text()
        self.status.setText(text)
        set_label_color(self.status, st["fg"])
        self.setAccessibleDescription(text)
        if QAccessible is not None:
            try:
                QAccessible.updateAccessibility(QAccessibleEvent(self, QAccessible.DescriptionChanged))
            except Exception:
                pass
        observing = state.periodic or state.autonomous or state.capturing
        self.eye.set_look("eye_on" if observing else "eye", observing,
                          STATE["observing"]["ring"] if state.capturing else None)


class Panel(QWidget):
    send = pyqtSignal(str)
    stop = pyqtSignal()
    typing = pyqtSignal(bool)
    reconnect_now = pyqtSignal()
    pin_toggled = pyqtSignal(bool)
    open_settings = pyqtSignal(int)
    copy_subtitle_url = pyqtSignal()
    quit = pyqtSignal()

    def __init__(self, character, title, state, pinned=True):
        super().__init__()
        self.character, self.state = character, state
        self.setObjectName("Panel")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setWindowTitle(title)
        self.setMinimumSize(360, 540)
        self.on_close = None
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        self.header = Header(character)
        v.addWidget(self.header)
        v.addWidget(hline())
        wrap = QWidget()
        wl = QVBoxLayout(wrap)
        wl.setContentsMargins(14, 10, 14, 0)
        self.banner = Banner()
        wl.addWidget(self.banner)
        self.banner_wrap = wrap
        wrap.hide()
        v.addWidget(wrap)
        # now-playing card while listening / watching together (filled by ui.together)
        self.media_wrap = QWidget()
        self.media_slot = QVBoxLayout(self.media_wrap)
        self.media_slot.setContentsMargins(14, 10, 14, 0)
        self.media_wrap.hide()
        v.addWidget(self.media_wrap)
        self.study_action = QAction("一起学习（安静陪伴）", self)
        self.study_action.setVisible(False)
        self.study_bar = QWidget()
        study_row = QHBoxLayout(self.study_bar)
        study_row.setContentsMargins(14, 8, 14, 0)
        self.study_status = label("", "caption", "ink2", wrap=True)
        self.study_status.setTextFormat(Qt.PlainText)
        self.study_end = button("结束学习", "ghost")
        study_row.addWidget(self.study_status, 1)
        study_row.addWidget(self.study_end)
        self.study_bar.hide()
        v.addWidget(self.study_bar)
        self.study_nudge = label("", "body", "ink2", wrap=True)
        self.study_nudge.setTextFormat(Qt.PlainText)
        self.study_nudge.setContentsMargins(14, 4, 14, 0)
        self.study_nudge.hide()
        v.addWidget(self.study_nudge)
        self.study_nudge_timer = QTimer(self, interval=6000, singleShot=True)
        self.study_nudge_timer.timeout.connect(self.clear_study_nudge)
        self.chat = ChatView()
        v.addWidget(self.chat, 1)
        self.composer = Composer(character.name)
        v.addWidget(self.composer)
        self.toast = Toast(self)
        self.popover = ObservePopover(self, character.name, anchor=self.header.eye)
        self.layers = [self.popover]
        self.pinned = pinned
        self.header.pin.set_look("pin_on" if pinned else "pin", pinned)
        self.header.pin.clicked.connect(lambda: self.set_pinned(not self.pinned, emit=True))
        self.header.eye.clicked.connect(self.popover.open)
        self.header.more.clicked.connect(self._more_menu)
        self.composer.send.connect(self.send)
        self.composer.stop.connect(self.stop)
        self.composer.typing.connect(self.typing)
        self.banner.action.connect(self.reconnect_now)
        self.countdown = QTimer(self)
        self.countdown.setInterval(1000)
        self.countdown.timeout.connect(lambda: self._state(self.state))
        # Tab order: input -> send -> header icons -> conversation
        self.setTabOrder(self.composer.entry, self.composer.button)
        self.setTabOrder(self.composer.button, self.header.eye)
        self.setTabOrder(self.header.eye, self.header.together)
        self.setTabOrder(self.header.together, self.header.pin)
        self.setTabOrder(self.header.pin, self.header.more)
        state.changed.connect(self._state)
        self._state(state)

    # ------------------------------------------------------------ geometry
    def default_size(self):
        screen = QGuiApplication.primaryScreen()
        h = 760
        if screen is not None:
            h = max(540, min(900, int(screen.availableGeometry().height() * 0.70)))
        self.resize(440, h)

    def set_pinned(self, pinned, emit=False):
        self.pinned = pinned
        self.header.pin.set_look("pin_on" if pinned else "pin", pinned)
        visible = self.isVisible()
        self.setWindowFlag(Qt.WindowStaysOnTopHint, pinned)
        if visible:
            self.show()
        if emit:
            self.pin_toggled.emit(pinned)

    # ------------------------------------------------------------ state
    def _state(self, state):
        name = self.character.name
        self.header.set_state(state)
        c = self.composer
        c.set_mode("stop" if state.busy else "send")
        c.set_blocked(not state.can_send)
        s = state.state
        if s == "offline":
            c.set_hint("连接恢复后即可发送，当前输入内容已保留")
        elif s == "connecting":
            c.set_hint("连接恢复后即可发送")
        elif not state.can_send:
            c.set_hint("当前设备尚未获得对话授权，输入内容已保留")
        elif state.presence == "thinking":
            c.set_hint("响应较慢，请稍候 · 按 Esc 可取消" if state.slow
                       else f"{name}正在思考 · 按 Esc 或点击停止可取消")
        elif state.presence == "speaking":
            c.set_hint(f"{name}正在朗读 · 输入内容将自动停止朗读")
        else:
            c.set_hint(None)
        if self.chat.thinking is not None:
            self.chat.thinking.set_waited(state.waited_s)
        if s == "offline":
            retry = state.retry_in_s
            when = f"（第 {state.attempt} 次尝试，{retry} 秒后重试）" if retry else (
                f"（第 {state.attempt} 次尝试）" if state.attempt else "")
            if state.connection_closed:
                self.banner.show_message("offline", "桌面会话已关闭", state.status_text(), "立即重连")
            else:
                self.banner.show_message("offline", "服务器连接已断开", f"正在重连{when}。", "立即重连")
            self.banner_wrap.show()
            if state.connection_closed:
                self.countdown.stop()
            elif not self.countdown.isActive():
                self.countdown.start()
        else:
            self.countdown.stop()
            self.banner.hide()
            self.banner_wrap.hide()

    def show_service_banner(self, title, detail):
        self.banner.show_message("offline", title, detail)
        self.banner_wrap.show()

    # ------------------------------------------------------------ menus
    def more_menu(self):
        m = QMenu(self)
        m.addAction("设置…", lambda: self.open_settings.emit(0))
        m.addAction("复制字幕地址", self.copy_subtitle_url.emit)
        m.addAction("声音…", lambda: self.open_settings.emit(1))
        m.addAction("一起听 / 一起看…", lambda: self.header.together.click())
        m.addAction(self.study_action)
        m.addAction("关于", lambda: self.open_settings.emit(6))
        m.addSeparator()
        m.addAction("退出", self.quit.emit)
        return m

    def _more_menu(self):
        m = self.more_menu()
        m.exec_(self.header.more.mapToGlobal(self.header.more.rect().bottomLeft()))

    def flash(self, state, text):
        self.toast.flash(state, text, y=self.header.height() + 10)

    def show_study_nudge(self, text):
        self.study_nudge.setText(f"学习提醒 · {text}")
        self.study_nudge.show()
        self.study_nudge_timer.start()

    def clear_study_nudge(self):
        self.study_nudge_timer.stop()
        self.study_nudge.hide()
        self.study_nudge.clear()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        for layer in self.layers:
            if layer.isVisible():
                layer.setGeometry(self.rect())
                layer.place()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape:
            self.stop.emit()
        else:
            super().keyPressEvent(e)

    def closeEvent(self, e):
        if self.on_close is not None and not self.on_close():
            e.ignore()
            return
        e.accept()
