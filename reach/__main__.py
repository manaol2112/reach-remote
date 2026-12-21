"""Command line: python -m reach [serve|doctor|code|new-code]"""
from __future__ import annotations

import argparse
import logging
import os
import shutil
import subprocess
import sys
import time

from . import __version__, config

TAILSCALE_APP = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"


def tailscale_bin():
    return shutil.which("tailscale") or (TAILSCALE_APP if os.path.exists(TAILSCALE_APP) else None)


def tailscale_ip():
    exe = tailscale_bin()
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "ip", "-4"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    ip = out.stdout.strip().splitlines()[0].strip() if out.stdout.strip() else ""
    return ip or None


def cmd_serve(args) -> int:
    from aiohttp import web
    from .backends import create
    from .server import Server

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    hosts = list(args.host or [])
    if args.tailscale:
        ip = tailscale_ip()
        if not ip:
            print("Could not find a Tailscale address. Is Tailscale installed and signed in?",
                  file=sys.stderr)
            return 2
        hosts.append(ip)
    if not hosts:
        hosts = ["127.0.0.1"]
    if any(h in ("0.0.0.0", "::") for h in hosts):
        print("WARNING: listening on every network interface over plain HTTP. Anyone on the\n"
              "same network can reach the pairing screen, and keystrokes are not encrypted.\n"
              "Use this for a quick same-Wi-Fi test only.", file=sys.stderr)

    capture, inp = create(args.backend, args.capture)
    code = config.load_code()
    engine = None
    if not args.no_video:
        from . import video
        engine = video.create(capture.name, capture)
    local_control = (capture.name == "mock") if args.local_control == "auto" else args.local_control == "on"
    server = Server(capture, inp, code, debug=(capture.name == "mock"), video=engine,
                    local_control=local_control)

    print("Reach %s  backend=%s%s  video=%s" % (
        __version__, capture.name,
        " capture=%s" % capture.method if hasattr(capture, "method") else "",
        "hardware (%s)" % engine.name if engine else "still images only"))
    for h in hosts:
        print("Listening on http://%s:%d" % (h, args.port))
    if sys.stdout.isatty():
        print("Pairing code: %s" % config.pretty(code))
    else:
        print("Pairing code: run `python -m reach code` to show it")
    sys.stdout.flush()

    web.run_app(server.app(), host=hosts, port=args.port, print=None,
                access_log=None, handle_signals=True)
    return 0


def cmd_code(args) -> int:
    print(config.pretty(config.load_code()))
    return 0


def cmd_new_code(args) -> int:
    print(config.pretty(config.new_code()))
    print("Restart the helper for the new code to take effect.", file=sys.stderr)
    return 0


