#!/usr/bin/env python3
"""
Bridge script: queries the Apple Photos library using osxphotos and outputs JSON.
Called by the TypeScript MCP server via child_process.

Reads go through osxphotos (direct SQLite parse). The OPT-IN write commands
(create-album, add-to-album, remove-from-album, set-photo-metadata,
set-keywords, set-photo-date, set-location, import-photos) go through
photoscript, which
drives Photos.app over AppleScript — they are refused unless
APPLE_PHOTOS_MCP_ENABLE_WRITES is set (the TS layer gates them too; this is
defense in depth for direct CLI invocation). get-selected-photos is the one
photoscript-backed READ (not gated): it reads the live GUI selection.

Two modes:

- **One-shot (argv)**: `photos_reader.py <command> [--flags]` — runs one command
  and writes a single JSON object to stdout. On error, the object has an
  "error" key with a human-readable message (printed to stdout, exit 1).
  Used by CI, doctor probes, manual debugging, and as the TS layer's fallback.

- **Serve (persistent)**: `photos_reader.py --serve` — reads line-delimited
  JSON requests from stdin ({"id", "command", "args": [argv tokens]}) and
  writes line-delimited JSON responses to stdout:
      {"type": "ready", "protocol": 1}                     (handshake, once)
      {"id", "type": "result", "data": {...}, "dbCached", "dbStale"}
      {"id", "type": "error", "error": "..."}              (per request)
      {"id", "type": "progress", "done", "total", ...}     (export, 0..n times)
  Exactly one request is in flight at a time (the Node serial gate guarantees
  it; the id echo is belt-and-braces). The PhotosDB instance is cached per
  library path and re-parsed only when the library's Photos.sqlite mtime
  changes — amortizing the multi-second full-database parse that otherwise
  dominates every call. Stdout is exclusively protocol lines; diagnostics go
  to stderr. The loop exits cleanly on stdin EOF, so a dying parent can never
  orphan a serving sidecar.
"""

from __future__ import annotations

import argparse
import base64
import errno
import json
import math
import os
import plistlib
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import tempfile
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from time import monotonic
from uuid import uuid4


# ---------------------------------------------------------------------------
# macOS Automation (Apple Events → Photos) permission — STDLIB ONLY
# ---------------------------------------------------------------------------
#
# Everything photoscript does is an Apple Event to Photos.app, which macOS
# TCC gates behind the Automation permission of the RESPONSIBLE process. When
# a host disclaims the MCP server (Claude desktop launches it via
# `disclaimer`), the responsible process is the server's own interpreter — a
# background process that cannot show the one-time consent prompt — so the
# event is denied (or waits out the AE timeout) without any dialog. photoscript
# then folds that failure into ValueError("Invalid photo id"), which used to
# surface as a misleading "Photo not found" (issue #147).
#
# AEDeterminePermissionToAutomateTarget answers "may this process send Apple
# Events to Photos?" directly. With askUserIfNeeded=False it NEVER prompts and
# never launches Photos, so it is safe for doctor and for pre-flighting writes.
# This block deliberately uses only the stdlib (ctypes) and runs BEFORE the
# osxphotos import below: `photos_reader.py automation-status [--request]`
# must work under a bare framework Python (see docs/AUTOMATION-PERMISSION.md).

PHOTOS_BUNDLE_ID = "com.apple.Photos"
AUTOMATION_GUIDE_URL = (
    "https://github.com/sweetrb/apple-photos-mcp/blob/main/docs/AUTOMATION-PERMISSION.md"
)

# OSStatus values AEDeterminePermissionToAutomateTarget returns.
AE_NO_ERR = 0
AE_PROC_NOT_FOUND = -600  # target app not running — undeterminable without launching it
AE_EVENT_NOT_PERMITTED = -1743  # errAEEventNotPermitted: denied
AE_WOULD_REQUIRE_CONSENT = -1744  # errAEEventWouldRequireUserConsent: never decided
AE_TIMEOUT = -1712  # errAETimeout: e.g. an unanswerable consent prompt timed out

# Test seam ONLY: "<s1>[;<s2>;...][,<status-when-asking>]" replaces the real
# AEDetermine call so hermetic tests can exercise every branch without sending
# anything to Photos (or launching it). Each value is an int OSStatus, "none"
# (API unavailable) or "hang" (never returns); the ";" sequence is consumed one
# non-asking call at a time, its last value sticky.
_FAKE_AE_STATUS_ENV = "APPLE_PHOTOS_MCP_FAKE_AE_STATUS"
_fake_ae_calls = 0
CONSENT_TIMEOUT_ENV = "APPLE_PHOTOS_MCP_AUTOMATION_CONSENT_TIMEOUT_MS"
DEFAULT_CONSENT_TIMEOUT_S = 60.0

_consent_thread = None  # a pending ask=True request (see _ensure_automation)


def _fourcc(code: str) -> int:
    return int.from_bytes(code.encode("mac_roman"), "big")


def _ae_permission_ctypes(ask: bool):
    """The real AEDeterminePermissionToAutomateTarget call (Photos, any event).
    Returns the OSStatus, or None when the API can't be reached at all."""
    import ctypes

    class AEDesc(ctypes.Structure):
        _fields_ = [("descriptorType", ctypes.c_uint32), ("dataHandle", ctypes.c_void_p)]

    try:
        cs = ctypes.CDLL("/System/Library/Frameworks/CoreServices.framework/CoreServices")
        create = cs.AECreateDesc
        create.argtypes = [
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_long,
            ctypes.POINTER(AEDesc),
        ]
        create.restype = ctypes.c_int16
        dispose = cs.AEDisposeDesc
        dispose.argtypes = [ctypes.POINTER(AEDesc)]
        dispose.restype = ctypes.c_int16
        determine = cs.AEDeterminePermissionToAutomateTarget
        determine.argtypes = [
            ctypes.POINTER(AEDesc),
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_ubyte,
        ]
        determine.restype = ctypes.c_int32
    except (OSError, AttributeError):
        return None
    target = AEDesc()
    bundle_id = PHOTOS_BUNDLE_ID.encode("utf-8")
    if create(_fourcc("bund"), bundle_id, len(bundle_id), ctypes.byref(target)) != 0:
        return None
    try:
        wildcard = _fourcc("****")
        return int(determine(ctypes.byref(target), wildcard, wildcard, 1 if ask else 0))
    finally:
        dispose(ctypes.byref(target))


def _ae_permission(ask: bool = False):
    global _fake_ae_calls
    fake = os.environ.get(_FAKE_AE_STATUS_ENV)
    if fake is None:
        return _ae_permission_ctypes(ask)
    parts = [p.strip() for p in fake.split(",")]
    if ask and len(parts) > 1:
        value = parts[1]
    else:
        seq = [v.strip() for v in parts[0].split(";")]
        value = seq[min(_fake_ae_calls, len(seq) - 1)]
        _fake_ae_calls += 1
    if value == "hang":
        import time

        time.sleep(3600)
    return None if value == "none" else int(value)


def _interpreter_desc() -> str:
    exe = sys.executable or "python3"
    real = os.path.realpath(exe)
    return exe if real == exe else f"{exe} (→ {real})"


def automation_error_message(status, *, waited_s=None) -> str:
    """The one user-facing message for 'macOS won't let us drive Photos'."""
    who = _interpreter_desc()
    if status == AE_EVENT_NOT_PERMITTED:
        head = (
            "macOS denied Automation access to Photos (Apple Events error -1743, "
            f"errAEEventNotPermitted) for this server's Python process: {who}."
        )
    elif waited_s is not None:
        head = (
            "macOS did not grant Automation access to Photos: no answer to the "
            f"consent prompt within {waited_s:g}s for this server's Python process: "
            f"{who}. Hosts that launch MCP servers as disclaimed background "
            "processes (e.g. the Claude desktop app) cannot show that prompt at all."
        )
    else:
        head = (
            "macOS has not granted Automation access to Photos (Apple Events error "
            f"{status}, no consent recorded) for this server's Python process: {who}. "
            "Hosts that launch MCP servers as disclaimed background processes "
            "(e.g. the Claude desktop app) cannot show the one-time consent prompt."
        )
    return (
        f"{head} The write tools (and get-selected-photos) drive Photos.app via "
        "AppleScript and need that permission — this is NOT a missing photo. Fix: "
        "System Settings → Privacy & Security → Automation → enable Photos under "
        "the entry for this process/host; if there is no entry, see "
        f"{AUTOMATION_GUIDE_URL} for how to trigger the prompt once (or run writes "
        "from a host that can prompt, e.g. a terminal). Run the doctor tool to "
        "re-check (its automation check)."
    )


def automation_status_payload() -> dict:
    """Non-prompting status for doctor: {status, code, interpreter, message}."""
    code = _ae_permission(ask=False)
    if code == AE_NO_ERR:
        status = "granted"
    elif code == AE_EVENT_NOT_PERMITTED:
        status = "denied"
    elif code == AE_WOULD_REQUIRE_CONSENT:
        status = "not-determined"
    elif code == AE_PROC_NOT_FOUND:
        status = "photos-not-running"
    else:
        status = "unknown"
    return {"status": status, "code": code, "interpreter": _interpreter_desc()}


def _consent_timeout_s() -> float:
    raw = os.environ.get(CONSENT_TIMEOUT_ENV)
    try:
        value = float(raw) / 1000.0 if raw else DEFAULT_CONSENT_TIMEOUT_S
    except ValueError:
        value = DEFAULT_CONSENT_TIMEOUT_S
    return value if value > 0 else DEFAULT_CONSENT_TIMEOUT_S


def _launch_photos_quietly(wait_s: float = 15.0) -> None:
    """Start Photos via LaunchServices (`open -g`: no Apple Event, no TCC
    prompt, stays in the background) so its Automation status becomes
    determinable. Writes launch Photos anyway; this just does it first."""
    import time

    if os.environ.get(_FAKE_AE_STATUS_ENV) is not None:
        return  # hermetic tests: never launch the real Photos
    try:
        subprocess.run(
            ["/usr/bin/open", "-g", "-b", PHOTOS_BUNDLE_ID],
            check=False,
            capture_output=True,
            timeout=wait_s,
        )
    except (OSError, subprocess.SubprocessError):
        return
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if _ae_permission(ask=False) != AE_PROC_NOT_FOUND:
            return
        time.sleep(0.5)


def _ensure_automation(launch_photos: bool) -> None:
    """Pre-flight before any photoscript Apple Event, so a permission problem
    fails FAST with the real cause instead of hanging into the tool timeout
    and then masquerading as "Photo not found" (#147).

    granted → proceed. denied → raise now. never decided → ask macOS for
    consent (shows the prompt where the host can show one) on a worker thread
    bounded by APPLE_PHOTOS_MCP_AUTOMATION_CONSENT_TIMEOUT_MS (default 60 s)
    rather than the write tool's 5-minute budget. Undeterminable (API
    unavailable, Photos not running and not to be launched) → proceed and
    let photoscript behave exactly as it did before."""
    global _consent_thread
    code = _ae_permission(ask=False)
    if code == AE_PROC_NOT_FOUND and launch_photos:
        _launch_photos_quietly()
        code = _ae_permission(ask=False)
    if code == AE_NO_ERR or code is None or code == AE_PROC_NOT_FOUND:
        return
    if code == AE_EVENT_NOT_PERMITTED:
        raise RuntimeError(automation_error_message(code))
    if code != AE_WOULD_REQUIRE_CONSENT:
        return  # unexpected status — don't block; photoscript reports its own error

    timeout_s = _consent_timeout_s()
    if _consent_thread is not None and _consent_thread.is_alive():
        # An earlier request is still waiting on an unanswered prompt; don't
        # stack another blocked thread behind it.
        raise RuntimeError(automation_error_message(code, waited_s=timeout_s))
    result: dict = {}

    def ask() -> None:
        result["code"] = _ae_permission(ask=True)

    _consent_thread = threading.Thread(target=ask, name="ae-consent", daemon=True)
    _consent_thread.start()
    _consent_thread.join(timeout_s)
    if _consent_thread.is_alive():
        raise RuntimeError(automation_error_message(code, waited_s=timeout_s))
    _consent_thread = None
    answered = result.get("code")
    if answered == AE_NO_ERR or answered is None:
        return
    raise RuntimeError(automation_error_message(answered))


_AE_CODE_RE = re.compile(r"\((-1743|-1744|-1712)\)")


