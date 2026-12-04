"""The Builds panel: every build newest first, placed against the boot server,
with commands to copy. It never connects anywhere or installs anything."""

from __future__ import annotations

import gzip
import shlex
import unittest
from unittest import mock

import _isolate  # noqa: F401
from bootsmith import pipeline, store

from test_history_routes import RouteCase
from test_pipeline import REPOMD, RUNS, fake_http

import json


def pkg(rel, built):
    return (f'<package type="rpm"><name>ecs_mk</name><arch>noarch</arch>'
            f'<version epoch="0" ver="2.9" rel="{rel}"/><time file="1" build="{built}"/>'
            f'<location href="ecs_mk-2.9-{rel}.noarch.rpm"/></package>')


PRIMARY = ('<?xml version="1.0"?><metadata xmlns="http://linux.duke.edu/metadata/common">'
           + pkg("7.git.1111111.el9", 1000) + pkg("8.git.2222222.el9", 2000)
           + pkg("8.git.0333333.el9", 3000) + pkg("9.git.4444444.el8", 4000)
           + "</metadata>").encode()
OLD, CUR, NEW = ("ecs_mk-2.9-7.git.1111111.el9", "ecs_mk-2.9-8.git.2222222.el9",
                 "ecs_mk-2.9-8.git.0333333.el9")
REPO = "http://repo/rpm-repo/"


class BuildsCase(RouteCase):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(pipeline, "http_get", fake_http({
            "repomd.xml": REPOMD, "primary.xml.gz": gzip.compress(PRIMARY),
            "actions/runs": json.dumps(RUNS).encode()}))
        p.start()
        self.addCleanup(p.stop)
        pipeline.clear_cache()

    def installed(self, nvr):
        store.record_deployed(store.server_key("mkotcsboot-lv1"), "installed", nvr, package="ecs_mk")

    def panel(self):
        r = self.c.get("/builds/ECS/MKO-PROD-ECS")
        self.assertEqual(r.status_code, 200)
        return r.get_data(as_text=True)


class PanelTests(BuildsCase):
    def test_newest_first_installed_marked_newer_above(self):
        self.installed(CUR)
        from bootsmith import builds, profiles
        p = next(x for x in profiles.system_presets("ECS") if x.name == "MKO-PROD-ECS")
        b = builds.build_list(p, "ECS")
        self.assertEqual([r["nvr"] for r in b["rows"]], [NEW, CUR, OLD])   # el8 build left out
        self.assertEqual([(r["newer"], r["installed"]) for r in b["rows"]],
                         [(True, False), (False, True), (False, False)])
        self.assertEqual(b["newer"], 1)
        new = b["rows"][0]
        # Built later but sorts lower for rpm (hash letters): dnf needs "downgrade".
        self.assertEqual(new["verb"], "downgrade")
        self.assertEqual(b["rows"][2]["verb"], "downgrade")
        c = new["commands"]
        self.assertEqual(c["ssh"], "ssh software@mkotcsboot-lv1")
        self.assertIn(f"sudo dnf downgrade --nogpgcheck {REPO}{NEW}.noarch.rpm", c["steps"])
        self.assertEqual(c["rollback"], f"sudo dnf install --nogpgcheck {REPO}{CUR}.noarch.rpm")
        # The one-liner is one safely quoted remote command.
        argv = shlex.split(c["oneliner"])
        self.assertEqual(argv[:3], ["ssh", "-t", "software@mkotcsboot-lv1"])
        self.assertIn("rpm -q ecs_mk; sudo dnf downgrade", argv[3])
        self.assertIsNone(b["rows"][1]["commands"])

    def test_page_shows_copy_buttons_and_record_without_agent(self):
        self.installed(CUR)
        html = self.panel()
        self.assertIn("installed on mkotcsboot-lv1", html)
        self.assertIn("bsCopy(this)", html)
        self.assertIn("Record as installed", html)
        self.assertNotIn("sudo bootsmith-report", html)

    def test_with_an_agent_it_reports_instead_of_record(self):
        self.installed(CUR)
        store.server_report("mkotcsboot-lv1", {"host": {"el": "el9"}}, source="agent")
        html = self.panel()
        self.assertIn("sudo bootsmith-report", html)
        self.assertNotIn("Record as installed", html)

    def test_record_as_installed_comes_back_to_the_panel(self):
        self.installed(CUR)
        r = self.c.post("/deploy/record", data={"system": "ECS", "package": "ecs_mk", "server": "mkotcsboot-lv1",
                                                "nvr": NEW, "kind": "installed", "back": "builds",
                                                "preset": "MKO-PROD-ECS"})
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn("Recorded installed", html)
        self.assertIn('class="build  is-installed"', html.replace("is-newer ", ""))

    def test_unknown_installed_lists_builds_without_newer(self):
        from bootsmith import builds, profiles
        p = next(x for x in profiles.system_presets("ECS") if x.name == "MKO-PROD-ECS")
        b = builds.build_list(p, "ECS")
        self.assertEqual(b["newer"], 0)
        self.assertEqual(b["rows"][0]["verb"], "install")
        self.assertEqual(b["rows"][0]["commands"]["rollback"], "")

    def test_button_counts_newer_and_never_breaks(self):
        self.installed(OLD)
        t = self.c.get("/builds/ECS/MKO-PROD-ECS/button").get_data(as_text=True)
        self.assertIn("2 newer", t)
        self.assertIn("builds-newer", t)
        with mock.patch("bootsmith.builds.build_list", side_effect=RuntimeError("x")):
            r = self.c.get("/builds/ECS/MKO-PROD-ECS/button")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("newer", r.get_data(as_text=True).split(">")[-2])
        self.assertIn("/builds/ECS/MKO-PROD-ECS/button", self.c.get("/").get_data(as_text=True))

    def test_unknown_preset_and_unreachable_repo(self):
        self.assertEqual(self.c.get("/builds/ECS/NOPE").status_code, 404)
        self.assertEqual(self.c.get("/builds/NOPE/MKO-PROD-ECS").status_code, 404)
        pipeline.clear_cache()
        with mock.patch.object(pipeline, "http_get", fake_http({})):
            html = self.panel()
        self.assertIn("Cannot list builds", html)


if __name__ == "__main__":
    unittest.main()
