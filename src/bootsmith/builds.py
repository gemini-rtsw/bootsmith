"""The builds of one preset's RPM in the repo, newest first, placed against
what is installed on its boot server, with the commands to install any of
them by hand.

Only looks. Nothing here connects to a boot server or installs anything: the
page gives a person exact commands to copy (ssh as BOOTSMITH_SSH_USER, default
software; then dnf), and the agent on the boot server reports the result back
(or the person records it with one click).
"""

from __future__ import annotations

import os
import shlex

from . import pipeline, store
from .updates import rpm_compare

MAX_OLDER = 10   # older builds listed below the installed one


def ssh_user() -> str:
    return os.environ.get("BOOTSMITH_SSH_USER", "software").strip()


def _el(dep: dict, installed: dict | None, server: dict | None) -> str:
    # Same order as pipeline.inspect: set on the preset, reported, or the installed build's.
    host = ((server or {}).get("report") or {}).get("host")
    reported = str(host.get("el") or "") if isinstance(host, dict) else ""
    return dep.get("el") or reported or (pipeline.el_of(installed["nvr"]) if installed else "")


def build_list(profile, system: str) -> dict:
    """Everything the builds panel and its badge need for one preset."""
    dep = dict(getattr(profile, "deploy", None) or {})
    pkg = dep.get("package", "")
    out = {"system": system, "preset": profile.name, "deploy": dep, "package": pkg,
           "server": dep.get("server", ""), "state": "unset", "error": "",
           "rows": [], "newer": 0, "installed": None, "booted": None, "agent": None,
           "el": "", "installed_in_repo": None, "hidden_older": 0, "ssh_user": ssh_user()}
    if not pkg:
        out["error"] = "This preset has no deploy info (Edit preset > Deploy: package, server, repo)."
        return out
    installed = store.current_deployed(store.installed_key(system, dep), pkg, "installed")
    booted = store.current_deployed(system, pkg, "booted")
    server = store.server_status(dep["server"]) if dep.get("server") else None
    el = _el(dep, installed, server)
    out.update(installed=installed, booted=booted, agent=server, el=el)

    r = pipeline.repo_builds(dep.get("repo", ""), pkg, el)
    out["state"], out["error"] = r["state"], r.get("error", "")
    builds = r["builds"]
    inst_nvr = (installed or {}).get("nvr", "")
    inst_row = next((b for b in builds if b["nvr"] == inst_nvr), None)
    out["installed_in_repo"] = bool(inst_row) if inst_nvr else None
    gh = dep.get("github", "")

    rows, older = [], 0
    for b in builds:                          # newest (built last) first
        h = store.parse_nvr(b["nvr"]).get("git_hash", "")
        row = dict(b, hash=h,
                   commit_url=f"https://github.com/{gh}/commit/{h}" if gh and h else "",
                   installed=b["nvr"] == inst_nvr,
                   booted=bool(booted) and b["nvr"] == booted["nvr"],
                   newer=bool(inst_row) and b["built"] > inst_row["built"] and b["nvr"] != inst_nvr,
                   verb="install")
        if inst_nvr and not row["installed"] and rpm_compare(b["nvr"], inst_nvr) < 0:
            row["verb"] = "downgrade"         # dnf refuses "install" of a lower NVR
        if inst_row and not row["newer"] and not row["installed"]:
            older += 1
            if older > MAX_OLDER and not row["booted"]:
                continue
        row["commands"] = commands(out, row, inst_row) if not row["installed"] else None
        rows.append(row)
    out["rows"] = rows
    out["hidden_older"] = max(0, older - MAX_OLDER)
    out["newer"] = sum(1 for x in rows if x["newer"])
    return out


def commands(info: dict, row: dict, inst_row: dict | None) -> dict:
    """Copy-paste steps to put `row` on the boot server, and to go back."""
    server, pkg, user = info["server"], info["package"], info["ssh_user"]
    q = shlex.quote
    install = f"sudo dnf {row['verb']} --nogpgcheck {q(row['url'])}" if row.get("url") else ""
    steps = [f"rpm -q {q(pkg)}", install, f"rpm -q {q(pkg)}"]
    if info.get("agent"):
        steps.append("sudo bootsmith-report")
    run = [s for s in steps if s]
    out = {
        "ssh": f"ssh {user}@{server}" if server else "",
        "steps": "\n".join(run),
        # One paste from the workstation: log in, install, show the result.
        # The first rpm -q only shows what is there (it fails when nothing is),
        # so it must not stop the rest.
        "oneliner": (f"ssh -t {user}@{server} {q(run[0] + '; ' + ' && '.join(run[1:]))}"
                     if server and install else ""),
        "rollback": "", "rollback_nvr": "",
    }
    if inst_row and inst_row.get("url"):
        verb = "downgrade" if rpm_compare(inst_row["nvr"], row["nvr"]) < 0 else "install"
        out["rollback"] = f"sudo dnf {verb} --nogpgcheck {q(inst_row['url'])}"
        out["rollback_nvr"] = inst_row["nvr"]
    return out
