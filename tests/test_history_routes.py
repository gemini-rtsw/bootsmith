"""The pages and endpoints for history, deploy state and the diagram, and the
events the existing routes now leave in the log."""

from __future__ import annotations

import gzip
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _isolate  # noqa: F401
from bootsmith import consolelog, pipeline, store
from bootsmith import profiles as profiles_mod
from bootsmith import session as session_mod
from bootsmith.app import create_app
from bootsmith.profiles import Profile, TerminalServer
from bootsmith.session import Session
from bootsmith.watcher import BannerWatcher, STATE_AT_PROMPT, STATE_RUNNING

from test_pipeline import DEPLOY, PRIMARY, REPOMD, RUNS, fake_http
from test_push_after_boot import FakeBoard
from test_reboot import _Board

TS = TerminalServer("production", "10.2.2.86", 10003)
OLD = "ecs_mk-2.9-7.git.1111111.el9"
NEW = "ecs_mk-2.9-8.git.2222222.el9"


class RouteCase(unittest.TestCase):
    def setUp(self):
        self._state = tempfile.TemporaryDirectory()
        self._prof = tempfile.TemporaryDirectory()
        self._old = (store.state_dir(), profiles_mod.profile_dir())
        store.set_state_dir(self._state.name)
        profiles_mod.set_profile_dir(self._prof.name)
        pipeline.clear_cache()
        profiles_mod.save_profile(Profile(
            "MKO-PROD-ECS", [TS], "ppcbug", system="ECS", deploy=dict(DEPLOY),
            boot_params={"boot_file_name": "/gem/ecs"}))
        profiles_mod.save_profile(Profile("MKO-PROD-SCS", [TerminalServer("production", "10.2.2.90", 10004)],
                                          "vxworks", system="SCS"))
        net = mock.patch.object(pipeline, "http_get", fake_http({
            "repomd.xml": REPOMD, "primary.xml.gz": gzip.compress(PRIMARY),
            "actions/runs": json.dumps(RUNS).encode()}))
        net.start()
        self.addCleanup(net.stop)
        self.c = create_app().test_client()

    def tearDown(self):
        store.set_state_dir(self._old[0])
        profiles_mod.set_profile_dir(self._old[1])
        self._state.cleanup()
        self._prof.cleanup()
        pipeline.clear_cache()

    def raw(self, name="MKO-PROD-ECS"):
        return json.loads((Path(self._prof.name) / f"{name}.json").read_text())

    def get(self, url, **kw):
        r = self.c.get(url, **kw)
        self.assertEqual(r.status_code, 200, url)
        return r.get_data(as_text=True)


class DeployFieldTests(RouteCase):
    def test_deploy_block_saved_and_shown(self):
        r = self.c.post("/profiles/MKO-PROD-ECS/update", data={
            "loader_hint": "ppcbug", "deploy_sent": "1", "deploy_package": "ecs_mk",
            "deploy_server": "mkotcsboot-lv1", "deploy_repo": "http://repo/rpm-repo/",
            "deploy_github": "gemini-rtsw/ecs_mk", "deploy_install_path": "", "deploy_workflow": ""})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.raw()["deploy"], {"package": "ecs_mk", "server": "mkotcsboot-lv1",
                         "repo": "http://repo/rpm-repo/", "github": "gemini-rtsw/ecs_mk"})
        self.assertIn('name="deploy_github" value="gemini-rtsw/ecs_mk"', r.get_data(as_text=True))

    def test_empty_deploy_is_left_out_of_the_file(self):
        self.assertNotIn("deploy", self.raw("MKO-PROD-SCS"))
        self.c.post("/profiles/MKO-PROD-SCS/update", data={"loader_hint": "vxworks", "deploy_sent": "1"})
        self.assertNotIn("deploy", self.raw("MKO-PROD-SCS"))

    def test_form_without_deploy_keeps_it(self):
        self.c.post("/profiles/MKO-PROD-ECS/update", data={"loader_hint": "ppcbug"})
        self.assertEqual(self.raw()["deploy"]["package"], "ecs_mk")

    def test_bad_github_or_repo_refused_and_not_saved(self):
        for field, bad in (("deploy_github", "not a repo"), ("deploy_repo", "ftp://x")):
            r = self.c.post("/profiles/MKO-PROD-ECS/update",
                            data={"loader_hint": "ppcbug", "deploy_sent": "1", field: bad})
            self.assertEqual(r.status_code, 400, field)
        self.assertEqual(self.raw()["deploy"]["github"], "gemini-rtsw/ecs_mk")

    def test_duplicate_keeps_deploy(self):
        self.c.post("/profiles/MKO-PROD-ECS/duplicate")
        copy = [p for p in profiles_mod.list_profiles() if p.name.endswith("-copy")][0]
        self.assertEqual(copy.deploy["package"], "ecs_mk")

    def test_list_shows_rpm_line_and_diagram_buttons(self):
        store.record_deployed("@mkotcsboot-lv1", "installed", NEW)
        store.record_deployed("ECS", "booted", OLD)
        page = self.get("/")
        self.assertIn("ecs_mk", page)
        self.assertIn("installed 2.9-8.git.2222222.el9", page)
        self.assertIn("reboot to load 2.9-8.git.2222222.el9", page)
        self.assertIn("/diagram/ECS", page)
        self.assertIn("Diagram (all)", page)