def cmd_doctor(args) -> int:
    """Check everything that can only be verified on the real Mac."""
    ok = True

    def line(status, label, detail=""):
        print("[%s] %s%s" % (status, label, ("  " + detail) if detail else ""))

    print("Reach %s doctor  (python %s, %s)" % (__version__, sys.version.split()[0], sys.platform))
    try:
        import aiohttp
        line(" ok ", "aiohttp", aiohttp.__version__)
    except ImportError:
        line("FAIL", "aiohttp", "pip install -r requirements.txt")
        ok = False

    if sys.platform != "darwin":
        line("skip", "macOS checks", "not a Mac; only the simulated backend works here")
        return 0 if ok else 1

    try:
        import Quartz  # noqa: F401
        line(" ok ", "pyobjc Quartz")
    except ImportError as e:
        line("FAIL", "pyobjc Quartz", "pip install pyobjc-framework-Quartz  (%s)" % e)
        return 1

    from .backends.mac_capture import (METHODS, MacCapture, request_screen_recording,
                                       screen_recording_allowed)
    from .backends.mac_input import MacInput, accessibility_allowed, request_accessibility

    sr = screen_recording_allowed()
    if sr is False and args.prompt:
        request_screen_recording()
    line(" ok " if sr else ("FAIL" if sr is False else " ?? "), "Screen Recording permission",
         "" if sr else "System Settings > Privacy & Security > Screen Recording: allow the app "
                       "that runs this command, then restart that app")
    ok = ok and sr is not False

    ax = accessibility_allowed()
    if ax is False and args.prompt:
        request_accessibility()
    line(" ok " if ax else ("FAIL" if ax is False else " ?? "), "Accessibility permission",
         "" if ax else "System Settings > Privacy & Security > Accessibility: allow the app "
                       "that runs this command")
    ok = ok and ax is not False

    cap = MacCapture(method="cli")   # do not auto-probe yet
    ds = cap.displays()
    for d in ds:
        line(" ok ", "display %d" % d.id, "%dx%d pt, %dx%d px, origin %d,%d%s" % (
            d.w, d.h, d.px_w, d.px_h, d.x, d.y, "  (main)" if d.main else ""))

    working = []
    for m in METHODS:
        good, detail = cap.probe(m)
        if good:
            cap.method = m
            n, t0 = 0, time.time()
            size = 0
            while time.time() - t0 < 1.5:
                jpeg = cap.grab_jpeg(ds[0].id, 1600, 0.6)
                if not jpeg:
                    break
                size = len(jpeg)
                n += 1
            fps = n / max(0.001, time.time() - t0)
            detail += ", %.1f fps at 1600px, %d KB/frame" % (fps, size // 1024)
            working.append(m)
        line(" ok " if good else "fail", "capture method '%s'" % m, detail)
    if not working:
        ok = False
    else:
        cap.method = working[0]
        sample = os.path.abspath("reach-doctor-sample.jpg")
        jpeg = cap.grab_jpeg(ds[0].id, 1600, 0.6)
        with open(sample, "wb") as f:
            f.write(jpeg)
        line("info", "sample frame saved", sample)
        print("       Open it: if you see only the wallpaper and menu bar (no windows),\n"
              "       Screen Recording is not granted to the right app.")
    cap.close()

    if args.input:
        inp = MacInput()
        x0, y0 = inp.cursor()
        moved = True
        for dx, dy in ((40, 0), (40, 40), (0, 40), (0, 0)):
            inp.move(x0 + dx, y0 + dy)
            time.sleep(0.12)
            x, y = inp.cursor()
            if abs(x - (x0 + dx)) > 2 or abs(y - (y0 + dy)) > 2:
                moved = False
        line(" ok " if moved else "FAIL", "pointer injection",
             "" if moved else "pointer did not move: Accessibility is not granted to the right app")
        ok = ok and moved
        try:
            before = inp.clipboard_get()
            inp.clipboard_set("reach-doctor \u2713")
            good = inp.clipboard_get() == "reach-doctor \u2713"
            inp.clipboard_set(before)
            line(" ok " if good else "FAIL", "clipboard round trip")
            ok = ok and good
        except Exception as e:  # noqa: BLE001
            line("FAIL", "clipboard round trip", str(e))
            ok = False
    else:
        line("skip", "pointer injection", "run `python -m reach doctor --input` (moves the pointer 40pt)")

    # Hardware video engine (macvideo/main.swift -> .build/reach-video).
    from . import video
    if not video.NATIVE_BINARY.is_file():
        line("FAIL", "hardware video engine", "not built: run ./setup.sh (needs the Xcode command "
             "line tools: xcode-select --install). Reach works without it, with still images only.")
        ok = False
    else:
        import asyncio

        class Collect:
            def __init__(self):
                self.cfg, self.frames, self.keys, self.bytes, self.cursor, self.stop = None, 0, 0, 0, None, None

            def on_config(self, c):
                self.cfg = c

            def on_frame(self, key, pts, data):
                self.frames += 1
                self.keys += 1 if key else 0
                self.bytes += len(data)

            def on_cursor(self, c):
                self.cursor = c

            def on_stop(self, reason):
                self.stop = reason

        async def probe():
            eng, sink = video.NativeVideoEngine(), Collect()
            d = ds[0]
            scale = min(1.0, 1920.0 / max(d.px_w, d.px_h))
            await eng.configure(d.id, int(d.px_w * scale) & ~1, int(d.px_h * scale) & ~1, 60, 8000000)
            eng.add(sink)
            await asyncio.sleep(2.0)
            eng.keyframe()
            await asyncio.sleep(2.0)
            await eng.stop()
            return sink

        print("       Testing the video engine for 4 seconds. Move a window around now:\n"
              "       a screen that is not changing produces almost no frames, by design.")
        sys.stdout.flush()
        try:
            sink = asyncio.run(probe())
            if sink.cfg is None or sink.keys == 0:
                line("FAIL", "hardware video engine", sink.stop or "started but sent no keyframe; "
                     "run .build/reach-video by hand and read its stderr")
                ok = False
            else:
                line(" ok ", "hardware video engine", "%s %dx%d, %d frames in 4 s (%d keyframes), %d kbps" % (
                    sink.cfg.get("codec"), sink.cfg.get("width"), sink.cfg.get("height"),
                    sink.frames, sink.keys, sink.bytes * 8 // 4000))
                line(" ok " if sink.keys >= 2 else "FAIL", "keyframe on request",
                     "" if sink.keys >= 2 else "the engine ignored the keyframe command")
                ok = ok and sink.keys >= 2
                line(" ok " if sink.cursor else "info", "pointer shape",
                     "" if sink.cursor else "none received; the phone will draw a plain arrow")
        except Exception as e:  # noqa: BLE001
            line("FAIL", "hardware video engine", "%s: %s" % (type(e).__name__, e))
            ok = False

    ts = tailscale_ip()
    line(" ok " if ts else "info", "Tailscale", ts or "not found (needed for smooth video and for use away from home)")
    print("\nResult: %s" % ("all required checks passed" if ok else "something needs fixing (see FAIL lines)"))
    return 0 if ok else 1


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="reach", description="Touch-first remote control for a Mac.")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("serve", help="run the helper (default)")
    s.add_argument("--host", action="append",
                   help="address to listen on; repeatable (default 127.0.0.1)")
    s.add_argument("--tailscale", action="store_true",
                   help="also listen on this Mac's Tailscale address")
    s.add_argument("--port", type=int, default=8787)
    s.add_argument("--backend", choices=("auto", "mac", "mock"), default="auto")
    s.add_argument("--capture", choices=("auto", "display", "windowlist", "sck", "cli"),
                   default="auto", help="macOS capture method for still images")
    s.add_argument("--local-control", choices=("auto", "on", "off"), default="auto",
                   help="let a page opened on this same machine send input. Off on a real Mac "
                        "(it causes a click feedback loop); on for the simulated backend")
    s.add_argument("--no-video", action="store_true",
                   help="never use the hardware video engine; still images only")
    s.set_defaults(fn=cmd_serve)

    d = sub.add_parser("doctor", help="check permissions and capture on this Mac")
    d.add_argument("--input", action="store_true", help="also test pointer and clipboard")
    d.add_argument("--prompt", action="store_true",
                   help="ask macOS to show its permission prompts")
    d.set_defaults(fn=cmd_doctor)

    sub.add_parser("code", help="print the pairing code").set_defaults(fn=cmd_code)
    sub.add_parser("new-code", help="replace the pairing code").set_defaults(fn=cmd_new_code)

    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0].startswith("--") and argv[0] not in ("--version", "-h", "--help"):
        argv = ["serve"] + argv
    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
