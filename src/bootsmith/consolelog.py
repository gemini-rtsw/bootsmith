"""Records a console to the store and marks what happened in it.

One ConsoleRecorder per open WTI connection (not per viewer), so a console
shared by three tabs is logged once. It listens to the transport like the
terminal view does, batches the bytes and writes them with timestamps.

Markers are colored one-line banners with a timestamp, written into the
console stream itself (so the live terminal, a reconnect and the saved log
all show them): a REBOOT in red, a connect or disconnect in cyan, a boot
command in amber, a parameter push in green.
"""

from __future__ import annotations

import re
import threading
import time

from markupsafe import Markup, escape

from . import profiles as profiles_mod
from . import store

# kind -> (ANSI SGR, label). ASCII only: the terminal view decodes bytes.
_MARKS = {
    "reboot":     ("1;97;41", "REBOOT"),
    "reboot_sent": ("1;97;41", "REBOOT SENT"),
    "boot":       ("1;30;43", "BOOT SENT"),
    "connect":    ("1;30;46", "CONNECTED"),
    "reconnect":  ("1;30;46", "RECONNECTED"),
    "disconnect": ("1;30;46", "DISCONNECTED"),
    "push":       ("1;30;42", "PARAMS WRITTEN"),
    "note":       ("1;30;47", "NOTE"),
}

FLUSH_S = 0.5
FLUSH_BYTES = 8192
TRIM_EVERY_S = 300
SEED_BYTES = 64 * 1024


def marker_bytes(kind: str, text: str = "", ts: float | None = None) -> bytes:
    sgr, label = _MARKS.get(kind, _MARKS["note"])
    stamp = time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(ts or time.time()))
    body = f" ===== {label} {stamp}{(' - ' + text) if text else ''} ===== "
    body = body.encode("ascii", "replace").decode("ascii")
    return f"\r\n\x1b[{sgr}m{body}\x1b[0m\r\n".encode("ascii")


class ConsoleRecorder:
    def __init__(self, transport, host: str, port: int, system: str = "", preset: str = ""):
        self.transport = transport
        self.host, self.port = host, port
        self.system, self.preset = system, preset
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._q = None
        self._last_state = ""

    # -- lifecycle --

    def start(self, reconnect_note: str = "") -> None:
        """Seed the transport's ring from the saved history, mark the
        (re)connect, then record everything that follows."""
        had_history = store.console_last(self.host, self.port) is not None
        seed = getattr(self.transport, "seed_history", None)
        if seed is not None and had_history:
            seed(store.console_tail(self.host, self.port, SEED_BYTES))
        self._q = self.transport.subscribe(seed_history=False)
        self.mark("reconnect" if had_history else "connect", reconnect_note)
        self._thread = threading.Thread(
            target=self._run, name=f"console-log-{self.host}:{self.port}", daemon=True
        )
        self._thread.start()

    def stop(self, why: str = "") -> None:
        if self._stop.is_set():
            return
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        self._flush(bytearray(self._drain()))
        try:
            self.transport.unsubscribe(self._q)
        except Exception:  # noqa: BLE001
            pass
        # The transport may already be closed: write the marker straight to the store.
        store.console_append(self.host, self.port, marker_bytes("disconnect", why))
        store.event("disconnect", f"console closed{(': ' + why) if why else ''}",
                    system=self.system, preset=self.preset, host=self.host, port=self.port)

    # -- markers --

    def mark(self, kind: str, text: str = "", *, event: bool = True) -> None:
        """Put a banner in the console stream and note it in the event log."""
        inject = getattr(self.transport, "inject", None)
        if inject is not None:
            inject(marker_bytes(kind, text))  # reaches our own queue -> stored
        else:
            store.console_append(self.host, self.port, marker_bytes(kind, text))
        if event:
            store.event(kind, text or _MARKS.get(kind, _MARKS["note"])[1].lower(),
                        system=self.system, preset=self.preset, host=self.host, port=self.port)

    def snapshot_booted(self, reason: str, preset: str = "") -> None:
        """The crate is loading its OS now (Boot sent, or it booted itself):
        what is installed on its boot server is what it boots.

        With `preset` (Boot sent from bootsmith) that preset's server is the
        one. Without it (the crate rebooted by itself) every preset of this
        system on this console is a candidate; the booted build is recorded
        only when they all point at the same installed build, since bootsmith
        cannot read back which preset the crate holds."""
        found = set()
        for p in profiles_mod.system_presets(self.system):
            pkg = (p.deploy or {}).get("package")
            if not pkg or not any((t.host, t.port) == (self.host, self.port) for t in p.terminal_servers):
                continue
            if preset and p.name != preset:
                continue
            inst = store.current_deployed(store.installed_key(self.system, p.deploy), pkg, "installed")
            if inst:
                found.add((pkg, inst["nvr"]))
        by_pkg: dict[str, set[str]] = {}
        for pkg, nvr in found:
            by_pkg.setdefault(pkg, set()).add(nvr)
        for pkg, nvrs in by_pkg.items():
            if len(nvrs) == 1:
                store.record_deployed(self.system, "booted", nvrs.pop(), package=pkg,
                                      source="boot-seen", note=reason)
            else:
                store.event("boot_unknown", f"{pkg}: booted one of {', '.join(sorted(nvrs))} "
                            "(presets point at different servers)",
                            system=self.system, host=self.host, port=self.port)

    def on_watcher_state(self, status) -> None:
        """Watcher callback: a boot banner means the board just rebooted."""
        state = getattr(status, "state", "")
        prev, self._last_state = self._last_state, state
        if state == "aborting" and prev != "aborting":
            loader = getattr(status, "loader", "") or ""
            self.mark("reboot", f"boot banner seen{(' (' + loader + ')') if loader else ''}")
        elif state == "at_prompt" and prev == "aborting":
            store.event("boot_prompt", "caught at the boot prompt",
                        system=self.system, preset=self.preset, host=self.host, port=self.port)
        elif state == "missed" and prev != "missed":
            store.event("boot_missed", "missed the abort window; board is booting",
                        system=self.system, preset=self.preset, host=self.host, port=self.port)
            self.snapshot_booted("booted on its own (abort window missed)")

    # -- writer thread --

    def _drain(self) -> bytes:
        out = bytearray()
        while self._q:
            out.extend(self._q.popleft())
        return bytes(out)

    def _flush(self, buf: bytearray) -> None:
        if buf:
            store.console_append(self.host, self.port, bytes(buf))
            buf.clear()

    def _run(self) -> None:
        buf = bytearray()
        last_flush = last_trim = time.time()
        while not self._stop.is_set():
            buf.extend(self._drain())
            now = time.time()
            if buf and (len(buf) >= FLUSH_BYTES or now - last_flush >= FLUSH_S):
                self._flush(buf)
                last_flush = now
            if now - last_trim >= TRIM_EVERY_S:
                store.console_trim(self.host, self.port)
                last_trim = now
            self._stop.wait(0.1)
        self._flush(buf)


