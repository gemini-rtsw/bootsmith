"""Is there a newer Bootsmith or rpm-repo-mirror build in the RPM repo?

This only looks. Nothing here installs, upgrades or restarts anything: the
/updates page tells a person what is new, what to run, and how to go back.

What is installed comes from /var/lib/bootsmith/state/host-packages, written
on the host by bootsmith-host-packages (rpm -q, before each start and after
every dnf transaction), because the app runs in a container and cannot ask the host's rpm.
What is available comes from the repo in BOOTSMITH_UPDATE_REPO (the unit sets
http://<this host>:8081/rpm-repo/).

"Newer" means built later, not rpm version order: older releases carry only
the git hash (0.1.0-3.git5daa65a), so rpm would order those builds by their
hash letters. rpm order is still used to say whether dnf calls the change an
install (upgrade) or a downgrade, because dnf refuses the wrong one.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

from . import pipeline, store

# (package, what to call it, GitHub repo whose commits it is built from)
PACKAGES = (
    ("bootsmith", "Bootsmith", "gemini-rtsw/bootsmith"),
    ("rpm-repo-mirror", "RPM repo mirror", "gemini-rtsw/gemini-rtsw-repo"),
)
IMAGE_REPO = "ghcr.io/gemini-rtsw/bootsmith"
HOST_FILE = "host-packages"

_TAG_HASH = re.compile(r"-git([0-9a-f]{7,40})$")


def repo_url() -> str:
    return os.environ.get("BOOTSMITH_UPDATE_REPO", "").strip()


def running_image() -> str:
    return os.environ.get("BOOTSMITH_IMAGE", "").strip()


def host_packages() -> tuple[dict, float | None]:
    """({name: {"nvr", "built", "installed_at"}}, when the file was written)."""
    path = Path(store.state_dir()) / HOST_FILE
    try:
        text = path.read_text(errors="replace")
        seen = path.stat().st_mtime
    except OSError:
        return {}, None
    out = {}
    for line in text.splitlines():
        f = line.split()
        if len(f) != 4:
            continue
        name, vr, built, inst = f
        try:
            out[name] = {"nvr": f"{name}-{vr}", "built": int(built), "installed_at": int(inst)}
        except ValueError:
            continue
    return out, seen


# ------------------------------------------------------------ rpm ordering

_SEG = re.compile(r"[0-9]+|[a-zA-Z]+")


def _rpmvercmp(a: str, b: str) -> int:
    """rpm's comparison of one version or release string: 1, 0 or -1.
    (No ~ or ^ handling: no Gemini package uses them.)"""
    if a == b:
        return 0
    sa, sb = _SEG.findall(a), _SEG.findall(b)
    for x, y in zip(sa, sb):
        xd, yd = x.isdigit(), y.isdigit()
        if xd != yd:
            return 1 if xd else -1          # a number beats letters
        if xd:
            x, y = int(x), int(y)
        if x != y:
            return 1 if x > y else -1
    if len(sa) != len(sb):
        return 1 if len(sa) > len(sb) else -1
    return 0


def rpm_compare(nvr_a: str, nvr_b: str) -> int:
    """Compare two NVRs of one package as dnf does (no epoch in ours)."""
    try:
        _, va, ra = nvr_a.rsplit("-", 2)
        _, vb, rb = nvr_b.rsplit("-", 2)
    except ValueError:
        return 0
    return _rpmvercmp(va, vb) or _rpmvercmp(ra, rb)


# ------------------------------------------------------------------ check


def _hash(nvr: str) -> str:
    return store.parse_nvr(nvr).get("git_hash", "") if nvr else ""


def _check_one(name: str, label: str, github: str, url: str, installed: dict | None,
               run_hash: str) -> dict:
    it = {"name": name, "label": label, "github": github, "state": "unknown", "note": "",
          "installed": None, "installed_url": "", "newest": None, "newer": [],
          "install_verb": "install", "rollback_verb": "downgrade", "compare_url": "",
          "image": "", "running_image": "", "restart_pending": False}
    allb = pipeline.repo_builds(url, name)
    if allb["state"] not in ("ok", "missing"):
        it["state"], it["note"] = "unreachable", allb.get("error") or "repo not set"
        return it
    builds = allb["builds"]

    guessed = False
    if not installed and name == "bootsmith" and run_hash:
        # No host record (yet): the running image names the build.
        for b in builds:
            if _hash(b["nvr"]) == run_hash:
                installed, guessed = {"nvr": b["nvr"], "built": b["built"]}, True
                break
    if not installed:
        it["state"] = "absent" if name != "bootsmith" else "unknown"
        it["note"] = ("not installed on this host" if name != "bootsmith"
                      else "cannot tell which build is installed")
        return it
    it["installed"] = dict(installed, guessed=guessed)

    el = pipeline.el_of(installed["nvr"])
    builds = [b for b in builds if not el or pipeline.el_of(b["nvr"]) == el]
    row = next((b for b in builds if b["nvr"] == installed["nvr"]), None)
    if row:
        it["installed_url"] = row["url"]
    built = installed.get("built") or (row or {}).get("built") or 0
    it["newer"] = [b for b in builds if b["built"] > built and b["nvr"] != installed["nvr"]]

    if name == "bootsmith":
        it["running_image"] = running_image()
        inst_hash = _hash(installed["nvr"])
        it["restart_pending"] = bool(run_hash and inst_hash and run_hash != inst_hash)

    if not it["newer"]:
        it["state"] = "current"
        return it
    new = it["newer"][0]
    it["state"], it["newest"] = "update", new
    it["install_verb"] = "install" if rpm_compare(new["nvr"], installed["nvr"]) > 0 else "downgrade"
    it["rollback_verb"] = "downgrade" if rpm_compare(installed["nvr"], new["nvr"]) < 0 else "install"
    a, b = _hash(installed["nvr"]), _hash(new["nvr"])
    if a and b:
        it["compare_url"] = f"https://github.com/{github}/compare/{a}...{b}"
    if name == "bootsmith":
        p = store.parse_nvr(new["nvr"])
        if p.get("version") and b:
            it["image"] = f"{IMAGE_REPO}:{p['version']}-git{b}"
    if not row:
        it["note"] = ("the build installed now is not in the repo, so a rollback "
                      "needs its RPM from somewhere else")
    return it


def check() -> dict:
    """Everything the /updates page and the header badge need."""
    url = repo_url()
    host, seen = host_packages()
    m = _TAG_HASH.search(running_image())
    run_hash = m.group(1) if m else ""
    items = []
    for name, label, gh in PACKAGES:
        try:
            items.append(_check_one(name, label, gh, url, host.get(name), run_hash))
        except Exception as e:  # noqa: BLE001 - a notice must never break a page
            items.append({"name": name, "label": label, "state": "unknown",
                          "note": f"check failed: {e}", "newer": [], "restart_pending": False})
    return {
        "repo": url,
        "items": items,
        "updates": [i for i in items if i["state"] == "update"],
        "restart_pending": any(i.get("restart_pending") for i in items),
        "host_seen": seen,
        "host_age_s": (time.time() - seen) if seen else None,
        "checked": time.time(),
    }
