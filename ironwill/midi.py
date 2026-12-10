"""MIDI playback. mpv/FFmpeg have no MIDI synthesizer, so a .mid is rendered to a WAV with the bundled FluidSynth and
the FluidR3 General MIDI SoundFont, and that WAV is what mpv plays. Renders are cached, so a second open is instant."""
import hashlib
import subprocess
from pathlib import Path

from .paths import APP_DIR

EXTS = {".mid", ".midi", ".kar", ".rmi"}
# Bundled copy first; E:\_Misc\FluidSynth is the author's dev setup.
FLUID_EXE = [APP_DIR / "fluidsynth" / "fluidsynth.exe",
             Path(r"E:\_Misc\FluidSynth\2.6.2\fluidsynth-v2.6.2-win10-x64-cpp11\bin\fluidsynth.exe")]
SOUNDFONTS = [APP_DIR / "fluidsynth" / "FluidR3_GM.sf2",
              Path(r"E:\_Misc\FluidSynth\soundfonts\usr\share\sounds\sf2\FluidR3_GM.sf2")]


class MidiError(Exception):
    pass


def is_midi(path):
    return Path(str(path)).suffix.lower() in EXTS


def _first(paths):
    return next((p for p in paths if p.exists()), None)


def render(path, cache_dir):
    """Returns a WAV of the MIDI file, rendering it first if this exact file (path, size, date) isn't cached yet."""
    exe, sf2 = _first(FLUID_EXE), _first(SOUNDFONTS)
    if not exe or not sf2:
        raise MidiError("MIDI needs FluidSynth and its SoundFont, which are missing from this copy of Iron Will")
    src = Path(path)
    st = src.stat()
    key = hashlib.sha1(f"{src.resolve()}|{st.st_size}|{st.st_mtime_ns}".encode("utf-8", "surrogatepass")).hexdigest()
    cache = Path(cache_dir) / "midi"
    out = cache / f"{key[:20]}.wav"
    if out.exists() and out.stat().st_size > 44:
        return out
    cache.mkdir(parents=True, exist_ok=True)
    part = out.with_suffix(".part.wav")
    # -n no MIDI input, -i no shell, -q quiet, -F fast render to file instead of the sound card.
    r = subprocess.run([str(exe), "-n", "-i", "-q", "-r", "44100", "-T", "wav", "-F", str(part), str(sf2), str(src)],
                       capture_output=True, timeout=600, creationflags=subprocess.CREATE_NO_WINDOW)
    if r.returncode != 0 or not part.exists() or part.stat().st_size <= 44:
        part.unlink(missing_ok=True)
        raise MidiError(f"FluidSynth couldn't render this MIDI file (exit {r.returncode})")
    part.replace(out)
    _trim(cache, keep=out)
    return out


def _trim(cache, keep, limit=1 << 30):
    """Keep the render cache under about 1 GB, dropping the least recently written files first."""
    files = sorted((p for p in cache.glob("*.wav") if p != keep), key=lambda p: p.stat().st_mtime, reverse=True)
    total = keep.stat().st_size
    for p in files:
        total += p.stat().st_size
        if total > limit:
            p.unlink(missing_ok=True)
