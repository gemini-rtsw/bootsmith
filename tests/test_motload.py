"""MOTLoad driver tests against a simulated board.

FakeBoard follows the MOTLoad manual (gevShow, gevEdit and its NVRAM
question) and the PCS console (prompt "MVME6100> ", boot-script banner).
"""

from __future__ import annotations

import threading
import time
import unittest
from collections import deque

import _isolate  # noqa: F401  (history goes to a temp dir)
from bootsmith import motload
from bootsmith.patterns import MOTLOAD, PPCBUG, VXWORKS
from bootsmith.profiles import Profile
from bootsmith.watcher import STATE_ABORTING, STATE_AT_PROMPT, BannerWatcher

PROMPT = b"MVME6100> "

PCS_GEVS = {
    "mot-/dev/enet0-cipa": "10.2.2.106",
    "mot-/dev/enet0-snma": "255.255.255.0",
    "mot-/dev/enet0-gipa": "10.2.2.1",
    "mot-/dev/enet0-sipa": "10.2.71.12",
    "mot-/dev/enet0-file": "/gem_sw/prod/redirector/pcs-mk-ioc",
    "epics-nfsmount": "10.2.71.12:/gem_sw:/gem_sw",
    "epics-script": "/gem_sw/prod/redirector/pcs-mk-ioc.cmd",
    "rtems-client-name": "pcs-mk-ioc",
    "mot-script-boot": "buf = malloc 0x400000\ntftpGet -abuf\nnetShut\ngo -a00800000",
    "something-else": "untouched",
}


class FakeBoard:
    """A MOTLoad console: echoes input, runs gevShow/gevEdit, logs commands."""

    def __init__(self, gevs: dict[str, str] | None = None, answer_edit: bool = True):
        self._lock = threading.Lock()
        self._subs: list[deque[bytes]] = []
        self.writes: list[bytes] = []
        self.commands: list[str] = []
        self.gevs = dict(PCS_GEVS if gevs is None else gevs)
        self.answer_edit = answer_edit
        self._line = bytearray()
        self._edit: str | None = None       # GEV being edited
        self._edit_lines: list[str] = []
        self._asking = False                # at the NVRAM (Y/N) question

    # transport API
    def subscribe(self, seed_history: bool = True) -> deque[bytes]:
        q: deque[bytes] = deque()
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def snapshot(self) -> bytes:
        return b""

    def push(self, data: bytes) -> None:
        with self._lock:
            for q in self._subs:
                q.append(data)

    def write(self, data: bytes) -> None:
        self.writes.append(data)
        for b in data:
            ch = bytes([b])
            if ch == b"\r":
                self.push(b"\r\n")
                line = self._line.decode()
                self._line.clear()
                self._enter(line)
            else:
                self._line.extend(ch)
                self.push(ch)

    def _enter(self, line: str) -> None:
        if self._asking:
            self._asking = False
            if line.strip().lower() == "y":
                self.gevs[self._edit] = "\n".join(self._edit_lines)
            self._edit = None
            self.push(PROMPT)
            return
        if self._edit is not None:
            if line == "":
                self._asking = True
                self.push(b"\r\n\r\nUpdate Global Environment Area of NVRAM (Y/N)? ")
            else:
                self._edit_lines.append(line)
            return
        self.commands.append(line)
        cmd = line.split()
        if cmd[:1] == ["gevShow"]:
            out = []
            for k, v in self.gevs.items():
                if "\n" in v:
                    out.append(f"{k}=")
                    out.extend(v.split("\n"))
                    out.append("")
                else:
                    out.append(f"{k}={v}")
            out.append(f"Total Number of GE Variables ={len(self.gevs)}, Bytes Utilized =1, Bytes Free =2")
            self.push(("\r\n".join(out) + "\r\n").encode() + PROMPT)
        elif cmd[:1] == ["gevEdit"] and len(cmd) == 2 and self.answer_edit:
            self._edit, self._edit_lines = cmd[1], []
            if cmd[1] in self.gevs:
                self.push(f"{cmd[1]}={self.gevs[cmd[1]]}\r\n".encode())
            self.push(b"(Blank line terminates input.)\r\n")
        elif cmd[:1] == ["gevEdit"]:
            pass  # silent: the driver must give up without saving
        else:
            self.push(PROMPT)


class ParseTests(unittest.TestCase):
    def test_parse_pcs(self):
        b = FakeBoard()
        r = motload.read_params(b)
        self.assertEqual(r.params["sipa"], "10.2.71.12")
        self.assertEqual(r.params["nfsmount"], "10.2.71.12:/gem_sw:/gem_sw")
        self.assertEqual(r.params["client_name"], "pcs-mk-ioc")
        self.assertNotIn("something-else", r.params)
        self.assertNotIn("script_boot", r.params)

    def test_manual_example(self):
        raw = (b"MOTLoad> gevShow\r\nmot-boot-path=/dev/fd0[\\l[\\\\boot.bin]]\r\n"
               b"Total Number of GE Variables =1, Bytes Utilized =39, Bytes\r\nFree =2273\r\n")
        self.assertEqual(motload._parse_gevshow(raw), {"mot-boot-path": "/dev/fd0[\\l[\\\\boot.bin]]"})
        raw2 = (b"mot-script-boot=\r\nbuf = malloc 0x400000\r\ntftpGet -abuf\r\n\r\n"
                b"rtems-client-name=x\r\nMVME6100> ")
        self.assertEqual(motload._parse_gevshow(raw2), {
            "mot-script-boot": "buf = malloc 0x400000\ntftpGet -abuf",
            "rtems-client-name": "x"})


