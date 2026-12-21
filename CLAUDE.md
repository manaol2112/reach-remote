# Reach: notes for Claude Code on the Mac

Reach lets the owner control this MacBook from a foldable iPhone in a browser,
as a replacement for Chrome Remote Desktop. The goal he set: it should feel
like an extension of the MacBook, with clearly better picture quality and
smoothness than Chrome Remote Desktop, and touch controls that are easy to use.

A Python helper on the Mac injects input and serves a web page; a native video
engine captures the screen and encodes it with the Mac's hardware H.264
encoder; the page on the phone decodes it with the phone's hardware decoder.

The project was written and tested on Linux against a simulated Mac. **Your job
is the part that could not be done there: build and install it on this Mac,
prove the three macOS-only pieces work, fix them where they do not, and tune
the video until it is smooth.**

## What is verified and what is not

| Part | State |
| --- | --- |
| `reach/server.py`, protocol, pairing, flow control | Tested (`tests/test_protocol.py`) |
| `reach/video.py` engine manager, bitrate control, fallback | Tested against a simulated engine that produces real H.264 |
| `reach/static/*` touch client, including video decode | Tested in headless Chrome with touch emulation (`tests/test_client_e2e.py`). Not yet tried in iOS Safari. |
| `macvideo/main.swift` video engine | **Never compiled, never run.** Expect compile errors. |
| `reach/backends/mac_capture.py` (still images) | **Never run.** |
| `reach/backends/mac_input.py` | **Never run.** |
| `scripts/install-launchagent.sh`, launchd template | **Never run.** |

Treat the Swift file and the two `mac_*` files as first drafts written from
API knowledge. Fix what is wrong. Keep these contracts unchanged so the tested
parts keep working:

- `CaptureBackend` / `InputBackend` in `reach/backends/base.py`
- the engine's stdout/stdin record format, documented at the top of
  `macvideo/main.swift` and parsed in `reach/video.py`

## Setup, in order

1. `./setup.sh` creates `.venv`, installs `aiohttp` and pyobjc, and compiles
   the video engine to `.build/reach-video`. It needs the Xcode command line
   tools (`xcode-select --install`; the owner has to click through that
   installer). If the Swift file does not compile, fix it and re-run. The
   compile command is
   `swiftc -O -swift-version 5 macvideo/main.swift -o .build/reach-video`.
2. `.venv/bin/python -m reach doctor --prompt`
   - `--prompt` asks macOS to show the Screen Recording and Accessibility
     prompts. **The owner has to approve these himself** in System Settings >
     Privacy & Security; tell him exactly which app to tick (the app hosting
     this terminal, for example Terminal, iTerm, or the Claude desktop app). He
     must restart that app after granting Screen Recording.
   - Re-run doctor until both permissions show `ok`.
   - Open `reach-doctor-sample.jpg` and look at it. Windows visible means
     capture works. Wallpaper and menu bar only means Screen Recording went to
     the wrong app.
   - The "hardware video engine" line should show an `avc1.` codec, the frame
     size, and a frame count. Move a window while it runs: an unchanging screen
     produces almost no frames, which is intended. "keyframe on request" must
     be `ok`, or a phone that connects to an idle screen gets no picture.
3. `.venv/bin/python -m reach doctor --input` moves the pointer in a 40 pt
   square and round-trips the clipboard. Say so before you run it.
4. `.venv/bin/python -m reach serve` then open `http://127.0.0.1:8787` in
   Chrome or Safari on the Mac (`127.0.0.1` counts as a secure page, so video
   mode works there). Pair with the code from `python -m reach code`. Open
   Settings in the page: the status line should read "Hardware video".
   **On the Mac itself the page is view-only, on purpose.** Use it to check
   the picture only. A page that controls the screen it is displayed on sends
   every click back to itself in an endless loop; this happened to the owner
   and left him unable to click anything. Do not pass `--local-control on` on
   a real Mac. Control is tested with `doctor --input` and from the phone.
5. Make it reachable from the phone (next section).
6. Only when everything works by hand: `scripts/install-launchagent.sh` to
   start it at login. Read the permissions note at the top of that script
   first: under launchd the permissions belong to the Python binary, not the
   terminal, so they have to be granted again.

## Reaching it from the phone

The helper listens on `127.0.0.1:8787` only. Pick one way to expose it:

- **Tailscale Serve (use this).** Needs Tailscale on the Mac and on the iPhone,
  signed in to the same account. The owner has to do the sign-in. Then:
  `tailscale serve --bg 8787` and `tailscale serve status` to get the
  `https://<mac-name>.<tailnet>.ts.net` address. Confirm the syntax with
  `tailscale serve --help`; it has changed between versions. The first run may
  print a link the owner must open to enable HTTPS for his tailnet.
  **HTTPS is required for smooth video**: browsers only expose the hardware
  video decoder (WebCodecs) and the clipboard API on a secure page.
