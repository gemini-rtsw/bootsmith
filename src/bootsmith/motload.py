"""MOTLoad driver (MVME6100 and other MOTLoad boards).

The boot settings live in NVRAM as Global Environment Variables (GEVs):

* Read them with `gevShow`, which prints one `label=value` per line, a
  multi-line value as `label=` followed by its lines, and a closing
  `Total Number of GE Variables =N, ...` line.
* Write one with `gevEdit <label>`. MOTLoad prints the current value
  (`label=old`) and `(Blank line terminates input.)`, takes the new value
  as lines of input until a blank line, then asks
  `Update Global Environment Area of NVRAM (Y/N)?`. Anything but y/Y keeps
  the old value, so a dialogue that goes wrong is answered `n`.
* Verify by reading back with `gevShow`.

Source: MOTLoad Firmware Package User's Manual (Motorola, 2003), gevEdit
and appendix A, "Editing GEVs". The prompt and the boot-script banner are
from the PCS console (TED, 2026-12-02):

    Boot Script - Press <ESC> to Bypass, <SPC> to Continue
    MVME6100> tftpGet -abuf

Only the GEVs Gemini's RTEMS (beatnik) IOCs use are in the schema; others
on the board are left alone. Only GEVs whose preset value differs from the
board are edited, one `gevEdit` each. `mot-script-boot` (multi-line) is
not in the schema: a one-line form field can't hold it, and a broken boot
script leaves the board unbootable. Boot reads it from the board and runs it.
"""

from __future__ import annotations

import re
import sys
import time
from dataclasses import dataclass

from .transport import WTITransport

# (GEV label, key). The label is what gevShow prints and gevEdit takes.
FIELDS: tuple[tuple[str, str], ...] = (
    ("mot-/dev/enet0-cipa", "cipa"),
    ("mot-/dev/enet0-snma", "snma"),
    ("mot-/dev/enet0-gipa", "gipa"),
    ("mot-/dev/enet0-sipa", "sipa"),
    ("mot-/dev/enet0-file", "file"),
    ("epics-nfsmount",      "nfsmount"),
    ("epics-script",        "script"),
    ("rtems-client-name",   "client_name"),
)

FIELD_HELP: dict[str, str] = {
    "cipa": "This crate's IP address (MOTLoad mot-/dev/enet0-cipa).",
    "snma": "Subnet mask, e.g. 255.255.255.0.",
    "gipa": "Router to use when the boot server is on another subnet.",
    "sipa": "TFTP boot server IP: 10.2.71.12 = mkortprd-lv2 (old), 10.2.2.145 = mkotcsbootv2-lv1 (new).",
    "file": "RTEMS image the boot script TFTPs, e.g. /gem_sw/prod/redirector/pcs-mk-ioc.",
    "nfsmount": "NFS mount RTEMS makes at start, server:export:mountpoint, e.g. 10.2.2.145:/gem_sw:/gem_sw.",
    "script": "Startup command file RTEMS runs, e.g. /gem_sw/prod/redirector/pcs-mk-ioc.cmd.",
    "client_name": "This crate's host name as RTEMS sees it.",
}

LABEL_TO_KEY = {label: key for label, key in FIELDS}
KEY_TO_LABEL = {key: label for label, key in FIELDS}

# "MVME6100> " on the PCS console; "MOTLoad> " in the manual.
PROMPT_RE = re.compile(rb"(?:MVME\d{4}|MOTLoad)>\s*$")
_EDIT_OPEN = b"(Blank line terminates input.)"
_UPDATE_Q_RE = re.compile(rb"Update Global Environment Area of NVRAM \(Y/N\)\s*\?\s*$")
_TOTAL_RE = re.compile(rb"^\s*Total Number of GE Variables")
# A GEV line: label (no spaces) '=' value. Script lines such as
# "buf = malloc 0x400000" have spaces around '=' and are not labels.
_GEV_LINE_RE = re.compile(rb"^([A-Za-z][\w./-]*)=(.*)$")
MAX_VALUE_LEN = 511  # manual: GEV values are ASCII, up to 511 bytes


def _log(msg: str) -> None:
    print(f"[motload] {msg}", file=sys.stderr, flush=True)


@dataclass
class ReadResult:
    params: dict[str, str]
    raw: bytes


@dataclass
class WriteResult:
    raw: bytes
    fields_written: list[str]


def read_params(transport: WTITransport, timeout: float = 6.0) -> ReadResult:
    """Send `gevShow` and parse the GEVs bootsmith knows."""
    try:
        transport.write(b"\r")
    except Exception:
        pass
    time.sleep(0.3)
    raw = _command(transport, b"gevShow\r", timeout=timeout)
    parsed = _parse_gevshow(raw)
    parsed = {LABEL_TO_KEY[k]: v for k, v in parsed.items() if k in LABEL_TO_KEY}
    _log(f"read_params: {len(raw)}B captured, parsed {len(parsed)} fields")
    return ReadResult(params=parsed, raw=raw)