def automation_error_from_exception(exc: BaseException):
    """Map a photoscript/AppleScript failure caused by missing Automation
    permission to the explanatory message; None for anything else. -1743 is
    definitive; -1744/-1712 (or an opaque failure) count only when a
    non-prompting status check confirms permission is not granted."""
    seen = 0
    cur = exc
    code = None
    while cur is not None and seen < 8:
        number = getattr(cur, "number", None)
        if isinstance(number, int) and number in (
            AE_EVENT_NOT_PERMITTED,
            AE_WOULD_REQUIRE_CONSENT,
            AE_TIMEOUT,
        ):
            code = number
            break
        m = _AE_CODE_RE.search(str(cur))
        if m:
            code = int(m.group(1))
            break
        if "Not authorized to send Apple events" in str(cur):
            code = AE_EVENT_NOT_PERMITTED
            break
        cur = cur.__cause__ or cur.__context__
        seen += 1
    if code is None:
        return None
    if code == AE_EVENT_NOT_PERMITTED:
        return automation_error_message(code)
    status = _ae_permission(ask=False)
    if status in (AE_EVENT_NOT_PERMITTED, AE_WOULD_REQUIRE_CONSENT):
        return automation_error_message(status)
    return None


def _automation_status_main(argv: list[str]) -> int:
    """`photos_reader.py automation-status [--request]` — stdlib-only.
    Without --request it never prompts (doctor's probe). --request asks macOS
    for consent, which shows the one-time prompt when this process is able to
    (see docs/AUTOMATION-PERMISSION.md)."""
    if "--request" in argv:
        code = _ae_permission(ask=True)
        payload = automation_status_payload()
        payload["requested"] = True
        payload["requestCode"] = code
    else:
        payload = automation_status_payload()
    print(json.dumps(payload))
    return 0


if __name__ == "__main__" and sys.argv[1:2] == ["automation-status"]:
    sys.exit(_automation_status_main(sys.argv[2:]))


def _photokit_enabled() -> bool:
    return os.environ.get("APPLE_PHOTOS_MCP_ENABLE_PHOTOKIT") == "1"


def _photokit_helper() -> Path | None:
    default = Path.home() / "Applications" / "Apple Photos MCP PhotoKit.app"
    app = Path(os.environ.get("APPLE_PHOTOS_MCP_PHOTOKIT_APP") or default).expanduser()
    if not (app / "Contents" / "MacOS" / "PhotoKitExport").is_file():
        return None
    try:
        with (app / "Contents" / "Info.plist").open("rb") as info:
            bundle = plistlib.load(info)
        if isinstance(bundle, dict) and (
            bundle.get("CFBundleIdentifier") == "org.applephotosmcp.photokit-export"
            and bundle.get("CFBundleExecutable") == "PhotoKitExport"
            and bundle.get("ApplePhotosMCPPhotoKitProtocol") == 2
        ):
            return app.resolve()
    except (OSError, plistlib.InvalidFileException, ValueError):
        pass
    return None


@lru_cache(maxsize=1)
def _photokit_temp_root() -> Path:
    root = subprocess.check_output(
        ["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], text=True, timeout=2
    ).strip()
    if not root or not Path(root).is_absolute():
        raise RuntimeError("PhotoKit's per-user temporary directory is unavailable")
    return Path(root).resolve()


def _photokit_stage():
    return tempfile.TemporaryDirectory(prefix="apple-photos-photokit-", dir=_photokit_temp_root())


def _call_photokit(app: Path, operation: str, work: Path, args=(), *, timeout: float) -> dict:
    receipt = work / "result.json"
    # Launch through LaunchServices so the signed helper owns its Photos grant.
    process = subprocess.run(
        ["/usr/bin/open", "-g", "-n", "-W", "-a", str(app), "--args",
         operation, str(work), *args],
        capture_output=True, timeout=timeout,
    )
    # The helper can exit after writing a timed-out receipt. In either case the
    # receipt, not LaunchServices' process status, describes the Photos request.
    if not receipt.is_file() or receipt.is_symlink():
        raise RuntimeError(f"PhotoKit helper did not respond (launch status {process.returncode})")
    return json.loads(receipt.read_text())


def _photokit_status() -> dict:
    payload = {"enabled": _photokit_enabled(), "built": False, "authorization": "unknown"}
    helper = _photokit_helper()
    if helper:
        payload["built"] = True
        try:
            with _photokit_stage() as work:
                payload["authorization"] = _call_photokit(
                    helper, "status", Path(work), timeout=8
                )["status"]
        except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError):
            pass
    return payload


if __name__ == "__main__" and sys.argv[1:2] == ["photokit-status"]:
    print(json.dumps(_photokit_status()))
    sys.exit(0)


try:
    import bitmath
    import osxphotos
    from osxphotos import PhotosDB, QueryOptions
except ImportError:
    print(json.dumps({
        "error": (
            "osxphotos not installed. Install it with: pip3 install osxphotos "
            "(requires Python >= 3.11; stock macOS ships 3.9 — "
            "brew install python@3.12), or run scripts/setup.sh from a repo "
            "checkout. Run the doctor tool to diagnose, or see "
            "https://github.com/sweetrb/apple-photos-mcp#troubleshooting"
        )
    }))
    sys.exit(1)


# Applied when a query omits --limit, so a filterless query over a huge library
# can't swamp the JSON pipe / MCP response. The true match total is still
# reported as "count" (the page size is "returned").
DEFAULT_QUERY_LIMIT = 500

# Serve-mode protocol version, echoed in the ready handshake line so the Node
# client can refuse to talk to a future incompatible script.
PROTOCOL_VERSION = 1

# Serve mode: at most this many PhotosDB instances stay resident (one per
# library path). A resident PhotosDB for a large library holds hundreds of MB,
# so the cache is deliberately tiny; the Node side's idle timeout bounds how
# long even these live.
MAX_DB_CACHE_ENTRIES = 2


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _parse_date(value: str) -> datetime:
    """Parse an ISO 8601 date or datetime string into a datetime object.

    osxphotos QueryOptions requires real datetime objects for from_date / to_date.
    Accept either a bare date ("2025-06-01") or a full ISO 8601 datetime.
    """
    # datetime.fromisoformat accepts both "YYYY-MM-DD" and full ISO 8601 in 3.11+.
    return datetime.fromisoformat(value)


def _parse_to_date(value: str) -> datetime:
    """Parse the query's to-date upper bound.

    osxphotos treats to_date as an EXCLUSIVE bound (imageDate < to_date), so a
    bare date like "2025-06-30" — which parses to midnight — would silently
    exclude every photo taken ON that day. A bare date therefore rolls forward
    one day, making the named day inclusive (the intuitive reading). A full
    datetime (e.g. "2025-06-30T18:00:00") is passed through unchanged and
    remains a precise exclusive bound.
    """
    dt = _parse_date(value)
    try:
        date.fromisoformat(value)  # succeeds only for a bare date
    except ValueError:
        return dt
    return dt + timedelta(days=1)


_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*$", re.IGNORECASE)
_DURATION_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days", "w": "weeks"}


def _parse_duration(value: str) -> timedelta:
    """Parse a compact duration string ("30d", "24h", "90m", "2w", "45s") into
    a timedelta for QueryOptions.added_in_last."""
    m = _DURATION_RE.match(value)
    if not m:
        raise ValueError(
            f"Invalid duration: {value!r}. Use <number><unit> where unit is "
            "s(econds), m(inutes), h(ours), d(ays), or w(eeks) — e.g. \"7d\", \"24h\"."
        )
    return timedelta(**{_DURATION_UNITS[m.group(2).lower()]: float(m.group(1))})


def _normalize_count(value) -> int:
    """osxphotos may return either an int count or a list of UUIDs depending on version."""
    return value if isinstance(value, int) else len(value)


def _date_sort_key(p) -> float:
    """Timestamp sort key for newest-first ordering; photos without a date sort
    last. timestamp() works for both naive and tz-aware datetimes (naive is
    interpreted as local time), so mixed libraries can't raise a naive/aware
    comparison TypeError."""
    try:
        return p.date.timestamp() if p.date else float("-inf")
    except (OverflowError, OSError, ValueError):
        return float("-inf")


# Per-library-path PhotosDB cache (serve mode). Each entry remembers the
# library's Photos.sqlite path and the mtime observed when the DB was parsed;
# _open_db revalidates the mtime on EVERY call and re-parses on change. The
# staleness witness is deliberately the same file the Node-side metadata cache
# stats (<library>/database/Photos.sqlite) so the two layers agree on what
# "changed" means. In one-shot mode the cache is populated but the process
# exits after one command, so it has no effect.
_db_cache: dict[str, dict] = {}

# Whether the most recent _open_db call was served from the cache — reported
# in serve-mode response envelopes as "dbCached" so the reuse is observable.
_db_cache_hit = False

# Whether the most recent _open_db call served a STALE parse while a refresh
# ran in the background — reported as "dbStale" so callers can tell that a
# result may predate a just-completed import.
_db_stale = False

# Opt-in (serve mode): when set, a cache entry whose library changed is served
# ANYWAY and re-parsed on a background thread, instead of blocking the caller
# for the length of a full PhotosDB parse. Off by default — enabling it trades
# freshness for latency, which only pays on libraries big enough for the parse
# to dominate. On a 15 GB Photos.sqlite a cold parse costs minutes; on a small
# library it is imperceptible and this flag is not worth setting.
#
# Cost: during a refresh TWO PhotosDB instances are resident for that library,
# so peak memory is roughly double MAX_DB_CACHE_ENTRIES' worth.
STALE_WHILE_REVALIDATE = os.environ.get("APPLE_PHOTOS_MCP_STALE_WHILE_REVALIDATE") == "1"

# Guards _db_cache, _db_refreshing and _db_write_epoch: the serve loop reads
# them on the request thread while refresh threads mutate them.
_db_lock = threading.RLock()

# Library keys with a background re-parse already in flight, so concurrent
# requests coalesce onto one refresh instead of spawning a thread per call.
_db_refreshing: set[str] = set()

# Bumped by _mark_library_written() every time a write tool invalidates the
# cache. A refresh thread that started before a write landed snapshots this
# alongside the target mtime; if it doesn't match at store time, the write
# happened while the (possibly minutes-long) parse was running, so the parse
# already predates it and must not be cached as fresh — see _store_db.
_db_write_epoch = 0

# Progress sink: None in one-shot mode; serve mode points it at a function
# that writes an {"id", "type": "progress", ...} line for the current request.
_progress_sink = None


def _emit_progress(**payload) -> None:
    if _progress_sink is not None:
        _progress_sink(payload)


def _library_cache_key(library: str | None) -> str:
    if library:
        return str(Path(library).expanduser().resolve())
    return ""


def _sqlite_mtime(sqlite_path: Path | None) -> tuple | None:
    """Staleness witness for a library: (Photos.sqlite mtime, WAL mtime, WAL size).

    Photos commits through SQLite WAL, so new writes land in Photos.sqlite-wal
    and the main file's mtime stays put until a checkpoint — which a long-held
    reader snapshot in photolibraryd can postpone for days. The WAL's mtime
    and size move on every commit. The main file stays in the tuple because a
    checkpoint/restart changes it. A missing WAL is a valid state (None parts);
    only an unstatable main file makes the witness unavailable."""
    if sqlite_path is None:
        return None
    try:
        main_mtime = sqlite_path.stat().st_mtime
    except OSError:
        return None
    try:
        wal = sqlite_path.with_name(sqlite_path.name + "-wal").stat()
        wal_part = (wal.st_mtime, wal.st_size)
    except OSError:
        wal_part = (None, None)
    return (main_mtime, *wal_part)


def _parse_db(library: str | None) -> PhotosDB:
    """Construct a PhotosDB. This is the expensive call the cache exists to
    amortize — minutes on a large library."""
    if library:
        path = Path(library).expanduser().resolve()
        return PhotosDB(dbfile=str(path))
    try:
        return PhotosDB()
    except FileNotFoundError:
        # osxphotos finds the default library through Photos.app's "last
        # opened" plist, which some hosts are not allowed to read (#158). The
        # system library is recorded elsewhere, so try that before giving up.
        from osxphotos.utils import get_system_library_path

        system_library = get_system_library_path()
        if not system_library:
            raise
        return PhotosDB(dbfile=str(Path(system_library).expanduser().resolve()))


def _store_db(
    key: str,
    db: PhotosDB,
    snapshot_mtime: tuple | None = None,
    snapshot_epoch: int | None = None,
) -> bool:
    """Record a freshly parsed db against the mtime of its staleness witness.
    Caller must hold _db_lock. Caches only when the witness is statable;
    otherwise caching quietly stays out of the way (mirrors the Node-side
    cache's behavior).

    snapshot_mtime/snapshot_epoch, when given, are the witness mtime and
    _db_write_epoch observed right BEFORE _parse_db was called for this
    result — there was a prior cache entry to compare against (the cold-start
    case, nothing yet to race with, passes None/None and always stores).
    _parse_db can run for minutes under SWR, so re-statting the witness only
    AFTER the parse (the pre-fix behavior) silently absorbs anything that
    changed during that window: a mutation landing mid-parse gets its mtime
    attached to a parse that predates it, reading as fully fresh. Comparing
    against the pre-parse snapshot instead catches that — either the witness
    moved again mid-parse, or an explicit write (_mark_library_written) fired
    and bumped the epoch — and refuses to store, since this result already
    predates whatever happened. Returns whether it was stored as fresh."""
    if snapshot_epoch is not None and snapshot_epoch != _db_write_epoch:
        return False
    library_path = db.library_path
    sqlite_path = Path(library_path) / "database" / "Photos.sqlite" if library_path else None
    current_mtime = _sqlite_mtime(sqlite_path)
    if current_mtime is None:
        return False
    if snapshot_mtime is not None and current_mtime != snapshot_mtime:
        return False
    _db_cache[key] = {"db": db, "sqlite": sqlite_path, "mtime": current_mtime}
    while len(_db_cache) > MAX_DB_CACHE_ENTRIES:
        _db_cache.pop(next(iter(_db_cache)))
    return True


