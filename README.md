# Reach

A touch-first remote control for a Mac, used from a phone's browser. Built as a
replacement for remote desktop apps whose touch controls make scrolling and
typing a chore.

A small helper runs on the Mac. You open a web page on the phone, pair once
with a code, and the page becomes the remote: the Mac's screen on top, a
trackpad and a row of Mac keys underneath.

The picture is real video: the Mac's hardware H.264 encoder at up to 60 frames
a second, decoded by the phone's hardware decoder, with the bitrate following
the connection. The pointer is drawn by the phone itself, in the Mac's real
pointer shapes, so it moves with no delay.

> **Status:** the server, the video pipeline and the touch client are tested
> against a simulated Mac that produces real H.264. The macOS-specific pieces
> (the Swift video engine, still-image capture, and input) have not been built
> or run on a real Mac yet. `python -m reach doctor` checks them. See
> `CLAUDE.md`.

## Using it

**Trackpad mode** (the default, and always how the trackpad area works)

| Gesture | Does |
| --- | --- |
| Drag one finger | Move the pointer |
| Tap | Click |
| Tap twice | Double click |
| Two-finger tap | Right click |
| Two-finger drag | Scroll, with momentum |
| Hold, then drag | Drag (move a window, select text) |
| Tap, then drag straight away | Drag |
| Pinch on the screen | Zoom your view. The Mac is not affected, and the picture gets sharper as you zoom. |
| Drag on the strip at the right of the trackpad | Scroll with one finger |

**Touch mode** (tap the Trackpad button to switch)

| Gesture on the screen | Does |
| --- | --- |
| Tap | Click exactly there |
| Drag | Scroll; the page follows your finger |
| Hold | Right click |
| Tap, then drag | Drag |
| Two fingers | Zoom and pan your view |

**The deck**

- **Keys** opens the phone keyboard and types live on the Mac.
- **Type** opens a box where autocorrect and dictation work normally; send the
  text when it is right, optionally followed by return.
- **Shortcuts** has the common ones, plus an app switcher that holds command
  for you.
- **Clipboard** copies text between the Mac and the phone in both directions.
- The modifier keys latch: tap command once and the next key or click uses it;
  tap twice to lock it on; tap again to turn it off.
- Hold an arrow or delete to repeat it.

The layout adapts to the screen. If the Mac's screen leaves room underneath
(portrait, or a foldable opened up), that room becomes a trackpad. If it does
not (landscape), the screen itself is the touch surface.

## Install on the Mac

```sh
git clone https://github.com/manaol2112/reach-remote
cd reach-remote
./setup.sh
.venv/bin/python -m reach doctor --prompt   # grant the two permissions it asks for
.venv/bin/python -m reach serve
```

macOS needs two permissions for the app that runs the helper: **Screen
Recording** (to see the screen) and **Accessibility** (to move the pointer and
type). Both are in System Settings > Privacy & Security.

`setup.sh` also compiles the video engine, which needs the Xcode command line
tools (`xcode-select --install`). Without it Reach still works, using still
images instead of video.

To reach it from the phone, see "Reaching it from the phone" in `CLAUDE.md`.
The short version: Tailscale on both devices, then `tailscale serve --bg 8787`.
Smooth video needs that secure `https://` address, because browsers only offer
their hardware video decoder on secure pages. On a plain `http://` address
Reach falls back to still images.

**Picture settings** (Settings in the page)

| Setting | Video | Use it for |
| --- | --- | --- |
| Sharp | Full resolution, 60 fps, up to 16 Mbit/s | Home Wi-Fi |
| Balanced | Up to 2560 px wide, 60 fps, up to 8 Mbit/s | Default |
| Data saver | Up to 1440 px wide, 30 fps, up to 2.5 Mbit/s | Cellular |

Show the pairing code with `.venv/bin/python -m reach code`. Replace it with
`.venv/bin/python -m reach new-code`.

## Security

Whoever pairs gets full control of the Mac, so:

- The helper listens on `127.0.0.1` unless told otherwise.
- Pairing needs a 10-character code. Five wrong codes lock pairing for a minute.
- Nothing works before pairing: no frames, no input, no clipboard.
- When a phone disconnects, every held key and mouse button is released.
- A page opened on the Mac itself can only view. If it could control the
  screen it is shown on, each click would be sent back to it in a loop.
- Put it on a private network such as a tailnet. Do not expose it to the
  internet.

## Limits of this version

- Smooth video needs the secure address (see above) and a phone browser with a
  hardware H.264 decoder. Otherwise it uses still images, which look sharp but
  are choppier and use more data.
- No audio and no file transfer.
- It cannot wake a sleeping Mac, and it probably cannot type at the lock
  screen. Keep another way in for those cases.
- Shortcuts assume a US keyboard layout. Typed text does not.

## Development

```sh
pip install -r requirements-dev.txt
pytest -q                                   # protocol + browser tests
python -m reach serve --backend mock        # simulated Mac on any OS
```

Layout: `reach/server.py` (protocol), `reach/video.py` (video engine manager),
`macvideo/main.swift` (the Mac video engine), `reach/backends/` (Mac and
simulated capture/input), `reach/static/` (the client; no build step).
