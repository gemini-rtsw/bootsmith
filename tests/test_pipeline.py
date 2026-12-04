"""GitHub / RPM repo lookups and the status they add up to, with the network faked."""

from __future__ import annotations

import gzip
import json
import tempfile
import unittest
import urllib.error
from unittest import mock

import _isolate  # noqa: F401
from bootsmith import diagram, pipeline, store
from bootsmith.profiles import Profile, TerminalServer, group_by_system

REPOMD = b"""<?xml version="1.0"?>
<repomd xmlns="http://linux.duke.edu/metadata/repo"><data type="primary">
<location href="repodata/abc-primary.xml.gz"/></data></repomd>"""

PRIMARY = b"""<?xml version="1.0"?>
<metadata xmlns="http://linux.duke.edu/metadata/common" packages="3">
<package type="rpm"><name>ecs_mk</name><arch>noarch</arch><version epoch="0" ver="2.9" rel="7.git.1111111.el9"/><time file="1" build="1000"/></package>
<package type="rpm"><name>ecs_mk</name><arch>noarch</arch><version epoch="0" ver="2.9" rel="8.git.2222222.el9"/><time file="1" build="2000"/></package>
<package type="rpm"><name>other</name><arch>noarch</arch><version epoch="0" ver="1" rel="1"/><time file="1" build="1"/></package>
</metadata>"""

RUNS = {"workflow_runs": [
    {"status": "completed", "conclusion": "success", "head_sha": "3333333aaaa", "head_branch": "main",
     "event": "push", "updated_at": "2026-12-02T10:00:00Z", "html_url": "http://gh/run/2", "display_title": "t"},
    {"status": "completed", "conclusion": "success", "head_sha": "2222222bbbb", "head_branch": "main",
     "event": "push", "updated_at": "2026-12-01T10:00:00Z", "html_url": "http://gh/run/1", "display_title": "t"},
]}


def fake_http(table):
    def get(url, headers=None, timeout=0):
        for key, body in table.items():
            if key in url:
                if isinstance(body, Exception):
                    raise body
                return body
        raise urllib.error.URLError("no route " + url)
    return get


class PipelineCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old = store.state_dir()
        store.set_state_dir(self._tmp.name)
        pipeline.clear_cache()
        self.addCleanup(lambda: (store.set_state_dir(self._old), self._tmp.cleanup(), pipeline.clear_cache()))

    def net(self, table):
        p = mock.patch.object(pipeline, "http_get", fake_http(table))
        p.start()
        self.addCleanup(p.stop)

    def good_net(self):
        self.net({"repomd.xml": REPOMD, "primary.xml.gz": gzip.compress(PRIMARY),
                  "actions/runs": json.dumps(RUNS).encode()})


class RepoTests(PipelineCase):
    def test_lists_a_packages_builds_newest_first(self):
        self.net({"repomd.xml": REPOMD, "primary.xml.gz": gzip.compress(PRIMARY)})
        r = pipeline.repo_state("http://repo/rpm-repo/", "ecs_mk")
        self.assertEqual(r["state"], "ok")
        self.assertEqual(r["nvrs"], ["ecs_mk-2.9-8.git.2222222.el9", "ecs_mk-2.9-7.git.1111111.el9"])

    def test_package_not_in_repo_is_missing_not_an_error(self):
        self.net({"repomd.xml": REPOMD, "primary.xml.gz": gzip.compress(PRIMARY)})
        self.assertEqual(pipeline.repo_state("http://repo/", "nope")["state"], "missing")

    def test_unreachable_repo_is_a_state(self):
        self.net({})
        r = pipeline.repo_state("http://repo/", "ecs_mk")
        self.assertEqual(r["state"], "unreachable")
        self.assertIn("repo", r["error"])

    def test_zstd_metadata(self):
        import zstandard
        md = REPOMD.replace(b"primary.xml.gz", b"primary.xml.zst")
        self.net({"repomd.xml": md, "primary.xml.zst": zstandard.ZstdCompressor().compress(PRIMARY)})
        self.assertEqual(len(pipeline.repo_state("http://repo/", "ecs_mk")["nvrs"]), 2)

    def test_no_repo_set(self):
        self.assertEqual(pipeline.repo_state("", "x")["state"], "unset")