def _refresh_db_async(
    library: str | None, key: str, snapshot_mtime: tuple | None, snapshot_epoch: int
) -> None:
    """Re-parse in the background and swap the result in. Failures leave the
    stale entry in place: a library that is mid-write (or briefly unreadable)
    should degrade to serving the last good parse, not to an error, and the
    next request retries.

    snapshot_mtime/snapshot_epoch are captured by the caller (still holding
    _db_lock) right before this refresh started, so _store_db can tell
    whether the library changed again — or was explicitly invalidated by
    _mark_library_written — while this parse was running. If _store_db
    refuses to store for that reason, chain straight into another refresh
    when there's still a live entry to build on (a bare mtime race under
    continuous writes): otherwise the doubly-stale result would just sit
    there until some future caller happens to notice and kick one off. A
    write-triggered refusal has no entry to chain from — _mark_library_written
    already cleared _db_cache — so the next request starts a clean parse."""
    try:
        db = _parse_db(library)
    except Exception:  # noqa: BLE001 - background thread must not escalate
        with _db_lock:
            _db_refreshing.discard(key)
        return

    with _db_lock:
        stored = _store_db(key, db, snapshot_mtime, snapshot_epoch)
        _db_refreshing.discard(key)
        if not stored:
            entry = _db_cache.get(key)
            if entry is not None and key not in _db_refreshing:
                next_mtime = _sqlite_mtime(entry["sqlite"])
                if next_mtime is not None:
                    _db_refreshing.add(key)
                    threading.Thread(
                        target=_refresh_db_async,
                        args=(library, key, next_mtime, _db_write_epoch),
                        name="photosdb-refresh",
                        daemon=True,
                    ).start()


def _open_db(library: str | None) -> PhotosDB:
    """Open the Photos library (None = system default), reusing a cached
    PhotosDB when the library's Photos.sqlite / Photos.sqlite-wal witness is unchanged.

    With STALE_WHILE_REVALIDATE, a changed library serves the previous parse
    immediately and refreshes on a background thread; without it (the default)
    the caller blocks for a full re-parse, as before."""
    global _db_cache_hit, _db_stale
    key = _library_cache_key(library)

    snapshot_mtime: tuple | None = None
    snapshot_epoch: int | None = None

    with _db_lock:
        entry = _db_cache.get(key)
        if entry is not None:
            mtime = _sqlite_mtime(entry["sqlite"])
            if mtime is not None and mtime == entry["mtime"]:
                _db_cache_hit = True
                _db_stale = False
                return entry["db"]
            if STALE_WHILE_REVALIDATE and mtime is not None:
                # Library changed. Hand back the stale parse now and re-parse
                # behind it; an unstatable witness falls through to the
                # blocking path, since there is nothing to revalidate against.
                # Snapshot the witness mtime and write epoch BEFORE the parse
                # starts (mtime is exactly the value that just proved this
                # entry stale — reuse it) so _store_db can tell, once the
                # parse finally finishes, whether either moved again while it
                # was running rather than trusting a stat taken afterward.
                _db_cache_hit = True
                _db_stale = True
                if key not in _db_refreshing:
                    _db_refreshing.add(key)
                    threading.Thread(
                        target=_refresh_db_async,
                        args=(library, key, mtime, _db_write_epoch),
                        name="photosdb-refresh",
                        daemon=True,
                    ).start()
                return entry["db"]
            # Library changed (or became unstatable) — drop and re-parse,
            # snapshotting the witness first for the same reason as above.
            snapshot_mtime = mtime
            snapshot_epoch = _db_write_epoch
            del _db_cache[key]

    _db_cache_hit = False
    _db_stale = False
    db = _parse_db(library)
    with _db_lock:
        _store_db(key, db, snapshot_mtime, snapshot_epoch)
    return db


def _photo_summary(p) -> dict:
    """Lightweight projection of a PhotoInfo for list responses."""
    return {
        "uuid": p.uuid,
        "filename": p.original_filename,
        "date": p.date.isoformat() if p.date else None,
        "title": p.title,
        "favorite": p.favorite,
        "hidden": p.hidden,
        "isMissing": p.ismissing,
        "isPhoto": p.isphoto,
        "isMovie": p.ismovie,
        "width": p.width,
        "height": p.height,
        "albums": list(p.albums),
        "keywords": list(p.keywords),
        "persons": list(p.persons),
    }


def _exif(p) -> dict | None:
    """Project PhotoInfo.exif_info (camera/lens/exposure data Photos captured
    at import) into a JSON-friendly dict; None when Photos recorded no EXIF
    (e.g. manufacturer-app uploads, scans)."""
    try:
        e = p.exif_info
    except Exception:  # noqa: BLE001 - EXIF must never break a detail response
        return None
    if e is None:
        return None
    return {
        "cameraMake": e.camera_make,
        "cameraModel": e.camera_model,
        "lensModel": e.lens_model,
        "iso": e.iso,
        "aperture": e.aperture,
        "shutterSpeed": e.shutter_speed,
        "focalLength": e.focal_length,
        "exposureBias": e.exposure_bias,
        "flashFired": e.flash_fired,
        "duration": e.duration,
        "fps": e.fps,
        "codec": e.codec,
    }


def _score_overall(p) -> float | None:
    """Photos' computed overall aesthetic score (0..1), or None when the
    library version predates ScoreInfo or no score was computed. Reads the
    eagerly-parsed score table — a dict lookup, never extra I/O."""
    try:
        s = p.score
        return None if s is None else s.overall
    except Exception:  # noqa: BLE001 - ML fields must never break a response
        return None


def _detected_text_field(p) -> list[str] | None:
    """Text Photos' own OCR indexed for this photo (SearchInfo.detected_text —
    the PRE-COMPUTED index parsed at library load, not a live Vision pass).
    None when search info is unavailable (Photos <= 4 / no analysis yet);
    [] when analyzed but no text was found (also all macOS < 13)."""
    try:
        si = p.search_info
        if si is None:
            return None
        return list(si.detected_text)
    except Exception:  # noqa: BLE001
        return None


def _shared_comments(p) -> list[dict]:
    """iCloud shared-album comments on this photo ([] for non-shared assets)."""
    try:
        return [
            {
                "user": c.user,
                "text": c.text,
                "date": c.datetime.isoformat() if c.datetime else None,
                "isMine": c.ismine,
            }
            for c in (p.comments or [])
        ]
    except Exception:  # noqa: BLE001 - social data must never break a response
        return []


def _shared_likes(p) -> list[dict]:
    """iCloud shared-album likes on this photo ([] for non-shared assets)."""
    try:
        return [
            {
                "user": like.user,
                "date": like.datetime.isoformat() if like.datetime else None,
                "isMine": like.ismine,
            }
            for like in (p.likes or [])
        ]
    except Exception:  # noqa: BLE001
        return []


def _shared_owner(p) -> str | None:
    """Owner name for a shared-album photo, None otherwise."""
    try:
        return p.owner
    except Exception:  # noqa: BLE001
        return None


def _burst_siblings(p) -> list[dict]:
    """The OTHER frames of this photo's burst set ([] when not a burst)."""
    try:
        return [
            {
                "uuid": b.uuid,
                "filename": b.original_filename,
                "date": b.date.isoformat() if b.date else None,
            }
            for b in p.burst_photos
        ]
    except Exception:  # noqa: BLE001
        return []


def _parse_near(value: str) -> tuple[float, float, float]:
    """Parse and validate the query's near filter: "lat,lon,radiusKm"."""
    parts = [s.strip() for s in value.split(",")]
    if len(parts) != 3:
        raise ValueError(
            f'Invalid near filter: {value!r}. Use "lat,lon,radiusKm" — '
            'e.g. "46.5,-87.4,5".'
        )
    try:
        lat, lon, radius_km = (float(s) for s in parts)
    except ValueError:
        raise ValueError(
            f"Invalid near filter: {value!r}. All three parts must be numbers."
        ) from None
    if not -90.0 <= lat <= 90.0:
        raise ValueError(f"near latitude out of range [-90, 90]: {lat}")
    if not -180.0 <= lon <= 180.0:
        raise ValueError(f"near longitude out of range [-180, 180]: {lon}")
    if not 0.0 < radius_km <= 40075.0:
        raise ValueError(f"near radiusKm must be > 0 and <= 40075: {radius_km}")
    return lat, lon, radius_km


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in km between two WGS-84 points."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return 2 * 6371.0088 * math.asin(math.sqrt(a))


def _photo_detail(p) -> dict:
    """Full projection of a PhotoInfo for detail responses."""
    place = p.place
    location = None
    if p.latitude is not None and p.longitude is not None:
        location = {"latitude": p.latitude, "longitude": p.longitude}
    return {
        "uuid": p.uuid,
        "filename": p.original_filename,
        "currentFilename": p.filename,
        "date": p.date.isoformat() if p.date else None,
        "dateAdded": p.date_added.isoformat() if p.date_added else None,
        "dateModified": p.date_modified.isoformat() if p.date_modified else None,
        "title": p.title,
        "description": p.description,
        "favorite": p.favorite,
        "hidden": p.hidden,
        "isMissing": p.ismissing,
        "isPhoto": p.isphoto,
        "isMovie": p.ismovie,
        "isHDR": p.hdr,
        "isLive": p.live_photo,
        "isScreenshot": p.screenshot,
        "isSelfie": p.selfie,
        "isPanorama": p.panorama,
        "isPortrait": p.portrait,
        "isSlowMo": p.slow_mo,
        "isTimeLapse": p.time_lapse,
        "isBurst": p.burst,
        "isRaw": p.israw,
        "isEdited": p.hasadjustments,
        "width": p.width,
        "height": p.height,
        "originalWidth": p.original_width,
        "originalHeight": p.original_height,
        "uti": p.uti,
        "uti_original": p.uti_original,
        "originalFilesize": p.original_filesize,
        "path": p.path,
        "pathEdited": p.path_edited,
        "pathRaw": p.path_raw,
        "pathLivePhoto": p.path_live_photo,
        "albums": list(p.albums),
        "keywords": list(p.keywords),
        "persons": list(p.persons),
        "labels": list(p.labels),
        "location": location,
        "place": {
            "name": place.name if place else None,
            "country": place.country_code if place else None,
        } if place else None,
        "exif": _exif(p),
        # Photos' ML intelligence (macOS-version dependent, null-graceful):
        "score": _score_overall(p),
        "detectedText": _detected_text_field(p),
        # iCloud shared-album social data (owner/comments/likes are only ever
        # populated for shared assets; [] / null otherwise):
        "owner": _shared_owner(p),
        "comments": _shared_comments(p),
        "likes": _shared_likes(p),
    }


def _query_options(args) -> QueryOptions:
    """Build an osxphotos QueryOptions from CLI args."""
    kwargs: dict = {}
    if args.uuid:
        kwargs["uuid"] = args.uuid
    if args.album:
        kwargs["album"] = args.album
    if args.keyword:
        kwargs["keyword"] = args.keyword
    if args.person:
        kwargs["person"] = args.person
    if args.from_date:
        kwargs["from_date"] = _parse_date(args.from_date)
    if args.to_date:
        kwargs["to_date"] = _parse_to_date(args.to_date)
    if args.favorite:
        kwargs["favorite"] = True
    if args.not_favorite:
        kwargs["not_favorite"] = True
    # Privacy contract: hidden photos are EXCLUDED unless explicitly requested
    # with --hidden. (osxphotos includes hidden photos when neither flag is
    # set, so not_hidden must be the active default. hidden/not_hidden are a
    # mutually-exclusive pair in QueryOptions — never set both.)
    if args.hidden:
        kwargs["hidden"] = True
    else:
        kwargs["not_hidden"] = True
    if args.movies and not args.photos:
        kwargs["movies"] = True
        kwargs["photos"] = False
    elif args.photos and not args.movies:
        kwargs["photos"] = True
        kwargs["movies"] = False
    if args.title:
        kwargs["title"] = [args.title]
    if args.description:
        kwargs["description"] = [args.description]
    # --- import-date window (date_added, not the photo's taken date) ---
    if args.added_after:
        kwargs["added_after"] = _parse_date(args.added_after)
    if args.added_before:
        # Same bare-date convenience as --to-date: a bare date rolls forward a
        # day so the named day is included in the (exclusive) upper bound.
        kwargs["added_before"] = _parse_to_date(args.added_before)
    if args.added_in_last:
        kwargs["added_in_last"] = _parse_duration(args.added_in_last)
    # --- content/organization filters ---
    if args.label:
        kwargs["label"] = args.label
    if args.folder:
        kwargs["folder"] = args.folder
    if args.place:
        kwargs["place"] = args.place
    if args.has_location:
        kwargs["location"] = True
    elif args.no_location:
        kwargs["no_location"] = True
    if args.year:
        kwargs["year"] = args.year
    if args.min_size is not None:
        kwargs["min_size"] = bitmath.Byte(args.min_size)
    if args.max_size is not None:
        kwargs["max_size"] = bitmath.Byte(args.max_size)
    if args.no_keyword:
        kwargs["no_keyword"] = True
    if args.burst:
        kwargs["burst"] = True
    # --- media-type flags (one-sided: True filters to only that type) ---
    for flag in (
        "screenshot",
        "screen_recording",
        "selfie",
        "panorama",
        "live",
        "portrait",
        "time_lapse",
        "slow_mo",
    ):
        if getattr(args, flag):
            kwargs[flag] = True
    return QueryOptions(**kwargs)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_health(args):
    """Verify that osxphotos can open the library."""
    db = _open_db(args.library)
    return {
        "ok": True,
        "osxphotosVersion": osxphotos.__version__,
        "libraryPath": db.library_path,
        "photoCount": len(db.photos(intrash=False)),
    }


