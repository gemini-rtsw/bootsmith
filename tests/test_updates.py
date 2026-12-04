"""The update notice: it only looks, and says the right thing to run."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _isolate  # noqa: F401
from bootsmith import pipeline, store, updates
from bootsmith.app import create_app

REPO = "http://mirror.test:8081/rpm-repo/"
OLD = "bootsmith-0.1.0-3.git5daa65a.el9"
NEW = "bootsmith-0.1.0-4.202612040203.git1234abc.el9"


def fake_repo(**by_name):
    """by_name: package -> [(nvr, built)]; files sit flat in the repo."""
    rows = {n: [(nvr, b, nvr + ".noarch.rpm") for nvr, b in v] for n, v in by_name.items()}
    return {"state": "ok", "error": "", "by_name": rows}


class UpdatesCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old = store.state_dir()
        store.set_state_dir(self._tmp.name)
        self.addCleanup(self._restore)
        pipeline.clear_cache()
        env = {"BOOTSMITH_UPDATE_REPO": REPO, "BOOTSMITH_IMAGE": "ghcr.io/gemini-rtsw/bootsmith:0.1.0-git5daa65a"}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)

    def _restore(self):
        pipeline.clear_cache()
        store.set_state_dir(self._old)
        self._tmp.cleanup()

    def host(self, *lines):
        (Path(self._tmp.name) / "host-packages").write_text("".join(l + "\n" for l in lines))

    def repo(self, **by_name):
        p = mock.patch.object(pipeline, "_read_repo", lambda url: fake_repo(**by_name))
        p.start()
        self.addCleanup(p.stop)

    def item(self, name="bootsmith"):
        return next(i for i in updates.check()["items"] if i["name"] == name)


class CheckTests(UpdatesCase):
    def test_newer_build_gives_install_and_exact_rollback(self):
        self.host("bootsmith 0.1.0-3.git5daa65a.el9 100 150")
        self.repo(bootsmith=[(OLD, 100), (NEW, 200)])
        it = self.item()
        self.assertEqual(it["state"], "update")
        self.assertEqual(it["newest"]["nvr"], NEW)
        self.assertEqual(it["newest"]["url"], REPO + NEW + ".noarch.rpm")
        self.assertEqual(it["install_verb"], "install")
        self.assertEqual(it["installed_url"], REPO + OLD + ".noarch.rpm")
        self.assertEqual(it["rollback_verb"], "downgrade")
        self.assertEqual(it["image"], "ghcr.io/gemini-rtsw/bootsmith:0.1.0-git1234abc")
        self.assertTrue(it["compare_url"].endswith("/gemini-rtsw/bootsmith/compare/5daa65a...1234abc"))

    def test_newer_by_time_even_when_the_hash_sorts_lower(self):
        # Old style releases: rpm orders these by hash letters. Built later wins,
        # and dnf has to be told "downgrade" for it.
        self.host("bootsmith 0.1.0-3.gitfffffff.el9 100 150")
        self.repo(bootsmith=[("bootsmith-0.1.0-3.gitfffffff.el9", 100), ("bootsmith-0.1.0-3.git0000aaa.el9", 200)])
        it = self.item()
        self.assertEqual((it["state"], it["install_verb"], it["rollback_verb"]), ("update", "downgrade", "install"))

    def test_up_to_date_and_older_builds_are_not_offered(self):
        self.host("bootsmith 0.1.0-4.202612040203.git1234abc.el9 200 250")
        self.repo(bootsmith=[(OLD, 100), (NEW, 200)])
        it = self.item()
        self.assertEqual(it["state"], "current")
        self.assertEqual(it["newer"], [])

    def test_another_el_is_never_offered(self):
        self.host("bootsmith 0.1.0-3.git5daa65a.el9 100 150")
        self.repo(bootsmith=[(OLD, 100), ("bootsmith-0.1.0-4.202612040203.git1234abc.el8", 300)])
        self.assertEqual(self.item()["state"], "current")

    def test_installed_but_not_running_asks_for_a_restart(self):
        self.host("bootsmith 0.1.0-4.202612040203.git1234abc.el9 200 250")
        self.repo(bootsmith=[(OLD, 100), (NEW, 200)])
        u = updates.check()
        self.assertTrue(u["restart_pending"])

    def test_no_host_record_uses_the_running_image(self):
        self.repo(bootsmith=[(OLD, 100), (NEW, 200)])
        it = self.item()
        self.assertTrue(it["installed"]["guessed"])
        self.assertEqual((it["installed"]["nvr"], it["state"]), (OLD, "update"))

    def test_mirror_update_and_absent(self):
        self.host("bootsmith 0.1.0-3.git5daa65a.el9 100 150",
                  "rpm-repo-mirror 1.0.0-1.gitfbe7c8e.el9 50 60")
        self.repo(bootsmith=[(OLD, 100)],
                  **{"rpm-repo-mirror": [("rpm-repo-mirror-1.0.0-1.gitfbe7c8e.el9", 50),
                                         ("rpm-repo-mirror-1.0.2-1.202612040203.gitacaf3e4.el9", 90)]})
        it = self.item("rpm-repo-mirror")
        self.assertEqual((it["state"], it["install_verb"]), ("update", "install"))
        self.host("bootsmith 0.1.0-3.git5daa65a.el9 100 150")
        self.assertEqual(self.item("rpm-repo-mirror")["state"], "absent")

    def test_build_not_in_repo_warns_there_is_no_rollback(self):
        self.host("bootsmith 0.1.0-2.gitb5c801d.el9 10 20")
        self.repo(bootsmith=[(NEW, 200)])
        it = self.item()
        self.assertEqual(it["installed_url"], "")
        self.assertIn("not in the repo", it["note"])

    def test_unreachable_repo_and_garbage_host_file(self):
        (Path(self._tmp.name) / "host-packages").write_text("junk\nbootsmith x y z\n\0\0")
        p = mock.patch.object(pipeline, "_read_repo",
                              lambda url: {"state": "unreachable", "error": "repo unreachable: timed out"})
        p.start()
        self.addCleanup(p.stop)
        self.assertEqual(self.item()["state"], "unreachable")


class RpmOrderTests(unittest.TestCase):
    def test_like_rpm(self):
        c = updates.rpm_compare
        self.assertEqual(c(NEW, OLD), 1)
        self.assertEqual(c("x-1.0-3.gitfffffff.el9", "x-1.0-3.git0000aaa.el9"), 1)
        self.assertEqual(c("x-1.10-1.el9", "x-1.9-1.el9"), 1)
        self.assertEqual(c("x-1.0-1.el9", "x-1.0-1.el9"), 0)
        self.assertEqual(c("x-1.0-1.el8", "x-1.0-1.el9"), -1)


class PageTests(UpdatesCase):
    def test_badge_and_page(self):
        self.host("bootsmith 0.1.0-3.git5daa65a.el9 100 150")
        self.repo(bootsmith=[(OLD, 100), (NEW, 200)])
        c = create_app().test_client()
        b = c.get("/updates/badge").get_data(as_text=True)
        self.assertIn("Update available", b)
        page = c.get("/updates")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn(f"install {REPO}{NEW}.noarch.rpm", html)
        self.assertIn(f"downgrade {REPO}{OLD}.noarch.rpm", html)
        self.assertIn("docker pull ghcr.io/gemini-rtsw/bootsmith:0.1.0-git1234abc", html)
        self.assertIn("/updates/badge", c.get("/").get_data(as_text=True))

    def test_badge_is_quiet_when_current_or_broken(self):
        self.host("bootsmith 0.1.0-3.git5daa65a.el9 100 150")
        self.repo(bootsmith=[(OLD, 100)])
        c = create_app().test_client()
        self.assertIn("Versions", c.get("/updates/badge").get_data(as_text=True))
        with mock.patch.object(updates, "check", side_effect=RuntimeError("boom")):
            r = c.get("/updates/badge")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Versions", r.get_data(as_text=True))

    def test_page_without_repo_or_host_record(self):
        with mock.patch.dict(os.environ, {"BOOTSMITH_UPDATE_REPO": ""}):
            r = create_app().test_client().get("/updates")
        self.assertEqual(r.status_code, 200)
        self.assertIn("BOOTSMITH_UPDATE_REPO is not set", r.get_data(as_text=True))


@unittest.skipUnless(shutil.which("rpm"), "needs rpm")
class HostScriptTests(unittest.TestCase):
    def test_writes_a_readable_file_and_never_fails(self):
        script = Path(__file__).resolve().parents[1] / "deploy" / "bootsmith-host-packages.sh"
        with tempfile.TemporaryDirectory() as d:
            r = subprocess.run(["sh", str(script)], env={**os.environ, "STATE": d}, capture_output=True)
            self.assertEqual(r.returncode, 0)
            f = Path(d) / "host-packages"
            self.assertTrue(f.exists())
            for line in f.read_text().splitlines():
                self.assertEqual(len(line.split()), 4)
            self.assertEqual([p.name for p in Path(d).iterdir()], ["host-packages"])
        r = subprocess.run(["sh", str(script)], env={**os.environ, "STATE": "/nonexistent/x"})
        self.assertEqual(r.returncode, 0)


if __name__ == "__main__":
    unittest.main()
