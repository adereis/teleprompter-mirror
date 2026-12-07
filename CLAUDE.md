# CLAUDE.md

## Project overview

Teleprompter Mirror: mirror a video call window from a laptop/desktop to a tablet
placed near the camera for eye contact during meetings.

Uses WebRTC (`mirror-server.py`, `cast.html`, `view.html`) to capture a
specific window and stream it to a tablet. The tablet displays the stream
mirrored, acting as a teleprompter near the camera lens.

The video travels over the network, tablet WiFi to the laptop's default-route
interface. The USB cable carries only an ADB reverse tunnel, through which the
tablet loads `/view` and exchanges the WebRTC offer and answer, and it keeps
the tablet charged. See *Network paths*.

## Architecture

The repo is grouped by purpose. Component names below are basenames; this map
gives their home directory:

```
app/        mirror-server.py, cast.html, view.html, latency-test.html, icon.svg, manifest.json
camera/     camera-control.py
lib/        config.sh, teleprompter_config.py        (shared config)
            window_focus.py                        (raise the shared window)
            tablet_viewer.py                       (keep the viewer fullscreen)
bin/        start-mirror.sh, open-cast.sh            (user launchers)
            focus-shared.sh, restore-viewer.sh
system/     install.sh, uninstall.sh, *.desktop, wifi-rebind.sh
            adb-reverse.sh                         (tablet tunnel)
            udev/ *.rules · systemd/ *.service
            networkmanager/ 99-teleprompter-camera
            gnome-extension/ teleprompter-focus@…    (window activation)
docs/       CAMERA.md
tests/      loader.py, test_*.py
.githooks/  pre-commit                               (secret-leak guard)
```

Cross-directory wiring to keep in mind when moving things:
- `app/mirror-server.py` and `camera/camera-control.py` add `../lib` to
  `sys.path` before `import teleprompter_config`; `mirror-server.py` imports
  `window_focus` and `tablet_viewer` from there too.
- `bin/*.sh` source `../lib/config.sh`; `system/install.sh` substitutes
  `__PROJECT_DIR__` with the **repo root** (its own parent), so the baked
  paths are `app/mirror-server.py`, `bin/open-cast.sh`, `camera/camera-control.py`,
  `bin/focus-shared.sh`, `bin/restore-viewer.sh`.
- `bin/focus-shared.sh` runs `lib/window_focus.py` directly — no server
  involved, so the desktop action works whether or not a cast is running.
  `bin/restore-viewer.sh` runs `lib/tablet_viewer.py` the same way.
- The GNOME extension UUID (`teleprompter-focus@teleprompter-mirror.local`)
  appears in four places that must stay in sync: the extension directory name,
  `EXTENSION_UUID` in `lib/window_focus.py`, `EXT_UUID` in `system/install.sh`
  and `system/uninstall.sh`, and the path checked by `run-tests.sh`.

### Configuration

Environment-specific values are kept out of the source via a single
`KEY=value` config file at `~/.config/teleprompter-mirror/config.env`
(`config.example.env` is the documented template). Defaults live in two
mirrored places — `lib/config.sh` (bash) and `lib/teleprompter_config.py`
(Python) — and both resolve values as **environment > config file >
built-in default**.

- `lib/config.sh` — sourced by `bin/start-mirror.sh` and `bin/open-cast.sh`.
  Exports `TELEPROMPTER_*` so child processes (the server) inherit them.
- `lib/teleprompter_config.py` — imported by `app/mirror-server.py` and
  `camera/camera-control.py`. Parses the same file (stdlib only).
- `teleprompter-mirror.service` reads the file via `EnvironmentFile=-` so the
  systemd-managed server honors the same config.
- `install.sh` bakes `TELEPROMPTER_CAMERA_CONNECTION` into the NM camera
  dispatcher (`__CAMERA_CONNECTION__` placeholder) because dispatchers run as
  root and can't read the user's config at runtime. It also applies
  `TELEPROMPTER_CAMERA_BSSID` to the NM connection profile (BSSID lock) if
  set — this tells NM the camera is a single AP, disabling background
  scanning that takes the adapter off-channel and causes inactivity kicks.
  Re-run `install.sh` after changing either value. Both profile tweaks (that
  lock and disabling power save) are skipped, with a message, when no profile
  of that name exists. The camera is optional, and under `set -e` a failed
  `nmcli connection modify` used to abort the install halfway, after the
  system hooks but before the desktop entry, user services and extension. The
  dispatcher is still installed and stays inert until such a profile exists,
  so the remedy is to create it and re-run `install.sh`.

When adding a new tunable: add it to `DEFAULTS` in `lib/teleprompter_config.py`,
the defaults block + export list in `lib/config.sh`, and `config.example.env`.
Keep the three in sync.

Numeric values go through `teleprompter_config.get_int()`, which raises on a
malformed value rather than falling back to the default. Silently substituting
would park a camera configured for 54 at 50 forever with nothing saying why.
Callers decide *when* to read it: `camera-control.py` validates the zoom target
in `main()` for lens-moving commands, but the keepalive only disables its
escalation and keeps polling, because losing the poll causes AP inactivity
kicks — a worse failure than not being able to recover.

### WebRTC mirror

- `mirror-server.py` — Python HTTP server (stdlib only, no deps). Binds to
  `127.0.0.1:8047` by default (localhost only — tablet connects via ADB reverse).
  Serves HTML pages, static assets (icon, manifest), and acts as the WebRTC
  signaling relay (SDP offer/answer exchange via POST/GET). Also queues
  restores of the tablet's viewer (`POST /viewer/restore`, see *Keeping the
  viewer fullscreen*). Rewrites Chrome mDNS
  ICE candidates to real LAN IPs in `_fix_mdns()`. Supports `--bind` to override
  the bind address and `--ip` to force a specific IP for mDNS rewrite.
  `LocalAddresses` reads those IPs (`ip -j -4 addr show scope global`) on every
  offer and answer, not once at startup, and logs the list when it changes;
  a `--ip` that no interface holds any more is logged as a warning. Each
  offer and answer also logs the candidates it carried
  (`summarize_candidates()`), which is the only record of which paths were on
  offer for a given connection.
- `cast.html` — Laptop-side. Two-column layout: video preview fills the left
  area, controls/status/stats in a right sidebar. Uses `getDisplayMedia()` +
  `RTCPeerConnection` to capture and send a window. Shows WebRTC stats (encode
  time, FPS, bitrate, RTT, jitter) in the sidebar after connection. Downscales
  to viewer resolution before encoding to reduce VP8 CPU load. Optional crop
  mode: click "Crop" to draw a rectangle and stream only that region via canvas.
  Uses `replaceTrack()` to switch between direct and cropped streams without
  reconnecting. A "Focus Shared" button and a "choose shared window…" picker
  raise the window being mirrored (see *Focusing the shared window*). Crop adds a canvas step to the pipeline; when disabled, the
  stream goes direct (no extra latency). Page title reflects connection state.
  A connection attempt owns its peer and AbortController; stale asynchronous
  results cannot modify a replacement peer. A retry task belongs to the capture
  that started it and is invalidated by Stop. HTTP failures trigger backoff.
- `view.html` — Tablet-side. Receives WebRTC stream and displays it fullscreen with
  horizontal flip (`scaleX(-1)` for teleprompter mirror effect). The video
  carries `disablepictureinpicture`, without which a trip through Chrome's
  picture-in-picture can cancel the flip until the element is replaced (see
  gotchas). Sets
  `jitterBufferTarget=0`, which is a floor rather than a size: the receiver
  still holds ~40 ms of buffer to cover arrival jitter, over WiFi and USB
  alike. Requests
  Screen Wake Lock to keep the tablet on. Auto-reconnects on disconnect.
  A single retry loop owns negotiation and disconnection cleanup, including
  removing resize listeners, and gives each connection a fresh `<video>`
  element (`freshVideo()`). Failed SDP or HTTP operations re-enter that loop.
  While on screen and not fullscreen it asks the laptop to restore
  fullscreen after a 5 s grace, then less often (see *Keeping the viewer
  fullscreen*). A tap still toggles fullscreen; the grace is how long a tap
  out lasts.
