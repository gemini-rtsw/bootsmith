"""The saved history: event log, console history, deployed RPMs."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import _isolate  # noqa: F401
from bootsmith import store


class StoreCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old = store.state_dir()
        store.set_state_dir(self._tmp.name)
        self.addCleanup(self._restore)

    def _restore(self):
        store.set_state_dir(self._old)
        self._tmp.cleanup()


class ParseNvrTests(unittest.TestCase):
    def test_both_release_styles_in_the_gemini_specs(self):
        a = store.parse_nvr("ecs_mk-2.9-8.git.abc1234.el9")
        self.assertEqual((a["name"], a["version"], a["git_hash"]), ("ecs_mk", "2.9", "abc1234"))
        b = store.parse_nvr("ecs-3.2-1.abc1234.gemini.el9.x86_64")
        self.assertEqual((b["name"], b["version"], b["git_hash"]), ("ecs", "3.2", "abc1234"))

    def test_name_with_dashes_and_no_hash(self):
        p = store.parse_nvr("epics-base-devel-7.0.7-0.git.054b1d4.el9")
        self.assertEqual((p["name"], p["version"], p["git_hash"]), ("epics-base-devel", "7.0.7", "054b1d4"))
        self.assertEqual(store.parse_nvr("tdct-1.0-1.el9")["git_hash"], "")

    def test_unparseable_comes_back_whole(self):
        self.assertEqual(store.parse_nvr("weird")["name"], "weird")


class EventTests(StoreCase):
    def test_newest_first_and_filters(self):
        store.event("push", "one", system="ECS")
        store.event("reboot", "two", system="SCS")
        store.event("push", "three", system="ECS", detail={"wrote": {"a": "1"}})
        self.assertEqual([e["summary"] for e in store.events()], ["three", "two", "one"])
        self.assertEqual([e["summary"] for e in store.events("ECS")], ["three", "one"])
        self.assertEqual([e["summary"] for e in store.events(kinds=["reboot"])], ["two"])
        self.assertEqual(store.events("ECS", limit=1)[0]["detail"], {"wrote": {"a": "1"}})

    def test_paging_by_id(self):
        for i in range(5):
            store.event("note", str(i))
        page1 = store.events(limit=2)
        page2 = store.events(limit=2, before_id=page1[-1]["id"])
        self.assertEqual([e["summary"] for e in page1 + page2], ["4", "3", "2", "1"])

    def test_log_failure_never_raises(self):
        store.set_state_dir(self._tmp.name)
        store._open().close()           # break the connection under the store
        store.event("note", "dropped")  # must not raise


class ConsoleTests(StoreCase):
    def test_tail_returns_recent_bytes_in_order(self):
        for i in range(5):
            store.console_append("h", 1, f"line{i}\n".encode())
        self.assertEqual(store.console_tail("h", 1, 1000), b"line0\nline1\nline2\nline3\nline4\n")
        self.assertEqual(store.console_tail("h", 1, 12), b"line3\nline4\n")
        self.assertEqual(store.console_tail("h", 2), b"")

    def test_ports_are_separate(self):
        store.console_append("h", 1, b"a")
        store.console_append("h", 2, b"b")
        self.assertEqual(store.console_tail("h", 1), b"a")
        self.assertIsNone(store.console_last("h", 3))
        self.assertIsNotNone(store.console_last("h", 2))

    def test_last_is_the_newest_chunk(self):
        store.console_append("h", 4, b"a")
        first = store.console_last("h", 4)
        store.console_append("h", 4, b"b")
        self.assertGreaterEqual(store.console_last("h", 4), first)

    def test_trim_keeps_the_newest(self):
        for i in range(10):
            store.console_append("h", 1, bytes([65 + i]) * 100)
        removed = store.console_trim("h", 1, max_bytes=350)
        self.assertEqual(removed, 7)
        self.assertEqual(store.console_tail("h", 1, 1000), b"H" * 100 + b"I" * 100 + b"J" * 100)
        self.assertEqual(store.console_trim("h", 1, max_bytes=350), 0)


class DeployedTests(StoreCase):
    def test_current_previous_and_noop_repeat(self):
        a, b = "ecs_mk-2.9-7.git.1111111.el9", "ecs_mk-2.9-8.git.2222222.el9"
        self.assertEqual(store.record_deployed("ECS", "installed", a)["previous"], "")
        self.assertIsNone(store.record_deployed("ECS", "installed", a))   # same again: ignored
        self.assertEqual(store.record_deployed("ECS", "installed", b)["previous"], a)
        cur = store.current_deployed("ECS", "ecs_mk", "installed")
        self.assertEqual((cur["nvr"], cur["git_hash"]), (b, "2222222"))
        self.assertEqual([r["nvr"] for r in store.deployed_history("ECS", "ecs_mk")], [b, a])

    def test_installed_and_booted_are_tracked_apart_and_logged(self):
        n = "ecs_mk-2.9-8.git.2222222.el9"
        store.record_deployed("ECS", "installed", n)
        store.record_deployed("ECS", "booted", n, source="boot-seen")
        now = store.deployed_now("ECS")["ECS"]["ecs_mk"]
        self.assertEqual(set(now), {"installed", "booted"})
        kinds = [e["kind"] for e in store.events("ECS")]
        self.assertEqual(sorted(kinds), ["booted", "installed"])
        self.assertEqual(store.events("ECS", kinds=["installed"])[0]["detail"]["git_hash"], "2222222")

    def test_bad_kind_refused(self):
        with self.assertRaises(ValueError):
            store.record_deployed("ECS", "wanted", "ecs_mk-2.9-8.git.2222222.el9")


class FallbackTests(unittest.TestCase):
    def test_unwritable_state_dir_keeps_history_in_memory(self):
        old = store.state_dir()
        try:
            store.set_state_dir("/proc/definitely/not/writable")
            store.event("note", "still works")
            self.assertFalse(store.persistent())
            self.assertEqual(store.events()[0]["summary"], "still works")
        finally:
            store.set_state_dir(old)

    def test_state_dir_is_created(self):
        with tempfile.TemporaryDirectory() as d:
            old = store.state_dir()
            try:
                store.set_state_dir(Path(d) / "a" / "b")
                store.event("note", "x")
                self.assertTrue(store.persistent())
                self.assertTrue((Path(d) / "a" / "b" / "bootsmith.db").exists())
            finally:
                store.set_state_dir(old)


if __name__ == "__main__":
    unittest.main()
