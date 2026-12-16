"""Coding-Plan desktop floating monitor (multi-provider).

A small always-on-top floating ball showing the PRIMARY provider's usage.
- Left-click cycles the displayed level within the primary provider.
- Hover shows a detail card listing ALL providers with per-level info.
- Right-click: settings / switch primary provider / refresh / quit.

Providers are pluggable (see providers/). Adding one = write a subclass.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time

from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QEvent, Qt, QTimer, QPoint, QPointF, QRect, Signal, QSize, QThread, QPropertyAnimation, QEasingCurve
from PySide6.QtGui import (
    QColor,
    QFont,
    QPainter,
    QPen,
    QBrush,
    QIcon,
    QPixmap,
    QAction,
    QRadialGradient,
    QLinearGradient,
)
from PySide6.QtWidgets import (
    QApplication,
    QSystemTrayIcon,
    QMenu,
    QWidget,
    QVBoxLayout,
    QLabel,
    QHBoxLayout,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QTextEdit,
    QLineEdit,
    QSpinBox,
    QPushButton,
    QComboBox,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QFrame,
    QProgressBar,
    QSizePolicy,
    QGraphicsDropShadowEffect,
    QStackedWidget,
    QSlider,
    QButtonGroup,
    QRadioButton,
    QScrollArea,
    QLayout,
)

from providers import build_provider, ProviderSnapshot
from providers.base import ProviderBase
from providers.volcengine_cdp import DEFAULT_PORT, login_port_for

_log = logging.getLogger("monitor")
if not _log.handlers:
    _log.setLevel(logging.DEBUG)
    _h = logging.StreamHandler(sys.stderr)
    _h.setFormatter(
        logging.Formatter("[monitor] %(asctime)s.%(msecs)03d "
                          "%(levelname)-5s %(message)s",
                          datefmt="%H:%M:%S")
    )
    _log.addHandler(_h)
    # Always-on rotating file log (no env var): UI-flow issues only show up
    # in real usage, and a log that needs MONITOR_DEBUG=1 set beforehand
    # never captures the failure the user is reporting.
    try:
        from logging.handlers import RotatingFileHandler

        _f = RotatingFileHandler(
            "monitor_debug.log", maxBytes=500_000, backupCount=2,
            encoding="utf-8",
        )
        _f.setFormatter(
            logging.Formatter(
                "%(asctime)s.%(msecs)03d %(levelname)-5s %(message)s",
                datefmt="%H:%M:%S")
        )
        _log.addHandler(_f)
    except OSError:
        pass
_log.propagate = False

BALL_SIZE = 88
CARD_WIDTH = 352
CARD_HEIGHT = 240


@dataclass
class Theme:
    name: str
    # Ball
    ball_center: str
    ball_edge: str
    ball_glow: tuple  # (r,g,b,a)
    ball_text: str
    ball_subtext: str
    ball_track: str
    ball_inner_gap: int  # padding between ring and text
    pct_upper: bool  # percentage positioned upper (light) vs center (dark)
    # Card
    card_bg: str  # rgba
    card_border: str
    card_text: str
    card_subtext: str
    card_footer: str
    card_translucent: bool  # semi-transparent bg (light) vs opaque (dark)
    nested_cards: bool  # each provider in own bordered box (dark) vs flat panel (light)
    subcard_bg: str
    subcard_border: str
    primary_border: str
    primary_tag_bg: str
    row_divider: str  # divider line between rows inside a provider block
    # accents
    accent_blue: str
    accent_balance: str  # DeepSeek balance text color


LIGHT = Theme(
    name="light",
    ball_center="#fafbff", ball_edge="#e5eafa", ball_glow=(98, 110, 220, 38),
    ball_text="#25304b", ball_subtext="#596780", ball_track="#d6def1",
    ball_inner_gap=10, pct_upper=True,
    card_bg="rgba(247,249,255,248)", card_border="rgba(158,173,207,0.45)",
    card_text="#25304b", card_subtext="#596780", card_footer="#65738b",
    card_translucent=True, nested_cards=False,
    subcard_bg="transparent", subcard_border="transparent",
    primary_border="#b6c0ea", primary_tag_bg="#626bd6",
    row_divider="rgba(74,91,128,0.10)",
    accent_blue="#626bd6", accent_balance="#148477",
)

DARK = Theme(
    name="dark",
    ball_center="#34425f", ball_edge="#222d46", ball_glow=(112, 132, 229, 42),
    ball_text="#edf2ff", ball_subtext="#bac6df", ball_track="#46536e",
    ball_inner_gap=8, pct_upper=False,
    card_bg="rgba(29,38,57,250)", card_border="rgba(153,174,218,0.22)",
    card_text="#edf2ff", card_subtext="#bac6df", card_footer="#9baac6",
    card_translucent=False, nested_cards=True,
    subcard_bg="rgba(39,51,74,245)", subcard_border="rgba(153,174,218,0.14)",
    primary_border="#53648b", primary_tag_bg="#626bd6",
    row_divider="rgba(153,174,218,0.12)",
    accent_blue="#a4b1ff", accent_balance="#68d6c4",
)

THEMES = {"light": LIGHT, "dark": DARK}


def current_theme() -> Theme:
    return THEMES.get(_app_config.get("theme", "dark"), DARK)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _config_dir() -> Path:
    """Writable, persistent location for user data (config.json, state.json).

    When frozen this is the exe's own directory so the user's credentials
    survive across launches and can be written back (cookie auto-refresh).
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _resource_dir() -> Path:
    """Read-only bundled resources (icons). When frozen these live in the
    PyInstaller _MEIPASS extraction dir, so the exe stays a single portable
    file. In dev they sit next to the source."""
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parent


CONFIG_PATH = _config_dir() / "config.json"


def percent_color(p: float, warn: float, crit: float) -> QColor:
    if p >= crit:
        return QColor("#e74c3c")
    if p >= warn:
        return QColor("#f39c12")
    return QColor("#148477" if current_theme().name == "light" else "#68d6c4")


def _available_geometry(anchor: QPoint | None = None) -> QRect:
    """按当前屏幕的工作区布局，支持副屏的负坐标和任务栏。"""
    if anchor is None:
        from PySide6.QtGui import QCursor
        anchor = QCursor.pos()
    screen = QApplication.screenAt(anchor) or QApplication.primaryScreen()
    return screen.availableGeometry() if screen else QRect(0, 0, 800, 600)


class _ElidedLabel(QLabel):
    """长名称单行省略，完整文本保留在提示中。"""

    def __init__(self, text="", parent=None):
        super().__init__(parent)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setText(text)

    def setText(self, text):
        self._full_text = text
        self.setToolTip(text)
        self._elide()

    def _elide(self):
        super().setText(self.fontMetrics().elidedText(
            self._full_text, Qt.TextElideMode.ElideRight, max(0, self.contentsRect().width())))

    def resizeEvent(self, event):
        self._elide()
        super().resizeEvent(event)

    def changeEvent(self, event):
        if hasattr(self, "_full_text"):
            self._elide()
        super().changeEvent(event)


class _Combo(QComboBox):
    """带主题色下拉箭头的下拉框（QSS 箭头图片无法随主题变色）。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._arrow_color = QColor("#9aa8c4")
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def set_arrow_color(self, color: str):
        self._arrow_color = QColor(color)
        self.update()

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(self._arrow_color, 1.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        cx, cy = self.width() - 15, self.height() / 2
        painter.drawLine(QPointF(cx - 4, cy - 2), QPointF(cx, cy + 2))
        painter.drawLine(QPointF(cx, cy + 2), QPointF(cx + 4, cy - 2))
        painter.end()


_PROVIDER_TYPE_LABELS = {
    "volcengine": "火山方舟",
    "minimax": "MiniMax",
    "deepseek": "DeepSeek",
    "qoder": "Qoder",
}


def _dimension_label(snap, q) -> str:
    if q.level == "today_spend":
        return "今日支出 · 本地估算"
    ptype = next((p.get("type") for p in _app_config.get("providers", [])
                  if p.get("id") == snap.provider_id), "")
    return f"{q.label} · 积分" if ptype == "qoder" else q.label


def _bridge_rect(a: QRect, b: QRect) -> QRect | None:
    """两个相邻矩形之间的窄带，用于光标从球滑向详情卡时保持悬停。"""
    if a.right() < b.left() or b.right() < a.left():
        low, high = (a, b) if a.right() < b.left() else (b, a)
        top, bottom = max(low.top(), high.top()), min(low.bottom(), high.bottom())
        if bottom >= top:
            return QRect(low.right(), top, high.left() - low.right() + 1,
                         bottom - top + 1)
    if a.bottom() < b.top() or b.bottom() < a.top():
        upper, lower = (a, b) if a.bottom() < b.top() else (b, a)
        left, right = max(upper.left(), lower.left()), min(upper.right(), lower.right())
        if right >= left:
            return QRect(left, upper.bottom(), right - left + 1,
                         lower.top() - upper.bottom() + 1)
    return None


def _fmt_pct(v: float) -> str:
    """Integer percent if value is whole, else two decimals."""
    return f"{int(v)}%" if v == int(v) else f"{v:.2f}%"


def _default_label_for(ptype: str) -> str:
    """Stable default display name for a provider type.

    Counts providers of the same type so the Nth one gets `<prefix>-N`.
    Used by the sidebar list, primary combo, detail-card labels, and the
    settings dialog's right-side editor. Single source of truth so the
    list item and the form field always agree.
    """
    prefix_map = {
        "volcengine": "字节模型",
        "minimax": "MiniMax",
        "deepseek": "DeepSeek",
        "qoder": "Qoder",
    }
    count = sum(
        1 for p in _app_config.get("providers", [])
        if p.get("type") == ptype
    )
    prefix = prefix_map.get(ptype, ptype or "平台")
    return f"{prefix}-{count}"


def _thread_alive(t) -> bool:
    """isRunning() that survives deleteLater'd threads.

    Probe/closer threads wire finished->deleteLater, so a completed thread's
    C++ object is destroyed while its Python wrapper can still sit in the
    dialog's probe lists. Calling isRunning() on such a wrapper raises
    RuntimeError (libshiboken "already deleted") -- which used to abort
    _on_volc_probe_ok BEFORE login_completed.emit(), silently skipping the
    ball refresh on login.
    """
    try:
        return t.isRunning()
    except RuntimeError:
        return False


# Threads that outlived their dialog (see SettingsDialog._teardown_async_threads):
# destroying a RUNNING QThread aborts the process, so a probe/closer still
# mid-run when the dialog closes is parked here until it finishes on its own
# (finished -> deleteLater frees the C++ object). Keeping a reference also
# stops Python from GC'ing the wrapper early.
_ORPHAN_THREADS: list = []


def _claimed_ports(entry: dict) -> tuple[int, ...]:
    """CDP ports a provider entry owns. volcengine claims a PAIR (headless
    port + 1 = its visible-login-window port), so a second instance never
    collides with the first's login window."""
    ptype = entry.get("type", "")
    creds = entry.get("credentials", {})
    if ptype == "volcengine":
        h = int(creds.get("cdp_port", 9334))
        return (h, h + 1)
    return (int(creds.get("cdp_port", 9333)),)


def _used_cdp_ports(providers: list[dict]) -> set[int]:
    """Every CDP port currently claimed across all CDP-based providers."""
    used: set[int] = set()
    for p in providers:
        used.update(_claimed_ports(p))
    return used


def _allocate_cdp_port(providers: list[dict], ptype: str) -> int:
    """Port for a NEW provider of `ptype`: the default base, bumped past
    every port already claimed (volcengine claims two, qoder one)."""
    used = _used_cdp_ports(providers)
    if ptype == "volcengine":
        base = 9334
        while base in used or (base + 1) in used:
            base += 1
        return base
    base = 9333
    while base in used:
        base += 1
    return base


def _cdp_port_conflict(providers: list[dict], idx: int) -> str | None:
    """Conflict message if provider `idx`'s CDP port(s) collide with
    another CDP-based provider's, else None.

    CDP ports are global: two Chrome processes on the same port fight for
    the debug endpoint, and volcengine's login window sits on headless+1,
    so a qoder at that port is a real collision too.
    """
    p = providers[idx]
    if p.get("type", "") not in ("qoder", "volcengine"):
        return None
    mine = set(_claimed_ports(p))
    for i, q in enumerate(providers):
        if i == idx or q.get("type", "") not in ("qoder", "volcengine"):
            continue
        if mine & set(_claimed_ports(q)):
            name = q.get("label") or q.get("id", "?")
            return f"CDP 端口与「{name}」冲突，请修改 cdp_port（或在 config.json 中调整）"
    return None


def _auto_labels() -> dict:
    """{provider_id: display_label} for every configured provider.

    Counts same-type providers up to and including this one, saved or not,
    so the Nth provider of a type is always `<prefix>-N` unless the user
    explicitly renamed it. Stable: list order is preserved, labels don't
    shift on reload, and adding a fresh provider never collides with a
    saved sibling because the saved label takes precedence over the
    auto-generated one for that same slot.
    """
    prefix_map = {
        "volcengine": "字节模型",
        "minimax": "MiniMax",
        "deepseek": "DeepSeek",
        "qoder": "Qoder",
    }
    counts: dict = {}
    out: dict = {}
    for p in _app_config.get("providers", []):
        ptype = p.get("type", "")
        counts[ptype] = counts.get(ptype, 0) + 1
        saved = p.get("label", "")
        if saved:
            out[p["id"]] = saved
        else:
            prefix = prefix_map.get(ptype, ptype or "平台")
            out[p["id"]] = f"{prefix}-{counts[ptype]}"
    return out


# ---------------------------------------------------------------------------
# config loading / migration
# ---------------------------------------------------------------------------

def load_config() -> dict:
    """Load config.json, migrating the old single-provider format if needed."""
    if not CONFIG_PATH.exists():
        return {"primary": "", "providers": [], "poll_interval_sec": 10,
                "warning_percent": 80, "critical_percent": 95}
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    # Old format had top-level "cookie" / "csrf_token" -> migrate.
    if "providers" not in cfg and "cookie" in cfg:
        cfg = {
            "primary": "volcengine",
            "poll_interval_sec": cfg.get("poll_interval_sec", 10),
            "warning_percent": cfg.get("warning_percent", 80),
            "critical_percent": cfg.get("critical_percent", 95),
            "providers": [
                {
                    "id": "volcengine",
                    "type": "volcengine",
                    "label": "火山方舟-coding plan",
                    "credentials": {
                        "cookie": cfg["cookie"],
                        "csrf_token": cfg.get("csrf_token", ""),
                        "x_web_id": cfg.get("x_web_id", ""),
                    },
                }
            ],
        }
    cfg.setdefault("primary", cfg["providers"][0]["id"] if cfg.get("providers") else "")
    cfg.setdefault("providers", [])
    cfg.setdefault("poll_interval_sec", 10)
    cfg.setdefault("warning_percent", 80)
    cfg.setdefault("critical_percent", 95)
    cfg.setdefault("theme", "dark")
    return cfg


def save_config(cfg: dict) -> None:
    # Atomic write: dump to a temp file first, then swap it in. A crash or
    # power loss mid-write must not leave a truncated config.json (the user
    # would lose every provider entry on next start).
    data = json.dumps(cfg, indent=2, ensure_ascii=False)
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(data, encoding="utf-8")
    os.replace(tmp, CONFIG_PATH)


_app_config: dict = {}


# ---------------------------------------------------------------------------
# FloatBall
# ---------------------------------------------------------------------------

_user32 = None  # cached WinDLL("user32") with SetWindowPos argtypes set


def _set_window_topmost(hwnd: int) -> bool:
    """Re-insert a window into the topmost z-order band (no move/size/activate).

    argtypes must be declared: without them ctypes passes -1 (HWND_TOPMOST)
    as a 32-bit C int, which truncates to 0x00000000FFFFFFFF on x64 and the
    call fails with an invalid handle -- silently, since callers ignore the
    BOOL return at their peril.
    """
    global _user32
    import ctypes
    from ctypes import wintypes

    if _user32 is None:
        u = ctypes.WinDLL("user32", use_last_error=True)
        u.SetWindowPos.argtypes = [
            wintypes.HWND, wintypes.HWND,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.UINT,
        ]
        u.SetWindowPos.restype = wintypes.BOOL
        _user32 = u
    SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE = 0x1, 0x2, 0x10

    return bool(_user32.SetWindowPos(
        wintypes.HWND(hwnd), wintypes.HWND(-1), 0, 0, 0, 0,
        SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE,
    ))