- `latency-test.html` — Visual latency measurement. Displays a millisecond clock
  that can be shared to the tablet; photograph both screens to measure delay.
- `open-cast.sh` — Opens `/cast` in Chrome's `--app` mode (standalone window,
  no browser chrome, keeps Chrome Tab capture in getDisplayMedia). Does NOT use
  `--class` — on Wayland, that flag sets the app_id process-wide, so if the cast
  window starts Chrome first (e.g. after reboot), all Chrome windows inherit the
  teleprompter icon. Without `--class`, the cast window groups with Chrome in the
  taskbar, which is the correct behavior for tab capture to work. Shows a zenity
  error dialog if the server isn't running.
- `start-mirror.sh` — Starts the server, optionally setting up the tablet's
  ADB reverse tunnel first: `usb` (tunnel + server), `reconnect` (tunnel only,
  server left running), and no-argument (server only). It runs plain `adb`
  commands, so unlike `adb-reverse.sh` it will start an adb server when none
  is running. That is acceptable from a terminal and never from a hook.
- `teleprompter-mirror.service` — systemd user service template. Installed to
  `~/.config/systemd/user/` by `install.sh`. Auto-starts the mirror server at
  login (`WantedBy=graphical-session.target`), restarts on failure, stops on
  logout (`PartOf`). Uses `__PROJECT_DIR__` placeholder like the desktop entry.
  Sets `PYTHONUNBUFFERED=1`: the server reports through `print()`, and without
  it none of that output, startup banner included, ever reached the journal.

### Network paths

The tablet and the laptop are connected two ways, and each carries something
different:

| Path | Carries | Why |
|---|---|---|
| USB cable, ADB reverse `tcp:8047` | `/view`, `/offer`, `/answer`, the focus routes | the server binds to localhost only |
| LAN: tablet WiFi to the laptop's default-route interface | the WebRTC video (UDP) | the only path either browser offers |

Neither browser offers a network path over USB, so the project no longer uses
USB tethering: it carried nothing. Measured 2026-11-11 with tethering up, the
cast page (no camera or microphone permission) offered only the interface
holding the default route, as mDNS names, and Android Chrome offered only its
WiFi address, never the tethering interface. Forcing the video onto the cable
by turning the tablet's WiFi off changed nothing measurable. The round trip
was a 4 ms median on both, jitter matched, and the receiver held ~40 ms of
buffer on both despite `jitterBufferTarget=0`. The network adds about 2 ms one
way; the delay that remains is receive buffering driven by uneven frame
arrival, which no network path changes.

Consequences worth knowing:

- **The tablet must be on the same network as the laptop.** A guest or office
  network with client isolation blocks the video while the tunnel keeps
  working, so the signature is a viewer that connects but never plays.
- **The video needs no open firewall port.** The tablet offers its real WiFi
  address, so the laptop sends first and the replies are admitted as part of
  that exchange by connection tracking.
- **A running stream survives losing the cable.** Only the next connection
  needs the tunnel.

