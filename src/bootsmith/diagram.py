"""The path from a GitHub build to a crate, drawn as SVG.

    GitHub Actions -> RPM repo -> boot server -> boot choice -> console

One row per boot choice (preset). Each box says what is known about that
step and is colored by state; each arrow says whether the link is verified.
The same function draws one system or all of them, so "what am I about to
change?" has the same answer wherever it is asked.

Colors are classes defined in the SVG's own <style> using the page's CSS
variables, so the drawing follows the theme.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from markupsafe import Markup, escape

from . import pipeline, store

NODE_W, NODE_H = 208, 78
GAP_X, GAP_Y = 46, 22
PAD = 16
HEAD_H = 30
COLS = ("GitHub Actions", "RPM repo", "Boot server", "Boot choice", "Console")

_STYLE = """
.dg-node{fill:var(--panel);stroke:var(--border);stroke-width:1.5}
.dg-ok{stroke:#4caf7a}.dg-warn{stroke:#d9a441}.dg-bad{stroke:#d96666}
.dg-unknown{stroke:#6b7385;stroke-dasharray:5 4}.dg-info{stroke:var(--accent)}
.dg-t{fill:var(--fg);font:12px system-ui,sans-serif}
.dg-h{fill:var(--muted);font:600 10.5px system-ui,sans-serif;letter-spacing:.06em;text-transform:uppercase}
.dg-m{fill:var(--muted);font:11px ui-monospace,Menlo,Consolas,monospace}
.dg-b{font:600 12px system-ui,sans-serif;fill:var(--fg)}
.dg-sys{fill:var(--accent);font:700 14px system-ui,sans-serif}
.dg-e{stroke:#6b7385;stroke-width:1.8;fill:none}
.dg-e.dg-ok{stroke:#4caf7a}.dg-e.dg-warn{stroke:#d9a441}.dg-e.dg-bad{stroke:#d96666}
.dg-e.dg-unknown{stroke-dasharray:5 4}
.dg-ah.dg-ok{fill:#4caf7a}.dg-ah.dg-warn{fill:#d9a441}.dg-ah.dg-bad{fill:#d96666}.dg-ah{fill:#6b7385}
.dg-pill-ok{fill:#4caf7a}.dg-pill-warn{fill:#d9a441}.dg-pill-bad{fill:#d96666}.dg-pill-unknown{fill:#6b7385}.dg-pill-info{fill:var(--accent)}
"""


def _fit(text: str, n: int) -> str:
    text = str(text or "")
    return text if len(text) <= n else text[: n - 1] + "…"


def _ago(ts: float | None) -> str:
    if not ts:
        return "never"
    d = max(0, time.time() - ts)
    for unit, secs in (("d", 86400), ("h", 3600), ("m", 60)):
        if d >= secs:
            return f"{int(d // secs)}{unit} ago"
    return "just now"


@dataclass
class Box:
    state: str                # ok | warn | bad | unknown | info
    title: str
    lines: list[str]
    badge: str = ""           # short state word shown top right


def _github_box(st: pipeline.Status) -> tuple[Box, str]:
    gh = st.github or {}
    dep = st.deploy
    name = dep.get("github", "") or "(no GitHub repo set)"
    s = gh.get("state", "unset")
    if s == "unset":
        return Box("unknown", name, ["not configured"], "unknown"), "unknown"
    if s == "error":
        return Box("warn", name, [_fit(gh.get("error", ""), 30)], "error"), "unknown"
    if s == "none":
        return Box("warn", name, ["no Actions runs"], "none"), "unknown"
    last, good = gh.get("latest") or {}, gh.get("latest_success") or {}
    lines = []
    if good:
        lines.append(f"last good {good['sha'][:7]}")
    if last and last.get("status") != "completed":
        return Box("info", name, [f"building {last['sha'][:7]} ({last['branch']})"] + lines, "building"), "info"
    if last and last.get("conclusion") not in ("success", ""):
        lines.insert(0, f"{last['sha'][:7]} {last['conclusion']}")
        return Box("bad", name, lines, "failed"), "bad" if not good else "warn"
    return Box("ok", name, lines or ["ok"], "passing"), "ok"


def _repo_box(st: pipeline.Status) -> tuple[Box, str]:
    r = st.repo or {}
    url = st.deploy.get("repo", "")
    host = url.split("//", 1)[-1].rstrip("/") if url else "(no repo set)"
    s = r.get("state", "unset")
    if s == "unset":
        return Box("unknown", host, ["not configured"], "unknown"), "unknown"
    if s in ("unreachable", "unsupported"):
        return Box("warn", host, [_fit(r.get("error", ""), 30)], s), "bad"
    if s == "missing":
        return Box("bad", host, [f"{st.package}: not in repo"], "missing"), "bad"
    lines = [_fit(st.newest_nvr.replace(st.package + "-", "", 1), 30)]
    if st.build_in_repo is False:
        lines.append("latest good build not published")
        return Box("warn", host, lines, "behind"), "warn"
    return Box("ok", host, lines, "has rpm"), "ok"


def _server_box(st: pipeline.Status) -> tuple[Box, str]:
    dep = st.deploy
    host = dep.get("server", "") or "(no server set)"
    path = dep.get("install_path", "")
    lines = []
    if path:
        lines.append(_fit(path, 32))
    if st.installed:
        nvr = st.installed["nvr"].replace(st.package + "-", "", 1)
        lines.append("installed " + _fit(nvr, 20))
        if st.update_available:
            return Box("warn", host, lines + ["update available"], "update"), "ok"
        if st.installed_in_repo is False:
            return Box("warn", host, lines, "not in repo"), "warn"
        return Box("ok", host, lines, "installed"), "ok"
    lines.append("installed: unknown")
    return Box("unknown", host, lines, "unknown"), "unknown"


def _server_health(st: pipeline.Status, box: Box, edge: str) -> tuple[Box, str]:
    """Overlay the agent's report on the boot server box: a problem there
    (service down, files edited, disk full, agent silent) outranks the rest."""
    probs = pipeline.server_problems(st)
    if st.server is not None:
        box.lines.append("agent " + _ago_short(time.time() - st.server.get("ts", 0)))
    if any(lv == "bad" for lv, _ in probs):
        return Box("bad", box.title, box.lines, "problem"), "bad"
    if probs and box.state in ("ok", "unknown"):
        return Box("warn", box.title, box.lines, "check"), edge
    return box, edge


def _ago_short(s: float) -> str:
    s = max(0, int(s))
    return f"{s // 60}m ago" if s < 3600 else (f"{s // 3600}h ago" if s < 86400 else f"{s // 86400}d ago")


def _choice_box(st: pipeline.Status) -> tuple[Box, str]:
    if st.booted:
        nvr = st.booted["nvr"].replace(st.package + "-", "", 1)
        lines = ["booted " + _fit(nvr, 20), f"since {_ago(st.booted['ts'])}"]
        if st.needs_reboot:
            return Box("warn", st.preset, lines + ["reboot to load installed"], "reboot"), "warn"
        return Box("ok", st.preset, lines, "booted"), "ok"
    return Box("unknown", st.preset, ["booted: unknown", "(not seen rebooting yet)"], "unknown"), "unknown"


def _console_box(profile, last_seen: float | None, open_now: bool) -> Box:
    ts = profile.terminal_servers[0] if profile.terminal_servers else None
    title = f"{ts.host}:{ts.port}" if ts else "(no console)"
    lines = [ts.name if ts else ""]
    lines.append("open now" if open_now else f"last output {_ago(last_seen)}")
    return Box("ok" if open_now else ("info" if last_seen else "unknown"), title, lines,
               "open" if open_now else "")


def _node(x: float, y: float, b: Box) -> str:
    badge = ""
    if b.badge:
        w = 6.4 * len(b.badge) + 12
        badge = (f'<rect x="{x + NODE_W - w - 8}" y="{y + 7}" width="{w}" height="15" rx="7.5" '
                 f'class="dg-pill-{b.state}"/><text x="{x + NODE_W - w / 2 - 8}" y="{y + 18}" '
                 f'text-anchor="middle" style="font:600 9.5px system-ui;fill:#101216">'
                 f'{escape(b.badge)}</text>')
    full = " / ".join([b.title] + [l for l in b.lines if l])
    out = [f'<g><title>{escape(full)}</title>',
           f'<rect x="{x}" y="{y}" width="{NODE_W}" height="{NODE_H}" rx="8" class="dg-node dg-{b.state}"/>',
           f'<text x="{x + 10}" y="{y + 19}" class="dg-b">{escape(_fit(b.title, max(8, int((NODE_W - 24 - (6.4 * len(b.badge) + 12 if b.badge else 0)) / 6.6))))}</text>']
    for i, line in enumerate(b.lines[:3]):
        out.append(f'<text x="{x + 10}" y="{y + 38 + i * 15}" class="dg-m">{escape(_fit(line, 32))}</text>')
    return "".join(out) + badge + "</g>"


def _edge(x1: float, y: float, state: str, label: str) -> str:
    x2 = x1 + GAP_X
    mid = y + NODE_H / 2
    return (f'<path d="M{x1 + 2} {mid} H{x2 - 8}" class="dg-e dg-{state}"/>'
            f'<path d="M{x2 - 9} {mid - 5} L{x2 - 1} {mid} L{x2 - 9} {mid + 5}z" class="dg-ah dg-{state}"/>'
            f'<title>{escape(label)}</title>')


def _row(profile, system: str, st: pipeline.Status, y: float, port_open: bool) -> str:
    gh, _ = _github_box(st)
    rp, _ = _repo_box(st)
    sv, _ = _server_health(st, *_server_box(st))
    ch, _ = _choice_box(st)
    last = None
    if profile.terminal_servers:
        t = profile.terminal_servers[0]
        last = store.console_last(t.host, t.port)
    co = _console_box(profile, last, port_open)
    boxes = [gh, rp, sv, ch, co]
    # Each arrow is a claim about the link between two steps; it is drawn
    # solid only when bootsmith can back the claim, dashed when it cannot know.
    gh_ok = (st.github or {}).get("state") == "ok"
    repo_ok = (st.repo or {}).get("state") == "ok"
    if st.build_in_repo is True:
        e1 = ("ok", "build -> repo: the latest good build's RPM is in the repo")
    elif st.build_in_repo is False:
        e1 = ("warn", "build -> repo: the latest good build passed but its RPM is not in the repo yet")
    elif repo_ok and not gh_ok:
        e1 = ("unknown", "build -> repo: GitHub could not be read, so not confirmed")
    elif (st.repo or {}).get("state") in ("missing",):
        e1 = ("bad", "build -> repo: the package is not in the repo at all")
    else:
        e1 = ("unknown", "build -> repo: not confirmed (GitHub or the repo could not be read)")
    if st.installed is None:
        e2 = ("unknown", "repo -> server: nothing recorded as installed, so not verified")
    elif st.installed_in_repo is True:
        e2 = ("ok", "repo -> server: the installed build is in this repo")
    elif st.installed_in_repo is False:
        e2 = ("warn", "repo -> server: the installed build is NOT in this repo")
    else:
        e2 = ("unknown", "repo -> server: the repo could not be read, so not verified")
    if st.booted is None or st.installed is None:
        e3 = ("unknown", "server -> crate: not known what the crate booted")
    elif st.needs_reboot:
        e3 = ("warn", "server -> crate: the crate booted an older build than is installed; reboot it")
    else:
        e3 = ("ok", "server -> crate: the crate booted the installed build")
    e4 = ("ok", "crate <-> console: open now in bootsmith") if port_open else \
         ("unknown", "crate <-> console (WTI serial line): not open right now")
    edges = [e1, e2, e3, e4]
    out = []
    for i, b in enumerate(boxes):
        x = PAD + i * (NODE_W + GAP_X)
        out.append(_node(x, y, b))
        if i < 4:
            out.append(_edge(x + NODE_W, y, edges[i][0], edges[i][1]))
    return "".join(out)


def render(systems: list, *, open_ports: set[tuple[str, int]] | None = None,
           fetch: bool = True) -> Markup:
    """SVG for the given systems (`profiles.SystemGroup` list)."""
    open_ports = open_ports or set()
    if fetch:
        pipeline.prefetch([p for sg in systems for p in sg.presets])
    width = PAD * 2 + len(COLS) * NODE_W + (len(COLS) - 1) * GAP_X
    body, y = [], PAD
    for sg in systems:
        body.append(f'<text x="{PAD}" y="{y + 14}" class="dg-sys">{escape(sg.name)}</text>')
        y += 22
        for i, col in enumerate(COLS):
            body.append(f'<text x="{PAD + i * (NODE_W + GAP_X)}" y="{y + 8}" class="dg-h">{escape(col)}</text>')
        y += HEAD_H - 14
        wired = [p for p in sg.presets if (p.deploy or {}).get("package")]
        bare = [p.name for p in sg.presets if not (p.deploy or {}).get("package")]
        for p in wired:
            st = pipeline.inspect(p, sg.name, fetch=fetch)
            is_open = bool(p.terminal_servers) and (p.terminal_servers[0].host,
                                                    p.terminal_servers[0].port) in open_ports
            body.append(_row(p, sg.name, st, y, is_open))
            y += NODE_H + GAP_Y
        if bare:
            body.append(
                f'<text x="{PAD}" y="{y + 10}" class="dg-m">No deploy info (so no path to draw): '
                f'{escape(_fit(", ".join(bare), 120))}</text>'
            )
            y += 24
        y += 14
    height = y + PAD - 14
    if not systems:
        body.append(f'<text x="{PAD}" y="30" class="dg-t">No systems.</text>')
        height = 60
    return Markup(
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'class="diagram" role="img" aria-label="Path from GitHub to each crate">'
        f'<style>{_STYLE}</style>{"".join(body)}</svg>'
    )