class GithubTests(PipelineCase):
    def test_latest_and_latest_good(self):
        self.net({"actions/runs": json.dumps(RUNS).encode()})
        g = pipeline.github_state("gemini-rtsw/ecs_mk")
        self.assertEqual(g["state"], "ok")
        self.assertEqual(g["latest_success"]["sha"], "3333333aaaa")

    def test_private_or_missing_repo_explains_the_token(self):
        self.net({"actions/runs": urllib.error.HTTPError("u", 404, "nf", {}, None)})
        g = pipeline.github_state("gemini-rtsw/ecs_mk")
        self.assertEqual(g["state"], "error")
        self.assertIn("BOOTSMITH_GITHUB_TOKEN", g["error"])

    def test_results_are_cached(self):
        calls = []
        def get(url, headers=None, timeout=0):
            calls.append(url)
            return json.dumps(RUNS).encode()
        with mock.patch.object(pipeline, "http_get", get):
            pipeline.github_state("a/b"); pipeline.github_state("a/b")
        self.assertEqual(len(calls), 1)


DEPLOY = {"package": "ecs_mk", "server": "mkotcsboot-lv1", "install_path": "/gem_base/epics/ioc/ecs_mk",
          "repo": "http://repo/rpm-repo/", "github": "gemini-rtsw/ecs_mk"}


def preset(deploy=DEPLOY, name="ECS-main"):
    return Profile(name, [TerminalServer("production", "10.0.0.1", 2001)], loader_hint="ppcbug",
                   system="ECS", deploy=dict(deploy))


class InspectTests(PipelineCase):
    def notes(self, st):
        return " | ".join(t for _l, t in st.notes)

    def test_update_available_and_unpublished_build(self):
        self.good_net()
        store.record_deployed("@mkotcsboot-lv1", "installed", "ecs_mk-2.9-7.git.1111111.el9")
        st = pipeline.inspect(preset(), "ECS")
        self.assertTrue(st.update_available)
        self.assertEqual(st.newest_nvr, "ecs_mk-2.9-8.git.2222222.el9")
        self.assertFalse(st.build_in_repo)            # 3333333 built, only 2222222 published
        self.assertIn("passed but its RPM is not in the repo yet", self.notes(st))
        self.assertIn("Newer build in the repo", self.notes(st))

    def test_installed_newer_than_booted_needs_a_reboot(self):
        self.good_net()
        store.record_deployed("@mkotcsboot-lv1", "installed", "ecs_mk-2.9-7.git.1111111.el9")
        store.record_deployed("ECS", "booted", "ecs_mk-2.9-7.git.1111111.el9")
        store.record_deployed("@mkotcsboot-lv1", "installed", "ecs_mk-2.9-8.git.2222222.el9")
        st = pipeline.inspect(preset(), "ECS")
        self.assertTrue(st.needs_reboot)
        self.assertFalse(st.update_available)
        self.assertEqual([r["nvr"] for r in st.previous], ["ecs_mk-2.9-7.git.1111111.el9"])
        self.assertIn("reboot it to load", self.notes(st))

    def test_installed_build_missing_from_repo_is_called_out(self):
        self.good_net()
        store.record_deployed("@mkotcsboot-lv1", "installed", "ecs_mk-2.9-1.git.9999999.el9")
        self.assertIn("is not in the repo", self.notes(pipeline.inspect(preset(), "ECS")))

    def test_package_absent_from_repo(self):
        self.net({"repomd.xml": REPOMD, "primary.xml.gz": gzip.compress(PRIMARY),
                  "actions/runs": json.dumps(RUNS).encode()})
        st = pipeline.inspect(preset({**DEPLOY, "package": "ghost"}), "ECS")
        self.assertIn("ghost is not in the repo", self.notes(st))

    def test_no_deploy_info_says_how_to_add_it(self):
        st = pipeline.inspect(preset({}), "ECS")
        self.assertIn("No deploy info", self.notes(st))

    def test_fetch_false_does_not_touch_the_network(self):
        with mock.patch.object(pipeline, "http_get", side_effect=AssertionError("network")):
            st = pipeline.inspect(preset(), "ECS", fetch=False)
        self.assertEqual(st.repo["state"], "unset")