To see which path a live connection uses, read the viewer's own statistics.
Forward Chrome's debug socket (`adb forward tcp:N
localabstract:chrome_devtools_remote`), then over the DevTools protocol find
the peer with `Runtime.queryObjects(RTCPeerConnection.prototype)`, since the
page keeps it in a closure, and call `getStats()` on it. The transport's
selected candidate pair names both addresses. The server's `[signal] offer:`
and `answer:` lines show what each side offered.

### Focusing the shared window

With the cast app in front of you it is easy to lose the window it is
mirroring. Raising that window again is a three-part problem, and the awkward
part is not the raising:

- **Nothing in the browser can do it.** Chrome's Conditional Focus API
  (`CaptureController.setFocusBehavior()`) is only valid in the instant the
  capture starts and throws afterwards, and `getDisplayMedia()` deliberately
  tells the page nothing identifying about the window the portal handed over.
- **Nothing outside gnome-shell can do it either.**
  `org.gnome.Shell.Introspect.GetWindows` is allowlisted to the desktop
  portals and answers `AccessDenied` to everyone else; `org.gnome.Shell.Eval`
  needs unsafe-mode; `wmctrl`/`xdotool` are X11-only; and Chrome owns no
  session bus name, so `org.freedesktop.Application.Activate` is not an
  option. Hence the extension.
- **Which window is shared is not reported anywhere**, so it is inferred.
  Chrome focuses the captured surface when capture starts (the Conditional
  Focus default, which `cast.html` asks for explicitly via `CaptureController`),
  so the window that takes focus away from the cast window right after
  `getDisplayMedia()` resolves is the captured one. `adoptSharedWindow()`
  polls `/windows` for up to 2s looking for that change and remembers the
  result; the picker is the manual override when it does not happen.

Components:

- `system/gnome-extension/teleprompter-focus@teleprompter-mirror.local/` —
  ~80-line GNOME Shell extension exporting
  `org.gnome.Shell.Extensions.TeleprompterFocus` with `List` (JSON, so the
  Python side stays stdlib-only) and `Activate(id)`. Exported on gnome-shell's
  own connection, so the D-Bus destination is `org.gnome.Shell`. `List`
  returns `global.display.get_tab_list()` order — most recently used first —
  with each window's id, title, `wm_class`, size, and focus state. `Activate`
  calls `Main.activateWindow()`, which also switches workspace and is immune
  to focus-stealing prevention because the compositor itself is raising it.
- `lib/window_focus.py` — selection logic plus the D-Bus calls, which shell out
  to `busctl --json=short` (the only stdlib-friendly way to speak D-Bus).
  `select_window()` is pure and carries the matching rules; everything that
  touches the bus is in `_call()`.
- `app/mirror-server.py` — `GET /windows`, `GET|POST /focus/target`, `POST /focus`.
  Handled *before* the signaling lock is taken: they wait on the shell and
  must not stall an SDP exchange. Failures answer 409 with a JSON `error`,
  because the usual cause ("no window matches") is desktop state, not a server
  fault.
- `bin/focus-shared.sh` — same thing without the server, for the desktop
  entry's `Focus Shared Window` action and for a custom keyboard shortcut.
- `system/extension-state.py` — enables/disables the extension by editing
  gsettings, used by `install.sh` and `uninstall.sh`. Its `plan()` is pure and
  tested.

Lifetimes to preserve when touching this code:

- **The focus bridge must never block casting.** `startCast()` kicks off the
  baseline window lookup but does not await it: `getDisplayMedia()` needs the
  click's transient activation, which expires after five seconds, so an
  awaited call to a wedged shell would cost the user the ability to share at
  all. Every focus request is bounded (`FOCUS_TIMEOUT_MS` in the page,
  `CALL_TIMEOUT` in `window_focus.py`).
- **Adoption owns its capture and the target generation it started with.**
  `adoptSharedWindow()` re-checks `mine()` after every await, so Stop, a
  replacement capture, and a manual pick all invalidate work in flight. This
  is the same discipline the connection code follows, and `browser.test.js`
  has a regression test per case.
- **The target file has several writers** (the threaded server, the CLI), so
  `save_target()` writes a sibling temporary file and `os.replace()`s it in.
  That protects readers but not a read-modify-write, and `focus_shared()`
  does one: it re-pins a moved tab *after* a shell round trip that can take
  seconds. So every writer holds `focus-target.lock` (a blocking `flock`,
  held only around file I/O, never a shell call), and the re-pin goes through
  `replace_target()`, which writes only if the target is still the one it
  read. A share adopted meanwhile wins; `FocusSharedTest` pins this.

What the three capture types mean for the target:

| `displaySurface` | Behavior |
|---|---|
| `browser` (a tab) | Chrome focuses the tab, so the **window hosting it** is adopted, recorded with `surface: "browser"`. That window's title at that instant is the tab's own, and it is followed if the tab is dragged to another window (see below). Raising a specific tab is not possible from outside the browser — if you switch tabs in that window afterwards, Focus Shared brings up the window, not the tab. |
| `window` | Adopted when the compositor actually raises it. On Wayland Chrome cannot raise another application's window, so this often falls through to the picker. |
| `monitor` | Nothing specific is shared, so the existing target is left alone — "the window I keep losing" is still a meaningful thing to raise while sharing a whole screen. No auto-adoption, no prompt. |

Matching rules (`select_window`), strongest first: a remembered **window id**
(plus agreeing class, since ids are per-session) pins one exact window — this
is what makes a choice stick when several browser windows share a class; then
class plus exact title; then class alone. A remembered target always wins over
the `TELEPROMPTER_FOCUS_MATCH` pattern. Titles are only ever a bonus: call
windows rename themselves constantly, and a browser window is named after
whichever tab is active. Among equals, a window that is **not** currently
focused wins — the cast page runs in a Chrome window, so it shares `wm_class`
with a shared Chrome window and would otherwise re-focus itself.

A shared **tab** is the exception, and the reason is that a window id names a
window, not a tab. Drag the tab into another window, or out into a new one,
and the remembered id still points at the window it left. What travels with
the tab is its title, because Chrome titles a window after its active tab
and a moved tab becomes active where it lands. So for a `surface: "browser"`
target the order is title+id, title, id, class. When no window shows the
title, the result is exactly the shared-window order, so following can only
change the outcome when the tab is visibly somewhere else. When it is found
elsewhere, `follow_tab()` re-pins the id there, so the target stays on the
new window after the user switches to another tab in it.

Only adoption marks a target as a tab. A manual pick does not, even during a
tab share, because the picked window may be showing a different tab — its
title would then follow the wrong one. The gap that remains: if the tab is
dragged away and its new window switches to another tab before anything
looks, no title points at it, and Focus Shared raises the window it left.
The picker is the recovery.

The remembered target lives in `~/.config/teleprompter-mirror/focus-target.json`
rather than the page's `localStorage` so the cast button, the desktop action,
and a keyboard shortcut all raise the same window.

### Keeping the viewer fullscreen

The tablet is meant to run untouched, and fullscreen is the part that resists
it. Chrome grants `requestFullscreen()` only in response to a tap, and the
page loses fullscreen on every reload, every Chrome restart, and every tap on
the viewer, which toggles it. So the laptop supplies the tap. Chrome's
DevTools protocol, which USB debugging exposes on the tablet as the abstract
socket `chrome_devtools_remote`, runs `Runtime.evaluate` with
`userGesture: true` as though the user had just tapped.

Three callers ask for a restore:

| Caller | When | Mode |
|---|---|---|
| `view.html` | on screen and not fullscreen for 5 s, then at 10, 20, 40 and every 60 s | plain |
| `system/adb-reverse.sh` | after every verified tunnel: replug, KVM switch, login | `foreground` |
| `bin/restore-viewer.sh`, desktop action *Reload Tablet Viewer* | on demand | `foreground`, plus `--reload` from the action |

The first two POST `/viewer/restore`. The server answers 202 at once and runs
the restore on `BackgroundRestorer`'s thread. Requests that arrive while one
runs merge into a single follow-up with the union of their flags, so a
connect's `foreground` is not lost behind a viewer's plain request. The hook
goes through the server rather than restoring itself: a restore can outlast
the oneshot's `TimeoutStartSec=90`, and anything the hook started would die
with the unit's cgroup. The CLI calls `tablet_viewer.restore()` directly, so
it works even with a wedged server, and `restore.lock` (a blocking, bounded
`flock`) serializes it against the server's restores.

`restore()` runs these steps:

1. Probe the adb server's port and refuse if it is closed. This is the same
   never-start-a-server rule as `adb-reverse.sh`.
2. With `foreground`, wake the screen with `KEYCODE_WAKEUP` (never `POWER`,
   which toggles) and start Chrome's launcher activity, which resumes its
   task.
3. Forward `chrome_devtools_remote` to
   `$XDG_RUNTIME_DIR/teleprompter-mirror/devtools.sock` for the duration,
   never to a TCP port. Anything on the laptop can connect to a forwarded TCP
   port and drive the tablet's Chrome, including other pages open there.
4. Find the viewer tab (`select_viewer_target()`, pure). With `foreground`,
   switch to it (`/json/activate`), or open one (`PUT /json/new`) if there is
   none.
5. Read `{fullscreen, visible}` from the page. A page that misses
   `CDP_TIMEOUT` is reloaded, because a reload needs nothing from it. Without
   `foreground`, a viewer that has gone off screen is left alone: the user
   switched away after it asked. With `foreground`, wait up to
   `VISIBLE_TIMEOUT` for it to come on screen, and fail if it does not, as
   on a locked tablet.
6. Call `requestFullscreen()` with the gesture.

Every outcome is a `[viewer]` line in the server's journal
(`journalctl --user -u teleprompter-mirror`).

Two observed behaviors shape the code:

- **adb leaves the socket file behind** when a `localfilesystem:` forward is
  removed, and a killed run leaves the forward itself. So
  `devtools_forward()` clears both before forwarding as well as after.
- **Chrome's debug HTTP server ignores `Connection: close`**, so reading a
  reply to EOF hangs. `_UnixHTTPConnection` reuses `http.client`, which
  frames replies by `Content-Length`.

The WebSocket client is hand-written, since the project is stdlib only.
`parse_frame()` consumes nothing from a partial frame, so a call that times
out mid-frame leaves the stream usable for the reload that follows.

### KVM switch automation

When the tablet and camera WiFi adapter are on a USB KVM switch,
disconnects/reconnects reset everything. System hooks automate recovery:

The tablet hooks below are live. **The camera ones are installed but inert**
while the WiFi link is in standby (see *Camera control* below) — they are
`99-teleprompter-camera`, `teleprompter-camera-keepalive.service`,
`99-teleprompter-wifi.rules`, `teleprompter-wifi-rebind.service` and
`wifi-rebind.sh`. Each is gated on something that cannot currently happen: the
dispatcher exits immediately unless `CONNECTION_ID` is the camera profile,
whose autoconnect is off; the keepalive is `static`, so only that dispatcher
can start it; and the udev rule matches a dongle that is unplugged. Replugging
the dongle brings back `wlan0` and nothing else.

- `99-teleprompter-tablet.rules` — udev rule. Starts
  `teleprompter-adb-reverse.service` whenever a Samsung device appears with an
  ADB interface (class `ff`, subclass `42`, protocol `01`), in any USB mode, so
  a replug, KVM switch or resume restores the tunnel with no tablet
  interaction. It matches the interface rather than the product ID because the
  ID changes with the USB mode (`04e8:6860` file transfer, `04e8:6864`
  tethering, `04e8:686c` MIDI). The tethering-era rules were each keyed to one
  ID, so a tablet that came up in another mode silently got no tunnel.
- `99-teleprompter-camera` — NetworkManager dispatcher. Acts on `up` (runs
  `camera-control.py reconnect`, which waits for the camera to answer then
  applies the same NotReady gate as `start`), `down`
  (logs disconnection), and `dhcp4-change` (logs WiFi station metrics from
  `iw` for retrospective analysis). On `dhcp4-change` it then runs
  `camera-control.py start`. Both `reconnect` and `start` are self-gating: they
  check camera status via
  `getEvent` and only call `startRecMode` (+ zoom restore) if the camera is in
  NotReady (brief WiFi blips may not reset Smart Remote). `reconnect` used to
  restore zoom unconditionally, which corrupted a good zoom on every brief RF
  flap — worse, a reconnect rides in on a still-weak link, and the timed zoom
  restore over that link stranded the lens at 100/100 (see the timed-zoom gotcha
  below). Gating both paths on actual camera state fixes this. This replaced an
  earlier heuristic that grepped the kernel log for a `disassociated` line —
  that missed power-loss drops, which log `authentication timed out` instead of
  a disassociation and so left the camera stuck in NotReady. Verifying actual
  camera state catches every drop type; the cost is one cheap read-only
  `getEvent` per DHCP renewal (~every 27 min). Also manages the keepalive service lifecycle:
  starts `teleprompter-camera-keepalive.service` on `up`, stops it on `down`.
  Uses `CONNECTION_ID` env var to identify the connection.
- `teleprompter-camera-keepalive.service` — systemd user service. Runs
  `camera-control.py keepalive`, which polls `getEvent` every 10s to prevent
  the camera AP from kicking the client for WiFi inactivity. Not auto-started
  at login; the NM dispatcher starts/stops it when camera WiFi connects/
  disconnects. The poll itself is read-only, which is what makes a 10s
  interval safe. It is also the **recovery backstop**: a dispatcher recovery
  can fail and exit, and nothing else then looks at the camera until the next
  DHCP renewal ~27 min later, so after `KEEPALIVE_NOTREADY_THRESHOLD`
  consecutive `NotReady` polls (~30s — long enough for a dispatcher recovery
  to claim the lock) it runs `recover()` itself. It takes `lens_lock()` for
  that escalation only, never for the service's lifetime, and declining
  (`LensBusy`) is a normal outcome meaning someone else is already on it.
  `KEEPALIVE_RECOVERY_COOLDOWN` keeps it from hammering a camera whose AP has
  wedged and needs a physical power cycle.
- `teleprompter-adb-reverse.service` — systemd one-shot service triggered by the
  tablet udev rule. Runs `system/adb-reverse.sh`, which attaches to the
  running adb server and re-establishes `adb reverse tcp:8047 tcp:8047`. It
  retries (`Restart=on-failure`, ~20 min) because the udev trigger fires at
  coldplug, minutes before anyone logs in, and the tablet is unreadable until
  then. It exits successfully, without retrying, when no ADB device is on the
  bus at all: the tablet's next arrival starts it again, and a queued retry's
  `RestartSec=` wait would swallow that start request, which once delayed a
  KVM reconnect by 20 seconds. `TimeoutStartSec=90` is load-bearing:
  `Type=oneshot` disables the start timeout by default, which once left the old
  `adb wait-for-device` blocking for an hour and made `Restart=` unreachable.
- `teleprompter-adb-server.service` — systemd **user** service owning the adb
  server (`adb server nodaemon`, bound to `127.0.0.1:5037`). Scoped to
  `graphical-session.target` so the server exists exactly when the tablet is
  readable — see the uaccess gotcha below for why that equivalence is the
  whole fix rather than a tidiness choice.
- `system/adb-reverse.sh` — the one implementation of "establish the tunnel",
  run by the udev-triggered unit. It **must never start an adb
  server**: every adb client silently daemonizes one when port 5037 is
  unreachable, and such a server is born in the caller's cgroup, where systemd
  kills it the moment the oneshot finishes — taking the reverse binding with
  it, since the binding lives inside the server. So it probes for a server
  first and exits nonzero when there is none. When the server's view is stale
  (a cached `no permissions`, or no device listed for a few polls while an ADB
  interface is plainly on the bus, the KVM case below), it retires the server
  and waits for the session's unit to restart it before running any other adb
  command. It retires at most once per appearance of the tablet, told apart by
  the kernel's device number, since switching again mid-recovery is a new burst
  the fresh server can miss too. The original `no permissions` recovery ran
  `adb devices` straight after `adb kill-server`, which would have started a
  server inside the unit. Once the tunnel is verified it sets the tablet's
  brightness to max, logging a failure without failing the unit, since the
  tunnel is the job. It then asks the mirror server to bring the viewer up
  (`POST /viewer/restore` with `foreground`), reported the same way.
- `99-teleprompter-wifi.rules` — udev rule. Detects the Atheros AR9271 USB WiFi
  adapter (`0cf3:9271`) and triggers `teleprompter-wifi-rebind.service`. After
  KVM switches or port changes, the `ath9k_htc` driver can fail to claim the
  USB interface despite successful enumeration (no `wlan0` created). The service
  waits for normal probe, then forces a USB re-probe if needed. (Replaced the
  original MT7601U `148f:7601`, whose receiver failed 2026-09.)
- `teleprompter-wifi-rebind.service` — systemd one-shot service triggered by
  the WiFi adapter udev rule. Runs `wifi-rebind.sh` as root (needs sysfs
  write access to toggle USB device authorization).
- `wifi-rebind.sh` — Recovery script for the AR9271. Waits 5 seconds for
  the driver to probe normally, then checks for `wlan0`. If missing, finds the
  device in sysfs and toggles its `authorized` attribute to force re-enumeration
  and driver re-probe. Retries up to 3 times. Logs to `teleprompter-wifi`
  syslog tag. If the device dropped from sysfs entirely (EPROTO), logs a
  warning — physical replug is needed.
- `install.sh` — Installs system hooks, desktop entry, user service, and the
  GNOME Shell extension (run with sudo). Substitutes `__USER__` and
  `__PROJECT_DIR__` placeholders with runtime values so the source files
  contain no hardcoded paths or usernames. The extension is copied into the
  user's `~/.local/share/gnome-shell/extensions/` and enabled via
  `gnome-extensions enable` plus `system/extension-state.py` (see the gotcha
  below). It also deletes the tethering hooks earlier versions installed (the
  tether udev rule, `teleprompter-tether-prompt.service` and the
  `99-teleprompter` dispatcher), which would otherwise keep firing.
- `uninstall.sh` — Removes all files installed by `install.sh` (including the
  user service — disables and stops it first), plus those earlier tethering
  hooks.
- `teleprompter-mirror.desktop` — Desktop entry template. Installed to
  `~/.local/share/applications/` by `install.sh`.

### Camera control

**In standby since 2026-10-06.** The camera runs fully manual with plain HDMI
passthrough; the WiFi control is switched off at
`Camera-A6300`'s `connection.autoconnect`, which is what every other piece
keys off (the dispatcher checks `CONNECTION_ID`, the keepalive unit is
`static`). Nothing was uninstalled and everything below is current code — see
*Manual passthrough mode* and *Re-arming WiFi control* in `docs/CAMERA.md`.
Check whether the link is actually in use before debugging a camera symptom
against it.

- `camera-control.py` — Controls the Sony A6300 camera via Sony's Camera Remote
  API (JSON-RPC over WiFi). Requires the camera to be in Movie mode with Smart
  Remote Embedded running. A dedicated USB WiFi adapter (Atheros AR9271, `wlan0`)
  connects to the camera's WiFi AP (`DIRECT-xxxx:ILCE-6300`) via the `Camera-A6300` NM
  profile, leaving the main WiFi free for internet. HDMI capture continues working
  simultaneously. Supports zoom in/out (power zoom lens only), refocus nudge
  (zoom in+out to trigger AF-C), and status queries. No external deps (stdlib only).
  The camera's WiFi AP uses `192.168.122.0/24` — libvirt's default network was
  moved to `192.168.124.0/24` to avoid a subnet collision.
  Commands that can actuate the lens or restart Smart Remote (`zoom` with a
  direction, `refocus`, `reconnect`, `start`) take an exclusive `flock` on
  `~/.config/teleprompter-mirror/camera.lock` for their whole run; read-only
  commands (`status`, bare `zoom`, `discover`, `apis`) never take it and stay
  answerable during a recovery. `actuates_lens()` is pure and decides which is
  which; `lens_lock()` does the locking. `keepalive` is deliberately on the
  read-only side despite being able to recover — it runs for hours, so it
  takes the lock around its escalation only. See the concurrent-recovery
  gotcha below for why any of this exists.

  Recovery (`recover()`, shared by `start` and `reconnect`) runs in verified
  passes: restart rec mode, park the lens, then **re-read the camera before
  releasing the lock**. A pass that ends `NotReady` again means the camera
  reset mid-recovery, so the work repeats rather than being reported as done.
  Zoom restore drives to `TELEPROMPTER_CAMERA_ZOOM_TARGET` in a closed loop
  (`zoom_to()`), measuring the motor's speed from each move rather than
  trusting a constant.

### Tests

- `tests/` holds stdlib `unittest` tests (no pytest dependency). `run-tests.sh`
  runs them plus `py_compile`, `bash -n`, and required `shellcheck`. Each failed
  check propagates a nonzero exit status; temporary fixtures use `~/tmp`.
  There's no CI — run it locally.
- `tests/browser.test.js` runs the inline page scripts in Node.js VM contexts
  with controlled peers, fetches, and timers. It covers reconnects, cancellation,
  and stale asynchronous work, without npm packages or live media hardware.
- `app/mirror-server.py` and `camera/camera-control.py` have hyphens, so they
  can't be imported normally. `tests/loader.py` loads them by path via
  `importlib` and puts `lib/` on `sys.path` so `import teleprompter_config`
  resolves.
- Network/hardware code is kept at arm's length from logic so the pure parts are
  testable: `_fix_mdns` (SDP rewriting), `parse_device_descriptor` (camera
  SSDP XML), and `select_window` (window matching) take values and return
  values, with no I/O.
- `tests/test_tablet_viewer.py` runs the DevTools client against a fake of
  Chrome's debug socket on a real Unix socket: the HTTP endpoints plus a
  WebSocket page session that sends events, pings, fragmented replies, or no
  reply at all. The hand-written WebSocket code and `restore()` are tested
  together, with only adb faked.
- `run-tests.sh` also parses the GNOME extension with `node --check` (Node 22
  detects the ES module syntax). Without it a typo there only surfaces as
  "extension failed to load" at the next login. The check is guarded by a
  `-f` test because `test_run_tests.py` runs the script against a fixture tree
  containing only `run-tests.sh`.
- The extension's own behavior cannot be tested offline — it only runs inside
  gnome-shell. The Python side of the bridge can be: point
  `window_focus.BUS_NAME` at a stub service that exports the same interface.

## Key gotchas

- **After a reboot the tablet can be plugged in and on the network and still
  be unreachable, because the ADB reverse
  tunnel is the one piece that depends on someone being logged in.** The
  tablet's USB node is granted by logind's `uaccess` ACL, which exists only
  while that user holds an **active seat session** — it is not a permanent
  grant to the user. The udev rule fires at coldplug, so on 2026-10-09 the
  service ran against a session that would not start for another nine
  minutes. Three things then conspired to make that race permanent:
  - **adb caches the refusal for the life of its server.** A server that
    once saw `EACCES` reports `no permissions` forever, so the ACL arriving
    later changes nothing. Waiting cannot fix this; only discarding the
    server can. `adb devices` showing `no permissions` while
    `getfacl /dev/bus/usb/BBB/DDD` *does* list the user is the exact
    signature.
  - **`Type=oneshot` disables the start timeout by default**, so the old
    `ExecStartPre=adb wait-for-device` blocked for 59 minutes rather than
    failing. A unit that cannot fail cannot retry.
  - **The tethering dispatcher of the time logged success unconditionally**
    (`adb reverse …
    2>/dev/null` followed by an unguarded `logger`), so the journal asserted
    the tunnel was up the whole time it was absent.

  Diagnosing a repeat: `adb reverse --list` is the ground truth, and
  `adb shell curl -s -o /dev/null -w '%{http_code}' http://localhost:8047/view`
  proves it end to end from the tablet's side. Log lines from that
  dispatcher, which no longer exists, are not evidence either way.