def cmd_library_info(args):
    """High-level stats about the Photos library."""
    db = _open_db(args.library)
    photos = db.photos(intrash=False)
    return {
        "libraryPath": db.library_path,
        "dbVersion": db.db_version,
        "photosVersion": db.photos_version,
        "photoCount": sum(1 for p in photos if p.isphoto),
        "movieCount": sum(1 for p in photos if p.ismovie),
        "totalCount": len(photos),
        "albumCount": len(db.albums),
        "folderCount": len(db.folders),
        "keywordCount": len(db.keywords),
        "personCount": len(db.persons),
    }


def cmd_query(args):
    """Run a query against the library and return matching photos."""
    db = _open_db(args.library)
    options = _query_options(args)
    photos = db.query(options)

    # --- post-filters (no QueryOptions equivalent) — applied BEFORE the total
    # count and the limit slice, so `count` reflects what actually matched and
    # they compose (AND) with every QueryOptions filter above. ---
    if args.near:
        lat, lon, radius_km = _parse_near(args.near)
        photos = [
            p
            for p in photos
            if p.latitude is not None
            and p.longitude is not None
            and _haversine_km(lat, lon, p.latitude, p.longitude) <= radius_km
        ]
    if args.min_score is not None:
        if not 0.0 <= args.min_score <= 1.0:
            raise ValueError(f"min-score must be between 0 and 1: {args.min_score}")
        kept = []
        for p in photos:
            score = _score_overall(p)
            if score is not None and score >= args.min_score:
                kept.append(p)
        photos = kept  # photos without a computed score never match
    if args.detected_text:
        needle = args.detected_text.lower()
        kept = []
        for p in photos:
            texts = _detected_text_field(p)
            if texts and needle in " ".join(texts).lower():
                kept.append(p)
        photos = kept  # photos without indexed text never match

    # db.query() returns lightweight PhotoInfo handles; the expensive work is the
    # per-photo property access in _photo_summary (albums/keywords/persons/etc.).
    # Slice to the limit *before* projecting so large libraries don't pay the
    # full-projection cost for a small page. The total match count is captured
    # BEFORE the slice so callers can tell when results were truncated; when no
    # limit is given, DEFAULT_QUERY_LIMIT applies.
    total = len(photos)
    if args.newest_first:
        # Sort BEFORE the limit slice so limit means "the N most recent
        # matches" instead of "N in database order".
        photos = sorted(photos, key=_date_sort_key, reverse=True)
    limit = args.limit if args.limit and args.limit > 0 else DEFAULT_QUERY_LIMIT
    page = photos[:limit]

    return {
        "count": total,
        "returned": len(page),
        "photos": [_photo_summary(p) for p in page],
    }


def cmd_get_photo(args):
    """Get full details for one photo by UUID, including photos in the trash."""
    db = _open_db(args.library)
    # PhotosDB.photos accepts intrash as a strict bool — query the live library
    # first, then fall back to the trash so a single get-photo call works either way.
    matches = db.photos(uuid=[args.uuid], intrash=False) or db.photos(
        uuid=[args.uuid], intrash=True
    )
    if not matches:
        return {"error": f"Photo not found: {args.uuid}"}
    detail = _photo_detail(matches[0])
    if args.burst_photos:
        # Opt-in burst expansion: the OTHER frames of this burst set
        # ([] when the photo is not a burst member).
        detail["burstPhotos"] = _burst_siblings(matches[0])
    return {"photo": detail}


def cmd_get_photos(args):
    """Get full details for a batch of photos by UUID in ONE library pass —
    the batch equivalent of get-photo (same per-photo shape, same trash
    fallback). Unknown UUIDs are reported in notFound rather than erroring."""
    db = _open_db(args.library)
    requested = list(dict.fromkeys(args.uuid))  # dedupe, preserve caller order
    found = {p.uuid: p for p in db.photos(uuid=requested, intrash=False)}
    missing = [u for u in requested if u not in found]
    if missing:
        for p in db.photos(uuid=missing, intrash=True):
            found[p.uuid] = p
    photos = [_photo_detail(found[u]) for u in requested if u in found]
    not_found = [u for u in requested if u not in found]
    return {"count": len(photos), "photos": photos, "notFound": not_found}


# --- get-thumbnail helpers -------------------------------------------------

# Refuse to base64 anything bigger than this — a thumbnail response must stay
# a small fraction of the MCP transport/window, and every Photos-generated
# derivative is far below it. (Original-file fallbacks are downscaled first.)
MAX_THUMBNAIL_BYTES = 8 * 1024 * 1024

DEFAULT_THUMBNAIL_MIN_SIZE = 360

# MIME types MCP clients can actually render inline. HEIC deliberately absent:
# Photos' derivatives are JPEG in practice, and anything else is converted.
_RENDERABLE_MIME = {"image/jpeg", "image/png", "image/gif", "image/webp"}

_EXT_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
}


def _image_dims(path: str) -> tuple[int, int] | None:
    """(width, height) via a pure-Python header sniff for JPEG/PNG/GIF —
    covers every Photos-generated derivative (they are JPEG in practice).
    Returns None for anything unrecognized rather than guessing."""
    try:
        with open(path, "rb") as f:
            head = f.read(26)
            if head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
                return (
                    int.from_bytes(head[16:20], "big"),
                    int.from_bytes(head[20:24], "big"),
                )
            if head[:4] in (b"GIF8",):
                return (
                    int.from_bytes(head[6:8], "little"),
                    int.from_bytes(head[8:10], "little"),
                )
            if head[:2] != b"\xff\xd8":
                return None
            # JPEG: walk the marker chain to the first SOFn frame header.
            f.seek(2)
            while True:
                b = f.read(1)
                if not b:
                    return None
                if b[0] != 0xFF:
                    continue
                code = 0xFF
                while code == 0xFF:
                    nxt = f.read(1)
                    if not nxt:
                        return None
                    code = nxt[0]
                if code in (0x01,) or 0xD0 <= code <= 0xD9:
                    continue  # standalone markers carry no length
                ln = int.from_bytes(f.read(2), "big")
                if ln < 2:
                    return None
                if 0xC0 <= code <= 0xCF and code not in (0xC4, 0xC8, 0xCC):
                    body = f.read(5)
                    if len(body) < 5:
                        return None
                    return (
                        int.from_bytes(body[3:5], "big"),
                        int.from_bytes(body[1:3], "big"),
                    )
                f.seek(ln - 2, 1)
    except OSError:
        return None


def _render_jpeg(src: str, max_dim: int) -> str:
    """Downscale/convert any macOS-readable image to a JPEG capped at max_dim
    px on the long edge, via the always-present `sips`. Returns the temp-file
    path (caller unlinks). Used only for fallbacks — HEIC-or-huge originals
    with no usable derivative."""
    tmp = tempfile.NamedTemporaryFile(suffix=".jpeg", delete=False)
    tmp.close()
    try:
        subprocess.run(
            [
                "/usr/bin/sips",
                "-s", "format", "jpeg",
                "--resampleHeightWidthMax", str(max_dim),
                src,
                "--out", tmp.name,
            ],
            check=True,
            capture_output=True,
            timeout=60,
        )
    except Exception as exc:
        Path(tmp.name).unlink(missing_ok=True)
        raise RuntimeError(f"could not render a JPEG thumbnail from {src}: {exc}") from exc
    return tmp.name


def cmd_get_thumbnail(args):
    """Return a small renderable image (base64 JPEG/PNG) for one photo, using
    the preview derivatives Photos has already generated — no export, no
    original-file transfer."""
    db = _open_db(args.library)
    matches = db.photos(uuid=[args.uuid], intrash=False) or db.photos(
        uuid=[args.uuid], intrash=True
    )
    if not matches:
        return {"error": f"Photo not found: {args.uuid}"}
    p = matches[0]
    min_size = args.min_size if args.min_size and args.min_size > 0 else DEFAULT_THUMBNAIL_MIN_SIZE

    # Catalog the image derivatives (skip video derivatives of movies).
    candidates = []
    for d in p.path_derivatives or []:
        mime = _EXT_MIME.get(Path(d).suffix.lower())
        if mime is None:
            continue
        try:
            size = Path(d).stat().st_size
        except OSError:
            continue
        candidates.append({"path": d, "mime": mime, "bytes": size, "dims": _image_dims(d)})

    renderable = [c for c in candidates if c["mime"] in _RENDERABLE_MIME]

    def _read(choice, converted=False):
        data = Path(choice["path"]).read_bytes()
        if len(data) > MAX_THUMBNAIL_BYTES:
            raise RuntimeError(
                f"thumbnail is {len(data)} bytes (cap {MAX_THUMBNAIL_BYTES}); "
                "request a smaller minSize"
            )
        dims = choice["dims"] or _image_dims(choice["path"])
        return {
            "uuid": p.uuid,
            "path": choice["path"] if not converted else (p.path or choice["path"]),
            "width": dims[0] if dims else None,
            "height": dims[1] if dims else None,
            "mimeType": choice["mime"],
            "byteSize": len(data),
            "isDerivative": not converted,
            "base64": base64.b64encode(data).decode("ascii"),
        }

    # Preferred path: the smallest renderable derivative whose long edge
    # meets minSize — the cheapest response that honors the requested detail.
    qualifying = [
        c
        for c in renderable
        if c["dims"] and max(c["dims"]) >= min_size and c["bytes"] <= MAX_THUMBNAIL_BYTES
    ]
    if qualifying:
        return _read(min(qualifying, key=lambda c: max(c["dims"])))

    # Nothing pre-generated meets minSize. Prefer RENDERING a right-sized JPEG
    # (via sips) from a larger local source over returning an undersized
    # thumbnail — an agent that raised minSize to read small text must not
    # silently get a 360px preview. Never upscale: that adds bytes, not detail.
    best_fallback = None
    fallback = [c for c in renderable if c["bytes"] <= MAX_THUMBNAIL_BYTES]
    if fallback:
        best_fallback = max(
            fallback, key=lambda c: (max(c["dims"]) if c["dims"] else 0, c["bytes"])
        )
    have = max(best_fallback["dims"]) if best_fallback and best_fallback["dims"] else 0

    source = None  # a local file plausibly LARGER than the best derivative
    target = min_size
    original_edge = max(p.original_width or 0, p.original_height or 0)
    if not p.ismovie and (p.path or p.path_edited) and original_edge > have:
        source = p.path or p.path_edited
        # Cap at the original's own size so sips never upscales.
        target = min(min_size, original_edge)
    if source is None:
        # A non-renderable derivative (e.g. HEIC): dims unreadable here, but
        # Photos only generates those larger than its thumbnail-size JPEGs.
        non_renderable = [c for c in candidates if c["mime"] not in _RENDERABLE_MIME]
        if non_renderable:
            source = max(non_renderable, key=lambda c: c["bytes"])["path"]
    if source is None and best_fallback is None and not p.ismovie:
        # No derivatives at all — the original/edited file is the only option.
        source = p.path or p.path_edited

    if source is not None:
        try:
            rendered = _render_jpeg(source, target)
        except RuntimeError:
            rendered = None  # sips couldn't read it — settle for the fallback
        if rendered is not None:
            try:
                return _read(
                    {"path": rendered, "mime": "image/jpeg", "bytes": 0, "dims": None},
                    converted=True,
                )
            finally:
                Path(rendered).unlink(missing_ok=True)

    if best_fallback is not None:
        return _read(best_fallback)

    if p.ismovie:
        return {
            "error": (
                f"No image derivative available for movie {args.uuid} — "
                "export it and extract a frame instead."
            )
        }
    return {
        "error": (
            f"No local image available for {args.uuid} (original may be "
            "iCloud-only with no derivatives) — export it first."
        )
    }


