from __future__ import annotations

import os
import re
import secrets
import sys
import threading
import time
from dataclasses import asdict

from flask import (
    Flask, Response, current_app, g, jsonify, render_template, request, stream_with_context,
)
from flask_sock import Sock
from markupsafe import escape

from . import consolelog
from . import diagram as diagram_mod
from . import pipeline
from . import motload as motload_mod
from . import ppcbug as ppcbug_mod
from . import profiles as profiles_mod
from . import schemas as schemas_mod
from . import store
from . import vxworks as vxworks_mod
from .session import ConnectCancelled, PortBusyError, PortInUseError, SessionManager

# Browser identity for multi-session support: each browser gets a random
# id cookie and its own session (WTI connection, push/CNFG jobs).
SID_COOKIE = "bootsmith_sid"
_SID_RE = re.compile(r"[A-Za-z0-9_-]{16,64}")
TAB_HEADER = "X-Bootsmith-Tab"
_TAB_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")


def _driver_for(loader: str):
    """Return the (write_params, read_params) module-level functions for a
    loader, or None if we don't have a driver yet for it.
    """
    if loader == "vxworks":
        return vxworks_mod
    if loader == "ppcbug":
        return ppcbug_mod
    if loader == "motload":
        return motload_mod
    return None


VALID_LOADERS = set(schemas_mod.LOADER_LABELS.keys())
_NVR_RE = re.compile(r"[A-Za-z0-9._+~^:-]{5,200}")


def _render_profile_list(
    saved_profile: str = "", saved_section: str = "", open_system: str = ""
):
    """Render the home-page profile list.

    Pass saved_profile/saved_section so the just-edited form can
    show a 'Saved' badge next to its Save button. The edit form for
    that profile stays open (un-hidden) so the user sees the badge
    without having to click Edit again.
    """
    return render_template(
        "_profile_list.html",
        **_list_context(),
        saved_profile=saved_profile,
        saved_section=saved_section,
        saved_at=time.strftime("%H:%M:%S") if saved_profile else "",
        open_system=open_system,
    )


def _list_context() -> dict:
    """Template context for the target list (system -> connection -> preset)."""
    profiles = profiles_mod.list_profiles()
    return dict(
        profiles=profiles,
        system_of=profiles_mod.system_of,
        systems=profiles_mod.group_by_system(profiles),
        port_viewers=current_app.config["sessions"].port_viewers(),
        sys_status=_system_status(profiles_mod.group_by_system(profiles)),
        deployed=store.deployed_now(),
        history_kept=store.persistent(),
        schemas=schemas_mod.SCHEMAS,
        loader_labels=schemas_mod.LOADER_LABELS,
        ppcbug_niot_fields=ppcbug_mod.NIOT_USER_FIELDS,
        ppcbug_env_fields=ppcbug_mod.ENV_USER_FIELDS,
    )


def _system_status(groups) -> dict[str, dict]:
    """Per system, from the saved history: when its consoles last showed
    output and when a reboot / boot was last seen. No network, no board."""
    out = {}
    for sg in groups:
        last_out = [t for t in (store.console_last(c.host, c.port) for c in sg.connections) if t]
        rb = store.events(sg.name, kinds=["reboot"], limit=1)
        bt = store.events(sg.name, kinds=["boot"], limit=1)
        out[sg.name] = {
            "last_output": max(last_out) if last_out else None,
            "last_reboot": rb[0]["ts"] if rb else None,
            "last_boot": bt[0]["ts"] if bt else None,
        }
    return out


def _ago(ts) -> str:
    """'5m ago' for the lists; 'never' for no timestamp."""
    if not ts:
        return "never"
    d = max(0, time.time() - ts)
    for unit, secs in (("d", 86400), ("h", 3600), ("m", 60)):
        if d >= secs:
            return f"{int(d // secs)}{unit} ago"
    return "just now"


def _short_nvr(nvr: str, package: str = "") -> str:
    """ecs_mk-2.9-8.git.abc1234.el9 -> 2.9-8.git.abc1234.el9 (the package is already named)."""
    return nvr[len(package) + 1:] if package and nvr.startswith(package + "-") else nvr


EVENT_GROUPS = {
    "reboots": ["reboot", "reboot_sent", "boot", "boot_prompt", "boot_missed"],
    "console": ["connect", "reconnect", "disconnect", "disconnect_all"],
    "params": ["push", "push_failed"],
    "deploy": ["installed", "booted", "boot_unknown", "server_problem"],
    "config": ["preset_created", "preset_saved", "preset_deleted", "preset_duplicated",
               "connection_saved", "connection_deleted", "system_created"],
}