- **Nothing in the tunnel path may start an adb server implicitly.** Any adb
  client daemonizes one when port 5037 is unreachable, and it inherits the
  caller's cgroup — so a server started by the oneshot is SIGKILLed when the
  unit finishes, and one started by a root-run hook (as the old tethering
  dispatcher could) is born before login, caching the tablet as unreadable
  *and* squatting on 5037 so the real server cannot bind afterwards.
  `KillMode=process` does not rescue the first case: `man systemd.kill`
  applies the cleanup `SIGKILL` to `process` as well as `control-group`,
  sparing only the initial `SIGTERM`. The server therefore belongs to
  `teleprompter-adb-server.service`, scoped to `graphical-session.target` so
  that it exists precisely when the ACL does — which makes the stale-cache
  state above unreachable rather than merely recoverable.
- **After a KVM switch the adb server can miss the tablet for good.** The
  switch re-enumerates the whole hub in one burst, the server's log fills with
  `Netlink: DEVTYPE not found` warnings, and the tablet is never listed again,
  although the device node's ACL is correct and a fresh server lists it within
  a second. A direct replug is a single event and has not triggered it. The
  signature is `lsusb` showing the tablet, `adb devices` listing nothing, and
  `getfacl` on its node listing the user. `adb-reverse.sh` treats that as a
  stale server and retires it. Seen with android-tools 37.0.0 on 2026-11-11;
  the cause inside adb is not established.
