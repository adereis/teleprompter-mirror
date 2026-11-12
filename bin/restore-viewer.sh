#!/bin/bash
# Bring the tablet's viewer on screen, in fullscreen: wake the tablet, bring
# Chrome forward, switch to the viewer tab (opening one if needed) and enter
# fullscreen. Pass --reload to reload the viewer first.
#
# Backs the "Reload Tablet Viewer" action on the desktop entry. The same
# restore runs on its own whenever the tablet connects and whenever the viewer
# drops out of fullscreen, so this is for when something is stuck.
#
# Does not need the mirror server: it drives the tablet through adb directly.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
# shellcheck source=../lib/config.sh
. "$PROJECT_DIR/lib/config.sh"

if OUTPUT=$(python3 "$PROJECT_DIR/lib/tablet_viewer.py" "$@" 2>&1); then
    echo "$OUTPUT"
    exit 0
fi

# Launched from a desktop action there is nowhere to read stderr, so say it
# on screen too.
echo "$OUTPUT" >&2
zenity --error --title="Teleprompter Mirror" --no-wrap \
    --text="Could not restore the tablet viewer.

$OUTPUT" 2>/dev/null
exit 1
