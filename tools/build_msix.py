"""Package the ready-to-run release folder as an MSIX for the Microsoft Store.

    E:\\PythonMedia\\python.exe tools\\build_release.py          (first: builds "Iron Will Media Player\\")
    E:\\PythonMedia\\python.exe tools\\build_msix.py lite        (or: full)

Needs: tools/msix/identity.json filled in from Partner Center, and MakeAppx.exe (Windows SDK build tools; looked
for in the Windows Kits folder, then E:\\_Misc\\MSIX). The Store signs the package on upload, so the .msix this
makes is unsigned; to sideload-test it locally, sign it with a self-made test certificate first (see --help).
Nothing here touches the source tree: everything is staged under Release\\msix-<edition>\\.
"""
import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from ironwill import __version__  # noqa: E402
from ironwill.associate import AUDIO_EXTS, VIDEO_EXTS  # noqa: E402

TEMPLATE = ROOT / "tools" / "msix" / "AppxManifest.template.xml"
IDENTITY = ROOT / "tools" / "msix" / "identity.json"
ICON = ROOT / "ironwill" / "assets" / "icon-1024.png"
RELEASE_DIR = ROOT.parent / "Release" / "dist" / "Iron Will Media Player"
LOGOS = {"StoreLogo.png": (50, 50), "Square44x44Logo.png": (44, 44), "Square150x150Logo.png": (150, 150),
         "Wide310x150Logo.png": (310, 150)}


def find_makeappx():
    kits = Path(r"C:\Program Files (x86)\Windows Kits\10\bin")
    hits = sorted(kits.glob("*/x64/makeappx.exe"), reverse=True) if kits.exists() else []
    hits += sorted(Path(r"E:\_Misc\MSIX").glob("bin/*/x64/makeappx.exe"), reverse=True)   # x64 only
    if not hits:
        sys.exit("MakeAppx.exe not found. Install the Windows SDK build tools (or unpack the "
                 "Microsoft.Windows.SDK.BuildTools NuGet into E:\\_Misc\\MSIX) and run again.")
    return hits[0]


def store_version(v):
    """Store versions are four numbers and the last must be 0: 1.2.5 -> 1.2.5.0."""
    parts = [int(x) for x in re.findall(r"\d+", v)][:3]
    return ".".join(str(x) for x in (parts + [0, 0, 0])[:3]) + ".0"


def make_logos(dest):
    from PIL import Image
    src = Image.open(ICON).convert("RGBA")
    for name, (w, h) in LOGOS.items():
        canvas = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        side = min(w, h)
        icon = src.resize((side, side), Image.LANCZOS)
        canvas.alpha_composite(icon, ((w - side) // 2, (h - side) // 2))
        canvas.save(dest / name)


def file_types(exts):
    return "\n".join(f"              <uap:FileType>{e}</uap:FileType>" for e in sorted(exts))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("edition", choices=["lite", "full"])
    ap.add_argument("--dry-run", action="store_true", help="stage files and write the manifest, but don't pack")
    a = ap.parse_args()

    ident = json.loads(IDENTITY.read_text(encoding="utf-8"))[a.edition]
    missing = [k for k in ("IdentityName", "Publisher", "PublisherDisplayName") if not ident.get(k)]
    if missing:
        sys.exit(f"Fill in {', '.join(missing)} for '{a.edition}' in {IDENTITY} (Partner Center > Product identity).")
    if not (RELEASE_DIR / "Iron Will.exe").exists():
        sys.exit(f"No release build at {RELEASE_DIR}. Run tools\\build_release.py first.")

    stage = ROOT.parent / "Release" / f"msix-{a.edition}"
    if stage.exists():
        shutil.rmtree(stage)
    shutil.copytree(RELEASE_DIR, stage)
    (stage / "Assets").mkdir(exist_ok=True)
    make_logos(stage / "Assets")
    (stage / "STORE_BUILD").write_text("1", encoding="utf-8")   # the app hides 'Register with Windows' when present

    xml = TEMPLATE.read_text(encoding="utf-8")
    values = dict(ident, Version=store_version(__version__),
                  VideoTypes=file_types(VIDEO_EXTS), AudioTypes=file_types(AUDIO_EXTS))
    for k, v in values.items():
        xml = xml.replace("{{" + k + "}}", v)
    left = re.findall(r"\{\{\w+\}\}", xml)
    if left:
        sys.exit(f"Unfilled manifest placeholders: {left}")
    (stage / "AppxManifest.xml").write_text(xml, encoding="utf-8")
    print(f"Staged {stage}  (version {values['Version']})")
    if a.dry_run:
        return

    out = ROOT.parent / "Release" / f"IronWillMediaPlayer-{a.edition}-{values['Version']}.msix"
    subprocess.run([str(find_makeappx()), "pack", "/d", str(stage), "/p", str(out), "/o"], check=True)
    print(f"Built {out}\nUpload it in Partner Center > Packages. Don't upload until Will has tested it.")


if __name__ == "__main__":
    main()
