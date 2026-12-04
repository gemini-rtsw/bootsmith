"""bootsmith-report: tell Bootsmith what this boot server has.

Runs on a boot server (mkotcsboot-lv1, mkorpmfs-lv1, ...) from the
bootsmith-report.path after every dnf transaction, once a day from
bootsmith-report.timer, or by hand:

    bootsmith-report                 # report and print Bootsmith's answer
    bootsmith-report --dry-run       # print the report, send nothing
    bootsmith-report --server NAME   # when the hostname differs from the
                                     # name the presets give this server

What it sends (all read-only on this machine):
  * packages  for each IOC package Bootsmith wants from this server: the
              installed build, when it was installed, and files changed
              since (rpm -V), which catches hand edits to boot files
  * host      OS and EL version, kernel, uptime
  * disk      free space where the IOCs are installed
  * services  systemd units and containers the crates depend on (NFS,
              TFTP, the nfsv2 container), running or not

Which packages: PACKAGES in the settings file, plus whatever Bootsmith
answers it wants from this server (remembered in STATE_DIR), so a new
preset on Bootsmith is picked up without touching this machine.

Settings: /etc/sysconfig/bootsmith-report (environment overrides it).
Standard library only; runs on the system Python of EL8 and EL9.
"""

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

VERSION = "0.2.0"
CONF = "/etc/sysconfig/bootsmith-report"
STATE_DIR = "/var/lib/bootsmith-agent"


def load_conf(path=CONF):
    env = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    env.update({k: v for k, v in os.environ.items()
                if k.startswith("BOOTSMITH_") or k in ("PACKAGES", "DISK_PATHS", "SERVICES",
                                                        "CONTAINERS", "STATE_DIR", "SERVER")})
    return env


def run(cmd, timeout=60):
    """(returncode, stdout); never raises."""
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           universal_newlines=True, timeout=timeout)
        return r.returncode, r.stdout
    except (OSError, subprocess.SubprocessError):
        return 127, ""


# ------------------------------------------------------------- what to read

def package_info(pkg):
    """Newest installed build of pkg, or None."""
    rc, out = run(["rpm", "-q", "--qf", "%{NAME}-%{VERSION}-%{RELEASE}\t%{INSTALLTIME}\n", pkg])
    rows = [l.split("\t") for l in out.splitlines() if "\t" in l]
    if rc != 0 or not rows:
        return None
    nvr, when = rows[-1]
    info = {"package": pkg, "nvr": nvr}
    try:
        info["installed_at"] = int(when)
    except ValueError:
        pass
    # rpm -V: files whose content (5) or size (S) changed since install.
    # Config files and missing docs are left out: they are expected to differ.
    _rc, out = run(["rpm", "-V", "--nomtime", "--nouser", "--nogroup", "--nomode", nvr], timeout=120)
    changed = []
    for line in out.splitlines():
        # "S.5....T.  c /etc/x" or "missing   d /usr/share/doc/y": flags, an
        # optional attribute letter (c config, d doc, g ghost, ...), the path
        parts = line.split()
        if len(parts) < 2:
            continue
        flags, path = parts[0], parts[-1]
        attr = parts[1] if len(parts) == 3 else ""
        if attr in ("c", "d", "g"):
            continue
        if flags == "missing":
            changed.append("missing " + path)
        elif "5" in flags or "S" in flags:
            changed.append(path)
    info["changed_files"] = len(changed)
    if changed:
        info["changed"] = changed[:20]
    return info


def host_info():
    h = {"hostname": socket.gethostname(), "agent": VERSION}
    try:
        with open("/etc/os-release") as f:
            osr = dict(l.rstrip("\n").split("=", 1) for l in f if "=" in l)
        h["os"] = osr.get("PRETTY_NAME", "").strip('"')
        ver = osr.get("VERSION_ID", "").strip('"').split(".")[0]
        if ver.isdigit():
            h["el"] = "el" + ver
    except OSError:
        pass
    h["kernel"] = os.uname().release
    try:
        with open("/proc/uptime") as f:
            h["uptime_s"] = int(float(f.read().split()[0]))
    except (OSError, ValueError):
        pass
    return h