class WriteTests(unittest.TestCase):
    def test_new_bootserver_edits_only_changed(self):
        b = FakeBoard()
        values = {
            "cipa": "10.2.2.106",
            "sipa": "10.2.2.145",
            "nfsmount": "10.2.2.145:/gem_sw:/gem_sw",
            "script_boot": "go",          # not a field: ignored
            "file": ".",                  # clear: unsupported, skipped
        }
        res = motload.write_params(b, values)
        self.assertEqual(res.fields_written, ["sipa", "nfsmount"])
        self.assertEqual(b.gevs["mot-/dev/enet0-sipa"], "10.2.2.145")
        self.assertEqual(b.gevs["epics-nfsmount"], "10.2.2.145:/gem_sw:/gem_sw")
        self.assertEqual(b.gevs["mot-script-boot"], PCS_GEVS["mot-script-boot"])
        self.assertEqual(b.gevs["mot-/dev/enet0-file"], PCS_GEVS["mot-/dev/enet0-file"])
        self.assertEqual(b.gevs["something-else"], "untouched")
        edits = [c for c in b.commands if c.startswith("gevEdit")]
        self.assertEqual(edits, ["gevEdit mot-/dev/enet0-sipa", "gevEdit epics-nfsmount"])
        back = motload.read_params(b).params
        self.assertEqual(back["sipa"], "10.2.2.145")

    def test_nothing_to_do(self):
        b = FakeBoard()
        res = motload.write_params(b, {"sipa": "10.2.71.12"})
        self.assertEqual(res.fields_written, [])
        self.assertFalse(any(c.startswith("gevEdit") for c in b.commands))

    def test_unexpected_dialogue_saves_nothing(self):
        b = FakeBoard(answer_edit=False)
        with self.assertRaises(RuntimeError):
            motload.write_params(b, {"sipa": "10.2.2.145"}, timeout_per_field=0.5)
        self.assertEqual(b.gevs["mot-/dev/enet0-sipa"], "10.2.71.12")
        self.assertNotIn(b"y\r", b.writes)


class BootTests(unittest.TestCase):
    def test_runs_script_lines(self):
        b = FakeBoard()
        motload.boot(b, timeout_per_line=2.0)
        self.assertEqual(b.commands[-4:],
                         ["buf = malloc 0x400000", "tftpGet -abuf", "netShut", "go -a00800000"])

    def test_no_script_refuses(self):
        gevs = dict(PCS_GEVS)
        del gevs["mot-script-boot"]
        b = FakeBoard(gevs)
        with self.assertRaises(RuntimeError):
            motload.boot(b)
        self.assertEqual(b.commands, ["gevShow"])


class PatternTests(unittest.TestCase):
    def test_banner_and_prompt(self):
        self.assertTrue(MOTLOAD.banner.search(
            b"Boot Script - Press <ESC> to Bypass, <SPC> to Continue"))
        self.assertTrue(MOTLOAD.banner.search(b"MOTLoad RTOS Version 2.0"))
        # tftpGet during a Boot is not a reboot.
        self.assertIsNone(MOTLOAD.banner.search(
            b"Network Boot File Load Start - Press <ESC> to Bypass, <SPC>"))
        self.assertIsNone(MOTLOAD.banner.search(PROMPT))
        self.assertTrue(MOTLOAD.prompt.search(b"\r\nMVME6100> "))
        self.assertIsNone(MOTLOAD.prompt.search(b"MVME6100> tftpGet -abuf"))
        for other in (PPCBUG, VXWORKS):
            self.assertIsNone(other.prompt.search(b"\r\nMVME6100> "))

    def test_watcher_stops_boot_script(self):
        b = FakeBoard()
        w = BannerWatcher(b, Profile(name="pcs", terminal_servers=[], loader_hint="motload"))
        w.start()
        try:
            b.push(b"\r\nBoot Script - Press <ESC> to Bypass, <SPC> to Continue\r\n")
            deadline = time.time() + 2
            while w.status().state != STATE_ABORTING and time.time() < deadline:
                time.sleep(0.02)
            self.assertEqual(w.status().state, STATE_ABORTING)
            self.assertTrue(all(x == b"\x1b" for x in b.writes))
            b.push(b"\r\n" + PROMPT)
            deadline = time.time() + 2
            while w.status().state != STATE_AT_PROMPT and time.time() < deadline:
                time.sleep(0.02)
            self.assertEqual(w.status().state, STATE_AT_PROMPT)
            self.assertEqual(w.status().loader, "motload")
        finally:
            w.stop()


class AppTests(unittest.TestCase):
    """The home page lists a MOTLoad preset and saves its GEV fields."""

    def setUp(self):
        import tempfile
        from bootsmith import profiles as profiles_mod
        from bootsmith.app import create_app
        from bootsmith.profiles import TerminalServer
        self.pm = profiles_mod
        self._tmp = tempfile.TemporaryDirectory()
        self._old = profiles_mod.profile_dir()
        profiles_mod.set_profile_dir(self._tmp.name)
        profiles_mod.save_profile(Profile(
            name="MKO-PROD-PCS", system="PCS", loader_hint="motload",
            terminal_servers=[TerminalServer(name="production", host="10.2.2.19", port=5003)],
            boot_params={"sipa": "10.2.71.12"}))
        self.client = create_app().test_client()

    def tearDown(self):
        self.pm.set_profile_dir(self._old)
        self._tmp.cleanup()

    def test_home_page_shows_fields(self):
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("MOTLoad (MVME6100)", html)
        self.assertIn('id="new-params-motload"', html)
        self.assertIn("param_nfsmount", html)


if __name__ == "__main__":
    unittest.main()