def write_params(
    transport: WTITransport,
    values: dict[str, str],
    timeout_per_field: float = 5.0,
) -> WriteResult:
    """Edit each GEV whose preset value differs from the board.

    Empty values are skipped (keep), as are values gevEdit can't take (multi-line, too long). "." (clear) is not
    supported on MOTLoad and is skipped. Raises RuntimeError if a
    dialogue doesn't go as the manual describes; the edit in progress is
    then answered `n`, so the board keeps its old value.
    """
    current = read_params(transport).params
    raw_buf = bytearray()
    written: list[str] = []
    for label, key in FIELDS:
        want = (values.get(key) or "").strip()
        if not want:
            continue
        if want == ".":
            _log(f"{label}: clearing is not supported on MOTLoad; skipped")
            continue
        if "\r" in want or "\n" in want or len(want) > MAX_VALUE_LEN:
            _log(f"{label}: value not editable with one gevEdit line; skipped")
            continue
        if current.get(key) == want:
            continue
        raw_buf.extend(_gev_edit(transport, label, want, timeout_per_field))
        written.append(key)
    return WriteResult(raw=bytes(raw_buf), fields_written=written)


def _gev_edit(transport: WTITransport, label: str, value: str, timeout: float) -> bytes:
    q = transport.subscribe(seed_history=False)
    buf = bytearray()

    def wait_for(pred) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            while q:
                buf.extend(q.popleft())
            if pred(bytes(buf)):
                return True
            time.sleep(0.02)
        return False

    try:
        _log(f"gevEdit {label} -> {value!r}")
        transport.write(f"gevEdit {label}\r".encode())
        if not wait_for(lambda b: _EDIT_OPEN in b):
            # Nothing typed yet beyond the command: if gevEdit is waiting
            # in some unexpected way, a blank line plus `n` keeps NVRAM.
            transport.write(b"\r")
            wait_for(lambda b: _UPDATE_Q_RE.search(b[-200:]) is not None)
            transport.write(b"n\r")
            raise RuntimeError(f"gevEdit {label}: no '(Blank line terminates input.)'; "
                               f"nothing changed. tail={bytes(buf[-200:])!r}")
        opened = len(buf)
        for ch in value.encode():
            transport.write(bytes([ch]))
            time.sleep(0.015)
        transport.write(b"\r")
        echoed = wait_for(lambda b: value.encode() in b[opened:])
        transport.write(b"\r")  # blank line ends input
        if not wait_for(lambda b: _UPDATE_Q_RE.search(b[-200:]) is not None):
            raise RuntimeError(f"gevEdit {label}: no NVRAM update question; "
                               f"tail={bytes(buf[-200:])!r}")
        if not echoed:
            transport.write(b"n\r")
            wait_for(lambda b: PROMPT_RE.search(b[-200:]) is not None)
            raise RuntimeError(f"gevEdit {label}: value not echoed back; answered n, "
                               f"nothing changed")
        transport.write(b"y\r")
        if not wait_for(lambda b: PROMPT_RE.search(b[-200:]) is not None):
            raise RuntimeError(f"gevEdit {label}: no prompt after saving; "
                               f"tail={bytes(buf[-200:])!r}")
    finally:
        transport.unsubscribe(q)
    return bytes(buf)


def boot(transport: WTITransport, timeout_per_line: float = 20.0) -> None:
    """Boot by running the board's own mot-script-boot, line by line.

    That is what MOTLoad does at power-up when nobody bypasses the script.
    Each line but the last waits for the prompt (tftpGet takes seconds);
    the last (`go ...`) starts RTEMS and never returns to the prompt.
    """
    _cmd = _command(transport, b"gevShow\r", timeout=6.0)
    script = _parse_gevshow(_cmd).get("mot-script-boot", "")
    lines = [ln.strip() for ln in script.split("\n") if ln.strip()]
    if not lines:
        raise RuntimeError("board has no mot-script-boot; boot it by hand")
    for i, line in enumerate(lines):
        if i == len(lines) - 1:
            transport.write(line.encode() + b"\r")
            return
        _command(transport, line.encode() + b"\r", timeout=timeout_per_line)


def _command(transport: WTITransport, cmd: bytes, timeout: float) -> bytes:
    """Send a command, read until the prompt comes back after its echo."""
    q = transport.subscribe(seed_history=False)
    buf = bytearray()
    echo = cmd.strip()
    try:
        transport.write(cmd)
        deadline = time.time() + timeout
        seen_at = -1
        while time.time() < deadline:
            while q:
                buf.extend(q.popleft())
            if seen_at < 0:
                seen_at = bytes(buf).find(echo)
            if seen_at >= 0 and PROMPT_RE.search(bytes(buf[seen_at + len(echo):])[-256:]):
                return bytes(buf)
            time.sleep(0.02)
        _log(f"command {cmd!r} timed out after {timeout}s waiting for prompt")
    finally:
        transport.unsubscribe(q)
    return bytes(buf)


def _parse_gevshow(raw: bytes) -> dict[str, str]:
    """Parse gevShow output into {GEV label: value}, every GEV shown.

    A multi-line GEV prints `label=` then its lines; it ends at a blank
    line, the next `label=value` line, the Total line or the prompt.
    Lines are joined with newlines.
    """
    out: dict[str, str] = {}
    multi_key: str | None = None
    multi: list[str] = []

    def close():
        nonlocal multi_key, multi
        if multi_key is not None:
            out[multi_key] = "\n".join(multi)
        multi_key, multi = None, []

    for line in re.split(rb"\r?\n|\r", raw):
        s = line.strip()
        if not s or _TOTAL_RE.match(s) or PROMPT_RE.search(s):
            close()
            continue
        m = _GEV_LINE_RE.match(s)
        if m:
            close()
            label = m.group(1).decode(errors="replace")
            value = m.group(2).decode(errors="replace").strip()
            if value:
                out[label] = value
            else:
                multi_key = label
            continue
        if multi_key is not None:
            multi.append(s.decode(errors="replace"))
    close()
    return out