- Chrome obfuscates local IPs in WebRTC candidates with mDNS UUIDs. The server
  rewrites these to real IPs via regex in `_fix_mdns()`. Without this, the tablet
  can't connect on LAN. The server cannot tell which interface a name stands
  for, so each mDNS candidate is duplicated for every local IP and ICE finds
  whichever one works.
  The cast page has no camera or microphone permission, so Chrome offers only
  the interface that holds the default route, as mDNS names. The address that
  matters is therefore whichever one that interface has *now*. The list used to
  be read once at server start, and the server lives for the whole login, so an
  address gained later (docking onto Ethernet, moving to another network) was
  never offered. It is now read per signaling message. To check a connection
  after the fact, `journalctl --user -u teleprompter-mirror` shows the
  `[signal] Local addresses` in effect and what each `offer:` and `answer:`
  carried.
- Android Chrome blocks `video.play()` without prior user gesture. The `muted`
  attribute on the video element bypasses this for video-only streams.
- **The tablet can lose the mirror with no change to the page, because
  Chrome's picture-in-picture overrides it.** When Chrome on Android
  auto-enters picture-in-picture for a fullscreen video (Home or an app switch
  while `/view` is fullscreen and playing), it marks the video *persistent*,
  and its built-in stylesheet gives `:-internal-video-persistent` a
  `transform: none !important`. A browser `!important` outranks every page
  declaration, `!important` included. The browser clears the mark on exit only
  if the video is still its tracked fullscreen player at that moment
  (`MediaWebContentsObserver::RequestPersistentVideo` returns early
  otherwise), so the mark can outlive picture-in-picture, and the reset with
  it. Seen on Chrome 156 on 2026-11-12: the video read normally, and the
  jitter badge was gone too, because the same stylesheet hides everything in
  the fullscreen element that is not an ancestor of the video. What sent the
  tablet into picture-in-picture that time was not captured.
  `disablepictureinpicture` on the `<video>` withdraws the permission Chrome
  checks before auto-entering (`canDoPictureInPicture` in
  `FullscreenVideoPictureInPictureController`), so the mark is never set. The
  signature is `getComputedStyle(video).transform` reading `none`, with
  `CSS.getMatchedStylesForNode` over the DevTools protocol (see *Network
  paths* for the forwarding) listing the `:-internal-video-persistent` rule.
  The mark lives on the element, so a reload clears it, and so does the
  viewer's own swap to a new `<video>` at the start of every connection. A
  mark set by some path the attribute does not cover therefore lasts one
  connection at most. The swap is slightly less thorough than a reload: Blink
  runs the removal cleanup after detaching the element, so it clears the
  element and the fullscreen root but leaves a stale flag on ancestors in
  between, such as `<body>`. Chrome's current stylesheet never reads that
  flag.
