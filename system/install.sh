#!/bin/bash
# Install system hooks and desktop entry for Teleprompter Mirror.
# Run with sudo.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"   # the system/ directory (source files)
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"        # repo root (baked into __PROJECT_DIR__)
TARGET_USER="${SUDO_USER:?Run with sudo, not as root directly}"
TARGET_HOME="$(eval echo ~"$TARGET_USER")"
XDG_DIR="/run/user/$(id -u "$TARGET_USER")"
# Keep in sync with EXTENSION_UUID in lib/window_focus.py and uninstall.sh.
EXT_UUID="teleprompter-focus@teleprompter-mirror.local"

echo "Installing for user: $TARGET_USER"

# Run a command as the target user with their session bus reachable — needed
# for anything that talks to GNOME Shell or systemd --user.
as_user() {
    runuser -u "$TARGET_USER" -- env XDG_RUNTIME_DIR="$XDG_DIR" \
        DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_DIR/bus" "$@"
}

# Resolve environment-specific values that must be baked into system files
# (NetworkManager dispatchers can't read the user's config at runtime). The
# runtime tools read ~/.config/teleprompter-mirror/config.env directly, so only
# the values install.sh hard-substitutes need to be looked up here.
CONFIG_FILE="$TARGET_HOME/.config/teleprompter-mirror/config.env"
read_config() {
    local key="$1" default="$2" val=""
    if [ -f "$CONFIG_FILE" ]; then
        val=$(grep -E "^[[:space:]]*(export[[:space:]]+)?$key=" "$CONFIG_FILE" \
              | tail -1 | cut -d= -f2-)
        val="${val#"${val%%[![:space:]]*}"}"
        val="${val%\"}"; val="${val#\"}"
        val="${val%\'}"; val="${val#\'}"
    fi
    echo "${val:-$default}"
}
CAMERA_CONNECTION="$(read_config TELEPROMPTER_CAMERA_CONNECTION Camera-A6300)"
CAMERA_BSSID="$(read_config TELEPROMPTER_CAMERA_BSSID "")"
echo "Camera WiFi connection: $CAMERA_CONNECTION"

# The tablet used to be switched into USB tethering, with hooks to prompt for
# it and to fix routing and the firewall once it was up. The video never used
# that link, so those hooks are gone. Remove any copies an earlier install left
# behind, or the old prompt keeps opening the tethering settings on every plug.
echo "Removing hooks from earlier versions..."
rm -f /etc/udev/rules.d/99-teleprompter-tether.rules
rm -f /etc/systemd/system/teleprompter-tether-prompt.service
rm -f /etc/NetworkManager/dispatcher.d/99-teleprompter

echo "Installing udev rules..."
cp "$SCRIPT_DIR/udev/99-teleprompter-tablet.rules" /etc/udev/rules.d/
cp "$SCRIPT_DIR/udev/99-teleprompter-wifi.rules" /etc/udev/rules.d/
udevadm control --reload-rules

echo "Installing systemd services..."
sed "s/__USER__/$TARGET_USER/g" "$SCRIPT_DIR/systemd/teleprompter-adb-reverse.service" \
    > /etc/systemd/system/teleprompter-adb-reverse.service
cp "$SCRIPT_DIR/systemd/teleprompter-wifi-rebind.service" \
    /etc/systemd/system/teleprompter-wifi-rebind.service
install -Dm755 "$SCRIPT_DIR/wifi-rebind.sh" /usr/local/libexec/teleprompter-wifi-rebind.sh
install -Dm755 "$SCRIPT_DIR/adb-reverse.sh" /usr/local/libexec/teleprompter-adb-reverse.sh
systemctl daemon-reload

echo "Installing NetworkManager dispatcher..."
sed -e "s/__USER__/$TARGET_USER/g" -e "s|__PROJECT_DIR__|$PROJECT_DIR|g" \
    -e "s|__CAMERA_CONNECTION__|$CAMERA_CONNECTION|g" \
    "$SCRIPT_DIR/networkmanager/99-teleprompter-camera" \
    > /etc/NetworkManager/dispatcher.d/99-teleprompter-camera
chmod +x /etc/NetworkManager/dispatcher.d/99-teleprompter-camera

# The camera is optional, and a machine that has never joined its AP has no
# profile to tune. Skip loudly rather than abort: under `set -e` a failed
# modify would stop the install halfway, leaving the system hooks in place but
# no desktop entry, user services or extension. The dispatcher installed above
# stays inert until a connection with this name exists, so nothing is lost.
if nmcli connection show "$CAMERA_CONNECTION" >/dev/null 2>&1; then
    echo "Disabling WiFi power save on camera connection"
    nmcli connection modify "$CAMERA_CONNECTION" 802-11-wireless.powersave 2

    if [ -n "$CAMERA_BSSID" ]; then
        echo "Locking camera WiFi to BSSID: $CAMERA_BSSID"
        nmcli connection modify "$CAMERA_CONNECTION" 802-11-wireless.bssid "$CAMERA_BSSID"
    else
        echo "No TELEPROMPTER_CAMERA_BSSID set — NM background scanning remains enabled"
    fi
