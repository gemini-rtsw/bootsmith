"""Persistent state: the event log, console history and what is deployed.

One SQLite file, `bootsmith.db`, in the state directory
(`BOOTSMITH_STATE_DIR`, default `~/.bootsmith/state`; the container mounts
`/data/state`). Three tables:

  events    append-only log of everything that happened: connects, reboots,
            parameter pushes, preset edits, installs reported by an agent.
  console   every byte seen on a console, with a timestamp, so history
            survives a reconnect, a page reload and a restart.
  deployed  what is installed / booted for a system, as NVRs (name-version-
            release); the newest row per (system, package, kind) is current
            and the older ones are what to roll back to.

If the state directory cannot be written (a read-only container with no
volume) the store falls back to memory and `persistent()` says so, so the UI
can warn instead of silently losing history.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path

_DEFAULT_DIR = Path("~/.bootsmith/state")
_state_dir: Path = Path(os.environ.get("BOOTSMITH_STATE_DIR", str(_DEFAULT_DIR))).expanduser()

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None
_persistent = False

# Console history kept per port. Older chunks are trimmed past this.
CONSOLE_MAX_BYTES = int(os.environ.get("BOOTSMITH_CONSOLE_MAX_BYTES", 8 * 1024 * 1024))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      REAL NOT NULL,
    kind    TEXT NOT NULL,
    system  TEXT NOT NULL DEFAULT '',
    preset  TEXT NOT NULL DEFAULT '',
    host    TEXT NOT NULL DEFAULT '',
    port    INTEGER NOT NULL DEFAULT 0,
    actor   TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL,
    detail  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS events_system ON events (system, id);
CREATE TABLE IF NOT EXISTS console (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    ts   REAL NOT NULL,
    host TEXT NOT NULL,
    port INTEGER NOT NULL,
    data BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS console_port ON console (host, port, id);
CREATE TABLE IF NOT EXISTS deployed (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       REAL NOT NULL,
    system   TEXT NOT NULL,
    package  TEXT NOT NULL,
    kind     TEXT NOT NULL,
    nvr      TEXT NOT NULL,
    git_hash TEXT NOT NULL DEFAULT '',
    source   TEXT NOT NULL DEFAULT '',
    note     TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS deployed_key ON deployed (system, package, kind, id);
CREATE TABLE IF NOT EXISTS servers (
    server  TEXT PRIMARY KEY,
    ts      REAL NOT NULL,
    source  TEXT NOT NULL DEFAULT '',
    report  TEXT NOT NULL DEFAULT '{}'
);
"""


def state_dir() -> Path:
    return _state_dir


def set_state_dir(path: Path | str) -> None:
    """Point the store at another directory (CLI flag, tests). Closes the
    old database; the new one opens on first use."""
    global _state_dir, _conn
    with _lock:
        if _conn is not None:
            try:
                _conn.close()
            except sqlite3.Error:
                pass
            _conn = None
        _state_dir = Path(path).expanduser()


def _open() -> sqlite3.Connection:
    global _conn, _persistent
    if _conn is not None:
        return _conn
    try:
        _state_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(_state_dir / "bootsmith.db"), check_same_thread=False, timeout=10
        )
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")  # safe with WAL; no fsync per console chunk
        _persistent = True
    except (OSError, sqlite3.Error) as e:
        print(
            f"[store] cannot use {_state_dir} ({e}); keeping history in memory only",
            file=sys.stderr, flush=True,
        )
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        _persistent = False
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    _conn = conn
    return conn


def persistent() -> bool:
    """False when history is only kept in memory (state dir not writable)."""
    with _lock:
        _open()
        return _persistent


def _run(sql: str, args: tuple = ()) -> sqlite3.Cursor:
    with _lock:
        conn = _open()
        cur = conn.execute(sql, args)
        conn.commit()
        return cur


def _all(sql: str, args: tuple = ()) -> list[sqlite3.Row]:
    with _lock:
        return _open().execute(sql, args).fetchall()


# ---------------------------------------------------------------- events


def event(
    kind: str, summary: str, *, system: str = "", preset: str = "",
    host: str = "", port: int = 0, actor: str = "", detail: dict | None = None,
    ts: float | None = None,
) -> None:
    """Append one line to the log. Never raises: logging must not break the
    operation being logged."""
    try:
        _run(
            "INSERT INTO events (ts, kind, system, preset, host, port, actor, summary, detail)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (ts or time.time(), kind, system, preset, host, int(port or 0), actor, summary,
             json.dumps(detail, sort_keys=True) if detail else ""),
        )
    except Exception as e:  # noqa: BLE001
        print(f"[store] event dropped ({kind}): {e}", file=sys.stderr, flush=True)


