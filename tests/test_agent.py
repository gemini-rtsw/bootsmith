"""The boot-server agent (agent/report.py), with rpm, systemctl and docker faked."""

from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("bs_agent", HERE / "agent" / "report.py")
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)

RPM_V = """S.5....T.    /gem_base/epics/ioc/scs_mk/stscs
.......T.  c /gem_base/epics/ioc/scs_mk/scs.cfg
missing   d /usr/share/doc/scs_mk/README
missing     /gem_base/epics/ioc/scs_mk/scs.boot
..5......    /gem_base/epics/ioc/scs_mk/db/a.db
"""


def fake_run(cmd, timeout=60):
    if cmd[:2] == ["rpm", "-q"]:
        pkg = cmd[-1]
        if pkg == "scs_mk":
            return 0, "scs_mk-2.11-8.git7d40b15.el9\t1764700000\n"
        return 1, f"package {pkg} is not installed\n"
    if cmd[:2] == ["rpm", "-V"]:
        return 1, RPM_V
    if cmd[0] == "systemctl":
        return 0, "active\n"
    if cmd[0] == "docker":
        return (0, "running\n") if cmd[-1] == "nfsv2-tcs" else (1, "")
    return 127, ""


class AgentTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(agent, "run", fake_run)
        p.start()
        self.addCleanup(p.stop)

    def test_package_info_reads_install_time_and_changed_files(self):
        i = agent.package_info("scs_mk")
        self.assertEqual(i["nvr"], "scs_mk-2.11-8.git7d40b15.el9")
        self.assertEqual(i["installed_at"], 1764700000)
        # content/size changes and missing files count; config files and docs do not
        self.assertEqual(i["changed"], ["/gem_base/epics/ioc/scs_mk/stscs",
                                        "missing /gem_base/epics/ioc/scs_mk/scs.boot",
                                        "/gem_base/epics/ioc/scs_mk/db/a.db"])
        self.assertEqual(i["changed_files"], 3)
        self.assertIsNone(agent.package_info("nope"))

    def test_build_report(self):
        env = {"DISK_PATHS": "/ /does/not/exist", "SERVICES": "nfs-server", "CONTAINERS": "nfsv2-tcs gone"}
        b = agent.build("mkotcsboot-lv1", ["scs_mk", "pwfs"], env)
        self.assertEqual(b["server"], "mkotcsboot-lv1")
        self.assertEqual([p["package"] for p in b["packages"]], ["scs_mk"])
        self.assertEqual(b["missing"], ["pwfs"])
        self.assertEqual(b["disk"][1], {"path": "/does/not/exist", "missing": True})
        self.assertIn("free_gb", b["disk"][0])
        self.assertEqual({s["name"]: s["state"] for s in b["services"]},
                         {"nfs-server": "active", "nfsv2-tcs": "running", "gone": "absent"})
        self.assertTrue(b["host"]["kernel"])

    def test_asks_again_for_what_bootsmith_wants_and_remembers_it(self):
        sent = []
        def post(url, token, body):
            sent.append(body)
            return {"recorded": [], "wanted": ["pwfs", "scs_mk"]}
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(agent, "post", post), \
                mock.patch.dict(os.environ, {"BOOTSMITH_URL": "http://x", "BOOTSMITH_API_TOKEN": "t",
                                             "STATE_DIR": d, "PACKAGES": "scs_mk", "DISK_PATHS": "/"}):
            self.assertEqual(agent.main(["--quiet", "--server", "mkotcsboot-lv1"]), 0)
            self.assertEqual(len(sent), 2)              # second post adds pwfs
            self.assertEqual(sent[1]["missing"], ["pwfs"])
            self.assertEqual(json.load(open(os.path.join(d, "wanted.json"))), ["pwfs", "scs_mk"])
            sent.clear()
            agent.main(["--quiet", "--server", "mkotcsboot-lv1"])
            self.assertEqual(len(sent), 1)              # remembered: one post is enough now

    def test_needs_url_and_token(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"STATE_DIR": d}, clear=True), \
                mock.patch.object(agent, "CONF", "/nonexistent"):
            self.assertEqual(agent.main(["--quiet"]), 2)
            # the systemd units: an unconfigured host is not a failure, and does no work
            with mock.patch.object(agent, "build", side_effect=AssertionError("must not run")):
                self.assertEqual(agent.main(["--quiet", "--if-configured"]), 0)


if __name__ == "__main__":
    unittest.main()
