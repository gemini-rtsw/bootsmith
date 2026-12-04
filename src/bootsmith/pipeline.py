"""Where a boot choice's software comes from, and where things stand.

Follows the path the diagram draws, from the end of the chain back:

    crate  <-booted-  boot server  <-installed-  RPM repo  <-built-  GitHub Actions

For one preset's `deploy` block it asks the two places bootsmith can reach
by itself, read-only:

  * GitHub: the latest Actions runs of the repo that builds the RPM.
  * the RPM repo: its `repodata`, to see which builds of the package exist.

What is installed on the boot server and what the crate booted come from the
store (reported by an agent or recorded by hand; "booted" is also noted when
a reboot is seen). inspect() puts the four together and says in words what
needs doing, so the UI and the diagram agree.

Network access goes through http_get(), which tests replace. Every failure
becomes a state ("unreachable", "error"), never an exception: the page must
still draw when GitHub or the repo is down.
"""

from __future__ import annotations

import gzip
import io
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

from . import store

TIMEOUT_S = 4.0
CACHE_S = 60.0
_GITHUB_API = "https://api.github.com"

_cache: dict[str, tuple[float, object]] = {}
_cache_lock = threading.Lock()


def http_get(url: str, headers: dict | None = None, timeout: float = TIMEOUT_S) -> bytes:
    """GET `url` and return the body. Raises OSError-family errors."""
    if not url.lower().startswith(("http://", "https://")):
        raise OSError(f"only http(s) URLs are fetched, not {url[:40]!r}")
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (http/https only, validated)
        return resp.read()


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


_key_locks: dict[str, threading.Lock] = {}


def _cached(key: str, fn):
    """fn() at most once per CACHE_S per key. Callers that arrive while it
    runs wait for that one result (a page full of Builds buttons asks for the
    same repo at once) instead of each fetching it again."""
    with _cache_lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < CACHE_S:
            return hit[1]
        lock = _key_locks.setdefault(key, threading.Lock())
    with lock:
        with _cache_lock:
            hit = _cache.get(key)
            if hit and time.time() - hit[0] < CACHE_S:
                return hit[1]
        value = fn()
        with _cache_lock:
            _cache[key] = (time.time(), value)
        return value


# ---------------------------------------------------------------- GitHub


def github_state(repo: str, workflow: str = "") -> dict:
    """Latest Actions runs for `owner/repo`.

    {"state": "ok"|"none"|"error"|"unset", "latest": run, "latest_success": run,
     "error": str}; a run is {status, conclusion, sha, branch, event, at, url,
    title}. `latest_success` is the newest successful run of a push to the
    default branch (what produces the repo's RPM), falling back to any success.
    """
    if not repo:
        return {"state": "unset", "error": ""}
    return _cached(f"gh:{repo}:{workflow}", lambda: _github_state(repo, workflow))