- **USB tethering was removed because it carried no video** (see *Network
  paths*). The docs used to claim the firewall forced the video onto USB; it
  never did. If tethering is ever brought back, git history holds the hooks and
  their hard-won details: NetworkManager making the tethered link the default
  route, interface naming (`usb0`/`enp*`/`enx*`), Samsung reverting
  `svc usb setFunctions rndis,adb` to MTP, and dock Ethernet sharing the
  `Wired connection N` name. One thing history doesn't have: setting the
  tablet's *Default USB configuration* to tethering (Developer options, or
  `adb shell svc usb setScreenUnlockedFunctions rndis`) makes it come up
  tethered on every plug with no prompt, which Samsung does honor.
- **The tablet's default USB mode is MIDI, to avoid Samsung's data prompt.**
  Samsung falls back to file transfer (MTP) and then asks "Allow access to
  tablet data?" on every connection, which interrupts every KVM switch. Android
  cannot make plain charging the default: clearing the default
  (`svc usb setScreenUnlockedFunctions` with no argument) is that fallback.
  MIDI is the lightest mode without file access, with no network link and an
  inert MIDI device on the laptop, and ADB works in it as in any mode. It is
  tablet state, not repo state, so a factory reset loses it; README tells
  users to set it.
- **`unauthorized` in `adb devices` is the tablet waiting for a person, not a
  fault on the laptop.** The cable, the USB ACL and the adb server are all
  working; the tablet has seen this computer's key and not approved it. Each
  computer behind the KVM switch has its own key and needs its own "Always
  allow". Without that tick, an approval ends at the next re-enumeration.
  Android shows the prompt once per connection, so one raised on a locked or
  unattended screen is gone, and only a replug or KVM switch with the tablet
  unlocked brings it back. `adb-reverse.sh` cannot help here; it retries until
  its window runs out. On 2026-12-07 a missed prompt made it look as if only
  tethering mode would raise one, but a later attempt in MIDI mode raised and
  accepted it normally, so the USB mode is not a factor. Approvals also lapse
  after seven days without a connection, unless the tablet's *Disable adb
  authorization timeout* is on (`adb_allowed_connection_time` 0).
- A newly installed GNOME Shell extension is invisible to the running shell:
  `gnome-extensions enable` answers "Extension does not exist", and
  `org.gnome.Shell.Extensions.ReloadExtension` now returns
  `NotSupported: ReloadExtension is deprecated and does not work`. On Wayland
  the shell cannot be restarted in place either, so **a logout/login is
  required** after installing or changing `teleprompter-focus@…`. That is why
  `install.sh` also runs `system/extension-state.py`, which writes the
  gsettings keys directly. Note it must clear `disabled-extensions` as well:
  GNOME's schema says that key "takes precedence over the enabled-extensions
  setting", so for an extension the user once switched off, adding it to the
  enabled list alone reports success and changes nothing. While the extension is
  absent, `busctl` reports `Object does not exist at path …`; `window_focus.py`
  translates that (and the related unknown-interface/method errors) into an
  actionable "install it and log out" message rather than a raw D-Bus error.
- GStreamer's `pipewiresrc` cannot consume GNOME Shell's screencast portal
  streams on GNOME 49 / PipeWire 1.4.x. GNOME creates the screencast node
  with `object.register=false`, making it invisible to pipewiresrc's
  registry-based discovery. This blocks any native PipeWire capture approach;
  a prototype attempting it was removed (see git history). The working solution
  is `app/cast.html`'s crop mode, which uses Chrome's `getDisplayMedia()` +
  canvas crop instead.
- The tablet is a Samsung Galaxy Tab A7 (SM-T500), Wi-Fi only, Android 12.
- **The camera gotchas that follow describe a link that is currently in
  standby** (see *Camera control* above). They are kept because they are
  accurate and hard-won, not because they are live. Before debugging a camera
  symptom against any of them, check that the link is actually in use:
  `nmcli -f connection.autoconnect connection show Camera-A6300` and whether
  the AR9271 dongle is even plugged in (`lsusb -d 0cf3:9271`, `ip link show
  wlan0`). With autoconnect off or the dongle out, none of the hooks below can
  fire and the symptom is coming from somewhere else.
- The Sony A6300's WiFi AP hardcodes `192.168.122.0/24`, which collides with
  libvirt's default `virbr0` bridge. The libvirt default network was moved to
  `192.168.124.0/24` to fix this.
- The A6300's Camera Remote API only exposes focus control methods when the
  full Smart Remote Control app is installed (not Smart Remote Embedded). Sony
  discontinued PlayMemories Camera Apps, so the upgrade is no longer available.
  Workaround: use AF-C mode and trigger refocus via a small zoom nudge.
- The A6300's WiFi AP was initially observed crashing under frequent HTTP
  requests (keepalive at 60s caused 0.55 disassociations/hr). However, later
  testing showed that **read-only `getEvent` polling is safe** — 6 req/min
  for 17+ hours (6,000+ requests) caused zero AP instability. The crashes
  were likely caused by write operations (`startRecMode`, `actZoom`) combined
  with other stressors (USB autosuspend, NM background scanning) that have
  since been fixed. A 10-second `getEvent` keepalive now runs permanently
  via `teleprompter-camera-keepalive.service` to prevent inactivity kicks.
- The A6300's WiFi AP also disassociates idle clients (802.11 Reason 4:
  DISASSOC_DUE_TO_INACTIVITY). This is more frequent after laptop reboots —
  observed as clusters of exactly 10-minute-interval kicks that taper off over
  1–2 hours, then the connection stabilizes for days. Hypothesis: NM does
  aggressive background scanning on a fresh boot, taking wlan0 off-channel
  and making the adapter miss the AP's keepalive probes. As NM reduces scan
  frequency, the disconnects stop. BSSID locking (`TELEPROMPTER_CAMERA_BSSID`)
  disables NM background scanning on the camera adapter, which significantly
  reduces Reason 4 events. Not yet fully confirmed — needs testing with
  `iw event` capture across a reboot cycle. The `dhcp4-change` dispatcher
  handler catches these silent re-associations and runs `camera-control.py
  start`, which checks camera status via `getEvent` and only calls
  `startRecMode` if the camera actually reset to NotReady.
- Not every camera drop is an RF/inactivity event. A **power interruption to
  the camera** (the A6300 runs on a DC "fake battery"; a loose barrel/dummy
  connector or a brownout when a shared-circuit device like a sit/stand desk
  motor kicks in) resets Smart Remote and can make the WiFi AP go fully silent.
  Diagnostic tells: (1) `nmcli device wifi list` sees neighbor APs but **not**
  `DIRECT-*:ILCE-6300` — the AP is off-air, so trust the scan, not the camera's
  LCD, which can still show the "connect to SSID" / "Connecting…" screen while
  the radio is dead; (2) the kernel logs `wlan0: authentication ... timed out`
  (and *no* `disassociated (Reason:N)` line). A hard AP wedge needs a **camera
  power-cycle** (exiting/re-entering Smart Remote is not enough); a brief drop
  self-recovers but leaves Smart Remote in NotReady until the dispatcher's
  `start` re-runs `startRecMode`. The USB WiFi dongle is never the victim in
  these — it keeps scanning fine — which is how you know it's the camera, not
  the adapter.