class DiagramTests(PipelineCase):
    def test_svg_has_each_step_and_state_classes(self):
        self.good_net()
        store.record_deployed("@mkotcsboot-lv1", "installed", "ecs_mk-2.9-7.git.1111111.el9")
        svg = str(diagram.render(group_by_system([preset()])))
        for needle in ("gemini-rtsw/ecs_mk", "repo/rpm-repo", "mkotcsboot-lv1", "ECS-main",
                       "10.0.0.1:2001", "update", "dg-warn", "GitHub Actions", "Console"):
            self.assertIn(needle, svg)
        self.assertTrue(svg.startswith("<svg"))

    def test_everything_unreachable_still_draws(self):
        self.net({})
        svg = str(diagram.render(group_by_system([preset()])))
        self.assertIn("dg-unknown", svg)

    def test_presets_without_deploy_are_listed_not_drawn(self):
        svg = str(diagram.render(group_by_system([preset({}, "ECS-bare")])))
        self.assertIn("No deploy info", svg)
        self.assertIn("ECS-bare", svg)

    def test_text_is_escaped(self):
        self.net({})
        p = preset({**DEPLOY, "server": "<script>alert(1)</script>"})
        self.assertNotIn("<script>", str(diagram.render(group_by_system([p]))))


if __name__ == "__main__":
    unittest.main()


MIXED = b"""<?xml version="1.0"?>
<metadata xmlns="http://linux.duke.edu/metadata/common" packages="3">
<package type="rpm"><name>ecs_mk</name><arch>noarch</arch><version epoch="0" ver="2.9" rel="7.git.1111111.el8"/><time file="1" build="1000"/></package>
<package type="rpm"><name>ecs_mk</name><arch>noarch</arch><version epoch="0" ver="2.9" rel="8.git.2222222.el9"/><time file="1" build="2000"/></package>
<package type="rpm"><name>ecs_mk</name><arch>noarch</arch><version epoch="0" ver="2.9" rel="6.git.0000000.el8_10"/><time file="1" build="500"/></package>
</metadata>"""