# (resource type, version, datastore subtype) in Photos.sqlite. Match full
# resources only: a movie can also have a still preview, and the same asset
# can have several smaller derivatives with their own fingerprints.
_MEDIA_ROLES = {
    (0, 0, 1): "path",
    (1, 0, 1): "path",
    (0, 2, 2): "path_edited",
    (1, 2, 16): "path_edited",
    (4, 0, 17): "path_raw",
    (3, 0, 18): "path_live_photo",
    (3, 2, 19): "path_edited_live_photo",
}


def _resource_fingerprints(db, photos):
    """Read the same read-only snapshot as PhotoInfo, once for the whole library."""
    assets = "ZGENERICASSET" if db.photos_version == 5 else "ZASSET"
    try:
        rows = db.execute(f"""
            SELECT a.ZUUID, r.ZRESOURCETYPE, r.ZVERSION, r.ZDATASTORESUBTYPE, r.ZFINGERPRINT
            FROM ZINTERNALRESOURCE r JOIN {assets} a ON a.Z_PK = r.ZASSET
            WHERE r.ZFINGERPRINT <> '' AND r.ZTRASHEDSTATE = 0
              AND r.ZDATASTORESUBTYPE IN (1, 2, 16, 17, 18, 19)
        """)
    except sqlite3.OperationalError as exc:
        # Older schemas may only expose PhotoInfo.fingerprint and local files.
        if str(exc).startswith(("no such table:", "no such column:")):
            return {}
        raise

    stored = {}
    for uuid, kind, version, subtype, value in rows:
        photo = photos.get(uuid)
        role = _MEDIA_ROLES.get((kind, version, subtype))
        if photo is None or role is None:
            continue
        if kind in (0, 1) and (kind == 1) != photo.ismovie:
            continue
        key = (uuid, role)
        if stored.setdefault(key, value) != value:
            stored[key] = None  # conflicting rows: do not pick one by row order
    return stored


def _media_signature(photo, stored) -> tuple | None:
    """Require the same original, edits and companion media, not just the same still."""
    roles = ["path"]
    if photo.hasadjustments:
        roles.append("path_edited")
    if photo.live_photo:
        roles.append("path_live_photo")
        if photo.hasadjustments:
            roles.append("path_edited_live_photo")
    if photo.has_raw:
        roles.append("path_raw")

    signature = []
    for role in roles:
        value = stored.get((photo.uuid, role))
        if not value and role == "path":
            value = photo.fingerprint
        if not value:
            path = getattr(photo, role)
            if not path:
                return None
            # Use Photos' own algorithm so a local fallback can match a stored
            # iCloud fingerprint. Only load the native framework when needed.
            from osxphotos.fingerprint import fingerprint

            value = fingerprint(path)
            if not value:
                return None
        signature.append((role, value))
    return tuple(signature)


def cmd_find_duplicates(args):
    """osxphotos' duplicate query filters by dates and dimensions, not content."""
    db = _open_db(args.library)
    photos = {}
    for photo in db.photos(intrash=False):
        if photo.uuid in photos:
            continue
        # photos() omits unselected burst frames. Apply visibility to each
        # sibling individually and never count the same UUID twice.
        frames = (photo, *photo.burst_photos) if photo.burst else (photo,)
        for p in frames:
            if not p.intrash and (args.include_hidden or not p.hidden):
                photos[p.uuid] = p

    stored = _resource_fingerprints(db, photos)
    verified = {}
    unverified = 0
    for p in photos.values():
        try:
            signature = _media_signature(p, stored)
        except OSError:
            signature = None
        if signature is None:
            unverified += 1
            continue
        verified.setdefault(signature, []).append(p)

    groups = []
    for members in verified.values():
        if len(members) < 2:
            continue
        members.sort(key=_date_sort_key, reverse=True)
        groups.append(
            {
                "uuids": [m.uuid for m in members],
                "count": len(members),
                "photos": [
                    {
                        "uuid": m.uuid,
                        "filename": m.original_filename,
                        "date": m.date.isoformat() if m.date else None,
                        "size": m.original_filesize,
                        "width": m.width,
                        "height": m.height,
                        "isMovie": m.ismovie,
                        "hidden": m.hidden,
                    }
                    for m in members
                ],
            }
        )

    # Most recently taken first — recent imports (the usual dedupe target)
    # surface at the top.
    groups.sort(key=lambda g: g["photos"][0]["date"] or "", reverse=True)
    total = len(groups)
    limit = args.limit if args.limit and args.limit > 0 else 100
    page = groups[:limit]
    return {
        "groupCount": total, "returned": len(page), "groups": page,
        "unverifiedCount": unverified,
    }


def cmd_list_albums(args):
    """List all albums, including iCloud Shared Albums."""
    db = _open_db(args.library)
    items = []

    def _append(album, is_shared: bool) -> None:
        try:
            folder = list(album.folder_names)
        except Exception:  # noqa: BLE001 - shared albums have no folder path
            folder = []
        items.append({
            "uuid": album.uuid,
            "title": album.title,
            "folder": folder,
            "photoCount": len(album),
            "isShared": is_shared,
        })

    for album in db.album_info:
        _append(album, False)

    # iCloud Shared Albums live in a separate list — AlbumInfo has no "shared"
    # attribute, so they must be enumerated explicitly. Photos <= 4 has no
    # shared-album support (osxphotos warns and returns []).
    try:
        shared_albums = db.album_info_shared
    except Exception:  # noqa: BLE001
        shared_albums = []
    for album in shared_albums:
        _append(album, True)

    return {"count": len(items), "albums": items}


def cmd_list_folders(args):
    """List folders with their nested albums."""
    db = _open_db(args.library)
    items = []
    for folder in db.folder_info:
        items.append({
            "uuid": folder.uuid,
            "title": folder.title,
            "parent": folder.parent.title if folder.parent else None,
            "albumCount": len(folder.album_info),
            "subfolderCount": len(folder.subfolders),
        })
    return {"count": len(items), "folders": items}


def cmd_list_keywords(args):
    """Counts of each keyword."""
    db = _open_db(args.library)
    counts = db.keywords_as_dict
    items = sorted(
        ({"keyword": k, "count": _normalize_count(v)} for k, v in counts.items()),
        key=lambda x: -x["count"],
    )
    if args.limit and args.limit > 0:
        items = items[: args.limit]
    return {"count": len(items), "keywords": items}


def cmd_list_persons(args):
    """List persons (faces) in the library."""
    db = _open_db(args.library)
    counts = db.persons_as_dict
    items = sorted(
        ({"name": k, "count": _normalize_count(v)} for k, v in counts.items()),
        key=lambda x: -x["count"],
    )
    if args.limit and args.limit > 0:
        items = items[: args.limit]
    return {"count": len(items), "persons": items}


def _photokit_for_library(db) -> Path | None:
    helper = _photokit_helper()
    if not helper:
        return None
    from osxphotos.utils import get_system_library_path

    system = get_system_library_path()
    if system and Path(system).resolve() == Path(db.library_path).resolve():
        return helper
    return None


def _shared_live_export_ids(db, photos) -> set[str]:
    shared = {p.uuid for p in photos if p.live_photo and p.shared}
    unresolved = {p.uuid for p in photos if p.live_photo} - shared
    if unresolved:
        # Modern iCloud Shared Album assets can be indexed by UUID without
        # osxphotos' legacy shared flag. Check actual album membership.
        shared.update(
            p.uuid
            for album in db.album_info_shared
            for p in album.photos
            if p.uuid in unresolved
        )
    return shared


# Leave ten minutes of the MCP export timeout for local exports and the reply.
_PHOTOKIT_BATCH_SECONDS = 20 * 60


def _photokit_resource(app: Path, uuid: str, component: str, work: Path, deadline: float) -> Path:
    remaining = deadline - monotonic()
    if remaining < 2:
        raise RuntimeError("PhotoKit batch deadline reached")
    # Give LaunchServices time to return the helper's own timeout receipt.
    request_timeout = min(65.0, remaining - 1)
    try:
        reply = _call_photokit(
            app, "download", work, (uuid, component, "network", str(request_timeout)),
            timeout=min(75.0, remaining),
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("PhotoKit timed out") from exc
    status = reply["status"]
    errors = reply.get("errors", {})
    if status not in ("authorized", "limited"):
        raise RuntimeError(errors.get("request") or f"PhotoKit access is {status}; run doctor")
    name = reply.get("files", {}).get(component)
    if name and Path(name).name == name:
        file = work / name
        if file.is_file() and not file.is_symlink() and file.stat().st_size:
            return file
    raise RuntimeError(errors.get(component) or errors.get("request") or "PhotoKit returned no file")


def _publish_live_component(source: Path, target: Path, overwrite: bool) -> None:
    # Stage on the destination volume so publishing does not expose an
    # incomplete copy. link() refuses to replace an existing destination.
    with tempfile.TemporaryDirectory(prefix=".apple-photos-export-", dir=target.parent) as work:
        pending = Path(work) / target.name
        shutil.copy2(source, pending)
        if overwrite:
            os.replace(pending, target)
            return
        try:
            os.link(pending, target)
        except OSError as exc:
            if exc.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.EPERM):
                raise
            # External volumes such as exFAT can lack hard-link support.
            with pending.open("rb") as source_file, target.open("xb") as output:
                try:
                    shutil.copyfileobj(source_file, output)
                except OSError:
                    target.unlink()
                    raise


_EXPORT_EXISTS = "already exists at destination (pass overwrite=true to replace)"


def _export_shared_live(p, dest: Path, app: Path, overwrite: bool, deadline: float):
    """Export a missing pair or resume an opt-in export after a collision."""
    original = Path(p.original_filename or p.uuid).name
    stem = Path(original).stem
    paths, missing = [], []

    for component, local in (("still", p.path), ("motion", p.path_live_photo)):
        try:
            with (nullcontext() if local else _photokit_stage()) as work:
                source = (
                    Path(local) if local
                    else _photokit_resource(app, p.uuid, component, Path(work), deadline)
                )
                suffix = source.suffix.lower()
                if component == "still" and suffix in (".jpg", ".jpeg"):
                    # osxphotos preserves the original JPEG extension when it
                    # agrees with the bytes. Recognize either JPEG spelling
                    # when resuming an earlier export.
                    if Path(original).suffix.lower() in (".jpg", ".jpeg"):
                        suffix = Path(original).suffix
                    if not overwrite and any((dest / (stem + ext)).exists() for ext in (".jpg", ".jpeg")):
                        raise FileExistsError
                target = dest / (stem + suffix)
                _publish_live_component(source, target, overwrite)
                paths.append(str(target))
        except FileExistsError:
            continue
        except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
            missing.append(f"{component}: {exc}")

    return paths, missing


