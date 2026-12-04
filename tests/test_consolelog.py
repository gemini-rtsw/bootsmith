"""Console recording: history survives a reconnect, markers are colored and
timestamped, the log reads back line by line."""

from __future__ import annotations

import tempfile
import time
import unittest
from types import SimpleNamespace

import _isolate  # noqa: F401
from bootsmith import consolelog, store
from bootsmith.transport import TelnetTransport


class RecorderTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old = store.state_dir()
        store.set_state_dir(self._tmp.name)
        self.addCleanup(lambda: (store.set_state_dir(self._old), self._tmp.cleanup()))

    def _feed(self, t, data: bytes):
        # What the read loop does with bytes from the board.
        with t._lock:
            t._ring.append(data)
            t._ring_len += len(data)
            for q in t._subscribers:
                q.append(data)

    def _record(self, lines, system="ECS"):
        t = TelnetTransport("wti", 2001)
        rec = consolelog.ConsoleRecorder(t, "wti", 2001, system, "p")
        rec.start()
        for ln in lines:
            self._feed(t, ln)
        time.sleep(0.8)
        return t, rec

    def test_output_is_saved_and_a_connect_banner_written(self):
        t, rec = self._record([b"hello\r\n", b"world\r\n"])
        rec.stop("test")
        text = store.console_tail("wti", 2001).decode()
        self.assertIn("hello", text)
        self.assertIn("world", text)
        self.assertIn("CONNECTED", text)
        self.assertIn("DISCONNECTED", text)

    def test_reconnect_shows_history_but_keeps_it_out_of_the_live_ring(self):
        t, rec = self._record([b"first session output\r\n"])
        rec.stop("closed")
        t2 = TelnetTransport("wti", 2001)
        rec2 = consolelog.ConsoleRecorder(t2, "wti", 2001, "ECS", "p")
        rec2.start()
        shown = (t2.saved_history() + t2.snapshot()).decode()   # what the browser draws
        live = t2.snapshot().decode()
        rec2.stop("done")
        self.assertIn("first session output", shown)     # shown in the terminal again
        self.assertIn("RECONNECTED", shown)
        self.assertLess(shown.index("first session"), shown.index("RECONNECTED"))
        # ...but never in the live ring the watcher and dialogues read.
        self.assertNotIn("first session output", live)
        # History is not saved twice by seeding.
        self.assertEqual(store.console_tail("wti", 2001, 10000).decode().count("first session output"), 1)

    def test_old_boot_banner_in_history_does_not_trigger_the_watcher(self):
        # A reboot caught at the boot prompt, then a disconnect. Reconnecting
        # must not replay that banner into the watcher: it would send abort
        # keys to a crate that is not booting and log a reboot that never was.
        from bootsmith.profiles import Profile, TerminalServer
        from bootsmith.watcher import BannerWatcher
        store.console_append("wti", 2001, b"VxWorks System Boot\r\nPress any key to stop auto-boot...\r\n 7\r\n[VxWorks Boot]: ")
        store.console_append("wti", 2001, b"Copyright Motorola Inc. 1988 - 1998\r\nPPC1-Bug>")
        t = TelnetTransport("wti", 2001)
        writes = []
        t.write = lambda b: writes.append(b)
        prof = Profile(name="p", loader_hint="vxworks",
                       terminal_servers=[TerminalServer(name="c", host="wti", port=2001)])
        rec = consolelog.ConsoleRecorder(t, "wti", 2001, "ECS", "p")
        rec.start()
        w = BannerWatcher(t, prof, on_state_change=rec.on_watcher_state)
        w.start()
        time.sleep(0.6)
        state = w.status().state
        w.stop()
        rec.stop("t")
        self.assertEqual(writes, [])
        self.assertNotIn(state, ("aborting", "missed", "at_prompt"))
        self.assertEqual(store.events("ECS", kinds=["reboot", "boot_missed", "booted"]), [])

    def test_watcher_banner_marks_a_reboot_in_color_and_the_event_log(self):
        t, rec = self._record([])
        rec.on_watcher_state(SimpleNamespace(state="waiting", loader=None))
        rec.on_watcher_state(SimpleNamespace(state="aborting", loader="vxworks"))
        rec.on_watcher_state(SimpleNamespace(state="aborting", loader="vxworks"))   # no second marker
        time.sleep(0.8)
        rec.stop("t")
        data = store.console_tail("wti", 2001).decode()
        self.assertEqual(data.count("REBOOT 20"), 1)
        self.assertIn("\x1b[1;97;41m", data)             # white on red
        self.assertEqual([e["kind"] for e in store.events("ECS", kinds=["reboot"])], ["reboot"])

    def test_missed_window_means_it_booted_and_records_what_was_installed(self):
        from bootsmith import profiles as profiles_mod
        pdir = tempfile.TemporaryDirectory()
        old = profiles_mod.profile_dir()
        profiles_mod.set_profile_dir(pdir.name)
        self.addCleanup(lambda: (profiles_mod.set_profile_dir(old), pdir.cleanup()))
        profiles_mod.save_profile(profiles_mod.Profile(
            "ECS-main", [profiles_mod.TerminalServer("production", "wti", 2001)],
            loader_hint="ppcbug", system="ECS", deploy={"package": "ecs_mk"}))
        store.record_deployed("ECS", "installed", "ecs_mk-2.9-8.git.2222222.el9")
        t, rec = self._record([])
        rec.on_watcher_state(SimpleNamespace(state="aborting", loader="ppcbug"))
        rec.on_watcher_state(SimpleNamespace(state="missed", loader="ppcbug"))
        rec.stop("t")
        booted = store.current_deployed("ECS", "ecs_mk", "booted")
        self.assertEqual(booted["nvr"], "ecs_mk-2.9-8.git.2222222.el9")
        self.assertEqual(booted["source"], "boot-seen")