class ElFilterTests(PipelineCase):
    """The repo is one flat folder of el8 and el9 builds: an el9 build is not
    an update for an el8 server."""

    def mixed(self):
        self.net({"repomd.xml": REPOMD, "primary.xml.gz": gzip.compress(MIXED)})

    def test_el_of(self):
        self.assertEqual(pipeline.el_of("ecs_mk-2.9-8.git.abc1234.el9"), "el9")
        self.assertEqual(pipeline.el_of("bash-4.4.20-6.el8_10"), "el8")
        self.assertEqual(pipeline.el_of("ca-gateway-2.1.3.6749981-0.git.19.bc2f3ab.el8.x86_64"), "el8")
        self.assertEqual(pipeline.el_of("pr_mk-2.13-8"), "")
        self.assertEqual(pipeline.el_of("x-1-1.el10"), "el10")

    def test_repo_state_filters_by_el(self):
        self.mixed()
        r = pipeline.repo_state("http://repo/", "ecs_mk", "el8")
        self.assertEqual(r["nvrs"], ["ecs_mk-2.9-7.git.1111111.el8", "ecs_mk-2.9-6.git.0000000.el8_10"])
        self.assertEqual(r["other_el"], ["ecs_mk-2.9-8.git.2222222.el9"])
        self.assertEqual(len(pipeline.repo_state("http://repo/", "ecs_mk")["nvrs"]), 3)
        none = pipeline.repo_state("http://repo/", "ecs_mk", "el7")
        self.assertEqual(none["state"], "missing")
        self.assertEqual(len(none["other_el"]), 3)

    def test_el_taken_from_installed_build(self):
        self.mixed()
        store.record_deployed("@mkotcsboot-lv1", "installed", "ecs_mk-2.9-7.git.1111111.el8")
        st = pipeline.inspect(preset(), "ECS")
        self.assertEqual(st.el, "el8")
        self.assertEqual(st.newest_nvr, "ecs_mk-2.9-7.git.1111111.el8")
        self.assertFalse(st.update_available)       # the newer el9 build does not count

    def test_el_set_on_preset_wins(self):
        self.mixed()
        store.record_deployed("@mkotcsboot-lv1", "installed", "ecs_mk-2.9-7.git.1111111.el8")
        st = pipeline.inspect(preset(dict(DEPLOY, el="el9")), "ECS")
        self.assertEqual(st.newest_nvr, "ecs_mk-2.9-8.git.2222222.el9")

    def test_warns_when_el_unknown_and_repo_mixed(self):
        self.mixed()
        st = pipeline.inspect(preset(), "ECS")
        self.assertIn("more than one EL", " | ".join(t for _l, t in st.notes))

    def test_no_build_for_this_el(self):
        self.mixed()
        st = pipeline.inspect(preset(dict(DEPLOY, el="el7")), "ECS")
        self.assertIn("no el7 build", " | ".join(t for _l, t in st.notes))


class CleanDeployElTests(unittest.TestCase):
    def test_el_normalised_and_checked(self):
        from bootsmith.profiles import clean_deploy
        self.assertEqual(clean_deploy({"el": "EL9"})["el"], "el9")
        with self.assertRaises(ValueError):
            clean_deploy({"el": "rhel9"})


class PerServerInstalledTests(PipelineCase):
    """Installed is per boot server, booted per system: SCS has one preset
    for the new server and one for the old, and each shows its own server."""

    def test_two_presets_two_servers(self):
        new = preset(dict(DEPLOY, server="mkotcsboot-lv1"), name="SCS-new")
        old = preset(dict(DEPLOY, server="mkorpmfs-lv1"), name="SCS-old")
        store.record_deployed(store.server_key("mkotcsboot-lv1"), "installed", "ecs_mk-2.9-8.git.2222222.el9")
        store.record_deployed(store.server_key("MKORPMFS-LV1"), "installed", "ecs_mk-2.9-7.git.1111111.el9")
        a = pipeline.inspect(new, "ECS", fetch=False)
        b = pipeline.inspect(old, "ECS", fetch=False)
        self.assertEqual(a.installed["nvr"], "ecs_mk-2.9-8.git.2222222.el9")
        self.assertEqual(b.installed["nvr"], "ecs_mk-2.9-7.git.1111111.el9")

    def test_no_server_falls_back_to_system(self):
        p = preset({k: v for k, v in DEPLOY.items() if k != "server"})
        store.record_deployed("ECS", "installed", "ecs_mk-2.9-7.git.1111111.el9")
        self.assertEqual(pipeline.inspect(p, "ECS", fetch=False).installed["nvr"], "ecs_mk-2.9-7.git.1111111.el9")

    def test_server_key_and_installed_key(self):
        self.assertEqual(store.server_key(" MkoTcsBoot-LV1 "), "@mkotcsboot-lv1")
        self.assertEqual(store.installed_key("SCS", {"server": "mkorpmfs-lv1"}), "@mkorpmfs-lv1")
        self.assertEqual(store.installed_key("SCS", {}), "SCS")