def events(
    system: str | list[str] | None = None, kinds: list[str] | None = None,
    limit: int = 200, before_id: int | None = None,
) -> list[dict]:
    """Newest first. `system` None means all systems; a list matches any of
    them (a system plus the '@server' keys its installs are logged under)."""
    where, args = [], []
    if system:
        systems = [system] if isinstance(system, str) else list(system)
        where.append("system IN (%s)" % ",".join("?" * len(systems)))
        args.extend(systems)
    if kinds:
        where.append("kind IN (%s)" % ",".join("?" * len(kinds)))
        args.extend(kinds)
    if before_id:
        where.append("id < ?")
        args.append(before_id)
    sql = "SELECT * FROM events"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(int(limit))
    out = []
    for r in _all(sql, tuple(args)):
        d = dict(r)
        d["detail"] = json.loads(d["detail"]) if d["detail"] else {}
        out.append(d)
    return out


# --------------------------------------------------------------- console


def console_append(host: str, port: int, data: bytes, ts: float | None = None) -> None:
    if not data:
        return
    try:
        _run(
            "INSERT INTO console (ts, host, port, data) VALUES (?,?,?,?)",
            (ts or time.time(), host, int(port), sqlite3.Binary(data)),
        )
    except Exception as e:  # noqa: BLE001
        print(f"[store] console chunk dropped: {e}", file=sys.stderr, flush=True)


def console_tail(host: str, port: int, max_bytes: int = 64 * 1024) -> bytes:
    """The most recent `max_bytes` of this port's console, oldest first."""
    chunks, total = [], 0
    for r in _all(
        "SELECT data FROM console WHERE host=? AND port=? ORDER BY id DESC LIMIT 2000",
        (host, int(port)),
    ):
        chunks.append(bytes(r["data"]))
        total += len(chunks[-1])
        if total >= max_bytes:
            break
    data = b"".join(reversed(chunks))
    return data[-max_bytes:]


def console_chunks(host: str, port: int, max_bytes: int = 512 * 1024) -> list[tuple[float, bytes]]:
    """Recent chunks as (timestamp, bytes), oldest first, for the log view."""
    out, total = [], 0
    for r in _all(
        "SELECT ts, data FROM console WHERE host=? AND port=? ORDER BY id DESC LIMIT 20000",
        (host, int(port)),
    ):
        b = bytes(r["data"])
        out.append((r["ts"], b))
        total += len(b)
        if total >= max_bytes:
            break
    out.reverse()
    return out


def console_last(host: str, port: int) -> float | None:
    """When the console last showed anything (None if never recorded)."""
    rows = _all("SELECT ts AS t FROM console WHERE host=? AND port=? ORDER BY id DESC LIMIT 1",
                (host, int(port)))
    return rows[0]["t"] if rows and rows[0]["t"] is not None else None


def console_trim(host: str, port: int, max_bytes: int | None = None) -> int:
    """Drop the oldest chunks past the per-port cap. Returns rows removed."""
    cap = CONSOLE_MAX_BYTES if max_bytes is None else max_bytes
    with _lock:
        conn = _open()
        total = conn.execute(
            "SELECT COALESCE(SUM(LENGTH(data)),0) FROM console WHERE host=? AND port=?",
            (host, int(port)),
        ).fetchone()[0]
        if total <= cap:
            return 0
        # Keep the newest rows that fit, delete everything older.
        keep, acc, cutoff = 0, 0, None
        for r in conn.execute(
            "SELECT id, LENGTH(data) AS n FROM console WHERE host=? AND port=? ORDER BY id DESC",
            (host, int(port)),
        ):
            acc += r["n"]
            if acc > cap:
                cutoff = r["id"]
                break
            keep += 1
        if cutoff is None:
            return 0
        cur = conn.execute(
            "DELETE FROM console WHERE host=? AND port=? AND id<=?", (host, int(port), cutoff)
        )
        conn.commit()
        return cur.rowcount


# -------------------------------------------------------------- deployed

# `ecs_mk-2.9-8.git.abc1234.el9` (ecs_mk), `ecs-3.2-1.abc1234.gemini.el9` (ecs):
# the hash sits after "git." or between dots. Names may contain '-', so split
# from the right: release is after the last '-', version after the one before.
# After "git" any hex run counts; between plain dots it must hold a letter,
# so a date or build number (`1.20261203.el9`) is not taken for a hash.
_HASH_RE = re.compile(r"git\.?([0-9a-f]{7,40})(?=\.|$|-)|\.((?=[0-9]*[a-f])[0-9a-f]{7,40})(?=\.|$|-)")