class ReadBackTests(unittest.TestCase):
    def test_ansi_html_colors_and_escapes(self):
        html, marker = consolelog.ansi_html("\x1b[1;97;41m REBOOT <x> \x1b[0m tail")
        self.assertTrue(marker)
        self.assertIn('class="a-bold a-fw a-br"', str(html))
        self.assertIn("&lt;x&gt;", str(html))
        plain, m2 = consolelog.ansi_html("boot: \x1b[2Jscreen\x07 ok")
        self.assertFalse(m2)
        self.assertEqual(str(plain), "boot: screen ok")

    def test_log_lines_are_stamped_and_split(self):
        tmp = tempfile.TemporaryDirectory()
        old = store.state_dir()
        store.set_state_dir(tmp.name)
        try:
            store.console_append("h", 9, b"par", ts=100.0)
            store.console_append("h", 9, b"t one\r\nline two\r\n", ts=200.0)
            store.console_append("h", 9, consolelog.marker_bytes("reboot", ts=300.0), ts=300.0)
            lines = consolelog.log_lines("h", 9)
            self.assertEqual([l["text"].strip() for l in lines][:2], ["part one", "line two"])
            self.assertEqual(lines[0]["ts"], 100.0)           # stamped when the line began
            self.assertTrue(lines[2]["marker"])
            self.assertIn("REBOOT", lines[2]["text"])
        finally:
            store.set_state_dir(old)
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()


class SnapshotBootedTests(unittest.TestCase):
    """Which installed build a boot loaded, when two presets use two servers."""

    def setUp(self):
        import tempfile
        from bootsmith import profiles as profiles_mod
        from bootsmith.profiles import Profile, TerminalServer
        self._tmp = tempfile.TemporaryDirectory()
        self._old_state, self._old_prof = store.state_dir(), profiles_mod.profile_dir()
        store.set_state_dir(self._tmp.name + "/state")
        profiles_mod.set_profile_dir(self._tmp.name + "/profiles")
        self.addCleanup(lambda: (store.set_state_dir(self._old_state),
                                 profiles_mod.set_profile_dir(self._old_prof), self._tmp.cleanup()))
        ts = [TerminalServer("production", "10.2.2.19", 5007)]
        for name, server in (("SCS-new", "mkotcsboot-lv1"), ("SCS-old", "mkorpmfs-lv1")):
            profiles_mod.save_profile(Profile(name, ts, "ppcbug", system="SCS",
                                              deploy={"package": "scs_mk", "server": server}))
        store.record_deployed("@mkotcsboot-lv1", "installed", "scs_mk-2.11-8.git7d40b15.el9")
        store.record_deployed("@mkorpmfs-lv1", "installed", "scs_mk-2.11-7.git3a1c9e2.el8")
        self.rec = consolelog.ConsoleRecorder(object(), "10.2.2.19", 5007, system="SCS")

    def test_boot_sent_uses_that_presets_server(self):
        self.rec.snapshot_booted("boot sent", preset="SCS-old")
        self.assertEqual(store.current_deployed("SCS", "scs_mk", "booted")["nvr"], "scs_mk-2.11-7.git3a1c9e2.el8")

    def test_self_boot_with_two_servers_is_not_guessed(self):
        self.rec.snapshot_booted("booted on its own")
        self.assertIsNone(store.current_deployed("SCS", "scs_mk", "booted"))
        self.assertEqual(store.events("SCS", ["boot_unknown"])[0]["kind"], "boot_unknown")