def cmd_export(args):
    """Export one or more photos to a destination directory."""
    photokit_deadline = monotonic() + _PHOTOKIT_BATCH_SECONDS
    db = _open_db(args.library)
    matches = db.photos(uuid=args.uuid, intrash=False)

    exported: list[str] = []
    skipped: list[dict] = []
    incomplete: list[dict] = []

    # PhotosDB.photos() silently drops UUIDs it doesn't know (and photos in
    # Recently Deleted, since intrash=False). Report every requested UUID that
    # produced no match so exported + skipped always accounts for the request.
    found = {p.uuid for p in matches}
    seen: set[str] = set()
    for u in args.uuid:
        if u not in found and u not in seen:
            seen.add(u)
            skipped.append({"uuid": u, "error": "UUID not found (deleted or in trash)"})

    if not matches:
        return {
            "destination": str(Path(args.dest).expanduser().resolve()),
            "exportedCount": 0,
            "skippedCount": len(skipped),
            "exported": [],
            "skipped": skipped,
            "incomplete": incomplete,
        }

    dest = Path(args.dest).expanduser().resolve()
    dest.mkdir(parents=True, exist_ok=True)
    photokit = (
        _photokit_for_library(db)
        if _photokit_enabled() and args.live and not args.edited and not args.raw
        else None
    )
    shared_live_ids = _shared_live_export_ids(db, matches) if photokit else set()

    def _do_export(p, use_photos_export: bool):
        # increment=False: with overwrite unset, a name collision raises
        # FileExistsError (mapped to a per-UUID skip below) instead of
        # osxphotos' default of silently writing an "IMG_1234 (1).jpg"
        # duplicate — matching the tool's documented "existing files are
        # skipped" contract.
        return p.export(
            str(dest),
            edited=args.edited,
            live_photo=args.live,
            raw_photo=args.raw,
            overwrite=args.overwrite,
            increment=False,
            use_photos_export=use_photos_export,
            timeout=300 if use_photos_export else 120,
        )

    def _unrecoverable_reason(p):
        # Reasons retrying via Photos.app cannot fix. Note: export(edited=True)
        # on a photo without adjustments RAISES ValueError (caught per-photo
        # below), so no edited check belongs here. And raw_photo=True on a
        # photo with no raw component still exports the original, so an empty
        # result only implicates the raw file when the photo actually HAS one
        # — anything else (e.g. an iCloud-only original) must fall through to
        # the Photos.app download fallback.
        if args.raw and p.has_raw and not p.path_raw:
            return "raw component not on disk (Photos.app fallback cannot fetch raw originals)"
        return None

    total = len(matches)
    for i, p in enumerate(matches):
        # Serve mode: one progress line per photo (no-op in one-shot mode).
        # done = photos completed so far; current = the photo being exported.
        _emit_progress(
            done=i, total=total, current=p.original_filename or p.uuid, uuid=p.uuid
        )
        try:
            if photokit and p.uuid in shared_live_ids:
                paths = None
                if p.path and p.path_live_photo:
                    try:
                        paths = _do_export(p, use_photos_export=False)
                    except FileExistsError:
                        # A retry can have a locally cached motion clip and an
                        # existing still. Fill the gap without asking PhotoKit.
                        pass
                if paths is None:
                    paths, missing = _export_shared_live(
                        p, dest, photokit, args.overwrite, photokit_deadline
                    )
                    exported.extend(paths)
                    reason = "; ".join(missing)
                    if reason:
                        incomplete.append({"uuid": p.uuid, "missing": reason})
                    if not paths:
                        skipped.append({"uuid": p.uuid, "error": reason or _EXPORT_EXISTS})
                    continue
            else:
                paths = _do_export(p, use_photos_export=False)
            if not paths:
                unrecoverable = _unrecoverable_reason(p)
                if unrecoverable:
                    skipped.append({"uuid": p.uuid, "error": unrecoverable})
                    continue
                # Original isn't on disk (iCloud-only). Fall back to Photos.app
                # via AppleScript, which downloads the original on demand —
                # same behavior as opening the photo in Photos.
                try:
                    paths = _do_export(p, use_photos_export=True)
                except FileExistsError:
                    raise  # handled by the per-photo FileExistsError below
                except Exception as exc:  # noqa: BLE001
                    skipped.append(
                        {"uuid": p.uuid, "error": f"iCloud download failed: {exc}"}
                    )
                    continue

            if paths:
                exported.extend(paths)
                # osxphotos silently omits a paired video it can't resolve, so
                # judge a live export by what was actually written.
                if (
                    args.live
                    and p.live_photo
                    and not any(Path(x).suffix.lower() in (".mov", ".mp4") for x in paths)
                ):
                    incomplete.append(
                        {"uuid": p.uuid, "missing": "live photo video not exported"}
                    )
            else:
                skipped.append(
                    {
                        "uuid": p.uuid,
                        "error": "original not downloaded from iCloud (download attempt returned no files)",
                    }
                )
        except FileExistsError:
            skipped.append(
                {
                    "uuid": p.uuid,
                    "error": _EXPORT_EXISTS,
                }
            )
        except Exception as exc:  # noqa: BLE001 - report any export failure
            skipped.append({"uuid": p.uuid, "error": str(exc)})

    _emit_progress(done=total, total=total)
    return {
        "destination": str(dest),
        "exportedCount": len(exported),
        "skippedCount": len(skipped),
        "exported": exported,
        "skipped": skipped,
        "incomplete": incomplete,
    }


def cmd_get_selected_photos(args):
    """Query-shaped summaries for the photos currently selected in Photos.app.

    The one photoscript-backed READ command (not gated): it reads the live GUI
    selection over AppleScript, then projects the selected UUIDs through
    osxphotos for the same summary shape query returns. Deliberately refuses
    to LAUNCH Photos — a selection can only exist in an already-open window,
    so a not-running Photos means there is nothing to read. Selection targets
    the library currently open in Photos.app; summaries come from the system
    library, so a just-imported item Photos hasn't checkpointed to SQLite yet
    is reported in notFound (with its filename) rather than dropped."""
    ps = _photoscript(launch_photos=False)
    # The running check MUST precede PhotosLibrary(): the constructor launches
    # Photos and waits for it (photosLibraryWaitForPhotos), which would defeat
    # the never-launch contract — and a freshly launched Photos can restore a
    # STALE selection from its previous session. The raw handler evaluates
    # `application "Photos" is running`, which never launches anything.
    if not _run_script(ps, "photosLibraryIsRunning"):
        raise RuntimeError(
            "Photos.app is not running. Open Photos, select the photos to act "
            "on, then retry — get-selected-photos reads the live GUI selection "
            "and never launches Photos itself."
        )
    lib = ps.PhotosLibrary()
    selection = lib.selection
    if not selection:
        raise RuntimeError(
            "No photos are selected in Photos.app. Select one or more items in "
            "the Photos window (they must be highlighted) and retry. Note: "
            "full-screen/edit view may report an empty selection — use the "
            "grid/moments view."
        )
    uuids = list(dict.fromkeys(p.uuid for p in selection))
    db = _open_db(None)
    found = {p.uuid: p for p in db.photos(uuid=uuids, intrash=False)}
    photos = [_photo_summary(found[u]) for u in uuids if u in found]
    not_found = []
    for sel in selection:
        if sel.uuid in found:
            continue
        try:
            filename = sel.filename
        except Exception:  # noqa: BLE001 - filename is best-effort context
            filename = None
        not_found.append({"uuid": sel.uuid, "filename": filename})
    return {"count": len(photos), "photos": photos, "notFound": not_found}


# ---------------------------------------------------------------------------
# Write commands (photoscript → Photos.app AppleScript) — OPT-IN
# ---------------------------------------------------------------------------
#
# Everything below MODIFIES the user's Photos library and is therefore gated
# behind APPLE_PHOTOS_MCP_ENABLE_WRITES (checked per command, here AND in the
# TS layer). Design invariants:
#
#   - Writes target the library currently open in Photos.app (normally the
#     system library) — AppleScript cannot address any other library, so the
#     write commands deliberately take no --library flag.
#   - Every target is validated first: unknown photo UUIDs / album names come
#     back as clear errors (or per-UUID notFound lists for batches), never as
#     silent no-ops on the wrong object.
#   - Nothing here can DELETE a photo from the library. remove-from-album
#     changes album membership only; there is intentionally no delete command
#     (Photos' AppleScript delete verbs are not exposed as MCP tools).
#   - After any write the resident PhotosDB cache is dropped: Photos commits
#     through SQLite WAL, so the Photos.sqlite mtime the cache revalidates on
#     may not change immediately — trusting it could serve a stale snapshot.

WRITES_ENV = "APPLE_PHOTOS_MCP_ENABLE_WRITES"

# UUID-ish (hex segments and dashes, optional AppleScript "/L0/nnn" suffix) —
# used to decide whether an album reference should try an id lookup first.
_UUID_ISH_RE = re.compile(r"^[0-9A-Fa-f-]+(/L0/\d+)?$")

_photoscript_module = None


def _writes_enabled() -> bool:
    value = os.environ.get(WRITES_ENV, "")
    return value not in ("", "0") and value.lower() != "false"


def _require_writes() -> None:
    if not _writes_enabled():
        raise RuntimeError(
            "Write tools are disabled — apple-photos-mcp is read-only by default. "
            f"Set {WRITES_ENV}=1 in the server's environment (or in "
            "~/Library/Application Support/apple-photos-mcp/config.json) and restart "
            "the MCP server to enable them. Run the doctor tool to see the gate "
            "state, or see "
            "https://github.com/sweetrb/apple-photos-mcp#write-tools-opt-in"
        )


def _photoscript(launch_photos: bool = True):
    """Lazily import photoscript (read-only users never pay for it) and make
    its AppleScript runner safe for MCP use: photoscript's default retry
    policy runs `killall Photos` when an AppleScript call times out — an MCP
    server must NEVER kill the user's Photos.app out from under them, so
    retries are disabled and timeouts surface as plain errors instead.

    Every call also pre-flights macOS Automation permission
    (_ensure_automation) so a denied/unanswerable consent fails fast with the
    real cause. launch_photos=False is for get-selected-photos, which must
    never launch Photos."""
    global _photoscript_module
    if _photoscript_module is None:
        try:
            import photoscript
            from photoscript.script_loader import configure_run_script
        except ImportError as exc:
            raise RuntimeError(
                "photoscript not installed. Install it with: pip3 install photoscript, "
                "or run scripts/setup.sh from a repo checkout (it installs "
                "requirements.txt into ./venv). Run the doctor tool to diagnose, or see "
                "https://github.com/sweetrb/apple-photos-mcp#troubleshooting"
            ) from exc
        configure_run_script(retry_enabled=False)
        _photoscript_module = photoscript
    _ensure_automation(launch_photos)
    return _photoscript_module


def _run_script(ps, name: str, *args):
    """One raw AppleScript call via photoscript's runner. Used where the
    object API would spawn one osascript per photo (Album.photos() constructs
    a Photo — one existence probe each — for every member; albumPhotes/albumAdd
    move the whole id list in a single call) and where the object API has the
    wrong side effect (photosLibraryIsRunning: PhotosLibrary() LAUNCHES Photos
    before its .running property could ever be read). photoscript is
    version-pinned in requirements.txt, so these handler names are stable."""
    return ps.script_loader.run_script(name, *args)


def _mark_library_written() -> None:
    """Drop every resident PhotosDB after a write (see invariants above).

    Must take _db_lock: _open_db/_store_db/_refresh_db_async all mutate
    _db_cache under it, and an unsynchronized clear() here could land between
    a background SWR refresh finishing its parse and storing it — the clear
    would run first, then the refresh's _store_db would re-populate the cache
    with a parse that predates this write, right after the write meant to
    invalidate it. Taking the lock only serializes the two operations, though
    — it can't stop a refresh that's already past this point from storing
    anyway, so the write epoch bump is what actually breaks the race: it
    lets _store_db recognize (via its snapshot_epoch argument) that a write
    landed during its parse and refuse to store regardless of ordering."""
    global _db_write_epoch
    with _db_lock:
        _db_cache.clear()
        _db_write_epoch += 1


def _bare_uuid(media_id: str) -> str:
    """Strip the AppleScript '/L0/nnn' suffix: media-item id → osxphotos UUID."""
    return media_id.split("/")[0]


def _album_payload(album) -> dict:
    return {
        "uuid": album.uuid,
        "name": album.name,
        "path": album.path_str("/"),
    }


def _resolve_album(ps, lib, ref: str):
    """Resolve an album by UUID or name. UUID-looking refs try the id lookup
    first and fall back to a name lookup (an album could be *named* like a
    UUID). Raises with a clear message when nothing matches."""
    if _UUID_ISH_RE.match(ref):
        try:
            return ps.Album(ref)
        except ValueError:
            pass  # not a known album id — fall through to the name lookup
    album = lib.album(ref)
    if album is None:
        raise RuntimeError(
            f"Album not found: {ref!r}. Pass an exact album name or UUID "
            "(see list-albums), or create it with create-album."
        )
    return album


def _raise_if_automation_blocked(exc: BaseException) -> None:
    """photoscript's photoExists swallows EVERY AppleScript error (including
    -1743 "not authorized") and reports False, so Photo() raises
    ValueError("Invalid photo id") for a perfectly valid UUID when macOS
    blocks the Apple Event (#147). Before calling anything "not found",
    re-check Automation permission (non-prompting) and raise the real cause."""
    message = automation_error_from_exception(exc)
    if message is None:
        status = _ae_permission(ask=False)
        if status in (AE_EVENT_NOT_PERMITTED, AE_WOULD_REQUIRE_CONSENT):
            message = automation_error_message(status)
    if message is not None:
        raise RuntimeError(message) from None


def _resolve_photo(ps, uuid: str):
    """One photo by UUID via Photos.app; same message contract as get-photo —
    except that a permission failure is reported as one, never as not-found."""
    try:
        return ps.Photo(uuid)
    except ValueError as exc:
        _raise_if_automation_blocked(exc)
        raise RuntimeError(f"Photo not found: {uuid}") from None


def _resolve_photos(ps, uuids: list[str]) -> tuple[list, list[str]]:
    """Batch photo resolution: (found Photo objects, notFound uuids) — dupes
    collapsed, caller order preserved. The first miss re-checks Automation
    permission (see _raise_if_automation_blocked) so a blocked batch fails
    with the real cause instead of reporting every UUID as notFound."""
    found: list = []
    not_found: list[str] = []
    for u in dict.fromkeys(uuids):
        try:
            found.append(ps.Photo(u))
        except ValueError as exc:
            if not not_found:
                _raise_if_automation_blocked(exc)
            not_found.append(u)
    return found, not_found


def _temp_album_name(lib) -> str:
    """A collision-checked scratch-album name for the remove rebuild."""
    while True:
        candidate = f"apple-photos-mcp-tmp-{uuid4().hex[:12]}"
        if lib.album(candidate) is None:
            return candidate