def create_app() -> Flask:
    app = Flask(__name__)
    app.jinja_env.globals["param_help"] = schemas_mod.help_for
    app.jinja_env.globals["reboot_spec"] = profiles_mod.reboot_spec
    app.jinja_env.globals["installed_key"] = store.installed_key
    app.jinja_env.filters["ts"] = lambda t, f="%H:%M:%S": (
        time.strftime(f, time.localtime(t)) if t else "never")
    app.jinja_env.filters["ago"] = _ago
    app.jinja_env.filters["short_nvr"] = _short_nvr
    app.jinja_env.globals["EVENT_GROUP_OF"] = {
        k: g for g, ks in EVENT_GROUPS.items() for k in ks}
    # The unit passes the pinned image (e.g. ghcr.io/...:0.1.0-git<hash>) so
    # the page can show which build is running.
    app.jinja_env.globals["running_image"] = os.environ.get("BOOTSMITH_IMAGE", "")
    # One session per browser tab, keyed by _sid(). Push/CNFG
    # job state and the push lock live on each Session (see session.py).
    app.config["sessions"] = SessionManager()
    # No request (agent reports included) needs more than this; a larger body
    # is refused with 413 before it is read.
    app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024
    sock = Sock(app)

    def _sid() -> str:
        """Session key: the browser cookie plus the page's tab id.

        Tabs of one browser share the cookie, so the page also sends a
        per-tab id (TAB_HEADER, or ?tab= where a header can't be set, as
        with EventSource). Without it two tabs would be one session and
        the second Connect would replace the first tab's connection.
        """
        sid = g.get("bootsmith_sid")
        if sid:
            return sid
        cookie = request.cookies.get(SID_COOKIE, "")
        if not _SID_RE.fullmatch(cookie):
            cookie = secrets.token_urlsafe(24)
            g.bootsmith_new_sid = True
        g.bootsmith_cookie = cookie
        tab = request.headers.get(TAB_HEADER) or request.args.get("tab", "")
        sid = f"{cookie}.{tab}" if _TAB_RE.fullmatch(tab) else cookie
        g.bootsmith_sid = sid
        return sid

    def _current_session():
        return app.config["sessions"].current(_sid())

    def _actor() -> str:
        """Who did it: the proxy's user if there is one, else the client address.
        Bootsmith has no login of its own."""
        return request.headers.get("X-Forwarded-User") or request.remote_addr or ""

    def _log(kind: str, summary: str, *, profile=None, system: str = "", detail=None,
             host: str = "", port: int = 0) -> None:
        if profile is not None and not system:
            system = profiles_mod.system_of(profile)
        store.event(kind, summary, system=system, preset=profile.name if profile else "",
                    host=host, port=port, actor=_actor(), detail=detail)

    def _mark(sess, kind: str, text: str, detail=None, event_kind: str = "") -> None:
        """A banner in the console stream plus a line in the event log."""
        if sess.recorder is not None:
            sess.recorder.mark(kind, text, event=False)
        _log(event_kind or kind, text, profile=sess.profile, detail=detail,
             host=sess.terminal_server.host, port=sess.terminal_server.port)

    def _push_logged(sess, actor: str, what: str, wrote: dict, readback: dict | None,
                     diff: list | None, error: str = "") -> None:
        """Record a finished (or failed) write to the board. Runs in the push
        thread, so the caller passes `actor` (no request there)."""
        ok = not error
        text = (f"{what}: wrote {', '.join(sorted(wrote)) or 'nothing'}"
                + (f" ({len(diff)} not as written)" if diff else "") if ok
                else f"{what} failed: {error}")
        if sess.recorder is not None:
            sess.recorder.mark("push" if ok else "note", text if ok else "PUSH FAILED - " + error,
                               event=False)
        store.event(
            "push" if ok else "push_failed", text,
            system=profiles_mod.system_of(sess.profile), preset=sess.profile.name,
            host=sess.terminal_server.host, port=sess.terminal_server.port, actor=actor,
            detail={"wrote": wrote, "readback": readback or {}, "mismatch": diff or [],
                    "error": error},
        )

    @app.before_request
    def _ensure_sid():
        _sid()

    @app.after_request
    def _set_sid_cookie(resp):
        if g.get("bootsmith_new_sid"):
            resp.set_cookie(SID_COOKIE, g.bootsmith_cookie, httponly=True, samesite="Lax")
        return resp

    # Free the WTI ports of browsers that went away (closed tab, crash).
    # Every 5 s so a closed tab (see /session/leave) frees the port within
    # ~15 s; idle sessions still need IDLE_TIMEOUT_S.
    def _reaper():
        while True:
            time.sleep(5)
            try:
                app.config["sessions"].reap_idle()
            except Exception:
                pass

    threading.Thread(target=_reaper, name="session-reaper", daemon=True).start()

    # ---------------------------------------------------------------
    # History: event log, console log, deploy state, diagram
    # ---------------------------------------------------------------

    def _systems_named(name: str = ""):
        groups = profiles_mod.group_by_system(profiles_mod.list_profiles())
        return [g for g in groups if not name or g.name == name]

    def _open_ports() -> set[tuple[str, int]]:
        return set(current_app.config["sessions"].port_viewers())

    @app.get("/log")
    def event_log():
        """Everything that happened, newest first: all systems, or one with
        ?system=. ?group= narrows to reboots / console / params / deploy /
        config, ?before=<id> pages back. Fragment for htmx, page otherwise."""
        system = (request.args.get("system") or "").strip().upper()
        group = request.args.get("group", "")
        try:
            before = int(request.args.get("before", "0")) or None
        except ValueError:
            before = None
        limit = 100
        keys = ([system] + sorted({store.installed_key(system, p.deploy) for p in profiles_mod.system_presets(system)
                                   if (p.deploy or {}).get("server")})) if system else None
        rows = store.events(keys, EVENT_GROUPS.get(group), limit + 1, before)
        more = rows[limit].get("id") if len(rows) > limit else None
        rows = rows[:limit]
        ctx = dict(
            events=rows, system=system, group=group, groups=list(EVENT_GROUPS),
            system_names=[g.name for g in _systems_named()],
            next_before=rows[-1]["id"] if more else None,
            history_kept=store.persistent(), now=time.time(),
        )
        if request.headers.get("HX-Request"):
            return render_template("_events.html", **ctx)
        return render_template("log.html", **ctx)

    @app.get("/console/log")
    def console_log():
        """A console's saved history with a time on every line; ?format=txt
        downloads it as plain text."""
        try:
            host, port = request.args["host"].strip(), int(request.args["port"])
        except (KeyError, ValueError):
            return _error("host and port are required"), 400
        lines = consolelog.log_lines(host, port)
        if request.args.get("format") == "txt":
            body = "".join(
                time.strftime("[%Y-%m-%d %H:%M:%S] ", time.localtime(l["ts"])) + l["text"] + "\n"
                for l in lines
            )
            return Response(
                body, content_type="text/plain; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="console-{host}-{port}.log"'},
            )
        return render_template(
            "console_log.html", host=host, port=port, lines=lines,
            history_kept=store.persistent(),
        )

    def _diagram_context(name: str, notice: str = ""):
        groups = _systems_named(name)
        # Fetch every repo/GitHub lookup at once first; the cards below then
        # read the cache instead of waiting for each one in turn.
        pipeline.prefetch([p for g in groups for p in g.presets])
        cards = []
        for g in groups:
            for p in g.presets:
                if (p.deploy or {}).get("package"):
                    cards.append(pipeline.inspect(p, g.name))
        return dict(
            title=name or "All systems", system=name,
            svg=diagram_mod.render(groups, open_ports=_open_ports()),
            cards=cards, notice=notice, history_kept=store.persistent(),
        )

    @app.get("/diagram")
    @app.get("/diagram/<system>")
    def diagram(system: str = ""):
        """The path from GitHub to the crate(s), with what is known at each step."""
        system = (system or "").strip().upper()
        if system and not profiles_mod.system_exists(system):
            return _error(f"no such system: {system!r}"), 404
        return render_template("_diagram.html", **_diagram_context(system))

    @app.post("/deploy/record")
    def deploy_record():
        """Note by hand what is installed on a boot server (or booted on a
        crate). An agent reporting through /api/report does the same."""
        system = (request.form.get("system") or "").strip().upper()
        package = (request.form.get("package") or "").strip()
        nvr = (request.form.get("nvr") or "").strip()
        kind = request.form.get("kind", "installed")
        if not profiles_mod.system_exists(system):
            return _error(f"no such system: {system!r}"), 404
        if not _NVR_RE.fullmatch(nvr):
            return _error("give the RPM as name-version-release, e.g. ecs_mk-2.9-8.git.abc1234.el9"), 400
        if package and not nvr.startswith(package + "-"):
            return _error(f"{nvr} is not a build of {package}"), 400
        server = (request.form.get("server") or "").strip()
        if not server and kind == "installed":
            # No server sent: use the system's one boot server for this package, if it has one.
            found = {(p.deploy or {}).get("server", "") for p in profiles_mod.system_presets(system)
                     if (p.deploy or {}).get("package") == package}
            server = found.pop() if len(found) == 1 else ""
        if server and server.lower() not in _server_packages():
            return _error(f"no preset installs from {server!r}"), 404
        key = store.server_key(server) if server and kind == "installed" else system
        try:
            rec = store.record_deployed(key, kind, nvr, package=package, source="manual",
                                        actor=_actor())
        except ValueError as e:
            return _error(str(e)), 400
        note = (f"Recorded {kind}: {nvr}" + (f" (was {rec['previous']})" if rec and rec["previous"] else "")
                if rec else f"{nvr} is already recorded as {kind}.")
        if request.form.get("back") == "builds":
            from . import builds
            _, p = _preset_of(system, request.form.get("preset", ""))
            if p:
                return render_template("_builds.html", b=builds.build_list(p, system), notice=note)
        return render_template("_diagram.html", **_diagram_context(system, note))

    @app.get("/api/systems")
    def api_systems():
        """Systems, their boot choices and deploy state, as JSON. ?fetch=1 also
        asks GitHub and the repo."""
        fetch = request.args.get("fetch") == "1"
        out = []
        for g in _systems_named():
            presets = []
            for p in g.presets:
                st = pipeline.inspect(p, g.name, fetch=fetch)
                presets.append({
                    "name": p.name, "deploy": p.deploy,
                    "consoles": [{"name": t.name, "host": t.host, "port": t.port}
                                 for t in p.terminal_servers],
                    "installed": st.installed and st.installed["nvr"],
                    "booted": st.booted and st.booted["nvr"],
                    "newest_in_repo": st.newest_nvr or None,
                    "update_available": st.update_available, "needs_reboot": st.needs_reboot,
                    "notes": [{"level": lv, "text": t} for lv, t in st.notes],
                })
            out.append({"system": g.name, "presets": presets})
        return jsonify(out)

    @app.get("/api/events")
    def api_events():
        try:
            limit = max(1, min(int(request.args.get("limit", "100")), 1000))
        except ValueError:
            limit = 100
        rows = store.events((request.args.get("system") or "").upper() or None,
                            EVENT_GROUPS.get(request.args.get("group", "")), limit)
        return jsonify(rows)

    @app.post("/api/report")
    def api_report():
        """A boot server reports what is installed on it:
        {"server": "mkotcsboot-lv1", "source": "agent:mkotcsboot-lv1",
         "packages": [{"package": "ecs_mk", "nvr": "ecs_mk-2.9-8.git.abc1234.el9"}]}
        `server` is the name presets give as their boot server; only packages
        some preset installs from it are kept (the rest come back as
        "ignored"). What a crate booted is reported per system instead:
        {"system": "ECS", "kind": "booted", "packages": [...]}. Needs BOOTSMITH_API_TOKEN set and sent as
        `Authorization: Bearer <token>`."""
        token = os.environ.get("BOOTSMITH_API_TOKEN", "")
        if not token:
            return jsonify(error="reporting is off: set BOOTSMITH_API_TOKEN on the server"), 403
        auth = request.headers.get("Authorization", "").strip()
        sent = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
        if not secrets.compare_digest(sent.encode(), token.encode()):
            return jsonify(error="bad token"), 401
        body = request.get_json(silent=True)
        if body is None:
            body = {}
        if not isinstance(body, dict):
            return jsonify(error="send a JSON object"), 400
        try:
            body = _clean_report(body)
        except ValueError as e:
            return jsonify(error=str(e)), 400
        server = str(body.get("server", "")).strip()
        system = str(body.get("system", "")).strip().upper()
        kind = body.get("kind", "installed")
        if kind not in ("installed", "booted"):
            return jsonify(error="kind must be installed or booted"), 400
        wanted = None
        if kind == "installed":
            # Installed is a fact about a boot server: every preset that boots
            # from it shows it.
            wanted = _server_packages().get(server.lower()) if server else None
            if wanted is None:
                return jsonify(error=f"name the boot server as the presets do, not {server!r}",
                               known=sorted(_server_packages())), 404
            key = store.server_key(server)
        elif profiles_mod.system_exists(system):
            key = system  # booted is a fact about one crate
        else:
            return jsonify(error=f"booted needs a known system, not {system!r}"), 404
        recorded, unchanged, ignored = [], [], []
        for item in body.get("packages") or []:
            nvr = str(item.get("nvr", "")).strip()
            if not _NVR_RE.fullmatch(nvr):
                return jsonify(error=f"bad nvr {nvr!r}"), 400
            package = str(item.get("package", "")).strip() or store.parse_nvr(nvr)["name"]
            if wanted is not None and package not in wanted:
                ignored.append(nvr)
                continue
            rec = store.record_deployed(
                key, kind, nvr, package=package,
                source=str(body.get("source", "agent"))[:80], note=str(item.get("note", ""))[:200],
            )
            (recorded if rec else unchanged).append(nvr)
        if server and kind == "installed":
            _keep_server_report(server, body)
        return jsonify(recorded=recorded, unchanged=unchanged, ignored=ignored,
                       **({"wanted": sorted(wanted)} if wanted is not None else {}))

    def _clean_report(body: dict) -> dict:
        """The report with every field the shape and type the rest of
        Bootsmith expects, or ValueError. A malformed report is refused
        here, so a bad one can never be stored and break the diagram."""
        def text(v, n=200):
            if v is None:
                return ""
            if isinstance(v, (dict, list)):
                raise ValueError(f"expected text, got {type(v).__name__}")
            return str(v)[:n]

        def num(v, name):
            if v is None or v == "":
                return None
            if isinstance(v, bool):
                raise ValueError(f"{name} must be a number")
            try:
                return float(v)
            except (TypeError, ValueError):
                raise ValueError(f"{name} must be a number, not {v!r}") from None

        def objs(v, name):
            if v is None:
                return []
            if not isinstance(v, list) or not all(isinstance(x, dict) for x in v):
                raise ValueError(f"{name} must be a list of objects")
            return v[:500]

        out = {k: text(body.get(k), 120) for k in ("server", "system", "source") if k in body}
        if "kind" in body:
            out["kind"] = text(body["kind"], 20)
        pkgs = []
        for p in objs(body.get("packages"), "packages"):
            q = {"package": text(p.get("package"), 120), "nvr": text(p.get("nvr"), 200),
                 "note": text(p.get("note"), 200)}
            if p.get("installed_at") is not None:
                q["installed_at"] = int(num(p.get("installed_at"), "installed_at") or 0)
            if p.get("changed_files") is not None:
                q["changed_files"] = int(num(p.get("changed_files"), "changed_files") or 0)
            ch = p.get("changed")
            if ch is not None:
                if not isinstance(ch, list):
                    raise ValueError("changed must be a list")
                q["changed"] = [text(x, 300) for x in ch[:20]]
            pkgs.append(q)
        if "packages" in body:
            out["packages"] = pkgs
        if "missing" in body:
            m = body.get("missing") or []
            if not isinstance(m, list):
                raise ValueError("missing must be a list")
            out["missing"] = [text(x, 120) for x in m[:200]]
        if "host" in body:
            h = body.get("host") or {}
            if not isinstance(h, dict):
                raise ValueError("host must be an object")
            out["host"] = {k: text(h.get(k), 200) for k in ("hostname", "os", "el", "kernel", "agent") if k in h}
            if h.get("uptime_s") is not None:
                out["host"]["uptime_s"] = int(num(h.get("uptime_s"), "uptime_s") or 0)
        if "disk" in body:
            out["disk"] = []
            for d in objs(body.get("disk"), "disk"):
                e = {"path": text(d.get("path"), 300)}
                if d.get("missing"):
                    e["missing"] = True
                for k in ("free_gb", "used_pct"):
                    if d.get(k) is not None:
                        e[k] = num(d.get(k), k)
                out["disk"].append(e)
        if "services" in body:
            out["services"] = [{"name": text(s_.get("name"), 120), "kind": text(s_.get("kind"), 20) or "unit",
                                "state": text(s_.get("state"), 40) or "unknown"}
                               for s_ in objs(body.get("services"), "services")]
        return out

    def _keep_server_report(server: str, body: dict) -> None:
        """Store the agent's health report and log what newly went wrong."""
        report = {k: body[k] for k in ("host", "disk", "services", "missing", "packages") if k in body}
        if not any(k in report for k in ("host", "disk", "services")):
            return  # a bare package report (older agent, or by hand)
        before = store.server_status(server)
        store.server_report(server, report, source=str(body.get("source", "agent"))[:80])
        def problems(rep):
            out = {f"{s.get('name')} is {s.get('state')}" for s in rep.get("services") or []
                   if s.get("state") not in ("active", "running")}
            out |= {f"{p['package']}: {p['changed_files']} file(s) changed since install"
                    for p in rep.get("packages") or [] if p.get("changed_files")}
            out |= {f"{p} not installed" for p in rep.get("missing") or []}
            return out
        new = problems(report) - problems((before or {}).get("report") or {})
        for text in sorted(new):
            store.event("server_problem", f"{server}: {text}", system=store.server_key(server),
                        actor=str(body.get("source", "agent"))[:80])

    def _server_packages() -> dict[str, set[str]]:
        """{boot server (lower case): packages presets install from it}."""
        out: dict[str, set[str]] = {}
        for p in profiles_mod.list_profiles():
            d = p.deploy or {}
            if d.get("server") and d.get("package"):
                out.setdefault(d["server"].strip().lower(), set()).add(d["package"])
        return out

    def _preset_of(system: str, preset: str):
        system = (system or "").strip().upper()
        for p in profiles_mod.system_presets(system) if profiles_mod.system_exists(system) else []:
            if p.name == preset:
                return system, p
        return system, None

    @app.get("/builds/<system>/<path:preset>")
    def builds_panel(system: str, preset: str):
        """Every build of the preset's RPM, newest first, placed against the
        boot server, with commands to install one. Never installs anything."""
        from . import builds
        system, p = _preset_of(system, preset)
        if not p:
            return _error(f"no preset {preset!r} on {system!r}"), 404
        return render_template("_builds.html", b=builds.build_list(p, system))

    @app.get("/builds/<system>/<path:preset>/button")
    def builds_button(system: str, preset: str):
        """The Builds button, saying how many newer builds there are."""
        from . import builds
        system, p = _preset_of(system, preset)
        if not p:
            return "", 404
        try:
            n = builds.build_list(p, system)["newer"]
        except Exception:  # noqa: BLE001 - the button must always render
            n = 0
        return render_template("_builds_button.html", n=n, system=system, preset=p.name,
                               package=(p.deploy or {}).get("package", ""))

    @app.get("/updates")
    def updates_page():
        """What is newer in the RPM repo, and how to install it and go back.
        Only looks: Bootsmith never installs or upgrades anything itself."""
        from . import updates
        return render_template("updates.html", u=updates.check())

    @app.get("/updates/badge")
    def updates_badge():
        """The header link: "Update available" when the repo has something
        newer, plain "Versions" otherwise (and when the check fails)."""
        from . import updates
        try:
            u = updates.check()
            n = len(u["updates"]) + (1 if u["restart_pending"] else 0)
        except Exception:  # noqa: BLE001 - the header must always render
            n = 0
        return render_template("_updates_badge.html", n=n)

    @app.get("/help")
    def help_page():
        """How to use bootsmith, save presets to git and roll out a version."""
        return render_template("help.html")

    @app.get("/")
    def index():
        return render_template("index.html", **_list_context())

    @app.get("/profiles")
    def list_profiles_route():
        return _render_profile_list()

    def _system_or_404(system: str):
        system = (system or "").strip().upper()
        if not profiles_mod.system_exists(system):
            return None, (_error(f"no such system: {system!r}"), 404)
        return system, None

    def _system_connections(system: str) -> dict[str, profiles_mod.TerminalServer]:
        """The system's connections keyed "host:port", named as the list shows them."""
        groups = [g for g in profiles_mod.group_by_system(profiles_mod.list_profiles())
                  if g.name == system]
        out: dict[str, profiles_mod.TerminalServer] = {}
        for c in (groups[0].connections if groups else []):
            out[f"{c.host}:{c.port}"] = profiles_mod.TerminalServer(c.name, c.host, c.port)
        return out

    def _used_on(form, system: str) -> list[profiles_mod.TerminalServer]:
        """The ticked "Used on" connections of a preset form, in list order."""
        conns = _system_connections(system)
        picked = set(form.getlist("used_on"))
        unknown = picked - set(conns)
        if unknown:
            raise ValueError(f"not connections of {system}: {', '.join(sorted(unknown))}")
        out = [ts for key, ts in conns.items() if key in picked]
        if not out:
            raise ValueError("tick at least one connection this preset is used on")
        return out

    def _new_preset(name: str, system: str, loader_hint: str, terminal_servers, form):
        if not name:
            return _error("name is required"), 400
        if not profiles_mod._NAME_RE.match(name):
            return _error("preset name: letters, digits, '.', '_' or '-', max 64"), 400
        if loader_hint not in VALID_LOADERS:
            return _error(
                f"loader is required; pick one of {sorted(VALID_LOADERS)}"
            ), 400
        if profiles_mod.get_profile(name) is not None:
            return _error(f"preset {name!r} already exists"), 409
        profile = profiles_mod.Profile(
            name=name,
            system=system,
            terminal_servers=terminal_servers,
            loader_hint=loader_hint,
            boot_params=_collect_boot_params(form, loader_hint),
        )
        err = _set_reboot(profile, form) or _set_deploy(profile, form)
        if err:
            return err
        profiles_mod.save_profile(profile)
        _log("preset_created", f"created preset {name}", profile=profile,
             detail={"loader": loader_hint, "boot_params": profile.boot_params})
        return _render_profile_list(open_system=system)

    @app.post("/systems")
    def create_system():
        """New system: its first preset and first connection in one go."""
        try:
            system = profiles_mod.normalize_system(request.form.get("system", ""))
        except ValueError as e:
            return _error(str(e)), 400
        if profiles_mod.system_exists(system):
            return _error(f"system {system} already exists; add presets inside it"), 409
        try:
            terminal_servers = _collect_terminal_servers(request.form)
        except ValueError as e:
            return _error(str(e)), 400
        if len(terminal_servers) != 1:
            return _error("give the system's first connection: name, host and port"), 400
        return _new_preset(
            (request.form.get("name") or "").strip(), system,
            (request.form.get("loader_hint") or "").strip(), terminal_servers, request.form,
        )

    @app.post("/systems/<system>/presets")
    def create_system_preset(system: str):
        system, err = _system_or_404(system)
        if err:
            return err
        try:
            terminal_servers = _used_on(request.form, system)
        except ValueError as e:
            return _error(str(e)), 400
        return _new_preset(
            (request.form.get("name") or "").strip(), system,
            (request.form.get("loader_hint") or "").strip(), terminal_servers, request.form,
        )

    def _connection_form() -> profiles_mod.TerminalServer:
        name = (request.form.get("conn_name") or "").strip()
        host = (request.form.get("conn_host") or "").strip()
        port = (request.form.get("conn_port") or "").strip()
        if not name or not host or not port:
            raise ValueError("a connection needs a name, host and port")
        try:
            port_int = int(port)
        except ValueError:
            raise ValueError(f"port must be an integer: {port!r}")
        if not 1 <= port_int <= 65535:
            raise ValueError(f"port out of range: {port_int}")
        return profiles_mod.TerminalServer(name, host, port_int)

    def _old_key() -> tuple[str, int]:
        try:
            return (request.form["old_host"], int(request.form["old_port"]))
        except (KeyError, ValueError):
            raise ValueError("which connection? (old_host/old_port missing)")

    @app.post("/systems/<system>/connections")
    def create_connection(system: str):
        system, err = _system_or_404(system)
        if err:
            return err
        try:
            ts = _connection_form()
            profiles_mod.set_connection(system, None, ts, request.form.getlist("used_by"))
        except ValueError as e:
            return _error(str(e)), 400
        _log("connection_saved", f"added connection {ts.name} ({ts.host}:{ts.port})",
             system=system, host=ts.host, port=ts.port)
        return _render_profile_list(open_system=system)

    @app.post("/systems/<system>/connections/update")
    def update_connection(system: str):
        system, err = _system_or_404(system)
        if err:
            return err
        try:
            old = _old_key()
            ts = _connection_form()
            profiles_mod.set_connection(system, old, ts, request.form.getlist("used_by"))
        except ValueError as e:
            return _error(str(e)), 400
        _log("connection_saved",
             f"changed connection {old[0]}:{old[1]} -> {ts.name} ({ts.host}:{ts.port})",
             system=system, host=ts.host, port=ts.port)
        return _render_profile_list(open_system=system)

    @app.post("/systems/<system>/connections/delete")
    def delete_connection(system: str):
        system, err = _system_or_404(system)
        if err:
            return err
        try:
            key = _old_key()
            profiles_mod.delete_connection(system, key)
        except ValueError as e:
            return _error(str(e)), 400
        _log("connection_deleted", f"removed connection {key[0]}:{key[1]}",
             system=system, host=key[0], port=key[1])
        return _render_profile_list(open_system=system)

    @app.post("/profiles/<name>/duplicate")
    def duplicate_profile_route(name: str):
        try:
            copy = profiles_mod.duplicate_profile(name)
        except FileNotFoundError:
            return _error(f"no such profile: {name!r}"), 404
        _log("preset_duplicated", f"copied {name} to {copy.name}", profile=copy)
        # Re-render with the new copy's edit form already open so the user
        # can immediately rename it and tweak the fields that differ.
        return _render_profile_list(saved_profile=copy.name, saved_section="")

    @app.post("/profiles/<name>/delete")
    def delete_profile_route(name: str):
        gone = profiles_mod.get_profile(name)
        profiles_mod.delete_profile(name)
        if gone is not None:
            _log("preset_deleted", f"deleted preset {name}", profile=gone,
                 detail={"boot_params": gone.boot_params, "deploy": gone.deploy})
        return _render_profile_list()

    @app.post("/profiles/<name>/update")
    def update_profile_route(name: str):
        existing = profiles_mod.get_profile(name)
        if existing is None:
            return _error(f"no such profile: {name!r}"), 404
        loader_hint = (request.form.get("loader_hint") or existing.loader_hint).strip()
        if loader_hint not in VALID_LOADERS:
            return _error(
                f"loader is required; pick one of {sorted(VALID_LOADERS)}"
            ), 400
        before = _snapshot(existing)
        # ts_name is only present when the Connection form (which owns the
        # terminal-server rows) was submitted; the NIOT/ENV/boot-params
        # forms post to this same endpoint without it, and must leave the
        # existing terminal servers untouched.
        # The preset dialog sends its "Used on" checkboxes (and the marker
        # used_on_sent, since an all-unticked group sends nothing).
        system = profiles_mod.system_of(existing)
        existing.system = system
        if "used_on_sent" in request.form:
            try:
                existing.terminal_servers = _used_on(request.form, system)
            except ValueError as e:
                return _error(str(e)), 400
        elif "ts_name" in request.form:
            try:
                terminal_servers = _collect_terminal_servers(request.form)
            except ValueError as e:
                return _error(str(e)), 400
            if not terminal_servers:
                return _error("at least one terminal server is required"), 400
            existing.terminal_servers = terminal_servers
        loader_changed = loader_hint != existing.loader_hint
        existing.loader_hint = loader_hint
        err = _set_reboot(existing, request.form) or _set_deploy(existing, request.form)
        if err:
            return err
        # Overwrite boot_params if the form submitted any param_* field,
        # or if the loader changed (old fields don't apply to new loader).
        new_params = _collect_boot_params(request.form, loader_hint)
        has_param_fields = any(k.startswith("param_") for k in request.form.keys())
        if has_param_fields or loader_changed:
            existing.boot_params = new_params

        # Handle rename if a new_name was submitted and it differs.
        new_name = (request.form.get("new_name") or "").strip()
        if new_name and new_name != name:
            try:
                profiles_mod.save_profile(existing)  # save current state first
                profiles_mod.rename_profile(name, new_name)
                existing.name = new_name
            except FileExistsError:
                return _error(f"profile {new_name!r} already exists"), 409
            except Exception as e:
                return _error(f"rename failed: {e}"), 400
        else:
            profiles_mod.save_profile(existing)
        changed = _changes(before, _snapshot(existing))
        if changed:
            _log("preset_saved", f"saved {existing.name}: " + ", ".join(sorted(changed)),
                 profile=existing, detail={"changed": changed})
        # If the edit was triggered from inside an active session, return
        # the params panel so we don't blow away the session view.
        if request.headers.get("X-Return") == "params":
            sess = _current_session()
            if sess is not None:
                sess.profile = existing
            fields = schemas_mod.fields_for(existing.loader_hint)
            return render_template(
                "_params_push.html",
                profile=existing,
                fields=fields,
            )
        # Pick a section name for the Saved badge:
        #   - "connection" if only connection fields were submitted
        #     (no param_* keys in the form);
        #   - "boot params" for VxWorks where everything is one section.
        saved_section = "connection" if not has_param_fields else "boot params"
        return _render_profile_list(
            saved_profile=existing.name, saved_section=saved_section,
        )

    @app.post("/session/open")
    def session_open():
        import sys as _sys

        name = (request.form.get("name") or "").strip()
        profile = profiles_mod.get_profile(name)
        if profile is None:
            return _error(f"no such profile: {name!r}"), 404
        if not profile.terminal_servers:
            return _error(f"profile {name!r} has no terminal servers configured"), 400
        ts_name = (request.form.get("terminal_server") or "").strip()
        if ts_name:
            terminal_server = profile.terminal_server(ts_name)
            if terminal_server is None:
                return _error(f"no such terminal server: {ts_name!r}"), 400
        elif len(profile.terminal_servers) == 1:
            terminal_server = profile.terminal_servers[0]
        else:
            return _error("multiple terminal servers configured; choose one"), 400
        sessions: SessionManager = app.config["sessions"]
        try:
            sessions.open(_sid(), profile, terminal_server)
        except PortInUseError as e:
            return _error(str(e)), 409
        except ConnectCancelled as e:
            return _error(str(e)), 409
        except Exception as e:
            print(
                f"[session/open] failed for {name!r} -> "
                f"{terminal_server.host}:{terminal_server.port}: {type(e).__name__}: {e}",
                file=_sys.stderr,
                flush=True,
            )
            return _error(str(e)), 400
        return _render_session(sessions.current(_sid()))

    def _render_session(sess):
        """The connected view, with the presets this tab can switch to:
        every preset of the same system that uses this port."""
        key = (sess.terminal_server.host, sess.terminal_server.port)
        system = profiles_mod.system_of(sess.profile)
        presets = [
            p for p in profiles_mod.list_profiles()
            if profiles_mod.system_of(p) == system
            and any((t.host, t.port) == key for t in p.terminal_servers)
        ]
        pkg = (sess.profile.deploy or {}).get("package", "")
        return render_template(
            "_session.html",
            profile=sess.profile,
            terminal_server=sess.terminal_server,
            system=system,
            presets=presets,
            installed=store.current_deployed(store.installed_key(system, sess.profile.deploy), pkg,
                                             "installed") if pkg else None,
            booted=store.current_deployed(system, pkg, "booted") if pkg else None,
        )

    @app.post("/session/preset")
    def session_preset():
        name = (request.form.get("name") or "").strip()
        profile = profiles_mod.get_profile(name)
        if profile is None:
            return _error(f"no such profile: {name!r}"), 404
        cur = app.config["sessions"].current(_sid())
        if cur is not None and profiles_mod.system_of(profile) != profiles_mod.system_of(cur.profile):
            return _error(
                f"{profile.name} is a {profiles_mod.system_of(profile)} preset, "
                f"not {profiles_mod.system_of(cur.profile)}"
            ), 400
        try:
            sess = app.config["sessions"].set_profile(_sid(), profile)
        except LookupError as e:
            return _error(str(e)), 404
        except ValueError as e:
            return _error(str(e)), 400
        return _render_session(sess)

    @app.post("/session/cancel")
    def session_cancel():
        sessions: SessionManager = app.config["sessions"]
        sessions.cancel_connect(_sid())
        return "", 204

    @app.post("/session/leave")
    def session_leave():
        """Beacon from the page's pagehide: this tab is going away.

        Sent with navigator.sendBeacon, which can't set headers, so the
        tab id comes as ?tab= (see _sid). Not _current_session(): that
        would count this request as activity and cancel the leave.
        """
        app.config["sessions"].leave(_sid())
        return ("", 204)

    @app.post("/session/close")
    def session_close():
        sessions: SessionManager = app.config["sessions"]
        sessions.close(_sid())
        return _render_profile_list()

    @app.post("/connections/disconnect-all")
    def connections_disconnect_all():
        """Free a WTI port held by bootsmith: drop every tab on it."""
        try:
            key = (request.form["host"].strip(), int(request.form["port"]))
        except (KeyError, ValueError):
            return _error("host and port are required"), 400
        try:
            n = app.config["sessions"].disconnect_port(key, by=request.remote_addr or "")
        except PortBusyError as e:
            return _error(str(e)), 409
        _log("disconnect_all", f"all tabs dropped from {key[0]}:{key[1]} ({n})",
             host=key[0], port=key[1])
        print(
            f"[connections/disconnect-all] {key[0]}:{key[1]}: {n} tab(s) dropped "
            f"by {request.remote_addr}",
            file=sys.stderr, flush=True,
        )
        return _render_profile_list()

    @app.get("/session/status")
    def session_status():
        sess = _current_session()
        if sess is None:
            return jsonify({"open": False, "notice": app.config["sessions"].take_notice(_sid())})
        ws = sess.watcher.status()
        return jsonify(
            {
                "open": True,
                "profile": sess.profile.name,
                "state": ws.state,
                "loader": ws.loader,
                "abort_chars_sent": ws.abort_chars_sent,
                "notes": ws.notes,
                "viewers": app.config["sessions"].viewers(sess),
                "transport": asdict(sess.transport.status()),
            }
        )

    @app.post("/session/rearm")
    def session_rearm():
        sess = _current_session()
        if sess is None:
            return _error("no session open"), 404
        sess.watcher.rearm()
        return ("", 204)

    @app.post("/session/force-prompt")
    def session_force_prompt():
        sess = _current_session()
        if sess is None:
            return _error("no session open"), 404
        # Send a CR to make the board print its prompt, then let the watcher
        # match it from the resulting bytes.
        try:
            sess.transport.write(b"\r")
        except ConnectionError as e:
            return _error(f"WTI session is dead: {e}. Click Reconnect."), 502
        import time as _t

        _t.sleep(0.25)
        sess.watcher.force_prompt()
        return ("", 204)

    @app.post("/session/reconnect")
    def session_reconnect():
        sess = _current_session()
        if sess is None:
            return _error("no session open"), 404
        try:
            sess.transport.reopen()
        except Exception as e:
            return _error(f"reconnect failed: {e}"), 502
        # Restart the watcher subscription cleanly.
        sess.watcher.stop()
        sess.watcher.start()
        return ("", 204)

    @app.get("/session/stream")
    def session_stream():
        sess = _current_session()
        if sess is None:
            return _error("no session open"), 404
        resp = Response(
            stream_with_context(_sse(sess)),
            mimetype="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "Connection": "close",
            },
        )
        # Disable Flask's default HTTP/1.1 connection reuse for this
        # endpoint -- the SSE stream needs its own dedicated TCP
        # connection so the worker isn't asked to multiplex SSE chunks
        # with other XHRs from the same client.
        resp.headers["Connection"] = "close"
        return resp

    @sock.route("/ws/terminal")
    def ws_terminal(ws):
        """WebSocket: bidirectional terminal pipe."""
        import sys as _sys
        import time as _t

        ws_id = id(ws)
        print(f"[ws {ws_id}] OPENED", file=_sys.stderr, flush=True)

        sess = _current_session()
        if sess is None:
            print(f"[ws {ws_id}] no session; sending ERR and closing", file=_sys.stderr, flush=True)
            try:
                ws.send("ERR no session open")
            except Exception:
                pass
            return

        transport = sess.transport
        q = transport.subscribe(seed_history=False)
        print(f"[ws {ws_id}] subscribed to {transport.host}:{transport.port}", file=_sys.stderr, flush=True)

        try:
            # Earlier sessions' saved history first (display only), then
            # what this connection has received so far.
            saved = getattr(transport, "saved_history", lambda: b"")()
            snap = saved + transport.snapshot()
            CHUNK = 4096
            for i in range(0, len(snap), CHUNK):
                ws.send(bytes(snap[i : i + CHUNK]))
            print(f"[ws {ws_id}] sent snapshot ({len(snap)}B)", file=_sys.stderr, flush=True)
        except Exception as _e:
            print(f"[ws {ws_id}] snapshot send failed: {_e}", file=_sys.stderr, flush=True)
            transport.unsubscribe(q)
            return

        bytes_sent = 0
        bytes_recvd = 0
        last_log = _t.time()
        exit_reason = "unknown"
        try:
            while True:
                # Periodic alive-log every 10s so we can see hung-but-alive vs gone.
                now = _t.time()
                if now - last_log > 10:
                    print(
                        f"[ws {ws_id}] alive: connected={getattr(ws, 'connected', '?')} "
                        f"sent={bytes_sent}B recvd={bytes_recvd}B q={len(q)}",
                        file=_sys.stderr, flush=True,
                    )
                    last_log = now

                if not getattr(ws, "connected", True):
                    exit_reason = "ws.connected is False"
                    return

                # Drain board→browser. Coalesce everything currently in
                # the queue into a single ws.send to avoid pummeling the
                # browser with hundreds of tiny WS frames during a push
                # (each frame triggers onmessage + DOM append + reflow,
                # which can starve click/keydown event delivery).
                if q:
                    merged = bytearray()
                    while q:
                        merged.extend(q.popleft())
                    try:
                        ws.send(bytes(merged))
                        bytes_sent += len(merged)
                    except Exception as e:
                        exit_reason = f"send failed: {e}"
                        return

                # Non-blocking receive for browser→board.
                try:
                    msg = ws.receive(timeout=0.05)
                except Exception as e:
                    exit_reason = f"receive failed: {e}"
                    return
                if msg is None:
                    if not getattr(ws, "connected", True):
                        exit_reason = "receive None + ws disconnected"
                        return
                    if not transport.status().connected:
                        exit_reason = "transport disconnected"
                        try:
                            ws.send("EVT disconnected")
                        except Exception:
                            pass
                        return
                    continue
                if isinstance(msg, str):
                    if msg == "ping":
                        continue
                    data = msg.encode("utf-8", errors="replace")
                else:
                    data = msg
                if not data:
                    continue
                bytes_recvd += len(data)
                try:
                    transport.write(data)
                except Exception as e:
                    exit_reason = f"transport write failed: {e}"
                    try:
                        ws.send(f"ERR write failed: {e}")
                    except Exception:
                        pass
                    return
        finally:
            transport.unsubscribe(q)
            print(
                f"[ws {ws_id}] CLOSED reason={exit_reason} sent={bytes_sent}B recvd={bytes_recvd}B",
                file=_sys.stderr, flush=True,
            )

    @app.get("/params")
    def params_panel():
        """Show the saved profile params with a 'Push to board' button."""
        sess = _current_session()
        if sess is None:
            return _error("no session open"), 404
        # Pull a fresh profile from disk so edits made via /params/edit
        # show up here right away.
        profile = profiles_mod.get_profile(sess.profile.name) or sess.profile
        sess.profile = profile
        fields = schemas_mod.fields_for(profile.loader_hint)
        return render_template(
            "_params_push.html",
            profile=profile,
            fields=fields,
        )

    @app.get("/params/edit")
    def params_edit():
        """VxWorks edit form. PPCBug is split into NIOT/ENV dialogs."""
        sess = _current_session()
        if sess is None:
            return _error("no session open"), 404
        profile = profiles_mod.get_profile(sess.profile.name) or sess.profile
        sess.profile = profile
        if profile.loader_hint == "ppcbug":
            # Defensive: shouldn't be reachable from the action bar
            # for PPCBug, but redirect to NIOT if it is.
            return params_edit_section("niot")
        fields = schemas_mod.fields_for(profile.loader_hint)
        return render_template(
            "_params_edit.html",
            profile=profile,
            fields=fields,
        )

    # ---- PPCBug NIOT / ENV split (one dialog per dialogue) -----------
    # Both sections share the same shape: open a dialog pre-filled with
    # the saved values; submit posts param_* form fields, the route
    # saves them to profile.boot_params, walks just that PPCBug
    # dialogue, reads back, renders a verify panel.

    def _ppcbug_section_fields(section: str):
        """Return the (label, key) tuple for a PPCBug section."""
        if section == "niot":
            return ppcbug_mod.NIOT_USER_FIELDS
        if section == "env":
            return ppcbug_mod.ENV_USER_FIELDS
        return ()

    def params_edit_section(section: str):
        """Open the NIOT or ENV edit dialog for the active session."""
        sess = _current_session()
        if sess is None:
            return _error("no session open"), 404
        profile = profiles_mod.get_profile(sess.profile.name) or sess.profile
        sess.profile = profile
        if profile.loader_hint != "ppcbug":
            return _error("NIOT/ENV only apply to PPCBug"), 400
        fields = _ppcbug_section_fields(section)
        if not fields:
            return _error(f"unknown section {section!r}"), 400
        return render_template(
            "_params_edit_section.html",
            profile=profile,
            fields=fields,
            section=section,
            section_label=section.upper(),
        )

    @app.get("/params/edit/niot")
    def params_edit_niot():
        return params_edit_section("niot")

    @app.get("/params/edit/env")
    def params_edit_env():
        return params_edit_section("env")

    def _ppcbug_section_save_to_profile(profile, section: str, form) -> tuple[dict, dict]:
        """Update profile.boot_params with this section's form fields.

        Returns (new_section_values, merged_boot_params). The OTHER
        section's saved values are preserved on disk. Empty form
        fields are treated as "delete this key from the saved set."
        """
        fields = _ppcbug_section_fields(section)
        section_keys = {key for _label, key in fields}
        new_section_values: dict[str, str] = {}
        for key in section_keys:
            v = (form.get(f"param_{key}") or "").strip()
            if v:
                new_section_values[key] = v
        merged = {
            k: v for k, v in profile.boot_params.items()
            if k not in section_keys
        }
        merged.update(new_section_values)
        profile.boot_params = merged
        profiles_mod.save_profile(profile)
        return new_section_values, merged

    def _lock_at_prompt(sess):
        """Take the push lock and check the board answers with its boot prompt.

        Returns None with the lock HELD (caller releases it), or an error
        response with the lock released. The watcher state alone isn't
        enough: after a Boot or a reboot from the shell it can still say
        at_prompt, and a push then types boot params into the running OS
        (seen 2026-11-05 in the team demo).
        """
        lock: threading.Lock = sess.push_lock
        if not lock.acquire(blocking=False):
            return _error("another push is already in progress"), 409
        try:
            loader = sess.watcher.probe_prompt()
        except ConnectionError as e:
            lock.release()
            return _error(f"WTI session is dead: {e}. Click Reconnect."), 502
        if loader is None:
            lock.release()
            return _not_at_prompt(sess)
        return None

    def _not_at_prompt(sess):
        return _error(
            f"{sess.profile.name} is not at its boot prompt (it is probably "
            "running its OS), so nothing was sent. Reboot it to get back to "
            "the boot prompt."
        ), 409

    def _ppcbug_section_push(section: str):
        """Save form values for one PPCBug section, push, verify."""
        sess = _current_session()
        if sess is None:
            return _error("no session open"), 404
        ws = sess.watcher.status()
        if ws.state != "at_prompt":
            return _not_at_prompt(sess)
        loader = ws.loader or sess.profile.loader_hint
        if loader != "ppcbug":
            return _error("NIOT/ENV only apply to PPCBug"), 400
        fields = _ppcbug_section_fields(section)
        if not fields:
            return _error(f"unknown section {section!r}"), 400

        new_section_values, _merged = _ppcbug_section_save_to_profile(
            sess.profile, section, request.form
        )

        refused = _lock_at_prompt(sess)
        if refused:
            return refused
        lock: threading.Lock = sess.push_lock

        # Pick the right driver pair for this section.
        if section == "niot":
            write_fn = ppcbug_mod.write_niot
            read_fn = ppcbug_mod.read_niot
        else:
            write_fn = ppcbug_mod.write_env
            read_fn = ppcbug_mod.read_env

        transport = sess.transport
        profile = sess.profile
        values_to_push = new_section_values
        actor = _actor()

        job = sess.push_job
        job_lock: threading.Lock = sess.push_job_lock
        with job_lock:
            job["id"] += 1
            job["state"] = "running"
            job["started_at"] = time.time()
            job["finished_at"] = 0.0
            job["verify_html"] = ""
            job["error"] = ""

        def _runner():
            try:
                write_fn(transport, values_to_push)
                verify = read_fn(transport)
                diff = _diff_section(
                    fields, values_to_push, verify.params, loader="ppcbug"
                )
                _push_logged(sess, actor, f"{section.upper()} push", values_to_push,
                             verify.params, diff)
                with app.app_context():
                    html = render_template(
                        "_params_verify.html",
                        profile=profile,
                        fields=fields,
                        current=verify.params,
                        wrote=values_to_push,
                        diff=diff,
                    )
                with job_lock:
                    job["state"] = "done"
                    job["verify_html"] = html
                    job["finished_at"] = time.time()
            except Exception as e:
                _push_logged(sess, actor, f"{section.upper()} push", values_to_push, None, None,
                             error=str(e))
                with job_lock:
                    job["state"] = "error"
                    job["error"] = str(e)
                    job["finished_at"] = time.time()
            finally:
                lock.release()

        t = threading.Thread(target=_runner, daemon=True, name=f"push-{section}-{job['id']}")
        t.start()
        return render_template("_params_running.html", profile=profile)

    @app.post("/params/push/niot")
    def params_push_niot():
        return _ppcbug_section_push("niot")

    @app.post("/params/push/env")
    def params_push_env():
        return _ppcbug_section_push("env")

    def _ppcbug_section_save_only(section: str):
        """Save form values for one PPCBug section. No push.

        Used by the connected-mode 'Save' button (returns the params
        panel) and by the home-page section save forms (returns the
        profile list).
        """
        sess = _current_session()
        if sess is None:
            return _error("no session open"), 404
        if sess.profile.loader_hint != "ppcbug":
            return _error("NIOT/ENV only apply to PPCBug"), 400
        fields = _ppcbug_section_fields(section)
        if not fields:
            return _error(f"unknown section {section!r}"), 400
        _ppcbug_section_save_to_profile(sess.profile, section, request.form)
        # Re-render the same edit dialog so the user sees the saved
        # values reflected (and can continue editing or push).
        return render_template(
            "_params_edit_section.html",
            profile=sess.profile,
            fields=fields,
            section=section,
            section_label=section.upper(),
            saved_at=time.strftime("%H:%M:%S"),
        )

    @app.post("/params/save/niot")
    def params_save_niot():
        return _ppcbug_section_save_only("niot")

    @app.post("/params/save/env")
    def params_save_env():
        return _ppcbug_section_save_only("env")

    @app.post("/profiles/<name>/save/<section>")
    def profile_section_save(name: str, section: str):
        """Home-page per-section save. No push (no session needed)."""
        profile = profiles_mod.get_profile(name)
        if profile is None:
            return _error(f"no such profile: {name!r}"), 404
        if profile.loader_hint != "ppcbug":
            return _error("NIOT/ENV only apply to PPCBug"), 400
        if section not in ("niot", "env"):
            return _error(f"unknown section {section!r}"), 400
        _ppcbug_section_save_to_profile(profile, section, request.form)
        # Reflect the updated profile in the home page, with a Saved
        # badge next to the section's Save button.
        return _render_profile_list(saved_profile=profile.name, saved_section=section)

    @app.post("/params/push")
    def params_push():
        """Push the saved profile boot_params to the board (VxWorks, MOTLoad).

        PPCBug uses the split NIOT/ENV push routes instead, so its push
        button is on the action bar via /params/push/niot|env.
        """
        sess = _current_session()
        if sess is None:
            return _error("no session open"), 404
        ws = sess.watcher.status()
        if ws.state != "at_prompt":
            return _not_at_prompt(sess)
        loader = ws.loader or sess.profile.loader_hint
        if loader == "ppcbug":
            return _error("use the NIOT/ENV buttons for PPCBug pushes"), 400
        driver = _driver_for(loader)
        if driver is None:
            return _error(f"no driver for loader {loader!r}"), 400

        refused = _lock_at_prompt(sess)
        if refused:
            return refused
        lock: threading.Lock = sess.push_lock

        values = dict(sess.profile.boot_params)
        fields = schemas_mod.fields_for(loader)
        transport = sess.transport
        profile = sess.profile
        actor = _actor()

        job = sess.push_job
        job_lock: threading.Lock = sess.push_job_lock
        with job_lock:
            job["id"] += 1
            job["state"] = "running"
            job["started_at"] = time.time()
            job["finished_at"] = 0.0
            job["verify_html"] = ""
            job["error"] = ""

        def _runner():
            try:
                result = driver.write_params(transport, values)
                verify = driver.read_params(transport)
                # Only check fields the dialogue actually prompted for. A
                # profile can carry fields this board's boot ROM doesn't have
                # (e.g. unit_number on mv167), which would otherwise always
                # read back blank and be flagged as a failed write.
                written = {k: values[k] for k in result.fields_written if k in values}
                diff = _diff_section(fields, written, verify.params, loader=loader)
                _push_logged(sess, actor, "push", written, verify.params, diff)
                with app.app_context():
                    html = render_template(
                        "_params_verify.html",
                        profile=profile,
                        fields=fields,
                        current=verify.params,
                        wrote=values,
                        diff=diff,
                    )
                with job_lock:
                    job["state"] = "done"
                    job["verify_html"] = html
                    job["finished_at"] = time.time()
            except Exception as e:
                _push_logged(sess, actor, "push", values, None, None, error=str(e))
                with job_lock:
                    job["state"] = "error"
                    job["error"] = str(e)
                    job["finished_at"] = time.time()
            finally:
                lock.release()

        t = threading.Thread(target=_runner, daemon=True, name=f"push-{job['id']}")
        t.start()
        return render_template("_params_running.html", profile=profile)

    @app.get("/params/push/status")
    def params_push_status():
        """Return the latest push job state. While running, returns a
        "still running" snippet for hx-swap; when done, returns the
        verify panel; on error, returns an error snippet."""
        sess = _current_session()
        if sess is None:
            return _error("no session open"), 404
        job = sess.push_job
        job_lock: threading.Lock = sess.push_job_lock
        with job_lock:
            state = job["state"]
            html = job["verify_html"]
            err = job["error"]
        if state == "done":
            return html
        if state == "error":
            return f'<div class="error">push failed: {escape(err)}</div>' + render_template(
                "_params_actions.html",
                profile=sess.profile,
            )
        # running or idle: keep showing the running panel; client polls.
        return render_template(
            "_params_running.html",
            profile=sess.profile,
        )

    @app.get("/params/diag")
    def params_diag_form():
        """Show the diag-command picker dialog."""
        sess = _current_session()
        if sess is None:
            return _error("no session open"), 404
        loader = sess.watcher.status().loader or sess.profile.loader_hint
        if loader != "ppcbug":
            return _error(f"diag only supported on PPCBug (loader={loader!r})"), 400
        return render_template(
            "_params_diag_form.html",
            profile=sess.profile,
            diag_commands=ppcbug_mod.DIAG_COMMANDS,
        )

    @app.post("/params/diag")
    def params_diag():
        """Run the diag commands selected in the form.

        Reads diag_<key>=1 form fields (no profile persistence).
        Sends SD -> each selected command -> SD. Output is live in the
        terminal; this route returns a small status panel.
        """
        sess = _current_session()
        if sess is None:
            return _error("no session open"), 404
        loader = sess.watcher.status().loader or sess.profile.loader_hint
        if loader != "ppcbug":
            return _error(f"diag only supported on PPCBug (loader={loader!r})"), 400
        valid = {key for _label, key, _cmd in ppcbug_mod.DIAG_COMMANDS}
        enabled = {
            k[len("diag_"):] for k in request.form.keys()
            if k.startswith("diag_") and k[len("diag_"):] in valid
        }
        if not enabled:
            return _error("no diag commands selected; tick at least one box"), 400

        refused = _lock_at_prompt(sess)
        if refused:
            return refused
        lock: threading.Lock = sess.push_lock
        transport = sess.transport
        profile = sess.profile

        def _runner():
            try:
                ppcbug_mod.diag(transport, enabled)
            except Exception as e:
                print(f"[diag] error: {e}", file=__import__("sys").stderr, flush=True)
            finally:
                lock.release()

        t = threading.Thread(target=_runner, daemon=True, name="diag")
        t.start()
        return render_template("_params_diag.html", profile=profile, enabled=sorted(enabled))

    @app.get("/params/cnfg")
    def params_cnfg_form():
        """Show the one-shot VPD repair form (CNFG;M).

        Reads the board's current VPD via `CNFG` first so the form can
        pre-fill each field with whatever is on the board today --
        garbage values mean a corrupt block that needs repair; sane
        values let the user spot which fields actually need editing.
        """
        sess = _current_session()
        if sess is None:
            return _error("no session open"), 404
        ws = sess.watcher.status()
        loader = ws.loader or sess.profile.loader_hint
        if loader != "ppcbug":
            return _error(f"CNFG only supported on PPCBug (loader={loader!r})"), 400

        current: dict[str, str] = {}
        read_error = ""
        lock: threading.Lock = sess.push_lock
        if lock.acquire(blocking=False):
            try:
                result = ppcbug_mod.read_cnfg(sess.transport)
                current = result.params
                if not current:
                    read_error = (
                        f"CNFG returned no parsable fields "
                        f"(buffer was {len(result.raw)} bytes; "
                        f"check the terminal -- the board may not be at PPC1-Bug>)"
                    )
            except Exception as e:
                read_error = str(e)
            finally:
                lock.release()
        else:
            read_error = "another operation is running; current values not read"

        return render_template(
            "_params_cnfg.html",
            profile=sess.profile,
            current=current,
            read_error=read_error,
        )

    @app.post("/params/cnfg/run")
    def params_cnfg_run():
        """Kick off `CNFG;M` in a background thread. Values come from the
        form and are NOT saved to the profile -- VPD is per-board."""
        sess = _current_session()
        if sess is None:
            return _error("no session open"), 404
        ws = sess.watcher.status()
        if ws.state != "at_prompt":
            return _not_at_prompt(sess)
        loader = ws.loader or sess.profile.loader_hint
        if loader != "ppcbug":
            return _error(f"CNFG only supported on PPCBug (loader={loader!r})"), 400

        # Collect vpd_<key> form fields. Empty values mean "keep current".
        values: dict[str, str] = {}
        for _label, key in ppcbug_mod.CNFG_FIELDS:
            v = (request.form.get(f"vpd_{key}") or "").strip()
            if v:
                values[key] = v
        if not values:
            return _error("nothing to write; fill in at least one field"), 400

        refused = _lock_at_prompt(sess)
        if refused:
            return refused
        lock: threading.Lock = sess.push_lock
        transport = sess.transport
        profile = sess.profile
        actor = _actor()

        job = sess.cnfg_job
        job_lock: threading.Lock = sess.cnfg_job_lock
        with job_lock:
            job["id"] += 1
            job["state"] = "running"
            job["started_at"] = time.time()
            job["finished_at"] = 0.0
            job["done_html"] = ""
            job["error"] = ""

        def _runner():
            try:
                result = ppcbug_mod.write_cnfg(transport, values)
                _push_logged(sess, actor, "CNFG (board VPD)", values, None, None)
                with app.app_context():
                    html = render_template(
                        "_params_cnfg_done.html",
                        profile=profile,
                        fields_written=result.fields_written,
                    )
                with job_lock:
                    job["state"] = "done"
                    job["done_html"] = html
                    job["finished_at"] = time.time()
            except Exception as e:
                _push_logged(sess, actor, "CNFG (board VPD)", values, None, None, error=str(e))
                with job_lock:
                    job["state"] = "error"
                    job["error"] = str(e)
                    job["finished_at"] = time.time()
            finally:
                lock.release()

        t = threading.Thread(target=_runner, daemon=True, name=f"cnfg-{job['id']}")
        t.start()
        return render_template("_params_cnfg_running.html", profile=profile)

    @app.get("/params/cnfg/status")
    def params_cnfg_status():
        sess = _current_session()
        if sess is None:
            return _error("no session open"), 404
        job = sess.cnfg_job
        job_lock: threading.Lock = sess.cnfg_job_lock
        with job_lock:
            state = job["state"]
            html = job["done_html"]
            err = job["error"]
        if state == "done":
            return html
        if state == "error":
            return f'<div class="error">CNFG;M failed: {escape(err)}</div>' + render_template(
                "_params_actions.html",
                profile=sess.profile,
            )
        return render_template(
            "_params_cnfg_running.html",
            profile=sess.profile,
        )

    @app.post("/params/boot")
    def params_boot():
        sess = _current_session()
        if sess is None:
            return _error("no session open"), 404
        loader = sess.watcher.status().loader or sess.profile.loader_hint
        driver = _driver_for(loader)
        if driver is not None:
            refused = _lock_at_prompt(sess)
            if refused:
                return refused
            try:
                driver.boot(sess.transport)
            except ConnectionError as e:
                return _error(f"WTI session is dead during boot: {e}."), 502
            except RuntimeError as e:
                # MOTLoad: no boot script on the board, nothing was sent.
                return _error(str(e)), 409
            finally:
                sess.push_lock.release()
            # The board is leaving its boot prompt. Without this the watcher
            # kept saying at_prompt and the next push went into the OS shell.
            sess.watcher.mark_running()
            _mark(sess, "boot", "boot sent from the boot prompt")
            if sess.recorder is not None:
                sess.recorder.snapshot_booted("boot sent from bootsmith", preset=sess.profile.name)
        # Stay connected so the user can watch the boot scroll past in the
        # live serial pane. Render a small status panel that replaces the
        # params section but keeps the session open.
        return render_template(
            "_params_booting.html",
            profile=sess.profile,
            fields=schemas_mod.fields_for(sess.profile.loader_hint),
        )

    @app.post("/session/reboot")
    def session_reboot():
        """Reboot the crate from its running OS with the preset's reboot keys.

        Only from the OS: a probe CR first, and if the boot prompt answers
        nothing is sent (Boot is the button for that; `exit` typed into
        PPCBug or the vxWorks boot ROM means something else). Afterwards the
        watcher waits for the reboot banner and stops the auto-boot as usual.
        """
        sess = _current_session()
        if sess is None:
            return _error("no session open"), 404
        spec = profiles_mod.reboot_spec(sess.profile)
        if not spec:
            return _error(
                f"{sess.profile.name} has no reboot set, so nothing was sent. Edit "
                "the preset and fill in Reboot (e.g. exit, or dbpf <ioc>:SysReset 1). "
                "A crate that only reboots from its bootbar can't be rebooted here."
            ), 409
        try:
            data = profiles_mod.reboot_bytes(spec)
        except ValueError as e:
            return _error(f"preset reboot is invalid: {e}"), 400
        lock: threading.Lock = sess.push_lock
        if not lock.acquire(blocking=False):
            return _error("a push is in progress; reboot after it finishes"), 409
        try:
            if sess.watcher.probe_prompt() is not None:
                return _error(
                    f"{sess.profile.name} is at its boot prompt, so the reboot "
                    "was not sent. Use Boot to start it."
                ), 409
            sess.transport.write(data)
        except ConnectionError as e:
            return _error(f"WTI session is dead: {e}. Click Reconnect."), 502
        finally:
            lock.release()
        sess.watcher.rearm()
        _mark(sess, "reboot_sent", f"reboot sent ({spec})")
        print(
            f"[session/reboot] {sess.profile.name} via "
            f"{sess.terminal_server.host}:{sess.terminal_server.port}: sent {spec!r}",
            file=sys.stderr, flush=True,
        )
        return render_template("_params_rebooting.html", profile=sess.profile, spec=spec)

    @app.post("/session/send")
    def session_send():
        sess = _current_session()
        if sess is None:
            return _error("no session open"), 404
        raw = request.form.get("data", "")
        # Allow \r, \n, and literal escape "\\r" / "\\n" for one-shot CR / LF sends.
        data = raw.encode("utf-8").replace(b"\\r", b"\r").replace(b"\\n", b"\n")
        try:
            sess.transport.write(data)
        except ConnectionError as e:
            return _error(f"WTI session is dead: {e}"), 502
        return ("", 204)

    @app.post("/session/key")
    def session_key():
        """Send raw bytes from the terminal input.

        The browser posts a base64-encoded byte string in `b`. This is the
        path used by the interactive terminal box; one POST per keystroke or
        per small batch of bytes (the browser may coalesce fast typing).
        """
        import base64

        sess = _current_session()
        if sess is None:
            return _error("no session open"), 404
        b64 = request.form.get("b", "")
        try:
            data = base64.b64decode(b64)
        except Exception:
            return _error("bad base64"), 400
        if data:
            try:
                sess.transport.write(data)
            except ConnectionError as e:
                return _error(f"WTI session is dead: {e}"), 502
        return ("", 204)

    return app


