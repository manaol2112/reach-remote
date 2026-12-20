"""Screen capture on macOS.

NOT YET RUN ON A REAL MAC (written on Linux). `python -m reach doctor`
exercises every method below and reports which ones work on this machine.

Methods, tried in this order when method="auto":

  display     CGDisplayCreateImage            fast, deprecated since macOS 14
  windowlist  CGWindowListCreateImage         fast, deprecated since macOS 14
  sck         SCScreenshotManager (macOS 14+) the supported API; needs
                                              pyobjc-framework-ScreenCaptureKit
  cli         /usr/sbin/screencapture         slow (a few fps) but always there

All of them need the Screen Recording permission for whichever app is
"responsible" for this process (Terminal/iTerm when run by hand, the Python
binary itself when run from launchd). Without it macOS returns only the
wallpaper and menu bar, with no error.

The pointer is never in the image; the client draws its own.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import threading
from typing import List, Optional

import objc
import Quartz
from Foundation import NSMutableData, NSURL

from .base import CaptureBackend, Display

METHODS = ("display", "windowlist", "sck", "cli")


def screen_recording_allowed() -> Optional[bool]:
    """True/False if macOS can tell us, None if the check is unavailable."""
    fn = getattr(Quartz, "CGPreflightScreenCaptureAccess", None)
    if fn is None:
        return None
    try:
        return bool(fn())
    except Exception:
        return None


def request_screen_recording() -> None:
    """Ask macOS to show the Screen Recording prompt (once per app)."""
    fn = getattr(Quartz, "CGRequestScreenCaptureAccess", None)
    if fn is not None:
        try:
            fn()
        except Exception:
            pass


class MacCapture(CaptureBackend):
    name = "mac"

    def __init__(self, method: str = "auto") -> None:
        self._sck_lock = threading.Lock()
        self._sck_displays = {}
        self._tmpdir = tempfile.mkdtemp(prefix="reach-")
        self.method = method
        if method == "auto":
            self.method = self._pick()

    # ---- displays ---------------------------------------------------------

    def displays(self) -> List[Display]:
        err, ids, count = Quartz.CGGetActiveDisplayList(16, None, None)
        if err != 0:
            raise RuntimeError("CGGetActiveDisplayList failed: %s" % err)
        main = Quartz.CGMainDisplayID()
        out = []
        for did in list(ids)[:count]:
            b = Quartz.CGDisplayBounds(did)
            px_w = px_h = 0
            try:
                mode = Quartz.CGDisplayCopyDisplayMode(did)
                px_w = int(Quartz.CGDisplayModeGetPixelWidth(mode))
                px_h = int(Quartz.CGDisplayModeGetPixelHeight(mode))
            except Exception:
                pass
            if not px_w or not px_h:
                px_w, px_h = int(b.size.width), int(b.size.height)
            out.append(Display(id=int(did), x=float(b.origin.x), y=float(b.origin.y),
                               w=float(b.size.width), h=float(b.size.height),
                               px_w=px_w, px_h=px_h, main=(did == main)))
        out.sort(key=lambda d: (not d.main, d.x, d.y))
        return out

    # ---- method selection -------------------------------------------------

    def _pick(self) -> str:
        did = Quartz.CGMainDisplayID()
        for m in METHODS:
            try:
                if self._image(did, m) is not None:
                    return m
            except Exception:
                continue
        return "cli"

    def probe(self, method: str, display_id: Optional[int] = None):
        """Used by doctor: returns (ok, detail)."""
        did = display_id or Quartz.CGMainDisplayID()
        try:
            with objc.autorelease_pool():
                img = self._image(did, method)
                if img is None:
                    return False, "returned no image"
                w = Quartz.CGImageGetWidth(img)
                h = Quartz.CGImageGetHeight(img)
                return True, "%dx%d px" % (w, h)
        except Exception as e:  # noqa: BLE001
            return False, "%s: %s" % (type(e).__name__, e)

    # ---- capture ----------------------------------------------------------

    def _image(self, did: int, method: str):
        if method == "display":
            return Quartz.CGDisplayCreateImage(did)
        if method == "windowlist":
            return Quartz.CGWindowListCreateImage(
                Quartz.CGDisplayBounds(did),
                Quartz.kCGWindowListOptionOnScreenOnly,
                Quartz.kCGNullWindowID,
                Quartz.kCGWindowImageDefault,
            )
        if method == "sck":
            return self._image_sck(did)
        if method == "cli":
            return self._image_cli(did)
        raise ValueError("unknown capture method %r" % method)

    def _image_sck(self, did: int):
        import ScreenCaptureKit as SCK  # optional dependency

        with self._sck_lock:
            disp = self._sck_displays.get(did)
            if disp is None:
                done = threading.Event()
                box = {}

                def got(content, error):
                    box["content"], box["error"] = content, error
                    done.set()

                SCK.SCShareableContent.getShareableContentWithCompletionHandler_(got)
                if not done.wait(5.0) or box.get("content") is None:
                    raise RuntimeError("SCShareableContent failed: %s" % box.get("error"))
                for d in box["content"].displays():
                    self._sck_displays[int(d.displayID())] = d
                disp = self._sck_displays.get(did)
                if disp is None:
                    raise RuntimeError("display %s not shareable" % did)

        filt = SCK.SCContentFilter.alloc().initWithDisplay_excludingWindows_(disp, [])
        cfg = SCK.SCStreamConfiguration.alloc().init()
        mode = Quartz.CGDisplayCopyDisplayMode(did)
        cfg.setWidth_(int(Quartz.CGDisplayModeGetPixelWidth(mode)))
        cfg.setHeight_(int(Quartz.CGDisplayModeGetPixelHeight(mode)))
        cfg.setShowsCursor_(False)

        done = threading.Event()
        box = {}

        def shot(image, error):
            box["image"], box["error"] = image, error
            done.set()

        SCK.SCScreenshotManager.captureImageWithFilter_configuration_completionHandler_(
            filt, cfg, shot)
        if not done.wait(3.0):
            raise RuntimeError("SCScreenshotManager timed out")
        if box.get("image") is None:
            self._sck_displays.pop(did, None)
            raise RuntimeError("SCScreenshotManager failed: %s" % box.get("error"))
        return box["image"]

    def _image_cli(self, did: int):
        ids = [d.id for d in self.displays()]
        index = ids.index(did) + 1 if did in ids else 1
        path = os.path.join(self._tmpdir, "shot-%d.jpg" % threading.get_ident())
        subprocess.run(["/usr/sbin/screencapture", "-x", "-t", "jpg", "-D", str(index), path],
                       check=True, timeout=10)
        src = Quartz.CGImageSourceCreateWithURL(NSURL.fileURLWithPath_(path), None)
        if src is None:
            return None
        return Quartz.CGImageSourceCreateImageAtIndex(src, 0, None)

    def grab_jpeg(self, display_id: int, max_dim: int, quality: float) -> Optional[bytes]:
        with objc.autorelease_pool():
            img = self._image(display_id, self.method)
            if img is None:
                return None
            data = NSMutableData.data()
            dest = Quartz.CGImageDestinationCreateWithData(data, "public.jpeg", 1, None)
            if dest is None:
                return None
            props = {Quartz.kCGImageDestinationLossyCompressionQuality: float(quality)}
            max_key = getattr(Quartz, "kCGImageDestinationImageMaxPixelSize", None)
            if max_dim and max_key is not None:
                props[max_key] = int(max_dim)
            Quartz.CGImageDestinationAddImage(dest, img, props)
            if not Quartz.CGImageDestinationFinalize(dest):
                return None
            return bytes(data)

    def close(self) -> None:
        try:
            for f in os.listdir(self._tmpdir):
                os.unlink(os.path.join(self._tmpdir, f))
            os.rmdir(self._tmpdir)
        except OSError:
            pass
