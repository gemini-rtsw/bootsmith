"""deploy/bootsmith-pull-image.sh: the start-up pull waits for a ghcr.io
address that answers, retries, and never pulls an image that is already here.
docker, curl and runuser are fakes on PATH; nothing touches the network."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "bootsmith-pull-image.sh"

FAKES = {
    # Each pull/curl call takes the next line of its queue file (exit code and
    # output); an empty queue means success. Every call is logged.
    "docker": r'''#!/bin/sh
echo "docker $*" >> "$FAKE/log"
case "$1 $2" in
"image inspect") [ -e "$FAKE/have-image" ] && { echo sha256:feed; exit 0; }; exit 1 ;;
esac
if [ "$1" = pull ]; then
    line=$(head -n1 "$FAKE/pull" 2>/dev/null); sed -i 1d "$FAKE/pull" 2>/dev/null
    [ -z "$line" ] && { echo "$3"; exit 0; }
    echo "${line#* }"; exit "${line%% *}"
fi
exit 0
''',
    "curl": r'''#!/bin/sh
echo "curl $*" >> "$FAKE/log"
line=$(head -n1 "$FAKE/curl" 2>/dev/null); sed -i 1d "$FAKE/curl" 2>/dev/null
[ -z "$line" ] && exit 0
exit "$line"
''',
    "runuser": r'''#!/bin/sh
echo "runuser $*" >> "$FAKE/log"
while [ "$1" != "--" ]; do shift; done; shift
exec "$@"
''',
    "sleep": "#!/bin/sh\nexit 0\n",
}


class PullImageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        bin_ = self.dir / "bin"
        bin_.mkdir()
        for name, body in FAKES.items():
            f = bin_ / name
            f.write_text(body)
            f.chmod(0o755)
        self.env = {"PATH": f"{bin_}:/usr/bin:/bin", "FAKE": str(self.dir),
                    "IMAGE": "ghcr.io/gemini-rtsw/bootsmith:0.1.0-gitabc1234",
                    "PULL_USER": "software", "RETRY_SLEEP": "0"}

    def run_script(self, curl=(), pull=(), **env):
        (self.dir / "curl").write_text("".join(f"{c}\n" for c in curl))
        (self.dir / "pull").write_text("".join(f"{p}\n" for p in pull))
        r = subprocess.run(["sh", str(SCRIPT)], env={**self.env, **env}, capture_output=True,
                           text=True, timeout=30)
        log = (self.dir / "log").read_text().splitlines() if (self.dir / "log").exists() else []
        return r, log

    def pulls(self, log):
        return [l for l in log if l.startswith("docker pull")]

    def test_image_already_here_means_no_network_at_all(self):
        (self.dir / "have-image").touch()
        r, log = self.run_script()
        self.assertEqual(r.returncode, 0)
        self.assertEqual(log, ["docker image inspect ghcr.io/gemini-rtsw/bootsmith:0.1.0-gitabc1234"])

    def test_waits_for_an_address_that_answers_then_pulls_as_software(self):
        r, log = self.run_script(curl=[28, 28])          # two blocked addresses, then one answers
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len([l for l in log if l.startswith("curl")]), 3)
        self.assertEqual(len(self.pulls(log)), 1)
        self.assertIn("runuser -u software -- docker pull -q", "\n".join(log))
        self.assertIn("--connect-timeout 2", "\n".join(log))
        self.assertIn("https://ghcr.io/v2/", "\n".join(log))

    def test_a_timed_out_pull_is_tried_again(self):
        r, log = self.run_script(pull=["1 dial tcp 20.29.134.18:443: i/o timeout"] * 2)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.pulls(log)), 3)

    def test_gives_up_after_three_tries_with_the_manual_command(self):
        r, log = self.run_script(pull=["1 dial tcp 20.29.134.18:443: i/o timeout"] * 3)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(len(self.pulls(log)), 3)
        self.assertIn("sudo -iu software docker pull ghcr.io/gemini-rtsw/bootsmith:0.1.0-gitabc1234", r.stderr)

    def test_a_refused_login_is_not_retried(self):
        r, log = self.run_script(pull=["1 Error response from daemon: unauthorized"])
        self.assertEqual(r.returncode, 1)
        self.assertEqual(len(self.pulls(log)), 1)
        self.assertIn("docker login ghcr.io", r.stderr)

    def test_never_answering_still_tries_the_pull(self):
        r, log = self.run_script(curl=[28] * 50, REACH_WAIT="0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("did not answer", r.stderr)
        self.assertEqual(len(self.pulls(log)), 1)

    def test_empty_pull_user_pulls_as_root(self):
        r, log = self.run_script(PULL_USER="")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(any(l.startswith("runuser") for l in log))
        self.assertEqual(len(self.pulls(log)), 1)


if __name__ == "__main__":
    unittest.main()
