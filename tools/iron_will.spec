# PyInstaller recipe for the ready-to-run release (no Python needed on the user's PC).
#   E:\PythonMedia\python.exe tools\build_release.py
# builds "Iron Will Media Player\" with Iron Will.exe, then adds libmpv-2.dll and FFmpeg next to it.
import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_all

ROOT = Path(SPECPATH).parent
# The offline foreign-dialogue translator (MIT). Its speech model is downloaded on first use, not bundled.
fw_datas, fw_bins, fw_hidden = [], [], []
for pkg in ("faster_whisper", "ctranslate2", "tokenizers", "onnxruntime", "av"):
    d, b, h = collect_all(pkg)
    fw_datas += d; fw_bins += b; fw_hidden += h

# PC-audio mode (free): WASAPI loopback capture + Windows "now playing" controls. Collected explicitly with their
# native parts (QA 2026-11-25, B1): PyInstaller's import scan misses the winrt namespace modules.
pc_datas, pc_bins, pc_hidden = [], [], []
for pkg in ("pyaudiowpatch", "winrt", "winrt.windows.media.control", "winrt.windows.media",
            "winrt.windows.foundation", "winrt.windows.foundation.collections"):   # each has a _table.pywinrt
    d, b, h = collect_all(pkg)
    pc_datas += d; pc_bins += b; pc_hidden += h
pc_hidden += ["_portaudiowpatch", "winrt.windows.media.control", "winrt.windows.foundation", "winrt.windows.media",
              "winrt.windows.foundation.collections"]
# Paid 2.0 extras (per-app volume) only when building the paid edition: set IW_PAID=1 for that build.
# The free build excludes them outright so a stray import can't pull them in.
PAID_BUILD = os.environ.get("IW_PAID", "").strip().lower() in ("1", "true", "yes")
paid_hidden = ["pycaw", "pycaw.pycaw", "comtypes", "psutil"] if PAID_BUILD else []
paid_excludes = [] if PAID_BUILD else ["pycaw", "comtypes", "psutil"]

a = Analysis(
    [str(ROOT / "IronWill.pyw")],
    pathex=[str(ROOT)],
    datas=[(str(ROOT / "ironwill" / "assets"), "ironwill/assets")] + fw_datas + pc_datas,
    binaries=fw_bins + pc_bins,
    hiddenimports=["mpv", "win32com.client", "pythoncom", "pywintypes"] + fw_hidden + pc_hidden + paid_hidden,
    excludes=paid_excludes + ["tkinter", "matplotlib", "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets", "PySide6.Qt3DCore",
              "PySide6.QtQuick", "PySide6.QtQml", "PySide6.QtCharts", "PySide6.QtDataVisualization",
              "PySide6.QtMultimedia", "PySide6.QtPdf", "PySide6.QtDesigner", "PySide6.QtBluetooth"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="Iron Will",
    icon=str(ROOT / "ironwill" / "assets" / "iron-will.ico"),
    console=False,
    # Written by build_release.py: Windows shows its FileDescription in "Open with" ("Iron Will Media Player")
    version=os.environ.get("IW_VERSION_FILE"),
)
coll = COLLECT(exe, a.binaries, a.datas, name="Iron Will Media Player")