- The camera dongle's `iw station dump` `beacon_loss` is a cumulative counter
  that persists across re-associations (resets on driver load). Its *rate of change*
  — not its absolute value — is a useful diagnostic: during stable operation it
  barely moves (single digits over many hours), but it spikes during 2.4 GHz
  channel congestion **while signal strength stays strong**, which makes it a
  leading indicator of an impending disassociation. Example (2026-09-01, ch 6):
  flat at 4→5 over 8h, then 5→50 during a ~1h evening interference episode that
  ended in a Reason 2/3 drop, then flat again 50→51 over the following 10h. (An
  earlier note that this field is stuck at a fixed 88 no longer holds — likely a
  prior driver version; verify on the running kernel before trusting old values.)
- **There is no noise floor reading on this adapter.** `iw dev wlan0 survey
  dump` exits 0 and prints nothing — `ath9k_htc` doesn't implement survey. That
  removes the one measurement that cleanly separates "interference raised the
  noise" from "attenuation lowered the signal", so use two fields together
  instead. `beacon signal avg` is the attenuation probe: beacons leave the AP at
  a fixed rate and power every 100 ms, so a drop there means the path got
  lossier (geometry, polarization, an obstruction). `beacon loss` climbing
  **while `beacon signal avg` holds steady** means beacons are being sent at
  normal strength and still not arriving — collisions or noise. Also note that
  ath9k reports signal relative to its own noise-floor calibration, so the dBm
  figure is not an absolute power measurement and shouldn't be read as one.
  A sampler for live experiments (`station dump` is read-only, adds no traffic):

  ```bash
  while :; do iw dev wlan0 station dump 2>/dev/null | awk -v t="$(date +%H:%M:%S)" '
    $1=="signal:" {s=$2} $1=="signal"&&$2=="avg:" {a=$3}
    $1=="beacon"&&$2=="signal" {b=$4} $1=="beacon"&&$2=="loss:" {l=$3}
    $1=="rx"&&$2=="bitrate:" {rx=$3} $1=="tx"&&$2=="retries:" {q=$3}
    END {if(s=="") printf "%s -- DOWN --\n",t;
         else printf "%s sig=%-5s avg=%-5s beacon=%-5s loss=%-6s rx_mcs=%-6s retry=%s\n",t,s,a,b,l,rx,q}'
    sleep 2; done
  ```

  Pair it with `iw event -t` in another terminal for reason codes with
  timestamps.
- **An RF fade and a wedged camera are two failures, and they are routinely
  mistaken for one.** They arrive together and both leave a dead feed, so the
  natural reading is "the camera broke and only a power cycle fixed it". The
  2026-10-02 episode separates them, because the fade *outlived the reset*:

  | | RF fade | Camera wedged |
  |---|---|---|
  | Symptom | signal collapses, beacons lost, link flaps | `NotReady`, HDMI "Connecting", no API answer |
  | Power cycle | **does nothing** | the only fix (modes 3/4 above) |
  | Recovery | on its own, link stays associated | needs `startRecMode` or a reset |

  Timeline: beacon loss began storming at 15:44:02, 93 seconds before any
  disconnect; signal went -57 → -82 → -86 dBm; five associate/drop cycles
  followed with `getEvent` returning `No route to host` (associated at L2, ARP
  failing). A camera power cycle at ~15:47 restored Smart Remote and
  reachability but **left the signal at -80 dBm**, where it stayed for at
  least eight more minutes. It returned to -57 dBm by 16:18 with no
  disconnect, no reassociation and no second power cycle in any log, then held
  -52 to -56 dBm for the following 2h+ on one unbroken association
  (`connected time` confirms it). So the reset fixed the camera, not the link.
  When diagnosing, establish which of the two you are looking at before
  reaching for a remedy — and check `connected time` and the dispatcher's
  `signal=` samples, which together show whether anything actually dropped.

  The fade's tell is `locally_generated=1` on the supplicant's disconnect:
  *our* side stopped hearing the AP rather than the AP kicking us. The reason
  code is **also 4**, identical to the inactivity kick the keepalive already
  fixed, so the code alone cannot distinguish them — read the flag. Two log
  lines mislead here: `authentication timed out` appears but is interleaved
  with *successful* authentications, so unlike the power-loss case it does not
  mean the AP went off-air, and `4-Way Handshake failed - pre-shared key may
  be incorrect` is a degraded link losing handshake frames, never a real PSK
  problem. Treat the fade's *magnitude* with suspicion too — ath9k derives
  reported dBm from its own periodic noise-floor calibration, which an
  interference episode can skew, so part of a large apparent swing may be the
  measurement rather than the signal.

  **Cause not established.** Desk-height multipath, a dongle or cable rotating,
  USB 3 emissions near the dongle, and unrelated 2.4 GHz traffic all remain
  open. Deliberate desk raise/lower and motor-burst tests were inconclusive on
  2026-10-02, as an earlier round was in 2026-09 — but note the 15:56–16:18
  recovery window was never correlated against what was physically happening,
  so "inconclusive" here means untested rather than refuted. Don't record this
  as solved.
- **Timed zoom control is only valid over a fast link.** `actZoom` is a
  fire-and-forget start/stop pair; `zoom_timed` runs the motor for the
  wall-clock gap between them, so it assumes each call round-trips in ~100ms.
  Over a degraded camera link those calls block for seconds (2-7s seen during a
  weak-signal reconnect at -84 dBm), the motor runs uncontrolled, and the lens
  overshoots — once stranding it at 100/100 while the code logged "Zoom
  restored". Guards: `zoom_timed` raises `ZoomTimingError` when an `actZoom`
  exceeds `ZOOM_LATENCY_LIMIT` (2s), and `restore_zoom` rejects a final position
  above `ZOOM_RESTORE_CEILING` (75) and retries with backoff — letting the link
  settle rather than mis-actuating. If `zoom set` reports "link too slow", check
  `iw dev wlan0 link` / signal and retry once the link recovers.
  Every timed CLI move uses this helper, validates duration before moving, and
  attempts `stop` in `finally`, including a failed start or Ctrl-C during the
  hold. A disconnected link can still prevent the stop from reaching the lens.
  Missing or invalid zoom telemetry is an error, never an assumed position of 0.

  **The restore is closed-loop, because open-loop timed moves don't repeat.**
  Running the motor a fixed 1.2s from zero and accepting wherever it stopped
  parked the same lens at 54, 48 and 45 on three consecutive recoveries — a
  one-way ratchet that re-framed the shot a little each time. `zoom_to()`
  reads the real position back after every move and corrects, so the error
  shrinks instead of accumulating; four real runs afterward landed 45, 51, 45,
  45 against a target of 50. It also **measures the motor's speed as it goes**
  rather than trusting `ZOOM_RATE_GUESS`: a fixed figure that underestimates
  the lens by 2x makes a proportional controller overshoot, reverse, overshoot
  again and never settle.

  Two measured facts constrain that loop (see *Zoom positions* in
  `docs/CAMERA.md`). The motor has a minimum **travel**, not a minimum pulse
  width — commands of 0.05s, 0.08s, 0.10s and 0.15s each moved the lens about
  10 of 100 positions — so the lens cannot be parked more precisely than about
  ±5 and `ZOOM_TOLERANCE` is derived from that, not chosen. And a short move
  says nothing about speed: calibrating from one would read 10 ÷ 0.05s = 200
  positions/second, so only moves of at least `ZOOM_LINEAR_MIN_STEP` update
  the estimate.

  Recovery also exits nonzero for missing camera status, failed `startRecMode`,
  or exhausted zoom retries, so a failed recovery cannot look successful.
