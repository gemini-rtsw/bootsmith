#!/bin/sh
# Writes which bootsmith and rpm-repo-mirror builds are installed on this host
# to /var/lib/bootsmith/state/host-packages, for Bootsmith's update notice:
# the app runs in a container and cannot ask the host's rpm itself.
#
# Only reads the rpm database; never installs or changes a package. Run before
# every Bootsmith start and after every dnf transaction (bootsmith-packages.path).
set -u
dir=${STATE:-/var/lib/bootsmith/state}
[ -d "$dir" ] || exit 0
tmp=$dir/.host-packages.$$
trap 'rm -f "$tmp"' EXIT
for p in bootsmith rpm-repo-mirror; do
    # name version-release buildtime installtime; nothing when not installed
    rpm -q --qf '%{NAME} %{VERSION}-%{RELEASE} %{BUILDTIME} %{INSTALLTIME}\n' "$p" 2>/dev/null |
        grep -v ' is not installed' || :   # a package that is not installed is no error
done > "$tmp" || exit 0
chmod 0644 "$tmp" && mv -f "$tmp" "$dir/host-packages"
exit 0
