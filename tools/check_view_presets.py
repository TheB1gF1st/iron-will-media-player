"""Silent, isolated View > Presets test: real native window placed off-screen, temp APPDATA + ini QSettings."""
import os, sys, tempfile, time
from pathlib import Path
TMP = Path(tempfile.mkdtemp(prefix="iwpreset_"))
os.environ["APPDATA"] = str(TMP)
ROOT = Path(r"E:\IronWillMediaPlayerRepo\Iron Will Player")
sys.path.insert(0, str(ROOT))
from PySide6.QtCore import QSettings, Qt
QSettings.setDefaultFormat(QSettings.Format.IniFormat)
QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, str(TMP))
from PySide6.QtWidgets import QApplication
app = QApplication(sys.argv)
from ironwill.ui.window import MainWindow

def pump(s=0.4):
    t = time.time()
    while time.time() - t < s:
        app.processEvents(); time.sleep(0.02)

def state(w):
    frameless = bool(w.windowFlags() & Qt.WindowType.FramelessWindowHint)
    return dict(frameless=frameless, menubar=w.menuBar().isVisible(), cfg_b=w.cfg["borderless"],
                cfg_m=w.cfg["show_menubar"], visible=w.isVisible(), geo=w.geometry().getRect(),
                fs=w.isFullScreen(), mini=w.mini_geometry is not None, maxd=w.isMaximized())
EXPECT = {"minimal": (True, False), "compact": (False, False), "normal": (False, True)}
fails = []
def check(w, name, ctx):
    s = state(w); fb, fm = EXPECT[name]
    ok_cfg = s["cfg_b"] == fb and s["cfg_m"] == fm
    ok_ui = s["fs"] or (s["frameless"] == fb and s["menubar"] == fm)
    ok = ok_cfg and ok_ui and s["visible"]
    print("PASS" if ok else "FAIL", ctx, name, s, flush=True)
    if not ok: fails.append((ctx, name, s))

w = MainWindow(); w.engine.mpv.mute = True
w.setGeometry(-3000, 200, 900, 520); w.show(); pump(1)
names = list(EXPECT)
for a in names:
    for b in names:
        w.apply_view_preset(a); pump(); w.apply_view_preset(b); pump()
        check(w, b, f"plain {a}->")
for mode in ("maximized", "fullscreen", "mini"):
    for b in names:
        w.apply_view_preset("normal"); pump()
        if mode == "maximized": w.showMaximized()
        elif mode == "fullscreen": w.toggle_fullscreen()
        else: w.toggle_mini()
        pump(0.6); w.apply_view_preset(b); pump(0.6)
        check(w, b, f"in {mode}")
        if mode == "fullscreen": w.toggle_fullscreen()
        elif mode == "mini": w.toggle_mini()
        else: w.showNormal()
        pump(0.6); check(w, b, f"after leaving {mode}")
        w.setGeometry(-3000, 200, 900, 520); pump(0.3)
# restart persistence
for b in names:
    w.apply_view_preset(b); pump(); w.close(); pump(0.5)
    w = MainWindow(); w.engine.mpv.mute = True; w.setGeometry(-3000, 200, 900, 520); w.show(); pump(1)
    check(w, b, "after restart")
w.close(); pump(0.3)
print("FAILS:", len(fails))