def _github_state(repo: str, workflow: str) -> dict:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "bootsmith"}
    token = os.environ.get("BOOTSMITH_GITHUB_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    base = f"{_GITHUB_API}/repos/{repo}"
    url = (f"{base}/actions/workflows/{workflow}/runs" if workflow else f"{base}/actions/runs") \
        + "?per_page=30"
    try:
        data = json.loads(http_get(url, headers))
    except urllib.error.HTTPError as e:
        why = "not found or private (set BOOTSMITH_GITHUB_TOKEN)" if e.code in (401, 403, 404) \
            else f"HTTP {e.code}"
        return {"state": "error", "error": f"GitHub: {why}"}
    except (OSError, ValueError) as e:
        return {"state": "error", "error": f"GitHub unreachable: {_why(e)}"}
    runs = [_run(r) for r in data.get("workflow_runs", [])]
    if not runs:
        return {"state": "none", "error": "", "latest": None, "latest_success": None}
    ok = [r for r in runs if r["conclusion"] == "success"]
    pushes = [r for r in ok if r["event"] == "push"]
    return {"state": "ok", "error": "", "latest": runs[0],
            "latest_success": (pushes or ok or [None])[0]}


def _run(r: dict) -> dict:
    return {
        "status": r.get("status") or "", "conclusion": r.get("conclusion") or "",
        "sha": r.get("head_sha") or "", "branch": r.get("head_branch") or "",
        "event": r.get("event") or "", "at": r.get("updated_at") or r.get("created_at") or "",
        "url": r.get("html_url") or "", "title": (r.get("display_title") or "")[:80],
    }


# -------------------------------------------------------------- RPM repo


_EL_RE = re.compile(r"\.(el\d+)(?![0-9])")


def el_of(nvr: str) -> str:
    """'el8' for ...-8.git.abc1234.el8 (also el8_10 and the like), else ''."""
    m = _EL_RE.search(store.parse_nvr(nvr)["release"])
    return m.group(1) if m else ""


def repo_state(baseurl: str, package: str, el: str = "") -> dict:
    """Builds of `package` in the repo at `baseurl`, newest first.

    {"state": "ok"|"missing"|"unreachable"|"unsupported"|"unset",
     "nvrs": [nvr...], "other_el": [nvr...], "error": str}. "missing" means the
    repo answers but has no such package (for `el`, when given).

    The repo is one flat folder holding el8 and el9 builds side by side, so
    with `el` set only that EL's builds count; the rest go to `other_el`
    (an el9 build is not an update for an el8 server).
    """
    if not baseurl:
        return {"state": "unset", "nvrs": [], "error": ""}
    packages = _cached(f"repo:{baseurl}", lambda: _read_repo(baseurl))
    if packages.get("error"):
        return {"state": packages["state"], "nvrs": [], "error": packages["error"]}
    rows = packages["by_name"].get(package, [])
    if not rows:
        return {"state": "missing", "nvrs": [], "error": ""}
    # Newest = built last. Not rpm version order on purpose: our releases
    # carry the git hash (2.11-8.nobranch.1045fe5), so builds of one version
    # would be ranked by their hashes, which says nothing about age.
    rows = sorted(rows, key=lambda r: r[1], reverse=True)
    nvrs = [r[0] for r in rows]
    other = []
    if el:
        other = [n for n in nvrs if el_of(n) != el]
        nvrs = [n for n in nvrs if el_of(n) == el]
        if not nvrs:
            return {"state": "missing", "nvrs": [], "other_el": other, "error": ""}
    return {"state": "ok", "nvrs": nvrs, "other_el": other, "error": ""}


def repo_builds(baseurl: str, package: str, el: str = "") -> dict:
    """Like repo_state, with each build's time and file:
    {"state", "error", "builds": [{"nvr", "built", "url"}...] newest first}."""
    if not baseurl:
        return {"state": "unset", "error": "", "builds": []}
    packages = _cached(f"repo:{baseurl}", lambda: _read_repo(baseurl))
    if packages.get("error"):
        return {"state": packages["state"], "error": packages["error"], "builds": []}
    base = baseurl.rstrip("/") + "/"
    rows = sorted(packages["by_name"].get(package, []), key=lambda r: r[1], reverse=True)
    builds = [{"nvr": n, "built": b, "url": base + h if h else ""} for n, b, h in rows
              if not el or el_of(n) == el]
    return {"state": "ok" if builds else "missing", "error": "", "builds": builds}


def _read_repo(baseurl: str) -> dict:
    base = baseurl.rstrip("/") + "/"
    try:
        repomd = ET.fromstring(http_get(base + "repodata/repomd.xml"))
        href = ""
        for data in repomd:
            if data.tag.endswith("}data") and data.get("type") == "primary":
                for child in data:
                    if child.tag.endswith("}location"):
                        href = child.get("href", "")
        if not href:
            return {"state": "unreachable", "error": "repomd.xml has no primary metadata"}
        raw = http_get(base + href, timeout=15.0)
    except (OSError, ET.ParseError) as e:
        return {"state": "unreachable", "error": f"repo unreachable: {_why(e)}"}
    try:
        xml = _decompress(raw, href)
    except _Unsupported as e:
        return {"state": "unsupported", "error": str(e)}
    except (OSError, EOFError, ValueError) as e:
        return {"state": "unreachable", "error": f"repo metadata unreadable: {e}"}
    by_name: dict[str, list[tuple[str, int, str]]] = {}
    try:
        for _ev, el in ET.iterparse(io.BytesIO(xml), events=("end",)):
            if not el.tag.endswith("}package"):
                continue
            name = ver = rel = href = ""
            built = 0
            for c in el:
                t = c.tag.rsplit("}", 1)[-1]
                if t == "name":
                    name = c.text or ""
                elif t == "version":
                    ver, rel = c.get("ver", ""), c.get("rel", "")
                elif t == "time":
                    built = int(c.get("build", "0") or 0)
                elif t == "location":
                    href = c.get("href", "")
            if name:
                by_name.setdefault(name, []).append((f"{name}-{ver}-{rel}", built, href))
            el.clear()
    except ET.ParseError as e:
        return {"state": "unreachable", "error": f"repo metadata unreadable: {e}"}
    return {"state": "ok", "error": "", "by_name": by_name}


def _why(e: Exception) -> str:
    """A short reason for a failed request: 'connection refused', 'timed out', ..."""
    reason = getattr(e, "reason", None) or e
    if isinstance(reason, (TimeoutError,)) or "timed out" in str(reason):
        return "timed out"
    if isinstance(reason, ConnectionRefusedError):
        return "connection refused"
    if isinstance(reason, OSError) and reason.strerror:
        return reason.strerror.lower()
    return str(reason)[:60]


class _Unsupported(Exception):
    pass


def _decompress(raw: bytes, href: str) -> bytes:
    if href.endswith(".gz"):
        return gzip.decompress(raw)
    if href.endswith(".zst"):
        try:
            import zstandard
        except ImportError:
            raise _Unsupported("repo metadata is zstd-compressed; install the zstandard package")
        return zstandard.ZstdDecompressor().stream_reader(io.BytesIO(raw)).read()
    if href.endswith(".xml"):
        return raw
    raise _Unsupported(f"repo metadata compression not supported: {href.rsplit('.', 1)[-1]}")


def prefetch(profiles) -> None:
    """Warm the cache for many presets at once, so a diagram of every system
    waits for the slowest lookup instead of the sum of them."""
    from concurrent.futures import ThreadPoolExecutor

    jobs = set()
    for p in profiles:
        d = getattr(p, "deploy", None) or {}
        if not d.get("package"):
            continue
        if d.get("github"):
            jobs.add(("gh", d["github"], d.get("workflow", "")))
        if d.get("repo"):
            jobs.add(("repo", d["repo"], ""))
    if not jobs:
        return

    def run(j):
        try:
            if j[0] == "gh":
                github_state(j[1], j[2])
            else:
                repo_state(j[1], "")
        except Exception:  # noqa: BLE001 - inspect() reports failures per preset
            pass

    with ThreadPoolExecutor(max_workers=8) as ex:
        list(ex.map(run, jobs))


# --------------------------------------------------------------- inspect


@dataclass
class Status:
    """Everything known about one boot choice's software, plus what to do."""

    system: str
    preset: str
    deploy: dict
    github: dict = field(default_factory=dict)
    repo: dict = field(default_factory=dict)
    installed: dict | None = None      # store row: nvr, git_hash, ts, source
    booted: dict | None = None
    previous: list[dict] = field(default_factory=list)  # older installed rows
    build_in_repo: bool | None = None  # latest good build's RPM is in the repo
    newest_nvr: str = ""
    update_available: bool = False     # repo has a build newer than installed
    needs_reboot: bool = False         # installed differs from booted
    installed_in_repo: bool | None = None  # the installed build can be found in the repo
    el: str = ""                       # EL the server runs (set, reported, or from the installed build)
    server: dict | None = None         # the boot server's last agent report (store.server_status)
    notes: list[tuple[str, str]] = field(default_factory=list)  # (level, text)

    @property
    def package(self) -> str:
        return self.deploy.get("package", "")


def inspect(profile, system: str, *, fetch: bool = True) -> Status:
    """Status for one preset. `fetch=False` skips GitHub and the repo (used
    where only stored state is wanted, e.g. the system list)."""
    dep = dict(getattr(profile, "deploy", None) or {})
    st = Status(system=system, preset=profile.name, deploy=dep)
    pkg = dep.get("package", "")
    if not pkg:
        st.notes.append(("info", "No deploy info on this preset: add the RPM, server and "
                                 "repo (Edit preset > Deploy) to see where it comes from."))
        return st

    ikey = store.installed_key(system, dep)
    st.installed = store.current_deployed(ikey, pkg, "installed")
    st.server = store.server_status(dep["server"]) if dep.get("server") else None
    host = ((st.server or {}).get("report") or {}).get("host")
    reported_el = str(host.get("el") or "") if isinstance(host, dict) else ""
    st.el = dep.get("el") or reported_el or (el_of(st.installed["nvr"]) if st.installed else "")
    if fetch:
        st.github = github_state(dep.get("github", ""), dep.get("workflow", ""))
        st.repo = repo_state(dep.get("repo", ""), pkg, st.el)
    else:
        st.github = {"state": "unset"}
        st.repo = {"state": "unset", "nvrs": []}
    st.booted = store.current_deployed(system, pkg, "booted")
    st.previous = store.deployed_history(ikey, pkg, "installed", limit=10)[1:]

    nvrs = st.repo.get("nvrs", [])
    st.newest_nvr = nvrs[0] if nvrs else ""
    if st.installed and nvrs:
        # Repo order is newest first: anything ahead of the installed build is newer.
        st.update_available = st.installed["nvr"] in nvrs and nvrs.index(st.installed["nvr"]) > 0
        st.installed_in_repo = st.installed["nvr"] in nvrs
    if st.installed and st.booted and st.installed["nvr"] != st.booted["nvr"]:
        st.needs_reboot = True

    good = (st.github.get("latest_success") or {}).get("sha", "")
    if good and st.repo.get("state") == "ok":
        st.build_in_repo = any(_hash_matches(n, good) for n in nvrs)
    _explain(st)
    return st


def _hash_matches(nvr: str, sha: str) -> bool:
    h = store.parse_nvr(nvr)["git_hash"]
    return bool(h) and sha.lower().startswith(h[:7].lower())


def _explain(st: Status) -> None:
    n, dep = st.notes, st.deploy
    gh, repo = st.github, st.repo
    if gh.get("state") == "unset":
        n.append(("info", "No GitHub repo set, so the build side of the path is unknown."))
    elif gh.get("state") == "error":
        n.append(("warn", gh["error"]))
    elif gh.get("state") == "none":
        n.append(("warn", f"{dep['github']} has no Actions runs."))
    elif gh.get("state") == "ok":
        last = gh.get("latest") or {}
        if last.get("status") != "completed":
            n.append(("info", f"A build is running ({last.get('branch')} {last.get('sha', '')[:7]})."))
        elif last.get("conclusion") not in ("success", ""):
            n.append(("bad", f"The latest build {last.get('sha', '')[:7]} {last.get('conclusion')}."))
    if repo.get("state") == "unset":
        n.append(("info", "No RPM repo set, so what is available is unknown."))
    elif repo.get("state") in ("unreachable", "unsupported"):
        n.append(("warn", repo["error"]))
    elif repo.get("state") == "missing" and repo.get("other_el"):
        n.append(("bad", f"{st.package} has no {st.el} build in the repo, only "
                         f"{', '.join(sorted({el_of(x) or '?' for x in repo['other_el']}))}."))
    elif repo.get("state") == "missing":
        n.append(("bad", f"{st.package} is not in the repo (not built, not published, or the "
                         "repo is not wired up)."))
    if repo.get("state") == "ok" and not st.el and len({el_of(x) for x in repo["nvrs"]}) > 1:
        n.append(("warn", "The repo has builds for more than one EL and this preset does not say "
                          "which the server runs: set EL (Edit preset > Deploy) so the newest "
                          "build shown is one the server can install."))
    if st.build_in_repo is False:
        sha = gh["latest_success"]["sha"][:7]
        n.append(("warn", f"Build {sha} passed but its RPM is not in the repo yet."))
    if st.installed is None:
        n.append(("info", "Nothing recorded as installed: record it, or let an agent report it."))
    if st.installed_in_repo is False:
        n.append(("warn", f"Installed {st.installed['nvr']} is not in the repo (installed by hand, "
                          "or from a repo this does not point at)."))
    if st.update_available:
        n.append(("good", f"Newer build in the repo: {st.newest_nvr} (installed {st.installed['nvr']})."))
    if st.needs_reboot:
        n.append(("warn", "Installed is newer than what the crate booted: reboot it to load it."))
    _explain_server(st)


STALE_S = 26 * 3600   # the agent checks in daily (and after every dnf transaction)
DISK_WARN_PCT = 90


def server_problems(st: Status) -> list[tuple[str, str]]:
    """What the boot server's last agent report says is wrong for this preset.
    Never raises: a malformed stored report becomes one warning instead of
    taking the page (or the diagram) down."""
    try:
        return _server_problems(st)
    except Exception as e:  # noqa: BLE001
        return [("warn", f"Could not read the last report from {st.deploy.get('server')}: {e}")]


def _server_problems(st: Status) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    server = st.deploy.get("server", "")
    if not server or st.server is None:
        return out
    rep = st.server.get("report") or {}
    age = time.time() - st.server.get("ts", 0)
    if age > STALE_S:
        out.append(("warn", f"{server} last reported {int(age // 3600)}h {int(age % 3600 // 60)}m ago: "
                            "its agent may be stopped or unable to reach Bootsmith."))
    if st.package in (rep.get("missing") or []):
        out.append(("bad", f"{st.package} is not installed on {server}."))
    for p in rep.get("packages") or []:
        if p.get("package") == st.package and p.get("changed_files"):
            files = ", ".join((p.get("changed") or [])[:3])
            out.append(("warn", f"{p['changed_files']} file(s) of {st.package} changed on {server} since it "
                                f"was installed (edited by hand?): {files}"))
    for d in rep.get("disk") or []:
        if d.get("missing"):
            out.append(("warn", f"{d['path']} does not exist on {server}."))
        elif (d.get("used_pct") or 0) >= DISK_WARN_PCT:
            out.append(("warn", f"{d['path']} on {server} is {d['used_pct']}% full ({d.get('free_gb')} GB free)."))
    for s in rep.get("services") or []:
        if s.get("state") not in ("active", "running"):
            out.append(("bad", f"{s.get('kind', 'service')} {s.get('name')} on {server} is {s.get('state')}: "
                               "crates booting from it may fail."))
    return out


def _explain_server(st: Status) -> None:
    if st.deploy.get("server") and st.server is None and st.deploy.get("server") != "pisces-control":
        st.notes.append(("info", f"No agent report from {st.deploy['server']} yet: install bootsmith-agent there "
                                 "so installed builds and its health show up by themselves."))
    st.notes.extend(server_problems(st))