- **Tailscale without Serve.** `python -m reach serve --tailscale` also
  listens on the Mac's Tailscale address over plain HTTP. It works, but only
  in still-image mode, which is not what the owner asked for.
- **Same Wi-Fi quick test.** `python -m reach serve --host 0.0.0.0` then
  `http://<mac-lan-ip>:8787`. Plain HTTP, still images only: fine for a
  five-minute test at home, not for regular use.

Never use `tailscale funnel` for this, never port-forward it, and never put it
behind a public tunnel. It is full control of the Mac behind one pairing code.

When it works, tell the owner: the address to open, the pairing code
(`python -m reach code`), and to use Share > Add to Home Screen in Safari so it
opens full screen.

## How the video path works

```
ScreenCaptureKit -> VideoToolbox H.264 -> stdout -> reach/video.py -> WebSocket
                                                                        |
                              canvas <- VideoDecoder (WebCodecs) <- app.js
```

- `macvideo/main.swift` captures one display at the requested size and frame
  rate, with the pointer left out, and encodes with low-latency rate control,
  no frame reordering, and keyframes only on request.
- It emits an `avcC` description plus length-prefixed (AVCC) frames, which is
  what Safari's decoder expects. Do not switch to Annex B.
- `reach/server.py` forwards frames, measures how long each takes to be
  acknowledged, lowers the bitrate when the phone falls behind, and flushes and
  restarts from a keyframe if the backlog gets large (`_vcontrol`, `on_frame`).
- The pointer position travels separately (`_vcursor`), and the engine sends
  the pointer's image whenever its shape changes, so the phone can draw it
  with no delay.
- If the engine is missing, crashes, or the phone cannot decode, everything
  falls back to JPEG still images automatically.

Presets live at the top of `reach/static/app.js` (`QUALITY`): longest side in
pixels, frames per second, and top bitrate for Sharp, Balanced and Data saver.

## Things to verify on the real Mac

Tick these off and report the results plainly, including anything that does
not work.

Video
- [ ] `macvideo/main.swift` compiles. Fix errors; keep the record format.
- [ ] Settings in the page shows "Hardware video", and 50 to 60 frames/s while
      a window is being dragged or a page scrolled.
- [ ] Text is sharp on Balanced. If it is soft or blocky, raise `vbr` for that
      preset or the minimum in `Encoder.setBitrate`; report the numbers used.
- [ ] An idle screen sends close to nothing (watch the engine's stats records
      or CPU use), and a phone that connects to an idle screen still gets a
      picture at once.
- [ ] The pointer changes shape on the phone: text beam over text, hand over
      links. `NSCursor.currentSystem` is the uncertain call here; if it always
      returns the arrow, say so.
- [ ] Switching display in Settings restarts the stream at the new size.
- [ ] Kill `.build/reach-video` while connected: the phone should say it
      switched to still images and keep working.
- [ ] Delay: Settings shows a delay figure. Report it on home Wi-Fi.
- [ ] The engine exits when the helper exits (it watches for stdin closing).
      No stray `reach-video` processes after stopping the helper.

Input (from the phone, or another computer; never from a page on this Mac)
- [ ] A page opened on this Mac shows "Viewing only" and sends no input.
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

Then on the iPhone in Safari over the HTTPS address, with the owner: Settings
shows "Hardware video"; folded and unfolded layouts; the phone keyboard (Keys);
the Type sheet with dictation; pinch zoom; and whether the page survives the
phone locking and unlocking (it should reconnect). If Safari shows "Still
images" on the HTTPS address, the decoder probe in `probeVideo()` (app.js)
failed: check `VideoDecoder.isConfigSupported` there with Web Inspector.

## Working on the code

- Tests: `pip install -r requirements-dev.txt`, then `pytest -q`. The e2e file
  needs Chrome or `playwright install chromium`; it is skipped without
  Playwright. The video tests need the `av` package.
- `python -m reach serve --backend mock` runs the simulated Mac on any OS, with
  `/debug/events` listing every input event the server received.
- The client has no build step. Edit `reach/static/app.js` and reload.
- Python 3.9 compatible: no `match`, no `X | Y` annotations evaluated at runtime.
- The pairing code lives in `~/.config/reach/pairing-code`. Never commit it,
  never print it into a log file, never paste it into an issue or PR.
- This repository is public. Do not commit anything from this Mac that
  identifies it: host names, tailnet names, screenshots, `reach-doctor-sample.jpg`.

## Known gaps

- No access at the lock screen or login window, and it cannot wake a sleeping
  Mac. Chrome Remote Desktop stays as the way in for those.
- No audio, no file transfer.
- H.264 only. HEVC would look better at the same bitrate; it needs a different
  codec string and description (`hvcC`) on both ends.
- Shortcuts assume a US keyboard layout (`reach/keymap.py`). Typed text does
  not: it is sent as Unicode.