class EventLogTests(RouteCase):
    def test_preset_edit_logs_what_changed(self):
        self.c.post("/profiles/MKO-PROD-ECS/update", data={
            "loader_hint": "ppcbug", "reboot": "exit", "param_boot_file_name": "/gem/ecs2"})
        e = store.events("ECS", kinds=["preset_saved"])[0]
        self.assertEqual(e["detail"]["changed"]["reboot"], ["", "exit"])
        self.assertEqual(e["detail"]["changed"]["boot_params.boot_file_name"], ["/gem/ecs", "/gem/ecs2"])

    def test_unchanged_save_logs_nothing(self):
        self.c.post("/profiles/MKO-PROD-ECS/update", data={"loader_hint": "ppcbug"})
        self.assertEqual(store.events("ECS", kinds=["preset_saved"]), [])

    def test_create_delete_and_connection_edits_are_logged(self):
        self.c.post("/systems/ECS/presets", data={
            "name": "MKO-PROD-ECS-new", "loader_hint": "ppcbug", "used_on": "10.2.2.86:10003"})
        self.c.post("/profiles/MKO-PROD-ECS-new/delete")
        self.c.post("/systems/ECS/connections", data={
            "conn_name": "lab", "conn_host": "10.2.4.1", "conn_port": "2301", "used_by": "MKO-PROD-ECS"})
        kinds = [e["kind"] for e in store.events("ECS")]
        for k in ("preset_created", "preset_deleted", "connection_saved"):
            self.assertIn(k, kinds)

    def test_log_page_all_filtered_and_fragment(self):
        store.event("reboot", "boot banner seen", system="ECS")
        store.event("push", "push: wrote host_name", system="SCS", detail={"wrote": {"host_name": "x"}, "readback": {"host_name": "x"}})
        page = self.get("/log")
        self.assertIn("<title>Bootsmith log</title>", page)
        self.assertIn("boot banner seen", page)
        self.assertIn("push: wrote host_name", page)
        only = self.get("/log?system=ECS", headers={"HX-Request": "true"})
        self.assertNotIn("<html", only)
        self.assertIn("boot banner seen", only)
        self.assertNotIn("push: wrote host_name", only)
        self.assertNotIn("boot banner seen", self.get("/log?group=params"))

    def test_api_events_json(self):
        store.event("note", "hello", system="ECS")
        data = self.c.get("/api/events?system=ecs").get_json()
        self.assertEqual(data[0]["summary"], "hello")


class DiagramRouteTests(RouteCase):
    def test_system_and_global_diagram(self):
        store.record_deployed("@mkotcsboot-lv1", "installed", OLD)
        one = self.get("/diagram/ECS")
        self.assertIn("<svg", one)
        self.assertIn("Newer build in the repo", one)
        self.assertIn("sudo dnf install -y " + NEW, one)
        self.assertIn("Record as installed", one)
        allsys = self.get("/diagram")
        self.assertIn("SCS", allsys)
        self.assertEqual(self.c.get("/diagram/NOPE").status_code, 404)

    def test_record_installed_updates_the_card_and_keeps_history_for_rollback(self):
        for nvr in (OLD, NEW):
            r = self.c.post("/deploy/record", data={"system": "ECS", "package": "ecs_mk", "nvr": nvr})
            self.assertEqual(r.status_code, 200)
        body = r.get_data(as_text=True)
        self.assertIn(f"Recorded installed: {NEW} (was {OLD})", body)
        self.assertIn("sudo dnf downgrade -y " + OLD, body)
        self.assertEqual(store.current_deployed("@mkotcsboot-lv1", "ecs_mk", "installed")["nvr"], NEW)
        r = self.c.post("/deploy/record", data={"system": "ECS", "package": "ecs_mk", "nvr": NEW,
                                                "server": "elsewhere-lv1"})
        self.assertEqual(r.status_code, 404)

    def test_record_rejects_bad_nvr_and_wrong_package(self):
        self.assertEqual(self.c.post("/deploy/record", data={"system": "ECS", "nvr": "x y"}).status_code, 400)
        self.assertEqual(self.c.post("/deploy/record", data={"system": "ECS", "package": "ecs_mk",
                                                              "nvr": "other-1-1.el9"}).status_code, 400)
        self.assertEqual(self.c.post("/deploy/record", data={"system": "NOPE", "nvr": NEW}).status_code, 404)


