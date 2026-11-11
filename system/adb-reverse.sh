#!/bin/bash
# Establish ADB reverse port forwarding so the tablet reaches the signaling
# server as localhost:PORT on its own side, then turn the tablet's screen to
# full brightness for teleprompter readability.
# Called by teleprompter-adb-reverse.service, which udev starts whenever the
# tablet appears with USB debugging on, in any USB mode.
#
# Usage: adb-reverse.sh
#
# This script must never start an adb server. Every adb client silently
# daemonizes one when it cannot reach port 5037, and a server started here
# lands in the caller's cgroup — systemd then SIGKILLs it as soon as the
# oneshot finishes, taking the reverse binding down with it, because the
# binding lives inside the server. Worse, a server started before login
# caches the tablet as unreadable (logind's uaccess ACL is not there yet) and
# never looks again, which is how a reboot used to cost the tunnel entirely.
#
# So the server belongs to teleprompter-adb-server.service, which is scoped to
# the graphical session. Here we only ever attach to it: no server means the
# user is not logged in yet, which is a failure to retry, not a thing to fix.
set -euo pipefail

TAG="teleprompter-adb"
# Hardcoded because this runs as a system hook, which cannot read the user's
# config.env at runtime. An explicit environment override still wins.
PORT="${TELEPROMPTER_PORT:-8047}"
SERVER_PORT="${ANDROID_ADB_SERVER_PORT:-5037}"
# How long one attempt waits for the tablet before failing, which hands the
# next try to the unit's Restart=.
ATTEMPT_TIMEOUT=45
POLL=3

log() { logger -t "$TAG" "$1"; }

adb_server_running() {
    (exec 3<>"/dev/tcp/127.0.0.1/$SERVER_PORT") 2>/dev/null
}

# The adb state for the first attached device ("device", "no permissions; …",
# "unauthorized", "offline"), or empty when none is attached.
device_state() {
    local out
    out=$(adb devices 2>/dev/null) || return 0
    printf '%s\n' "$out" |
        awk 'NR>1 && NF>=2 { $1=""; sub(/^[ \t]+/, ""); print; exit }'
}

if ! adb_server_running; then
    log "No adb server on port $SERVER_PORT — waiting for the user session"
    exit 1
fi

retired_stale_server=0
deadline=$((SECONDS + ATTEMPT_TIMEOUT))

while :; do
    state=$(device_state)

    case "$state" in
        device)
            break
            ;;
        "no permissions"*)
            # The running server opened the tablet before the ACL existed and
            # cached the refusal. That only happens if the session went
            # inactive and came back, but it is cheap to undo: killing the
            # server makes its unit restart it, and the fresh scan sees the
            # ACL that is there now.
            if [ "$retired_stale_server" -eq 0 ]; then
                log "Tablet attached but not accessible — retiring stale adb server"
                adb kill-server >/dev/null 2>&1 || true
                retired_stale_server=1
                continue
            fi
            ;;
    esac

    if [ "$SECONDS" -ge "$deadline" ]; then
        log "Tablet unusable after ${ATTEMPT_TIMEOUT}s (state: ${state:-absent})"
        exit 1
    fi
    sleep "$POLL"
done

if ! adb reverse "tcp:$PORT" "tcp:$PORT" >/dev/null 2>&1; then
    log "adb reverse tcp:$PORT failed"
    exit 1
fi

# Confirm the binding is actually listed rather than trusting the exit status:
# it lives inside the adb server and is gone the moment that server is.
if ! adb reverse --list 2>/dev/null | grep -q "tcp:$PORT tcp:$PORT"; then
    log "adb reverse tcp:$PORT reported success but is not listed"
    exit 1
fi

log "ADB reverse ready: tablet localhost:$PORT → laptop"

# Full brightness for teleprompter readability. Reported rather than assumed:
# the tunnel above is the job, so a failure here is logged and does not make
# the unit retry, but it must not be logged as success either.
if adb shell settings put system screen_brightness_mode 0 >/dev/null 2>&1 &&
    adb shell settings put system screen_brightness 255 >/dev/null 2>&1; then
    log "Tablet brightness set to max"
else
    log "Could not set tablet brightness"
fi