def _merge_keywords(
    current: list[str], add: list[str], remove: list[str]
) -> tuple[list[str], list[str], list[str]]:
    """UNION semantics for set-keywords: start from the photo's CURRENT
    keywords, drop `remove`, append `add` — never blind-replace, so keywords
    the caller didn't mention are always preserved. Order: survivors keep
    their existing order, additions append in caller order.

    Returns (after, added, removed) where added/removed reflect what actually
    changed (adding an existing keyword or removing an absent one is a no-op).
    """
    remove_set = set(remove)
    after = [k for k in current if k not in remove_set]
    seen = set(after)
    added = []
    for k in add:
        if k not in seen:
            after.append(k)
            seen.add(k)
            added.append(k)
    removed = [k for k in dict.fromkeys(current) if k in remove_set]
    return after, added, removed


def cmd_create_album(args):
    """Create an album (optionally nested in a folder path), or return the
    existing album of that name with created=false — idempotent by design so
    re-running a filing workflow never piles up duplicate albums."""
    _require_writes()
    ps = _photoscript()
    lib = ps.PhotosLibrary()
    try:
        if args.folder:
            # "/"-separated folder path; each segment is created if missing
            # (folder names containing a literal "/" are not addressable).
            path = [seg for seg in args.folder.split("/") if seg.strip()]
            if not path:
                raise RuntimeError("folder must contain at least one folder name")
            folder = lib.make_folders(path)
            existing = folder.album(args.name)
            if existing is not None:
                return {"album": _album_payload(existing), "created": False}
            return {"album": _album_payload(folder.create_album(args.name)), "created": True}
        # No folder: the idempotency check matches an album of that name
        # ANYWHERE in the library (first match), so re-runs find the album
        # even if it was originally created inside a folder.
        existing = lib.album(args.name)
        if existing is not None:
            return {"album": _album_payload(existing), "created": False}
        return {"album": _album_payload(lib.create_album(args.name)), "created": True}
    finally:
        _mark_library_written()


def cmd_add_to_album(args):
    """Add photos (by UUID) to an album. Idempotent: photos already in the
    album are reported in alreadyPresent, not added twice (Photos albums are
    sets). Unknown UUIDs are reported in notFound; the batch fails only when
    NO requested photo exists."""
    _require_writes()
    ps = _photoscript()
    lib = ps.PhotosLibrary()
    try:
        album = _resolve_album(ps, lib, args.album)
        photos, not_found = _resolve_photos(ps, args.uuid)
        if not photos:
            raise RuntimeError(
                "None of the requested photos exist in the library: "
                + ", ".join(not_found)
            )
        members = {_bare_uuid(m) for m in _run_script(ps, "albumPhotes", album.id)}
        to_add = [p for p in photos if p.uuid not in members]
        already = [p.uuid for p in photos if p.uuid in members]
        if to_add:
            # albumAdd verifies membership after adding (retrying internally),
            # so a normal return means every photo really is in the album.
            _run_script(ps, "albumAdd", album.id, [p.id for p in to_add])
        return {
            "album": _album_payload(album),
            "addedCount": len(to_add),
            "added": [p.uuid for p in to_add],
            "alreadyPresent": already,
            "notFound": not_found,
        }
    finally:
        _mark_library_written()


def cmd_remove_from_album(args):
    """Remove photos (by UUID) from an album — NEVER from the library: the
    photos stay in All Photos and every other album.

    Photos' AppleScript dictionary has no remove-from-album verb, so removal
    REBUILDS the album (the same approach photoscript's Album.remove uses,
    implemented here with bulk id calls instead of per-photo objects): create
    a scratch album in the same folder, add every kept photo, delete the
    original, rename. Consequences callers must know: the album's UUID CHANGES
    (albumRecreated=true, previousAlbumUuid reports the old one) and any custom
    manual sort order is lost. When none of the UUIDs are in the album the
    rebuild is skipped entirely (albumRecreated=false)."""
    _require_writes()
    ps = _photoscript()
    lib = ps.PhotosLibrary()
    try:
        album = _resolve_album(ps, lib, args.album)
        requested = list(dict.fromkeys(args.uuid))
        member_ids = _run_script(ps, "albumPhotes", album.id)
        members = {_bare_uuid(m) for m in member_ids}
        to_remove = [u for u in requested if u in members]
        not_in_album = [u for u in requested if u not in members]
        if not to_remove:
            return {
                "album": _album_payload(album),
                "removedCount": 0,
                "removed": [],
                "notInAlbum": not_in_album,
                "albumRecreated": False,
            }

        remove_set = set(to_remove)
        keep_ids = [m for m in member_ids if _bare_uuid(m) not in remove_set]
        previous_uuid = album.uuid
        name = album.name
        new_album = lib.create_album(_temp_album_name(lib), folder=album.parent)
        try:
            if keep_ids:
                _run_script(ps, "albumAdd", new_album.id, keep_ids)
        except Exception:
            # Rebuild failed before anything was destroyed: drop the scratch
            # album and leave the original untouched.
            lib.delete_album(new_album)
            raise
        lib.delete_album(album)
        new_album.name = name
        return {
            "album": _album_payload(new_album),
            "removedCount": len(to_remove),
            "removed": to_remove,
            "notInAlbum": not_in_album,
            "albumRecreated": True,
            "previousAlbumUuid": previous_uuid,
        }
    finally:
        _mark_library_written()


def cmd_set_photo_metadata(args):
    """Set title / description / favorite on one photo. Only the fields passed
    are touched; before/after values are echoed so a caller can revert."""
    _require_writes()
    if args.title is None and args.description is None and args.favorite is None:
        raise RuntimeError(
            "Nothing to update: pass at least one of --title, --description, --favorite"
        )
    ps = _photoscript()
    try:
        photo = _resolve_photo(ps, args.uuid)
        before = {
            "title": photo.title,
            "description": photo.description,
            "favorite": photo.favorite,
        }
        updated = []
        if args.title is not None:
            photo.title = args.title
            updated.append("title")
        if args.description is not None:
            photo.description = args.description
            updated.append("description")
        if args.favorite is not None:
            photo.favorite = args.favorite == "true"
            updated.append("favorite")
        after = {
            "title": photo.title,
            "description": photo.description,
            "favorite": photo.favorite,
        }
        return {"uuid": photo.uuid, "updated": updated, "before": before, "after": after}
    finally:
        _mark_library_written()


def cmd_set_keywords(args):
    """Add/remove keywords on one photo with UNION semantics (_merge_keywords):
    existing keywords the caller didn't mention are always preserved — the
    photoscript setter replaces the whole list, so the merge happens here
    against the photo's live keywords. Echoes before/after for revertability."""
    _require_writes()
    add = args.add or []
    remove = args.remove or []
    if not add and not remove:
        raise RuntimeError("Nothing to do: pass --add and/or --remove")
    overlap = sorted(set(add) & set(remove))
    if overlap:
        raise RuntimeError(
            "Keywords cannot be both added and removed: " + ", ".join(overlap)
        )
    ps = _photoscript()
    try:
        photo = _resolve_photo(ps, args.uuid)
        before = list(photo.keywords)
        after, added, removed = _merge_keywords(before, add, remove)
        changed = after != before
        if changed:
            photo.keywords = after
        return {
            "uuid": photo.uuid,
            "before": before,
            "after": after,
            "added": added,
            "removed": removed,
            "changed": changed,
        }
    finally:
        _mark_library_written()


def cmd_set_photo_date(args):
    """Set or shift one photo's date — DRY RUN unless --apply is passed.

    Exactly one of --date (absolute ISO 8601, interpreted in the Mac's local
    timezone; a timezone-aware datetime is converted to local first) or
    --shift-seconds (relative, may be negative) is required. This rewrites the
    date in the Photos LIBRARY DATABASE only — the same operation as
    Photos.app's "Adjust Date & Time"; the original file's EXIF is never
    touched. Echoes before/after so an applied change can be reverted by
    re-running with --date=<before> --apply."""
    _require_writes()
    if (args.date is None) == (args.shift_seconds is None):
        raise RuntimeError(
            "Pass exactly one of --date (absolute ISO 8601 datetime) or "
            "--shift-seconds (relative shift, negative = earlier)"
        )
    ps = _photoscript()
    photo = _resolve_photo(ps, args.uuid)
    before = photo.date
    if before is None:
        raise RuntimeError(
            f"Photo {args.uuid} has no readable date — cannot compute a shift "
            "or echo a revertible before value"
        )
    if args.date is not None:
        try:
            target = datetime.fromisoformat(args.date)
        except ValueError as exc:
            raise RuntimeError(
                f"Invalid --date (must be ISO 8601, e.g. 2026-05-14T06:32:00): "
                f"{args.date!r}"
            ) from exc
        if target.tzinfo is not None:
            # photoscript takes a timezone-NAIVE local datetime; normalize.
            target = target.astimezone().replace(tzinfo=None)
    else:
        target = before + timedelta(seconds=args.shift_seconds)
    applied = False
    after = target
    if args.apply:
        try:
            photo.date = target
            after = photo.date or target
            applied = True
        finally:
            _mark_library_written()
    return {
        "uuid": photo.uuid,
        "before": before.isoformat(),
        "after": after.isoformat(),
        "shiftSeconds": (target - before).total_seconds(),
        "applied": applied,
        "dryRun": not applied,
    }


def _location_payload(loc) -> dict:
    """photoscript's (lat, lon) tuple (either member None when unset) → JSON."""
    lat, lon = (loc or (None, None))[:2]
    return {"latitude": lat, "longitude": lon}


def _parse_coordinate(value: float, name: str, limit: float) -> float:
    if not math.isfinite(value) or not -limit <= value <= limit:
        raise RuntimeError(f"--{name} must be a number between -{limit:g} and {limit:g}")
    return float(value)


def cmd_set_location(args):
    """Set (or clear) the GPS location of one or more photos — DRY RUN unless
    --apply is passed.

    Either --latitude AND --longitude (decimal degrees, WGS84) or --clear is
    required. Like Photos.app's "Adjust Location", this edits the location
    stored in the Photos LIBRARY only; the original file's EXIF is never
    touched. Photos reverse-geocodes the new coordinates into place names on
    its own schedule. Every target is resolved first (unknown UUIDs come back
    in notFound), and each photo's before/after is echoed so an applied change
    can be reverted (before = null/null → revert with --clear)."""
    _require_writes()
    has_coords = args.latitude is not None or args.longitude is not None
    if args.clear and has_coords:
        raise RuntimeError("Pass either --latitude/--longitude or --clear, not both")
    if not args.clear and (args.latitude is None or args.longitude is None):
        raise RuntimeError(
            "Pass both --latitude and --longitude (decimal degrees), or --clear"
        )
    if args.clear:
        target = None
    else:
        target = (
            _parse_coordinate(args.latitude, "latitude", 90.0),
            _parse_coordinate(args.longitude, "longitude", 180.0),
        )
    ps = _photoscript()
    found, not_found = _resolve_photos(ps, args.uuid)
    if not found:
        raise RuntimeError("No requested photo exists: " + ", ".join(not_found))
    photos: list[dict] = []
    failed: list[dict] = []
    applied = False
    try:
        for photo in found:
            before = _location_payload(photo.location)
            entry = {"uuid": photo.uuid, "before": before}
            if args.apply:
                try:
                    photo.location = target
                    applied = True
                except Exception as exc:  # one bad photo must not hide the rest
                    failed.append({"uuid": photo.uuid, "error": str(exc)})
                    continue
                entry["after"] = _location_payload(photo.location)
            else:
                entry["after"] = _location_payload(target)
            photos.append(entry)
    finally:
        if args.apply:
            _mark_library_written()
    return {
        "latitude": None if target is None else target[0],
        "longitude": None if target is None else target[1],
        "cleared": target is None,
        "applied": applied,
        "dryRun": not args.apply,
        "updatedCount": len(photos) if args.apply else 0,
        "photos": photos,
        "notFound": not_found,
        "failed": failed,
    }


def cmd_import_photos(args):
    """Import files into the Photos library (optionally into an existing album).

    ADDS to the library only — nothing is modified or deleted (and note the
    inverse does not exist: Photos' AppleScript has no photo-delete verb, so
    an import cannot be programmatically undone). Every path is validated
    (absolute, exists, is a file) before anything is imported. With duplicate
    checking on (the default), importing a duplicate makes Photos.app show a
    blocking dialog a human must answer — the call waits on it."""
    _require_writes()
    paths: list[str] = []
    missing: list[str] = []
    not_files: list[str] = []
    for raw in args.path:
        p = Path(raw).expanduser()
        if not p.is_absolute():
            raise RuntimeError(f"Import paths must be absolute: {raw!r}")
        if not p.exists():
            missing.append(str(p))
        elif not p.is_file():
            not_files.append(str(p))
        else:
            paths.append(str(p.resolve()))
    if missing:
        raise RuntimeError("Import path(s) not found: " + ", ".join(missing))
    if not_files:
        raise RuntimeError(
            "Import path(s) are not regular files: " + ", ".join(not_files)
        )
    ps = _photoscript()
    lib = ps.PhotosLibrary()
    try:
        album_obj = None
        album_payload = None
        if args.album:
            # Validate-first: the album must already exist (create-album is the
            # tool for making one) so a typo can't silently file imports nowhere.
            album_obj = _resolve_album(ps, lib, args.album)
            album_payload = _album_payload(album_obj)
        imported = lib.import_photos(
            paths,
            album=album_obj,
            skip_duplicate_check=bool(args.skip_duplicate_check),
        )
        items = []
        for photo in imported:
            try:
                filename = photo.filename
            except Exception:  # noqa: BLE001 - filename is best-effort context
                filename = None
            items.append({"uuid": photo.uuid, "filename": filename})
        result = {
            "requestedCount": len(paths),
            "importedCount": len(items),
            "imported": items,
        }
        if album_payload is not None:
            result["album"] = album_payload
        return result
    finally:
        _mark_library_written()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def _add_library(p: argparse.ArgumentParser) -> None:
    p.add_argument("--library", help="Path to a .photoslibrary (default: system library)")


