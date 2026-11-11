#!/bin/bash
# Remove system hooks and desktop entry installed by install.sh.
# Run with sudo.
set -euo pipefail

TARGET_USER="${SUDO_USER:?Run with sudo, not as root directly}"
TARGET_HOME="$(eval echo ~"$TARGET_USER")"
# Keep in sync with EXTENSION_UUID in lib/window_focus.py and install.sh.
EXT_UUID="teleprompter-focus@teleprompter-mirror.local"

echo "Removing system hooks and desktop entry..."

rm -f /etc/udev/rules.d/99-teleprompter-tablet.rules
rm -f /etc/udev/rules.d/99-teleprompter-wifi.rules
# Left by versions that switched the tablet into USB tethering.
rm -f /etc/udev/rules.d/99-teleprompter-tether.rules
udevadm control --reload-rules

rm -f /etc/systemd/system/teleprompter-adb-reverse.service
rm -f /etc/systemd/system/teleprompter-tether-prompt.service   # earlier versions
rm -f /etc/systemd/system/teleprompter-wifi-rebind.service
rm -f /usr/local/libexec/teleprompter-wifi-rebind.sh
rm -f /usr/local/libexec/teleprompter-adb-reverse.sh
systemctl daemon-reload

XDG_DIR="/run/user/$(id -u "$TARGET_USER")"
runuser -u "$TARGET_USER" -- env XDG_RUNTIME_DIR="$XDG_DIR" \
    systemctl --user stop teleprompter-camera-keepalive.service 2>/dev/null || true
rm -f "$TARGET_HOME/.config/systemd/user/teleprompter-camera-keepalive.service"
runuser -u "$TARGET_USER" -- env XDG_RUNTIME_DIR="$XDG_DIR" \
    systemctl --user disable --now teleprompter-mirror.service 2>/dev/null || true
rm -f "$TARGET_HOME/.config/systemd/user/teleprompter-mirror.service"
runuser -u "$TARGET_USER" -- env XDG_RUNTIME_DIR="$XDG_DIR" \
    systemctl --user disable --now teleprompter-adb-server.service 2>/dev/null || true
rm -f "$TARGET_HOME/.config/systemd/user/teleprompter-adb-server.service"
runuser -u "$TARGET_USER" -- env XDG_RUNTIME_DIR="$XDG_DIR" \
    systemctl --user daemon-reload 2>/dev/null || true

rm -f /etc/NetworkManager/dispatcher.d/99-teleprompter-camera
rm -f /etc/NetworkManager/dispatcher.d/99-teleprompter          # earlier versions

rm -f "$TARGET_HOME/.local/share/applications/teleprompter-mirror.desktop"
runuser -u "$TARGET_USER" -- update-desktop-database "$TARGET_HOME/.local/share/applications" 2>/dev/null || true

# Clear both gsettings lists rather than using `gnome-extensions disable`,
# which only works for extensions the running shell already knows — a stale
# UUID would otherwise be left behind when uninstalling before a relogin.
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
runuser -u "$TARGET_USER" -- env XDG_RUNTIME_DIR="$XDG_DIR" \
    DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_DIR/bus" \
    python3 "$SCRIPT_DIR/extension-state.py" disable "$EXT_UUID" 2>/dev/null || true
rm -rf "$TARGET_HOME/.local/share/gnome-shell/extensions/$EXT_UUID"

echo "Done. All Teleprompter Mirror system files removed."