class ApiTests(RouteCase):
    def post(self, body, token="s3cret"):
        return self.c.post("/api/report", json=body,
                           headers={"Authorization": f"Bearer {token}"} if token else {})

    def test_report_is_off_without_a_token_configured(self):
        with mock.patch.dict(os.environ, {"BOOTSMITH_API_TOKEN": ""}):
            self.assertEqual(self.post({"system": "ECS"}).status_code, 403)

    def test_report_needs_the_right_token(self):
        with mock.patch.dict(os.environ, {"BOOTSMITH_API_TOKEN": "s3cret"}):
            self.assertEqual(self.post({"system": "ECS"}, token="wrong").status_code, 401)
            self.assertEqual(self.post({"system": "ECS"}, token="").status_code, 401)

    def test_agent_report_records_and_repeats_are_unchanged(self):
        body = {"server": "mkotcsboot-lv1", "source": "agent:mkotcsboot-lv1",
                "packages": [{"package": "ecs_mk", "nvr": NEW}, {"package": "bash", "nvr": "bash-5.1-1.el9"}]}
        with mock.patch.dict(os.environ, {"BOOTSMITH_API_TOKEN": "s3cret"}):
            self.assertEqual(self.post(body).get_json(),
                             {"recorded": [NEW], "unchanged": [], "ignored": ["bash-5.1-1.el9"],
                              "wanted": ["ecs_mk"]})
            self.assertEqual(self.post(body).get_json(),
                             {"recorded": [], "unchanged": [NEW], "ignored": ["bash-5.1-1.el9"],
                              "wanted": ["ecs_mk"]})
            # the server name is matched as the presets give it, any case
            self.assertEqual(self.post({**body, "server": "MKOTCSBOOT-LV1"}).status_code, 200)
            unknown = self.post({**body, "server": "nope-lv1"})
            self.assertEqual(unknown.status_code, 404)
            self.assertIn("mkotcsboot-lv1", unknown.get_json()["known"])
            self.assertEqual(self.post({"system": "ECS", "packages": []}).status_code, 404)  # installed needs a server
            self.assertEqual(self.post({**body, "kind": "wanted"}).status_code, 400)
            booted = self.post({"system": "ECS", "kind": "booted", "packages": [{"nvr": OLD}]})
            self.assertEqual(booted.get_json()["recorded"], [OLD])
        self.assertEqual(store.current_deployed("@mkotcsboot-lv1", "ecs_mk", "installed")["source"],
                         "agent:mkotcsboot-lv1")
        self.assertEqual(store.current_deployed("ECS", "ecs_mk", "booted")["nvr"], OLD)
        # the installed build shows on the preset that boots from that server
        st = pipeline.inspect(profiles_mod.get_profile("MKO-PROD-ECS"), "ECS", fetch=False)
        self.assertEqual(st.installed["nvr"], NEW)
        self.assertTrue(st.needs_reboot)
        # and in the system's own log
        self.assertIn("ecs_mk", self.get("/log?system=ECS"))

    def test_agent_health_report_shows_on_the_preset_and_logs_new_problems(self):
        body = {"server": "mkotcsboot-lv1", "source": "agent:mkotcsboot-lv1",
                "packages": [{"package": "ecs_mk", "nvr": NEW, "changed_files": 1,
                              "changed": ["/gem_base/epics/ioc/ecs_mk/stecs"]}],
                "host": {"el": "el9", "os": "Rocky Linux 9.6"},
                "disk": [{"path": "/gem_base", "free_gb": 2.0, "used_pct": 97.0}],
                "services": [{"name": "nfsv2-tcs", "kind": "container", "state": "exited"}]}
        with mock.patch.dict(os.environ, {"BOOTSMITH_API_TOKEN": "s3cret"}):
            self.assertEqual(self.post(body).status_code, 200)
            self.post(body)  # same problems again: logged once
        st = pipeline.inspect(profiles_mod.get_profile("MKO-PROD-ECS"), "ECS", fetch=False)
        notes = " | ".join(t for _l, t in st.notes)
        self.assertIn("changed on mkotcsboot-lv1 since it was installed", notes)
        self.assertIn("97.0% full", notes)
        self.assertIn("container nfsv2-tcs on mkotcsboot-lv1 is exited", notes)
        self.assertEqual(st.el, "el9")
        probs = store.events(store.server_key("mkotcsboot-lv1"), ["server_problem"])
        self.assertEqual(len(probs), 2)
        self.assertIn("server_problem", self.get("/log?system=ECS"))
        self.assertIn("problem", self.get("/diagram/ECS"))

    def test_malformed_reports_are_refused_and_never_stored(self):
        base = {"server": "mkotcsboot-lv1", "packages": [{"package": "ecs_mk", "nvr": NEW}]}
        bad = [
            [1, 2],                                                    # not an object
            {"server": "mkotcsboot-lv1", "packages": ["ecs_mk-1-1.el9"]},
            {**base, "services": ["nfs"]},
            {**base, "disk": [{"path": "/gem_base", "used_pct": "x"}]},
            {**base, "host": ["el9"]},
            {**base, "missing": "ecs_mk"},
            {**base, "packages": [{"package": "ecs_mk", "nvr": NEW, "changed": "a"}]},
        ]
        with mock.patch.dict(os.environ, {"BOOTSMITH_API_TOKEN": "s3cret"}):
            for b in bad:
                with self.subTest(b=b):
                    self.assertEqual(self.post(b).status_code, 400)
            # "bearer" in any case is accepted
            r = self.c.post("/api/report", json=base, headers={"Authorization": "bearer s3cret"})
            self.assertEqual(r.status_code, 200)
            # far too large: refused before it is read
            big = self.c.post("/api/report", data=b"x" * (3 * 1024 * 1024), content_type="application/json",
                              headers={"Authorization": "Bearer s3cret"})
            self.assertEqual(big.status_code, 413)
        self.assertIsNone(store.server_status("mkotcsboot-lv1"))  # nothing malformed was kept
        for path in ("/", "/diagram", "/diagram/ECS", "/api/systems"):
            self.assertEqual(self.c.get(path).status_code, 200, path)

    def test_a_bad_stored_report_cannot_break_a_page(self):
        # A report stored by an older Bootsmith, before reports were checked.
        store.server_report("mkotcsboot-lv1", {"host": "el9", "disk": "full", "services": [1],
                                               "missing": 5, "packages": [None]}, source="old")
        st = pipeline.inspect(profiles_mod.get_profile("MKO-PROD-ECS"), "ECS", fetch=False)
        self.assertTrue(any("Could not read the last report" in t for _l, t in st.notes))
        for path in ("/", "/diagram", "/diagram/ECS", "/api/systems"):
            self.assertEqual(self.c.get(path).status_code, 200, path)

    def test_systems_json_summarises_each_boot_choice(self):
        store.record_deployed("@mkotcsboot-lv1", "installed", OLD)
        data = self.c.get("/api/systems?fetch=1").get_json()
        ecs = [s for s in data if s["system"] == "ECS"][0]["presets"][0]
        self.assertEqual(ecs["installed"], OLD)
        self.assertEqual(ecs["newest_in_repo"], NEW)
        self.assertTrue(ecs["update_available"])


