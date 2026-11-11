#!/bin/bash
# Start the WebRTC window mirror, optionally setting up the tablet's tunnel.
#
# Usage:
#   ./start-mirror.sh              # start server only
#   ./start-mirror.sh usb          # set up the tablet's ADB tunnel + start server
#   ./start-mirror.sh reconnect    # restore the tunnel after a replug (no server restart)
#
# The USB cable only carries the tunnel: the tablet loads /view and exchanges
# the connection offer through it. The video goes over the network, so the
# tablet must be on the same network as this laptop.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
# shellcheck source=../lib/config.sh
. "$PROJECT_DIR/lib/config.sh"
PORT="$TELEPROMPTER_PORT"

setup_tunnel() {
    if ! adb devices 2>/dev/null | grep -q "device$"; then
        echo "No ADB device found. Connect tablet with USB debugging enabled."
        return 1
    fi
    adb reverse "tcp:$PORT" "tcp:$PORT"
    echo "ADB reverse: tablet localhost:$PORT → laptop"
    echo "Video travels over the network: keep the tablet on the same network as this laptop."
}

case "${1:-}" in
    usb)
        setup_tunnel
        echo ""
        echo "Starting mirror server on port $PORT..."
        exec python3 "$PROJECT_DIR/app/mirror-server.py" -p "$PORT"
        ;;
    reconnect)
        setup_tunnel
        echo ""
        echo "Tunnel restored. Reload http://localhost:$PORT/view on the tablet."
        ;;
    *)
        echo "Starting mirror server on port $PORT..."
        exec python3 "$PROJECT_DIR/app/mirror-server.py" -p "$PORT"
        ;;
esac