else
    echo "No NetworkManager profile named '$CAMERA_CONNECTION' — skipping camera"
    echo "  WiFi tuning. Re-run this installer after creating it."
fi

echo "Installing desktop entry..."
DESKTOP_DIR="$TARGET_HOME/.local/share/applications"
mkdir -p "$DESKTOP_DIR"
sed "s|__PROJECT_DIR__|$PROJECT_DIR|g" "$SCRIPT_DIR/teleprompter-mirror.desktop" \
    > "$DESKTOP_DIR/teleprompter-mirror.desktop"
chown "$TARGET_USER:$TARGET_USER" "$DESKTOP_DIR/teleprompter-mirror.desktop"
runuser -u "$TARGET_USER" -- update-desktop-database "$DESKTOP_DIR" 2>/dev/null || true

echo "Installing systemd user services..."
USER_SERVICE_DIR="$TARGET_HOME/.config/systemd/user"
mkdir -p "$USER_SERVICE_DIR"
sed "s|__PROJECT_DIR__|$PROJECT_DIR|g" "$SCRIPT_DIR/systemd/teleprompter-mirror.service" \
    > "$USER_SERVICE_DIR/teleprompter-mirror.service"
chown "$TARGET_USER:$TARGET_USER" "$USER_SERVICE_DIR/teleprompter-mirror.service"
sed "s|__PROJECT_DIR__|$PROJECT_DIR|g" "$SCRIPT_DIR/systemd/teleprompter-camera-keepalive.service" \
    > "$USER_SERVICE_DIR/teleprompter-camera-keepalive.service"
chown "$TARGET_USER:$TARGET_USER" "$USER_SERVICE_DIR/teleprompter-camera-keepalive.service"
# No placeholders to substitute in this one — it runs a fixed adb command.
cp "$SCRIPT_DIR/systemd/teleprompter-adb-server.service" \
    "$USER_SERVICE_DIR/teleprompter-adb-server.service"
chown "$TARGET_USER:$TARGET_USER" "$USER_SERVICE_DIR/teleprompter-adb-server.service"
as_user systemctl --user daemon-reload
as_user systemctl --user enable teleprompter-mirror.service
as_user systemctl --user enable teleprompter-adb-server.service

echo "Installing GNOME Shell extension..."
# Window listing and activation are only possible from inside gnome-shell:
# org.gnome.Shell.Introspect is restricted to the portals and Wayland has no
# wmctrl. See lib/window_focus.py.
EXT_SRC="$SCRIPT_DIR/gnome-extension/$EXT_UUID"
EXT_DIR="$TARGET_HOME/.local/share/gnome-shell/extensions/$EXT_UUID"
# Created as the user so the parent directories are not left owned by root.
runuser -u "$TARGET_USER" -- mkdir -p "$EXT_DIR"
install -o "$TARGET_USER" -g "$TARGET_USER" -m 644 -t "$EXT_DIR" \
    "$EXT_SRC/extension.js" "$EXT_SRC/metadata.json"

# Always go through the settings helper, even when the shell accepted the
# enable: `gnome-extensions enable` on a shell that does not know the UUID
# fails, and a UUID left in disabled-extensions would override the enable.
as_user gnome-extensions enable "$EXT_UUID" 2>/dev/null || true
as_user python3 "$SCRIPT_DIR/extension-state.py" enable "$EXT_UUID"
echo "  log out and back in to activate it"

echo ""
echo "Installed:"
echo "  udev:    /etc/udev/rules.d/99-teleprompter-tablet.rules"
echo "  udev:    /etc/udev/rules.d/99-teleprompter-wifi.rules"
echo "  systemd: /etc/systemd/system/teleprompter-adb-reverse.service"
echo "  systemd: /etc/systemd/system/teleprompter-wifi-rebind.service"
echo "  script:  /usr/local/libexec/teleprompter-wifi-rebind.sh"
echo "  script:  /usr/local/libexec/teleprompter-adb-reverse.sh"
echo "  NM:      /etc/NetworkManager/dispatcher.d/99-teleprompter-camera"
echo "  desktop: $DESKTOP_DIR/teleprompter-mirror.desktop"
echo "  systemd: $USER_SERVICE_DIR/teleprompter-mirror.service (user)"
echo "  systemd: $USER_SERVICE_DIR/teleprompter-adb-server.service (user)"
echo "  systemd: $USER_SERVICE_DIR/teleprompter-camera-keepalive.service (user, on-demand)"
echo "  shell:   $EXT_DIR (GNOME extension)"
echo ""
echo "The GNOME extension only loads in a fresh session — log out and back in"
echo "before using \"Focus Shared Window\"."
echo ""
echo "To uninstall: sudo $SCRIPT_DIR/uninstall.sh"