def disk_info(paths):
    out = []
    for p in paths:
        if not os.path.exists(p):
            out.append({"path": p, "missing": True})
            continue
        u = shutil.disk_usage(p)
        out.append({"path": p, "free_gb": round(u.free / 1e9, 1),
                    "used_pct": round(100.0 * (u.total - u.free) / u.total, 1) if u.total else None})
    return out


def services_info(units, containers):
    out = []
    for u in units:
        _rc, state = run(["systemctl", "is-active", u], timeout=10)
        out.append({"name": u, "kind": "unit", "state": state.strip() or "unknown"})
    for c in containers:
        rc, state = run(["docker", "inspect", "-f", "{{.State.Status}}", c], timeout=20)
        out.append({"name": c, "kind": "container", "state": state.strip() if rc == 0 else "absent"})
    return out


# ---------------------------------------------------------------- sending

def remembered(state_dir):
    try:
        with open(os.path.join(state_dir, "wanted.json")) as f:
            return [str(x) for x in json.load(f)]
    except (OSError, ValueError):
        return []


def remember(state_dir, wanted):
    try:
        os.makedirs(state_dir, exist_ok=True)
        tmp = os.path.join(state_dir, "wanted.json.tmp")
        with open(tmp, "w") as f:
            json.dump(sorted(wanted), f)
        os.replace(tmp, os.path.join(state_dir, "wanted.json"))
    except OSError:
        pass


def build(server, pkgs, env):
    found = [i for i in (package_info(p) for p in pkgs) if i]
    split = lambda k, d="": [x for x in env.get(k, d).replace(",", " ").split() if x]
    return {
        "server": server,
        "source": "agent:" + socket.gethostname().split(".")[0],
        "ts": int(time.time()),
        "packages": found,
        "missing": sorted(set(pkgs) - {i["package"] for i in found}),
        "host": host_info(),
        "disk": disk_info(split("DISK_PATHS", "/gem_base /gemini")),
        "services": services_info(split("SERVICES"), split("CONTAINERS")),
    }


def post(url, token, body):
    req = urllib.request.Request(
        url.rstrip("/") + "/api/report", data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + token})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode() or "{}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="bootsmith-report", description=__doc__.split("\n")[0])
    ap.add_argument("--server", help="this server's name as the presets give it (default: short hostname)")
    ap.add_argument("--dry-run", action="store_true", help="print the report, send nothing")
    ap.add_argument("--quiet", action="store_true", help="print only errors")
    ap.add_argument("--if-configured", action="store_true",
                    help="do nothing (exit 0) until BOOTSMITH_URL and BOOTSMITH_API_TOKEN are set; "
                         "for the systemd units")
    ap.add_argument("packages", nargs="*", help="packages to report, on top of PACKAGES and what Bootsmith asks for")
    a = ap.parse_args(argv)

    env = load_conf()
    url, token = env.get("BOOTSMITH_URL", ""), env.get("BOOTSMITH_API_TOKEN", "")
    if a.if_configured and not a.dry_run and not (url and token):
        return 0          # not set up yet: do no work and write nothing to the log
    server = a.server or env.get("SERVER") or socket.gethostname().split(".")[0]
    state_dir = env.get("STATE_DIR", STATE_DIR)
    pkgs = sorted(set(a.packages) | set(env.get("PACKAGES", "").replace(",", " ").split())
                  | set(remembered(state_dir)))
    body = build(server, pkgs, env)
    if a.dry_run:
        print(json.dumps(body, indent=2))
        return 0

    if not url or not token:
        print("bootsmith-report: set BOOTSMITH_URL and BOOTSMITH_API_TOKEN in %s" % CONF, file=sys.stderr)
        return 2
    try:
        answer = post(url, token, body)
        wanted = answer.get("wanted")
        if isinstance(wanted, list):
            remember(state_dir, wanted)
            new = sorted(set(wanted) - set(pkgs))
            if new:  # Bootsmith asked for packages we did not send: send them now
                answer = post(url, token, build(server, sorted(set(pkgs) | set(new)), env))
    except urllib.error.HTTPError as e:
        print("bootsmith-report: HTTP %s %s" % (e.code, e.read().decode()[:300]), file=sys.stderr)
        return 1
    except (OSError, ValueError) as e:
        print("bootsmith-report: cannot reach %s: %s" % (url, e), file=sys.stderr)
        return 1
    if not a.quiet:
        print(json.dumps(answer, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