# ------------------------------------------------------------ reading logs

_SGR = re.compile(r"\x1b\[([0-9;]*)m")
_OTHER_ESC = re.compile(r"\x1b\[[0-9;?]*[A-Za-ln-z]|\x1b[()][A-Z0-9]|\x1b[=>]")
_FG = {30: "k", 31: "r", 32: "g", 33: "y", 34: "b", 35: "m", 36: "c", 37: "w"}


def _clean(text: str) -> str:
    text = _OTHER_ESC.sub("", text)
    return "".join(ch for ch in text if ch in "\t\x1b" or ch >= " ")


def ansi_html(text: str) -> tuple[Markup, bool]:
    """Console text with color codes -> HTML spans. Returns (html, is_marker)
    where is_marker is True for a line with a background color, i.e. one of
    the banners this module writes."""
    text = _clean(text)
    out, pos, marker = [], 0, False
    classes: list[str] = []
    open_span = False
    for m in _SGR.finditer(text):
        if m.start() > pos:
            out.append(str(escape(text[pos:m.start()])))
        pos = m.end()
        if open_span:
            out.append("</span>")
            open_span = False
        classes = [] if not classes else classes
        for code in [int(c) for c in (m.group(1) or "0").split(";") if c.isdigit()]:
            if code == 0:
                classes = []
            elif code == 1:
                classes.append("a-bold")
            elif 30 <= code <= 37:
                classes.append("a-f" + _FG[code])
            elif 90 <= code <= 97:
                classes.append("a-f" + _FG[code - 60])
            elif 40 <= code <= 47:
                classes.append("a-b" + _FG[code - 10])
                marker = True
        if classes:
            out.append(f'<span class="{" ".join(dict.fromkeys(classes))}">')
            open_span = True
    out.append(str(escape(text[pos:])))
    if open_span:
        out.append("</span>")
    return Markup("".join(out)), marker


def log_lines(host: str, port: int, max_bytes: int = 512 * 1024) -> list[dict]:
    """The saved console as lines: {ts, html, marker}. A line is stamped with
    the time its first byte arrived."""
    lines, cur, cur_ts = [], "", None
    for ts, data in store.console_chunks(host, port, max_bytes):
        text = data.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "")
        for i, part in enumerate(text.split("\n")):
            if i > 0:
                lines.append((cur_ts, cur))
                cur, cur_ts = "", None
            if part and cur_ts is None:
                cur_ts = ts
            cur += part
    if cur:
        lines.append((cur_ts or time.time(), cur))
    out = []
    for ts, raw in lines:
        if not raw.strip():
            continue
        html, marker = ansi_html(raw)
        out.append({"ts": ts or 0, "html": html, "marker": marker, "text": _clean(_SGR.sub("", raw))})
    return out