def _snapshot(profile) -> dict:
    """What a preset edit can change, flattened to "area.key" -> value."""
    flat = {f"boot_params.{k}": v for k, v in profile.boot_params.items()}
    flat.update({f"deploy.{k}": v for k, v in (profile.deploy or {}).items()})
    flat["loader"] = profile.loader_hint
    flat["reboot"] = profile.reboot
    flat["consoles"] = ", ".join(f"{t.host}:{t.port}" for t in profile.terminal_servers)
    return flat


def _changes(before: dict, after: dict) -> dict:
    """{key: [old, new]} for what differs; "" stands for unset."""
    return {k: [before.get(k, ""), after.get(k, "")]
            for k in sorted(set(before) | set(after)) if before.get(k, "") != after.get(k, "")}


def _set_reboot(profile, form):
    """Take the preset dialog's Reboot field, if it was sent. Returns an
    error response for a value that can't be typed, else None."""
    if "reboot" not in form:
        return None
    spec = form.get("reboot", "").strip()
    if spec:
        try:
            profiles_mod.reboot_bytes(spec)
        except ValueError as e:
            return _error(f"Reboot: {e}"), 400
    profile.reboot = spec
    return None


def _set_deploy(profile, form):
    """Take the preset dialog's Deploy fields, if the section was sent
    (`deploy_sent`). Returns an error response for a bad value, else None."""
    if "deploy_sent" not in form:
        return None
    try:
        profile.deploy = profiles_mod.clean_deploy(
            {k: form.get(f"deploy_{k}", "") for k in profiles_mod.DEPLOY_KEYS}
        )
    except ValueError as e:
        return _error(f"Deploy: {e}"), 400
    return None