class FloatBall(QWidget):
    level_cycled = Signal()
    hovered = Signal(bool)
    drag_started = Signal()
    settings_requested = Signal()
    refresh_requested = Signal()
    quit_requested = Signal()

    def __init__(self):
        super().__init__()
        self.snapshot: ProviderSnapshot | None = None
        self.current_level = ""  # level key within the primary provider
        self.warn = 80
        self.crit = 95
        self._error = False
        self._hovered = False
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setMouseTracking(True)
        self.setFixedSize(BALL_SIZE, BALL_SIZE)
        self._drag_offset: QPoint | None = None
        self._drag_press_pos: QPoint | None = None
        self._dragged = False
        self._dragging = False

        # --- Edge docking (Xunlei-style "collapse to a tab") ---
        # When the ball is idle and within _DOCK_PROXIMITY_PX of a screen
        # edge, it slides mostly off-screen, leaving an _DOCK_TAB_WIDTH
        # sliver visible. Hovering that sliver pulls it back out. Drag
        # always disables auto-dock + grants a post-drag grace period.
        self._docked = False
        self._dock_edge: str | None = None  # "left" / "right" / "top" / "bottom"
        self._expanded_pos = self.pos()
        self._last_interaction_ms = 0
        self._drag_released_ms = 0
        self._dock_anim: QPropertyAnimation | None = None
        self._dock_timer = QTimer(self)
        self._dock_timer.setInterval(150)
        self._dock_timer.timeout.connect(self._tick_dock)

    # --- Edge-dock configuration ---
    _DOCK_PROXIMITY_PX = 6    # ball-edge within this distance of screen edge -> can dock
    _DOCK_TAB_WIDTH = 10      # visible sliver when docked (px)
    _DOCK_TAB_TRIGGER_PX = 28 # wider invisible trigger zone so the tab is easy to hit
    _DOCK_IDLE_MS = 1500      # idle time before auto-dock kicks in
    _DOCK_POST_DRAG_MS = 2000 # grace period after the user drops the ball
    _DOCK_ANIM_MS = 220       # slide animation duration

    # --- Topmost self-healing ---
    # Windows can silently drop a topmost tool window below ordinary windows:
    # the WS_EX_TOPMOST bit stays set but the z-order placement is lost (seen
    # live on 2026-09-09 after a virtual-desktop switch). The ball then
    # vanishes behind whatever window covers it while the process keeps
    # running normally. Re-inserting the window into the topmost band is a
    # cheap no-op when the placement is already correct.
    def assert_topmost(self):
        if sys.platform != "win32":
            return
        try:
            if not _set_window_topmost(int(self.winId())):
                _log.debug("assert_topmost SetWindowPos failed")
        except Exception:
            _log.debug("assert_topmost failed", exc_info=True)

    # --- Wake / display-change self-healing ---
    # After sleep/lock the display stack renegotiates: DPI can briefly flip
    # (150% -> 100% -> 150%), topmost z-order gets scrambled, and the ball
    # can end up drawn at the wrong spot -- observed live at bottom-center
    # while its real logical position was bottom-right (the real physical
    # position divided by 1.5). A drag "fixed" it because dragging forces Qt
    # to recompute and re-push geometry to the native window. resync_display
    # does the same push programmatically.
    _WM_POWERBROADCAST = 0x0218
    _WM_DISPLAYCHANGE = 0x007E
    _MSG_OFF_MESSAGE = 8   # x64 MSG layout: HWND(8) then UINT message
    _MSG_OFF_WPARAM = 16

    def resync_display(self):
        """Re-push geometry + topmost so the native window matches Qt state."""
        try:
            self.assert_topmost()
            wh = self.windowHandle()
            if wh is not None:
                # Force QWindow -> native SetWindowPos even when the widget
                # layer believes nothing changed (no-op moves get skipped).
                wh.setGeometry(self.geometry())
            self.update()
        except Exception:
            _log.debug("resync_display failed", exc_info=True)

    def event(self, e):
        if e.type() in (
            QEvent.Type.DevicePixelRatioChange,
            QEvent.Type.ScreenChangeInternal,
        ):
            # Qt re-lays out first; re-push the native side right after.
            QTimer.singleShot(0, self.resync_display)
        return super().event(e)

    def nativeEvent(self, eventType, message):
        try:
            if (
                sys.platform == "win32"
                and bytes(eventType).lower() == b"windows_generic_msg"
            ):
                import ctypes

                addr = int(message)
                code = ctypes.c_uint.from_address(
                    addr + self._MSG_OFF_MESSAGE
                ).value
                if code in (self._WM_POWERBROADCAST, self._WM_DISPLAYCHANGE):
                    QTimer.singleShot(0, self.resync_display)
        except Exception:
            _log.debug("nativeEvent probe failed", exc_info=True)
        return super().nativeEvent(eventType, message)

    def start_dock_watch(self):
        """Begin polling for edge docking. Call once after show()."""
        self._expanded_pos = self.pos()
        self._last_interaction_ms = self._now_ms()
        self._dock_timer.start()

    def stop_dock_watch(self):
        """Stop the dock poll (e.g. on app quit so the timer doesn't fire
        into a destroyed widget)."""
        self._dock_timer.stop()
        if self._dock_anim is not None:
            self._dock_anim.stop()

    @staticmethod
    def _now_ms() -> int:
        import time as _t
        return int(_t.monotonic() * 1000)

    def _current_screen_geometry(self) -> QRect | None:
        """Return the geometry of the screen the ball's CENTER is on.
        Falls back to the primary screen when the cursor isn't over any
        known screen (shouldn't happen, but guards against None)."""
        center = self.pos() + QPoint(BALL_SIZE // 2, BALL_SIZE // 2)
        scr = QApplication.screenAt(center)
        if scr is None:
            scr = QApplication.primaryScreen()
        return scr.geometry() if scr else None

    def _tick_dock(self):
        """Poll: maybe dock, maybe undock."""
        # Bail if a dock/undock animation is already running.
        if self._dock_anim is not None and self._dock_anim.state() == QPropertyAnimation.State.Running:
            return
        if self._dragging:
            # Always reset idle clock while the user is actively dragging.
            self._last_interaction_ms = self._now_ms()
            return
        now = self._now_ms()
        # After a drag ends, give the user time to settle before
        # re-docking (otherwise the ball snaps to the edge the moment
        # they let go, which feels aggressive).
        if now - self._drag_released_ms < self._DOCK_POST_DRAG_MS:
            return
        sg = self._current_screen_geometry()
        if sg is None:
            return
        # Distance from each edge of the ball to the corresponding edge
        # of the screen. Negative = the ball is past the edge (clipped).
        left = self.x() - sg.x()
        right = (sg.x() + sg.width()) - (self.x() + BALL_SIZE)
        top = self.y() - sg.y()
        bottom = (sg.y() + sg.height()) - (self.y() + BALL_SIZE)
        nearest = min(left, right, top, bottom)
        edge = ("left" if left == nearest else
                "right" if right == nearest else
                "top" if top == nearest else "bottom")
        if not self._docked:
            self._maybe_dock(nearest, edge, now)
        else:
            self._maybe_undock(edge)

    def _maybe_dock(self, nearest_dist: int, edge: str, now_ms: int):
        # Idle long enough AND near an edge AND mouse is somewhere other
        # than on the ball -> collapse.
        if nearest_dist > self._DOCK_PROXIMITY_PX:
            return
        if now_ms - self._last_interaction_ms < self._DOCK_IDLE_MS:
            return
        from PySide6.QtGui import QCursor
        cursor = QCursor.pos()
        if self.geometry().contains(cursor):
            return
        self._expanded_pos = self.pos()
        self._dock_to_edge(edge)

    def _maybe_undock(self, edge: str):
        """If the cursor is over the docked tab's trigger zone, undock."""
        from PySide6.QtGui import QCursor
        sg = self._current_screen_geometry()
        if sg is None:
            return
        cursor = QCursor.pos()
        # Build the trigger rect in screen coords. The trigger is
        # _DOCK_TAB_TRIGGER_PX wide (centered on the visible tab) and
        # spans the ball's full height, so the user has a generous
        # landing area even with the visible sliver being tiny.
        cx = self.x() + BALL_SIZE // 2
        cy = self.y() + BALL_SIZE // 2
        if edge in ("left", "right"):
            trig_w = self._DOCK_TAB_TRIGGER_PX
            if edge == "left":
                rx_left, rx_right = sg.x(), sg.x() + trig_w
            else:
                rx_left, rx_right = sg.x() + sg.width() - trig_w, sg.x() + sg.width()
            trig = QRect(rx_left, cy - BALL_SIZE // 2, rx_right - rx_left, BALL_SIZE)
        else:
            trig_h = self._DOCK_TAB_TRIGGER_PX
            if edge == "top":
                ry_top, ry_bot = sg.y(), sg.y() + trig_h
            else:
                ry_top, ry_bot = sg.y() + sg.height() - trig_h, sg.y() + sg.height()
            trig = QRect(cx - BALL_SIZE // 2, ry_top, BALL_SIZE, ry_bot - ry_top)
        if trig.contains(cursor):
            self._undock()

    def _dock_to_edge(self, edge: str):
        """Animate the ball mostly off-screen along `edge`, leaving a tab."""
        sg = self._current_screen_geometry()
        if sg is None:
            return
        x, y = self.x(), self.y()
        if edge == "left":
            target_x = sg.x() - BALL_SIZE + self._DOCK_TAB_WIDTH
        elif edge == "right":
            target_x = sg.x() + sg.width() - self._DOCK_TAB_WIDTH
        elif edge == "top":
            target_y = sg.y() - BALL_SIZE + self._DOCK_TAB_WIDTH
        else:  # bottom
            target_y = sg.y() + sg.height() - self._DOCK_TAB_WIDTH
        self._animate_to(QPoint(target_x if edge in ("left", "right") else x,
                                target_y if edge in ("top", "bottom") else y))
        self._docked = True
        self._dock_edge = edge
        _log.info(f"ball docked to {edge} at {self.pos()} -> target")

    def _undock(self):
        """Animate back to the last expanded position."""
        self._animate_to(self._expanded_pos)
        self._docked = False
        self._dock_edge = None
        self._last_interaction_ms = self._now_ms()  # don't re-dock instantly
        _log.info(f"ball undocked -> {self._expanded_pos}")

    def _animate_to(self, target: QPoint):
        if self._dock_anim is not None:
            self._dock_anim.stop()
        anim = QPropertyAnimation(self, b"pos", self)
        anim.setDuration(self._DOCK_ANIM_MS)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.setStartValue(self.pos())
        anim.setEndValue(target)
        anim.start()
        self._dock_anim = anim

    def refresh_theme(self):
        # repaint() forces immediate synchronous repaint (update() can be
        # suppressed by the graphics effect / event coalescing).
        self.repaint()

    def paintEvent(self, _event):
        th = current_theme()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        # Soft outer glow (theme glow color).
        glow_rect = QRect(0, 0, BALL_SIZE, BALL_SIZE)
        gr, gg, gb, ga = th.ball_glow
        glow_grad = QRadialGradient(glow_rect.center(), BALL_SIZE / 2)
        glow_grad.setColorAt(0.45, QColor(gr, gg, gb, ga))
        glow_grad.setColorAt(1.0, QColor(gr, gg, gb, 0))
        painter.setBrush(QBrush(glow_grad))
        painter.setPen(QPen(QColor(0, 0, 0, 0)))
        painter.drawEllipse(glow_rect)

        # Ball body: gradient from theme ball_center -> ball_edge.
        body = QRect(6, 6, BALL_SIZE - 12, BALL_SIZE - 12)
        grad = QRadialGradient(
            body.center().x() - 10, body.center().y() - 10, body.width() / 2 + 10
        )
        grad.setColorAt(0.0, QColor(th.ball_center))
        grad.setColorAt(1.0, QColor(th.ball_edge))
        painter.setBrush(QBrush(grad))
        painter.setPen(QPen(QColor(th.accent_blue if self._hovered else th.ball_track), 1))
        painter.drawEllipse(body)

        # Subtle inner highlight (top-left, glassy).
        hl_grad = QRadialGradient(
            body.center().x() - 14, body.center().y() - 14, 16
        )
        hl_grad.setColorAt(0.0, QColor(255, 255, 255, 50))
        hl_grad.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.setBrush(QBrush(hl_grad))
        painter.drawEllipse(body)

        # Progress ring: thin, subtle track + colored fill.
        ring_rect = body.adjusted(5, 5, -5, -5)
        ring_w = 4

        if self._error or not self.snapshot or not self.snapshot.levels:
            track = QPen(QColor(th.ball_track), ring_w)
            track.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(track)
            painter.setBrush(QBrush(QColor(0, 0, 0, 0)))
            painter.drawArc(ring_rect, 0, 360 * 16)
            painter.setPen(QColor("#e74c3c" if self._error else th.ball_subtext))
            painter.setFont(QFont("Microsoft YaHei UI", 22, QFont.Weight.Bold))
            painter.drawText(body, Qt.AlignmentFlag.AlignCenter, "!" if self._error else "—")
            return

        q = self.snapshot.get(self.current_level) or self.snapshot.levels[0]

        # Track (empty portion) - theme track color.
        track = QPen(QColor(th.ball_track), ring_w)
        track.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(track)
        painter.setBrush(QBrush(QColor(0, 0, 0, 0)))
        painter.drawArc(ring_rect, 0, 360 * 16)

        ball_text = QColor(th.ball_text)
        ball_subtext = QColor(th.ball_subtext)

        main_rect = QRect(11, 18, BALL_SIZE - 22, 27)
        if q.display_text is not None:
            # 货币没有额度上限，保留中性轨道而不伪造满额度环。
            painter.setPen(ball_text)
            font = QFont("Segoe UI", -1, QFont.Weight.Bold)
            font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, -0.2)
            # 18至12逻辑像素动态适配；超长金额仅中间省略，不取整/换算单位。
            # 原始金额始终保留在快照和详情中。
            for size in range(18, 11, -1):
                font.setPixelSize(size)
                painter.setFont(font)
                metrics = painter.fontMetrics()
                if (metrics.horizontalAdvance(q.display_text) <= main_rect.width()
                        and metrics.height() <= main_rect.height()):
                    break
            painter.drawText(
                main_rect, Qt.AlignmentFlag.AlignCenter, painter.fontMetrics().elidedText(
                    q.display_text, Qt.TextElideMode.ElideMiddle, main_rect.width()),
            )
        else:
            color = percent_color(q.used_percent, self.warn, self.crit)
            fill = QPen(color, ring_w)
            fill.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(fill)
            arc = int(max(0.0, min(100.0, q.used_percent)) / 100.0 * 360 * 16)
            painter.drawArc(ring_rect, 90 * 16, -arc)

            painter.setPen(ball_text)
            text = _fmt_pct(q.used_percent)
            font = QFont("Segoe UI", -1, QFont.Weight.Bold)
            # 两位小数百分比（如 55.70%）在 20px 下会超出圆环，按可用区域自适应字号。
            for size in range(20, 12, -1):
                font.setPixelSize(size)
                painter.setFont(font)
                metrics = painter.fontMetrics()
                if (metrics.horizontalAdvance(text) <= main_rect.width()
                        and metrics.height() <= main_rect.height()):
                    break
            painter.drawText(
                main_rect, Qt.AlignmentFlag.AlignCenter,
                painter.fontMetrics().elidedText(
                    text, Qt.TextElideMode.ElideRight, main_rect.width()),
            )

        # Label line.
        sub_color = QColor(ball_subtext)
        sub_color.setAlpha(220)
        painter.setPen(sub_color)
        font = QFont("Microsoft YaHei UI")
        font.setPixelSize(10)
        painter.setFont(font)
        label_rect = QRect(12, 47, BALL_SIZE - 24, 14)
        suffix = " 已用" if q.display_text is None else ""
        # 为真实已用语义保留空间；过长时先省略限定词（如“· 积分”），再省略维度名。
        label_width = max(0, label_rect.width() - painter.fontMetrics().horizontalAdvance(suffix))
        full_label = _dimension_label(self.snapshot, q)
        label = painter.fontMetrics().elidedText(
            full_label, Qt.TextElideMode.ElideRight, label_width)
        if suffix and label != full_label and " · " in full_label:
            short = full_label.split(" · ", 1)[0]
            if painter.fontMetrics().horizontalAdvance(short) <= label_width:
                label = short
        painter.drawText(label_rect, Qt.AlignmentFlag.AlignCenter, label + suffix)

        # Countdown line (if available).
        if q.reset_timestamp is not None:
            cd_color = QColor(ball_subtext)
            cd_color.setAlpha(200)
            painter.setPen(cd_color)
            font = QFont("Segoe UI")
            font.setPixelSize(10)
            painter.setFont(font)
            painter.drawText(
                QRect(14, 64, BALL_SIZE - 28, 14),
                Qt.AlignmentFlag.AlignCenter, q.countdown(),
            )

    # interaction
    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_press_pos = event.globalPosition().toPoint()
            self._drag_offset = self._drag_press_pos - self.pos()
            self._dragged = False
            self._last_interaction_ms = self._now_ms()

    def mouseMoveEvent(self, event):
        # Any hover motion over the ball counts as interaction (resets
        # the idle clock so the ball doesn't dock while the user is
        # mousing around it).
        self._last_interaction_ms = self._now_ms()
        if self._drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
            if not self._dragged:
                # 按全局光标位移判定真实拖拽，动画移动窗口不应把点击变成拖拽。
                delta = event.globalPosition().toPoint() - self._drag_press_pos
                if delta.manhattanLength() < QApplication.startDragDistance():
                    return
                # 拖拽取得位置控制权，停止收起/展开动画，避免松手后回弹。
                if self._dock_anim is not None:
                    self._dock_anim.stop()
                self._docked = False
                self._dock_edge = None
                self._dragging = True
                self.drag_started.emit()
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            self._dragged = True
            # Dragging pulls the ball out of docked state immediately so
            # the user isn't fighting the auto-dock during positioning.
            if self._docked:
                self._docked = False
                self._dock_edge = None
            # Track the live position so undock returns to where the
            # user actually dropped the ball, not where it was before
            # the previous dock cycle.
            self._expanded_pos = self.pos()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            was_drag = self._dragged
            self._drag_offset = None
            self._drag_press_pos = None
            self._dragged = False
            self._drag_released_ms = self._now_ms()
            self._last_interaction_ms = self._now_ms()
            # Keep _dragging true until next enter so the leave burst is swallowed.
            QTimer.singleShot(0, self._clear_dragging)
            if not was_drag:
                self.level_cycled.emit()

    def _clear_dragging(self):
        self._dragging = False

    def enterEvent(self, event):
        if getattr(self, "_dragging", False):
            return
        self._last_interaction_ms = self._now_ms()
        self._hovered = True
        self.update()
        self.hovered.emit(True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        if getattr(self, "_dragging", False):
            return
        self._last_interaction_ms = self._now_ms()
        self._hovered = False
        self.update()
        self.hovered.emit(False)
        super().leaveEvent(event)

    def contextMenuEvent(self, event):
        self._popup_menu(event.globalPos())

    def _popup_menu(self, pos):
        # Built dynamically by the app so provider list is current.
        if hasattr(self, "_build_menu"):
            menu = self._build_menu()
        else:
            menu = QMenu(self)
        menu.exec(pos)

    def update_snapshot(self, snap: ProviderSnapshot, level_key: str):
        self.snapshot = snap
        self.current_level = level_key
        self.update()

    def set_error(self, errored: bool):
        self._error = errored
        self.update()

    def has_valid_snapshot(self) -> bool:
        """True when the ball shows real data, not the red '!' error state.

        Used to decide whether hovering pops the detail card: before any
        provider is configured or has fetched successfully we keep it hidden.
        """
        return self.snapshot is not None and not self._error


# ---------------------------------------------------------------------------
# DetailCard
# ---------------------------------------------------------------------------

class _ProgressBar(QProgressBar):
    """Slim colored progress bar; color set via stylesheet per state."""

    def __init__(self):
        super().__init__()
        self.setRange(0, 1000)
        self.setTextVisible(False)
        self.setFixedHeight(6)
        self._color = "#2ecc71"

    def set_value(self, used_percent: float, color: QColor):
        self._color = color.name()
        self.setValue(int(used_percent * 10))
        self.setStyleSheet(
            f"QProgressBar {{ background: {current_theme().ball_track}; border: none;"
            " border-radius: 3px; }"
            f"QProgressBar::chunk {{ background: {self._color}; border-radius: 3px; }}"
        )


def _make_provider_card(snap: ProviderSnapshot, is_primary: bool,
                        warn: float, crit: float, level_key: str = "") -> QFrame:
    """Build one provider's detail block as a QFrame."""
    th = current_theme()
    card = QFrame()
    card.setObjectName("providerCard")
    if th.nested_cards:
        border = th.primary_border if is_primary else th.subcard_border
        bg = th.subcard_bg
        radius = "18px"
    else:
        # Light flat mode: transparent bg, only primary gets a bottom accent.
        border = "transparent"
        bg = "transparent"
        radius = "18px"
    card.setStyleSheet(
        f"#providerCard {{ background: {bg}; border: 1px solid {border};"
        f" border-radius: {radius}; }}"
    )
    layout = QVBoxLayout(card)
    layout.setContentsMargins(16, 16, 16, 16)
    layout.setSpacing(12)

    def label(text, color=th.card_subtext, size=12, weight=400):
        widget = QLabel(text)
        widget.setTextFormat(Qt.TextFormat.PlainText)
        widget.setWordWrap(True)
        widget.setMinimumWidth(0)
        widget.setStyleSheet(f"color: {color}; font-size: {size}px;"
                            f" font-weight: {weight}; background: transparent;")
        return widget

    # Title row.
    title_row = QHBoxLayout()
    title_row.setContentsMargins(0, 0, 0, 0)
    title_row.setSpacing(8)
    name = _ElidedLabel(_provider_label(snap.provider_id))
    name.setStyleSheet(
        f"color: {th.card_text}; font-size: 14px; font-weight: 600; background: transparent;"
    )
    title_row.addWidget(name, 1)
    if is_primary:
        tag = label("主账户", th.accent_blue, 11, 600)
        tag.setWordWrap(False)
        title_row.addWidget(tag)
    title_row.addStretch(0)
    layout.addLayout(title_row)
    ratios = [q.used_percent for q in snap.levels if q.display_text is None]
    peak = max(ratios, default=0)
    state = ("获取失败" if not snap.ok else "暂无额度" if not snap.levels else
             "额度告急" if peak >= crit else "额度偏低" if peak >= warn else
             "余额已同步" if not ratios else "额度正常")
    state_color = "#e74c3c" if not snap.ok else percent_color(peak, warn, crit).name()
    layout.addWidget(label(state, state_color, 12, 600))
    if not snap.ok:
        err = label(snap.error or "暂时无法获取，请刷新或检查登录状态", "#e74c3c")
        err.setToolTip(snap.error)
        layout.addWidget(err)
        return card
    if not snap.levels:
        layout.addWidget(label("尚无可展示的数据，请刷新或检查账户设置。"))
        return card

    # 关键数字优先展示余额；比例维度只展示真实剩余比例，不推算积分数量。
    main = (snap.get("balance") or snap.get(level_key) or snap.levels[0])
    if main.display_text is not None:
        heading = "货币余额" if main.level == "balance" else _dimension_label(snap, main)
        value, value_color = main.display_text, th.accent_balance
    else:
        heading = f"{_dimension_label(snap, main)} · 剩余额度"
        value, value_color = _fmt_pct(main.remaining_percent), th.card_text
    layout.addWidget(label(heading))
    layout.addWidget(label(value, value_color, 28, 600))

    for q in snap.levels:
        if q.display_text is not None:
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(8)
            row.addWidget(label(_dimension_label(snap, q)), 1)
            row.addWidget(label(q.display_text, th.accent_balance, 14, 600))
            layout.addLayout(row)
        else:
            # Label + percentage on top, full-width bar below.
            layout.addWidget(label(_dimension_label(snap, q), th.card_text, 12, 600))
            layout.addWidget(label(
                f"已用 {_fmt_pct(q.used_percent)}    剩余 {_fmt_pct(q.remaining_percent)}"))
            bar = _ProgressBar()
            bar.set_value(q.used_percent, percent_color(q.used_percent, warn, crit))
            layout.addWidget(bar)
    for q in snap.levels:
        # Countdown to next reset on its own line.
        if q.reset_timestamp is not None:
            layout.addWidget(label(f"{q.label} · 距重置 {q.countdown()}", th.card_footer, 11))
    for line in snap.extra_lines:
        layout.addWidget(label(line, th.card_footer, 11))
    return card


class DetailCard(QWidget):
    hovered = Signal(bool)
    refresh_requested = Signal()
    settings_requested = Signal()

    def __init__(self):
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setMouseTracking(True)
        self.setFont(QFont("Microsoft YaHei UI", 9))
        self._render_args = None
        self._anchor_rect = None
        self._theme_name = ""
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        self._container = QWidget(self)
        self._container.setObjectName("detailSurface")
        root.addWidget(self._container)
        surface = QVBoxLayout(self._container)
        surface.setContentsMargins(0, 0, 0, 0)
        surface.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        self._scroll = QScrollArea()
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setWidgetResizable(True)
        self._scroll.setMinimumSize(0, 0)
        self._content = QWidget()
        self._outer = QVBoxLayout(self._content)
        self._outer.setContentsMargins(16, 16, 16, 16)
        self._outer.setSpacing(12)
        self._title = QLabel("账户详情")
        self._outer.addWidget(self._title)
        self._cards_layout = QVBoxLayout()
        self._cards_layout.setSpacing(12)
        self._outer.addLayout(self._cards_layout)
        self._updated = QLabel("尚未获取数据")
        self._updated.setWordWrap(True)
        self._outer.addWidget(self._updated)
        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.refresh_btn = QPushButton("刷新")
        self.settings_btn = QPushButton("设置")
        self.refresh_btn.clicked.connect(self.refresh_requested)
        self.settings_btn.clicked.connect(self.settings_requested)
        actions.addWidget(self.refresh_btn, 1)
        actions.addWidget(self.settings_btn, 1)
        self._outer.addLayout(actions)
        self._scroll.setWidget(self._content)
        surface.addWidget(self._scroll)
        # Soft drop shadow on the card.
        self._shadow = QGraphicsDropShadowEffect(self._container)
        self._shadow.setBlurRadius(18)
        self._shadow.setOffset(0, 3)
        self._container.setGraphicsEffect(self._shadow)
        self.refresh_theme()
        self._fit_height()

    def refresh_theme(self):
        th = current_theme()
        if self._theme_name == th.name:
            return
        self._theme_name = th.name
        self._container.setStyleSheet(
            f"QWidget#detailSurface {{ background-color: {th.card_bg}; border-radius: 20px;"
            f" border: 1px solid {th.card_border}; }}"
            "QScrollArea { background: transparent; border: none; }"
            "QScrollArea > QWidget > QWidget { background: transparent; }"
            f"QPushButton {{ background: {th.subcard_bg}; color: {th.card_text};"
            f" border: 1px solid {th.card_border}; border-radius: 8px; padding: 8px 12px; }}"
            f"QPushButton:hover, QPushButton:focus {{ border-color: {th.accent_blue}; color: {th.accent_blue}; }}"
            f"QPushButton:pressed {{ background: {th.ball_track}; }}"
        )
        self._shadow.setColor(QColor(15, 25, 48, 60 if th.name == "light" else 100))
        self._title.setStyleSheet(
            f"color: {th.card_text}; font-size: 13px; font-weight: 600; background: transparent;"
        )
        self._updated.setStyleSheet(
            f"color: {th.card_footer}; font-size: 11px; background: transparent;"
        )
        if self._render_args is not None:
            self.render_snapshots(*self._render_args)

    def resizeEvent(self, event):
        # Keep the rounded-bg container filling the card.
        super().resizeEvent(event)

    def enterEvent(self, event):
        self.hovered.emit(True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.hovered.emit(False)
        super().leaveEvent(event)

    def render_snapshots(self, snapshots: list[ProviderSnapshot], primary_id: str,
                         warn: float, crit: float, updated_at: int | None = None,
                         level_key: str = ""):
        primary = next((s for s in snapshots if s.provider_id == primary_id), None)
        self._render_args = ([primary] if primary else [], primary_id, warn, crit, None, level_key)
        # Clear old cards.
        while self._cards_layout.count():
            item = self._cards_layout.takeAt(0)
            w = item.widget()
            if w:
                w.setParent(None)
                w.deleteLater()
        if primary:
            self._cards_layout.addWidget(_make_provider_card(primary, True, warn, crit, level_key))
        self._title.setText("账户详情" if primary else "尚未获取主账户数据")
        self._updated.setText(
            f"{'获取于' if primary.ok else '尝试获取于'} "
            f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(primary.fetched_at))}"
            if primary and primary.fetched_at else "暂无获取时间"
        )
        self._fit_height()
        # Compute height on next tick so layout has settled after reparent.
        QTimer.singleShot(0, self._fit_height)

    def place_next_to(self, ball_rect: QRect):
        self._anchor_rect = QRect(ball_rect)
        self._fit_height()

    def _fit_height(self):
        """Compute card height by summing all child widget heights."""
        area = _available_geometry(self._anchor_rect.center() if self._anchor_rect else self.pos())
        width = min(CARD_WIDTH, max(1, area.width()))
        max_height = max(1, area.height())
        # 内容可用宽度 = 卡片宽 - 根布局边距(8*2) - 内容布局边距(16*2)。
        content_width = max(1, width - 48)
        self._outer.activate()
        # Walk every widget in the container and sum their heights + spacing.
        total = self._outer.totalHeightForWidth(content_width)
        if total < 0:
            total = self._outer.sizeHint().height()
        if total + 16 > max_height:
            # 出现纵向滚动条时内容宽度再减滚动条宽度，避免换行高度算少。
            scrolled = self._outer.totalHeightForWidth(max(1, content_width - 10))
            if scrolled > total:
                total = scrolled
        self.setFixedSize(width, min(max(total + 16, 80), max_height))
        if self._anchor_rect is not None:
            ball = self._anchor_rect
            x = ball.left() - self.width() - 8
            if x < area.left():
                x = ball.right() + 9
            x = max(area.left(), min(x, area.right() - self.width() + 1))
            y = max(area.top(), min(ball.top(), area.bottom() - self.height() + 1))
            self.move(x, y)


def _provider_label(pid: str) -> str:
    return _auto_labels().get(pid, pid)


# ---------------------------------------------------------------------------
# Settings dialog (multi-provider)
# ---------------------------------------------------------------------------

class _QoderCookieProbe(QThread):
    """Single-shot, non-intrusive: ask Chrome if the qoder session cookie
    is present. Reuses the user's existing tab via Network.getCookies -- no
    new tab, no navigation, no focus theft. Takes ~50 ms.

    Polled every 3 s after the user clicks "打开 Qoder 登录窗口" so the
    settings dialog's status line flips to ✓ as soon as login completes.

    Carries the provider id it probed: with multiple qoder accounts the
    user may switch the editor mid-poll, and a stale probe must be ignored
    by the handlers (it belongs to a provider that is no longer edited).
    """

    ok = Signal(str)  # provider_id
    fail = Signal(str, str)  # provider_id, message

    def __init__(self, port: int, provider_id: str, parent=None):
        super().__init__(parent)
        self._port = port
        self._provider_id = provider_id

    def run(self) -> None:
        from providers.qoder import QoderCdp

        try:
            if QoderCdp(self._port).has_session_cookie():
                self.ok.emit(self._provider_id)
            else:
                self.fail.emit(self._provider_id, "no cookie")
        except Exception as e:
            self.fail.emit(self._provider_id, str(e))


class _QoderCloseBrowser(QThread):
    """Close the qoder Chrome on a background thread (Browser.close can block
    up to ~10s waiting for the debug port to free up).

    Triggered from the settings dialog the moment the cookie probe flips to
    OK, so the user doesn't have to close the window themselves. Mirrors
    Volcengine's "auto-close after login" UX: the dialog-initiated close is
    the snappy path, and QoderProvider.fetch() is the safety net for the
    race where a fetch starts before this thread finishes.
    """

    def __init__(self, port: int, profile_dir=None, parent=None):
        super().__init__(parent)
        self._port = port
        self._profile_dir = profile_dir

    def run(self) -> None:
        from providers.qoder import QoderCdp, close_browser, profile_op

        try:
            # Hold THIS instance's profile lock -- the SAME lock fetch() uses
            # (multi-account split the single profile lock per profile dir).
            # A concurrent fetch() respawning headless Chrome mid-close would
            # otherwise race this close for the profile's Chrome singleton
            # (one of the two dies -> flash-close / spawn timeout).
            # ProfileBusy just means a fetch holds it -- harmless, the fetch
            # closes the logged-in window itself in that case.
            with profile_op(profile_dir=self._profile_dir):
                close_browser(QoderCdp(self._port, profile_dir=self._profile_dir))
        except Exception:
            pass


class _VolcengineLoginCheck(QThread):
    """Single-shot login check for volcengine: run the REAL quota API fetch
    inside an existing console tab (via VolcengineCdp.verify_session).

    Cookie presence alone is NOT trusted here: expired cookies linger in the
    shared profile, which made the old probe report "登录成功" the instant the
    login window opened -- the window was then auto-closed before the user
    could re-login. Only a 200 with quota data counts as logged in.

    When no login window is open (normal settings-dialog probe), the headless
    polling Chrome on DEFAULT_PORT is the session holder, so we spawn it if
    needed and verify there.

    Emits ``ok(snapshot_or_none)``: when verify_session returns a valid
    payload the parsed ProviderSnapshot is forwarded so the dialog can push
    it directly to the ball, avoiding a redundant headless fetch (~2-3 s
    saved off the post-login ball-update latency). None means valid session
    but the parse failed -- caller should fall back to refresh().
    """

    ok = Signal(str, object)  # provider_id, snapshot_or_none
    fail = Signal(str, str)   # provider_id, message

    def __init__(self, headless_port: int, login_port: int, profile_dir,
                 provider=None, require_window: bool = False,
                 provider_id: str | None = None, parent=None):
        super().__init__(parent)
        self._headless_port = headless_port
        self._login_port = login_port
        self._profile_dir = profile_dir
        self._provider_id = provider_id
        # True while polling the login flow: the login window must be open,
        # so if it's gone the probe fails fast instead of spawning headless
        # Chrome for a login the user already gave up on.
        self._require_window = require_window
        # VolcengineProvider instance used to parse the raw fetch result
        # into a ProviderSnapshot (so we can hand the data straight to the
        # ball instead of re-fetching on the headless Chrome).
        self._provider = provider

    def run(self) -> None:
        from providers.volcengine_cdp import (
            ProfileBusy,
            VolcengineCdp,
            profile_op,
            session_is_valid,
        )

        try:
            login_cdp = VolcengineCdp(self._login_port, self._profile_dir)
            if login_cdp.is_alive(timeout=0.5):
                res = login_cdp.verify_session()
            elif self._require_window:
                self.fail.emit(self._provider_id, "登录窗口已关闭")
                return
            else:
                # No login window open: THIS instance's headless polling
                # Chrome is the session holder. spawn() is a no-op when it's
                # already up. A fresh headless instance only has about:blank,
                # so the check must be allowed to open an (invisible) tab.
                headless = VolcengineCdp(self._headless_port, self._profile_dir)
                with profile_op(profile_dir=self._profile_dir):
                    headless.spawn(headless=True)
                    res = headless.verify_session(allow_navigate=True)
            if session_is_valid(res):
                # Forward the parsed snapshot if we can -- the dialog will
                # use it instead of triggering a redundant headless fetch.
                snap = None
                if self._provider is not None:
                    try:
                        snap = self._provider.parse_result(res)
                    except Exception as parse_err:
                        _log.warning(f"probe: parse_result failed, "
                                     f"caller will fall back to refresh: {parse_err}")
                self.ok.emit(self._provider_id, snap)
            else:
                self.fail.emit(self._provider_id,
                               f"verify: status={res and res.get('status')}")
        except ProfileBusy:
            # A fetch cycle or the login button holds the profile; retry on
            # the next poll tick instead of failing loudly.
            self.fail.emit(self._provider_id, "系统正忙，稍后自动重试")
        except Exception as e:
            self.fail.emit(self._provider_id, str(e))


class _FetchWorker(QThread):
    """Runs every provider's fetch() off the UI thread.

    CDP-based providers (volcengine / qoder) can block for tens of seconds:
    spawning headless Chrome (up to 10 s), waiting for page load (up to 30 s),
    waiting for the in-page fetch (up to 40 s). Running that on the UI thread
    froze the whole app -- including the modal settings dialog -- whenever a
    poll coincided with a slow or stuck Chrome.

    Emits ``done`` with {provider_id: ProviderSnapshot} as each provider
    finishes (one emit per provider, a single-item dict). The ball only
    renders the primary provider, so emitting incrementally lets a fast
    primary land on screen without waiting out the slowest CDP provider
    in the cycle. A provider whose fetch raised LoginWindowOpen (volcengine
    login window open, user mid-login) is simply omitted: the ball keeps
    the last good snapshot instead of flashing an error.
    """

    done = Signal(dict)

    def __init__(self, providers: dict, parent=None):
        super().__init__(parent)
        self._providers = providers

    def run(self) -> None:
        from providers.volcengine_cdp import LoginWindowOpen

        for pid, p in self._providers.items():
            try:
                snap = p.fetch()
                if snap.ok:
                    _log.debug(f"fetch {pid}: ok ({len(snap.levels)} levels)")
                else:
                    _log.warning(f"fetch {pid}: not ok - {snap.error}")
            except LoginWindowOpen as e:
                _log.info(f"fetch {pid}: skipped ({e})")
                continue
            except Exception as e:
                _log.warning(f"fetch {pid}: exception {type(e).__name__}: {e}")
                snap = ProviderSnapshot(
                    provider_id=pid, ok=False, error=str(e)
                )
            self.done.emit({pid: snap})


class SettingsDialog(QDialog):
    theme_changed = Signal()
    applied = Signal()  # emitted on "保存": persist + take effect WITHOUT closing
    # Emitted when a provider login completes (qoder / volcengine probe ok).
    # Deliberately separate from `applied`: a login must refresh the ball
    # immediately, but must NOT save_config() -- the dialog may be mid-edit
    # (e.g. the user just deleted a provider to reconfigure), and persisting
    # that half-edited state on login-success is how a config once ended up
    # with providers=[] and primary='' on disk.
    login_completed = Signal()
    # Emitted from reject() AFTER _app_config has been rolled back to the
    # pre-dialog snapshot. MainWindow listens to rebuild self.providers and
    # refresh the ball so the rolled-back state takes effect immediately
    # (otherwise the user sees the half-edited provider still being polled
    # even after cancelling).
    cancelled = Signal()

    def __init__(self, parent=None, initial_login: dict[str, bool] | None = None):
        super().__init__(parent)
        self.setWindowTitle("Coding Plan 监控 - 设置")
        self.setModal(True)
        self.setFont(QFont("Microsoft YaHei UI", 9))
        self._editing_index: int | None = None
        self._original_theme = _app_config.get("theme", "dark")
        # Per-provider login state seeded from the current ball snapshots.
        # Avoids the "暂无登录信息" -> "登录成功" flash on dialog open when
        # the user is already logged in. Keyed by provider id; providers
        # missing from the dict default to not-logged-in.
        self._initial_login = dict(initial_login or {})
        # Snapshot of _app_config at dialog-open time. Captures the exact
        # state we should restore to on cancel/close so unsaved adds,
        # deletes, label edits, primary changes, and theme tweaks all roll
        # back atomically. Without this, closing with X/取消 after editing
        # leaked the in-memory mutations to the next dialog open (because
        # _app_config is module-level and never reverted).
        import copy as _copy
        self._saved_config_snapshot = _copy.deepcopy(_app_config)
        self._apply_theme_style()
        self._build()
        self._fit_to_screen()

    def _fit_to_screen(self, anchor: QPoint | None = None):
        area = _available_geometry(anchor)
        width, height = max(1, area.width() - 32), max(1, area.height() - 32)
        self.setMinimumSize(min(560, width), min(380, height))
        self.setMaximumSize(width, height)
        self.resize(min(920, width), min(700, height))

    def resizeEvent(self, event):
        if hasattr(self, "_side_scroll"):
            self._side_scroll.setFixedWidth(max(164, min(204, self.width() * 27 // 100)))
        super().resizeEvent(event)

    def _apply_theme_style(self):
        th = current_theme()
        if th.name == "dark":
            bg, sidebar, card, input_bg = "#1d2639", "#182033", "#232e44", "#1c263b"
            border, border_strong, divider = "#36435e", "#46536e", "#2e3a53"
            text, subtext, muted = "#edf2ff", "#a9b8d4", "#8191ad"
            accent, accent_fg, accent_hover = "#a4b1ff", "#161d2c", "#b9c4ff"
            accent_soft, hover = "rgba(164,177,255,0.14)", "rgba(255,255,255,0.05)"
            danger, danger_soft = "#f08a8a", "rgba(231,76,60,0.16)"
            success, warning = "#68d6c4", "#e8b25c"
        else:
            bg, sidebar, card, input_bg = "#f7f9ff", "#eef2fc", "#ffffff", "#ffffff"
            border, border_strong, divider = "#d6def1", "#c2cde4", "#e3e9f5"
            text, subtext, muted = "#25304b", "#5b6880", "#7c89a1"
            accent, accent_fg, accent_hover = "#626bd6", "#ffffff", "#5560c9"
            accent_soft, hover = "rgba(98,107,214,0.10)", "#f1f4fd"
            danger, danger_soft = "#d9534f", "rgba(231,76,60,0.10)"
            success, warning = "#148477", "#b87512"
        self._th = th
        self._c_bg, self._c_sidebar, self._c_card, self._c_input = bg, sidebar, card, input_bg
        self._c_panel = card
        self._c_border, self._c_border_strong, self._c_div = border, border_strong, divider
        self._c_text, self._c_sub, self._c_muted = text, subtext, muted
        self._c_accent, self._c_accent_fg, self._c_accent_hover = accent, accent_fg, accent_hover
        self._c_accent_soft, self._c_hover = accent_soft, hover
        self._c_danger, self._c_danger_soft = danger, danger_soft
        self._c_success, self._c_warning = success, warning
        self.setStyleSheet(f"""
            QDialog {{ background: {bg}; }}
            QWidget#pageRoot {{ background: {bg}; }}
            QWidget#rightArea {{ background: {bg}; }}
            QScrollArea {{ background: transparent; border: none; }}
            QScrollArea > QWidget > QWidget {{ background: transparent; }}
            QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
            QScrollBar::handle:vertical {{ background: {border_strong}; min-height: 28px; border-radius: 4px; }}
            QScrollBar::handle:vertical:hover {{ background: {muted}; }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
            QLabel {{ color: {text}; font-size: 13px; background: transparent; }}
            QLabel#dialogTitle {{ color: {text}; font-size: 16px; font-weight: 600; }}
            QLabel#dialogSub {{ color: {muted}; font-size: 12px; }}
            QLabel#dot {{ background: {accent}; border-radius: 4px; }}
            QLabel#pageTitle {{ color: {text}; font-size: 20px; font-weight: 600; }}
            QLabel#pageSub {{ color: {subtext}; font-size: 13px; }}
            QLabel#sectionTitle {{ color: {text}; font-size: 15px; font-weight: 600; }}
            QLabel#rowLabel {{ color: {text}; font-size: 13px; font-weight: 500; }}
            QLabel#rowDesc {{ color: {subtext}; font-size: 12px; }}
            QLabel#rowValue {{ color: {subtext}; font-size: 13px; }}
            QLabel#inlineHint {{ color: {muted}; font-size: 12px; }}
            QLabel#navGroup {{ color: {muted}; font-size: 11px; font-weight: 600; padding: 8px 8px 4px 8px; }}
            QLabel#navItem {{ color: {text}; font-size: 13px; }}
            QLabel#addHint {{ color: {muted}; font-size: 11px; font-weight: 600; padding: 0 8px 4px 8px; }}
            QListWidget {{ background: transparent; border: none; font-size: 13px; outline: none; }}
            QListWidget::item {{ padding: 0; border: none; background: transparent; }}
            QComboBox {{
                background: {input_bg}; border: 1px solid {border_strong}; border-radius: 8px;
                padding: 0 8px 0 10px; font-size: 13px; color: {text};
                selection-background-color: {accent}; selection-color: {accent_fg};
            }}
            QComboBox:hover {{ border-color: {accent}; }}
            QComboBox:focus, QComboBox:on {{ border: 1px solid {accent}; }}
            QComboBox::drop-down {{
                subcontrol-origin: padding; subcontrol-position: center right;
                width: 28px; border: none; background: transparent;
            }}
            QComboBox::down-arrow {{ image: none; width: 0px; height: 0px; }}
            QComboBox QAbstractItemView {{
                background: {card}; border: 1px solid {border_strong}; border-radius: 8px;
                padding: 4px; outline: none; color: {text};
                selection-background-color: {accent_soft}; selection-color: {text};
            }}
            QComboBox QAbstractItemView::item {{ min-height: 26px; padding: 2px 6px; }}
            QLineEdit, QTextEdit, QSpinBox {{
                background: {input_bg}; border: 1px solid {border_strong}; border-radius: 8px;
                padding: 0 10px; font-size: 13px; color: {text};
                selection-background-color: {accent}; selection-color: {accent_fg};
            }}
            QLineEdit:hover {{ border-color: {accent}; }}
            QLineEdit:focus, QTextEdit:focus, QSpinBox:focus {{ border: 1px solid {accent}; }}
            QLineEdit[error="true"] {{ border: 1px solid {danger}; }}
            QPushButton {{
                background-color: {card}; border: 1px solid {border_strong}; border-radius: 8px;
                padding: 0 14px; color: {text}; font-size: 13px; font-weight: 500;
            }}
            QPushButton:hover {{ background-color: {hover}; border-color: {accent}; }}
            QPushButton:pressed {{ background-color: {accent_soft}; }}
            QPushButton:focus {{ border-color: {accent}; }}
            QPushButton:disabled {{ color: {muted}; background-color: transparent; border-color: {divider}; }}
            QPushButton#primary {{
                background-color: {accent}; border: 1px solid {accent};
                color: {accent_fg}; font-weight: 600;
            }}
            QPushButton#primary:hover {{ background-color: {accent_hover}; border-color: {accent_hover}; }}
            QPushButton#primary:pressed {{ background-color: {accent}; }}
            QPushButton#addBtn {{ padding: 0; min-width: 44px; }}
            QPushButton#deleteAccount {{
                background: transparent; border: none; border-radius: 8px; padding: 0; min-width: 32px;
            }}
            QPushButton#deleteAccount:hover, QPushButton#deleteAccount:focus {{
                background: {danger_soft}; border: none;
            }}
            QWidget#titleBar {{ background: {bg}; border-bottom: 1px solid {divider}; }}
            QWidget#sidebar {{ background: {sidebar}; border-right: 1px solid {divider}; }}
            QWidget#footer {{ background: {bg}; border-top: 1px solid {divider}; }}
            QWidget#footer QPushButton {{ min-width: 52px; }}
            QFrame#settingsCard {{
                background: {card}; border: 1px solid {border}; border-radius: 16px;
            }}
            QFrame#rowSeparator {{ background: {divider}; border: none; max-height: 1px; }}
            QSlider::groove:horizontal {{ height: 4px; background: {border}; border-radius: 2px; }}
            QSlider::sub-page:horizontal {{ background: {accent}; border-radius: 2px; }}
            QSlider::handle:horizontal {{ width: 14px; margin: -6px 0; border-radius: 7px;
                background: {accent}; }}
        """)

    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)

        # Title bar.
        self._title_bar = title_bar = QWidget()
        title_bar.setObjectName("titleBar")
        title_bar.setFixedHeight(52)
        tb = QHBoxLayout(title_bar)
        tb.setContentsMargins(20, 0, 20, 0)
        tb.setSpacing(10)
        self._dot = dot = QLabel()
        dot.setObjectName("dot")
        dot.setFixedSize(8, 8)
        tb.addWidget(dot)
        t = QLabel("设置")
        t.setObjectName("dialogTitle")
        tb.addWidget(t)
        app_name = QLabel("Coding Plan 监控")
        app_name.setObjectName("dialogSub")
        tb.addWidget(app_name)
        tb.addStretch()
        root.addWidget(title_bar)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        # ---- Left sidebar ----
        self._side = side = QWidget()
        side.setObjectName("sidebar")
        sl = QVBoxLayout(side)
        sl.setContentsMargins(10, 10, 10, 12)
        sl.setSpacing(0)

        sl.addWidget(self._navgroup("账户"))
        self.list_widget = QListWidget()
        self.list_widget.setMinimumSize(0, 84)
        self.list_widget.setSpacing(2)
        self.list_widget.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        self.list_widget.currentRowChanged.connect(self._on_select_row)
        sl.addWidget(self.list_widget, 1)
        # Add provider area (no label input: name is auto-generated when a
        # provider is selected — see _default_label_for).
        add_hint = QLabel("添加账户")
        add_hint.setObjectName("addHint")
        sl.addWidget(add_hint)
        self.type_combo = _Combo()
        self.type_combo.setFixedHeight(32)
        self.type_combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.type_combo.setMinimumWidth(0)
        from providers import PROVIDER_REGISTRY
        for tname, _cls in PROVIDER_REGISTRY.items():
            self.type_combo.addItem(_PROVIDER_TYPE_LABELS.get(tname, tname), tname)
        add_row = QHBoxLayout()
        add_row.setContentsMargins(0, 0, 0, 0)
        add_row.setSpacing(6)
        add_row.addWidget(self.type_combo, 1)
        self.add_btn = QPushButton("添加")
        self.add_btn.setObjectName("addBtn")
        self.add_btn.setFixedHeight(32)
        self.add_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.add_btn.clicked.connect(self._add_provider)
        add_row.addWidget(self.add_btn)
        sl.addLayout(add_row)

        sl.addSpacing(10)
        sl.addWidget(self._navgroup("通用"))
        self._nav_btns: list[QPushButton] = []
        for label, page_idx in [("外观", 1), ("关于", 2)]:
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.setFixedHeight(32)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _=False, x=page_idx: self._show_page(x))
            self._nav_btns.append(btn)
            sl.addWidget(btn)
        self._side_scroll = QScrollArea()
        self._side_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._side_scroll.setWidgetResizable(True)
        self._side_scroll.setMinimumSize(0, 0)
        self._side_scroll.setFixedWidth(204)
        self._side_scroll.setWidget(side)
        body.addWidget(self._side_scroll)

        # ---- Right pane: stack + shared footer ----
        self._right_area = right_area = QWidget()
        right_area.setObjectName("rightArea")
        ra = QVBoxLayout(right_area)
        ra.setContentsMargins(0, 0, 0, 0)
        ra.setSpacing(0)

        self.stack = QStackedWidget()
        prov_page = QWidget()
        self._build_provider_page(prov_page)
        self.stack.addWidget(prov_page)
        app_page = QWidget()
        self._build_appearance_page(app_page)
        self.stack.addWidget(app_page)
        about_page = QWidget()
        self._build_about_page(about_page)
        self.stack.addWidget(about_page)
        self._right_scroll = QScrollArea()
        self._right_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._right_scroll.setWidgetResizable(True)
        self._right_scroll.setMinimumSize(0, 0)
        self._right_scroll.setWidget(self.stack)
        ra.addWidget(self._right_scroll, 1)

        # Shared footer (always visible regardless of page).
        # Three buttons: 取消 (close, discard changes), 应用 (save and stay
        # open for further tweaking), 保存 (save and close the dialog).
        self._footer_widget = footer_widget = QWidget()
        footer_widget.setObjectName("footer")
        fw = QHBoxLayout(footer_widget)
        fw.setContentsMargins(20, 12, 20, 12)
        fw.setSpacing(8)
        fw.addStretch()
        cancel_btn = QPushButton("取消")
        cancel_btn.setFixedHeight(34)
        cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel_btn.clicked.connect(self.reject)
        fw.addWidget(cancel_btn)
        self.apply_btn = apply_btn = QPushButton("应用")
        apply_btn.setFixedHeight(34)
        apply_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        apply_btn.clicked.connect(self.apply)
        fw.addWidget(apply_btn)
        save_btn = QPushButton("保存")
        save_btn.setObjectName("primary")
        save_btn.setFixedHeight(34)
        save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        save_btn.clicked.connect(self.accept)
        fw.addWidget(save_btn)
        body.addWidget(right_area, 1)
        root.addLayout(body, 1)
        root.addWidget(footer_widget)
        self._refresh_dialog_styles()
        self._reload_list()

    def _show_page(self, idx: int):
        """Switch the stacked page and update nav button checked states."""
        self._commit_editor()
        self._editing_index = None
        # clearSelection() alone leaves currentIndex intact, so re-clicking
        # the previously-current provider row would not emit
        # currentRowChanged and the page would never switch back. Reset the
        # current row too (guarded row<0 in _on_select_row makes this safe).
        self.list_widget.setCurrentRow(-1)
        for i, btn in enumerate(self._nav_btns):
            btn.setChecked(i + 1 == idx)
        self.stack.setCurrentIndex(idx)

    def _build_provider_page(self, page):
        page.setObjectName("pageRoot")
        v = QVBoxLayout(page)
        v.setContentsMargins(28, 22, 28, 32)
        v.setSpacing(18)

        header = QWidget()
        hl = QVBoxLayout(header)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(4)
        self.prov_title = _ElidedLabel("")
        self.prov_title.setObjectName("pageTitle")
        hl.addWidget(self.prov_title)
        self.prov_sub = QLabel("")
        self.prov_sub.setObjectName("pageSub")
        hl.addWidget(self.prov_sub)
        v.addWidget(header)

        # Basic fields (all providers). ID is auto-generated and not editable.
        self.label_edit = QLineEdit()
        self.label_edit.setFixedHeight(34)
        self.label_edit.setPlaceholderText("如 火山方舟")
        self.info_frame = QFrame()
        info_layout = QVBoxLayout(self.info_frame)
        info_layout.setContentsMargins(0, 0, 0, 0)
        info_layout.setSpacing(8)
        info_layout.addWidget(self._section_label("基本信息"))
        card, cl = self._settings_card()
        self._add_card_rows(cl, [
            self._settings_row("显示名", below=self.label_edit),
        ])
        info_layout.addWidget(card)
        v.addWidget(self.info_frame)

        # Volcengine-specific login section - hidden for other types.
        self.volc_frame = QFrame()
        volc_layout = QVBoxLayout(self.volc_frame)
        volc_layout.setContentsMargins(0, 0, 0, 0)
        volc_layout.setSpacing(8)
        volc_layout.addWidget(self._section_label("登录"))
        self.volc_status_label = QLabel()
        self.volc_status_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        # Seed from the ball's current snapshot state so a logged-in user
        # sees 登录成功 immediately instead of a 1-3 s flash while the
        # open-time CDP probe runs.
        self._set_volc_status(self._seeded_login_state("volcengine", "logged_in", "no_login"))
        self.volc_login_btn = QPushButton("打开登录窗口")
        self.volc_login_btn.setFixedHeight(34)
        self.volc_login_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.volc_login_btn.clicked.connect(self._open_volc_login)
        card, cl = self._settings_card()
        self._add_card_rows(cl, [
            self._settings_row("登录状态", control=self.volc_status_label),
            self._settings_row(
                "浏览器登录",
                description="登录态保存在本地专用浏览器配置中，约 48 小时过期后需要重新登录。",
                control=self.volc_login_btn,
            ),
        ])
        volc_layout.addWidget(card)
        v.addWidget(self.volc_frame)

        self._volc_poll = QTimer(self)
        self._volc_poll.setInterval(1000)
        self._volc_poll.timeout.connect(self._poll_volc_login)
        self._volc_probe_attempts = 0
        self._volc_probes: list = []
        self._volc_recheck = False
        self._volc_recheck_attempts = 0

        # API Key field (MiniMax / DeepSeek) - hidden for volcengine/qoder.
        self.key_frame = QFrame()
        key_layout = QVBoxLayout(self.key_frame)
        key_layout.setContentsMargins(0, 0, 0, 0)
        key_layout.setSpacing(8)
        key_layout.addWidget(self._section_label("凭证"))
        self.apikey_edit = QLineEdit()
        self.apikey_edit.setFixedHeight(34)
        self.apikey_edit.textChanged.connect(lambda: self._set_key_error(False))
        self.apikey_edit.setPlaceholderText("sk-cp-... / sk-...")
        self.apikey_edit.setEchoMode(QLineEdit.EchoMode.Password)
        card, cl = self._settings_card()
        self._add_card_rows(cl, [
            self._settings_row("API Key", below=self.apikey_edit),
        ])
        key_layout.addWidget(card)
        v.addWidget(self.key_frame)

        # Qoder login section - hidden for other types.
        self.qoder_frame = QFrame()
        qoder_layout = QVBoxLayout(self.qoder_frame)
        qoder_layout.setContentsMargins(0, 0, 0, 0)
        qoder_layout.setSpacing(8)
        qoder_layout.addWidget(self._section_label("登录"))
        self.qoder_status_label = QLabel()
        self.qoder_status_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._set_qoder_status(self._seeded_login_state("qoder", "logged_in", "no_login"))
        self.qoder_login_btn = QPushButton("打开登录窗口")
        self.qoder_login_btn.setFixedHeight(34)
        self.qoder_login_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.qoder_login_btn.clicked.connect(self._open_qoder_login)
        card, cl = self._settings_card()
        self._add_card_rows(cl, [
            self._settings_row("登录状态", control=self.qoder_status_label),
            self._settings_row(
                "浏览器登录",
                description="登录态保存在本地专用浏览器配置中，约 8 天过期后需要重新登录。",
                control=self.qoder_login_btn,
            ),
        ])
        qoder_layout.addWidget(card)
        v.addWidget(self.qoder_frame)

        self._qoder_poll = QTimer(self)
        self._qoder_poll.setInterval(1000)
        self._qoder_poll.timeout.connect(self._poll_qoder_login)
        self._qoder_probe_attempts = 0
        self._qoder_probes: list = []  # keep refs so QThreads aren't GC'd

        v.addStretch(1)
        # Initial state: hide the right pane until a provider is selected.
        self.info_frame.hide()
        self.volc_frame.hide()
        self.key_frame.hide()
        self.qoder_frame.hide()

        # Status reconciliation on dialog open: probe the live session so the
        # status reflects reality without requiring a fresh login. Deferred
        # via singleShot(0) so the dialog paints first.
        QTimer.singleShot(0, self._refresh_login_status_on_open)

    def _build_appearance_page(self, page):
        page.setObjectName("pageRoot")
        v = QVBoxLayout(page)
        v.setContentsMargins(28, 22, 28, 32)
        v.setSpacing(0)
        title = QLabel("外观")
        title.setObjectName("pageTitle")
        v.addWidget(title)
        sub = QLabel("主题、主平台与提醒策略")
        sub.setObjectName("pageSub")
        v.addWidget(sub)
        v.addSpacing(20)

        v.addWidget(self._section_label("界面"))
        v.addSpacing(8)
        card, cl = self._settings_card()
        self.theme_combo = _Combo()
        self.theme_combo.setFixedHeight(34)
        self.theme_combo.setFixedWidth(180)
        self.theme_combo.addItem("深色", "dark")
        self.theme_combo.addItem("浅色", "light")
        self.theme_combo.currentIndexChanged.connect(self._on_theme_changed)
        self._add_card_rows(cl, [
            self._settings_row("主题", control=self.theme_combo),
        ])
        v.addWidget(card)
        v.addSpacing(24)

        v.addWidget(self._section_label("监控"))
        v.addSpacing(8)
        card2, cl2 = self._settings_card()
        self.primary_combo = _Combo()
        self.primary_combo.setFixedHeight(34)
        self.primary_combo.setFixedWidth(240)
        self.interval_combo = _Combo()
        self.interval_combo.setFixedHeight(34)
        self.interval_combo.setFixedWidth(180)
        for sec, label in [(10, "10 秒"), (30, "30 秒"), (60, "1 分钟"),
                           (180, "3 分钟"), (300, "5 分钟"), (600, "10 分钟"),
                           (1800, "30 分钟"), (3600, "1 小时")]:
            self.interval_combo.addItem(label, sec)
        self.warn_combo = _Combo()
        self.warn_combo.setFixedHeight(34)
        self.warn_combo.setFixedWidth(92)
        for val in [50, 60, 70, 80, 85, 90]:
            self.warn_combo.addItem(f"{val} %", val)
        self.crit_combo = _Combo()
        self.crit_combo.setFixedHeight(34)
        self.crit_combo.setFixedWidth(92)
        for val in [80, 85, 90, 95, 98, 100]:
            self.crit_combo.addItem(f"{val} %", val)
        threshold = QWidget()
        th_layout = QHBoxLayout(threshold)
        th_layout.setContentsMargins(0, 0, 0, 0)
        th_layout.setSpacing(8)
        warn_hint = QLabel("预警")
        warn_hint.setObjectName("inlineHint")
        crit_hint = QLabel("告警")
        crit_hint.setObjectName("inlineHint")
        th_layout.addWidget(warn_hint)
        th_layout.addWidget(self.warn_combo)
        th_layout.addSpacing(4)
        th_layout.addWidget(crit_hint)
        th_layout.addWidget(self.crit_combo)
        self._add_card_rows(cl2, [
            self._settings_row("主平台", control=self.primary_combo),
            self._settings_row("轮询间隔", control=self.interval_combo),
            self._settings_row("预警 / 告警阈值", control=threshold),
        ])
        v.addWidget(card2)
        v.addStretch(1)

    def _build_about_page(self, page):
        page.setObjectName("pageRoot")
        v = QVBoxLayout(page)
        v.setContentsMargins(28, 22, 28, 32)
        v.setSpacing(0)
        title = QLabel("关于")
        title.setObjectName("pageTitle")
        v.addWidget(title)
        sub = QLabel("Coding Plan 监控")
        sub.setObjectName("pageSub")
        v.addWidget(sub)
        v.addSpacing(20)

        v.addWidget(self._section_label("应用信息"))
        v.addSpacing(8)
        card, cl = self._settings_card()
        self._add_card_rows(cl, [
            self._settings_row("版本", control=self._value_label("0.1.3")),
        ])
        v.addWidget(card)
        v.addSpacing(14)
        note = QLabel("常驻桌面的悬浮窗，用于监控各平台 Coding Plan 额度与余额。")
        note.setObjectName("rowDesc")
        note.setWordWrap(True)
        v.addWidget(note)
        v.addStretch(1)

    def _section_label(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setObjectName("sectionTitle")
        return lbl

    def _value_label(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setObjectName("rowValue")
        lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        return lbl

    def _navgroup(self, text):
        lbl = QLabel(text)
        lbl.setObjectName("navGroup")
        return lbl

    def _fieldlabel(self, text):
        lbl = QLabel(text)
        lbl.setObjectName("rowDesc")
        return lbl

    def _settings_card(self):
        card = QFrame()
        card.setObjectName("settingsCard")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        return card, layout

    def _settings_row(self, label, control=None, description="", below=None):
        row = QWidget()
        outer = QVBoxLayout(row)
        outer.setContentsMargins(16, 12, 16, 12)
        outer.setSpacing(8)
        line = QHBoxLayout()
        line.setContentsMargins(0, 0, 0, 0)
        line.setSpacing(16)
        left = QVBoxLayout()
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(2)
        lbl = QLabel(label)
        lbl.setObjectName("rowLabel")
        left.addWidget(lbl)
        if description:
            desc = QLabel(description)
            desc.setObjectName("rowDesc")
            desc.setWordWrap(True)
            left.addWidget(desc)
        line.addLayout(left, 1)
        if control is not None:
            line.addWidget(control, 0, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight)
        outer.addLayout(line)
        if below is not None:
            outer.addWidget(below)
        return row

    def _add_card_rows(self, layout, rows):
        for i, row in enumerate(rows):
            if i:
                sep = QFrame()
                sep.setObjectName("rowSeparator")
                sep.setFixedHeight(1)
                layout.addWidget(sep)
            layout.addWidget(row)

    def _reload_list(self):
        self.list_widget.blockSignals(True)
        self.list_widget.clear()
        _arrow_dir = _resource_dir() / "icon"
        _del_icon_path = str((_arrow_dir / "删除.png").resolve()).replace("\\", "/")
        _del_pix = QPixmap(_del_icon_path)
        _del_icon_size = QSize(14, 14)
        for p in _app_config.get("providers", []):
            # Custom row widget: label + delete icon button.
            row_widget = QWidget()
            row_widget.setObjectName("navRow")
            row_widget.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
            row_widget.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
            row_widget.setFixedHeight(40)
            rh = QHBoxLayout(row_widget)
            rh.setContentsMargins(8, 4, 4, 4)
            rh.setSpacing(4)
            lbl = _ElidedLabel(_auto_labels().get(p["id"], p.get("label", "")))
            lbl.setObjectName("navItem")
            lbl.setStyleSheet("background: transparent;")
            rh.addWidget(lbl, 1)
            del_btn = QPushButton()
            del_btn.setObjectName("deleteAccount")
            del_btn.setFixedSize(32, 32)
            del_btn.setAccessibleName("删除账户")
            del_btn.setToolTip(f"删除 {_auto_labels().get(p['id'], p['id'])}")
            del_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            del_btn.setIcon(QIcon(_del_pix))
            del_btn.setIconSize(_del_icon_size)
            pid = p["id"]
            del_btn.clicked.connect(lambda _=False, x=pid: self._del_provider_by_id(x))
            rh.addWidget(del_btn)
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, p["id"])
            item.setSizeHint(QSize(0, 42))
            self.list_widget.addItem(item)
            self.list_widget.setItemWidget(item, row_widget)
        self.list_widget.blockSignals(False)
        self.primary_combo.clear()
        for p in _app_config.get("providers", []):
            self.primary_combo.addItem(
                _auto_labels().get(p["id"], p.get("label", "")), p["id"]
            )
        cur = _app_config.get("primary", "")
        idx = self.primary_combo.findData(cur)
        if idx >= 0:
            self.primary_combo.setCurrentIndex(idx)
        self.theme_combo.blockSignals(True)
        tidx = self.theme_combo.findData(_app_config.get("theme", "dark"))
        if tidx >= 0:
            self.theme_combo.setCurrentIndex(tidx)
        self.theme_combo.blockSignals(False)
        iidx = self.interval_combo.findData(_app_config.get("poll_interval_sec", 10))
        if iidx >= 0:
            self.interval_combo.setCurrentIndex(iidx)
        widx = self.warn_combo.findData(int(_app_config.get("warning_percent", 80)))
        if widx >= 0:
            self.warn_combo.setCurrentIndex(widx)
        cidx = self.crit_combo.findData(int(_app_config.get("critical_percent", 95)))
        if cidx >= 0:
            self.crit_combo.setCurrentIndex(cidx)
        if self.list_widget.count():
            self.list_widget.setCurrentRow(0)
        else:
            self._editing_index = None
            for frame in (self.info_frame, self.volc_frame, self.key_frame, self.qoder_frame):
                frame.hide()
            self.prov_title.setText("账户")
            self.prov_sub.setText("尚未添加账户。在左侧选择平台并点击「添加」。")
            self.stack.setCurrentIndex(0)

    def _on_select_row(self, row):
        if row < 0 or row >= len(_app_config["providers"]):
            self._refresh_nav_rows()
            return
        # Commit current editor before switching to avoid losing changes.
        self._commit_editor()
        # Clear nav button checked states since a provider is now selected.
        for btn in self._nav_btns:
            btn.setChecked(False)
        self.stack.setCurrentIndex(0)
        self._editing_index = row
        p = _app_config["providers"][row]
        self._load_editor(p)
        self._refresh_nav_rows()

    def _refresh_nav_rows(self):
        for index in range(self.list_widget.count()):
            row = self.list_widget.itemWidget(self.list_widget.item(index))
            if row is None:
                continue
            selected = index == self.list_widget.currentRow()
            if selected:
                row.setStyleSheet(
                    f"QWidget#navRow {{ background: {self._c_accent_soft}; border-radius: 8px; }}"
                )
            else:
                row.setStyleSheet(
                    f"QWidget#navRow {{ background: transparent; border-radius: 8px; }}"
                    f"QWidget#navRow:hover {{ background: {self._c_hover}; }}"
                )
            label = row.findChild(QLabel, "navItem")
            if label is not None:
                color = self._c_accent if selected else self._c_text
                weight = 600 if selected else 400
                label.setStyleSheet(
                    f"color: {color}; font-weight: {weight}; background: transparent;"
                )

    def _load_editor(self, p: dict):
        is_primary = p["id"] == _app_config.get("primary")
        ptype = p.get("type", "")
        # Auto-fill the label if empty so the user always sees a sensible
        # name (and can edit it). The underlying entry stays label="" until
        # commit so we don't persist auto-names the user immediately overrides.
        label = p.get("label", "") or _auto_labels().get(p["id"], _default_label_for(ptype))
        self.info_frame.show()
        self.prov_title.setText(label)
        type_label = _PROVIDER_TYPE_LABELS.get(ptype, ptype or "未知平台")
        meta = [part for part in (type_label if label != type_label else "",
                                  "主账户" if is_primary else "") if part]
        self.prov_sub.setText("  ·  ".join(meta) or type_label)
        self.label_edit.setText(label)
        c = p.get("credentials", {})
        # Show only relevant credential fields based on provider type.
        # Switching the editor must also cancel any in-flight login poll of
        # the PREVIOUS provider (its probes are ignored via provider_id).
        self._volc_poll.stop()
        self._qoder_poll.stop()
        if ptype == "volcengine":
            self.volc_frame.show()
            self.key_frame.hide()
            self.qoder_frame.hide()
            # Start a probe against THIS instance's login-window port so the
            # status reflects the live state of that Chrome: if it has a
            # valid session, status flips to logged_in; otherwise the user
            # needs to click 打开登录窗口. Mirrors the qoder probe.
            from providers.volcengine_cdp import _profile_dir as v_profile_dir
            self._volc_probe_attempts = 0
            # Seed the status for THIS instance, not for the whole type: a
            # freshly added second account must not inherit the first one's
            # "登录成功". The probe below refines it (live session check) --
            # but only when the seed says NOT logged in: probing a known
            # logged-in instance right after its login window was
            # auto-closed (no headless Chrome exists for an unsaved
            # provider yet) yields a false "no cookie" -> 暂无登录信息.
            self._set_volc_status(
                "logged_in" if self._initial_login.get(p["id"]) else "no_login")
            headless = int(c.get("cdp_port", DEFAULT_PORT))
            if not self._initial_login.get(p["id"]):
                self._volc_probe_async(
                    headless, login_port_for(headless),
                    v_profile_dir(p["id"]), entry=p,
                )
            self.apikey_edit.setText("")
        elif ptype == "qoder":
            self.volc_frame.hide()
            self.key_frame.hide()
            self.qoder_frame.show()
            self._qoder_probe_attempts = 0
            # Per-instance seed (see volc branch above); skip the re-probe
            # for instances already known logged in (same false-negative
            # risk as volc: the login window may have just auto-closed).
            self._set_qoder_status(
                "logged_in" if self._initial_login.get(p["id"]) else "no_login")
            if not self._initial_login.get(p["id"]):
                self._qoder_probe_async(int(c.get("cdp_port", 9333)), p["id"])
        else:
            self.volc_frame.hide()
            self.key_frame.show()
            self.qoder_frame.hide()
            self.apikey_edit.setText(c.get("api_key", ""))

    def _open_qoder_login(self):
        """Open a visible browser window for (re)login to qoder.com.

        Targets the CURRENTLY EDITED qoder instance (its own port + profile
        dir), so each account logs in independently."""
        from providers.qoder import open_login_window, _profile_dir as q_profile_dir

        entry = self._current_provider_entry()
        if entry is None or entry.get("type") != "qoder":
            return
        port = int(entry.get("credentials", {}).get("cdp_port", 9333))
        try:
            open_login_window(port, profile_dir=q_profile_dir(entry["id"]))
        except Exception as e:
            QMessageBox.warning(self, "提示", f"打开登录窗口失败: {e}")
            return
        self._set_qoder_status("waiting")
        self._qoder_probe_attempts = 0
        self._qoder_probes.clear()
        self._qoder_poll.start()

    def _set_qoder_status(self, state: str) -> None:
        """Update the status line. state in: no_login / waiting / logged_in / timeout."""
        self._qoder_status_state = state
        states = {
            "no_login": ("暂无登录信息", self._c_warning),
            "waiting": ("等待登录中…", self._c_accent),
            "logged_in": ("登录成功，数据已同步", self._c_success),
            "timeout": ("未检测到登录完成，请重试", self._c_danger),
        }
        text, color = states[state]
        self.qoder_status_label.setText("● " + text)
        self.qoder_status_label.setStyleSheet(
            f"color: {color}; font-size: 13px; font-weight: 600; background: transparent;"
        )

    def _qoder_probe_async(self, port: int, provider_id: str) -> None:
        """Run a single non-blocking cookie check to determine login state.

        Uses Network.getCookies (not fetch()) so we don't open a new tab or
        navigate to qoder.com -- both of those pop the user's login window
        to the foreground on every poll tick.
        """
        probe = _QoderCookieProbe(port, provider_id, self)
        probe.ok.connect(self._on_qoder_probe_ok)
        probe.fail.connect(self._on_qoder_probe_fail)
        probe.finished.connect(probe.deleteLater)
        self._qoder_probes.append(probe)
        probe.start()

    def _poll_qoder_login(self) -> None:
        """Timer tick: launch a probe, stop polling on success or timeout."""
        self._qoder_probe_attempts += 1
        if self._qoder_probe_attempts > 90:  # 90 × 1s = 90s
            self._qoder_poll.stop()
            self._set_qoder_status("timeout")
            return
        entry = self._current_provider_entry()
        if entry is None or entry.get("type") != "qoder":
            return
        port = int(entry.get("credentials", {}).get("cdp_port", 9333))
        self._qoder_probe_async(port, entry["id"])

    def _on_qoder_probe_ok(self, provider_id: str) -> None:
        # A probe from a provider the user has since stopped editing must be
        # ignored: its window/login belongs to a different account.
        if provider_id != self._current_provider_id():
            return
        self._qoder_poll.stop()
        self._set_qoder_status("logged_in")
        # Record the login in the dialog's seed state: switching to another
        # page and back re-seeds the status from _initial_login, which was
        # snapshotted at dialog open and never saw this login. Without this
        # the just-confirmed 登录成功 reverts to 暂无登录信息.
        self._initial_login[provider_id] = True
        # Drop finished probes so they can be GC'd.
        self._qoder_probes = [p for p in self._qoder_probes if _thread_alive(p)]
        # Auto-close the visible login window on a background thread (Browser.close
        # blocks up to ~10s). Mirrors Volcengine's UX: as soon as the probe
        # detects a valid session the browser window closes itself. The close
        # must take THIS instance's profile lock (same one fetch() uses) so
        # it never races a fetch respawning headless on the same profile.
        pid = self._current_provider_id()
        port = self._current_qoder_port()
        if port is not None and pid is not None:
            from providers.qoder import _profile_dir as q_profile_dir
            closer = _QoderCloseBrowser(port, q_profile_dir(pid), self)
            closer.finished.connect(closer.deleteLater)
            self._qoder_probes.append(closer)
            closer.start()
        # Nudge MainWindow to refresh the ball right now -- otherwise it
        # would wait up to poll_interval_sec (10 s) before showing data.
        # login_completed (not applied): no config save mid-edit.
        self.login_completed.emit()

    def _on_qoder_probe_fail(self, provider_id: str, msg: str) -> None:
        if provider_id != self._current_provider_id():
            return
        if not self._qoder_poll.isActive():
            # Initial status probe (no login poll running): a failure means
            # THIS instance has no live session -> 暂无登录信息. A fresh
            # second account must not sit on its sibling's 登录成功.
            self._set_qoder_status("no_login")
        # During a login poll keep status at "waiting" -- the user might
        # still be logging in. Only the 90 s timeout changes the status.
        self._qoder_probes = [p for p in self._qoder_probes if _thread_alive(p)]

    def _current_provider_entry(self) -> dict | None:
        """The provider entry currently open in the editor, if any."""
        if self._editing_index is None:
            return None
        if 0 <= self._editing_index < len(_app_config["providers"]):
            return _app_config["providers"][self._editing_index]
        return None

    def _current_provider_id(self) -> str | None:
        entry = self._current_provider_entry()
        return entry.get("id") if entry else None

    def _current_qoder_port(self) -> int | None:
        """Return the cdp_port of the currently edited qoder provider, if any."""
        entry = self._current_provider_entry()
        if entry is not None and entry.get("type") == "qoder":
            return int(entry.get("credentials", {}).get("cdp_port", 9333))
        return None

    def _open_volc_login(self):
        """Open a visible browser window for (re)login to console.volcengine.com.

        Mirrors the Qoder flow: open window, then start a 3 s poll that runs
        the REAL quota-API fetch in the window's console tab (verify_session)
        -- only a 200 with quota data flips the status to logged_in, after
        which the ball refreshes. Targets the CURRENTLY EDITED volcengine
        instance (its own port pair + profile dir), so each account logs in
        independently. open_login_window closes THIS instance's headless
        polling Chrome first (Chrome's process singleton would otherwise
        swallow the new window).
        """
        from providers.volcengine_cdp import (
            _profile_dir as v_profile_dir,
            open_login_window,
        )

        entry = self._current_provider_entry()
        if entry is None or entry.get("type") != "volcengine":
            return
        headless = int(entry.get("credentials", {}).get("cdp_port", DEFAULT_PORT))
        port = login_port_for(headless)
        profile = v_profile_dir(entry["id"])
        _log.info(f"user clicked 打开火山方舟登录窗口; port={port} "
                  f"headless={headless} profile={profile.name}")
        try:
            open_login_window(port, headless_port=headless, profile_dir=profile)
        except Exception as e:
            _log.error(f"open_login_window failed: {e}")
            QMessageBox.warning(self, "提示", f"打开登录窗口失败: {e}")
            return
        self._set_volc_status("waiting")
        self._volc_probe_attempts = 0
        self._volc_recheck = False
        self._volc_probes.clear()
        self._login_snapshot_override = None
        self._volc_poll.start()
        _log.info(f"poll started, waiting up to 180s for login")

    def _seeded_login_state(self, ptype: str, logged_in_state: str, not_state: str) -> str:
        """Pick the initial login status for a provider-type label.

        ``_initial_login`` is keyed by provider id; the dialog's status
        labels are per-type. A provider type is "logged in" when ANY of
        its configured providers has a valid snapshot -- enough to flip
        the label to ✓ without making the user re-open the browser.

        Falls back to ``not_state`` when:
        - The seed dict doesn't include any provider of this type
        - No provider of this type is configured at all
        """
        for pid, ok in self._initial_login.items():
            if not ok:
                continue
            for entry in _app_config.get("providers", []):
                if entry.get("id") == pid and entry.get("type") == ptype:
                    return logged_in_state
        return not_state

    def _set_volc_status(self, state: str) -> None:
        """Update the volc status line. state in: no_login / waiting /
        logged_in / timeout."""
        self._volc_status_state = state
        states = {
            "no_login": ("暂无登录信息", self._c_warning),
            "waiting": ("等待登录中…", self._c_accent),
            "logged_in": ("登录成功，数据已同步", self._c_success),
            "timeout": ("未检测到登录完成，请重试", self._c_danger),
        }
        text, color = states[state]
        self.volc_status_label.setText("● " + text)
        self.volc_status_label.setStyleSheet(
            f"color: {color}; font-size: 13px; font-weight: 600; background: transparent;"
        )

    def _on_volc_probe_ok(self, provider_id: str, snapshot=None) -> None:
        """Login confirmed (quota API returned 200 inside the login
        window) -- stop polling, mark logged_in, and emit login_completed
        so the ball refreshes.

        ``provider_id``: which instance the probe belonged to; a stale probe
        from a provider the user has stopped editing is ignored.

        ``snapshot`` carries the parsed ProviderSnapshot when the probe
        had a provider to call parse_result on; the dialog then pushes it
        straight to the ball, skipping a redundant headless fetch. None
        means the parse failed or no provider was passed -- the dialog
        falls back to refresh() (which spawns a fresh fetch).
        """
        if provider_id != self._current_provider_id():
            return
        _log.info(f"login confirmed after {self._volc_probe_attempts} attempt(s)")
        self._volc_poll.stop()
        self._volc_recheck = False
        self._set_volc_status("logged_in")
        # Same as qoder: keep the just-confirmed login across page switches.
        self._initial_login[provider_id] = True
        self._volc_probes = [p for p in self._volc_probes if _thread_alive(p)]
        # Stash the snapshot for _on_login_completed to consume. Do NOT
        # save_config() here -- the login state lives in the Chrome profile,
        # not the config, and the dialog may be mid-edit.
        self._login_snapshot_override = snapshot
        self.login_completed.emit()

    def _on_volc_probe_fail(self, provider_id: str, msg: str) -> None:
        if provider_id != self._current_provider_id():
            return
        if msg == "登录窗口已关闭" and not self._volc_recheck:
            # The window vanished mid-poll. Either the user closed it (gave
            # up) or a background fetch closed it BECAUSE the session just
            # turned valid -- the two are indistinguishable from here.
            # Switch the poll to re-verify via the headless Chrome for a
            # few ticks before resetting the status.
            _log.info("login window gone; re-checking session via headless")
            self._volc_recheck = True
            self._volc_recheck_attempts = 0
        elif msg and msg not in ("no cookie", "系统正忙，稍后自动重试"):
            # Keep status at "waiting" -- the user might still be logging
            # in. Only the 90-attempt timeout changes the status.
            _log.warning(f"probe failed: {msg}")
        if not self._volc_poll.isActive() and not self._volc_recheck:
            # Initial status probe (no login poll running): a failure means
            # THIS instance has no live session -> 暂无登录信息. A fresh
            # second account must not sit on its sibling's 登录成功.
            self._set_volc_status("no_login")
        self._volc_probes = [p for p in self._volc_probes if _thread_alive(p)]

    def _refresh_login_status_on_open(self):
        """Reconcile status on dialog open with a live CDP probe.

        The status label is seeded per INSTANCE from the ball's snapshot
        state in __init__ (instant). This method only runs the heavier CDP
        probe when THAT instance's seed said "not logged in" -- the only
        case where we genuinely don't know whether it has a valid session.

        Skipped entirely when:
        - A poll is already running (the login flow owns the status)
        - The instance's seed already says logged_in (the ball proves the
          session is alive; no need to spend 1-3 s re-probing)

        Per-instance (not per-type): a second account whose sibling is
        logged in still gets probed.
        """
        if not self._volc_poll.isActive():
            entry = self._current_provider_entry()
            if entry is not None and entry.get("type") == "volcengine" \
                    and not self._initial_login.get(entry["id"]):
                from providers.volcengine_cdp import _profile_dir as v_profile_dir
                headless = int(entry.get("credentials", {}).get("cdp_port", DEFAULT_PORT))
                self._volc_probe_async(
                    headless, login_port_for(headless),
                    v_profile_dir(entry["id"]), entry=entry,
                )
        if not self._qoder_poll.isActive():
            entry = self._current_provider_entry()
            if entry is not None and entry.get("type") == "qoder" \
                    and not self._initial_login.get(entry["id"]):
                qoder_port = int(entry.get("credentials", {}).get("cdp_port", 9333))
                self._qoder_probe_async(qoder_port, entry["id"])

    def _volc_probe_async(self, headless_port: int, login_port: int,
                          profile_dir, require_window: bool = False,
                          entry: dict | None = None) -> None:
        """Run a single non-blocking session check for one volcengine instance.

        The probe runs against the instance's own login window (its headless
        Chrome falls back for the no-window case). Pass the live provider so
        the probe can parse verify_session's payload into a snapshot and hand
        it straight to the ball (avoids a redundant headless fetch on login).
        """
        entry = entry if entry is not None else self._current_provider_entry()
        provider = None
        provider_id = None
        if entry is not None and entry.get("type") == "volcengine":
            provider_id = entry["id"]
            try:
                provider = build_provider(entry)
            except Exception:
                provider = None
        probe = _VolcengineLoginCheck(
            headless_port, login_port, profile_dir,
            provider=provider, require_window=require_window,
            provider_id=provider_id, parent=self,
        )
        probe.ok.connect(self._on_volc_probe_ok)
        probe.fail.connect(self._on_volc_probe_fail)
        probe.finished.connect(probe.deleteLater)
        self._volc_probes.append(probe)
        probe.start()

    def _poll_volc_login(self) -> None:
        """Timer tick: launch a probe, stop polling on success or timeout."""
        self._volc_probe_attempts += 1
        if self._volc_probe_attempts > 180:  # 180 x 1s = 3 min (was 90 x 3s = 4.5 min)
            _log.warning(f"poll timeout after {self._volc_probe_attempts} attempts")
            self._volc_poll.stop()
            self._set_volc_status("timeout")
            return
        entry = self._current_provider_entry()
        if entry is None or entry.get("type") != "volcengine":
            _log.warning(f"poll: edited provider is not volcengine "
                         f"(attempts={self._volc_probe_attempts})")
            return
        from providers.volcengine_cdp import _profile_dir as v_profile_dir
        headless = int(entry.get("credentials", {}).get("cdp_port", DEFAULT_PORT))
        login_port = login_port_for(headless)
        profile = v_profile_dir(entry["id"])
        if self._volc_recheck:
            # Login window vanished mid-poll: verify via the headless
            # Chrome. A background fetch that closed the window on a valid
            # session makes this succeed -> normal ✓ path; a user who gave
            # up fails 5 ticks (~5 s) -> reset.
            self._volc_recheck_attempts += 1
            if self._volc_recheck_attempts > 5:
                _log.info("recheck: session really gone; resetting status")
                self._volc_poll.stop()
                self._volc_recheck = False
                self._set_volc_status("no_login")
                return
            self._volc_probe_async(headless, login_port, profile,
                                   require_window=False, entry=entry)
            return
        if self._volc_probe_attempts == 1 or self._volc_probe_attempts % 15 == 0:
            _log.info(f"poll attempt {self._volc_probe_attempts}/90 on port {login_port}")
        self._volc_probe_async(headless, login_port, profile,
                               require_window=True, entry=entry)

    def _current_volc_port(self) -> int | None:
        """Login-window port of the currently edited volcengine provider, if any."""
        entry = self._current_provider_entry()
        if entry is not None and entry.get("type") == "volcengine":
            headless = int(entry.get("credentials", {}).get("cdp_port", DEFAULT_PORT))
            return login_port_for(headless)
        return None

    def _add_provider(self):
        ptype = self.type_combo.currentData()
        import time as _t
        new_id = f"{ptype}_{int(_t.time() * 1000) % 100000}"
        entry = {"id": new_id, "type": ptype, "label": "", "credentials": {}}
        # CDP-based providers each need their own port (volcengine a pair
        # for headless + login window): auto-allocate one no other provider
        # claims, so a second account of the same type works immediately.
        if ptype in ("qoder", "volcengine"):
            entry["credentials"]["cdp_port"] = _allocate_cdp_port(
                _app_config["providers"], ptype,
            )
        _app_config["providers"].append(entry)
        self._reload_list()
        # _reload_list ends with setCurrentRow(0), which fires
        # _on_select_row -> _load_editor and opens the (first) provider's
        # form. For multi-provider lists, that's NOT the new one — the
        # user just added an entry and expects to see ITS form. Force-select
        # the new (last) row. setCurrentRow is a no-op when row matches
        # already-current, so the first-provider case (currentRow=0 after
        # _reload_list, new_index=0) doesn't re-fire, but _reload_list
        # already triggered the load during its own setCurrentRow(0).
        # _load_editor auto-fills the empty label with a default name
        # (see _default_label_for).
        new_index = len(_app_config["providers"]) - 1
        if self.list_widget.currentRow() != new_index:
            self.list_widget.setCurrentRow(new_index)
        # Belt-and-suspenders: if the row didn't actually change (e.g.
        # transient signal suppression), call _load_editor directly so the
        # new provider's form is always visible after add.
        if self._editing_index != new_index:
            self._editing_index = new_index
            self._load_editor(_app_config["providers"][new_index])

    def _del_provider_by_id(self, pid: str):
        # Confirm before destroying a provider's config.
        label = next((p.get("label", pid) for p in _app_config["providers"]
                      if p["id"] == pid), pid)
        ans = QMessageBox.question(
            self, "删除 Provider",
            f"确定删除「{label}」？该 Provider 的凭证会从配置中移除。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        # Find and remove the provider entry.
        deleted_was_primary = pid == _app_config.get("primary")
        for i, p in enumerate(_app_config["providers"]):
            if p["id"] == pid:
                _app_config["providers"].pop(i)
                if self._editing_index == i:
                    self._editing_index = None
                elif self._editing_index is not None and self._editing_index > i:
                    self._editing_index -= 1
                break
        # If we just deleted the primary, auto-pick a replacement so the
        # ball doesn't end up pointing at a ghost id. Falling back to ""
        # when nothing's left is intentional: the ball renders an empty
        # state (see BallWidget.set_error + _apply_snapshots) and the user
        # can right-click -> 设置 to add a new one. No more "不能删除当
        # 前主平台" lock -- the user controls their config.
        if deleted_was_primary:
            remaining = _app_config.get("providers", [])
            _app_config["primary"] = remaining[0]["id"] if remaining else ""
        self._reload_list()

    def _commit_editor(self):
        if self._editing_index is None:
            return
        p = _app_config["providers"][self._editing_index]
        # Fall back to a default name when the user clears the field,
        # so we never persist an empty label.
        p["label"] = self.label_edit.text().strip() or _auto_labels().get(p["id"], _default_label_for(p.get("type", "")))
        # Only save credentials relevant to this provider type.
        ptype = p.get("type", "")
        if ptype == "volcengine":
            # No user-typed credentials. Login state lives in the dedicated
            # Chrome profile (session cookie) and quota data is fetched via
            # CDP at every poll. Keep cdp_port if the user set one; drop any
            # legacy curl-style fields that no longer apply.
            creds = p.get("credentials", {})
            new_creds: dict = {}
            if creds.get("cdp_port"):
                new_creds["cdp_port"] = creds["cdp_port"]
            p["credentials"] = new_creds
        elif ptype == "qoder":
            # No user-entered credentials: login state lives in the dedicated
            # Chrome profile. Keep cdp_port if the user set one.
            p["credentials"] = {
                k: v for k, v in p.get("credentials", {}).items()
                if k == "cdp_port"
            }
        else:
            p["credentials"] = {
                "api_key": self.apikey_edit.text().strip(),
            }

    def apply(self) -> bool:
        """Persist current settings and apply them to the live app.

        Returns True when saved successfully, False when validation
        failed. Both `apply()` and `accept()` share the same save logic
        so the two buttons stay in sync.
        """
        # Per-provider validation runs BEFORE commit. For volcengine it
        # also re-parses the cookie text and auto-fills the csrf_token /
        # x_web_id fields, so the values written by _commit_editor are
        # coherent (cookie + token pair, not stale empty fields).
        if not self._validate_current_editor():
            return False
        self._commit_editor()
        # Never blank primary via an empty combo selection (can happen when
        # the provider list was just emptied): a stale primary in memory is
        # recoverable, an empty one silently persisted is not.
        if self.primary_combo.currentData():
            _app_config["primary"] = self.primary_combo.currentData()
        _app_config["theme"] = self.theme_combo.currentData() or "dark"
        _app_config["poll_interval_sec"] = self.interval_combo.currentData() or 10
        _app_config["warning_percent"] = self.warn_combo.currentData() or 80
        _app_config["critical_percent"] = self.crit_combo.currentData() or 95
        if not _app_config.get("providers"):
            QMessageBox.warning(self, "提示", "至少需要配置一个平台")
            return False
        if not _app_config.get("primary"):
            _app_config["primary"] = _app_config["providers"][0]["id"]
        self._original_theme = _app_config["theme"]
        # Refresh the rollback snapshot: a subsequent 取消 / X should only
        # revert changes made AFTER this save, not the save itself
        # (otherwise a user who applies then later cancels would lose
        # work they explicitly committed).
        import copy as _copy
        self._saved_config_snapshot = _copy.deepcopy(_app_config)
        self.applied.emit()
        # Flash whichever button the user actually clicked: apply_btn gets
        # "已应用 ✓", save_btn (and any other trigger) gets "已保存 ✓".
        # When apply() is called programmatically (e.g. from tests) sender()
        # is None, so skip the flash.
        btn = self.sender()
        if btn is self.apply_btn:
            self._flash_button(btn, "已应用 ✓")
        elif btn is not None:
            self._flash_button(btn, "已保存 ✓")
        return True

    def _validate_current_editor(self) -> bool:
        """Check the currently-edited provider's required credentials.

        For volcengine there are two shapes of input in the cookie textbox:
          1. A fresh cURL blob (has `curl `/`-H `/`-b ` markers) -> auto-parse
             it, fill csrf_token / x_web_id, and clean the cookie textbox to
             the bare cookie string. This means the user does NOT have to
             click the "解析" button before 应用/保存.
          2. A plain cookie string (already cleaned by a previous apply, or
             loaded from config) -> the x_web_id HTTP header value is NOT
             recoverable from a bare cookie, so we just trust the cached
             csrf_token / x_web_id fields and check they are non-empty.

        This split is what makes "应用 then 保存" work: after 应用 cleans the
        textbox, the second 保存 takes path 2 and trusts the fields instead
        of failing to re-extract x_web_id.
        """
        if self._editing_index is None:
            return True
        p = _app_config["providers"][self._editing_index]
        ptype = p.get("type", "")
        # CDP ports are global: two providers on the same port fight for the
        # debug endpoint. Reject a manual cdp_port collision (e.g. edited in
        # config.json) instead of letting both fetch loops break at runtime.
        if ptype in ("qoder", "volcengine"):
            conflict = _cdp_port_conflict(_app_config["providers"],
                                          self._editing_index)
            if conflict:
                QMessageBox.warning(self, "提示", conflict)
                return False
        if ptype == "volcengine":
            # Login-based: no required user-edited fields. If credentials
            # are missing we let save proceed; the next fetch() will surface
            # a 401 and the floating ball will show a clear error. Forcing
            # a login here would block users who added a volc provider just
            # to see the form layout.
            return True
        # MiniMax / DeepSeek: api_key is the only required credential.
        if ptype not in ("volcengine", "qoder"):
            if not self.apikey_edit.text().strip():
                self._set_key_error(True)
                self._right_scroll.ensureWidgetVisible(self.apikey_edit)
                self.apikey_edit.setFocus()
                QMessageBox.warning(self, "提示", "API Key 不能为空")
                return False
        # Qoder: no required fields (browser-login based).
        return True

    def _set_key_error(self, error: bool):
        self.apikey_edit.setProperty("error", error)
        self.apikey_edit.style().unpolish(self.apikey_edit)
        self.apikey_edit.style().polish(self.apikey_edit)
        self.apikey_edit.update()

    def _teardown_async_threads(self):
        """Stop every probe/closer thread the dialog owns before it dies.

        All probe and auto-close threads are children of the dialog, and
        destroying a RUNNING QThread aborts the process (native crash, no
        Python traceback) -- e.g. the user X-closes the dialog mid-login,
        or clicks 保存 right as the auto-close thread is killing the login
        window. Called from done() so accept / reject / X all funnel here:
        stop the poll timers, wait briefly for in-flight threads, and park
        anything still running in _ORPHAN_THREADS to finish on its own.
        """
        self._qoder_poll.stop()
        self._volc_poll.stop()
        self._volc_recheck = False
        for t in list(self._qoder_probes) + list(self._volc_probes):
            if not _thread_alive(t):
                continue
            if not t.wait(3000):
                # Still running (e.g. Browser.close blocking): keep it alive
                # past the dialog. finished->deleteLater frees the C++ side;
                # the wrapper stays referenced in _ORPHAN_THREADS.
                _ORPHAN_THREADS.append(t)
                try:
                    t.finished.connect(t.deleteLater)
                except RuntimeError:
                    pass
        self._qoder_probes.clear()
        self._volc_probes.clear()

    def done(self, result: int) -> None:
        self._teardown_async_threads()
        super().done(result)

    def accept(self):
        """Save settings AND close the dialog."""
        if self.apply():
            super().accept()

    def reject(self):
        # Roll back ALL in-memory edits made during this dialog session:
        # adds / deletes of providers, label / credential edits, primary
        # changes, theme tweaks. The snapshot was taken in __init__ from
        # whatever config.json held at open time, so the user lands back
        # at the last-saved state.
        import copy as _copy
        snapshot = self._saved_config_snapshot
        _app_config.clear()
        _app_config.update(_copy.deepcopy(snapshot))
        # Theme revert was originally the only rollback -- emit the live
        # theme change so MainWindow's ball/card refresh immediately.
        self.theme_changed.emit()
        # MainWindow listens for this to rebuild self.providers from the
        # restored _app_config and refresh the ball (otherwise stale
        # providers from this session would keep being polled).
        self.cancelled.emit()
        super().reject()

    def _flash_button(self, btn: QPushButton, success_text: str):
        """Briefly turn `btn` green with `success_text` to confirm the apply.

        Works for both the primary (保存) button and the secondary (应用)
        button: captures its current text + whether it was the primary
        styled one, then restores the right theme-aware style after 1.2s.
        """
        if btn is None:
            return
        orig_text = btn.text()
        orig_was_primary = btn.objectName() == "primary"
        btn.setText(success_text)
        btn.setStyleSheet(
            "QPushButton { background-color: #2ecc71; border: 1px solid #2ecc71;"
            " color: #ffffff; font-weight: 600; border-radius: 8px; padding: 0 14px;"
            " font-size: 13px; }"
        )

        def restore():
            if btn is None or not btn.isVisible():
                return  # dialog closed before the timer fired
            btn.setText(orig_text)
            if orig_was_primary:
                btn.setStyleSheet(
                    f"QPushButton#primary {{ background-color: {self._c_accent};"
                    f" border: 1px solid {self._c_accent}; color: {self._c_accent_fg};"
                    f" font-weight: 600; border-radius: 8px; padding: 0 14px; }}"
                )
            else:
                btn.setStyleSheet("")  # revert to global QPushButton QSS

        QTimer.singleShot(1200, restore)

    def _on_theme_changed(self):
        """Live-preview: apply theme immediately to dialog + ball + card."""
        _app_config["theme"] = self.theme_combo.currentData() or "dark"
        self._apply_theme_style()
        self._refresh_dialog_styles()
        self.theme_changed.emit()

    def _refresh_dialog_styles(self):
        """Re-apply inline styles that QSS can't cascade to."""
        self._refresh_nav_rows()
        # Page backgrounds.
        for i in range(self.stack.count()):
            self.stack.widget(i).setStyleSheet(
                f"QWidget#pageRoot {{ background: {self._c_bg}; }}"
            )
        # Nav buttons.
        for btn in self._nav_btns:
            btn.setStyleSheet(
                f"QPushButton {{ background: transparent; border: none; text-align: left;"
                f" padding: 0 10px; color: {self._c_text}; font-size: 13px; border-radius: 8px; }}"
                f"QPushButton:hover {{ background: {self._c_hover}; }}"
                f"QPushButton:checked {{ background: {self._c_accent_soft};"
                f" color: {self._c_accent}; font-weight: 600; }}"
            )
        for combo in self.findChildren(_Combo):
            combo.set_arrow_color(self._c_sub)
        qoder_state = getattr(self, "_qoder_status_state", None)
        if qoder_state and hasattr(self, "qoder_status_label"):
            self._set_qoder_status(qoder_state)
        volc_state = getattr(self, "_volc_status_state", None)
        if volc_state and hasattr(self, "volc_status_label"):
            self._set_volc_status(volc_state)


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

class MonitorApp:
    def __init__(self):
        global _app_config
        _app_config = load_config()
        save_config(_app_config)  # persist migrated form
        # Reuse an existing QApplication when present (tests create one); in
        # production there is none at this point.
        self.app = QApplication.instance() or QApplication(sys.argv)
        self.app.setWindowIcon(QIcon(str(_resource_dir() / "image" / "cpw_icon.ico")))
        self.app.setQuitOnLastWindowClosed(False)

        self.providers: dict[str, ProviderBase] = {}
        self._rebuild_providers()

        self.snapshots: dict[str, ProviderSnapshot] = {}
        self.ball = FloatBall()
        self.ball.warn = _app_config.get("warning_percent", 80)
        self.ball.crit = _app_config.get("critical_percent", 95)
        self.ball._build_menu = self._build_ball_menu
        self.card = DetailCard()
        self.card.refresh_requested.connect(self.refresh)
        self.card.settings_requested.connect(self.open_settings)
        self.card.hide()

        self._ball_hover = False
        self._card_hover = False
        self._hide_timer = QTimer(self.ball)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.setInterval(120)
        self._hide_timer.timeout.connect(self._maybe_hide_card)

        self.ball.hovered.connect(self._on_ball_hover)
        self.card.hovered.connect(self._on_card_hover)
        self.ball.level_cycled.connect(self._on_level_cycled)
        self.ball.drag_started.connect(self._on_drag_started)

        self.tray = QSystemTrayIcon(self._make_icon())
        self.tray.setToolTip("Coding Plan 监控")
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()
        self._update_tray_menu()

        self._fetch_worker: _FetchWorker | None = None
        self._refresh_pending = False

        self.timer = QTimer(self.ball)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(_app_config.get("poll_interval_sec", 10) * 1000)

        self.ball.show()
        self.ball.assert_topmost()
        screen = self.app.primaryScreen().geometry()
        self.ball.move(screen.width() - BALL_SIZE - 30, screen.height() - BALL_SIZE - 80)
        self.refresh()
        # Begin edge-dock polling: ball auto-hides to a 10 px tab when
        # idle near a screen edge (Xunlei-style). start_dock_watch is
        # safe to call after show() -- it reads the current position.
        self.ball.start_dock_watch()

    def _rebuild_providers(self):
        self.providers = {}
        for entry in _app_config.get("providers", []):
            try:
                self.providers[entry["id"]] = build_provider(entry)
            except Exception as e:
                _log.warning(f"failed to build {entry.get('id')}: {e}")

    def _make_icon(self) -> QIcon:
        th = current_theme()
        icon = QIcon()
        for size in (16, 24, 32, 48):
            pix = QPixmap(size, size)
            pix.fill(Qt.GlobalColor.transparent)
            p = QPainter(pix)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.scale(size / 32, size / 32)
            p.setBrush(QBrush(QColor(th.ball_edge)))
            p.setPen(QPen(QColor(th.ball_text), 2))
            p.drawEllipse(3, 3, 26, 26)
            p.setBrush(Qt.BrushStyle.NoBrush)
            pen = QPen(QColor(th.accent_blue), 3)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            p.drawArc(QRect(8, 8, 16, 16), 90 * 16, -270 * 16)
            p.end()
            icon.addPixmap(pix)
        return icon

    def _build_ball_menu(self) -> QMenu:
        menu = QMenu(self.ball)
        # Switch primary provider submenu.
        sw = menu.addMenu("切换主 Provider")
        for pid, p in self.providers.items():
            label = p.label
            act = sw.addAction(f"{label}{'  [当前]' if pid == _app_config.get('primary') else ''}")
            act.triggered.connect(lambda _=False, x=pid: self._switch_primary(x))
        menu.addSeparator()
        act_settings = menu.addAction("设置...")
        act_settings.triggered.connect(self.open_settings)
        act_refresh = menu.addAction("立即刷新")
        act_refresh.triggered.connect(self.refresh)
        menu.addSeparator()
        act_quit = menu.addAction("退出")
        act_quit.triggered.connect(self.app.quit)
        return menu

    def _update_tray_menu(self):
        """Rebuild the tray context menu (provider list may change)."""
        self.tray.setContextMenu(self._build_ball_menu())

    def _on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self.open_settings()

    # hover
    def _on_ball_hover(self, entered: bool):
        self._ball_hover = entered
        if entered:
            self._hide_timer.stop()
            # Don't pop the card before any provider is configured or has
            # fetched successfully (fresh install / still initializing).
            if not self.ball.has_valid_snapshot():
                return
            self._show_card()
        else:
            self._hide_timer.start()

    def _on_drag_started(self):
        # Hide card immediately and suppress hover bursts during drag.
        self._hide_timer.stop()
        self._ball_hover = False
        self.card.hide()

    def _on_card_hover(self, entered: bool):
        self._card_hover = entered
        if entered:
            self._hide_timer.stop()
        else:
            self._hide_timer.start()

    def _maybe_hide_card(self):
        if self._ball_hover or self._card_hover:
            return
        from PySide6.QtGui import QCursor
        cursor = QCursor.pos()
        ball = self.ball.geometry()
        card = self.card.geometry()
        # 光标从球滑向卡片（或反过来）经过中间缝隙时保持卡片可见，
        # 否则 120ms 宽限太短，卡片按钮很难点到。
        bridge = _bridge_rect(ball, card)
        if self.card.isVisible() and (
            ball.adjusted(-2, -2, 2, 2).contains(cursor)
            or card.adjusted(-2, -2, 2, 2).contains(cursor)
            or (bridge is not None and bridge.contains(cursor))
        ):
            self._hide_timer.start()
            return
        self.card.hide()

    def _show_card(self):
        self.card.place_next_to(self.ball.geometry())
        self.card.show()
        self.card.raise_()

    def _switch_primary(self, pid: str):
        _app_config["primary"] = pid
        save_config(_app_config)
        self._update_tray_menu()
        # Re-render from the cached snapshots right away: they are at most
        # one poll interval old, and waiting for a full fetch cycle means
        # waiting out the slowest CDP provider (often several seconds)
        # before the ball reacts to the click at all.
        self._apply_snapshots({})
        self.refresh()

    def _on_level_cycled(self):
        primary = _app_config.get("primary")
        snap = self.snapshots.get(primary)
        if not snap or not snap.levels:
            return
        keys = [q.level for q in snap.levels]
        cur = self.ball.current_level
        if cur in keys:
            idx = keys.index(cur)
            self.ball.current_level = keys[(idx + 1) % len(keys)]
        else:
            self.ball.current_level = keys[0]
        self.ball.update()
        self._apply_snapshots({})

    def open_settings(self):
        # Seed the dialog's per-provider login labels with the current
        # reality: if the ball is showing valid data for a provider, that
        # provider's session is alive. Otherwise starting every dialog
        # open at "暂无登录信息" and waiting for a CDP probe (1-3 s) to
        # flip it is needlessly noisy -- the user already KNOWS they're
        # logged in (the ball has numbers on it).
        initial_login = self._snapshot_login_state()
        dlg = SettingsDialog(parent=None, initial_login=initial_login)
        # Center on screen (not relative to ball position).
        screen = _available_geometry(self.ball.geometry().center())
        dlg._fit_to_screen(self.ball.geometry().center())
        dlg.move(
            screen.center().x() - dlg.width() // 2,
            screen.center().y() - dlg.height() // 2,
        )
        dlg.theme_changed.connect(self._on_live_theme_change)
        dlg.login_completed.connect(self._on_login_completed)
        # Cancelled fires from reject() AFTER _app_config has been rolled
        # back to the pre-dialog snapshot, so we can rebuild self.providers
        # to match and refresh the ball (otherwise the half-edited provider
        # would keep being polled until the next app restart).
        dlg.cancelled.connect(self._on_dialog_cancelled)
        # "保存" now applies (persist + take effect) without closing, so the
        # user can keep configuring. Closing the dialog (X / ESC / 取消)
        # ends exec().
        dlg.applied.connect(self._on_settings_applied)
        dlg.exec()
        # No final save here: every apply already persists via _on_settings_applied.

    def _snapshot_login_state(self) -> dict[str, bool]:
        """Per-provider login state at this instant, derived from snapshots.

        True when the most recent fetch for a provider succeeded with
        quota levels. Used to seed the dialog's status labels so they
        don't briefly flash "暂无登录信息" before flipping to "登录成功".
        """
        out: dict[str, bool] = {}
        for pid, snap in self.snapshots.items():
            out[pid] = bool(snap and snap.ok and snap.levels)
        return out

    def _on_login_completed(self):
        """A provider login completed in the settings dialog (qoder /
        volcengine). Rebuild providers from the in-memory config -- a
        freshly added provider that was never applied yet still needs to
        start fetching -- and refresh the ball immediately.

        Also normalises ``primary``: the probe fires before the user
        clicks 保存 (the cookie lives in the Chrome profile, not in the
        config), so apply()'s "default primary to first provider" path
        never ran. Without this, the ball sees ``primary=''`` in
        _apply_snapshots and stays on the red ``!`` despite a successful
        fetch.

        Volcengine probe passes a pre-parsed snapshot through the
        ``_login_snapshot_override`` stash (set by _on_volc_probe_ok):
        when present we push it straight to the ball, skipping a
        redundant headless fetch that would cost ~2-3 s. Qoder's probe
        only checks cookie presence so it leaves the stash as None and
        we fall through to refresh().

        Deliberately does NOT save_config(): login state lives in the
        Chrome profile, and the dialog may be mid-edit (the user may have
        just deleted a provider to reconfigure). Persisting on
        login-success is how a config once got wiped to providers=[],
        primary='' on disk.
        """
        _log.info("login completed in settings; refreshing ball")
        # Mirror apply()'s "primary defaults to first provider" rule so
        # the ball finds the snapshot when the user hasn't clicked 保存 yet.
        providers = _app_config.get("providers", [])
        if providers and not _app_config.get("primary"):
            _app_config["primary"] = providers[0]["id"]
            _log.info(f"login completed with empty primary; defaulting to {_app_config['primary']}")
        self._rebuild_providers()
        snap = getattr(self, "_login_snapshot_override", None)
        if snap is not None:
            primary = _app_config.get("primary")
            _log.info(f"login completed with pre-parsed snapshot for {primary}; "
                      f"skipping redundant fetch")
            self._apply_snapshots({primary: snap})
            self._login_snapshot_override = None
            return
        self.refresh()

    def _on_dialog_cancelled(self):
        """User closed the settings dialog with X / ESC / 取消 and the
        dialog already rolled _app_config back to its pre-open snapshot.

        Rebuild self.providers to drop anything that was added during the
        session, then refresh the ball so the rolled-back state takes
        effect immediately. The next fetch cycle will pick up the
        reverted provider list and the ball returns to whatever was
        showing before the dialog opened.
        """
        _log.info("settings dialog cancelled; rolling back in-memory state")
        self._login_snapshot_override = None
        self._rebuild_providers()
        self._update_tray_menu()
        self.refresh()

    def _on_settings_applied(self):
        if not _app_config.get("providers"):
            # Belt and braces: apply() already blocks an empty provider
            # list, but never persist a config with zero providers -- the
            # ball has nothing to show and the user is locked out of the
            # monitor until they hand-edit config.json.
            _log.warning("skipping save: provider list is empty")
            return
        save_config(_app_config)
        self._rebuild_providers()
        self.ball.warn = _app_config.get("warning_percent", 80)
        self.ball.crit = _app_config.get("critical_percent", 95)
        self.ball.refresh_theme()
        self.card.refresh_theme()
        self.timer.start(_app_config.get("poll_interval_sec", 10) * 1000)
        self._update_tray_menu()
        self.tray.showMessage("Coding Plan", "设置已保存，正在刷新...",
                              QSystemTrayIcon.MessageIcon.Information, 2000)
        self.refresh()

    def _on_live_theme_change(self):
        """Called when user changes theme in settings dialog (live preview)."""
        self.ball.refresh_theme()
        self.card.refresh_theme()
        if hasattr(self, "tray") and hasattr(self.tray, "setIcon"):
            self.tray.setIcon(self._make_icon())

    def refresh(self):
        # Ensure ball/card use the latest theme before rendering.
        self.ball.refresh_theme()
        self.card.refresh_theme()
        # Self-heal the ball's topmost placement: virtual-desktop switches can
        # drop it below ordinary windows (style bit set, z-order lost) without
        # any error anywhere. Re-asserting here rides the existing poll tick.
        self.ball.assert_topmost()
        # Provider fetches (CDP-based ones especially) can block for tens of
        # seconds -- they run in a background thread and hand their snapshots
        # back via _apply_snapshots. If the previous cycle is still in flight,
        # remember that a refresh was requested and run it when that cycle
        # lands (e.g. login just completed while a fetch was mid-skip).
        if self._fetch_worker is not None and self._fetch_worker.isRunning():
            _log.debug("refresh: previous fetch worker still running, deferring")
            self._refresh_pending = True
            return
        self._refresh_pending = False
        w = _FetchWorker(self.providers)
        w.done.connect(self._apply_snapshots)
        w.finished.connect(self._on_fetch_worker_done)
        self._fetch_worker = w
        w.start()

    def _on_fetch_worker_done(self):
        # Drop the reference so the finished QThread can be GC'd and the next
        # refresh() starts a fresh worker. A refresh requested while this
        # cycle was running fires now.
        self._fetch_worker = None
        if self._refresh_pending:
            self.refresh()

    def _apply_snapshots(self, snaps: dict):
        # Runs on the UI thread via the queued signal connection.
        self.snapshots.update(snaps)
        primary = _app_config.get("primary")
        primary_snap = self.snapshots.get(primary)
        if primary_snap and primary_snap.ok and primary_snap.levels:
            self.ball.set_error(False)
            if self.ball.current_level not in [q.level for q in primary_snap.levels]:
                self.ball.current_level = primary_snap.levels[0].level
            self.ball.update_snapshot(primary_snap, self.ball.current_level)
            _log.info(f"ball: primary={primary} ok "
                      f"({', '.join(f'{q.label} {q.used_percent:.1f}%' for q in primary_snap.levels)})")
        else:
            self.ball.set_error(True)
            err = primary_snap.error if primary_snap else "no snapshot yet"
            _log.warning(f"ball: primary={primary} ERROR state: {err}")

        # Update detail card: only show primary provider.
        primary_snap = self.snapshots.get(primary)
        self.card.render_snapshots(
            [primary_snap] if primary_snap else [], primary,
            _app_config.get("warning_percent", 80),
            _app_config.get("critical_percent", 95),
            primary_snap.fetched_at if primary_snap else None,
            self.ball.current_level,
        )
        # Tray tooltip.
        if primary_snap and primary_snap.ok and primary_snap.levels:
            q = primary_snap.get(self.ball.current_level) or primary_snap.levels[0]
            value = q.display_text if q.display_text is not None else f"已用 {_fmt_pct(q.used_percent)}"
            self.tray.setToolTip(f"Coding Plan · {_provider_label(primary)} · {_dimension_label(primary_snap, q)} {value}")
        else:
            err = primary_snap.error if primary_snap else "无主 Provider"
            self.tray.setToolTip(f"Coding Plan · 失败: {err}")

    def run(self):
        # Stop the ball's dock-poll timer on quit so it doesn't fire into
        # a half-destroyed widget.
        self.app.aboutToQuit.connect(self.ball.stop_dock_watch)
        rc = self.app.exec()
        # On exit (tray quit / X close / sys.exit), gracefully close any
        # dedicated Chrome instances we spawned so the profile dir is
        # unlocked and can be deleted without taskkill.
        #
        # Runs AFTER exec() returns, not from aboutToQuit: close_browser can
        # block for seconds waiting on CDP ports, and running it from the
        # aboutToQuit handler would freeze the UI thread while the ball and
        # tray are still on screen. With the event loop already stopped the
        # same code paths all run, just without a visible freeze. A plain
        # fire-and-forget thread is NOT an option either: the process would
        # exit mid-cleanup and leave the zombie Chrome / locked profile this
        # teardown exists to prevent.
        self._close_all_cdp_browsers()
        sys.exit(rc)

    def _close_all_cdp_browsers(self) -> None:
        """Walk configured volcengine + qoder providers, close any live
        headless Chrome so profile dirs are released.

        Volcengine uses two ports (LOGIN_PORT for the visible login
        window, DEFAULT_PORT for the headless polling Chrome). Both share
        the same profile dir, so both must be closed for the dir to be
        unlocked on Windows.

        Also stops the poll timer and waits (briefly) for the fetch worker:
        PySide6 aborts the process if a QThread is destroyed while still
        running, and closing Chrome under an in-flight CDP round-trip
        crashes the worker's websocket reads.

        Without this, killing the app leaves Chrome running and the
        `volcengine_profile/` / `qoder_profile/` directories stay
        locked on Windows (you can't delete them, and re-login fails
        because the new Chrome can't read the locked files)."""
        # Stop the poll timer first so no new fetch worker starts while
        # we're tearing Chrome down.
        self.timer.stop()
        w = self._fetch_worker
        if w is not None and w.isRunning():
            _log.info("waiting for fetch worker before closing Chrome")
            if not w.wait(5000):
                _log.warning("fetch worker still running after 5s; "
                             "closing Chrome anyway")

        from providers.volcengine_cdp import (
            VolcengineCdp,
            _legacy_profile_dir as v_legacy_dir,
            _profile_dir as v_profile_dir,
            close_browser,
            login_port_for,
            DEFAULT_PORT as VDFLT,
        )
        from providers.qoder import (
            QoderCdp,
            _legacy_profile_dir as q_legacy_dir,
            _profile_dir as q_profile_dir,
        )

        # Build (port, cdp) list for EVERY configured instance. Volcengine
        # owns a port pair per instance (headless + its login window); qoder
        # owns one port. Each CDP client carries the instance's own profile
        # dir so closing releases that dir (and its orphan scan entry).
        targets: list[tuple[int, object]] = []
        for p in _app_config.get("providers", []):
            ptype = p.get("type", "")
            creds = p.get("credentials", {})
            if ptype == "volcengine":
                port = int(creds.get("cdp_port", VDFLT))
                prof = v_profile_dir(p["id"])
                targets.append((port, VolcengineCdp(port, profile_dir=prof)))
                targets.append((login_port_for(port),
                                VolcengineCdp(login_port_for(port), profile_dir=prof)))
            elif ptype == "qoder":
                port = int(creds.get("cdp_port", 9333))
                targets.append((port, QoderCdp(port, profile_dir=q_profile_dir(p["id"]))))

        for port, cdp in targets:
            try:
                if not cdp.is_alive(timeout=0.5):
                    continue
                _log.info(f"closing Chrome on port {port}")
                # settle=0: teardown, nothing respawns on the profile.
                if close_browser(cdp, settle=0.0):
                    _log.info(f"Chrome on port {port} closed cleanly")
                else:
                    _log.warning(f"Chrome on port {port} did not exit in time")
            except Exception as e:
                _log.warning(f"cleanup error for port {port}: {e}")

        # Hard-kill safety net: enumerate all chrome.exe processes whose
        # --user-data-dir points at our profile dirs. Catches orphans the
        # per-port loop missed:
        #   1. Chrome opened by a provider the user removed mid-session
        #   2. Chrome on a port not yet known to config (race during start)
        #   3. Chrome that ignored Browser.close (WS handshake failed, hung
        #      process, etc.)
        # Order matters: try CDP graceful close first (flushes profile writes
        # and releases the user-data-dir singleton lock cleanly), hard-kill
        # only as a last resort. Hard-killing a mid-write Chrome CAN corrupt
        # its profile -- that is why we only fall back to it when graceful
        # close timed out AND the process is still running.
        try:
            import psutil
        except ImportError:
            return
        config_dir = _config_dir()
        # Profile dirs we consider "ours" -- every configured instance's dir
        # plus the two legacy canonical defaults (a provider removed
        # mid-session, or a migration that fell back to the legacy dir).
        our_profiles: set[str] = set()
        for p in _app_config.get("providers", []):
            ptype = p.get("type", "")
            if ptype == "volcengine":
                our_profiles.add(str(v_profile_dir(p["id"])))
            elif ptype == "qoder":
                our_profiles.add(str(q_profile_dir(p["id"])))
        our_profiles.add(str(v_legacy_dir()))
        our_profiles.add(str(q_legacy_dir()))
        for proc in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                if (proc.info.get("name") or "").lower() != "chrome.exe":
                    continue
                cmd = proc.info.get("cmdline") or []
                udd = None
                port = None
                for arg in cmd:
                    if arg.startswith("--user-data-dir="):
                        udd = arg.split("=", 1)[1]
                    elif arg.startswith("--remote-debugging-port="):
                        try:
                            port = int(arg.split("=", 1)[1])
                        except ValueError:
                            pass
                if not udd or not any(
                    Path(udd).resolve() == Path(p).resolve() for p in our_profiles
                ):
                    continue
                _log.warning(f"orphan Chrome found: pid={proc.pid} "
                             f"port={port} profile={udd}")
                graceful_ok = False
                if port is not None:
                    try:
                        # Use VolcengineCdp for the CDP call -- it only needs
                        # .base / .is_alive / .port which both classes share.
                        cdp = VolcengineCdp(port)
                        graceful_ok = close_browser(cdp, settle=0.0)
                    except Exception as e:
                        _log.warning(f"orphan graceful close failed: {e}")
                if not graceful_ok and proc.is_running():
                    _log.warning(f"hard-killing orphan Chrome pid={proc.pid}")
                    try:
                        proc.kill()
                        proc.wait(timeout=2)
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        pass
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            except Exception as e:
                _log.warning(f"orphan cleanup error: {e}")


def main():
    MonitorApp().run()


if __name__ == "__main__":
    main()