def parse_nvr(nvr: str) -> dict:
    """Split `name-version-release[.arch]` into parts and pull out the git
    hash. Unparseable strings come back whole as `name` with empty parts."""
    nvr = (nvr or "").strip()
    nvr = re.sub(r"\.(noarch|x86_64|aarch64|i686|src)(\.rpm)?$", "", nvr)
    parts = nvr.rsplit("-", 2)
    if len(parts) != 3:
        return {"name": nvr, "version": "", "release": "", "git_hash": ""}
    name, version, release = parts
    m = _HASH_RE.search(release)
    return {"name": name, "version": version, "release": release,
            "git_hash": (m.group(1) or m.group(2)) if m else ""}


def record_deployed(
    system: str, kind: str, nvr: str, *, package: str = "", source: str = "", note: str = "",
    actor: str = "", ts: float | None = None,
) -> dict | None:
    """Note that `nvr` is now installed or booted for `system`.

    `kind` is "installed" or "booted". A repeat of the current NVR is
    ignored (returns None) so a polling agent does not flood the log. The
    previous NVR (what to roll back to) is returned with the new row.
    """
    if kind not in ("installed", "booted"):
        raise ValueError(f"kind must be installed or booted, not {kind!r}")
    parts = parse_nvr(nvr)
    package = package or parts["name"]
    prev = current_deployed(system, package, kind)
    if prev and prev["nvr"] == nvr:
        return None
    _run(
        "INSERT INTO deployed (ts, system, package, kind, nvr, git_hash, source, note)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (ts or time.time(), system, package, kind, nvr, parts["git_hash"], source, note),
    )
    event(
        f"{kind}", f"{package}: {prev['nvr'] + ' -> ' if prev else ''}{nvr}",
        system=system, actor=actor or source,
        detail={"package": package, "nvr": nvr, "git_hash": parts["git_hash"],
                "previous": prev["nvr"] if prev else "", "note": note},
        ts=ts,
    )
    return {"package": package, "nvr": nvr, "git_hash": parts["git_hash"],
            "previous": prev["nvr"] if prev else ""}


def server_report(server: str, report: dict, source: str = "", ts: float | None = None) -> None:
    """Keep the latest health report a boot server's agent sent (host, disk,
    services, files changed since install). Only the latest is kept; what
    changed is logged as events by the caller."""
    _run("INSERT INTO servers (server, ts, source, report) VALUES (?,?,?,?)"
         " ON CONFLICT(server) DO UPDATE SET ts=excluded.ts, source=excluded.source, report=excluded.report",
         ((server or "").strip().lower(), ts or time.time(), source, json.dumps(report, sort_keys=True)))


def server_status(server: str) -> dict | None:
    """{"ts", "source", "report"} from the server's last report, or None."""
    rows = _all("SELECT * FROM servers WHERE server=?", ((server or "").strip().lower(),))
    if not rows:
        return None
    r = dict(rows[0])
    try:
        r["report"] = json.loads(r["report"] or "{}")
    except ValueError:
        r["report"] = {}
    return r


def server_key(server: str) -> str:
    """Where "installed" is recorded for a boot server: '@mkotcsboot-lv1'.

    What is installed is a fact about a server (every crate that boots from
    it sees the same files), what is booted is a fact about a crate. So
    installed rows are keyed by the server and booted rows by the system.
    """
    return "@" + (server or "").strip().lower()


def installed_key(system: str, deploy: dict | None) -> str:
    """The key installed rows use for a preset: its boot server, or the
    system when the preset names no server."""
    server = (deploy or {}).get("server", "")
    return server_key(server) if server else system


def current_deployed(system: str, package: str, kind: str) -> dict | None:
    rows = _all(
        "SELECT * FROM deployed WHERE system=? AND package=? AND kind=? ORDER BY id DESC LIMIT 1",
        (system, package, kind),
    )
    return dict(rows[0]) if rows else None


def deployed_now(system: str | None = None) -> dict[str, dict[str, dict[str, dict]]]:
    """{system: {package: {"installed": row, "booted": row}}}, newest rows."""
    sql = (
        "SELECT d.* FROM deployed d JOIN ("
        " SELECT MAX(id) AS id FROM deployed"
        + (" WHERE system=?" if system else "")
        + " GROUP BY system, package, kind) m ON m.id = d.id"
    )
    out: dict = {}
    for r in _all(sql, (system,) if system else ()):
        out.setdefault(r["system"], {}).setdefault(r["package"], {})[r["kind"]] = dict(r)
    return out


def deployed_history(system: str, package: str, kind: str = "installed", limit: int = 20) -> list[dict]:
    """Newest first; entry 1 onward is what to roll back to."""
    return [dict(r) for r in _all(
        "SELECT * FROM deployed WHERE system=? AND package=? AND kind=? ORDER BY id DESC LIMIT ?",
        (system, package, kind, limit),
    )]
