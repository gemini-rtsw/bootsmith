#!/bin/sh
# Pulls Bootsmith's image before the service starts, only when it is not on
# the host yet. The tag names one exact build, so an image that is already here
# is the right one, and a registry outage never stops a working Bootsmith.
#
# The registry is private and root has no login, so the pull runs as
# PULL_USER (default software), whose `docker login ghcr.io` is used;
# PULL_USER empty = pull as root.
#
# ghcr.io answers from several addresses and DNS rotates between them every
# few seconds; from the summit only some connect at any one time. Before each
# try, wait (2 s checks) until the address DNS hands out answers, so the pull
# starts on a working one instead of hanging for docker's 30 s timeout.
set -u
IMAGE=${IMAGE:?IMAGE is not set}
PULL_USER=${PULL_USER-software}
REGISTRY=${IMAGE%%/*}
REACH_WAIT=${REACH_WAIT:-90}
PULL_TRIES=${PULL_TRIES:-3}
RETRY_SLEEP=${RETRY_SLEEP:-5}

docker image inspect "$IMAGE" >/dev/null 2>&1 && exit 0

registry_answers() {
    command -v curl >/dev/null 2>&1 || return 0   # cannot check: just try
    curl -s -o /dev/null --connect-timeout 2 -m 5 "https://$REGISTRY/v2/"
}

wait_for_registry() {
    start=$(date +%s)
    until registry_answers; do
        if [ $(( $(date +%s) - start )) -ge "$REACH_WAIT" ]; then
            echo "bootsmith: $REGISTRY did not answer for ${REACH_WAIT}s; trying the pull anyway" >&2
            return 0
        fi
        sleep "$RETRY_SLEEP"
    done
}

echo "bootsmith: pulling $IMAGE as ${PULL_USER:-root}"
try=1
while :; do
    wait_for_registry
    if [ -n "$PULL_USER" ]; then
        out=$(runuser -u "$PULL_USER" -- docker pull -q "$IMAGE" 2>&1)
    else
        out=$(docker pull -q "$IMAGE" 2>&1)
    fi && exit 0
    case "$out" in
    *denied*|*unauthorized*|*authentication\ required*)
        echo "$out" >&2
        echo "bootsmith: ERROR: ${PULL_USER:-root}'s GHCR login was refused (expired or revoked?)." \
             "Fix: sudo -iu ${PULL_USER:-root} docker login ghcr.io" >&2
        exit 1 ;;
    esac
    [ "$try" -lt "$PULL_TRIES" ] && {
        echo "bootsmith: pull try $try failed; trying again" >&2
        try=$((try + 1)); sleep "$RETRY_SLEEP"; continue; }
    echo "$out" >&2
    echo "bootsmith: ERROR: could not pull $IMAGE after $PULL_TRIES tries." \
         "Run it by hand: sudo -iu ${PULL_USER:-software} docker pull $IMAGE" >&2
    exit 1
done
