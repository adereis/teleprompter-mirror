# Teleprompter Mirror

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Mirror a laptop window to a tablet placed near the camera, designed for
eye contact during video calls.

Look at the tablet (right under your webcam) instead of at the meeting window,
and you appear to make eye contact. The laptop captures a window over WebRTC and
streams it to a tablet over a low-latency USB link; the tablet shows it
mirrored, like a teleprompter. Optional extras control a Sony A6300 camera (zoom,
refocus) over WiFi while it feeds clean HDMI video.

> **This is a personal project, shared to be forked.** It solves my specific
> setup and I don't maintain it as a general-purpose tool or take contributions.
> If it's useful, [fork it and make it your own](#forking-and-adapting).

## Quick start

1. Connect the tablet via USB (data cable, not charge-only) with ADB debugging
   enabled, and put it on the same network as the laptop
2. Start the server and the tablet's tunnel:
   ```bash
   ./bin/start-mirror.sh usb
   ```
3. Open the cast page — either from GNOME's app launcher ("Teleprompter Mirror") or:
   ```bash
   ./bin/open-cast.sh
   ```
4. On the tablet, open `http://localhost:8047/view` in Chrome

The server binds to `localhost:8047` — the tablet reaches it via ADB reverse port
forwarding (set up automatically by `start-mirror.sh`). The video itself goes over
the network; see [Tablet connection](#tablet-connection).

## Pages

| Path | Purpose |
|------|---------|
| `/cast` | Share a window and stream it to the tablet (optional crop mode, refocus the shared window) |
| `/view` | Tablet viewer (mirrored, fullscreen, auto-reconnect) |
| `/latency` | Visual latency measurement tool |

## Configuration

Everything has a sensible built-in default, so the tools run out of the box.
To adapt the setup to a different machine — a different browser, port, or camera
WiFi profile — copy the example config and edit it:

```bash
mkdir -p ~/.config/teleprompter-mirror
cp config.example.env ~/.config/teleprompter-mirror/config.env
```

| Setting | Default | Used for |
|---------|---------|----------|
| `TELEPROMPTER_PORT` | `8047` | Signaling server port |
| `TELEPROMPTER_BIND` | `127.0.0.1` | Server bind address (keep on localhost) |
| `TELEPROMPTER_BROWSER` | `google-chrome` | Browser for the cast app window |
| `TELEPROMPTER_FOCUS_MATCH` | *(empty)* | Fallback pattern for "Focus Shared Window" |
| `TELEPROMPTER_CAMERA_CONNECTION` | `Camera-A6300` | NetworkManager profile for the camera AP |
| `TELEPROMPTER_CAMERA_ENDPOINT` | `http://192.168.122.1:8080/sony` | Camera Remote API base URL |

The same file is read by the bash scripts, the Python tools, and the systemd
user service. Values resolve as **environment variable > config file > default**,
so a one-off `TELEPROMPTER_PORT=9000 ./bin/start-mirror.sh` still works. The config
file lives outside the repo (`~/.config`), so machine-specific values never get
committed. Re-run `sudo ./system/install.sh` after changing
`TELEPROMPTER_CAMERA_CONNECTION`, since that value is baked into the installed
NetworkManager dispatcher. The camera is optional: on a machine with no
NetworkManager profile of that name, the installer says so, skips the camera
WiFi tuning, and installs everything else.

## Finding the shared window again

With the mirror app in front of you it's easy to lose the window it's
mirroring behind everything else. **Focus Shared** in the cast page sidebar
raises it again.

Starting a share usually sets the target by itself: the browser brings the
captured tab or window to the front, and the app remembers whatever came
forward. The sidebar always shows what Focus Shared will raise, and *choose
shared window…* overrides it. Three cases are worth knowing:

- **Sharing a Chrome tab** — Focus Shared raises the *window* holding that
  tab. Nothing outside the browser can raise an individual tab, so if you
  switch to another tab in that window afterwards, the window comes up with
  whatever tab you left showing. Dragging the shared tab into another window,
  or out into a new one, is followed: the app recognizes the tab by its title
  wherever it is the visible tab, and remembers its new window from then on.
  The one move it can't follow is dragging the tab away and switching to
  another tab in its new window before using Focus Shared — then it raises
  the window the tab came from, and *choose shared window…* fixes it.
- **Sharing a window** — remembered automatically when the desktop actually
  brings it forward. Wayland doesn't let Chrome raise another application's
  window, so you'll often be asked to pick it from the list instead; that
  choice sticks.
- **Sharing a whole screen** — nothing in particular is being shared, so the
  previous target is kept. Pick the window you keep losing (your call window,
  usually) and Focus Shared still works the way you'd want.

The same thing is available outside the app:

- **From the launcher** — right-click "Teleprompter Mirror" in the dash or app
  grid and choose **Focus Shared Window**.
- **From a keyboard shortcut** — Settings → Keyboard → View and Customize
  Shortcuts → Custom Shortcuts, with the command:
  ```
  /path/to/teleprompter-mirror/bin/focus-shared.sh
  ```

If you always share the same application, set `TELEPROMPTER_FOCUS_MATCH` to a
pattern (for example `Meet|Zoom Meeting`) and it works without picking
anything; it's matched case-insensitively against each window's title and
application name.

This needs the **Teleprompter Focus** GNOME Shell extension, which
`system/install.sh` installs and enables. GNOME can't load a new extension
into a running session, so **log out and back in** once after installing.
Check it with:

```bash
gnome-extensions info teleprompter-focus@teleprompter-mirror.local
```

> Why an extension: Wayland has no `wmctrl`, and GNOME restricts window
> listing to the desktop portals, so nothing outside the shell can raise a
> window. The browser can't help either — a page is never told which window
> the screen-share picker handed over.

## Tablet connection

The tablet needs two things:

- **A USB cable with ADB debugging enabled.** The tablet loads `/view` and
  exchanges the WebRTC connection setup through an ADB reverse tunnel, and the
  cable keeps it charged. Use a **data-capable USB cable** — charge-only cables
  silently fail.
- **The same network as the laptop.** The video itself travels over the
  network (the tablet's WiFi), not the cable. Forcing it over USB tethering was
  measured and made no difference to delay or smoothness.

`bin/start-mirror.sh usb` sets up the tunnel and starts the server.

**Stop the "Allow access to tablet data?" prompt.** Samsung tablets default to
file transfer over USB and ask for permission on every connection, which gets
old fast behind a KVM switch. Nothing here needs file access, so set the
tablet's default USB mode to one without it: Developer options → Default USB
configuration → MIDI, or from the laptop:

```bash
adb shell svc usb setScreenUnlockedFunctions midi
```

The laptop then sees an unused MIDI device, and ADB keeps working. The
setting applies while the tablet's screen is unlocked; plugged in while locked,
it switches over at unlock.

**Approve each computer once.** The first time a computer connects, the
tablet asks "Allow USB debugging?". Tick **Always allow from this computer**
before tapping Allow; without it, the approval lasts only until the next
replug or KVM switch. Two computers sharing the tablet through a KVM switch
each need their own approval, since each has its own key. The prompt appears
only at the moment of connecting and only on an unlocked screen, so if it was
missed, `adb devices` lists the tablet as `unauthorized`: unlock the tablet
and replug it, or switch the KVM away and back. Android also forgets a
computer it has not seen for seven days. If one of them can sit unused that
long, turn on Developer options → **Disable adb authorization timeout**.

### Reconnecting after a replug or KVM switch

Unplugging the tablet, or switching a USB KVM away and back, drops the tunnel.
A stream already running survives, since it no longer needs the server, but
the next connection would fail. Install the system hooks to restore the tunnel
automatically whenever the tablet appears with USB debugging on:

```bash
sudo ./system/install.sh
```

Nothing needs tapping on the tablet. Without the hooks, run
`./bin/start-mirror.sh reconnect`.

### Keeping the viewer on screen

With the system hooks installed, the tablet works without being touched.
Each time it connects (a replug, a KVM switch, a login), the laptop wakes
it, brings Chrome to the front, switches to the viewer (opening it if no tab
has it) and makes it fullscreen. A locked tablet still has to be unlocked by
hand.

The viewer also stays fullscreen. If it drops out, because a tap toggled it
off, the page reloaded or Chrome restarted, it asks the laptop, which puts
it back about five seconds later. Switching the tablet to another app or tab
is left alone: the laptop only steps in for a viewer that is on screen.

When something is stuck, reload the viewer from the laptop. Right-click
"Teleprompter Mirror" in the dash or app grid and choose **Reload Tablet
Viewer**, or run:

```bash
./bin/restore-viewer.sh --reload
```

This goes through Chrome's remote debugging, which USB debugging already
enables, so there is nothing to turn on. The laptop opens that connection
only while it needs it, through a socket that only your user can reach.

<details>
<summary>Manual setup</summary>

1. Connect the tablet via USB with ADB debugging enabled, on the same network
   as the laptop
2. Set up ADB reverse: `adb reverse tcp:8047 tcp:8047`
3. Start the server: `./app/mirror-server.py`
4. On the tablet, open `http://localhost:8047/view`

</details>

## Camera control

> Optional, and **currently in standby on my own setup** (2026-10-06) — the
> camera runs fully manual with plain HDMI passthrough after one too many WiFi
> drops. The code is current and re-arming is two commands; see
> [docs/CAMERA.md](docs/CAMERA.md).

The Sony A6300 camera can be controlled (zoom, refocus) from the command line
while HDMI capture stays active. A dedicated USB WiFi adapter connects to the
camera's WiFi AP, leaving the main WiFi free for internet.

```bash
./camera/camera-control.py zoom in     # zoom in one step
./camera/camera-control.py zoom out 2s # smooth zoom out for 2 seconds
./camera/camera-control.py zoom set    # go to default framing position
./camera/camera-control.py refocus     # nudge zoom to trigger AF-C refocus
./camera/camera-control.py zoom        # show current zoom position
```

See [docs/CAMERA.md](docs/CAMERA.md) for setup instructions, API details, and
troubleshooting.

## How it works

- `cast.html` uses `getDisplayMedia()` to capture a window, then sends it via WebRTC.
  Optional crop mode lets you draw a rectangle to stream only a region.
- `view.html` receives the stream and displays it fullscreen with horizontal mirror
  (teleprompter effect) and screen wake lock
- `mirror-server.py` handles signaling (SDP offer/answer exchange) and rewrites
  Chrome's mDNS ICE candidates to real LAN IPs so ICE can connect
- `tablet_viewer.py` keeps the viewer fullscreen. A page can only enter
  fullscreen from a tap, so the laptop supplies one through Chrome's DevTools
  protocol over adb
- `camera-control.py` controls the camera via Sony's Camera Remote API (JSON-RPC
  over WiFi) — zoom, refocus, and status queries

## Tuning

The cast page is configured for video call mirroring:
- VP8 preferred (Chrome's libvpx encoder is optimized for real-time WebRTC)
- 8 Mbps max bitrate, resolution downscaled to match the tablet's viewport
- 60 fps capture, `contentHint = 'motion'` (smooth faces over sharp text)
- `jitterBufferTarget = 0` on viewer (minimizes receive-side delay on USB)
- Live encoder stats shown on the cast page after connection

## Requirements

- Linux with GNOME/Wayland
- Python 3 (standard library only) — for the mirror server and camera control
- Chrome or Chromium on both laptop and tablet
- `adb` — for the ADB reverse tunnel to the tablet
- USB WiFi adapter (Atheros AR9271 or similar) — for camera control (optional)

## Repository layout

```
app/        WebRTC cast web app + signaling server (mirror-server.py, *.html, assets)
camera/     Sony A6300 control over the Camera Remote API (camera-control.py)
lib/        shared config loaded by both the scripts and the Python tools,
            plus window_focus.py (raising the window being shared) and
            tablet_viewer.py (keeping the tablet's viewer fullscreen)
bin/        user-facing launchers (start-mirror.sh, open-cast.sh, focus-shared.sh,
            restore-viewer.sh)
system/     OS integration installed by system/install.sh:
              udev/            USB device-detection rules
              systemd/         services
              networkmanager/  dispatcher hooks
              gnome-extension/ window activation for "Focus Shared Window"
docs/        supplementary docs (CAMERA.md)
tests/       stdlib unit tests (run with ./run-tests.sh)
```

## Forking and adapting

This project is built around one specific setup — a Samsung Galaxy Tab, a Sony
A6300, an Atheros AR9271 WiFi adapter, Fedora/GNOME — and it's deliberately small. I'm
not growing it into a general-purpose tool or maintaining it for others, so
there's no issue tracker and no contribution process. The intended workflow is:
**fork it, and drive your own version.**

It's designed to make that easy:

- **Machine-specific values live in config, not code** — see
  [Configuration](#configuration). Your fork shouldn't need source edits just to
  change a port, browser, or camera profile.
- **The architecture, hardware quirks, and gotchas are documented in
  [`CLAUDE.md`](CLAUDE.md)** — point an AI coding assistant at it and adapting
  the udev rules, dispatchers, and camera IDs to your own gear goes quickly.
- **Keep your setup out of the source.** If you republish your fork, keep
  usernames, hostnames, SSIDs, and passwords in `~/.config` and out of tracked
  files (the existing `__PLACEHOLDER__` + `install.sh` pattern shows how).

There's a small test suite to lean on while you change things. Python tests use
the standard library; development checks also require Node.js and ShellCheck
(`sudo dnf install nodejs ShellCheck` on Fedora). There are no npm dependencies:

```bash
./run-tests.sh
```

It runs Python unit tests and JavaScript connection tests, byte-compiles the
tools, parses the GNOME extension, and checks shell syntax and ShellCheck
diagnostics. Any failed check
makes the command fail. The JavaScript tests use mocked browser APIs; verifying
actual video capture and USB latency still requires the laptop and tablet.

## License

[MIT](LICENSE) © Ademar Reis

This is a personal project shared in the hope it's useful. It's built around
specific hardware (a Samsung tablet, a Sony A6300, an Atheros AR9271 WiFi adapter), but
the design keeps environment-specific values in configuration rather than code,
so adapting it to your own setup is mostly a matter of editing one config file.