- **A link flap can start several recoveries that then share one motor.** The
  camera dispatcher spawns a recovery on every `up` and every `dhcp4-change`,
  backgrounded, and a slow link makes each one outlive the next event. On
  2026-10-02 a five-flap minute left three `camera-control.py` processes
  restoring zoom simultaneously; each read a position the other two were
  already correcting, and the lens landed at 58 instead of 54. The timed-zoom
  guards above cannot see this — `ZOOM_LATENCY_LIMIT` measures one caller's own
  round trips and knows nothing of a second actuator interleaving its
  start/stop pair. Fix is `lens_lock()`: an exclusive, **non-blocking** `flock`
  held for the whole command. Non-blocking matters — a queued recovery would
  act on camera state it read minutes earlier, so declining and leaving the
  outcome to the running holder is the correct answer. A declined run logs
  `Lens busy: pid N …` and exits 1, so it can't be mistaken for work done.
  The lock file is under `~/.config` rather than `XDG_RUNTIME_DIR`, where a
  lock would normally belong: the dispatcher invokes the script through
  `runuser`, which sets `HOME` but leaves `XDG_RUNTIME_DIR` unset (hence the
  explicit `XDG_DIR` the dispatcher passes to its `systemctl --user` calls), so
  a runtime-dir path would give dispatcher recoveries a different lock file
  from the CLI's and no mutual exclusion at all. `flock` state lives in the
  kernel, so the file outliving a reboot is harmless and a killed holder leaves
  nothing stale behind.
- **A non-blocking decline is only safe if the holder finishes the job, and on
  2026-10-06 it didn't.** A six-reassociation storm (12:48:19–12:49:07) hit
  while a recovery held the lens lock: it ran `startRecMode`, lost the link
  mid-restore, and spent 50s in zoom backoff. Four later recoveries were
  declined during that window — including the one triggered by the final,
  *good* re-association at -57 dBm. The holder then exhausted its retries and
  exited, leaving the camera `NotReady` behind a healthy link with nothing
  scheduled to look at it for ~27 minutes. The decline had silently consumed
  the one trigger that would have worked. Note this is not an argument for a
  blocking lock — the reasoning above still holds. Three changes close it, and
  all three are load-bearing:
  - `recover()` re-reads camera state **before releasing the lock** and
    repeats the pass if the camera reset again, so "done" is an honest claim.
  - `restore_zoom` answers a `CameraReset` by calling `startRecMode` rather
    than backing off (see the timed-zoom gotcha).
  - the keepalive escalates when the camera stays `NotReady`, so a recovery
    that failed and exited is not the last word.

  Diagnosing a repeat: `journalctl -t teleprompter-camera` and look for
  `Lens busy` lines clustered around a flap, followed by a `Zoom restore
  failed` with no later recovery.
- **"Not Available Now" (Sony error 1) means the camera left rec mode, not
  that the link is slow.** The two need opposite responses: a slow link is
  answered by waiting, a reset only by `startRecMode`. `restore_zoom`
  originally caught both as one generic failure, so during the 2026-10-06
  storm it spent its last 40 seconds pushing `actZoom` at a camera that
  rejected every one — backing off from a condition that waiting cannot fix.
  `api_call(..., detect_reset=True)` now raises `CameraReset` for that code,
  and only `_actzoom` asks for it, so read-only callers keep the old behavior.
- The camera must be in Movie mode for clean high-res HDMI output. Still/P mode
  outputs a low-resolution LCD mirror over HDMI.
- Camera WiFi uses `ipv4.never-default yes` to avoid stealing the default route.
  A dedicated USB WiFi adapter (Atheros AR9271, `wlan0`) connects to the camera via the
  `Camera-A6300` NM profile, so the main WiFi (`wlp9s0`) stays on the home/office
  network. The profile auto-connects when the camera's AP is visible.
- The laptop's built-in webcam (Integrated RGB Camera) has higher PipeWire
  priority than the HDMI capture dongle by default, making it the default
  camera in Google Meet and other apps. A WirePlumber rule in
  `~/.config/wireplumber/wireplumber.conf.d/prefer-hdmi-capture.conf` boosts
  the HDMI capture's `priority.session` above the built-in camera so the
  external camera is preferred. Both cameras remain available in app dropdowns.

## Security and privacy rules

This repo is public. Every commit is auditable. Follow these rules strictly.

### No user-specific values in source files

- **No usernames, hostnames, or MAC addresses** in tracked files. Use
  placeholders (`__USER__`, `__PROJECT_DIR__`) and substitute at install time
  (see `install.sh`).
- **No passwords or credentials.** Generate at first run and store outside the
  repo.
- **No WiFi SSIDs or passwords.** Camera/tablet connection details live in
  NetworkManager profiles, not in code.
- **Check before committing**: `git diff --cached | grep -iE 'password|secret|ssid'`
  should return nothing. If a value is user-specific, it doesn't belong in the repo.
- **Automated guard**: `.githooks/pre-commit` scans staged additions for MAC
  addresses, real home paths / usernames, credential assignments, WiFi PSK/SSID
  values, and private keys, and blocks the commit on a match. It is **not**
  active until enabled per clone — run `git config core.hooksPath .githooks`
  once after cloning. Documented placeholders are allow-listed; extend the
  `USERNAMES`/`ALLOW` lists in the hook when adding a new machine or template
  value. Bypass a vetted false positive with `git commit --no-verify`.

### Network isolation

- **Routing priority**: the wired Ethernet profile is the primary internet
  uplink; the home/office Wi-Fi profile is the automatic fallback. Both must keep
  `ipv4.never-default no` (the default). Camera WiFi (the
  `TELEPROMPTER_CAMERA_CONNECTION` profile) is local-only — it uses
  `never-default yes` and must never carry a default route. NM auto-assigns
  metrics (~100 for ethernet, ~600 for WiFi) and adds +20,000 to WiFi when a
  wired default exists, so no explicit metrics are needed.
- **Servers bind to localhost only** (`127.0.0.1`). The tablet reaches them via
  ADB reverse port forwarding. Never bind to `0.0.0.0` or a LAN address.
- **Localhost is not a trust boundary against other pages.** Binding to
  `127.0.0.1` keeps other machines out, but any site the user has open can
  POST to the server: a cross-origin `fetch(..., {mode: 'no-cors'})` cannot
  read the reply, yet the side effect still happens. `Handler._authorized()`
  therefore requires (a) a `Host` header naming the loopback interface, which
  blocks DNS rebinding — a name resolving to `127.0.0.1` would otherwise serve
  our own pages under the attacker's origin and make every route readable to
  them — and (b) on the acting and desktop-exposing routes, an `Origin` that
  is one of ours. A missing `Origin` is allowed: browsers always send one on
  POST, so those requests come from local tools, which already have the
  session bus. Keep new routes behind this guard.
- **`/windows` and `/focus` are reachable from the tablet** — ADB reverse
  connections arrive from `127.0.0.1`, so they are indistinguishable from
  local ones. Keep these endpoints to listing and raising windows that already
  exist. Never let them launch, close, or send input to anything.
- **`/viewer/restore` is reachable from the tablet too**, and from local tools
  without an `Origin`. It drives the tablet's Chrome through the debugger,
  which can do anything a user can, so it takes only two fixed flags and acts
  only on the viewer tab. Never let it accept a URL, a script, or a target
  from the request.
- **Camera WiFi uses a dedicated adapter** (`wlan0`) with `never-default yes` so
  it never becomes a route to the internet.
### Dispatcher and system hooks

- **No hook changes routing or firewall state for the tablet.** It needs only
  the ADB tunnel, which touches neither. A hook that brings such changes back
  must match the connection by NM name, driver *and* USB identity: Thunderbolt
  dock Ethernet also auto-creates as `Wired connection N`, and a name match
  alone would set `never-default` on it and cut the laptop off the internet.
- **Never set `never-default` or change firewall zones** on named connection
  profiles (like `Ethernet`).
- **Adapting to other hardware:** the tablet rule matches Samsung's vendor ID
  (`04e8`) plus the ADB interface class, so another tablet needs only its
  vendor ID changed in `99-teleprompter-tablet.rules`.

## Environment

- Fedora Linux, GNOME 49, Wayland, PipeWire
- No external Python dependencies — stdlib only
- Tablet: Android with Chrome
- Camera: Sony A6300 (ILCE-6300) with E PZ 16-50mm power zoom kit lens, HDMI
  capture via USB adapter
