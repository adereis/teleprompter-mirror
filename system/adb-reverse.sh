#!/bin/bash
# Establish ADB reverse port forwarding so the tablet reaches the signaling
# server as localhost:PORT on its own side, turn the tablet's screen to full
# brightness for teleprompter readability, and have the mirror server bring
# the viewer on screen in fullscreen.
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
# Polls the tablet may stay unlisted, with its ADB interface on the bus, before
# the server's view counts as stale. adb normally lists a device within a poll.
ABSENT_GRACE_POLLS=3
# Where USB interfaces appear. Overridable only so tests can supply a fixture.
SYSFS_USB="${TELEPROMPTER_SYSFS_USB:-/sys/bus/usb/devices}"

log() { logger -t "$TAG" "$1"; }

adb_server_running() {
    (exec 3<>"/dev/tcp/127.0.0.1/$SERVER_PORT") 2>/dev/null
}

# Wait up to $2 tries, half a second apart, for the server port to be $1
# ("up" or "down").
wait_for_server() {
    local want="$1" tries="$2" now
    while [ "$tries" -gt 0 ]; do
        if adb_server_running; then now=up; else now=down; fi
        [ "$now" = "$want" ] && return 0
        sleep 0.5
        tries=$((tries - 1))
    done
    return 1
}

# Print which appearance of an ADB device is on the bus, whatever the adb
# server believes: the device's sysfs name plus its device number, which the
# kernel assigns afresh on every enumeration. Prints nothing when no device
# exposes an ADB interface (class ff, subclass 42, protocol 01).
adb_device_on_bus() {
    local i
    for i in "$SYSFS_USB"/*:*; do
        [ -r "$i/bInterfaceClass" ] || continue
        if [ "$(cat "$i/bInterfaceClass" "$i/bInterfaceSubClass" \
                "$i/bInterfaceProtocol" 2>/dev/null | tr -d '\n')" = ff4201 ]; then
            printf '%s#%s\n' "${i##*/}" "$(cat "${i%:*}/devnum" 2>/dev/null)"
            return 0
        fi
    done
}

# Discard a server whose view of the tablet is stale, then wait for the
# session's unit (teleprompter-adb-server.service, Restart=always) to start a
# fresh one, which scans the bus anew. No adb client may run in between: with
# port 5037 closed it would daemonize a server right here, in this unit's
# cgroup, which is the failure this script exists to prevent.
retire_server() {
    log "$1 — retiring stale adb server"
    adb kill-server >/dev/null 2>&1 || true
    if ! wait_for_server down 10 || ! wait_for_server up 40; then
        log "adb server did not come back after being retired"
        exit 1
    fi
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
absent_polls=0
seen=""
retired_for=""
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
            # inactive and came back, but it is cheap to undo: a fresh server
            # sees the ACL that is there now.
            if [ "$retired_stale_server" -eq 0 ]; then
                retired_stale_server=1
                retire_server "Tablet attached but not accessible"
                continue
            fi
            ;;
        "")
            # The server can also miss a device altogether. A KVM switch
            # re-enumerates the whole hub in one burst, and the server has
            # been seen to sit through it and never list the tablet again,
            # with the device node's permissions in order. A fresh server
            # lists it at once. Allow a few polls first, since a normal
            # plug-in is listed within one, and count them per appearance:
            # switching again mid-recovery is a new burst the fresh server
            # can miss too, while the same appearance still unlisted after a
            # retirement would not be helped by another.
            now=$(adb_device_on_bus)
            if [ -z "$now" ]; then
                # Nothing to do until it returns, and its return starts this
                # unit again. Failing here instead would only queue retries,
                # and the RestartSec= wait of a queued retry swallows the
                # start request udev sends when the tablet does come back.
                log "No ADB device on the bus — waiting for the tablet's next arrival"
                exit 0
            fi
            if [ "$now" != "$seen" ]; then
                seen=$now
                absent_polls=0
            fi
            absent_polls=$((absent_polls + 1))
            if [ -n "$seen" ] && [ "$seen" != "$retired_for" ] &&
                [ "$absent_polls" -ge "$ABSENT_GRACE_POLLS" ]; then
                retired_for=$seen
                retire_server "An ADB interface is on the bus but adb lists no device"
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

# Bring the viewer up on the tablet: wake it, show Chrome, switch to the
# viewer tab (opening one if needed) and make it fullscreen. The mirror server
# does the work on its own thread. A restore can outlast this unit's start
# timeout, and anything started from here would be killed with the unit.
# Reported rather than assumed, and not fatal, like the brightness.
if curl -fsS -m 5 -X POST -H 'Content-Type: application/json' \
    -d '{"foreground": true}' "http://127.0.0.1:$PORT/viewer/restore" >/dev/null 2>&1; then
    log "Asked the mirror server to bring up the viewer"
else
    log "Could not ask the mirror server to bring up the viewer"
fi
