"""Saved duplicate-finder results (so closing the window never costs a rescan).

Stored as versioned JSON, never pickle: a pickle file runs code when it is read, and this file sits in a writable
folder (QA 2026-11-25, M1). Old pickle results are never read (QA R2): they are ignored and a fresh scan writes the
JSON file. Only the facts the results list needs are kept; the frame hashes stay in the fingerprint database.

Every saved copy remembers its exact size and modified time. `unchanged()` is the guard used before anything is
shown as a duplicate again or moved to the Recycle Bin: a file that was replaced or edited since the scan is not
the file that was matched (QA 2026-11-25, B2; exact match, no tolerance, since R2)."""
import hashlib
import json
import math
import os
import tempfile
import time
from pathlib import Path

from .fingerprint import Fingerprint
from .scanner import Group, Member

VERSION = 3
SAMPLE = 1 << 20          # 1 MB read from the start, middle and end of each file for its content signature
MAX_TIME = 4102444800.0   # 2100-01-01: anything later is not a real modified time
FP_FIELDS = ["path", "size", "mtime", "duration", "width", "height", "fps", "vbitrate", "abitrate", "vcodec", "error"]
_NUM = {"size": int, "duration": float, "width": int, "height": int, "fps": float, "vbitrate": int, "abitrate": int}


def signature(path, size):
    """A content fingerprint of the file itself: SHA-256 over 1 MB from its start, middle and end plus its size.
    Catches a same-size replacement even when the copy tool kept the old modified time (QA R3, B2)."""
    h = hashlib.sha256(str(size).encode())
    with open(path, "rb") as f:
        for pos in sorted({0, max(0, size // 2 - SAMPLE // 2), max(0, size - SAMPLE)}):
            f.seek(pos)
            h.update(f.read(SAMPLE))
    return h.hexdigest()


def stamp(member):
    """Record the content signature for a copy. Called once, when a scan finishes; only if the file still has
    the size and modified time the scan saw, so a file replaced in between is never stamped (QA R4)."""
    if getattr(member, "sig", ""):
        return
    member.sig = ""
    try:
        st = os.stat(member.fp.path)
        if st.st_size == int(member.fp.size) and float(st.st_mtime) == float(member.fp.mtime):
            sig = signature(member.fp.path, st.st_size)
            st2 = os.stat(member.fp.path)
            if st2.st_size == st.st_size and st2.st_mtime == st.st_mtime:
                member.sig = sig
    except OSError:
        pass


def unchanged(fp, sig):
    """True only if the file is still there with exactly the size and modified time it had when it was matched
    AND its content signature matches. Fails closed: no signature means it can't be verified (QA R4). The
    metadata is checked before and after reading the samples, so a file changing mid-check fails. Never raises."""
    try:
        if not _is_sig(sig):
            return False
        st = os.stat(fp.path)
        if st.st_size != int(fp.size) or float(st.st_mtime) != float(fp.mtime):
            return False
        same = signature(fp.path, st.st_size) == sig
        st2 = os.stat(fp.path)
        return same and st2.st_size == st.st_size and st2.st_mtime == st.st_mtime
    except (OSError, TypeError, ValueError):
        return False


def _is_sig(s):
    return isinstance(s, str) and len(s) == 64 and all(c in "0123456789abcdef" for c in s)


def _member_to_dict(m):
    return {"fp": {k: getattr(m.fp, k) for k in FP_FIELDS}, "similarity": float(m.similarity),
            "offset": float(m.offset), "flipped": bool(m.flipped), "kind": str(m.kind), "sig": m.sig}


def _finite(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _int(x):
    return isinstance(x, int) and not isinstance(x, bool)


def _member_from_dict(d):
    """Strict (QA R3, M1): every field required, with its exact type and a sane range."""
    if not isinstance(d, dict) or not isinstance(d.get("fp"), dict):
        raise ValueError("bad member")
    f = d["fp"]
    if set(FP_FIELDS) - set(f) or {"similarity", "offset", "flipped", "kind", "sig"} - set(d):
        raise ValueError("missing field")
    p = f["path"]
    if not isinstance(p, str) or not p or not os.path.isabs(p) or os.path.normpath(p) != p:
        raise ValueError("bad path")
    if not _finite(f["mtime"]) or not 0 < f["mtime"] < MAX_TIME:
        raise ValueError("bad mtime")
    for k in ("size", "width", "height", "vbitrate", "abitrate"):
        if not _int(f[k]) or f[k] < 0:
            raise ValueError(f"bad {k}")
    for k in ("duration", "fps"):
        if not _finite(f[k]) or f[k] < 0:
            raise ValueError(f"bad {k}")
    for k in ("vcodec", "error"):
        if not isinstance(f[k], str):
            raise ValueError(f"bad {k}")
    if not _finite(d["similarity"]) or not 0 <= d["similarity"] <= 1:
        raise ValueError("bad similarity")
    if not _finite(d["offset"]):
        raise ValueError("bad offset")
    if not isinstance(d["flipped"], bool):
        raise ValueError("bad flipped")
    if d["kind"] not in ("keep", "same", "clip"):
        raise ValueError("bad kind")
    if not (d["sig"] == "" or _is_sig(d["sig"])):
        raise ValueError("bad signature")
    m = Member(fp=Fingerprint(**{k: f[k] for k in FP_FIELDS}), similarity=float(d["similarity"]),
               offset=float(d["offset"]), flipped=d["flipped"], kind=d["kind"])
    m.sig = d["sig"]
    return m


def save(path, groups, summary="", scanned_at=None):
    """Write atomically through a unique temp file (safe if two windows save at once)."""
    data = {"version": VERSION, "summary": summary, "scanned_at": float(scanned_at or time.time()),
            "groups": [[_member_to_dict(m) for m in g.members] for g in groups]}
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix=path.stem + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load(path):
    """Returns (groups, summary, scanned_at). Raises ValueError on anything that isn't a valid results file:
    every field is type- and range-checked and no file may appear twice."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("version") != VERSION or not isinstance(data.get("groups"), list):
        raise ValueError("not a results file this version understands")
    if "summary" not in data or not isinstance(data["summary"], str):
        raise ValueError("bad summary")
    if not _finite(data.get("scanned_at")) or not 0 < data["scanned_at"] < MAX_TIME:
        raise ValueError("bad scan time")
    groups, seen = [], set()
    for g in data["groups"]:
        if not isinstance(g, list):
            raise ValueError("bad group")
        members = [_member_from_dict(m) for m in g]
        if len(members) < 2:
            raise ValueError("a group needs at least two files")
        for m in members:
            key = os.path.normcase(m.fp.path)
            if key in seen:
                raise ValueError("a file appears twice")
            seen.add(key)
        groups.append(Group(members=members))
    return groups, data["summary"], float(data["scanned_at"])