def _collect_boot_params(form, loader: str) -> dict[str, str]:
    """Pull `param_<key>` form fields into a {key: value} dict.

    Only keys that belong to the chosen loader's schema are kept, so
    switching loader doesn't bring along stale fields from the other.
    Empty values are dropped.
    """
    out: dict[str, str] = {}
    for _label, key in schemas_mod.fields_for(loader):
        v = form.get(f"param_{key}")
        if v is None:
            continue
        v = v.strip()
        if v:
            out[key] = v
    return out


def _collect_terminal_servers(form) -> list[profiles_mod.TerminalServer]:
    """Pull the repeated ts_name/ts_host/ts_port rows into TerminalServers.

    Blank template rows (all three fields empty) are skipped so the
    "+ Add terminal server" row doesn't need to be filled in to submit.
    Raises ValueError with a user-facing message on any other problem.
    """
    names = form.getlist("ts_name")
    hosts = form.getlist("ts_host")
    ports = form.getlist("ts_port")
    servers: list[profiles_mod.TerminalServer] = []
    seen: set[str] = set()
    for raw_name, raw_host, raw_port in zip(names, hosts, ports):
        name = raw_name.strip()
        host = raw_host.strip()
        port = raw_port.strip()
        if not name and not host and not port:
            continue
        if not name or not host or not port:
            raise ValueError("each terminal server needs a name, host, and port")
        if name in seen:
            raise ValueError(f"duplicate terminal server name: {name!r}")
        seen.add(name)
        try:
            port_int = int(port)
        except ValueError:
            raise ValueError(f"terminal server port must be an integer: {port!r}")
        servers.append(profiles_mod.TerminalServer(name=name, host=host, port=port_int))
    return servers


