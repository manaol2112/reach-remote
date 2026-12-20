# Reach: notes for Claude Code on the Mac

Reach lets the owner control this MacBook from a foldable iPhone in a browser,
as a replacement for Chrome Remote Desktop, whose touch controls are hard to
use. A Python helper on the Mac streams the screen and injects input; a web
page on the phone is the remote.

The project was written and tested on Linux against a simulated Mac. **Your job
is the part that could not be done there: install it on this Mac, prove the two
macOS-only files work, and fix them if they do not.**

## What is verified and what is not

| Part | State |
| --- | --- |
| `reach/server.py`, protocol, pairing, flow control | Tested (`tests/test_protocol.py`) |
| `reach/static/*` touch client | Tested in headless Chrome with touch emulation (`tests/test_client_e2e.py`). Not yet tried in iOS Safari. |
| `reach/backends/mac_capture.py` | **Never run.** Written from API knowledge. |
| `reach/backends/mac_input.py` | **Never run.** Written from API knowledge. |
| `scripts/install-launchagent.sh`, launchd template | **Never run.** |

Treat the two `mac_*` files as a first draft. If a pyobjc call is wrong, fix
it; keep the `CaptureBackend` / `InputBackend` interfaces in
`reach/backends/base.py` unchanged so the server and tests keep working.

## Setup, in order

1. `./setup.sh` (creates `.venv`, installs `aiohttp` and pyobjc).
2. `.venv/bin/python -m reach doctor --prompt`
   - `--prompt` asks macOS to show the Screen Recording and Accessibility
     prompts. **The owner has to approve these himself** in System Settings > Privacy
     & Security; tell him exactly which app to tick (it is the app hosting this
     terminal, for example Terminal, iTerm, or the Claude desktop app). He must
     restart that app after granting Screen Recording.
   - Re-run doctor until both permissions show `ok`.
   - Open `reach-doctor-sample.jpg` and look at it. Windows visible means
     capture works. Wallpaper and menu bar only means Screen Recording went to
     the wrong app.
   - Doctor prints frames per second for each capture method. The helper picks
     the first working one; force another with `serve --capture NAME` if the
     default is slow.
3. `.venv/bin/python -m reach doctor --input` moves the pointer in a 40 pt
   square and round-trips the clipboard. Say so before you run it.
4. `.venv/bin/python -m reach serve` then open `http://127.0.0.1:8787` in a
   browser on the Mac. Pair with the code from `python -m reach code`. You
   should see the desktop inside the page, and clicking in it should click the
   Mac. Check each item in "Things to verify" below.
5. Make it reachable from the phone (next section).
6. Only when everything works by hand: `scripts/install-launchagent.sh` to
   start it at login. Read the permissions note at the top of that script
   first: under launchd the permissions belong to the Python binary, not the
   terminal, so they have to be granted again.

## Reaching it from the phone

The helper listens on `127.0.0.1:8787` only. Pick one way to expose it:

- **Tailscale Serve (recommended).** Needs Tailscale on the Mac and on the
  iPhone, signed in to the same account. The owner has to do the sign-in. Then:
  `tailscale serve --bg 8787` and `tailscale serve status` to get the
  `https://<mac-name>.<tailnet>.ts.net` address. Confirm the syntax with
  `tailscale serve --help`; it has changed between versions. The first run may
  print a link the owner must open to enable HTTPS for his tailnet. HTTPS matters:
  the phone's clipboard API only works on a secure page.
- **Tailscale without Serve.** `python -m reach serve --tailscale` also
  listens on the Mac's Tailscale address over plain HTTP (the tunnel itself is
  encrypted). Everything works except one-tap copy to the phone's clipboard.
- **Same Wi-Fi quick test.** `python -m reach serve --host 0.0.0.0` then
  `http://<mac-lan-ip>:8787`. Plain HTTP on the local network: fine for a
  five-minute test at home, not for regular use.

Never use `tailscale funnel` for this, never port-forward it, and never put it
behind a public tunnel. It is full control of the Mac behind one pairing code.

When it works, tell the owner: the address to open, the pairing code
(`python -m reach code`), and to use Share > Add to Home Screen in Safari so it
opens full screen.

## Things to verify on the real Mac

Tick these off and report the results plainly, including anything that
does not work.

- [ ] Capture shows real windows, at a usable frame rate (15+ fps at 1600 px).
- [ ] The pointer the page draws lines up with where clicks land, on the main
      display and on a second display if there is one (`_point()` in
      `server.py` maps 0..1 to global points using `CGDisplayBounds`).
- [ ] Click, double click (opens a file in Finder), right click, drag a window.
- [ ] Scroll direction: dragging two fingers down should move the page content
      down, like an iPhone. If it is backwards, flip the sign in
      `MacInput.scroll`, not in the client.
- [ ] Typing: plain text, accented characters, emoji, into at least a native
      app, a browser field and Terminal. If characters are dropped, raise
      `MacInput.char_delay`.
- [ ] Shortcuts from the Shortcuts sheet: Copy/Paste, Spotlight, Switch apps
      (holds command while Next app is tapped, releases on Open).
- [ ] Closing the page while Switch apps is open releases command
      (`release_all`). A stuck modifier on the Mac is the worst failure here.
- [ ] Clipboard both ways, including non-ASCII text.
- [ ] `caffeinate` starts when a client connects and stops when it leaves.
- [ ] What happens at the lock screen. Expect input to be blocked; if so, say
      so. Chrome Remote Desktop should stay installed as the fallback.

Then on the iPhone in Safari, with the owner: folded and unfolded layouts, the
phone keyboard (Keys), the Type sheet with dictation, pinch zoom, and whether
the page survives the phone locking and unlocking (it should reconnect).

## Working on the code

- Tests: `pip install -r requirements-dev.txt`, then `pytest -q`. The e2e file
  needs Chrome or `playwright install chromium`; it is skipped without
  Playwright.
- `python -m reach serve --backend mock` runs the simulated Mac on any OS, with
  `/debug/events` listing every input event the server received.
- The client has no build step. Edit `reach/static/app.js` and reload.
- Python 3.9 compatible: no `match`, no `X | Y` annotations evaluated at runtime.
- The pairing code lives in `~/.config/reach/pairing-code`. Never commit it,
  never print it into a log file, never paste it into an issue or PR.
- This repository is public. Do not commit anything from this Mac that
  identifies it: host names, tailnet names, screenshots, `reach-doctor-sample.jpg`.

## Known gaps, by design for this first version

- Video is JPEG frames over the WebSocket, not H.264. It is simple and looks
  sharp but uses more data than Chrome Remote Desktop on cellular. If it feels
  heavy, the next step is VideoToolbox H.264 on the Mac and WebCodecs on the
  phone (needs the HTTPS address).
- The pointer is always drawn as an arrow; macOS does not expose the current
  cursor shape cheaply.
- Shortcuts assume a US keyboard layout (`reach/keymap.py`). Typed text does
  not: it is sent as Unicode.
- No audio, no file transfer.
