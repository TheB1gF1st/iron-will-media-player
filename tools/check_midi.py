"""Silent MIDI test: builds a 3-minute, 4-instrument MIDI, then checks render time, cache, and PlayerEngine
play / pause / seek / volume with ao=null (decoded audio params + advancing position)."""
import os, struct, sys, tempfile, time
from pathlib import Path
TMP = Path(tempfile.mkdtemp(prefix="iwmidi_")); os.environ["APPDATA"] = str(TMP)
sys.path.insert(0, r"E:\IronWillMediaPlayerRepo\Iron Will Player")
os.environ["QT_QPA_PLATFORM"] = "offscreen"

def vlq(n):
    out = [n & 0x7F]; n >>= 7
    while n: out.insert(0, (n & 0x7F) | 0x80); n >>= 7
    return bytes(out)
def track(events):
    data = b"".join(vlq(d) + e for d, e in events) + b"\x00\xff\x2f\x00"
    return b"MTrk" + struct.pack(">I", len(data)) + data
def song(seconds=180):
    tpq = 480; tracks = [track([(0, b"\xff\x51\x03\x07\xa1\x20")])]  # 120 bpm
    beats = seconds * 2
    for ch, prog, notes in ((0, 0, [60, 64, 67, 72]), (1, 33, [36, 43]), (2, 48, [72, 76, 79]), (9, None, [36, 38, 42])):
        ev = [] if prog is None else [(0, bytes([0xC0 | ch, prog]))]
        for b in range(beats):
            n = notes[b % len(notes)]
            ev += [(0, bytes([0x90 | ch, n, 90])), (tpq, bytes([0x80 | ch, n, 0]))]
        tracks.append(track(ev))
    return b"MThd" + struct.pack(">IHHH", 6, 1, len(tracks), tpq) + b"".join(tracks)

ok = True
def check(name, cond, ev=""):
    global ok; ok &= bool(cond); print("PASS" if cond else "FAIL", name, ev, flush=True)

from ironwill import midi
files = [TMP / "song.mid", TMP / "song.midi", Path(r"E:\IronWillUniversalSandbox\generated_fixtures\sample.mid"),
         Path(r"E:\IronWillUniversalSandbox\generated_fixtures\sample.midi")]
for f in files[:2]: f.write_bytes(song())
t = time.time(); wav = midi.render(files[0], TMP); first = time.time() - t
check("3-min MIDI renders", wav.exists() and wav.stat().st_size > 1_000_000, f"{first:.1f}s, {wav.stat().st_size//1024} KB")
import wave, array
w_ = wave.open(str(wav)); a_ = array.array("h", w_.readframes(w_.getnframes())); rms = (sum(x*x for x in a_[::50]) / len(a_[::50])) ** 0.5
check("render is not silent", rms > 100, f"RMS {rms:.0f}")
t = time.time(); wav2 = midi.render(files[0], TMP); check("second open uses cache", wav2 == wav and time.time() - t < 0.2)
bad = TMP / "broken.mid"; bad.write_bytes(b"not midi at all")
try: midi.render(bad, TMP); check("broken MIDI raises MidiError", False)
except midi.MidiError as e: check("broken MIDI raises MidiError", True, str(e))

from PySide6.QtCore import QCoreApplication
app = QCoreApplication(sys.argv)
from ironwill.engine import PlayerEngine
e = PlayerEngine(); e.mpv.ao = "null"; e.mpv.vo = "null"; e.mpv.mute = True
fails = []; e.load_failed.connect(fails.append)
def pump(s):
    t = time.time()
    while time.time() - t < s: app.processEvents(); time.sleep(0.02)
for f in files:
    e.open(f); pump(2.5)
    ap = e.mpv._get_property("audio-params"); pos = e.mpv._get_property("time-pos"); dur = e.mpv._get_property("duration")
    title = e.mpv._get_property("media-title")
    check(f"plays {f.name}", ap and pos and pos > 0.5 and dur, f"audio={ap and ap.get('format')}/{ap and ap.get('samplerate')} pos={pos:.1f} dur={dur:.1f} title={title}")
    check(f"title is the MIDI name {f.name}", title == f.name)
e.open(files[0]); pump(2)
e.mpv.pause = True; pump(0.3); p1 = e.mpv._get_property("time-pos"); pump(1); p2 = e.mpv._get_property("time-pos")
check("pause holds position", abs(p2 - p1) < 0.05, f"{p1:.2f}->{p2:.2f}")
e.seek(90); pump(0.8); check("seek to 1:30", abs(e.mpv._get_property("time-pos") - 90) < 1, f"{e.mpv._get_property('time-pos'):.2f}")
e.mpv.pause = False; pump(1.2); check("resumes after seek", e.mpv._get_property("time-pos") > 90.5)
e.set_volume(40); pump(0.2); check("volume set", abs(e.volume - 40) < 0.5, e.volume)
e.open(bad); pump(1); check("broken MIDI reports load_failed", str(bad) in fails, fails)
check("no unexpected failures", fails == [str(bad)], fails)
e.mpv.terminate()
print("ALL PASS" if ok else "SOME FAILED")