def _diff_section(fields, wrote: dict[str, str], got: dict[str, str], loader: str) -> list[dict]:
    """Compute the verify-panel diff for one PPCBug dialogue section.

    Mirrors the original /params/push logic: skip keep-current, treat
    `.` as clear (with the PPCBug NULL-only-on-file-name caveat), and
    treat single-char Y/N values as case-insensitive on PPCBug.
    """
    out: list[dict] = []
    for _label, key in fields:
        want = wrote.get(key, "")
        seen = got.get(key, "")
        if not want:
            continue
        if want == ".":
            if loader == "ppcbug" and key not in (
                "boot_file_name",
                "argument_file_name",
            ):
                continue
            if seen and seen.upper() != "NULL":
                out.append({"key": key, "want": "(cleared)", "got": seen})
            continue
        if len(want) == 1 and want.casefold() == seen.casefold():
            continue
        if want != seen:
            out.append({"key": key, "want": want, "got": seen})
    return out


def _error(msg: str) -> Response:
    # The page shows this HTML in its error banner, and msg can carry
    # profile names, hostnames and exception text, so escape it.
    return Response(
        f'<div class="error">{escape(msg)}</div>',
        status=400,
        content_type="text/html; charset=utf-8",
    )


def _sse(sess):
    """Server-sent events stream of serial bytes for the live view.

    Sends an initial 'snapshot' event with the ring-buffer history, then
    'chunk' events as new bytes arrive. Keepalive comments every ~15s so
    proxies don't kill the connection.
    """
    import sys

    transport = sess.transport
    print(
        f"[sse] subscriber attached for {sess.profile.name} "
        f"({transport.host}:{transport.port})",
        file=sys.stderr,
        flush=True,
    )
    snapshot = getattr(transport, "saved_history", lambda: b"")() + transport.snapshot()
    yield f"event: snapshot\ndata: {_b64(snapshot)}\n\n"
    q = transport.subscribe()
    last_keepalive = time.time()
    chunks_sent = 0
    try:
        while True:
            now = time.time()
            if q:
                # Coalesce every currently-queued chunk into ONE yield
                # to minimize the number of writes the gevent worker
                # has to make. Per-chunk yields here block when the
                # client's TCP receive window is small / contended,
                # causing the SSE generator to deadlock on a yield.
                merged = bytearray()
                drained = 0
                while q:
                    merged.extend(q.popleft())
                    drained += 1
                chunks_sent += drained
                yield f"event: chunk\ndata: {_b64(bytes(merged))}\n\n"
            else:
                if now - last_keepalive > 1.0:
                    yield ": keepalive\n\n"
                    last_keepalive = now
                time.sleep(0.05)
    finally:
        transport.unsubscribe(q)
        print(
            f"[sse] subscriber detached after {chunks_sent} chunks",
            file=sys.stderr,
            flush=True,
        )


def _b64(b: bytes) -> str:
    import base64

    return base64.b64encode(b).decode("ascii")
