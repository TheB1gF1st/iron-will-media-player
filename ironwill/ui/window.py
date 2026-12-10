"""MainWindow: the Movies & TV-style surface. Video fills the window; the controls float over it on a soft
gradient, fade away while you watch, and come back the moment the mouse moves."""
import ctypes
import ctypes.wintypes
import os
import re
import sys
from pathlib import Path

from PySide6.QtCore import QObject, Signal, QEasingCurve, QEvent, QPoint, QRectF, QSettings, Qt, QTimer, QVariantAnimation
from PySide6.QtGui import (QAction, QColor, QCursor, QFont, QKeySequence, QLinearGradient, QPainter, QPainterPath, QPixmap,
                           QGuiApplication, QRadialGradient, QFontDatabase, QFontMetrics, QPen)
from PySide6.QtWidgets import (QFileDialog, QGraphicsOpacityEffect, QHBoxLayout, QLabel, QMainWindow,
                               QMessageBox, QVBoxLayout, QWidget, QApplication, QPushButton,
                               QAbstractButton, QAbstractSlider, QLineEdit, QMenu)

import threading
import time

from .. import display, foreign_subs, playlist, taskbar
from ..engine import PlayerEngine, VisualizerPlayer
from ..settings import LANGUAGES, Config, apply_to_mpv
from ..video_view import MpvVideoWidget
from ..resume import ResumeStore
from .widgets import (ACCENT, themed, CloseOrb, Glyph, IconButton, ResumePrompt, SeekBar, SpeedControl, Toast, VolumeFlyout, dark_menu, fmt_time, ui_font,
                      volume_glyph)

ASSETS = Path(__file__).resolve().parent.parent / "assets"
FOLDER_ORDERS = {  # Explorer sort strings for the fixed choices in Options
    "name": "prop:System.ItemNameDisplay;", "name_desc": "prop:-System.ItemNameDisplay;",
    "modified_old": "prop:System.DateModified;", "modified_new": "prop:-System.DateModified;",
    "created_old": "prop:System.DateCreated;", "created_new": "prop:-System.DateCreated;",
    "size_small": "prop:System.Size;", "size_large": "prop:-System.Size;", "shuffle": "shuffle",
}
SUB_EXTS = {".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup"}
HIDE_AFTER_MS = 2500
SPEEDS = [0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0]
ASPECTS = [("Default", "no"), ("16:9", "16:9"), ("4:3", "4:3"), ("21:9", "2.33:1"), ("1:1", "1:1")]
DEBUG = bool(os.environ.get("IW_DEBUG"))


def log(*args):
    if DEBUG:  # to a file: without a console, stderr goes nowhere
        with open(os.path.join(os.environ.get("TEMP", "."), "iw-debug.log"), "a", encoding="utf-8") as f:
            print(time.strftime("%H:%M:%S"), *args, file=f)


FILE_FILTER = ("Media files (" + " ".join("*" + e for e in sorted(playlist.MEDIA_EXTS | playlist.PLAYLIST_EXTS))
               + " *.iso);;Playlists (*.m3u8 *.m3u);;Disc images (*.iso);;All files (*)")


class BottomBar(QWidget):
    """Title, seek bar, times and the transport row, painted over a dark fade."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 0, 22, 24)  # _layout() applies the bottom gap from Options > Interface
        lay.setSpacing(0)
        lay.addStretch(1)

        self.title = QLabel("")
        self.title.setFont(ui_font(32, QFont.Weight.Light))
        self.title.setStyleSheet("color: white;")
        lay.addWidget(self.title)
        lay.addSpacing(2)

        self.seek = SeekBar()
        lay.addWidget(self.seek)

        times = QHBoxLayout()
        times.setContentsMargins(2, 2, 2, 0)
        self.elapsed, self.remaining = QLabel("0:00:00"), QLabel("0:00:00")
        for lbl in (self.elapsed, self.remaining):
            lbl.setFont(ui_font(15))
            lbl.setStyleSheet("color: white;")
        times.addWidget(self.elapsed)
        times.addStretch(1)
        times.addWidget(self.remaining)
        lay.addLayout(times)
        lay.addSpacing(6)

        row = QHBoxLayout()
        row.setSpacing(6)
        self.volume = IconButton(Glyph.VOL3, "Volume")
        self.subs = IconButton(Glyph.SUBS, "Subtitles and audio")
        self.speed = SpeedControl()
        self.back = IconButton(Glyph.BACK10, "Back 10 seconds (Left)")
        self.play = IconButton(Glyph.PLAY, "Play (Space)", 22, 48)
        self.fwd = IconButton(Glyph.FWD30, "Forward 30 seconds (Shift+Right)")
        self.mini = IconButton(Glyph.MINI, "Mini view (always on top)")
        self.full = IconButton(Glyph.FULL, "Full screen (F)")
        self.more = IconButton(Glyph.MORE, "More options")
        self.shuffle = IconButton("", "Shuffle", 16)
        self.repeat = IconButton("", "Repeat", 16)
        # Music files only: one click = next visualizer, right-click = pick from the full list
        self.vis = QPushButton("")
        self.vis.setFont(ui_font(13))
        self.vis.setCursor(Qt.CursorShape.PointingHandCursor)
        self.vis.setToolTip("Visualizer: click for the next one, right-click for the list (V)")
        self.vis.setStyleSheet("QPushButton{color:white;background:rgba(255,255,255,30);border:1px solid rgba(255,255,255,70);"
                               "border-radius:6px;padding:4px 10px;}QPushButton:hover{background:rgba(255,255,255,60);}")
        self.vis.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.vis.hide()
        left, center, right = QHBoxLayout(), QHBoxLayout(), QHBoxLayout()
        for w in (self.volume, self.subs, self.speed, self.vis):
            left.addWidget(w)
        for w in (self.shuffle, self.back, self.play, self.fwd, self.repeat):
            center.addWidget(w)
        for w in (self.mini, self.full, self.more):
            right.addWidget(w)
        left.addStretch(1)
        right.insertStretch(0, 1)
        row.addLayout(left, 1)
        row.addLayout(center)
        row.addLayout(right, 1)
        lay.addLayout(row)

    def set_visualize_only(self, on):
        """PC-audio mode: only the visualizer switch, plus previous / play-pause / next for whatever the PC is
        playing (Spotify etc.), sent as Windows media keys. Normal mode puts the player's own buttons back."""
        for w in (self.title, self.seek, self.elapsed, self.remaining, self.volume, self.subs, self.speed,
                  self.mini, self.full, self.more, self.shuffle, self.repeat):
            w.setVisible(not on)
        if on:
            self.back.skip = self.fwd.skip = None
            self.back.set_glyph(""); self.back.setToolTip("Previous track (the app playing on this PC)")
            self.fwd.set_glyph(""); self.fwd.setToolTip("Next track (the app playing on this PC)")
            self.play.set_glyph(""); self.play.setToolTip("Play / pause (the app playing on this PC)")

    def paintEvent(self, _e):
        p = QPainter(self)
        g = QLinearGradient(0, 0, 0, self.height())
        g.setColorAt(0.0, QColor(0, 0, 0, 0))
        g.setColorAt(0.45, QColor(0, 0, 0, 90))
        g.setColorAt(1.0, QColor(0, 0, 0, 185))
        p.fillRect(self.rect(), g)


class CaptionBar(QWidget):
    """Minimize / maximize / close for windows without a title bar (borderless view and full screen).
    A small dark cluster in the top-right corner that fades in only when the mouse heads into that corner."""
    WIDTH, HEIGHT = 156, 36

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setFixedSize(self.WIDTH, self.HEIGHT)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        self.minimize = IconButton(Glyph.MINIMIZE, "Minimize", 11, 0)
        self.restore = IconButton(Glyph.RESTORE, "Exit full screen (Esc)", 11, 0)
        self.close_btn = IconButton(Glyph.CLOSE, "Close", 11, 0, hover=QColor(196, 43, 28))
        for b in (self.minimize, self.restore, self.close_btn):
            b.setFixedSize(52, self.HEIGHT)
            row.addWidget(b)

    def set_mode(self, fullscreen, maximized):
        if fullscreen:
            self.restore.set_glyph(Glyph.RESTORE)
            self.restore.setToolTip("Exit full screen (Esc)")
        else:
            self.restore.set_glyph(Glyph.RESTORE if maximized else Glyph.MAXIMIZE)
            self.restore.setToolTip("Restore" if maximized else "Maximize")

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(18, 18, 20, 210))
        path = QPainterPath()
        r = QRectF(self.rect())
        path.addRoundedRect(r.adjusted(0, -12, 12, 0), 10, 10)  # only the bottom-left corner shows rounded
        p.drawPath(path)


class BrandLabel(QWidget):
    """Text drawn as filled outlines with a hair of extra stroke, so the thin Poiret One reads on the dark screen."""

    def __init__(self, text, font, color, stroke=1.1, parent=None):
        super().__init__(parent)
        self.text, self.font_, self.color, self.stroke = text, font, QColor(color), stroke
        m = QFontMetrics(font)
        self.setFixedSize(m.horizontalAdvance(text) + 8, m.height() + 4)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        path = QPainterPath()
        path.addText(0, 0, self.font_, self.text)
        r = path.boundingRect()
        path.translate((self.width() - r.width()) / 2 - r.left(), (self.height() - r.height()) / 2 - r.top())
        p.setPen(QPen(self.color, self.stroke))
        p.setBrush(self.color)
        p.drawPath(path)


class PillButton(QPushButton):
    """Outlined pill drawn with anti-aliasing (stylesheet border-radius leaves jagged edges)."""

    def __init__(self, text, parent=None):
        super().__init__(text, parent)
        self.setFont(ui_font(13))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        fm = self.fontMetrics()
        self.setFixedSize(fm.horizontalAdvance(text) + 36, max(30, fm.height() + 14))
        self.blink = False
        self.pressed.connect(self._blink)

    def _blink(self):
        """A quick red flash on click, so you can see it registered."""
        self.blink = True
        self.update()
        QTimer.singleShot(220, lambda: (setattr(self, "blink", False), self.update()))

    def enterEvent(self, e):
        self.update()

    def leaveEvent(self, e):
        self.update()

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        hot = self.underMouse()
        r = QRectF(self.rect()).adjusted(0.75, 0.75, -0.75, -0.75)
        if self.blink:
            p.setBrush(QColor(232, 17, 35, 200))   # red fill while it blinks
        elif self.isDown():
            p.setBrush(QColor(255, 255, 255, 20))
        else:
            p.setBrush(Qt.BrushStyle.NoBrush)
        # Faded until hovered, so they stay quiet on the otherwise empty start screen
        p.setPen(QPen(QColor("#E81123") if hot or self.blink else QColor(255, 255, 255, 38), 1.3))
        p.drawRoundedRect(r, r.height() / 2, r.height() / 2)
        p.setPen(QColor(255, 255, 255, 255 if hot or self.blink else 95))
        p.setFont(self.font())
        p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self.text())


class Welcome(QWidget):
    """Shown before anything is opened."""

    def __init__(self, on_open, parent=None, on_menu=None, on_more=None, on_pc_audio=None, on_dupes=None):
        super().__init__(parent)
        self.setMouseTracking(True)  # so moving toward the top drops the close orb here as well
        self.on_menu = on_menu
        # Top-left "..." for people who don't think to right-click: Settings (the full menu) and Options
        self.more = IconButton(Glyph.MORE, "Settings and options", parent=self)
        self.more.move(12, 12)
        if on_more:
            self.more.clicked.connect(lambda: on_more(self.more))
        lay = QVBoxLayout(self)
        lay.addStretch(1)
        # "I will" brush script from the Iron Will Fitness logo, scaled to the window in resizeEvent.
        self.logo_src = QPixmap(str(ASSETS / "i-will.png"))
        self.logo = QLabel()
        self.logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self.logo, 0, Qt.AlignmentFlag.AlignHCenter)
        lay.addSpacing(14)
        # Reads as "I will … media player": the promise that it plays anything.
        # Poiret One (SIL OFL, bundled): the same lettering as "MEDIA" in the I Will Media logo, a hair thicker.
        fid = QFontDatabase.addApplicationFont(str(ASSETS / "fonts" / "PoiretOne-Regular.ttf"))
        fams = QFontDatabase.applicationFontFamilies(fid) if fid >= 0 else []
        f2 = QFont(fams[0] if fams else "Segoe UI")
        f2.setPixelSize(34)
        f2.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 16)
        sub = BrandLabel("MEDIA PLAYER", f2, ACCENT.name())
        btn = QPushButton("  Open a file")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn.setFont(ui_font(16, QFont.Weight.DemiBold))
        btn.setFixedSize(220, 48)
        btn.setStyleSheet(themed("QPushButton { color: white; background: #E81123; border: none; border-radius: 24px; }"
                          "QPushButton:hover { background: #F0303F; } QPushButton:pressed { background: #C50F1F; }"))
        btn.clicked.connect(on_open)
        hint = QLabel("or drop a video anywhere  ·  Ctrl+O")
        hint.setFont(ui_font(14))
        hint.setStyleSheet("color: rgba(255,255,255,140);")
        lay.addWidget(sub, 0, Qt.AlignmentFlag.AlignHCenter)
        lay.addSpacing(40)
        lay.addWidget(btn, 0, Qt.AlignmentFlag.AlignHCenter)
        lay.addSpacing(14)
        lay.addWidget(hint, 0, Qt.AlignmentFlag.AlignHCenter)
        lay.addStretch(1)
        # Small shortcuts at the bottom, so nobody has to dig through the right-click menu for them.
        pills = QHBoxLayout()
        pills.setSpacing(12)
        pills.addStretch(1)
        for text, tip, fn in (("Visualize PC audio", "Show a visualizer for Spotify, YouTube or anything else playing on this PC", on_pc_audio),
                              ("Find duplicates", "Find duplicate videos in your folders (Ctrl+D)", on_dupes)):
            if not fn:
                continue
            pill = PillButton(text)
            pill.setToolTip(tip)
            pill.clicked.connect(fn)
            pills.addWidget(pill)
        made = [pills.itemAt(i).widget() for i in range(pills.count()) if pills.itemAt(i).widget()]
        if made:  # same width for every pill, so they look like a matched pair
            wmax = max(w.width() for w in made)
            for w in made:
                w.setFixedWidth(wmax)
        pills.addStretch(1)
        lay.addLayout(pills)
        lay.addSpacing(18)

    def contextMenuEvent(self, e):
        # It covers the video until something is opened: right-click still brings up the menu (Options, Open...)
        if self.on_menu:
            self.on_menu(e.globalPos())

    def resizeEvent(self, e):
        super().resizeEvent(e)
        width = int(min(560, max(220, self.width() * 0.42, 0)))
        width = min(width, int(self.height() * 1.0))
        ratio = self.devicePixelRatioF()
        pm = self.logo_src.scaledToWidth(int(width * ratio), Qt.TransformationMode.SmoothTransformation)
        pm.setDevicePixelRatio(ratio)
        self.logo.setPixmap(pm)

    def paintEvent(self, _e):
        p = QPainter(self)
        g = QRadialGradient(self.width() / 2, self.height() * 0.42, max(self.width(), self.height()) * 0.7)
        g.setColorAt(0.0, QColor(68, 16, 22))   # a visible deep red glow behind the logo...
        g.setColorAt(0.3, QColor(38, 13, 17))
        g.setColorAt(0.65, QColor(14, 11, 12))
        g.setColorAt(1.0, QColor(5, 5, 6))      # ...fading to near-black edges
        p.fillRect(self.rect(), g)


# MPC-BE's Video Frame modes, mapped to mpv's scaling options.
FRAME_PREFS = {"inside": {"keepaspect": True, "unscaled": "no", "panscan": 0.0},
               "outside": {"keepaspect": True, "unscaled": "no", "panscan": 1.0},
               "stretch": {"keepaspect": False, "unscaled": "no", "panscan": 0.0},
               "normal": {"keepaspect": True, "unscaled": "yes", "panscan": 0.0},
               "half": {"keepaspect": True, "unscaled": "yes", "panscan": 0.0},
               "double": {"keepaspect": True, "unscaled": "yes", "panscan": 0.0}}


def set_topmost(hwnd, on):
    """Put a window in (or take it out of) the always-on-top band. The insert-after handle must be passed as a
    pointer: a plain Python -1 goes through ctypes as a 32-bit int, which 64-bit Windows reads as an ordinary
    window handle and silently ignores."""
    after = ctypes.c_void_p(-1 if on else -2)  # HWND_TOPMOST / HWND_NOTOPMOST
    ctypes.windll.user32.SetWindowPos(ctypes.c_void_p(hwnd), after, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)