def _add_query_filters(p: argparse.ArgumentParser) -> None:
    p.add_argument("--uuid", action="append", help="Filter by UUID (repeatable)")
    p.add_argument("--album", action="append", help="Filter by album name (repeatable)")
    p.add_argument("--keyword", action="append", help="Filter by keyword (repeatable)")
    p.add_argument("--person", action="append", help="Filter by person name (repeatable)")
    p.add_argument("--from-date", help="ISO 8601 date lower bound")
    p.add_argument("--to-date", help="ISO 8601 date upper bound")
    p.add_argument("--favorite", action="store_true", help="Only favorites")
    p.add_argument("--not-favorite", action="store_true", help="Exclude favorites")
    p.add_argument("--hidden", action="store_true", help="Only hidden photos")
    p.add_argument("--not-hidden", action="store_true", help="Exclude hidden photos")
    p.add_argument("--photos", action="store_true", help="Include still photos")
    p.add_argument("--movies", action="store_true", help="Include movies")
    p.add_argument("--title", help="Substring match on title")
    p.add_argument("--description", help="Substring match on description")
    p.add_argument("--limit", type=int, help="Max number of results")
    # --- import-date window (QueryOptions added_after/added_before/added_in_last) ---
    p.add_argument("--added-after", help="ISO 8601 lower bound on import date")
    p.add_argument("--added-before", help="ISO 8601 upper bound on import date")
    p.add_argument("--added-in-last", help='Imported within a duration ("7d", "24h")')
    # --- content/organization filters ---
    p.add_argument("--label", action="append", help="Filter by ML label (repeatable)")
    p.add_argument("--folder", action="append", help="Albums in folder (repeatable)")
    p.add_argument("--place", action="append", help="Place-name substring (repeatable)")
    p.add_argument("--has-location", action="store_true", help="Only photos with GPS data")
    p.add_argument("--no-location", action="store_true", help="Only photos without GPS data")
    p.add_argument("--year", action="append", type=int, help="Taken in year (repeatable)")
    p.add_argument("--min-size", type=int, help="Original file size >= bytes")
    p.add_argument("--max-size", type=int, help="Original file size <= bytes")
    p.add_argument("--no-keyword", action="store_true", help="Only photos with no keyword")
    p.add_argument("--burst", action="store_true", help="Only burst photos")
    # --- media-type flags ---
    p.add_argument("--screenshot", action="store_true", help="Only screenshots")
    p.add_argument("--screen-recording", action="store_true", help="Only screen recordings")
    p.add_argument("--selfie", action="store_true", help="Only selfies")
    p.add_argument("--panorama", action="store_true", help="Only panoramas")
    p.add_argument("--live", action="store_true", help="Only live photos")
    p.add_argument("--portrait", action="store_true", help="Only portrait-mode photos")
    p.add_argument("--time-lapse", action="store_true", help="Only time-lapse videos")
    p.add_argument("--slow-mo", action="store_true", help="Only slow-motion videos")
    # --- post-filters (applied after QueryOptions, before count/limit) ---
    p.add_argument(
        "--near",
        help='GPS-radius filter: "lat,lon,radiusKm" (haversine post-filter; '
        "photos without location never match)",
    )
    p.add_argument(
        "--min-score",
        type=float,
        help="Minimum Photos aesthetic score 0..1 (post-filter; photos "
        "without a score never match)",
    )
    p.add_argument(
        "--detected-text",
        help="Case-insensitive substring over Photos' OCR-indexed text "
        "(post-filter; macOS 13+)",
    )
    # --- ordering ---
    p.add_argument(
        "--newest-first",
        action="store_true",
        help="Sort by date descending BEFORE the limit slice (limit = N most recent)",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="photos_reader")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("health")
    _add_library(p)

    p = sub.add_parser("library-info")
    _add_library(p)

    p = sub.add_parser("query")
    _add_library(p)
    _add_query_filters(p)

    p = sub.add_parser("get-photo")
    _add_library(p)
    p.add_argument("--uuid", required=True)
    p.add_argument(
        "--burst-photos",
        action="store_true",
        help="Include the sibling frames of the photo's burst set",
    )

    p = sub.add_parser("get-photos")
    _add_library(p)
    p.add_argument("--uuid", action="append", required=True, help="UUID(s) to fetch (repeatable)")

    p = sub.add_parser("get-thumbnail")
    _add_library(p)
    p.add_argument("--uuid", required=True)
    p.add_argument(
        "--min-size",
        type=int,
        help=f"Smallest acceptable long-edge pixels (default {DEFAULT_THUMBNAIL_MIN_SIZE})",
    )

    p = sub.add_parser("find-duplicates")
    _add_library(p)
    p.add_argument("--limit", type=int, help="Max number of duplicate groups (default 100)")
    p.add_argument("--include-hidden", action="store_true", help="Compare hidden photos too")

    p = sub.add_parser("list-albums")
    _add_library(p)

    p = sub.add_parser("list-folders")
    _add_library(p)

    p = sub.add_parser("list-keywords")
    _add_library(p)
    p.add_argument("--limit", type=int)

    p = sub.add_parser("list-persons")
    _add_library(p)
    p.add_argument("--limit", type=int)

    p = sub.add_parser("export")
    _add_library(p)
    p.add_argument("--uuid", action="append", required=True, help="UUID(s) to export")
    p.add_argument("--dest", required=True, help="Destination directory")
    p.add_argument("--edited", action="store_true", help="Export edited version")
    p.add_argument("--live", action="store_true", help="Include live-photo video")
    p.add_argument("--raw", action="store_true", help="Include raw image")
    p.add_argument("--overwrite", action="store_true", help="Overwrite existing files")

    # photoscript-backed READ (not gated; no --library: the selection lives in
    # the library currently open in Photos.app)
    sub.add_parser("get-selected-photos")

    # --- write commands (gated; no --library: writes always target the
    #     library currently open in Photos.app) ---
    p = sub.add_parser("create-album")
    p.add_argument("--name", required=True, help="Album name")
    p.add_argument(
        "--folder",
        help='Folder path to nest the album under ("A/B"); folders are created as needed',
    )

    p = sub.add_parser("add-to-album")
    p.add_argument("--album", required=True, help="Album name or UUID")
    p.add_argument("--uuid", action="append", required=True, help="Photo UUID(s) to add")

    p = sub.add_parser("remove-from-album")
    p.add_argument("--album", required=True, help="Album name or UUID")
    p.add_argument("--uuid", action="append", required=True, help="Photo UUID(s) to remove")

    p = sub.add_parser("set-photo-metadata")
    p.add_argument("--uuid", required=True, help="Photo UUID")
    p.add_argument("--title", help="New title (empty string clears)")
    p.add_argument("--description", help="New description (empty string clears)")
    p.add_argument("--favorite", choices=["true", "false"], help="Favorite flag")

    p = sub.add_parser("set-keywords")
    p.add_argument("--uuid", required=True, help="Photo UUID")
    p.add_argument("--add", action="append", help="Keyword to add (repeatable)")
    p.add_argument("--remove", action="append", help="Keyword to remove (repeatable)")

    p = sub.add_parser("set-photo-date")
    p.add_argument("--uuid", required=True, help="Photo UUID")
    p.add_argument("--date", help="Absolute new date-time (ISO 8601, local timezone)")
    p.add_argument(
        "--shift-seconds",
        type=float,
        help="Relative shift in seconds (negative = earlier)",
    )
    p.add_argument(
        "--apply",
        action="store_true",
        help="Actually write the new date (default is a dry run)",
    )

    p = sub.add_parser("set-location")
    p.add_argument("--uuid", action="append", required=True, help="Photo UUID(s)")
    p.add_argument("--latitude", type=float, help="Latitude, decimal degrees (-90..90)")
    p.add_argument("--longitude", type=float, help="Longitude, decimal degrees (-180..180)")
    p.add_argument(
        "--clear", action="store_true", help="Remove the location instead of setting one"
    )
    p.add_argument(
        "--apply",
        action="store_true",
        help="Actually write the location (default is a dry run)",
    )

    p = sub.add_parser("import-photos")
    p.add_argument(
        "--path", action="append", required=True, help="Absolute file path (repeatable)"
    )
    p.add_argument("--album", help="Existing album (name or UUID) to import into")
    p.add_argument(
        "--skip-duplicate-check",
        action="store_true",
        help="Skip Photos' duplicate check (duplicates WILL be re-imported)",
    )

    return parser


HANDLERS = {
    "health": cmd_health,
    "library-info": cmd_library_info,
    "query": cmd_query,
    "get-photo": cmd_get_photo,
    "get-photos": cmd_get_photos,
    "get-thumbnail": cmd_get_thumbnail,
    "find-duplicates": cmd_find_duplicates,
    "list-albums": cmd_list_albums,
    "list-folders": cmd_list_folders,
    "list-keywords": cmd_list_keywords,
    "list-persons": cmd_list_persons,
    "export": cmd_export,
    # photoscript-backed read (not gated)
    "get-selected-photos": cmd_get_selected_photos,
    # write commands (gated behind APPLE_PHOTOS_MCP_ENABLE_WRITES)
    "create-album": cmd_create_album,
    "add-to-album": cmd_add_to_album,
    "remove-from-album": cmd_remove_from_album,
    "set-photo-metadata": cmd_set_photo_metadata,
    "set-keywords": cmd_set_keywords,
    "set-photo-date": cmd_set_photo_date,
    "set-location": cmd_set_location,
    "import-photos": cmd_import_photos,
}


def _error_text(exc: BaseException) -> str:
    """The error string a command failure reports. An AppleScript failure
    caused by missing Automation permission (anywhere — album lookups,
    setters, imports) is replaced by the explanatory message (#147)."""
    try:
        translated = automation_error_from_exception(exc)
    except Exception:  # noqa: BLE001 - never let diagnosis mask the error
        translated = None
    return translated or str(exc)


def _write_line(obj: dict) -> None:
    """Write one protocol line to stdout and flush (serve mode is interactive)."""
    print(json.dumps(obj, default=str), flush=True)


def serve() -> int:
    """Persistent mode: line-delimited JSON requests on stdin, responses on
    stdout. One request in flight at a time; exits 0 on stdin EOF."""
    global _progress_sink
    parser = _build_parser()
    _write_line({
        "type": "ready",
        "protocol": PROTOCOL_VERSION,
        "osxphotosVersion": osxphotos.__version__,
    })

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        rid = None
        try:
            req = json.loads(line)
            rid = req.get("id")
            command = req.get("command")
            argv = req.get("args") or []
            if not isinstance(command, str) or not isinstance(argv, list):
                raise ValueError("malformed request: expected {id, command, args[]}")
            try:
                # Same argparse surface as one-shot mode — a single source of
                # truth for flags, defaults, and types. argparse exits on bad
                # input; in serve mode that must become an error response.
                args = parser.parse_args([command, *[str(a) for a in argv]])
            except (SystemExit, argparse.ArgumentError):
                _write_line({
                    "id": rid,
                    "type": "error",
                    "error": f"invalid arguments for {command} (argparse rejected the request)",
                })
                continue

            _progress_sink = lambda payload, _rid=rid: _write_line(
                {"id": _rid, "type": "progress", **payload}
            )
            try:
                result = HANDLERS[args.cmd](args)
            finally:
                _progress_sink = None
            _write_line({
                "id": rid,
                "type": "result",
                "data": result,
                "dbCached": _db_cache_hit,
                "dbStale": _db_stale,
            })
        except FileNotFoundError as exc:
            _write_line({"id": rid, "type": "error", "error": f"Library not found: {exc}"})
        except Exception as exc:  # noqa: BLE001 - same message contract as one-shot
            _write_line({"id": rid, "type": "error", "error": _error_text(exc)})
    return 0


def main() -> int:
    if sys.argv[1:2] == ["--serve"]:
        return serve()

    args = _build_parser().parse_args()

    try:
        result = HANDLERS[args.cmd](args)
    except FileNotFoundError as exc:
        print(json.dumps({"error": f"Library not found: {exc}"}))
        return 1
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"error": _error_text(exc)}))
        return 1

    print(json.dumps(result, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
