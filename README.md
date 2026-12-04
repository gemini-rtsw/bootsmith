# Bootsmith

A small local web GUI for editing VME boot parameters on PPCBug and Tornado/VxWorks
boards over a WTI console server.

## Run (container)

This is the deployment path. Profiles are bind-mounted from `./profiles` on the
host, so you can read and edit the JSON configs normally while the container runs.

```sh
scripts/docker-run.sh          # build + start detached on port 8080
scripts/docker-run.sh logs     # follow logs
scripts/docker-run.sh down     # stop
```

Then open http://<host>:8080/.

Set `BOOTSMITH_PORT` to use a different host port:

```sh
BOOTSMITH_PORT=9000 scripts/docker-run.sh
```

The container runs as your uid/gid (the wrapper passes `id -u`/`id -g` through
to compose), so profiles the app writes stay owned by you on the host rather
than by root. Plain `docker compose up -d --build` works too, but set
`BOOTSMITH_UID`/`BOOTSMITH_GID` yourself or you'll get uid 1000.

Bootsmith only makes outbound telnet connections to the WTI console servers, so
default bridge networking is fine. If a WTI is unreachable from the bridge, swap
`ports:` for `network_mode: host` in `docker-compose.yml`.

The image pins Python 3.12: the transport layer falls back to the stdlib
`telnetlib`, which was removed in 3.13.

## Deploy by RPM

CI (`gemini-rtsw-ci`, `.github/workflows/ci.yml`) builds the image and an RPM
on every push to `main`. The RPM installs a systemd unit pinned to the image
from the same commit and a `bootsmith` user. The version lives in
`packaging/bootsmith.spec`.

```sh
sudo dnf install bootsmith
sudo systemctl enable --now bootsmith
```

Set the host port in `/etc/sysconfig/bootsmith` (default 8080). The new image
takes effect on the next `systemctl restart bootsmith`.

### Updates: a notice, never automatic

Nothing installs or upgrades itself. Bootsmith checks the RPM repo
(`BOOTSMITH_UPDATE_REPO`, set by the unit to `http://<host>:8081/rpm-repo/`)
for newer builds of `bootsmith` and `rpm-repo-mirror` for this host's EL. When
there is one, the header link **Versions** becomes **Update available**; the
`/updates` page shows installed vs newest, the commits in between, and the
exact `dnf` lines to install it and to roll back. "Newer" means built later.