class MainWindow(QMainWindow):
    def __init__(self, start_file=None):
        super().__init__()
        self.settings = QSettings("IronWill", "IronWillMediaPlayer")
        self.setWindowTitle("Iron Will Media Player")
        self.setMinimumSize(480, 300)
        self.setAcceptDrops(True)
        self.setStyleSheet("QMainWindow { background: black; } QToolTip { color: white; background: #202020;"
                           " border: 1px solid #3a3a3a; padding: 4px; }")
        self.duration = 0.0
        self.position = 0.0
        self.paused = True
        self.mini_geometry = None
        self.was_maximized = False
        # Our own full screen mode. Qt also calls a borderless maximized window "full screen", which made the border
        # and View > Presets stop applying, so the frame and menu bar follow this instead of isFullScreen().
        self.in_fullscreen = False
        self.last_mouse = QPoint()
        self.actions_by_id = {}
        self.sysmenu = None
        self.borderless = False
        self.current_sort = None  # the folder order last used for next / previous
        self.edge_cursor = False
        self.after_once = "nothing"  # After Playback > Once (not saved)
        self.stats_on = False
        # Mouse state for MPC-BE-style bindings, hold-to-fast-forward and drag-to-move.
        self.press_pos = None
        self.right_down = self.right_used = False
        self.boost_speed = None
        self.wheel_acc = [0, 0]
        self.longpress_timer = QTimer(self, singleShot=True)
        self.longpress_timer.timeout.connect(self._start_boost)
        self.press_zone = None    # "back" (left third), "fwd" (right third) or None (middle) for click-and-hold
        self.rewinding = False
        self.rewind_was_paused = False
        self.rewind_timer = QTimer(self, interval=150)
        self.rewind_timer.timeout.connect(self._rewind_tick)

        self.cfg = Config()
        self.tray, self.paused_by_minimize = None, False
        self.opacity = int(self.cfg["opacity"])  # this window's transparency (View > Transparency), in percent
        self.preview_proc, self.preview_want, self.clock = None, None, None
        self.preview_timer = QTimer(self, singleShot=True, interval=180)
        self.preview_timer.timeout.connect(self._grab_preview)
        from PySide6.QtCore import QFileSystemWatcher
        self.sub_watch = QFileSystemWatcher(self)
        self.sub_watch.fileChanged.connect(self._sub_file_changed)
        self.engine = PlayerEngine(self)
        failed = apply_to_mpv(self.engine.mpv, self.cfg.values)
        for label, err in failed:
            log("setting not applied:", label, err)
        stage = QWidget()
        stage.setMouseTracking(True)
        self.setCentralWidget(stage)
        self.stage = stage
        self.video = MpvVideoWidget(self.engine, stage)
        self.visualizer = None  # created only for audio files that need a picture
        self.vis_sync = QTimer(self, interval=250)
        self.vis_sync.timeout.connect(self._sync_visualizer)
        self._last_vis_seek = 0.0
        self.welcome = Welcome(self.open_dialog, stage, on_menu=lambda pos: self.show_context_menu(pos),
                               on_more=self._welcome_more, on_pc_audio=lambda: self.toggle_pc_audio(),
                               on_dupes=lambda: self.open_duplicates())
        self.bar = BottomBar(stage)
        self.prev_btn = IconButton(Glyph.LEFT, "Previous in folder (PgUp)", 22, 48)
        self.next_btn = IconButton(Glyph.RIGHT, "Next in folder (PgDn)", 22, 48)
        for b in (self.prev_btn, self.next_btn):
            b.setParent(stage)
            b.setFixedSize(44, 88)
        self.caption = CaptionBar(stage)
        self.caption.hide()
        self.caption_fx = QGraphicsOpacityEffect(self.caption)
        self.caption_fx.setOpacity(0.0)
        self.caption.setGraphicsEffect(self.caption_fx)
        self.caption_anim = QVariantAnimation(self, duration=180)
        self.caption_anim.valueChanged.connect(self.caption_fx.setOpacity)
        self.caption_anim.finished.connect(lambda: self.caption_fx.opacity() < 0.05 and self.caption.hide())
        self.caption_timer = QTimer(self, singleShot=True, interval=700)
        self.caption_timer.timeout.connect(lambda: self._fade_caption(False))
        # Round close button that drops down from the top centre when the mouse is in the top quarter.
        self.close_orb = CloseOrb(stage)
        self.close_orb.clicked.connect(self.close)
        self.close_orb.hide()
        self.orb_shown = 0.0  # 0 = tucked away above the window, 1 = fully dropped down
        self.orb_anim = QVariantAnimation(self, duration=200)
        self.orb_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.orb_anim.valueChanged.connect(self._place_orb)
        self.toast = Toast(stage)
        self.resume = ResumeStore()
        self.loaded_ok = False
        self.pending_resume = None
        self.loop = {"a": None, "b": None}  # A-B loop markers (seconds); mpv is told via _sync_ab
        self.custom_list = None  # files from an opened .m3u: next / previous follow it instead of the folder
        self.view360 = None  # {"yaw", "pitch", "fov"} while a 360° video is shown as a movable flat view
        self.drag360_from, self.drag360_moved = None, False
        self.drag360_timer = QTimer(self, singleShot=True, interval=33)
        self.drag360_timer.timeout.connect(self._apply_360)
        self.prompt = ResumePrompt(stage)
        self.prompt.chosen.connect(self._resume_choice)
        self.flyout = VolumeFlyout(self)

        # Chrome fade (bar + side arrows + full-screen caption buttons) --------------------------------
        self.chrome = [self.bar, self.prev_btn, self.next_btn]  # the caption buttons fade on their own (corner)
        self.effects = {}
        for w in self.chrome:
            eff = QGraphicsOpacityEffect(w)
            eff.setOpacity(1.0)
            w.setGraphicsEffect(eff)
            self.effects[w] = eff
        self.chrome_visible = True
        self.fade = QVariantAnimation(self, duration=260)
        # The side arrow under the pointer stays put while the rest fades, so a click never lands on the video
        # (and pauses it) because the arrow vanished from under the mouse.
        self.fade.valueChanged.connect(lambda v: [e.setOpacity(1.0 if self._held_arrow(w) else v)
                                                  for w, e in self.effects.items()])
        self.fade.finished.connect(self._fade_done)
        self.hide_timer = QTimer(self, singleShot=True, interval=HIDE_AFTER_MS)
        self.hide_timer.timeout.connect(self.hide_chrome)

        self._wire()
        self._build_actions()
        self._build_menubar()
        QApplication.instance().installEventFilter(self)

        if self.cfg["remember_volume"]:
            self.engine.set_volume(float(self.settings.value("volume", 100)))
        geo = self.settings.value("geometry")
        if self.cfg["startup_size"] == "specified":
            self.resize(int(self.cfg["startup_w"]), int(self.cfg["startup_h"]))
        elif geo is not None and self.cfg["remember_geometry"]:
            self.restoreGeometry(geo)
        else:
            self.resize(1280, 760)
        self._fit_start_window(restored=geo is not None and self.cfg["startup_size"] != "specified"
                               and self.cfg["remember_geometry"])
        if self.cfg["remember_mute"]:
            self.engine.mpv.mute = self.settings.value("mute", "false") in (True, "true")
        self._set_loaded(False)
        self.apply_settings()
        if start_file:
            QTimer.singleShot(0, lambda: self.open_path(start_file))

    # Wiring ------------------------------------------------------------------------------------------------
    def _wire(self):
        e, b = self.engine, self.bar
        e.position_changed.connect(self._on_position)
        e.duration_changed.connect(self._on_duration)
        e.pause_changed.connect(self._on_pause)
        e.volume_changed.connect(self._on_volume)
        e.mute_changed.connect(lambda _m: self._on_volume(e.volume))
        e.end_reached.connect(self._on_end)
        e.file_loaded.connect(self._on_loaded)
        e.track_picked.connect(self._save_tracks)
        e.load_failed.connect(self._on_load_failed)
        self.bar.seek.hover_changed.connect(self._seek_hover)
        self.bar.seek.menu_requested.connect(self._seek_menu)

        b.seek.seek_requested.connect(lambda s, exact: e.seek(s, exact))
        b.seek.loop_clear_requested.connect(self._clear_loop_from_timeline)
        b.seek.loop_moved.connect(self._loop_dragged)
        b.seek.loop_hint.connect(lambda: self.toast.show_message("Click the same spot again to clear the A-B loop"))
        b.play.clicked.connect(lambda: self._media_key(0xB3) if getattr(self, "pc_audio", None) else self.play_pause())
        b.back.clicked.connect(lambda: self._media_key(0xB1) if getattr(self, "pc_audio", None) else e.skip(-self.cfg["skip_back"]))
        b.fwd.clicked.connect(lambda: self._media_key(0xB0) if getattr(self, "pc_audio", None) else e.skip(self.cfg["skip_fwd"]))
        e.title_changed.connect(self._on_media_title)
        b.full.clicked.connect(self.toggle_fullscreen)
        b.mini.clicked.connect(self.toggle_mini)
        b.volume.clicked.connect(self._show_flyout)
        b.speed.step.connect(self.step_speed)
        b.speed.pick.connect(self._speed_menu)
        e.speed_changed.connect(b.speed.set_speed)
        b.subs.clicked.connect(lambda: self._popup(self._tracks_menu(), b.subs))
        b.more.clicked.connect(lambda: self._popup(self._more_menu(), b.more))
        b.shuffle.clicked.connect(lambda: self._pc_mode_click("shuffle") if getattr(self, "pc_audio", None) else self.toggle_shuffle())
        b.repeat.clicked.connect(lambda: self._pc_mode_click("repeat") if getattr(self, "pc_audio", None) else self.cycle_repeat())
        b.vis.clicked.connect(lambda: self.cycle_visualizer(1))
        b.vis.customContextMenuRequested.connect(lambda _p: self._vis_menu())
        from PySide6.QtGui import QShortcut
        QShortcut(QKeySequence("V"), self, activated=lambda: b.vis.isVisible() and self.cycle_visualizer(1))
        QShortcut(QKeySequence("Shift+V"), self, activated=lambda: b.vis.isVisible() and self.cycle_visualizer(-1))
        self.prev_btn.clicked.connect(lambda: self.play_neighbor(-1))
        self.next_btn.clicked.connect(lambda: self.play_neighbor(1))
        self.caption.minimize.clicked.connect(self.showMinimized)
        self.caption.restore.clicked.connect(self._caption_restore)
        self.caption.close_btn.clicked.connect(self.close)
        self.flyout.volume_changed.connect(e.set_volume)
        self.flyout.mute_btn.clicked.connect(e.toggle_mute)
        # mpv may report initial values before these connections exist; sync once so nothing is missed.
        self._on_pause(bool(e.mpv.pause))

    def _build_actions(self):
        def act(aid, text, keys, fn):
            a = QAction(text, self)
            a.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
            a.triggered.connect(fn)
            self.addAction(a)
            self.actions_by_id[aid] = (a, keys)
            return a

        e, c = self.engine, self.cfg
        self.act_open = act("open", "Open file(s)…", ["Ctrl+O"], self.open_dialog)
        act("play_pause", "Play / pause", ["Space", "K", "Media Play"], self.play_pause)
        act("seek_back", "Jump back (arrow step)", ["Left", "J"], lambda: self._pc_or(0xB1, lambda: e.skip(-c["arrow_step"])))
        act("seek_fwd", "Jump forward (arrow step)", ["Right", "L"], lambda: self._pc_or(0xB0, lambda: e.skip(c["arrow_step"])))
        act("skip_back", "Back button jump", ["Shift+Left"], lambda: self._pc_or(0xB1, lambda: e.skip(-c["skip_back"])))
        act("skip_fwd", "Forward button jump", ["Shift+Right"], lambda: self._pc_or(0xB0, lambda: e.skip(c["skip_fwd"])))
        act("vol_up", "Volume up", ["Up"], lambda: self.nudge_volume(c["volume_step"]))
        act("vol_down", "Volume down", ["Down"], lambda: self.nudge_volume(-c["volume_step"]))
        act("mute", "Mute", ["M"], e.toggle_mute)
        act("fullscreen", "Full screen", ["F", "F11", "Alt+Return"], self.toggle_fullscreen)
        act("exit_fullscreen", "Exit full screen", ["Escape"], self.exit_fullscreen)
        act("mini", "Mini view", ["Ctrl+M"], self.toggle_mini)
        act("border", "Window border on/off", ["Ctrl+B"], lambda: self.set_pref("borderless", not c["borderless"]))
        act("next", "Next file in folder", ["PgDown", "N", "Media Next"], lambda: self.play_neighbor(1))
        act("prev", "Previous file in folder", ["PgUp", "P", "Media Previous"], lambda: self.play_neighbor(-1))
        act("frame_next", "Next frame", ["."], lambda: e.frame_step(True))
        act("frame_prev", "Previous frame", [","], lambda: e.frame_step(False))
        self.act_shot = act("screenshot", "Save current frame", ["Shift+S"], self.save_frame)
        act("speed_up", "Increase rate", ["Ctrl+Up", "]"], lambda: self.step_speed(1))
        act("speed_down", "Decrease rate", ["Ctrl+Down", "["], lambda: self.step_speed(-1))
        act("speed_reset", "Reset rate", ["Ctrl+R", "Backspace"], lambda: self.set_speed(1.0))
        act("goto", "Go to a time", ["Ctrl+G"], self.go_to_time)
        act("bookmark", "Add bookmark", ["Ctrl+Shift+B"], self.add_bookmark)
        act("library", "Library", ["Ctrl+L"], self.open_library)
        self.act_options = act("options", "Options…", ["O", "Ctrl+,"], self.open_options)
        # MPC-BE's shortcuts for the view and zoom menus
        act("properties", "Properties", ["Shift+F10"], self.show_properties)
        act("duplicates", "Find duplicates", ["Ctrl+D"], self.open_duplicates)
        act("exit", "Exit", ["Alt+X"], self.close)
        act("zoom_50", "Window size 50%", ["Alt+1"], lambda: self.fit_to_video(0.5))
        act("zoom_100", "Window size 100%", ["Alt+2"], lambda: self.fit_to_video(1.0))
        act("zoom_200", "Window size 200%", ["Alt+3"], lambda: self.fit_to_video(2.0))
        act("zoom_auto", "Window size: auto fit", ["Alt+4"], lambda: self.fit_to_video(None))
        act("seek_back_small", "Small jump back", ["Ctrl+Left"], lambda: self.engine.skip(-self.cfg["small_step"]))
        act("open_url", "Open URL…", ["Ctrl+U"], self.open_url)
        act("opacity_up", "More solid", ["Ctrl+Shift+Up"], lambda: self.set_opacity(self.opacity + 10))
        act("opacity_down", "More transparent", ["Ctrl+Shift+Down"], lambda: self.set_opacity(self.opacity - 10))
        for n in range(10):  # Glass2K's hotkeys: Ctrl+Shift+1 = 10% ... Ctrl+Shift+9 = 90%, Ctrl+Shift+0 = solid
            pct = n * 10 or 100
            act(f"opacity_{pct}", f"Transparency {pct}%", [f"Ctrl+Shift+{n}"], lambda _c=False, p=pct: self.set_opacity(p))
        act("seek_fwd_small", "Small jump forward", ["Ctrl+Right"], lambda: self.engine.skip(self.cfg["small_step"]))
        act("sub_delay_down", "Subtitle delay -", ["F1"],
            lambda: self.nudge_delay("sub-delay", -self.cfg["sub_delay_step"] / 1000, "Subtitle delay"))
        act("sub_delay_up", "Subtitle delay +", ["F2"],
            lambda: self.nudge_delay("sub-delay", self.cfg["sub_delay_step"] / 1000, "Subtitle delay"))
        act("audio_delay_down", "Audio delay -", ["-"],
            lambda: self.nudge_delay("audio-delay", -self.cfg["audio_delay_step"] / 1000, "Audio delay"))
        act("audio_delay_up", "Audio delay +", ["+", "="],
            lambda: self.nudge_delay("audio-delay", self.cfg["audio_delay_step"] / 1000, "Audio delay"))
        act("menubar", "Show / hide the menu bar", ["Ctrl+0"], lambda: self.set_pref("show_menubar", not c["show_menubar"]))
        act("stats", "Statistics overlay", ["Ctrl+4", "Ctrl+J"], self.toggle_stats)

    def shortcut_text(self, aid):
        """Current primary shortcut for an action, for showing beside menu items."""
        pair = self.actions_by_id.get(aid)
        if not pair or not pair[0].shortcuts():
            return ""
        return pair[0].shortcuts()[0].toString(QKeySequence.SequenceFormat.NativeText)

    def stop(self):
        if not self.engine.path:
            return
        self._stop_visualizer()
        self._keep_awake(False)
        self._remember_position(force=True)
        self.engine.mpv.command("stop")
        self.engine.path = ""
        self.exit_fullscreen()
        self.setWindowTitle("Iron Will Media Player")
        self._set_loaded(False)
        self.video.update()
        if self.cfg["reset_after_close"] and not (self.isFullScreen() or self.isMaximized()):
            size = (int(self.cfg["startup_w"]), int(self.cfg["startup_h"])) \
                if self.cfg["startup_size"] == "specified" else (1280, 760)
            self.resize(*size)

    def _fit_start_window(self, restored):
        """Open big enough to show the whole start page (logo and pills), never bigger than the screen, and
        centred unless the last position was restored. Sizes are in Qt's scaled pixels, so this holds at any
        Windows text size."""
        area = self.screen().availableGeometry()
        w, h = self.width(), self.height()
        if w < area.width() * 0.6 or h < area.height() * 0.6:  # too small to show the start page properly
            w = int(area.width() * 0.7)
            h = int(w * 9 / 16) + (self.menuBar().height() if self.menuBar().isVisible() else 0)
        w, h = min(w, area.width() - 20), min(h, area.height() - 20)
        self.resize(w, h)
        frame = self.frameGeometry()
        on_screen = area.intersects(frame) and area.contains(frame.center())
        if not restored or not on_screen:
            self.move(area.left() + (area.width() - frame.width()) // 2, area.top() + (area.height() - frame.height()) // 2)

    def fit_to_video(self, scale):
        w = self.engine.mpv._get_property("dwidth") if self.engine.path else None
        h = self.engine.mpv._get_property("dheight") if self.engine.path else None
        if not w or not h:
            return
        if self.isFullScreen():
            self.exit_fullscreen()
        if self.isMaximized():
            self.showNormal()
        ratio = self.devicePixelRatioF()
        area = self.screen().availableGeometry()
        if scale is None or isinstance(scale, str):  # Auto Fit: as big as fits in a share of the screen
            share = {"50": 0.5, "video": 1.0}.get(scale, 0.75)
            scale = min(area.width() * share * ratio / w, area.height() * share * ratio / h)
            if scale == "video" or share == 1.0:
                scale = min(1.0, scale)  # the video's own size, shrunk only when it doesn't fit
        cw = min(int(w * scale / ratio), area.width() - 40)
        ch = min(int(h * scale / ratio), area.height() - 80)
        extra = self.menuBar().height() if self.menuBar().isVisible() else 0
        self.resize(cw, ch + extra)

    def full_menu(self, parent):
        from . import menus
        m = dark_menu(parent, "Iron Will")
        menus.fill_qt(m, menus.build(self), dark_menu)
        return m

    def nativeEvent(self, event_type, message):
        # event_type arrives as a QByteArray, which never equals a plain bytes literal: convert first.
        if bytes(event_type) == b"windows_generic_MSG":
            msg = ctypes.wintypes.MSG.from_address(int(message))
            if self.sysmenu and self.sysmenu.handle(msg):
                return True, 0
            if msg.message == 0x0312:  # WM_HOTKEY: global media keys
                {1: self.engine.toggle_pause, 2: lambda: self.play_neighbor(1), 3: lambda: self.play_neighbor(-1),
                 4: self.stop}.get(msg.wParam, lambda: None)()
                return True, 0
            if msg.message == 0x0111 and (msg.wParam >> 16) == 0x1800:  # WM_COMMAND / THBN_CLICKED: taskbar buttons
                {101: lambda: self.play_neighbor(-1), 102: self.play_pause, 103: lambda: self.play_neighbor(1)}.get(
                    msg.wParam & 0xFFFF, lambda: None)()
                return True, 0
            if msg.message == 0x0216 and self.cfg["snap_edges"]:  # WM_MOVING
                self._snap_rect(ctypes.wintypes.RECT.from_address(msg.lParam))
            elif msg.message == 0x0214 and self.cfg["limit_proportions"]:  # WM_SIZING
                self._keep_proportions(ctypes.wintypes.RECT.from_address(msg.lParam), msg.wParam)
        return super().nativeEvent(event_type, message)

    def _snap_rect(self, r, gap=16):
        """Pull a window being dragged flush against the edges of its monitor's work area."""
        area = self.screen().availableGeometry()
        k = self.devicePixelRatioF()
        L, T, Rt, B = (int(v * k) for v in (area.left(), area.top(), area.right() + 1, area.bottom() + 1))
        w, h = r.right - r.left, r.bottom - r.top
        if abs(r.left - L) < gap:
            r.left, r.right = L, L + w
        elif abs(r.right - Rt) < gap:
            r.left, r.right = Rt - w, Rt
        if abs(r.top - T) < gap:
            r.top, r.bottom = T, T + h
        elif abs(r.bottom - B) < gap:
            r.top, r.bottom = B - h, B

    def _keep_proportions(self, r, edge):
        """While resizing, keep the video area the same shape as the video (MPC-BE: Limit window proportions)."""
        vw = self.engine.mpv._get_property("dwidth") if self.engine.path else None
        vh = self.engine.mpv._get_property("dheight") if self.engine.path else None
        if not vw or not vh:
            return
        k = self.devicePixelRatioF()
        frame_w = int((self.frameGeometry().width() - self.stage.width()) * k)
        frame_h = int((self.frameGeometry().height() - self.stage.height()) * k)
        w, h = r.right - r.left - frame_w, r.bottom - r.top - frame_h
        if edge in (3, 6):  # top / bottom edge: width follows height
            w = int(h * vw / vh)
            r.right = r.left + w + frame_w
        else:  # sides and corners: height follows width
            h = int(w * vh / vw)
            if edge in (3, 4, 5):  # top edges move the top
                r.top = r.bottom - h - frame_h
            else:
                r.bottom = r.top + h + frame_h

    def action_table(self):
        """(id, label, default keys) for the Options > Keys page."""
        return [(aid, a.text().replace("…", ""), keys) for aid, (a, keys) in self.actions_by_id.items()]

    def open_options(self, page=None):
        from .options import OptionsDialog  # imported lazily: only needed when the window opens
        self.hide_timer.stop()
        dlg = OptionsDialog(self)
        if page:
            dlg.select_page(page)
        dlg.exec()
        self.show_chrome()

    def apply_settings(self):
        """Re-read app-side preferences (mpv-side ones are pushed by settings.apply_to_mpv)."""
        c = self.cfg
        QTimer.singleShot(0, self.update_share)
        QTimer.singleShot(0, self._apply_visualizer)  # Options-page changes take effect now, not on the next file
        self.hide_timer.setInterval(int(c["hide_delay"] * 1000))
        overrides = c.values.get("keys", {})
        for aid, (a, keys) in self.actions_by_id.items():
            if aid in overrides:
                seq = overrides[aid]
                a.setShortcuts([QKeySequence(seq)] + [QKeySequence(k) for k in keys[1:]] if seq else [])
            else:
                a.setShortcuts([QKeySequence(k) for k in keys])
        self._sync_transport()
        self.toast.enabled = c["toast"]
        self.toast.set_style("Segoe UI", c["osd_size"], "#FFFFFF")  # only the size is adjustable: the look stays
        from . import widgets as _w
        _w.ZERO_HOURS = bool(c["show_zero_hours"])
        self.bar.seek.show_time = bool(c["seek_tooltip"])
        self.resume.max_entries = int(c["history_max"])
        self._update_clock()
        self._register_media_keys(bool(c["global_media_keys"]))
        if not c["taskbar"]:
            self._taskbar_progress(None)
        if not int(c["recent_count"]):
            self.settings.setValue("recent", [])
        self._sync_tray()
        self._set_priority()
        if c["opacity"] != getattr(self, "applied_opacity", c["opacity"]):  # Options changed the default
            self.set_opacity(c["opacity"], announce=False)
        self.applied_opacity = c["opacity"]
        self.setWindowOpacity(1.0 if c["opacity_hover_solid"] and self.underMouse() else self.opacity / 100)
        if c["video_frame"] != getattr(self, "applied_frame", c["video_frame"]):
            # Options changed the default video frame: push the matching scaling options (only on a change, so the
            # separate Keep Aspect Ratio checkbox still works on its own)
            stale = {k: v for k, v in FRAME_PREFS.get(c["video_frame"], FRAME_PREFS["inside"]).items() if c[k] != v}
            c.values.update(stale)
            apply_to_mpv(self.engine.mpv, c.values, only=list(stale))
            self._apply_video_zoom()
        self.applied_frame = c["video_frame"]
        if self.engine.path:
            self._show_times()
        self.bar.title.setStyleSheet(f"color: {c['title_color'] or '#FFFFFF'};")
        _tf = ui_font(int(c["title_size"] or 32), QFont.Weight.Light)  # default look is 32 px Segoe UI Light
        if c["title_font"] and c["title_font"] != "Segoe UI":
            _tf.setFamily(c["title_font"]); _tf.setWeight(QFont.Weight.Normal)
        self.bar.title.setFont(_tf)
        if self.mini_geometry is None:
            self._set_topmost(self._topmost_wanted())
        self.menuBar().setVisible(bool(c["show_menubar"]) and not self.in_fullscreen)
        self._layout()
        self._update_neighbors()
        self._sync_ab()  # repeat on/off changes what an A-only marker does
        self._sync_border()
        self._update_awake()

    def _sync_border(self):
        """Borderless window, like mpv's Window > Border: same size and place, no title bar or frame."""
        want = bool(self.cfg["borderless"])
        if want == self.borderless or self.in_fullscreen:
            return  # full screen is already frameless; exit_fullscreen re-syncs
        self.borderless = want
        if not self.isVisible():  # at startup: just set the flag before the first show
            self.setWindowFlag(Qt.WindowType.FramelessWindowHint, want)
            return
        maximized = self.isMaximized()
        # The video area on screen; keep it exactly where it is (a maximized window keeps its restore size).
        client = self.normalGeometry() if maximized else self.geometry()
        self.setWindowFlag(Qt.WindowType.FramelessWindowHint, want)  # Windows recreates the native window
        if maximized:
            self.setGeometry(client)
            self.showMaximized()
        else:
            self.show()
            self.setGeometry(client)
        if self.sysmenu:  # the new native window has a fresh title-bar menu
            self.sysmenu.installed = False
            self.sysmenu.rebuild()
        self._set_topmost(self._topmost_wanted())
        self._dwm_outline()
        self.toast.show_message("Border off  ·  Ctrl+B brings it back" if want else "Border on")

    @staticmethod
    def _edge_shape(edges):
        E, C = Qt.Edge, Qt.CursorShape
        if not edges:
            return None
        if edges in (E.LeftEdge | E.TopEdge, E.RightEdge | E.BottomEdge):
            return C.SizeFDiagCursor
        if edges in (E.RightEdge | E.TopEdge, E.LeftEdge | E.BottomEdge):
            return C.SizeBDiagCursor
        return C.SizeHorCursor if edges & (E.LeftEdge | E.RightEdge) else C.SizeVerCursor

    def _resize_edges(self, global_pos):
        """Which window edges the cursor is on (borderless windows resize from their edges)."""
        if not self.borderless or self.isFullScreen() or self.isMaximized():
            return Qt.Edge(0)
        p, w, h, m = self.mapFromGlobal(global_pos), self.width(), self.height(), 6
        edges = Qt.Edge(0)
        if p.x() <= m:
            edges |= Qt.Edge.LeftEdge
        elif p.x() >= w - m:
            edges |= Qt.Edge.RightEdge
        if p.y() <= m:
            edges |= Qt.Edge.TopEdge
        elif p.y() >= h - m:
            edges |= Qt.Edge.BottomEdge
        return edges

    def set_opacity(self, pct, announce=True):
        """Glass2K-style transparency for this window only (Options sets the starting value for new windows)."""
        self.opacity = max(10, min(100, int(pct)))
        if not (self.cfg["opacity_hover_solid"] and self.underMouse()):
            self.setWindowOpacity(self.opacity / 100)
        if announce:
            self.toast.show_message("Solid" if self.opacity == 100 else f"Transparency {self.opacity}%")

    def enterEvent(self, e):
        super().enterEvent(e)
        if self.cfg["opacity_hover_solid"] and self.opacity < 100:
            self.setWindowOpacity(1.0)

    def leaveEvent(self, e):
        super().leaveEvent(e)
        if self.cfg["opacity_hover_solid"] and self.opacity < 100:
            self.setWindowOpacity(self.opacity / 100)

    # Open URL, failed files, seek preview, clock, subtitle reload -------------------------------------------
    def open_url(self):
        from PySide6.QtWidgets import QInputDialog
        clip = QGuiApplication.clipboard().text().strip() if self.cfg["paste_url"] else ""
        start = clip if "://" in clip else ""
        url, ok = QInputDialog.getText(self, "Open URL", "Address of a video or audio file (http, https, rtsp…):",
                                       text=start)
        url = url.strip()
        if not ok or not url:
            return
        self._remember_position(force=True)
        self.engine.open(url)
        self._set_title(url.rsplit("/", 1)[-1] or url)
        self._set_loaded(True)
        self.show_chrome()

    # Discs: DVD and Blu-ray (drive, ripped folder or .iso) -------------------------------------------------
    @staticmethod
    def disc_kind(source):
        """'dvd', 'bd' or None for a drive letter, a folder holding VIDEO_TS / BDMV (or that folder itself), or an
        .iso. An .iso can be either; a Blu-ray image is usually several GB over a single-layer DVD, so try bd first
        for big ones."""
        p = Path(source)
        if p.is_file() and p.suffix.lower() == ".iso":
            return "bd" if p.stat().st_size > 9_000_000_000 else "dvd"
        for folder in (p, p.parent):
            if (folder / "BDMV").is_dir() or folder.name.upper() == "BDMV":
                return "bd"
            if (folder / "VIDEO_TS").is_dir() or folder.name.upper() == "VIDEO_TS":
                return "dvd"
        return None

    def open_disc(self, source=None):
        """Play a DVD or Blu-ray. Menus aren't available (the mpv engine dropped disc menus): it plays the main
        title, and Disc > Title in the menu switches titles. Encrypted retail Blu-rays won't play."""
        if source is None:
            source = QFileDialog.getExistingDirectory(self, "Choose the disc drive or the ripped disc folder",
                                                      self.settings.value("last_disc", ""))
            if not source:
                return
        kind = self.disc_kind(source)
        if kind is None:
            self.toast.show_message("No DVD or Blu-ray found there (looking for VIDEO_TS or BDMV)")
            return
        p = Path(source)
        device = str(p.parent if p.name.upper() in ("VIDEO_TS", "BDMV") else p)
        self.settings.setValue("last_disc", device)
        self._remember_position(force=True)
        self.custom_list = None
        m = self.engine.mpv
        try:
            m["dvd-device" if kind == "dvd" else "bluray-device"] = device
        except Exception as exc:
            self.toast.show_message(f"This build can't play discs ({exc})")
            return
        self.prompt.hide()
        self.loaded_ok = False
        self.engine.open(f"{kind}://")  # no title number: the longest title, which is the movie
        self.loop = {"a": None, "b": None}
        self._sync_ab()
        label = p.name if p.suffix.lower() == ".iso" else (Path(device).name or device.rstrip(":\\") + ":")
        self._set_title(f"{'DVD' if kind == 'dvd' else 'Blu-ray'}: {label}")
        self._set_loaded(True)
        self.show_chrome()

    def disc_title(self, n):
        """Switch to title n on the disc that's playing."""
        path = self.engine.path or ""
        kind = path.split("://", 1)[0]
        if kind in ("dvd", "bd"):
            self.engine.open(f"{kind}://{n}")

    def _seek_menu(self, pos):
        if not self.engine.path:
            return
        has_loop = self.loop["a"] is not None or self.loop["b"] is not None
        m = dark_menu(self, "A-B")
        m.addAction("Mark A here", lambda: self.run_command("ab_a"))
        m.addAction("Mark B here", lambda: self.run_command("ab_b"))
        if has_loop:
            m.addSeparator()
            m.addAction("Save A-B Clip (fast, exact copy)", lambda: self.save_loop_clip(precise=False))
            m.addAction("Save A-B Clip (frame-accurate, re-encode)", lambda: self.save_loop_clip(precise=True))
            m.addSeparator()
            m.addAction("Clear A-B Loop", lambda: self.run_command("ab_clear"))
        m.exec(pos)

    def save_loop_clip(self, precise=False):
        """Write the A-B section to its own file with FFmpeg. Fast = stream copy (instant, no quality loss, but starts
        on the keyframe at or before A); frame-accurate = re-encode (exact start, takes longer)."""
        from PySide6.QtCore import QProcess
        from ..dupes.fingerprint import find_tool
        src = self.engine.path
        if not src or "://" in src:
            return
        a = self.loop["a"] if self.loop["a"] is not None else 0.0
        b = self.loop["b"] if self.loop["b"] is not None else self.duration
        if b <= a:
            self.toast.show_message("Set A before B first")
            return
        ffmpeg = find_tool("ffmpeg")
        if not ffmpeg:
            self.toast.show_message("FFmpeg wasn't found")
            return
        stamp = lambda t: fmt_time(t).replace(":", ".")
        ext = ".mp4" if precise else Path(src).suffix
        name = f"{Path(src).stem} clip {stamp(a)} - {stamp(b)}{ext}"
        mode, folder = self.cfg["clip_save"], Path(self.cfg["clip_folder"] or ".")
        out = ""
        if mode == "folder" and self.cfg["clip_folder"]:
            try:
                folder.mkdir(parents=True, exist_ok=True)
                target, n = folder / name, 2
                while target.exists():  # never overwrite an earlier clip
                    target = folder / f"{Path(name).stem} ({n}){ext}"
                    n += 1
                out = str(target)
            except OSError:
                out = ""  # folder unavailable (unplugged drive...): fall back to asking
        if not out:
            start = Path(src).parent
            if mode == "last" and self.settings.value("clip_last_dir", ""):
                start = Path(self.settings.value("clip_last_dir"))
            out, _ = QFileDialog.getSaveFileName(self, "Save A-B Clip", str(start / name),
                                                 "Video (*.mp4)" if precise else f"Video (*{ext})")
            if not out:
                return
            self.settings.setValue("clip_last_dir", str(Path(out).parent))
        if precise:
            args = ["-y", "-v", "error", "-ss", f"{a:.3f}", "-i", src, "-t", f"{b - a:.3f}", "-map", "0:v:0", "-map", "0:a?",
                    "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    "-b:a", "192k", "-movflags", "+faststart", out]
        else:
            args = ["-y", "-v", "error", "-ss", f"{a:.3f}", "-i", src, "-t", f"{b - a:.3f}", "-map", "0", "-c", "copy",
                    "-avoid_negative_ts", "make_zero", out]
        proc = QProcess(self)
        self.clip_procs = getattr(self, "clip_procs", []) + [proc]

        def done(code, _status):
            self.clip_procs.remove(proc)
            ok = code == 0 and Path(out).exists()
            self.toast.show_message(f"Clip saved: {Path(out).name}" if ok else "Couldn't save the clip")
            if not ok:
                log("clip failed:", bytes(proc.readAllStandardError()).decode(errors="replace")[:500])
        proc.finished.connect(done)
        proc.start(ffmpeg, args)
        self.toast.show_message("Saving clip…" if not precise else "Saving clip (re-encoding, this can take a moment)…")

    # Share to TVs (DLNA media server) ----------------------------------------------------------------------
    def _share_files(self):
        """What the TV sees: the always-shared folders, plus what's playing now (its playlist or folder)."""
        files = []
        if self.cfg["dlna_always"]:
            for folder in (x.strip() for x in self.cfg["dlna_folders"].split(";")):
                if folder and Path(folder).is_dir():
                    files += sorted((p for p in Path(folder).rglob("*") if p.is_file() and playlist.is_media(p)),
                                    key=lambda p: str(p).lower())
        if getattr(self, "share_now", False) and self.engine.path and "://" not in self.engine.path:
            files = (self.custom_list or playlist.siblings(self.engine.path)) + files
        seen, out = set(), []
        for f in files:
            if str(f).lower() not in seen:
                seen.add(str(f).lower())
                out.append(Path(f))
        return out

    def update_share(self):
        """Start, refresh or stop the media server to match the settings and the Share to TV toggle."""
        from .. import dlna
        want = self.cfg["dlna_always"] or getattr(self, "share_now", False)
        srv = getattr(self, "dlna", None)
        if not want:
            if srv:
                srv.stop()
                self.dlna = None
            return
        if srv and srv.name != self.cfg["dlna_name"]:
            srv.stop()
            srv = None
        if srv is None:
            try:
                srv = self.dlna = dlna.Server(self.cfg["dlna_name"] or "Iron Will")
            except OSError as e:
                self.toast.show_message(f"Couldn't start sharing ({e})")
                return
        # Listing big shared folders can take a moment: do it off the UI thread
        threading.Thread(target=lambda: srv.set_files(self._share_files()), daemon=True).start()

    def toggle_share_now(self):
        self.share_now = not getattr(self, "share_now", False)
        self.update_share()
        self.toast.show_message(f"Sharing to TVs as \"{self.cfg['dlna_name']}\": open it in Roku Media Player"
                                if self.share_now else "Stopped sharing what's playing")

    # Capture: webcams and the desktop, shown live ------------------------------------------------------------
    _camera_cache = None  # filled once by a background scan; menus read it so startup never waits on FFmpeg

    @staticmethod
    def capture_devices():
        """Cached camera names. The first call starts a background scan and returns [] until it finishes."""
        cls = MainWindow
        if cls._camera_cache is None:
            cls._camera_cache = []
            import threading
            def scan():
                cls._camera_cache = cls._scan_capture_devices()
            threading.Thread(target=scan, daemon=True).start()
        return cls._camera_cache

    @staticmethod
    def _scan_capture_devices():
        """Names of the cameras Windows offers (DirectShow), via the bundled FFmpeg's device list."""
        import subprocess
        from ..dupes.fingerprint import find_tool
        ffmpeg = find_tool("ffmpeg")
        if not ffmpeg:
            return []
        try:
            out = subprocess.run([ffmpeg, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
                                 capture_output=True, text=True, timeout=8, creationflags=0x08000000).stderr
        except (OSError, subprocess.TimeoutExpired):
            return []
        return re.findall(r'"([^"]+)" \(video\)', out)

    def open_capture(self, source):
        """source: 'desktop' or a camera name. Plays live; there's no end, so seeking is meaningless."""
        url = "av://gdigrab:desktop" if source == "desktop" else f"av://dshow:video={source}"
        self._remember_position(force=True)
        self.custom_list = None
        self.prompt.hide()
        self.loaded_ok = False
        self.engine.open(url)
        self._set_title("Desktop (live)" if source == "desktop" else f"{source} (live)")
        self._set_loaded(True)
        self.show_chrome()

    def open_library(self):
        from .library import Library
        Library(self).exec()

    def open_network(self):
        from .network import NetworkBrowser
        NetworkBrowser(self).exec()

    def open_network_url(self, url, title):
        """Play a file from a media server: like Open URL, titled with the server's name for it."""
        self._remember_position(force=True)
        self.custom_list = None
        self.prompt.hide()
        self.loaded_ok = False
        self.engine.open(url)
        self.loop = {"a": None, "b": None}
        self._sync_ab()
        self._set_title(title)
        self._set_loaded(True)
        self.show_chrome()

    # Cast to a smart TV / console (DLNA renderer) -----------------------------------------------------------
    def cast_menu(self):
        """Find TVs that can be told to play (Samsung, LG, Sony, Xbox…) off the UI thread, then offer them."""
        if not self.engine.path or "://" in self.engine.path:
            self.toast.show_message("Open a file first, then cast it")
            return
        from .. import cast
        self.toast.show_message("Looking for TVs on your network…")
        found, done = [], threading.Event()

        def look():
            try:
                found.extend(cast.find_renderers())
            finally:
                done.set()
        threading.Thread(target=look, daemon=True).start()

        def show():
            if not done.is_set():
                QTimer.singleShot(200, show)
                return
            if not found:
                self.toast.show_message("No smart TV found (Rokus: use Share to TV instead)")
                return
            m = dark_menu(self)
            m.addSection("Cast to")
            for name, model, ctrl in found:
                m.addAction(f"{name} · {model}", lambda c=ctrl, n=name: self.start_cast(c, n))
            m.exec(QCursor.pos())
        show()

    def start_cast(self, control, name):
        from .. import cast
        if getattr(self, "casting", None):
            self.casting.stop()
        session = cast.Renderer(control, name)
        start_at = self.position
        path = self.engine.path

        def go():  # the TV can take a few seconds to answer: keep the window responsive
            try:
                session.play(path)
                if start_at > 5:
                    time.sleep(3)
                    session.seek(start_at)  # carry on from where the PC was
                QTimer.singleShot(0, lambda: self._cast_started(session, name))
            except OSError as e:
                QTimer.singleShot(0, lambda e=e: self.toast.show_message(str(e)))
        threading.Thread(target=go, daemon=True).start()
        self.toast.show_message(f"Sending to {name}…")

    def _cast_started(self, session, name):
        self.casting = session
        self.engine.mpv.pause = True  # the TV plays it now
        self.toast.show_message(f"Casting to {name}")

    def cast_key(self, key):
        s = getattr(self, "casting", None)
        if not s:
            return
        if key == "pause":
            s.pause()
        elif key == "play":
            s.resume()
        elif key in ("back", "fwd"):
            pos, _dur = s.position()
            if pos is not None:
                s.seek(pos + (-10 if key == "back" else 30))

    def stop_cast(self):
        if getattr(self, "casting", None):
            self.casting.stop()
            self.casting = None
            self.toast.show_message("Stopped casting")

    def convert_current(self, preset):
        """File > Convert: write the playing file in another format with FFmpeg, showing the percentage."""
        from PySide6.QtCore import QProcess
        from .. import convert
        from ..dupes.fingerprint import find_tool
        src = self.engine.path
        if not src or "://" in src:
            return
        ffmpeg = find_tool("ffmpeg")
        if not ffmpeg:
            self.toast.show_message("FFmpeg wasn't found")
            return
        label, ext, _args = convert.PRESETS[preset]
        start = Path(src).with_name(f"{Path(src).stem} (converted){ext}")
        dest, _ = QFileDialog.getSaveFileName(self, f"Convert: {label}", str(start), f"*{ext}")
        if not dest:
            return
        if Path(dest).resolve() == Path(src).resolve():
            self.toast.show_message("Pick a different name: the original file is never overwritten")
            return
        proc = QProcess(self)
        self.convert_procs = getattr(self, "convert_procs", []) + [proc]
        duration, name = self.duration, Path(dest).name

        def progress():
            pct = convert.parse_progress(bytes(proc.readAllStandardOutput()).decode(errors="replace"), duration)
            if pct is not None:
                self.toast.show_message(f"Converting {name}… {pct}%")

        def done(code, _status):
            self.convert_procs.remove(proc)
            ok = code == 0 and Path(dest).exists() and Path(dest).stat().st_size > 0
            self.toast.show_message(f"Converted: {name}" if ok else f"Couldn't convert ({name})")
            if not ok:
                log("convert failed:", bytes(proc.readAllStandardError()).decode(errors="replace")[:500])
        proc.readyReadStandardOutput.connect(progress)
        proc.finished.connect(done)
        proc.start(ffmpeg, convert.ffmpeg_args(src, dest, preset))
        self.toast.show_message(f"Converting to {name}…")

    def _on_load_failed(self, path):
        if (path or "").startswith(("dvd://", "bd://")):
            self.toast.show_message("Couldn't read that disc (damaged, or an encrypted retail Blu-ray)")
            return
        self.toast.show_message(f"Couldn't open {Path(path).name}")
        if self.cfg["next_on_error"] and path and "://" not in path:
            QTimer.singleShot(600, lambda: self.play_neighbor(1))

    def _seek_hover(self, seconds, x):
        if not self.cfg["seek_preview"] or seconds < 0 or not self.engine.path:
            self.preview_timer.stop()
            if getattr(self, "preview", None) is not None:
                self.preview.hide()
            return
        self.preview_want = (seconds, x)
        self.preview_timer.start()

    def _grab_preview(self):
        from PySide6.QtCore import QProcess
        from ..dupes.fingerprint import find_tool
        if self.preview_proc is not None or self.preview_want is None:
            return  # one grab at a time; the newest request runs when this one finishes
        seconds, x = self.preview_want
        self.preview_want = None
        ffmpeg = find_tool("ffmpeg")
        if not ffmpeg:
            return
        width = int(self.cfg["seek_preview_size"])
        out = Path(os.environ.get("TEMP", ".")) / f"ironwill-preview-{os.getpid()}.jpg"
        proc = QProcess(self)
        self.preview_proc = proc

        def done(*_):
            self.preview_proc = None
            pix = QPixmap(str(out))
            if not pix.isNull() and self.bar.seek.hover_x is not None:
                self._show_preview(pix, x)
            if self.preview_want is not None:
                self._grab_preview()
        proc.finished.connect(done)
        proc.start(ffmpeg, ["-v", "error", "-y", "-ss", f"{seconds:.2f}", "-i", self.engine.path, "-frames:v", "1",
                            "-vf", f"scale={width}:-2", "-q:v", "4", str(out)])

    def _show_preview(self, pix, x):
        if getattr(self, "preview", None) is None:
            self.preview = QLabel(self.stage)
            self.preview.setStyleSheet("border: 2px solid rgba(255,255,255,170); border-radius: 4px; background: black;")
            self.preview.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.preview.setPixmap(pix)
        self.preview.adjustSize()
        seek = self.bar.seek
        pos = seek.mapTo(self.stage, QPoint(int(x), 0))
        left = min(max(pos.x() - self.preview.width() // 2, 8), self.stage.width() - self.preview.width() - 8)
        self.preview.move(left, pos.y() - self.preview.height() - 4)
        self.preview.show()
        self.preview.raise_()

    def _update_clock(self):
        want = bool(self.cfg["osd_clock"]) and self.isFullScreen()
        if want and self.clock is None:
            self.clock = QLabel(self.stage)
            self.clock.setStyleSheet("color: rgba(255,255,255,220); background: rgba(20,20,20,150); "
                                     "border-radius: 8px; padding: 4px 12px;")
            self.clock.setFont(ui_font(14, QFont.Weight.DemiBold))
            self.clock.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            self.clock_timer = QTimer(self, interval=5000)
            self.clock_timer.timeout.connect(self._update_clock)
            self.clock_timer.start()
        if self.clock is not None:
            from datetime import datetime
            self.clock.setText(datetime.now().strftime("%I:%M %p").lstrip("0"))
            self.clock.setVisible(want)
            self._layout()

    def _sub_file_changed(self, path):
        if self.cfg["sub_reload"] and self.engine.path:
            QTimer.singleShot(300, lambda: self.engine.mpv.command("sub-reload"))
            if path not in self.sub_watch.files() and Path(path).exists():
                self.sub_watch.addPath(path)  # editors that replace the file drop it from the watch list

    def _external_tracks(self):
        """Subtitle / audio preferences that mpv has no option for: external vs. embedded tracks."""
        e = self.engine
        subs = e.tracks("sub")
        ext_subs = [t for t in subs if t.get("external")]
        selected = next((t for t in subs if t.get("selected")), None)
        if self.cfg["ignore_embedded_subs"] and selected is not None and not selected.get("external"):
            e.select_track("sub", ext_subs[0]["id"] if ext_subs else None, remember=False)
        elif self.cfg["prefer_external_subs"] and selected is not None and not selected.get("external") and ext_subs:
            e.select_track("sub", ext_subs[0]["id"], remember=False)
        ext_audio = [t for t in e.tracks("audio") if t.get("external")]
        if self.cfg["prefer_external_audio"] and ext_audio:
            e.select_track("audio", ext_audio[0]["id"], remember=False)
        if self.sub_watch.files():
            self.sub_watch.removePaths(self.sub_watch.files())
        if self.cfg["sub_reload"]:
            files = [t.get("external-filename") for t in ext_subs if t.get("external-filename")]
            if files:
                self.sub_watch.addPaths(files)

    # Global media keys, taskbar, thumbnails, refresh rate -----------------------------------------------------
    def _register_media_keys(self, on):
        if not self.isVisible():
            QTimer.singleShot(500, lambda: self._register_media_keys(on))
            return
        u32, hwnd = ctypes.windll.user32, ctypes.c_void_p(int(self.winId()))
        for hid in (1, 2, 3, 4):
            u32.UnregisterHotKey(hwnd, hid)
        self.media_keys_on = False
        if on:  # another app may already own them; RegisterHotKey simply fails then
            vks = {1: 0xB3, 2: 0xB0, 3: 0xB1, 4: 0xB2}  # play/pause, next, previous, stop
            self.media_keys_on = all(u32.RegisterHotKey(hwnd, hid, 0x4000, vk) for hid, vk in vks.items())

    def _taskbar_progress(self, frac):
        try:
            tb = taskbar.get()
            hwnd = int(self.winId())
            if frac is None or not self.engine.path:
                tb.set_state(hwnd, 0)
            else:
                tb.set_state(hwnd, 8 if self.paused else 2)  # TBPF_PAUSED (yellow) / TBPF_NORMAL
                tb.set_value(hwnd, int(frac * 1000), 1000)
                if not getattr(self, "thumb_buttons", False):
                    self.thumb_buttons = tb.add_buttons(hwnd)
                tb.set_play_glyph(hwnd, self.paused)
        except Exception as exc:
            log("taskbar:", exc)

    def save_thumbnails(self):
        """MPC-BE's File > Save Thumbnails: a grid of frames spread through the video, as one picture."""
        from PySide6.QtCore import QProcess
        from ..dupes.fingerprint import find_tool
        src, dur = self.engine.path, self.duration
        ffmpeg = find_tool("ffmpeg")
        if not src or "://" in src or dur <= 0 or not ffmpeg:
            return
        cols, rows, width = int(self.cfg["thumb_cols"]), int(self.cfg["thumb_rows"]), int(self.cfg["thumb_width"])
        n = cols * rows
        default = Path(self.cfg["shot_dir"] or Path(src).parent) / f"{Path(src).stem} thumbnails.jpg"
        out, _ = QFileDialog.getSaveFileName(self, "Save Thumbnails", str(default), "JPEG (*.jpg);;PNG (*.png)")
        if not out:
            return
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        cell = max(16, (width // cols) // 2 * 2)
        args = ["-y", "-v", "error"]
        for i in range(n):
            args += ["-ss", f"{dur * (i + 0.5) / n:.2f}", "-i", src]
        parts = [f"[{i}:v]trim=end_frame=1,setpts=PTS-STARTPTS,scale={cell}:-2,setsar=1[t{i}]" for i in range(n)]
        parts.append("".join(f"[t{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0,tile={cols}x{rows}:padding=4:margin=4")
        args += ["-filter_complex", ";".join(parts), "-frames:v", "1", "-q:v", "3", out]
        proc = QProcess(self)
        self.thumb_proc = proc
        proc.finished.connect(lambda code, _s: self.toast.show_message(
            f"Thumbnails saved: {Path(out).name}" if code == 0 and Path(out).exists() else "Couldn't save thumbnails"))
        proc.start(ffmpeg, args)
        self.toast.show_message("Saving thumbnails…")

    def _match_refresh(self):
        if not self.isFullScreen() or not self.engine.path:
            return
        fps = float(self.engine.mpv._get_property("container-fps") or 0)
        name = display.device_for_window(int(self.winId()))
        if fps and display.match(name, fps):
            self.toast.show_message(f"Screen set to {display.current_hz(name)} Hz for {fps:.3g} fps")

    def _sync_tray(self):
        if self.cfg["tray_icon"] and getattr(self, "tray", None) is None:
            from PySide6.QtWidgets import QSystemTrayIcon
            self.tray = QSystemTrayIcon(QApplication.windowIcon(), self)
            self.tray.setToolTip("Iron Will Media Player")
            menu = dark_menu(self, "Tray")
            menu.addAction("Show Iron Will", self._restore_from_tray)
            menu.addAction("Exit", self.close)
            self.tray.setContextMenu(menu)
            self.tray.activated.connect(lambda reason: reason == QSystemTrayIcon.ActivationReason.Trigger
                                        and self._restore_from_tray())
            self.tray.show()
        elif not self.cfg["tray_icon"] and getattr(self, "tray", None) is not None:
            self.tray.hide()
            self.tray.deleteLater()
            self.tray = None

    def _restore_from_tray(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _set_priority(self):
        cls = {"normal": 0x20, "above": 0x8000, "high": 0x80, "below": 0x4000}.get(self.cfg["priority"], 0x20)
        try:
            ctypes.windll.kernel32.SetPriorityClass(ctypes.c_void_p(-1), cls)  # -1 = this process (pointer-sized)
        except Exception:
            pass

    def _set_topmost(self, on):
        if not self.isVisible():
            # Asking for winId() before the first show creates the native window early - with a border, even when
            # the view is Minimal - and the half-converted window then won't go full screen. showEvent applies it.
            return
        set_topmost(int(self.winId()), on)

    def _dwm_outline(self):
        """Windows 11 draws a thin outline around every window, which shows as a white frame around full-screen
        and borderless video. Turn it off there; keep the normal outline in the bordered views."""
        if not self.isVisible():
            return
        DWMWA_CORNER, DWMWA_BORDER_COLOR = 33, 34
        frameless = self.isFullScreen() or self.borderless
        color = ctypes.c_uint(0xFFFFFFFE if frameless else 0xFFFFFFFF)  # DWMWA_COLOR_NONE / DEFAULT
        corner = ctypes.c_uint(1 if frameless else 0)  # square corners there, so the video isn't notched
        self.dwm_results = []
        try:
            hwnd = int(self.winId())
            self.dwm_results.append(ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_BORDER_COLOR, ctypes.byref(color), 4))
            self.dwm_results.append(ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_CORNER, ctypes.byref(corner), 4))
        except Exception:
            pass  # Windows 10 has no outline or rounded corners

    def _fs_keep_on_top(self):
        """Full screen goes on top once (above desktop extras like PC Manager's boost bar) and stays there.
        No timers, no re-raising."""
        if self.isFullScreen() and self.isVisible():
            set_topmost(int(self.winId()), True)

    def _topmost_wanted(self):
        mode = self.cfg["on_top"]
        if self.isFullScreen():
            return True  # full screen always sits above everything (so later re-applies never drop it)
        return mode == "always" or (mode == "playing" and bool(self.engine.path) and not self.paused)

    # MPC-BE-style menu features -------------------------------------------------------------------------
    def set_prefs(self, changes):
        """Change several settings at once from a menu, save them and apply them."""
        self.cfg.values.update(changes)
        self.cfg.save()
        apply_to_mpv(self.engine.mpv, self.cfg.values, only=list(changes))
        self.apply_settings()

    def folder_sort(self, folder):
        """Which order "next file" follows in this folder: File Explorer's current sort for it if it's open (and
        remembered for later), else the last sort seen for it, else the default from Options."""
        mode = self.cfg["folder_order"]
        key = str(folder).lower()
        sorts = dict(self.settings.value("folder_sorts", {}) or {})
        if mode == "explorer":
            spec = playlist.explorer_sort(folder)
            if spec:
                if sorts.get(key) != spec:
                    sorts[key] = spec
                    self.settings.setValue("folder_sorts", sorts)
            else:
                spec = sorts.get(key) or FOLDER_ORDERS[self.cfg["folder_order_default"]]
        else:
            spec = FOLDER_ORDERS.get(mode, playlist.NAME_SORT)
        self.current_sort = spec
        return spec

    def recent_files(self):
        n = int(self.cfg["recent_count"])
        return [p for p in (self.settings.value("recent", []) or []) if Path(p).exists()][:n] if n else []

    def _add_recent(self, path):
        n = int(self.cfg["recent_count"])
        if not n:
            self.settings.setValue("recent", [])
            return
        items = [str(path)] + [p for p in (self.settings.value("recent", []) or []) if p.lower() != str(path).lower()]
        self.settings.setValue("recent", items[:n])

    def clear_recent(self):
        self.settings.setValue("recent", [])

    def open_folder_dialog(self):
        start = self.settings.value("last_dir", "")
        folder = QFileDialog.getExistingDirectory(self, "Play a folder", start)
        if folder:
            files = playlist.siblings(Path(folder) / "_", self.folder_sort(folder))  # in the folder's order
            files = [f for f in files if f.parent == Path(folder)]
            if files:
                self.open_path(files[0])
            else:
                self.toast.show_message("No videos in that folder")

    def add_audio_file(self):
        start = str(Path(self.engine.path).parent) if self.engine.path else ""
        path, _ = QFileDialog.getOpenFileName(self, "Load external audio", start,
                                              "Audio (*.mka *.ac3 *.eac3 *.dts *.aac *.m4a *.mp3 *.flac *.opus *.ogg "
                                              "*.wav *.thd);;All files (*)")
        if path:
            self.engine.mpv.command("audio-add", path, "select")
            self.toast.show_message(f"Audio: {Path(path).name}")

    def nudge_delay(self, prop, delta, label, fmt="{:+.1f} s", lo=None, hi=None):
        m = self.engine.mpv
        v = float(m._get_property(prop) or 0) + delta
        v = max(lo, v) if lo is not None else v
        v = min(hi, v) if hi is not None else v
        m._set_property(prop, round(v, 3))
        if prop == "sub-delay":
            self._save_sub_delay(v)
        if label:
            self.toast.show_message(f"{label} {fmt.format(v)}")

    # Subtitle delay is remembered per file (Will 2026-11-16: a 5-second offset had to be redone every time)
    def _save_sub_delay(self, v):
        if not self.engine.path:
            return
        d = dict(self.settings.value("sub_delays", {}) or {})
        key = self.engine.path.lower()
        if abs(v) < 0.001:
            d.pop(key, None)
        else:
            d[key] = round(float(v), 3)
        self.settings.setValue("sub_delays", d)

    def set_sub_delay(self, v):
        self.engine.mpv._set_property("sub-delay", float(v))
        self._save_sub_delay(v)

    def _restore_sub_delay(self, path):
        v = float((dict(self.settings.value("sub_delays", {}) or {})).get(str(path).lower(), 0) or 0)
        try:
            self.engine.mpv._set_property("sub-delay", v)  # 0 for other files: a delay belongs to one file
        except Exception:
            return
        if v:
            self.toast.show_message(f"Subtitle delay restored {v:+.1f} s")

    def video_frame_mode(self):
        return self.cfg["video_frame"]

    def set_video_frame(self, mode):
        """MPC-BE's Video Frame modes, mapped to mpv's scaling options."""
        prefs = FRAME_PREFS[mode]
        self.applied_frame = mode
        self.set_prefs({**prefs, "video_frame": mode})
        self._apply_video_zoom()

    def _apply_video_zoom(self):
        try:
            self.engine.mpv._set_property("video-zoom", {"half": -1.0, "double": 1.0}.get(self.cfg["video_frame"], 0.0))
        except Exception:
            pass

    def scale_axis(self, axis, delta):
        m = self.engine.mpv
        prop = f"video-scale-{axis}"
        m._set_property(prop, round(max(0.1, float(m._get_property(prop) or 1.0) + delta), 3))

    def rotate(self, degrees):
        m = self.engine.mpv
        m._set_property("video-rotate", (int(m._get_property("video-rotate") or 0) + degrees) % 360)
        self.toast.show_message(f"Rotation {m._get_property('video-rotate')}°")

    def reset_view(self):
        m = self.engine.mpv
        for prop, value in (("video-zoom", 0.0), ("video-pan-x", 0.0), ("video-pan-y", 0.0), ("video-scale-x", 1.0),
                            ("video-scale-y", 1.0), ("video-rotate", 0), ("video-aspect-override", "no")):
            try:
                m._set_property(prop, value)
            except Exception:
                pass
        try:
            m.command("vf", "remove", "hflip")
        except Exception:
            pass
        if self.view360:  # Reset should always get back to a normal picture, 360° view included
            self.view360 = None
            self._apply_360()
        self.toast.show_message("View reset")

    def add_favorite(self):
        if not self.engine.path:
            return
        favs = list(self.cfg.values.get("favorites", []))
        favs.append({"path": self.engine.path, "pos": round(self.position, 1), "name": Path(self.engine.path).stem})
        self.set_prefs({"favorites": favs})
        self.toast.show_message(f"Added to Favorites at {fmt_time(self.position)}")

    # Bookmarks: named spots inside one file ---------------------------------------------------------------
    def bookmarks(self):
        marks = self.cfg.values.get("bookmarks", {})
        return sorted(marks.get(str(self.engine.path or "").lower(), []), key=lambda b: b["pos"])

    def add_bookmark(self):
        if not self.engine.path:
            return
        from PySide6.QtWidgets import QInputDialog
        pos = round(self.position, 1)
        name, ok = QInputDialog.getText(self, "Add bookmark", f"Name for {fmt_time(pos)}:", text=fmt_time(pos))
        if not ok:
            return
        marks = dict(self.cfg.values.get("bookmarks", {}))
        key = str(self.engine.path).lower()
        marks[key] = [b for b in marks.get(key, []) if abs(b["pos"] - pos) > 0.5] + [
            {"pos": pos, "name": name.strip() or fmt_time(pos)}]
        self.set_prefs({"bookmarks": marks})
        self.toast.show_message(f"Bookmarked {fmt_time(pos)}")

    def jump_bookmark(self, pos):
        self.engine.seek(pos)
        self.toast.show_message(f"Bookmark {fmt_time(pos)}")

    def remove_bookmark(self, pos):
        marks = dict(self.cfg.values.get("bookmarks", {}))
        key = str(self.engine.path or "").lower()
        marks[key] = [b for b in marks.get(key, []) if b["pos"] != pos]
        if not marks[key]:
            marks.pop(key)
        self.set_prefs({"bookmarks": marks})

    def remove_favorite(self, index):
        favs = list(self.cfg.values.get("favorites", []))
        if 0 <= index < len(favs):
            favs.pop(index)
            self.set_prefs({"favorites": favs})

    def open_favorite(self, fav):
        if not Path(fav["path"]).exists():
            self.toast.show_message("That file isn't there anymore")
            return
        self.open_path(fav["path"])
        if fav.get("pos") and self.cfg["fav_position"]:
            self.prompt.hide()
            self.pending_resume = None
            self.engine.mpv.pause = False
            QTimer.singleShot(300, lambda: self.engine.seek(fav["pos"]))

    def set_after_once(self, action):
        self.after_once = action
        labels = {"exit": "Exit", "standby": "Stand by", "hibernate": "Hibernate", "shutdown": "Shut down",
                  "logoff": "Log off", "lock": "Lock the PC", "nothing": "Do nothing"}
        self.toast.show_message(f"When this video ends: {labels[action]}")

    def _run_after_once(self):
        """One-time action at the end of this video (After Playback > Once). Power actions get a 30 s grace."""
        action, self.after_once = self.after_once, "nothing"
        if action == "exit":
            self.close()
        elif action == "lock":
            ctypes.windll.user32.LockWorkStation()
        elif action in ("standby", "hibernate", "shutdown", "logoff"):
            box = QMessageBox(QMessageBox.Icon.Warning, "Iron Will Media Player",
                              f"The video ended. {action.capitalize()} in 30 seconds…",
                              QMessageBox.StandardButton.Cancel, self)
            box.button(QMessageBox.StandardButton.Cancel).setText("Cancel")
            timer = QTimer(box, singleShot=True, interval=30000)
            timer.timeout.connect(box.accept)
            timer.start()
            if box.exec() == QMessageBox.StandardButton.Cancel and timer.isActive():
                self.toast.show_message("Cancelled")
                return
            if action == "shutdown":
                os.system("shutdown /s /t 0")
            elif action == "logoff":
                ctypes.windll.user32.ExitWindowsEx(0, 0)
            else:  # stand by / hibernate
                ctypes.windll.powrprof.SetSuspendState(action == "hibernate", False, False)

    def toggle_stats(self):
        if not self.engine.path:
            return
        self.engine.mpv.command("script-binding", "stats/display-stats-toggle")
        self.stats_on = not self.stats_on

    def apply_view_preset(self, name):
        presets = {
            # The fading seek bar and controls are part of every view; presets only change the frame.
            "minimal": {"borderless": True, "show_menubar": False},
            "compact": {"borderless": False, "show_menubar": False},
            "normal": {"borderless": False, "show_menubar": True},
        }
        self.set_prefs(presets[name])
        self.toast.show_message(f"View: {name.capitalize()}")

    def show_properties(self):
        if self.engine.path:
            from .properties import PropertiesDialog
            self.hide_timer.stop()
            PropertiesDialog(self).exec()

    def open_duplicates(self):
        from ..dupes.finder import FinderWindow
        if getattr(self, "finder", None) is None:
            self.finder = FinderWindow(self)
            self.finder.finished.connect(lambda _r: setattr(self, "finder", None))
        self.finder.show()
        self.finder.raise_()
        self.finder.activateWindow()

    def show_about(self):
        from .. import __version__
        QMessageBox.about(self, "Iron Will Media Player",
                          f"<b>Iron Will Media Player</b> {__version__}<br>I will play anything.<br><br>"
                          f"Built on mpv {str(self.engine.mpv._get_property('mpv-version') or '').replace('mpv ', '')}"
                          " and Qt.")

    def _build_menubar(self):
        """MPC-BE's File / View / Play / Navigate / Favorites / Help bar. Hidden unless View > Hide Menu is off;
        each menu is rebuilt when it opens so checkmarks are always current."""
        from . import menus
        bar = self.menuBar()
        bar.setStyleSheet("QMenuBar { background: #1b1b1b; color: #e8e8e8; font-family: 'Segoe UI'; font-size: 13px;"
                          " padding: 2px 4px; } QMenuBar::item { padding: 4px 10px; border-radius: 4px; }"
                          " QMenuBar::item:selected { background: rgba(255,255,255,26); }")
        for title, _items in menus.menubar_menus(self):
            menu = dark_menu(bar, title)

            def refill(menu=menu, title=title):
                menu.clear()
                items = dict(menus.menubar_menus(self))[title]
                menus.fill_qt(menu, items, dark_menu)

            menu.aboutToShow.connect(refill)
            refill()
            bar.addMenu(menu)
        bar.setVisible(False)

    # Opening files -------------------------------------------------------------------------------------------
    def open_dialog(self):
        start = str(Path(self.engine.path).parent) if self.engine.path else self.settings.value("last_dir", "")
        path, _ = QFileDialog.getOpenFileName(self, "Open media", start, FILE_FILTER)
        if path:
            self.open_path(path)

    def open_path(self, path, browsing=False):
        """browsing=True: reached with next / previous or at the end of a file, so it starts from the beginning
        without the Continue / Start over card (that card is only for files you open yourself)."""
        path = Path(path)
        if playlist.is_playlist(path):
            return self.open_playlist(path)
        if path.suffix.lower() == ".iso" or (path.is_dir() and self.disc_kind(path)):
            return self.open_disc(path)
        if self.custom_list and str(path).lower() not in {str(f).lower() for f in self.custom_list}:
            self.custom_list = None  # a file from outside the playlist: back to the folder
        if path.suffix.lower() in SUB_EXTS and self.engine.path:
            self.engine.mpv.command("sub-add", str(path), "select")
            self.toast.show_message(f"Subtitles: {path.name}")
            return
        self.settings.setValue("last_dir", str(path.parent))
        self.folder_sort(path.parent)  # read Explorer's sort for this folder now, while it's likely open
        self._add_recent(path)
        self._remember_position(force=True)  # the file we're leaving
        if getattr(self, "pc_audio", None):
            self._pause_external()            # don't leave Spotify (etc.) playing under the file you just opened
        self._leave_pc_audio(reapply=False)   # opening a file ends PC-audio mode (QA M3)
        self._stop_visualizer()
        self.video.set_engine(self.engine)  # real video needs its render context before loadfile
        if not self.cfg["keep_speed"] and self.engine.path:
            self.engine.set_speed(1.0)
        self.prompt.hide()
        self.loaded_ok = False
        saved = self.resume.get(path, self.cfg["resume_days"])
        mode = self.cfg["resume"]
        mode = {True: "ask", False: "never"}.get(mode, mode)  # settings saved before the ask option existed
        if browsing:
            saved = None
        if saved and mode == "ask":
            self.engine.open(path, paused=True)  # first frame behind the card
            self.pending_resume = saved
            self.prompt.ask(saved, self.resume.data[self.resume._key(path)].get("dur", 0))
        elif saved and mode == "always":
            self.engine.open(path, start=saved)
            self.toast.show_message(f"Continuing from {fmt_time(saved)}")
        else:
            self.engine.open(path)
        self._update_awake()  # opening while already playing doesn't fire a pause change
        self.loop = {"a": None, "b": None}  # A-B markers belong to one file...
        self._sync_ab()
        self._restore_loop(path)  # ...and come back when that file is opened again
        self._restore_sub_delay(path)
        self._set_title(path.stem)
        self._set_loaded(True)
        self.show_chrome()
        if getattr(self, "share_now", False):
            self.update_share()  # the TV follows to the new folder / playlist
        if self.cfg["start_fullscreen"] and not self.isFullScreen() and self.mini_geometry is None:
            self.toggle_fullscreen()

    def play_pause(self):
        if getattr(self, "pc_audio", None):  # PC-audio mode: Space plays / pauses whatever the PC is playing
            self._media_key(0xB3)
            return
        if self.prompt.isVisible():  # Space / play while the card is up means "Continue"
            self._resume_choice(True)
        else:
            self.engine.toggle_pause()

    def _resume_choice(self, cont):
        self.prompt.hide()
        if cont and self.pending_resume:
            self.engine.seek(self.pending_resume)
        self.pending_resume = None
        self.engine.mpv.pause = False

    def _remember_position(self, force=False):
        if self.engine.path and self.loaded_ok and not self.prompt.isVisible():
            self.resume.update(self.engine.path, self.position, self.duration, force=force)

    def _set_title(self, text):
        self.bar.title.setText(text)
        self.setWindowTitle(f"{text} - Iron Will Media Player")

    def _on_media_title(self, title):
        if self.cfg["title_mode"] == "media" and title and self.engine.path:
            self._set_title(title)

    def _neighbor(self, step, spec):
        """The next / previous file in the folder. With After Playback set to 'Play next in the folder (looped)'
        the folder wraps around: after the last file comes the first, before the first comes the last."""
        path = self.engine.path
        if not path or "://" in path:
            return None
        if self.custom_list:
            names = [str(f).lower() for f in self.custom_list]
            if str(Path(path)).lower() in names:
                j = names.index(str(Path(path)).lower()) + step
                if self.cfg["after_playback"] == "next_loop":
                    j %= len(names)
                return self.custom_list[j] if 0 <= j < len(names) else None
        nxt = playlist.neighbor(path, step, spec)
        if nxt is None and self.cfg["after_playback"] == "next_loop":
            files = playlist.siblings(path, spec)
            if len(files) > 1:
                nxt = files[0] if step > 0 else files[-1]
        return nxt

    def play_neighbor(self, step):
        if getattr(self, "pc_audio", None):  # PgUp / PgDn: previous / next track in the playing app
            self._media_key(0xB0 if step > 0 else 0xB1)
            return
        if not self.engine.path:
            return
        nxt = self._neighbor(step, self.folder_sort(Path(self.engine.path).parent))
        if nxt:
            self.open_path(nxt, browsing=True)
        else:
            where = "playlist" if self.custom_list else "folder"
            self.toast.show_message(f"End of {where}" if step > 0 else f"First in {where}")

    # Playlists (.m3u / .m3u8) -----------------------------------------------------------------------------
    def open_playlist(self, path):
        try:
            files = playlist.read_m3u(path)
        except OSError:
            files = []
        if not files:
            self.toast.show_message("That playlist has no files that can be found")
            return
        self.custom_list = files
        self._add_recent(Path(path))
        self.open_path(files[0])
        self.toast.show_message(f"Playlist: {Path(path).stem} ({len(files)} files)")

    def save_playlist(self):
        """Save the playlist that's playing, or else this folder in its current order, as a .m3u8."""
        files = self.custom_list or (playlist.siblings(self.engine.path, self.folder_sort(Path(self.engine.path).parent))
                                     if self.engine.path and "://" not in self.engine.path else [])
        if not files:
            return
        start = str(Path(self.engine.path).parent / "Playlist.m3u8")
        path, _ = QFileDialog.getSaveFileName(self, "Save playlist", start, "Playlist (*.m3u8)")
        if path:
            playlist.write_m3u(path, files)
            self.toast.show_message(f"Saved {len(files)} files to {Path(path).name}")

    def add_to_playlist(self):
        """Add the file that's playing to the end of a playlist (a new one if the name doesn't exist yet)."""
        if not self.engine.path or "://" in self.engine.path:
            return
        start = self.settings.value("last_playlist", str(Path(self.engine.path).parent / "Playlist.m3u8"))
        path, _ = QFileDialog.getSaveFileName(self, "Add to playlist", start, "Playlist (*.m3u8 *.m3u)",
                                              options=QFileDialog.Option.DontConfirmOverwrite)
        if not path:
            return
        files = playlist.read_m3u(path) if Path(path).exists() else []
        current = Path(self.engine.path)
        if str(current).lower() not in {str(f).lower() for f in files}:
            files.append(current)
        playlist.write_m3u(path, files)
        self.settings.setValue("last_playlist", path)
        self.toast.show_message(f"Added to {Path(path).name} ({len(files)} files)")

    def _set_loaded(self, loaded):
        self.welcome.setVisible(not loaded)
        self.bar.setVisible(loaded)
        self._update_neighbors()

    def _update_neighbors(self):
        show = self.chrome_visible and self.cfg["show_chevrons"]
        if getattr(self, "pc_audio", None):  # PC-audio mode: the edge arrows skip tracks in the playing app
            self.prev_btn.setToolTip("Previous track (the app playing on this PC)")
            self.next_btn.setToolTip("Next track (the app playing on this PC)")
            self.prev_btn.setVisible(show)
            self.next_btn.setVisible(show)
            return
        self.prev_btn.setToolTip("Previous in folder (PgUp)")
        self.next_btn.setToolTip("Next in folder (PgDn)")
        spec = self.current_sort or playlist.NAME_SORT  # cached: checking Explorer on every mouse move is too slow
        self.prev_btn.setVisible(bool(self._neighbor(-1, spec)) and show)
        self.next_btn.setVisible(bool(self._neighbor(1, spec)) and show)

    # Engine callbacks ----------------------------------------------------------------------------------------
    def _on_position(self, pos):
        self.position = pos
        self.bar.seek.set_position(pos)
        self._show_times()
        self._remember_position()
        if self.cfg["taskbar"] and self.duration > 0 and int(pos) != getattr(self, "taskbar_sec", -1):
            self.taskbar_sec = int(pos)
            self._taskbar_progress(pos / self.duration)

    def _on_duration(self, d):
        self.duration = d
        self.bar.seek.set_duration(d)
        self._show_times()

    def _show_times(self):
        ms = bool(self.cfg["show_ms"])
        self.bar.elapsed.setText(fmt_time(self.position, ms))
        if self.cfg["time_right"] == "total":
            self.bar.remaining.setText(fmt_time(self.duration, ms))
        else:
            self.bar.remaining.setText("-" + fmt_time(self.duration - self.position, ms))

    @staticmethod
    def _keep_awake(on):
        """While a video plays, stop Windows from starting the screensaver or sleeping. mpv only does this for
        windows it creates itself; Iron Will draws mpv into its own window, so it has to ask Windows directly."""
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED, ES_DISPLAY_REQUIRED = 0x80000000, 0x00000001, 0x00000002
        flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED if on else 0)
        ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(flags))

    def _update_awake(self):
        """Options > Player > Window > Keep the PC awake: by default whenever Iron Will is on screen (not minimized),
        playing or paused; or only while a video plays; or never."""
        mode = self.cfg["keep_awake"]
        on_screen = self.isVisible() and not self.isMinimized()
        playing = bool(self.engine.path) and not self.paused
        self._keep_awake(on_screen and (mode == "visible" or (mode == "playing" and playing)))

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() == QEvent.Type.WindowStateChange:  # minimized / restored
            self._update_awake()
            if self.isMinimized():
                if self.cfg["pause_minimized"] and self.engine.path and not self.paused:
                    self.engine.mpv.pause = True
                    self.paused_by_minimize = True
                if self.cfg["tray_icon"] and self.tray is not None:
                    QTimer.singleShot(0, self.hide)
            elif getattr(self, "paused_by_minimize", False):
                self.paused_by_minimize = False
                self.engine.mpv.pause = False
        elif e.type() == QEvent.Type.ActivationChange and not self.isActiveWindow():
            if self.cfg["exit_fs_focus"] and self.isFullScreen():
                self.exit_fullscreen()

    def event(self, e):
        # Qt replaces the native window when the OpenGL video surface first appears (and on some view changes).
        # The new window starts without the on-top flag, dark title bar and outline settings, so re-apply them.
        if e.type() == QEvent.Type.WinIdChange and self.isVisible():
            QTimer.singleShot(0, self._reapply_native)
        return super().event(e)

    def _reapply_native(self):
        if not self.isVisible():
            return
        try:
            val = ctypes.c_int(1)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(int(self.winId()), 20, ctypes.byref(val), 4)
        except Exception:
            pass
        self._dwm_outline()
        if self.mini_geometry is None:
            self._set_topmost(self._topmost_wanted())
        else:
            self._set_topmost(True)  # mini view always floats

    def _on_pause(self, paused):
        self.paused = paused
        self._update_awake()
        self.bar.play.set_glyph(Glyph.PLAY if paused else Glyph.PAUSE)
        self.bar.play.setToolTip("Play (Space)" if paused else "Pause (Space)")
        # Pausing shows the controls, then they fade like they do while playing (mouse movement brings them back).
        self.show_chrome()
        if self.cfg["on_top"] == "playing" and self.mini_geometry is None:
            self._set_topmost(self._topmost_wanted())

    def _on_volume(self, v):
        muted = bool(self.engine.mpv.mute)
        self.bar.volume.set_glyph(volume_glyph(v, muted))
        self.flyout.set_volume(v, muted)
        self.settings.setValue("volume", v)
        self.settings.setValue("mute", muted)

    # 360° video: show a window into the sphere; drag to look around, wheel to zoom ----------------------------
    def toggle_360(self, on=None):
        on = (self.view360 is None) if on is None else on
        self.view360 = {"yaw": 0.0, "pitch": 0.0, "fov": 100.0} if on else None
        self._apply_360()
        self.toast.show_message("360° view: drag to look around, scroll to zoom" if on else "360° view off")

    def _detect_360(self):
        """Turn the 360° view on only for files named as 360° video ("360", "vr360", "equirect" in the name).

        A 2:1 shape is NOT enough: plenty of shows and films are 2.00:1 widescreen (e.g. 3840x1920), and treating
        them as 360° showed a cropped, zoomed-in picture that Zoom Out and Reset couldn't undo. Resolution tags
        ("360p"), longer numbers ("1360") and "Xbox 360" don't count. Real 360° files with other names can still
        use Zoom > 360° View."""
        name = Path(self.engine.path or "").stem.lower()
        is360 = ("vr360" in name or "equirect" in name
                 or (re.search(r"(?<!\d)360(?![\dpi])", name) is not None and not re.search(r"xbox[\s._-]*360", name)))
        if is360 and not self.view360:
            self.toggle_360(True)
        elif not is360 and self.view360:
            self.view360 = None
            self._apply_360()

    def _apply_360(self):
        m = self.engine.mpv
        try:
            m.command("vf", "remove", "@v360")
        except Exception:
            pass
        v = self.view360
        if not v:
            return
        w, h = 1920, 1080
        vfov = v["fov"] * h / w
        try:
            m.command("vf", "add", f"@v360:v360=input=e:output=flat:h_fov={v['fov']:.1f}:v_fov={vfov:.1f}"
                                   f":yaw={v['yaw']:.1f}:pitch={v['pitch']:.1f}:w={w}:h={h}:interp=linear")
        except Exception as exc:
            log("360:", exc)

    def _drag_360(self, pos):
        if self.drag360_from is None:
            self.drag360_from = pos
            self.longpress_timer.stop()
            return
        d = pos - self.drag360_from
        if d.manhattanLength() < 3:
            return
        self.drag360_from = pos
        self.press_pos = pos  # keep tracking, but a drag isn't a click: cleared on release below
        self.drag360_moved = True
        scale = self.view360["fov"] / max(1, self.video.width())
        self.view360["yaw"] = (self.view360["yaw"] - d.x() * scale + 180) % 360 - 180
        self.view360["pitch"] = max(-90, min(90, self.view360["pitch"] + d.y() * scale))
        if not self.drag360_timer.isActive():
            self.drag360_timer.start()  # at most ~30 updates a second

    def cycle_visualizer(self, step):
        """One click on the visualizer button: the next style (skipping Off), applied right away."""
        from ..settings import VISUALIZERS
        keys = [k for k in VISUALIZERS if k != "off"]
        cur = self.cfg["visualizer"]
        i = keys.index(cur) if cur in keys else -1
        self.set_visualizer(keys[(i + step) % len(keys)])

    def set_visualizer(self, key):
        from ..settings import VISUALIZERS
        self.cfg.values["visualizer"] = key
        self.cfg.save()
        self.bar.vis.setText(f"◉  {VISUALIZERS.get(key, ('',))[0]}")  # the name updates instantly
        # Fast clicking: only the style you land on gets built (each build takes the picture a moment)
        self._vis_token = getattr(self, "_vis_token", 0) + 1
        tok = self._vis_token
        QTimer.singleShot(300, lambda: tok == self._vis_token and self._apply_visualizer())

    def _vis_menu(self):
        from ..settings import VISUALIZERS
        m = dark_menu(self)
        for key, (label, _g) in VISUALIZERS.items():
            a = m.addAction(label)
            a.setCheckable(True)
            a.setChecked(self.cfg["visualizer"] == key)
            a.triggered.connect(lambda _c=False, k=key: self.set_visualizer(k))
        self._popup(m, self.bar.vis)

    def _sync_transport(self):
        """Skip buttons show the chosen seconds; shuffle / repeat show their state (red = on)."""
        c, b = self.cfg, self.bar
        b.back.set_skip(c["skip_back"], back=True)
        b.fwd.set_skip(c["skip_fwd"], back=False)
        b.back.setToolTip(f"Back {c['skip_back']} seconds")
        b.fwd.setToolTip(f"Forward {c['skip_fwd']} seconds")
        b.play.set_glyph(Glyph.PLAY if self.paused else Glyph.PAUSE)
        b.shuffle.active = c["folder_order"] == "shuffle"
        b.shuffle.setToolTip("Shuffle: on (click to turn off)" if b.shuffle.active else "Shuffle: off (click to turn on)")
        b.shuffle.update()
        if c["loop_file"] == "inf":
            b.repeat.set_glyph(""); b.repeat.active = True; tip = "Repeat: this file (click to turn off)"
        elif c["after_playback"] == "next_loop":
            b.repeat.set_glyph(""); b.repeat.active = True; tip = "Repeat: whole folder (click for this file only)"
        else:
            b.repeat.set_glyph(""); b.repeat.active = False; tip = "Repeat: off (click to repeat the folder)"
        b.repeat.setToolTip(tip)
        b.repeat.update()

    def toggle_shuffle(self):
        """Shuffle = the folder plays in random order; turning it off goes back to the order used before."""
        if self.cfg["folder_order"] == "shuffle":
            self.set_prefs({"folder_order": self.settings.value("order_before_shuffle", "explorer")})
            self.toast.show_message("Shuffle off")
        else:
            self.settings.setValue("order_before_shuffle", self.cfg["folder_order"])
            self.set_prefs({"folder_order": "shuffle"})
            self.toast.show_message("Shuffle on")
        self._update_neighbors()

    def cycle_repeat(self):
        """Off -> repeat the whole folder -> repeat this file -> off, like a music app's repeat button."""
        c = self.cfg
        if c["loop_file"] == "inf":
            self.set_prefs({"loop_file": "no", "after_playback": "next"})
            self.toast.show_message("Repeat off")
        elif c["after_playback"] == "next_loop":
            self.set_prefs({"loop_file": "inf"})
            self.toast.show_message("Repeat this file")
        else:
            self.set_prefs({"after_playback": "next_loop", "loop_file": "no"})
            self.toast.show_message("Repeat the whole folder")

    def _pc_session(self, action=None):
        """Windows' "now playing" session (Spotify, a browser tab...). With an action, run it; returns the
        session's shuffle/repeat support and state, or None when nothing is playing or winrt isn't there."""
        try:
            import asyncio
            from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as M

            async def go():
                s = (await M.request_async()).get_current_session()
                if s is None:
                    return None
                if action:
                    if await action(s) is False:      # the app refused the change (QA R4)
                        return None
                i = s.get_playback_info()
                c = i.controls
                return {"can_shuffle": bool(c.is_shuffle_enabled), "can_repeat": bool(c.is_repeat_enabled),
                        "shuffle": bool(i.is_shuffle_active), "repeat": int(i.auto_repeat_mode or 0),
                        "playing": int(i.playback_status or 0) == 4}  # 4 = Playing
            async def bounded():
                return await asyncio.wait_for(go(), 2.0)  # a slow/hung media session never stalls us long
            return asyncio.run(bounded())
        except Exception as exc:
            log("media session:", exc)
            return None

    def _pc_sync_modes(self, info=None):
        """PC-audio mode: shuffle / repeat only appear when the playing app lets Windows control them
        (Spotify's web player doesn't; some apps do)."""
        if not getattr(self, "pc_audio", None):
            return
        if info is None:
            # Ask Windows off the GUI thread (QA M5): a slow media session must not freeze the window. The answer
            # comes back through a signal; a reply that arrives after PC-audio mode ended is ignored.
            if getattr(self, "_pc_sync_busy", None) == getattr(self, "_pc_gen", 0):
                return
            self._pc_sync_busy = getattr(self, "_pc_gen", 0)     # busy for THIS visit only
            self._media_job(lambda: self._pc_session(), tag="sync")
            return
        b = self.bar
        b.shuffle.setVisible(bool(info and info["can_shuffle"]))
        b.repeat.setVisible(bool(info and info["can_repeat"]))
        b.play.set_glyph(Glyph.PAUSE if info and info.get("playing") else Glyph.PLAY)
        if info:
            b.shuffle.active = info["shuffle"]; b.shuffle.update()
            b.repeat.set_glyph("" if info["repeat"] == 1 else "")
            b.repeat.active = info["repeat"] != 0; b.repeat.update()

    def _media_job(self, fn, tag=""):
        """Run a Windows media-session call on the one media worker thread (QA R2 M5): jobs run in order (FIFO),
        each bounded by _pc_session's 2 s timeout, and the answer comes back on the GUI thread tagged with the
        PC-audio 'generation', so a reply that belongs to an earlier visit to PC-audio mode is thrown away."""
        import queue
        if not hasattr(self, "_media_q"):
            self._media_q = queue.Queue()
            self._pc_relay = _PcRelay(self)
            self._pc_relay.done.connect(self._pc_sync_result)
            relay, q = self._pc_relay, self._media_q

            def worker():
                while True:
                    gen, tag, job = q.get()
                    if gen != getattr(self, "_pc_gen", 0):      # queued before PC-audio mode was left: drop it
                        relay.done.emit((gen, tag, None))
                        continue
                    try:
                        out = job()
                    except Exception as exc:
                        log("media job:", exc)
                        out = None
                    relay.done.emit((gen, tag, out))
            threading.Thread(target=worker, daemon=True).start()
        self._media_q.put((getattr(self, "_pc_gen", 0), tag, fn))

    def _pc_sync_result(self, payload):
        gen, tag, info = payload
        if gen != getattr(self, "_pc_gen", 0) or not getattr(self, "pc_audio", None):
            return                                   # stale reply: must not touch the current visit's state
        if tag == "sync":
            self._pc_sync_busy = None
        if tag == "mode" and info is None:
            self.toast.show_message("The playing app didn't accept that (or couldn't be reached)")
        if tag in ("sync", "mode"):
            self._pc_sync_modes(info or {})          # nothing playing / unsupported: hide shuffle & repeat

    def _pc_mode_click(self, which):
        """Shuffle / repeat in PC-audio mode. Reading the state and changing it both happen on the media worker,
        so the window never waits on Windows (QA R2 M5)."""
        def job():
            info = self._pc_session()
            if not info:
                return None
            if which == "shuffle":
                act = lambda s: s.try_change_shuffle_active_async(not info["shuffle"])
            else:  # off -> repeat all (2) -> repeat one (1) -> off
                nxt = {0: 2, 2: 1, 1: 0}.get(info["repeat"], 0)
                from winrt.windows.media import MediaPlaybackAutoRepeatMode as Mode
                act = lambda s: s.try_change_auto_repeat_mode_async(Mode(nxt))
            return self._pc_session(act)
        self._media_job(job, tag="mode")

    def _pc_or(self, vk, normal):
        """Keyboard shortcuts: in PC-audio mode the arrows skip tracks in the playing app, otherwise they seek."""
        if getattr(self, "pc_audio", None):
            self._media_key(vk)
        else:
            normal()

    def _media_key(self, vk):
        """Control whatever the PC is playing (Spotify, a browser tab...): B3 play/pause, B1 previous, B0 next.
        Talks to Windows' "now playing" session directly (key presses aimed at our own window never reached
        the app for next/previous); falls back to a media key press if that isn't available."""
        import threading

        def run():
            try:
                import asyncio
                from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as M

                async def go():
                    s = (await M.request_async()).get_current_session()
                    if s is None:
                        return False
                    call = {0xB3: s.try_toggle_play_pause_async, 0xB1: s.try_skip_previous_async,
                            0xB0: s.try_skip_next_async}[vk]
                    return await call()

                async def bounded():
                    return await asyncio.wait_for(go(), 2.0)   # a stalled app can't block the media worker
                if asyncio.run(bounded()):
                    return
                log("media session: the app refused the action; sending a media key instead")
            except Exception as exc:
                log("media session:", exc)
            u = ctypes.windll.user32
            u.keybd_event(vk, 0, 1, 0)        # KEYEVENTF_EXTENDEDKEY
            u.keybd_event(vk, 0, 1 | 2, 0)    # + KEYEVENTF_KEYUP
        self._media_job(run, tag="key")              # same FIFO worker as every other media-session call
        if vk == 0xB3:  # show the new play / pause state once the app has reacted
            QTimer.singleShot(500, self._pc_sync_modes)
            QTimer.singleShot(1500, self._pc_sync_modes)

    def _pause_external(self):
        """Pause (never toggle) whatever the PC is playing. Runs on its own short-lived thread, bounded to 2 s,
        because leaving PC-audio mode makes the media worker drop older jobs."""
        def run():
            try:
                import asyncio
                from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as M

                async def go():
                    s = (await M.request_async()).get_current_session()
                    if s is not None:
                        await s.try_pause_async()
                asyncio.run(asyncio.wait_for(go(), 2.0))
            except Exception as exc:
                log("pause external:", exc)
        threading.Thread(target=run, daemon=True).start()

    def _leave_pc_audio(self, reapply=True):
        """The one way out of PC-audio mode (QA M3): stop the stream and timers, drop a pending click, put the
        normal controls and the start page back."""
        if not getattr(self, "pc_audio", None):
            return
        try:
            self.pc_audio.stop()
        except Exception as exc:
            log("pc audio stop:", exc)
        self.pc_audio = None
        self._pc_gen = getattr(self, "_pc_gen", 0) + 1      # replies still in flight now count as stale
        if hasattr(self, "pc_click_timer"):
            self.pc_click_timer.stop()
        if hasattr(self, "pc_modes_timer"):
            self.pc_modes_timer.stop()
        self._pc_sync_busy = False
        self._stop_visualizer()
        self.bar.vis.setVisible(False)
        self.bar.set_visualize_only(False)
        self._sync_transport()
        self.bar.setVisible(bool(self.engine.path))
        if not self.engine.path and hasattr(self, "welcome"):
            self.welcome.show()
        self._update_neighbors()
        self.video.set_engine(self.engine)
        if reapply:
            QTimer.singleShot(0, self._apply_visualizer)

    def toggle_pc_audio(self):
        """Visualize what the PC is playing (Spotify etc.). Turning it on pauses the player's own file."""
        if getattr(self, "pc_audio", None):
            self._leave_pc_audio()
            return
        from ..pc_audio import PcAudioStream
        try:
            self.pc_audio = PcAudioStream().start()
            self._pc_gen = getattr(self, "_pc_gen", 0) + 1
        except Exception as exc:
            log("pc audio:", exc); self.pc_audio = None
            return
        try: self.engine.mpv.pause = True
        except Exception: pass
        if self.cfg["visualizer"] == "off":
            self.cfg.values["visualizer"] = "spectrum"; self.cfg.save()
        if hasattr(self, "welcome"): self.welcome.hide()
        self.bar.setVisible(True)  # no file is open, but the visualizer button lives on the bar
        self.bar.set_visualize_only(True)
        if not hasattr(self, "pc_modes_timer"):
            self.pc_modes_timer = QTimer(self, interval=3000)
            self.pc_modes_timer.timeout.connect(self._pc_sync_modes)
        self.pc_modes_timer.start()
        self._pc_sync_modes()
        self._apply_visualizer()
        self._update_neighbors()

    def _apply_visualizer(self):
        """Music files with no picture get the chosen visualizer; anything with real video (or cover art) doesn't."""
        self._dive_start = time.monotonic()  # Mandelbrot dive restarts itself before it bottoms out
        if not hasattr(self, "dive_timer"):
            self.dive_timer = QTimer(self, interval=2000)
            self.dive_timer.timeout.connect(self._check_dive)
            self.dive_timer.start()
        from ..settings import VISUALIZERS
        if getattr(self, "pc_audio", None):      # PC-audio mode: the stream is the music, nothing to sync to
            label, graph = VISUALIZERS.get(self.cfg["visualizer"], VISUALIZERS["spectrum"])
            if not graph:                             # "Off" makes no sense here: show the spectrum (QA M2)
                label, graph = VISUALIZERS["spectrum"]
            self.bar.vis.setVisible(True); self.bar.vis.setText(f"◉  {label}")
            if self.visualizer is None:
                self.visualizer = VisualizerPlayer()
            self.video.set_engine(self.visualizer)
            self.vis_sync.stop()
            try:
                self.visualizer.stop()
                self.visualizer.show(self.pc_audio.url, f"[aid1]asplit[ao][a];{graph};[v]format=yuv420p[vo]",
                                     0, False, 1.0, self.pc_audio.mpv_options())
            except Exception as exc:
                log("pc audio visualizer:", exc)
            return
        m = self.engine.mpv
        try:
            tracks = m._get_property("track-list") or []
        except Exception:
            return
        picture = any(t.get("type") == "video" for t in tracks)
        audio = any(t.get("type") == "audio" for t in tracks)
        label, graph = VISUALIZERS.get(self.cfg["visualizer"], VISUALIZERS["off"])
        self.bar.vis.setVisible(audio and not picture)
        self.bar.vis.setText(f"◉  {label}")
        music = audio and not any(t.get("type") == "video" and not t.get("albumart") for t in tracks)
        self.bar.shuffle.setVisible(music)  # shuffle / repeat are for music only, not videos
        self.bar.repeat.setVisible(music)
        want = f"[aid1]asplit[ao][a];{graph};[v]format=yuv420p[vo]" if graph and audio and not picture else ""
        try:
            # The audio mpv must never own the visualizer graph: rebuilding it can
            # block the [ao] branch while a CPU-heavy picture filter initializes.
            if m._get_property("lavfi-complex"):
                m["lavfi-complex"] = ""
            if not want:
                self._stop_visualizer()
                if picture:
                    self.video.set_engine(self.engine)
                return
            if self.visualizer is None:
                self.visualizer = VisualizerPlayer()
            self.video.set_engine(self.visualizer)
            self.visualizer.show(self.engine.source, want,
                                 float(m._get_property("time-pos") or 0),
                                 bool(m.pause), float(m.speed or 1))
            self.vis_sync.start()
        except Exception as exc:
            log("visualizer:", exc)

    def _check_dive(self):
        """Mandelbrot dive: settings chains 20 cross-dissolving dives (~9 min). After the last one, reload the
        chain. Timer only: grabbing frames to look for flatness made the dive hitch."""
        if self.cfg["visualizer"] != "mandeldive" or not self.visualizer or not self.visualizer.path:
            return
        from ..settings import DIVE_COUNT, DIVE_STEP
        if time.monotonic() - getattr(self, "_dive_start", 0) > DIVE_COUNT * DIVE_STEP:
            self.visualizer.stop()
            self._apply_visualizer()

    def _stop_visualizer(self):
        self.vis_sync.stop()
        if self.visualizer:
            self.visualizer.stop()
            self.video.update()

    def _sync_visualizer(self):
        if not self.visualizer or not self.visualizer.path:
            return
        try:
            self.visualizer.check_errors()
            main, vis = self.engine.mpv, self.visualizer.mpv
            paused = bool(main.pause)
            if bool(vis.pause) != paused:
                vis.pause = paused
            speed = float(main.speed or 1)
            if abs(float(vis.speed or 1) - speed) > 0.001:
                vis.speed = speed
            pos, vpos = main._get_property("time-pos"), vis._get_property("time-pos")
            now = time.monotonic()
            if pos is not None and vpos is not None and abs(float(pos) - float(vpos)) > 0.75 \
                    and now - self._last_vis_seek > 1.0:
                vis.seek(float(pos), "absolute+exact")
                self._last_vis_seek = now
        except Exception as exc:
            log("visualizer sync:", exc)

    def _on_loaded(self, path):
        self.loaded_ok = path == self.engine.path
        self._update_neighbors()
        if not self.loaded_ok:
            return
        self._enforce_languages()
        self._external_tracks()
        self._restore_tracks()
        self._force_foreign_subs()
        self._auto_find_foreign_subs()
        self._apply_video_zoom()
        self._apply_visualizer()
        self._detect_360()
        try:
            chapters = [c.get("time", 0) for c in (self.engine.mpv._get_property("chapter-list") or [])]
        except Exception:
            chapters = []
        self.bar.seek.set_chapters(chapters if self.cfg["chapter_marks"] else [])
        if self.cfg["auto_fit"] != "off" and not (self.isFullScreen() or self.isMaximized() or self.mini_geometry):
            QTimer.singleShot(150, lambda: self.fit_to_video(self.cfg["auto_fit"]))
        if self.cfg["osd_filename"]:
            self.toast.show_message(Path(path).name)

    def _subs_off_files(self):
        return set(self.settings.value("subs_turned_off", []) or [])

    def _save_tracks(self, kind, track_id):
        if kind == "sub" and self.engine.path:
            # Subtitles turned off by hand stay off for this file, even the foreign-dialogue ones: some videos
            # have those burned into the picture, and a downloaded copy on top shows every line twice.
            off, key = self._subs_off_files(), self.engine.path.lower()
            off = off | {key} if track_id is None else off - {key}
            self.settings.setValue("subs_turned_off", list(off)[-2000:])
        if not (self.cfg["remember_tracks"] and self.engine.path and kind in ("audio", "sub")):
            return
        saved = dict(self.settings.value("tracks", {}) or {})
        entry = dict(saved.get(self.engine.path.lower(), {}))
        entry[kind] = track_id if track_id is not None else "no"
        saved[self.engine.path.lower()] = entry
        if len(saved) > 500:
            saved = dict(list(saved.items())[-500:])
        self.settings.setValue("tracks", saved)

    def _restore_tracks(self):
        if not self.cfg["remember_tracks"]:
            return
        entry = (self.settings.value("tracks", {}) or {}).get(self.engine.path.lower())
        for kind, track_id in (entry or {}).items():
            ids = {t["id"] for t in self.engine.tracks(kind)}
            if track_id == "no" and kind == "sub":
                self.engine.select_track(kind, None, remember=False)
            elif track_id in ids:
                self.engine.select_track(kind, track_id, remember=False)

    def _wanted_subs(self):
        """Which subtitles to fetch or make: "forced" (only the lines in another language), "full", or both."""
        return {"foreign": ("forced",), "full": ("full",), "both": ("forced", "full")}.get(self.cfg["subs_fetch"],
                                                                                          ("forced",))

    def _sub_lang(self):
        return (LANGUAGES.get(self.cfg["sub_lang"], ("en", ""))[0].split(",")[0] or "en")[:2]

    @staticmethod
    def _is_forced(t):
        name = " ".join(str(t.get(k) or "") for k in ("title", "external-filename")).lower()
        return bool(t.get("forced")) or "forced" in name

    def _missing_subs(self):
        """The wanted kinds this file doesn't have yet (a full track counts in any language-matching form)."""
        want = self._sub_lang()
        have = set()
        for t in self.engine.tracks("sub"):
            lang = str(t.get("lang") or "").lower()
            if self._is_forced(t):
                have.add("forced")
            elif not lang or lang.startswith(want):
                have.add("full")
        return tuple(k for k in self._wanted_subs() if k not in have)

    def _force_foreign_subs(self):
        """With subtitles off: show the full subtitles if the user asked for them (Options > Subtitles), otherwise a
        "forced" track (only the lines spoken in another language). A track the user turned on is left alone."""
        try:
            current = self.engine.mpv.sid
        except Exception:
            current = None
        if current not in (None, False, "no") or self.engine.path.lower() in self._subs_off_files():
            return
        want = self._sub_lang()
        tracks = [t for t in self.engine.tracks("sub")
                  if not str(t.get("lang") or "") or str(t.get("lang")).lower().startswith(want)]
        if "full" in self._wanted_subs() or self._audio_is_foreign((self.cfg["audio_lang"] or want)[:2]):
            pick = next((t for t in tracks if not self._is_forced(t)), None)
        else:
            pick = None
        if pick is None and self.cfg["force_foreign_subs"]:
            pick = next((t for t in tracks if self._is_forced(t)), None)
        if pick is not None:
            self.engine.select_track("sub", pick["id"], remember=False)

    def _audio_is_foreign(self, want):
        """True when the playing audio is tagged as another language (e.g. a Japanese-only anime), so full
        subtitles come on by themselves. Untagged audio counts as your language. (Will 2026-11-16)"""
        try:
            audio = next((t for t in self.engine.tracks("audio") if t.get("selected")), None)
        except Exception:
            return False
        lang = str((audio or {}).get("lang") or "").lower()
        return bool(lang) and lang not in ("und", "mul", "zxx") and not lang.startswith(want[:2])

    def _ask_quality(self, video, kinds):
        """Let the user pick how accurate (and how slow) the offline scan is. Returns a QUALITY key or None."""
        what = "full subtitles" if "full" in kinds else "subtitles for the dialogue that isn't in your language"
        box = QMessageBox(QMessageBox.Icon.Question, "Iron Will Media Player",
                          f"Iron Will will listen to this video and write {what}. It runs in the background, so you "
                          "can watch now and the subtitles appear when it's done (or wait and watch with them "
                          "from the start).\n\nHow accurate should it be?", parent=self)
        picks = {}
        for key, label in (("good", "Good"), ("better", "Better"), ("best", "Best (most accurate)")):
            size = "" if foreign_subs.model_installed(key) else f", {foreign_subs.QUALITY[key][1]} download first"
            picks[box.addButton(f"{label}: about {foreign_subs.scan_minutes(video, key, kinds)} min{size}",
                                QMessageBox.ButtonRole.AcceptRole)] = key
        box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        for button, key in picks.items():
            if key == self.cfg["scan_quality"]:
                box.setDefaultButton(button)
        box.exec()
        key = picks.get(box.clickedButton())
        if key and key != self.cfg["scan_quality"]:
            self.set_prefs({"scan_quality": key})  # remembered for automatic scans
        return key

    def find_foreign_subs(self, online=True, quiet=False, kinds=None, quality=None):
        """Get subtitles in the background, then show them. Online asks OpenSubtitles (the only way for made-up
        languages like Dothraki); offline listens to the audio with Whisper. kinds: see _wanted_subs."""
        video, lang = self.engine.path, self._sub_lang()
        kinds = kinds or self._wanted_subs()
        if not video or getattr(self, "_subs_job", None):
            return
        if not online and not foreign_subs.whisper_available():
            self.toast.show_message("The offline translator isn't installed")
            return
        if not online and quality is None:
            quality = self._ask_quality(video, kinds)
            if quality is None or video != self.engine.path or getattr(self, "_subs_job", None):
                return
        self._subs_bridge = getattr(self, "_subs_bridge", None) or _SubsBridge(self._foreign_subs_done)
        bridge, c = self._subs_bridge, self.cfg
        self._subs_job = video
        self._subs_manual = not quiet  # only a search the user started may switch the visible track
        names = {"forced": "foreign-dialogue subtitles", "full": "subtitles"}

        def work():
            try:
                paths, notes, left, errors = [], [], None, []
                if online:
                    for kind in kinds:
                        try:
                            path, left = foreign_subs.find_online(video, lang, c["opensubs_key"], c["opensubs_user"],
                                                                  c["opensubs_pass"], full=kind == "full",
                                                                  fallback=not quiet and "full" not in kinds)
                            paths.append(str(path))
                            notes.append(names[kind])
                        except foreign_subs.SubsError as e:
                            if str(e).startswith("Couldn't reach"):
                                raise
                            errors.append(e)
                    if not paths:
                        raise errors[0] if errors else foreign_subs.SubsError("Nothing found online")
                    note = "Downloaded " + " and ".join(notes) + " from OpenSubtitles"
                    if left is not None:
                        note += f" ({left} downloads left today)"
                else:
                    made = foreign_subs.scan_audio(video, lang, lambda f, m: bridge.done.emit(video, None, m, True),
                                                   kinds=kinds, quality=quality)
                    paths = [str(p) for p, _ in made.values()]
                    note = ", ".join(f"{n} {'foreign' if k == 'forced' else 'subtitle'} lines"
                                     for k, (_, n) in made.items())
                    note = "Made " + note
                bridge.done.emit(video, paths, note, False)
            except Exception as e:
                if online and quiet and str(e).startswith("Couldn't reach"):
                    bridge.done.emit(video, None, "!offline", False)
                    return
                if online and quiet:
                    bridge.done.emit(video, None, "!none", False)  # searched, nothing there: don't ask every time
                    return
                # "?" at the start: a manual online search found nothing, so offer the offline scan instead
                ask = online and not quiet and foreign_subs.whisper_available()                     and not isinstance(e, foreign_subs.BurnedIn)
                bridge.done.emit(video, None, ("?" if ask else "") + ("" if quiet else str(e)), False)

        if not online:
            what = "subtitles" if "full" in kinds else "foreign dialogue"
            self.toast.show_message(f"Making {what} from the audio in the background "
                                    f"(about {foreign_subs.scan_minutes(video, quality, kinds)} min)…")
        threading.Thread(target=work, daemon=True).start()

    def _foreign_subs_done(self, video, paths, note, partial):
        if partial:
            return  # progress from the offline scan: the message would cover the movie every few seconds
        self._subs_job = None
        if note == "!offline":  # the automatic lookup couldn't reach the internet
            self._offline_offer(video)
            return
        if note == "!none":
            none = set(self.settings.value("foreign_subs_none", []) or [])
            self.settings.setValue("foreign_subs_none", list(none | {video.lower()})[-2000:])
            return
        if note.startswith("?"):
            if video == self.engine.path and QMessageBox.question(
                    self, "Iron Will Media Player",
                    f"{note[1:]}.\n\nListen to the audio and make the subtitles offline instead?\n"
                    "(Real languages only. Takes about 10-25 minutes in the background.)") \
                    == QMessageBox.StandardButton.Yes:
                self.find_foreign_subs(online=False)
            return
        if note:
            self.toast.show_message(note)
        if paths and video == self.engine.path:
            for path in paths:
                self.engine.mpv.command("sub-add", path, "auto")
            self._force_foreign_subs()
            for path in paths:  # new full subtitles replace the ones bundled with the video (Will 2026-11-16)
                if ".forced." not in path and getattr(self, "_subs_manual", False):
                    tracks = self.engine.mpv.track_list or []
                    sid = next((t["id"] for t in tracks if t.get("type") == "sub"
                                and (t.get("external-filename") or "").lower() == path.lower()), None)
                    if sid is not None:
                        self.engine.mpv.sid = sid

    def _auto_find_foreign_subs(self):
        if "://" in (self.engine.path or ""):
            return  # dvd://, bd://, network streams: not a file, so no OpenSubtitles hash and no Whisper scan
        try:  # music and voice files (no picture) never need subtitles: no searching, no "can't look up" popups
            if not any(t.get("type") == "video" and not t.get("albumart") for t in self.engine.mpv._get_property("track-list") or []):
                return
        except Exception:
            pass
        if not (self.cfg["force_foreign_subs"] or "full" in self._wanted_subs()):
            return
        if self.engine.path.lower() in self._subs_off_files():
            return
        missing = self._missing_subs()
        if not missing:
            return
        if not self.cfg["find_foreign_subs"]:
            self._offline_offer(self.engine.path)  # not allowed online: the same as being offline
            return
        # Searched before and found nothing: don't search every time the file opens. (A movie whose download
        # succeeded isn't listed, so if its subtitle file goes missing it's simply looked up again.)
        if self.engine.path.lower() in set(self.settings.value("foreign_subs_none", []) or []):
            return
        self.find_foreign_subs(online=True, quiet=True, kinds=missing)

    def _offline_offer(self, video):
        """Can't look subtitles up online. Scan with Whisper if the user chose that; otherwise tell them once that
        the offline scan exists, so nobody misses it."""
        if not foreign_subs.whisper_available() or video != self.engine.path:
            return
        if self.cfg["offline_scan"]:
            tried = set(self.settings.value("offline_scan_tried", []) or [])
            if video.lower() not in tried:  # each file is scanned once; the menu item can always run it again
                self.settings.setValue("offline_scan_tried", list(tried | {video.lower()})[-2000:])
                self.find_foreign_subs(online=False, quality=self.cfg["scan_quality"])  # chosen already: no asking
            return
        if self.settings.value("offline_tip_dismissed", False) in (True, "true"):
            return
        box = QMessageBox(QMessageBox.Icon.Information, "Iron Will Media Player",
                          "Iron Will can't look up subtitles online right now.\n\nIt can listen to the movie and make the subtitles "
                          "itself instead (real languages only; it runs in the background while you watch).", parent=self)
        scan = box.addButton("Scan this movie", QMessageBox.ButtonRole.AcceptRole)
        always = box.addButton("Always do this when offline", QMessageBox.ButtonRole.AcceptRole)
        no = box.addButton("No thanks", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is no:
            self.settings.setValue("offline_tip_dismissed", True)  # only "No thanks" silences it for good
        if box.clickedButton() is always:
            self.set_prefs({"offline_scan": True})
        if box.clickedButton() in (scan, always) and video == self.engine.path:
            self.find_foreign_subs(online=False)

    def _enforce_languages(self):
        """mpv already prefers the chosen language by track tag (alang/slang). This is the backup for files whose
        tracks aren't tagged properly but say "English" (or "Japanese", ...) in the track title."""
        for kind, key in (("audio", "audio_lang"), ("sub", "sub_lang")):
            codes, pattern = LANGUAGES.get(self.cfg[key], ("", ""))
            tracks = self.engine.tracks(kind)
            if not codes or len(tracks) < 2:
                continue
            selected = next((t for t in tracks if t.get("selected")), None)
            if kind == "sub" and selected is None:
                continue  # subtitles are off: leave them off

            def matches(t):
                lang = (t.get("lang") or "").lower()
                return lang in codes.split(",") or bool(re.search(pattern, (t.get("title") or "").lower()))

            if selected is not None and matches(selected):
                continue
            want = next((t for t in tracks if matches(t)), None)
            if want:
                self.engine.select_track(kind, want["id"], remember=False)
                log("language preference: switched", kind, "to track", want["id"])

    def _loop_dragged(self, a, b):
        self.loop = {"a": a if a >= 0 else None, "b": b if b >= 0 else None}
        self._sync_ab()
        self._save_loop()
        parts = [f"{k.upper()} {fmt_time(v)}" for k, v in self.loop.items() if v is not None]
        self.toast.show_message("   ·   ".join(parts))

    # Minimize / maximize / close for borderless and full screen: revealed by the top-right corner -----------
    def _update_caption(self, global_pos):
        if not (self.isFullScreen() or self.borderless):
            if self.caption.isVisible():
                self.caption_anim.stop()
                self.caption.hide()
            return
        p = self.stage.mapFromGlobal(global_pos)
        in_corner = p.x() >= self.stage.width() - 280 and 0 <= p.y() <= 90
        if in_corner:
            self.caption_timer.stop()
            self._fade_caption(True)
        elif self.caption.isVisible() and not self.caption_timer.isActive():
            self.caption_timer.start()

    def _fade_caption(self, show):
        if show:
            self.caption.set_mode(self.isFullScreen(), self.isMaximized())
            if not self.caption.isVisible():
                self.caption.show()
                self.caption.raise_()
        target = 1.0 if show else 0.0
        if self.caption_anim.endValue() == target and self.caption_anim.state() == QVariantAnimation.State.Running:
            return
        if abs(self.caption_fx.opacity() - target) < 0.01 and (show or not self.caption.isVisible()):
            return
        self.caption_anim.stop()
        self.caption_anim.setStartValue(self.caption_fx.opacity())
        self.caption_anim.setEndValue(target)
        self.caption_anim.start()

    def _update_orb(self, global_pos):
        p = self.stage.mapFromGlobal(global_pos)
        inside = 0 <= p.x() <= self.stage.width() and 0 <= p.y() <= self.stage.height()
        self._drop_orb(inside and p.y() <= self.stage.height() / 4)  # the start screen too

    def _drop_orb(self, show):
        target = 1.0 if show else 0.0
        if self.orb_anim.endValue() == target and self.orb_anim.state() == QVariantAnimation.State.Running:
            return
        if abs(self.orb_shown - target) < 0.01:
            return
        self.orb_anim.stop()
        self.orb_anim.setStartValue(self.orb_shown)
        self.orb_anim.setEndValue(target)
        self.orb_anim.start()

    def _place_orb(self, v):
        self.orb_shown = float(v)
        size = self.close_orb.height()
        y = int(-size + self.orb_shown * (size + 16))  # slides from above the window to 16 px below its top
        self.close_orb.move((self.stage.width() - self.close_orb.width()) // 2, y)
        self.close_orb.setVisible(self.orb_shown > 0.01)
        self.close_orb.raise_()

    def _caption_restore(self):
        if self.isFullScreen():
            self.exit_fullscreen()
        elif self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()
        self.caption.set_mode(self.isFullScreen(), self.isMaximized())

    def _clear_loop_from_timeline(self):
        self.loop = {"a": None, "b": None}
        self._sync_ab()
        self._save_loop()
        self.toast.show_message("A-B loop cleared")

    # A-B loops are remembered per file, so reopening a file brings its loop back ------------------------------
    def _save_loop(self):
        if not self.engine.path:
            return
        loops = dict(self.settings.value("ab_loops", {}) or {})
        key = self.engine.path.lower()
        if self.loop["a"] is None and self.loop["b"] is None:
            loops.pop(key, None)
        else:
            loops[key] = [-1.0 if self.loop["a"] is None else self.loop["a"],
                          -1.0 if self.loop["b"] is None else self.loop["b"]]
        self.settings.setValue("ab_loops", loops)

    def _restore_loop(self, path):
        saved = (dict(self.settings.value("ab_loops", {}) or {})).get(str(path).lower())
        if not saved:
            return
        a, b = (float(x) for x in saved)
        self.loop = {"a": a if a >= 0 else None, "b": b if b >= 0 else None}
        self._sync_ab()
        parts = [f"{k.upper()} {fmt_time(v)}" for k, v in self.loop.items() if v is not None]
        self.toast.show_message("A-B loop restored:  " + "   ·   ".join(parts))

    def _sync_ab(self):
        """Translate the A-B markers into mpv settings.

        Both set: loop A→B.  Only B: crossing B jumps to the very start (this mpv build only loops when both
        points exist, so the start is passed as A).  Only A: mpv isn't told; _on_end handles it (back to A with
        repeat on, otherwise on to the next file with the marker dropped)."""
        a, b = self.loop["a"], self.loop["b"]
        m = self.engine.mpv
        repeat = self.cfg["loop_file"] == "inf"
        a_only = a is not None and b is None
        try:
            m["ab-loop-a"] = (a if a is not None else 0.0) if b is not None else "no"
            m["ab-loop-b"] = b if b is not None else "no"
            # With only A + repeat, the end must reach _on_end; plain loop-file would restart at 0:00 instead.
            m["loop-file"] = "no" if a_only and repeat else self.cfg["loop_file"]
        except Exception as exc:
            log("A-B sync failed:", exc)
        self.bar.seek.set_loop_marker("a", a)
        self.bar.seek.set_loop_marker("b", b)

    def _on_end(self):
        if self.engine.path:
            self.resume.forget(self.engine.path)  # finished: next time it starts fresh
        if self.loop["a"] is not None and self.loop["b"] is None and self.cfg["loop_file"] == "inf":
            self.engine.seek(self.loop["a"])  # only A + repeat: back to A, keep playing
            self.engine.mpv.pause = False
            return
        if self.loop["a"] is not None or self.loop["b"] is not None:
            self.loop = {"a": None, "b": None}  # an A marker without repeat ends with the file
            self._sync_ab()
        if self.cfg["loop_file"] == "inf":
            return
        self._stop_visualizer()
        if self.after_once != "nothing":  # After Playback > Once: exit, shut down, lock...
            QTimer.singleShot(200, self._run_after_once)
            return
        every = self.cfg["after_playback"]
        nxt = None
        if self.engine.path and every in ("next", "next_loop"):
            spec = self.folder_sort(Path(self.engine.path).parent)
            nxt = playlist.neighbor(self.engine.path, 1, spec)
            if nxt is None and every == "next_loop":  # after the last episode, start the folder over
                files = playlist.siblings(self.engine.path, spec)
                nxt = files[0] if files else None
        if nxt:
            QTimer.singleShot(400, lambda: self.open_path(nxt, browsing=True))
        elif every == "exit":
            QTimer.singleShot(400, self.close)
        elif every == "rewind":
            self.engine.seek(0)
            self.engine.mpv.pause = True
            self.show_chrome(stay=True)
        elif every == "close_minimize":
            QTimer.singleShot(400, lambda: (self.stop(), self.showMinimized()))
        elif every == "close":
            QTimer.singleShot(400, self.stop)
        else:
            if self.cfg["exit_fs_at_end"]:
                self.exit_fullscreen()
            self.show_chrome(stay=True)

    # Volume / speed / frame --------------------------------------------------------------------------------
    def nudge_volume(self, delta):
        if getattr(self, "pc_audio", None):
            from ..settings import PAID
            if not PAID:  # app-volume control is a paid 2.0 feature
                return
            # PC-audio mode: turn the volume of the app that's making the sound (Spotify, a browser tab...) in
            # Windows' per-app mixer. The Windows master volume didn't change what PC-audio mode hears.
            try:
                import os
                from pycaw.pycaw import AudioUtilities
                level = None
                for sess in AudioUtilities.GetAllSessions():
                    proc = sess.Process
                    if proc is None or proc.pid == os.getpid() or sess.State != 1:  # 1 = playing right now
                        continue
                    vol = sess.SimpleAudioVolume
                    level = min(1.0, max(0.0, vol.GetMasterVolume() + delta / 100))
                    vol.SetMasterVolume(level, None)
                if level is not None:
                    self.toast.show_message(f"Music volume {int(round(level * 100))}")
                else:
                    self.toast.show_message("No app is playing sound")
            except Exception as exc:
                log("app volume:", exc)
            return
        self.engine.set_volume(self.engine.volume + delta)
        self.toast.show_message(f"Volume {int(round(self.engine.volume))}")

    def set_speed(self, s):
        s = round(min(4.0, max(0.1, s)), 2)
        self.engine.set_speed(s)
        self.toast.show_message(f"Speed {s * 100:.0f}%")

    def step_speed(self, direction):
        """Increase / Decrease Rate: whole steps of the chosen percentage (5% by default: 100, 105, 110...)."""
        step = int(self.cfg["speed_step"])
        cur = round(float(self.engine.mpv.speed or 1.0) * 100)
        # Snap onto the step grid: 103% goes up to 105% or down to 100%.
        nxt = (cur // step + 1) * step if direction > 0 else (-(-cur // step) - 1) * step
        self.set_speed(nxt / 100)

    def _speed_menu(self, anchor):
        from . import menus
        m = dark_menu(self)
        menus.fill_qt(m, menus.sections(self)["speed"], dark_menu)
        self._popup(m, anchor)

    def go_to_time(self):
        """Go To… (Ctrl+G): jump to an exact time, typed as 1:23:45, 23:45 or seconds."""
        from PySide6.QtWidgets import QInputDialog
        text, ok = QInputDialog.getText(self, "Go To", "Time (h:mm:ss, m:ss or seconds):", text=fmt_time(self.position))
        if not ok or not text.strip():
            return
        try:
            secs = 0.0
            for part in text.strip().split(":"):
                secs = secs * 60 + float(part)
        except ValueError:
            self.toast.show_message("That isn't a time")
            return
        self.engine.seek(min(max(0.0, secs), max(0.0, self.duration - 0.5)))

    def save_frame(self):
        if self.engine.path:
            folder = self.engine.screenshot(self.cfg["shot_dir"], self.cfg["shot_subs"])
            self.toast.show_message(f"Frame saved to {folder.name}")

    def _show_flyout(self):
        b = self.bar.volume
        pos = b.mapToGlobal(QPoint(0, -self.flyout.height() - 8))
        self.flyout.set_volume(self.engine.volume, bool(self.engine.mpv.mute))
        self.flyout.move(pos)
        self.flyout.show()

    # Menus ---------------------------------------------------------------------------------------------------
    def _welcome_more(self, anchor):
        """The start screen's "..." menu: Settings opens the full right-click menu, Options the Options window."""
        from . import menus
        m = dark_menu(self)
        settings = dark_menu(m, "Settings")
        menus.fill_qt(settings, menus.build(self), dark_menu)
        m.addMenu(settings)
        m.addAction("Options…", self.open_options)
        m.exec(anchor.mapToGlobal(QPoint(0, anchor.height() + 4)))

    def _popup(self, menu, anchor):
        self.hide_timer.stop()
        size = menu.sizeHint()
        pt = anchor.mapToGlobal(QPoint(anchor.width() - size.width(), -size.height() - 6))
        if anchor.mapTo(self, QPoint(0, 0)).x() < self.width() / 2:  # left-side buttons open to the right
            pt = anchor.mapToGlobal(QPoint(0, -size.height() - 6))
        menu.exec(pt)
        self.hide_timer.start()

    def _track_items(self, menu, kind, allow_off):
        tracks = self.engine.tracks(kind)
        selected = next((t["id"] for t in tracks if t.get("selected")), None)
        if allow_off:
            a = menu.addAction("Off")
            a.setCheckable(True)
            a.setChecked(selected is None)
            a.triggered.connect(lambda: self.engine.select_track(kind, None))
        for t in tracks:
            bits = [t.get("title") or "", (t.get("lang") or "").upper(), t.get("codec") or ""]
            label = " · ".join(b for b in bits if b) or f"Track {t['id']}"
            a = menu.addAction(label)
            a.setCheckable(True)
            a.setChecked(t["id"] == selected)
            a.triggered.connect(lambda _c=False, i=t["id"]: self.engine.select_track(kind, i))
        if not tracks:
            menu.addAction("None in this file").setEnabled(False)

    def _tracks_menu(self):
        m = dark_menu(self)
        m.addSection("Subtitles")
        self._track_items(m, "sub", True)
        m.addAction("Add subtitle file…", self._add_subs)
        m.addSeparator()
        audio = dark_menu(m, "Audio track")
        self._track_items(audio, "audio", False)
        m.addMenu(audio)
        return m

    def _add_subs(self):
        start = str(Path(self.engine.path).parent) if self.engine.path else ""
        path, _ = QFileDialog.getOpenFileName(self, "Add subtitles", start,
                                              "Subtitles (" + " ".join("*" + e for e in SUB_EXTS) + ")")
        if path:
            self.open_path(path)

    def _more_menu(self):
        m = dark_menu(self)
        m.addAction(self.act_open)
        loaded = bool(self.engine.path)
        speed = dark_menu(m, "Playback speed")
        cur = float(self.engine.mpv.speed or 1.0)
        for s in SPEEDS:
            a = speed.addAction("Normal" if s == 1.0 else f"{s:g}x")
            a.setCheckable(True)
            a.setChecked(abs(s - cur) < 1e-6)
            a.triggered.connect(lambda _c=False, s=s: self.set_speed(s))
        aspect = dark_menu(m, "Aspect ratio")
        cur_a = str(self.engine.mpv["video-aspect-override"])
        for label, val in ASPECTS:
            a = aspect.addAction(label)
            a.setCheckable(True)
            a.setChecked(cur_a == val or (val == "no" and cur_a in ("no", "-1", "")))
            a.triggered.connect(lambda _c=False, v=val, l=label: (self.engine.set_aspect(v),
                                                                    self.toast.show_message(f"Aspect {l}")))
        for sub in (speed, aspect):
            sub.setEnabled(loaded)
            m.addMenu(sub)
        self.act_shot.setEnabled(loaded)
        m.addAction(self.act_shot)
        m.addSeparator()
        m.addAction(self.act_options)
        return m

    # Chrome visibility -----------------------------------------------------------------------------------
    def show_chrome(self, stay=False):
        self.video.unsetCursor()
        if self.isFullScreen() and not self.cfg["fs_controls"] and not stay and not self.paused and self.engine.path:
            self.hide_timer.start()  # full screen without controls: just show the pointer for a moment
            return
        if not self.chrome_visible:
            self.chrome_visible = True
            self.bar.setVisible(bool(self.engine.path or getattr(self, "pc_audio", None)))
            self._update_neighbors()
            self._animate(1.0)
        self.hide_timer.stop()
        if not stay:
            self.hide_timer.start()

    def hide_chrome(self):
        log("hide_chrome path=%s paused=%s flyout=%s" % (bool(self.engine.path), self.paused, self.flyout.isVisible()))
        if not (self.engine.path or getattr(self, "pc_audio", None)) or self.flyout.isVisible() or self.prompt.isVisible():
            return  # nothing playing: keep the controls up (PC-audio mode counts as playing, so they fade there too)
        if QApplication.activePopupWidget():  # a menu is open (subtitles, speed…): hiding would close it mid-choice
            self.hide_timer.start()
            return
        for w in (self.bar, self.caption):
            if w.isVisible() and w.rect().contains(w.mapFromGlobal(self.cursor().pos())):
                self.hide_timer.start()
                return
        self.chrome_visible = False
        self._animate(0.0)
        # Keep the orb down while the pointer still rests in its zone: tucking it away under a still cursor made
        # it bounce up and down forever (the orb sliding past the pointer counts as a "move" at 150-175% scaling).
        p = self.stage.mapFromGlobal(self.cursor().pos())
        if not (0 <= p.x() <= self.stage.width() and 0 <= p.y() <= self.stage.height() / 4):
            self._drop_orb(False)
        if self.isFullScreen() or self.cfg["hide_cursor_window"]:
            self.video.setCursor(Qt.CursorShape.BlankCursor)

    def _animate(self, target):
        self.fade.stop()
        current = next(iter(self.effects.values())).opacity()
        self.fade.setStartValue(current)
        self.fade.setEndValue(target)
        self.fade.start()

    def _held_arrow(self, w):
        return (w in (self.prev_btn, self.next_btn) and w.isVisible()
                and w.rect().contains(w.mapFromGlobal(QCursor.pos())))

    def _fade_done(self):
        if not self.chrome_visible:
            for w in self.chrome:
                if self._held_arrow(w):
                    self._watch_arrow(w)
                else:
                    w.hide()

    def _watch_arrow(self, w):
        """Fade a held arrow away once the pointer leaves it (unless the controls came back meanwhile)."""
        if self.chrome_visible:
            return
        if self._held_arrow(w):
            QTimer.singleShot(250, lambda: self._watch_arrow(w))
        else:
            self.effects[w].setOpacity(0.0)
            w.hide()

    # Window modes ------------------------------------------------------------------------------------------
    def toggle_fullscreen(self):
        if self.in_fullscreen:
            self.exit_fullscreen()
        else:
            if self.mini_geometry:
                self.toggle_mini()
            self.was_maximized = self.isMaximized()
            self.in_fullscreen = True
            self.menuBar().setVisible(False)  # full screen is just the video
            target = self._fullscreen_screen()
            if target is not None and target is not self.screen():
                if self.was_maximized:
                    self.showNormal()
                self.windowHandle().setScreen(target)
                self.move(target.geometry().topLeft())
            self.showFullScreen()
            self._fs_keep_on_top()
            self.bar.full.set_glyph(Glyph.WINDOW)
            self._update_clock()
            if self.cfg["fs_refresh"]:
                QTimer.singleShot(200, self._match_refresh)
            self._dwm_outline()

    def _fullscreen_screen(self):
        mode = self.cfg["fs_monitor"]
        screens = QGuiApplication.screens()
        if mode == "primary":
            return QGuiApplication.primaryScreen()
        if mode.isdigit() and int(mode) <= len(screens):
            return screens[int(mode) - 1]
        return None

    def exit_fullscreen(self):
        if self.in_fullscreen:
            self.in_fullscreen = False
            self.showMaximized() if self.was_maximized else self.showNormal()
            self._set_topmost(self._topmost_wanted())
            self.menuBar().setVisible(bool(self.cfg["show_menubar"]))
            self.bar.full.set_glyph(Glyph.FULL)
            self._dwm_outline()
            self.caption.hide()
            self._update_clock()
            display.restore()
            self._sync_border()  # the border setting may have changed while in full screen

    def toggle_mini(self):
        hwnd = int(self.winId())
        user32 = ctypes.windll.user32
        if self.mini_geometry is None:
            if self.isFullScreen():
                self.exit_fullscreen()
            self.mini_geometry = self.saveGeometry()
            self.showNormal()
            area = self.screen().availableGeometry()
            w, h = {"small": (400, 225), "large": (720, 405)}.get(self.cfg["mini_size"], (560, 315))
            self.setGeometry(area.right() - w - 24, area.bottom() - h - 24, w, h)
            set_topmost(hwnd, True)
            self.bar.title.hide()
            self._layout()
        else:
            set_topmost(hwnd, False)
            self.restoreGeometry(self.mini_geometry)
            self.mini_geometry = None
            self.bar.title.show()
            self._layout()
            self._set_topmost(self._topmost_wanted())

    # Qt events ---------------------------------------------------------------------------------------------
    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._layout()

    def _layout(self):
        w, h = self.stage.width(), self.stage.height()
        self.video.setGeometry(0, 0, w, h)
        self.welcome.setGeometry(0, 0, w, h)
        # Room for whatever the bar shows (title, seek bar, buttons) plus the fade above it.
        gap = int(self.cfg["controls_gap"])
        self.bar.layout().setContentsMargins(22, 0, 22, gap)
        bar_h = gap + (52 if self.bar.title.isVisibleTo(self.bar) else 0) + (72 if self.bar.seek.isVisibleTo(self.bar) else 0) \
            + (54 if self.bar.play.isVisibleTo(self.bar) else 0) + 20
        self.bar.setGeometry(0, h - bar_h, w, bar_h)
        self.caption.move(w - self.caption.width(), 0)
        if self.clock is not None:
            self.clock.adjustSize()
            self.clock.move(w - self.clock.width() - 24, 18)
        self._place_orb(self.orb_shown)
        self.prompt.move((w - self.prompt.width()) // 2, (h - self.prompt.height()) // 2)
        self.prev_btn.move(6, (h - self.prev_btn.height()) // 2)  # vertically centred on the video
        self.next_btn.move(w - self.next_btn.width() - 6, (h - self.next_btn.height()) // 2)

    def eventFilter(self, obj, ev):
        t = ev.type()
        if DEBUG and t in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease, QEvent.Type.MouseButtonDblClick):
            log("MOUSE", int(t), type(obj).__name__, obj.objectName() if hasattr(obj, "objectName") else "",
                "video" if obj is getattr(self, "video", None) else "")
        if t == QEvent.Type.KeyPress and self._space_fallback(obj, ev):
            return True
        if t == QEvent.Type.Resize and obj is self.stage:
            # The video area can change size without the window resizing (menu bar shown/hidden, border on/off):
            # re-fit the video and controls to it every time, or they'd sit short with a black strip below.
            QTimer.singleShot(0, self._layout)
        if self.borderless and t in (QEvent.Type.MouseMove, QEvent.Type.MouseButtonPress) and \
                isinstance(obj, QWidget) and obj.window() is self:
            # Borderless: the outer 6 px act as the frame. Show resize arrows there; dragging resizes.
            edges = self._resize_edges(ev.globalPosition().toPoint())
            if t == QEvent.Type.MouseButtonPress and edges and ev.button() == Qt.MouseButton.LeftButton:
                self.windowHandle().startSystemResize(edges)
                return True
            if t == QEvent.Type.MouseMove and not ev.buttons():
                shape = self._edge_shape(edges)
                if shape is not None and not self.edge_cursor:
                    QApplication.setOverrideCursor(shape)
                    self.edge_cursor = True
                elif shape is not None:
                    QApplication.changeOverrideCursor(shape)
                elif self.edge_cursor:
                    QApplication.restoreOverrideCursor()
                    self.edge_cursor = False
        if t == QEvent.Type.MouseMove:
            # Hiding widgets makes Qt send a synthetic move with the cursor standing still; only real
            # movement should bring the controls back.
            pos = ev.globalPosition().toPoint()
            # Drag-to-move is checked on every move the video gets: the same movement reaches the window first,
            # so the "only real movement" check below would otherwise swallow it before the video sees it.
            if obj is self.video and self.press_pos is not None and ev.buttons() & Qt.MouseButton.LeftButton:
                if self.view360:
                    self._drag_360(pos)
                else:
                    self._maybe_drag_window(pos)
            # a few pixels of jitter isn't movement (high-DPI rounding when a widget slides under a still cursor)
            if self.last_mouse is None or (pos - self.last_mouse).manhattanLength() > 3:
                self.last_mouse = pos
                log("mousemove", type(obj).__name__)
                self.show_chrome()
                self._update_caption(pos)
                self._update_orb(pos)
        elif obj is self.video:
            handled = self._video_mouse(t, ev)
            if handled:
                return True
        elif t in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease, QEvent.Type.MouseButtonDblClick)                 and self._clicks_through(obj):
            # An invisible layer over the picture (seen in PC-audio mode) was taking the clicks: treat them as
            # clicks on the picture so pause / full screen work anywhere on it.
            log("click through", type(obj).__name__, obj.objectName())
            return bool(self._video_mouse(t, ev))
        return super().eventFilter(obj, ev)

    def _clicks_through(self, obj):
        if not isinstance(obj, QWidget) or obj.window() is not self or obj is self.video:
            return False
        if obj.isAncestorOf(self.video) or isinstance(obj, (QAbstractButton, QAbstractSlider, QLineEdit, QMenu)):
            return False
        w = obj
        while w is not None:  # real controls keep their clicks
            if w in (self.bar, self.caption, self.prompt, self.flyout, self.prev_btn, self.next_btn) or                     (getattr(self, "welcome", None) is w and w.isVisible()) or w is self.menuBar():
                return False
            w = w.parentWidget()
        p = self.video.mapFromGlobal(QCursor.pos())
        return self.video.rect().contains(p)

    def _space_fallback(self, obj, ev):
        """Space must pause and play whatever part of the window has the keyboard. The shortcut normally catches
        it before any widget does; a key press only arrives here when some widget swallowed the shortcut (seen
        after 40 minutes of full screen), so handle it ourselves. Text boxes keep their spaces."""
        from PySide6.QtWidgets import (QAbstractSpinBox, QComboBox, QKeySequenceEdit, QLineEdit, QPlainTextEdit,
                                       QTextEdit)
        if ev.key() != Qt.Key.Key_Space or ev.modifiers() & ~Qt.KeyboardModifier.KeypadModifier or ev.isAutoRepeat():
            return False
        if not isinstance(obj, QWidget) or obj.window() is not self or QApplication.activePopupWidget():
            return False
        focus = QApplication.focusWidget()
        if isinstance(focus, (QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox, QComboBox, QKeySequenceEdit)):
            return False
        action, _keys = self.actions_by_id["play_pause"]
        if not any(s.matches(QKeySequence("Space")) == QKeySequence.SequenceMatch.ExactMatch for s in action.shortcuts()):
            return False  # the user moved play/pause off Space
        log("space fallback, focus was", type(focus).__name__)
        self.play_pause()
        return True

    # Mouse over the video (MPC-BE-style bindings) ------------------------------------------------------
    def _slot(self, gesture, ev):
        """Pick the command for a gesture: right-button-held, Ctrl and Shift columns override Normal."""
        slots = self.cfg["mouse"].get(gesture, ["none"] * 4)
        mods = ev.modifiers()
        if self.right_down:
            self.right_used = True  # a combo happened, so releasing the right button won't open the menu
            if slots[3] != "none":
                return slots[3]
        if mods & Qt.KeyboardModifier.ControlModifier and slots[1] != "none":
            return slots[1]
        if mods & Qt.KeyboardModifier.ShiftModifier and slots[2] != "none":
            return slots[2]
        return slots[0]

    def _video_mouse(self, t, ev):
        Btn, E = Qt.MouseButton, QEvent.Type
        if t == E.MouseButtonPress:
            b = ev.button()
            if b == Btn.LeftButton:
                self.press_pos = ev.globalPosition().toPoint()
                third = ev.position().x() / max(1, self.video.width())
                self.press_zone = "back" if third < 1 / 3 else "fwd" if third > 2 / 3 else None
                if self.cfg["longpress"] and self.engine.path and self.press_zone and \
                        (self.press_zone == "back" or not self.paused):
                    self.longpress_timer.start(int(self.cfg["longpress_delay"]))
            elif b == Btn.RightButton:
                self.right_down, self.right_used = True, False
            elif b == Btn.MiddleButton:
                self.run_command(self._slot("middle", ev))
            elif b == Btn.BackButton:
                self.run_command(self._slot("x1", ev))
            elif b == Btn.ForwardButton:
                self.run_command(self._slot("x2", ev))
            return True
        if t == E.MouseButtonRelease:
            b = ev.button()
            if b == Btn.LeftButton:
                self.longpress_timer.stop()
                if self.boost_speed is not None or self.rewinding:  # end of a hold (fast-forward / rewind): not a click
                    self._end_hold()
                elif self.press_pos is not None and not self.drag360_moved and getattr(self, "pc_audio", None):
                    # PC-audio mode: a single click waits a moment; a second click turns it into the double-click,
                    # so going full screen never pauses the music (two quick toggles of another app got lost).
                    if not hasattr(self, "pc_click_timer"):
                        self.pc_click_timer = QTimer(self, singleShot=True)
                        self.pc_click_timer.timeout.connect(lambda: self.run_command(self._pc_click_cmd))
                    if self.pc_click_timer.isActive():
                        self.pc_click_timer.stop()
                        dbl = self._slot("left_dbl", ev)
                        self.run_command(dbl if dbl != "none" else self._slot("left_click", ev))
                    else:
                        self._pc_click_cmd = self._slot("left_click", ev)
                        self.pc_click_timer.start(min(250, QApplication.doubleClickInterval()))  # short wait: clicks feel instant
                elif self.press_pos is not None and not self.drag360_moved:
                    # Some video surfaces (the visualizer in PC-audio mode) never send Qt a double-click event,
                    # so a second click soon after the first counts as the double-click here.
                    now, last = time.monotonic(), getattr(self, "_last_click", None)
                    if last and now - last[0] < QApplication.doubleClickInterval() / 1000 and                             (self.press_pos - last[1]).manhattanLength() < 12:
                        self._last_click = None
                        first, dbl = self._slot("left_click", ev), self._slot("left_dbl", ev)
                        if dbl != "none":
                            if first == "play_pause" and not self.prompt.isVisible():
                                self.play_pause()  # undo the single click that came first
                            self.run_command(dbl)
                        else:
                            self.run_command(first)
                    else:
                        self._last_click = (now, self.press_pos)
                        self.run_command(self._slot("left_click", ev))
                self.press_pos = None
                self.drag360_from, self.drag360_moved = None, False
            elif b == Btn.RightButton:
                self.right_down = False
                if not self.right_used:
                    self.show_context_menu(ev.globalPosition().toPoint())
            return True
        if t == E.MouseButtonDblClick and ev.button() == Btn.LeftButton and getattr(self, "pc_audio", None):
            return self._video_mouse(E.MouseButtonPress, ev)  # PC-audio mode: the release decides (see above)
        if t == E.MouseButtonDblClick:
            if ev.button() == Btn.LeftButton:
                first, dbl = self._slot("left_click", ev), self._slot("left_dbl", ev)
                if dbl != "none":
                    if first == "play_pause" and not self.prompt.isVisible():
                        self.play_pause()  # undo the single click that came first (PC-audio mode: the playing app)
                    self.run_command(dbl)
                self.press_pos = None  # the release that follows is not another click
                self._last_click = None
                self.longpress_timer.stop()
            elif ev.button() in (Btn.MiddleButton, Btn.BackButton, Btn.ForwardButton):
                return self._video_mouse(E.MouseButtonPress, ev)  # fast repeat presses count as presses
            return True
        if t == E.Wheel and self.view360:
            self.view360["fov"] = max(40, min(140, self.view360["fov"] - ev.angleDelta().y() / 24))
            self._apply_360()
            return True
        if t == E.Wheel:
            d = ev.angleDelta()
            self.wheel_acc[0] += d.y()
            self.wheel_acc[1] += d.x()
            while abs(self.wheel_acc[0]) >= 120:
                step = 120 if self.wheel_acc[0] > 0 else -120
                self.wheel_acc[0] -= step
                self.run_command(self._slot("wheel_up" if step > 0 else "wheel_down", ev))
            while abs(self.wheel_acc[1]) >= 120:
                step = 120 if self.wheel_acc[1] > 0 else -120
                self.wheel_acc[1] -= step
                self.run_command(self._slot("wheel_left" if step > 0 else "wheel_right", ev))
            return True
        return False

    def _maybe_drag_window(self, pos):
        if not self.cfg["easy_move"] or self.isFullScreen() or self.isMaximized():
            return
        if (pos - self.press_pos).manhattanLength() > 8:
            self.longpress_timer.stop()
            if self.boost_speed is not None or self.rewinding:  # held long enough for a hold action, then moved: a drag
                self._end_hold(quiet=True)
            self.press_pos = None  # a drag, not a click
            handle = self.windowHandle()
            if handle:
                handle.startSystemMove()

    def _start_boost(self):
        """Click and hold: right third of the video fast-forwards, left third rewinds."""
        if self.press_pos is None or not self.engine.path or not self.press_zone:
            return
        rate = float(self.cfg["longpress_speed"])
        if self.press_zone == "back":
            # mpv can't play backwards smoothly, so rewind is quick exact jumps back while the video holds still.
            self.rewinding = True
            self.rewind_was_paused = self.paused
            self.rewind_target = self.position
            self.engine.mpv.pause = True
            self.rewind_timer.start()
            self.toast.show_message(f"◀◀  {rate:g}x")
            return
        self.boost_speed = float(self.engine.mpv.speed or 1.0)
        rate = float(self.cfg["longpress_speed"])
        self.engine.set_speed(rate)
        self.toast.show_message(f"▶▶  {rate:g}x")

    def _rewind_tick(self):
        # Step a tracked target back and seek exactly there (relative seeks stack up and overshoot).
        rate = float(self.cfg["longpress_speed"])
        self.rewind_target = max(0.0, self.rewind_target - rate * self.rewind_timer.interval() / 1000)
        self.engine.seek(self.rewind_target)
        if self.rewind_target <= 0.0:
            self._end_hold()
            self.press_pos = None  # the hold ended by itself: letting go now isn't a click

    def _end_hold(self, quiet=False):
        if self.boost_speed is not None:
            self.engine.set_speed(self.boost_speed)
            self.boost_speed = None
            if not quiet:
                self.toast.show_message(f"Speed {float(self.engine.mpv.speed) * 100:.0f}%")
        if self.rewinding:
            self.rewind_timer.stop()
            self.rewinding = False
            self.engine.mpv.pause = self.rewind_was_paused
            if not quiet:
                self.toast.show_message(f"◀◀  {fmt_time(self.position)}")

    def show_context_menu(self, global_pos):
        """Right-click: the full Iron Will menu straight away, like mpv's (the title-bar menu has the same)."""
        from . import menus
        self.hide_timer.stop()
        menu = dark_menu(self)
        menus.fill_qt(menu, menus.build(self), dark_menu)
        menu.exec(global_pos)
        self.hide_timer.start()

    def set_pref(self, key, value):
        """Change one setting from a menu or mouse command, save it and apply it."""
        self.cfg.values[key] = value
        self.cfg.save()
        apply_to_mpv(self.engine.mpv, self.cfg.values, only=[key])
        self.apply_settings()

    def run_command(self, cid):
        e, m, c = self.engine, self.engine.mpv, self.cfg

        def prop(name, default=0.0):
            try:
                v = m._get_property(name)
                return default if v is None else v
            except Exception:
                return default

        def add(name, delta, label=None, fmt="{:+.2f}"):
            v = round(float(prop(name)) + delta, 3)
            m._set_property(name, v)
            if label:
                self.toast.show_message(f"{label} {fmt.format(v)}")

        def ab(which):
            """Each marker is a toggle: first press sets it at the current time, the next press removes it."""
            if not e.path:
                return
            if self.loop[which] is not None:
                self.loop[which] = None
                self.toast.show_message(f"Loop {which.upper()} removed")
            else:
                self.loop[which] = float(prop("time-pos"))
                self.toast.show_message(f"Loop {which.upper()} set at {fmt_time(self.loop[which])}")
            self._sync_ab()
            self._save_loop()

        def ab_clear():
            self.loop = {"a": None, "b": None}
            self._sync_ab()
            self._save_loop()
            self.toast.show_message("A-B loop cleared")

        def sub_toggle():
            if prop("sid", False):
                e.select_track("sub", None)
                self.toast.show_message("Subtitles off")
            elif e.tracks("sub"):
                e.select_track("sub", e.tracks("sub")[0]["id"])
                self.toast.show_message("Subtitles on")

        loaded_only = {"play_pause", "stop", "seek_back", "seek_fwd", "skip_back", "skip_fwd", "frame_prev",
                       "frame_next", "ab_a", "ab_b", "ab_clear", "sub_toggle", "sub_next", "audio_next",
                       "screenshot", "zoom_in", "zoom_out", "view_reset", "pan_left", "pan_right", "pan_up",
                       "pan_down", "speed_up", "speed_down", "speed_reset"}
        pc_ok = {"play_pause", "next_file", "prev_file", "volume_up", "volume_down"}  # work on the playing app
        if cid in loaded_only and not e.path and not (cid in pc_ok and getattr(self, "pc_audio", None)):
            return
        actions = {
            "none": lambda: None,
            "play_pause": self.play_pause,
            "stop": self.stop,
            "fullscreen": self.toggle_fullscreen,
            "mini": self.toggle_mini,
            "menu": lambda: self.show_context_menu(QCursor.pos()),
            "volume_up": lambda: self.nudge_volume(c["volume_step"]),
            "volume_down": lambda: self.nudge_volume(-c["volume_step"]),
            "mute": e.toggle_mute,
            "seek_back": lambda: e.skip(-c["arrow_step"]),
            "seek_fwd": lambda: e.skip(c["arrow_step"]),
            "skip_back": lambda: e.skip(-c["skip_back"]),
            "skip_fwd": lambda: e.skip(c["skip_fwd"]),
            "frame_prev": lambda: e.frame_step(False),
            "frame_next": lambda: e.frame_step(True),
            "prev_file": lambda: self.play_neighbor(-1),
            "next_file": lambda: self.play_neighbor(1),
            "speed_down": lambda: self.step_speed(-1),
            "speed_up": lambda: self.step_speed(1),
            "speed_reset": lambda: self.set_speed(1.0),
            "repeat_toggle": lambda: (self.set_pref("loop_file", "no" if c["loop_file"] == "inf" else "inf"),
                                      self.toast.show_message("Repeat " + ("on" if c["loop_file"] == "inf"
                                                                           else "off"))),
            "ab_a": lambda: ab("a"),
            "ab_b": lambda: ab("b"),
            "ab_clear": ab_clear,
            "zoom_in": lambda: add("video-zoom", 0.1, "Zoom"),
            "zoom_out": lambda: add("video-zoom", -0.1, "Zoom"),
            "view_reset": lambda: ([m._set_property(p, 0) for p in ("video-zoom", "video-pan-x", "video-pan-y")],
                                   self.toast.show_message("View reset")),
            "pan_left": lambda: add("video-pan-x", -0.02),
            "pan_right": lambda: add("video-pan-x", 0.02),
            "pan_up": lambda: add("video-pan-y", -0.02),
            "pan_down": lambda: add("video-pan-y", 0.02),
            "sub_toggle": sub_toggle,
            "sub_next": lambda: m.command("cycle", "sub"),
            "audio_next": lambda: m.command("cycle", "audio"),
            "screenshot": self.save_frame,
            "options": self.open_options,
        }
        try:
            actions.get(cid, lambda: None)()
        except Exception as exc:
            log("mouse command failed:", cid, exc)

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        files = [u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile()]
        if files:
            self.open_path(files[0])
            self.activateWindow()

    def showEvent(self, e):
        super().showEvent(e)
        self._update_awake()
        try:  # dark title bar on Windows 10/11
            val = ctypes.c_int(1)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(int(self.winId()), 20, ctypes.byref(val), 4)
        except Exception:
            pass
        self._dwm_outline()
        if self.mini_geometry is None:
            self._set_topmost(self._topmost_wanted())
        if self.sysmenu is None:  # "Iron Will" submenu in the title-bar menu (right-click title bar / Alt+Space)
            from .menus import SystemMenu
            self.sysmenu = SystemMenu(self)
            self.sysmenu.rebuild()
        self._layout()

    def closeEvent(self, e):
        if getattr(self, "pc_audio", None):
            self.pc_audio.stop()
        if getattr(self, "dlna", None):
            self.dlna.stop()
        if getattr(self, "casting", None):
            self.casting.stop()
        self._keep_awake(False)
        self._remember_position(force=True)
        if self.mini_geometry is not None:
            self.toggle_mini()
        if not self.isFullScreen():
            self.settings.setValue("geometry", self.saveGeometry())
        self.video.shutdown()
        if self.visualizer:
            self.visualizer.shutdown()
        self.engine.shutdown()
        super().closeEvent(e)


class _PcRelay(QObject):
    """Carries the media-session answer from the worker thread back to the GUI thread."""
    done = Signal(object)


class _SubsBridge(QObject):
    """Carries the background subtitle job's result back to the UI thread."""
    done = Signal(str, object, str, bool)

    def __init__(self, slot):
        super().__init__()
        self.done.connect(slot)