class ConsoleLogRouteTests(RouteCase):
    def test_page_and_download(self):
        store.console_append("10.2.2.86", 10003, b"banner line\r\n" + consolelog.marker_bytes("reboot"))
        page = self.get("/console/log?host=10.2.2.86&port=10003")
        self.assertIn("banner line", page)
        self.assertIn('class="cl cl-mark"', page)
        txt = self.c.get("/console/log?host=10.2.2.86&port=10003&format=txt")
        self.assertIn("attachment", txt.headers["Content-Disposition"])
        self.assertRegex(txt.get_data(as_text=True), r"\[\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\] banner line")
        self.assertEqual(self.c.get("/console/log").status_code, 400)


class SessionEventTests(RouteCase):
    """A real (unconnected) transport so the recorder runs; only the socket is faked."""

    def setUp(self):
        super().setUp()
        from bootsmith.transport import TelnetTransport
        self.transports = []

        def connect(ts, cancel=None):
            t = TelnetTransport(ts.host, ts.port)
            self.transports.append(t)
            return t

        class Watcher:
            def __init__(self, transport, profile, on_state_change=None):
                self.profile = profile

            def start(self): pass
            def stop(self): pass
            def force_prompt(self): pass
            def status(self):
                from types import SimpleNamespace
                return SimpleNamespace(state="running", loader="ppcbug", abort_chars_sent=0, notes=[])

        for p in (mock.patch.object(session_mod.SessionManager, "_connect", staticmethod(connect)),
                  mock.patch.object(session_mod, "BannerWatcher", Watcher)):
            p.start()
            self.addCleanup(p.stop)
        self.app = create_app()
        self.c = self.app.test_client()
        self.sessions = self.app.config["sessions"]
        self.addCleanup(lambda: [self.sessions.close(s) for s in list(self.sessions.all())])

    def open(self):
        return self.c.post("/session/open", data={"name": "MKO-PROD-ECS", "terminal_server": "production"})

    def test_connect_disconnect_are_logged_and_history_survives_reconnect(self):
        self.assertEqual(self.open().status_code, 200)
        t = self.transports[0]
        with t._lock:
            t._ring.append(b"IOC output 1\r\n")
            for q in t._subscribers:
                q.append(b"IOC output 1\r\n")
        import time; time.sleep(0.8)
        self.c.post("/session/close")
        kinds = [e["kind"] for e in store.events("ECS")]
        self.assertEqual(kinds[:2], ["disconnect", "connect"])
        self.open()
        t2 = self.transports[1]
        again = (t2.saved_history() + t2.snapshot()).decode()   # what the browser is sent
        self.assertNotIn("IOC output 1", t2.snapshot().decode())  # never in the live ring
        self.assertIn("IOC output 1", again)              # the new console starts with the old history
        self.assertIn("RECONNECTED", again)
        self.assertIn("IOC output 1", self.get("/console/log?host=10.2.2.86&port=10003"))

    def test_shared_console_is_recorded_once(self):
        self.open()
        other = self.app.test_client(); other.get("/")
        other.post("/session/open", data={"name": "MKO-PROD-ECS", "terminal_server": "production"})
        self.assertEqual(len(self.transports), 1)
        self.assertEqual(len(store.events("ECS", kinds=["connect"])), 1)
        self.c.post("/session/close")
        self.assertEqual(store.events("ECS", kinds=["disconnect"]), [])   # the other tab still has it
        other.post("/session/close")
        self.assertEqual(len(store.events("ECS", kinds=["disconnect"])), 1)