The app runs in a container, so the host's installed versions come from
`/var/lib/bootsmith/state/host-packages`, written by
`/usr/libexec/bootsmith/host-packages` (`rpm -q` only) before every start and
after every dnf transaction by `bootsmith-packages.path` (started by the
bootsmith unit; inotify on dnf's history database, no polling).

Releases are `<n>.<build time>.git<hash>` so later builds always sort higher
for dnf; older `-3.git<hash>` builds were ordered by hash, and the page says
`downgrade` when dnf needs that word.

### Presets are a git repo

`/var/lib/bootsmith/profiles` is a clone of
[bootsmith-config](https://github.com/gemini-rtsw/bootsmith-config). The first
install unpacks it; upgrades never touch it. Bootsmith is the pathfinder for
opening config repos like this to sci/ops: the repo, not the package, is the
source of truth.

bootsmith reads that directory on every page load, so preset changes need no
restart. Saving a preset in the UI writes the file there but does not commit
it; `main` of bootsmith-config is protected, so changes go in by pull request.

Commit presets edited in the UI (log in with `ssh -A` so your GitHub key
pushes):

```sh
cd /var/lib/bootsmith/profiles
git status && git diff
git switch -c REL-1234
git add -A && git commit -m "SCS: <what changed> (REL-1234)"
git push -u origin REL-1234          # open the PR from the link git prints
```

Take presets merged on GitHub (also after your own PR merges):

```sh
cd /var/lib/bootsmith/profiles
git switch main
git fetch origin && git merge --ff-only origin/main
```

`git pull` works too but can hang when github.com is unreachable; fetch and
merge separately then. The full procedure (adding a preset, the file format,
testing a preset branch in a TR) is in the
[bootsmith-config README](https://github.com/gemini-rtsw/bootsmith-config#readme)
and on the app's Help page (`/help`).

## Deploy from GHCR

The same CI publishes the image to `ghcr.io/gemini-rtsw/bootsmith`. Tags:
`latest`, `<version>`, and `<version>-git<short>` per commit.

On the target host you only need `docker-compose.deploy.yml`, `scripts/deploy.sh`
and a `profiles/` directory — no source tree, no local build:

```sh
./deploy.sh            # pull latest and (re)start
./deploy.sh logs       # follow logs
./deploy.sh down       # stop and remove
```

Set `BOOTSMITH_PORT` if 8080 is taken (it is on `mkorpmfs-lv1`, where `rpm-repo`
already holds it):

```sh
BOOTSMITH_PORT=8081 ./deploy.sh
```

Pin a specific build instead of tracking `latest`:

```sh
BOOTSMITH_IMAGE=ghcr.io/gemini-rtsw/bootsmith:0.1.0-git1a2b3c4 ./deploy.sh
```

If the GHCR package is private, authenticate once on the target with a PAT that
has `read:packages`: `docker login ghcr.io -u <user>`.

## Deploy to an air-gapped host

For a target with no GitHub / GHCR / Docker Hub / PyPI access, build a bundle on
a connected machine:

```sh
scripts/make-offline-bundle.sh
# -> dist/bootsmith-offline-<commit>.tar.gz  (~48 MB)
```

The tarball carries the fully-built image (`docker save`), the compose file, the
profiles, and a `start.sh`. The target host needs Docker and nothing else — it
never pulls anything, not even the Python base image. Copy it over, then:

```sh
tar xzf bootsmith-offline-<commit>.tar.gz
cd bootsmith-offline
./start.sh
```

Profiles sit in `bootsmith-offline/profiles/` on the target and are bind-mounted
in, same as the source-tree deploy. Full instructions ship inside the bundle.

## Run (from source)

Bootsmith needs Python 3.10 or newer and Flask. No virtualenv required.

```sh
# install Flask once (user-local, no root)
python3 -m pip install --user flask

# run the app from the source tree
PYTHONPATH=src python3 -m bootsmith --port 8080
```

Then open http://127.0.0.1:8080/.

If your default `python3` is older than 3.10, use the explicit version, e.g.:

```sh
python3.11 -m pip install --user flask
PYTHONPATH=src python3.11 -m bootsmith --port 8080
```

## How it works

VME boards typically have a single serial line that is either bound to the running
EPICS IOC or sitting at the boot loader. Bootsmith does **not** power-cycle the board.

1. Open a system (e.g. `GNIRSCC`), then under the console port you want, click a
   preset (e.g. `MKO-PROD-GNIRSCC-new-bootserver`). The preset can be switched
   from the session header later without reconnecting.
2. Bootsmith connects to the WTI port and shows live serial output. If the port
   is already open in another tab or browser, you join that connection: everyone
   sees the same console and can type.
3. You reboot the board however you normally do.
4. Bootsmith watches for the boot banner and spams an abort character during the countdown.
5. On catch: it auto-detects the loader, reads current parameters, lets you edit, writes back, and verifies.
6. On miss: it tells you, and you can reboot again.

## History, RPMs and the diagram

Bootsmith keeps its own record in `bootsmith.db` in the state directory
(`BOOTSMITH_STATE_DIR` / `--state-dir`; `/var/lib/bootsmith/state` for the RPM,
`./state` for compose, `~/.bootsmith/state` from source). Mount it as a volume:
without one, history is kept in memory only and the page says so.

- **Console history.** Each console's output is saved with timestamps, once per
  connection however many tabs share it, and replayed when you reconnect.
  Colored banners mark REBOOT, BOOT SENT, connect/disconnect and parameter
  pushes. `/console/log?host=&port=` reads it (add `&format=txt` to download).
- **Event log.** Every connect, reboot, push (written and read back), preset
  edit (old and new values), connection change and install, with time and who
  (`X-Forwarded-User` if a proxy sets it, else the client address). Per system
  and global: `/log`, `/log?system=ECS`, `/api/events`.
- **Deploy info.** A preset may carry a `deploy` block (left out of the file when
  empty): `package` (RPM name), `server`, `install_path`, `repo` (RPM repo base
  URL), `github` (`owner/repo`), `workflow`, `el` (`el8`/`el9`). Edit it under
  *Edit preset > Deploy*. The repo keeps el8 and el9 builds in one flat folder,
  so only builds for the server's EL count as available; `el` defaults to the
  EL of the installed build.
- **Installed / booted.** Installed = the RPM on the boot server (what the crate
  loads next boot); booted = what it last loaded. Installed is kept per boot
  server (every preset that boots from that server shows it), booted per
  system. Recorded by hand (*Record as installed* in the diagram) or by the
  server itself: `POST /api/report` with `Authorization: Bearer
  $BOOTSMITH_API_TOKEN` and
  `{"server":"mkotcsboot-lv1","packages":[{"package":"scs_mk","nvr":"scs_mk-2.11-8.git7d40b15.el9"}]}`
  (refused unless `BOOTSMITH_API_TOKEN` is set; packages no preset installs
  from that server come back as `ignored`; the answer lists what Bootsmith
  `wanted` from that server). The `bootsmith-agent` RPM does this for you (see
  *Boot-server agent* below). Booted is noted when bootsmith sends Boot (from
  that preset's server), or when the crate boots by itself and all its
  presets point at the same build. Earlier installs are kept as the roll-back
  list.
- **Boot-server agent.** `agent/`, packaged as `bootsmith-agent` (a subpackage
  of this spec; it does not need `bootsmith`). `bootsmith-report` runs right
  after every dnf transaction (`bootsmith-report.path` watches dnf's history
  database with inotify: no polling) and once a day from
  `bootsmith-report.timer` as a check-in. Enable both:
  `systemctl enable --now bootsmith-report.path bootsmith-report.timer`. Read-only on the host, standard-library
  Python. It sends, per package Bootsmith wants from that server: the installed
  build, its install time and files changed since install (`rpm -V`, config
  and doc files left out). It also sends OS/EL, kernel, uptime, free disk
  (`DISK_PATHS`), the state of `SERVICES` (systemd units) and `CONTAINERS`
  (e.g. `nfsv2-tcs`), and wanted packages that are not installed. New presets
  are picked up from Bootsmith's `wanted` answer, so the host's settings rarely
  change. Bootsmith shows problems on the preset and the diagram (changed
  files, disk over 90%, a service down, a missing package, no report for 30
  minutes) and logs each new one as a `server_problem` event. Settings:
  `/etc/sysconfig/bootsmith-report` (root-only; holds the token).
  `bootsmith-report --dry-run` prints the report without sending it.
  On `mkoswgdkr-lv1` the RPM repo's port can carry the reports, so boot
  servers need nothing opened beyond what dnf already uses: enable the
  rpm-repo-mirror `bootsmith-report` rule and set
  `BOOTSMITH_URL=http://mkoswgdkr-lv1:8081/bootsmith`.
- **Diagram.** `/diagram` and `/diagram/<system>` (buttons on every system and at
  the top) draw GitHub Actions -> RPM repo -> boot server -> boot choice ->
  console from the deploy info, reading GitHub's Actions API and the repo's
  `repodata` (gzip or zstd) read-only, cached for a minute. Set
  `BOOTSMITH_GITHUB_TOKEN` for private repos. A failed lookup is a state on the
  diagram, not an error. Install / downgrade commands are shown to copy;
  bootsmith does not run anything on the boot server.
- `GET /api/systems[?fetch=1]` returns every boot choice with its deploy state.

## Profiles

Stored as one JSON file per preset, `<name>.json`. The UI groups presets by
their `system` field (`GNIRSCC`, `SCS`, ...). Files written before that field
existed fall back to the name: `MKO`/`PROD` prefixes are dropped and the next
token is the system (`MKO-PROD-GNIRSCC-new-bootserver` is `GNIRSCC`), so keep
naming presets that way. Within a system, presets that list the same WTI
host:port share a connection. Field reference: the
[bootsmith-config README](https://github.com/gemini-rtsw/bootsmith-config#file-format).

The directory is resolved in
this order:

1. `BOOTSMITH_PROFILES_DIR` (or `--profiles-dir`) — the container sets this to
   `/data/profiles`, which is the bind mount of `./profiles` on the host.
2. `./profiles/` if it exists in the working directory.
3. `~/.bootsmith/profiles/`.