class BootRebootEventTests(RouteCase):
    def _session(self, at_prompt):
        app = create_app()
        profile = profiles_mod.get_profile("MKO-PROD-ECS")
        profile.reboot = "exit"
        self.board = _Board()
        self.board.at_prompt = at_prompt
        self.watcher = BannerWatcher(self.board, profile)
        self.watcher._set_state(STATE_AT_PROMPT if at_prompt else STATE_RUNNING)
        self.sess = Session(profile=profile, terminal_server=TS, transport=self.board, watcher=self.watcher)
        app.config["sessions"].current = lambda sid: self.sess
        return app.test_client()

    def test_reboot_is_logged(self):
        self._session(at_prompt=False).post("/session/reboot")
        e = store.events("ECS", kinds=["reboot_sent"])[0]
        self.assertIn("exit", e["summary"])
        self.assertEqual(e["preset"], "MKO-PROD-ECS")

    def test_boot_is_logged_and_records_what_it_booted(self):
        store.record_deployed("@mkotcsboot-lv1", "installed", NEW)
        # ppcbug boot writes NBO; the FakeBoard only answers vxworks' prompt, so stub the driver.
        with mock.patch("bootsmith.app.ppcbug_mod.boot"), \
             mock.patch("bootsmith.app._driver_for", return_value=mock.Mock(boot=lambda t: None)):
            c = self._session(at_prompt=True)
            with mock.patch.object(self.watcher, "probe_prompt", return_value="ppcbug"):
                r = c.post("/params/boot")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(store.events("ECS", kinds=["boot"])), 1)
        # No recorder on this fake session, so nothing snapshotted; the real one does (see consolelog tests).


if __name__ == "__main__":
    unittest.main()
