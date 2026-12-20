"""Mouse, keyboard and clipboard on macOS via Quartz events.

NOT YET RUN ON A REAL MAC (written on Linux). `python -m reach doctor --input`
moves the pointer in a small square and reads it back to confirm injection.

Needs the Accessibility permission for whichever app is "responsible" for
this process (see mac_capture.py). Without it CGEventPost silently does
nothing.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import os
import subprocess
import time
from typing import Optional, Sequence, Tuple

import Quartz

from ..keymap import MODIFIER_FLAGS, MODIFIER_KEYCODES, KEYCODES, resolve
from .base import InputBackend

_TAP = Quartz.kCGHIDEventTap
_UTF8_ENV = dict(os.environ, LC_ALL="en_US.UTF-8", LANG="en_US.UTF-8")


def accessibility_allowed() -> Optional[bool]:
    """True/False if macOS can tell us, None if the check is unavailable."""
    try:
        path = ctypes.util.find_library("ApplicationServices")
        lib = ctypes.cdll.LoadLibrary(
            path or "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        lib.AXIsProcessTrusted.restype = ctypes.c_bool
        return bool(lib.AXIsProcessTrusted())
    except Exception:
        fn = getattr(Quartz, "CGPreflightPostEventAccess", None)
        if fn is None:
            return None
        try:
            return bool(fn())
        except Exception:
            return None


def request_accessibility() -> None:
    """Ask macOS to show the "allow control" prompt (once per app)."""
    fn = getattr(Quartz, "CGRequestPostEventAccess", None)
    if fn is not None:
        try:
            fn()
        except Exception:
            pass


class MacInput(InputBackend):
    name = "mac"

    def __init__(self) -> None:
        self._src = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)
        self._buttons = set()
        self._held = set()          # modifiers held down with modifier()
        self.char_delay = 0.003     # seconds between typed characters

    # ---- helpers ----------------------------------------------------------

    def _flags(self, mods: Sequence[str] = ()) -> int:
        f = 0
        for m in set(mods) | self._held:
            f |= MODIFIER_FLAGS.get(m, 0)
        return f

    def _post(self, ev) -> None:
        Quartz.CGEventPost(_TAP, ev)

    # ---- pointer ----------------------------------------------------------

    def cursor(self) -> Tuple[float, float]:
        loc = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
        return float(loc.x), float(loc.y)

    def move(self, x, y, mods: Sequence[str] = ()) -> None:
        if "left" in self._buttons:
            etype, btn = Quartz.kCGEventLeftMouseDragged, Quartz.kCGMouseButtonLeft
        elif "right" in self._buttons:
            etype, btn = Quartz.kCGEventRightMouseDragged, Quartz.kCGMouseButtonRight
        else:
            etype, btn = Quartz.kCGEventMouseMoved, Quartz.kCGMouseButtonLeft
        ev = Quartz.CGEventCreateMouseEvent(self._src, etype, (x, y), btn)
        Quartz.CGEventSetFlags(ev, self._flags(mods))
        self._post(ev)

    def button(self, button, down, x, y, count=1, mods: Sequence[str] = ()) -> None:
        if button == "right":
            etype = Quartz.kCGEventRightMouseDown if down else Quartz.kCGEventRightMouseUp
            btn = Quartz.kCGMouseButtonRight
        else:
            button = "left"
            etype = Quartz.kCGEventLeftMouseDown if down else Quartz.kCGEventLeftMouseUp
            btn = Quartz.kCGMouseButtonLeft
        ev = Quartz.CGEventCreateMouseEvent(self._src, etype, (x, y), btn)
        Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGMouseEventClickState, int(count))
        Quartz.CGEventSetFlags(ev, self._flags(mods))
        self._post(ev)
        if down:
            self._buttons.add(button)
        else:
            self._buttons.discard(button)

    def scroll(self, dx, dy) -> None:
        # Pixel units give smooth, trackpad-like scrolling.
        ev = Quartz.CGEventCreateScrollWheelEvent(
            self._src, Quartz.kCGScrollEventUnitPixel, 2, int(round(dy)), int(round(dx)))
        Quartz.CGEventSetFlags(ev, self._flags())
        self._post(ev)

    # ---- keyboard ---------------------------------------------------------

    def _key_event(self, code: int, down: bool, flags: int) -> None:
        ev = Quartz.CGEventCreateKeyboardEvent(self._src, code, down)
        Quartz.CGEventSetFlags(ev, flags)
        self._post(ev)

    def key(self, key, action="press", mods: Sequence[str] = ()) -> bool:
        r = resolve(key)
        if r is None:
            return False
        code, extra = r
        flags = self._flags(tuple(mods) + tuple(extra))
        if action in ("press", "down"):
            self._key_event(code, True, flags)
        if action in ("press", "up"):
            self._key_event(code, False, flags)
        return True

    def modifier(self, name, down) -> None:
        code = MODIFIER_KEYCODES.get(name)
        if code is None:
            return
        if down:
            self._held.add(name)
        else:
            self._held.discard(name)
        self._key_event(code, down, self._flags())

    def text(self, s) -> None:
        for ch in s:
            if ch == "\n":
                self._key_event(KEYCODES["return"], True, 0)
                self._key_event(KEYCODES["return"], False, 0)
            elif ch == "\t":
                self._key_event(KEYCODES["tab"], True, 0)
                self._key_event(KEYCODES["tab"], False, 0)
            elif ch == "\r":
                continue
            else:
                n = len(ch.encode("utf-16-le")) // 2
                for down in (True, False):
                    ev = Quartz.CGEventCreateKeyboardEvent(self._src, 0, down)
                    Quartz.CGEventKeyboardSetUnicodeString(ev, n, ch)
                    Quartz.CGEventSetFlags(ev, 0)   # never inherit a held Cmd
                    self._post(ev)
            if self.char_delay:
                time.sleep(self.char_delay)

    # ---- clipboard --------------------------------------------------------

    def clipboard_get(self) -> str:
        out = subprocess.run(["/usr/bin/pbpaste"], capture_output=True, timeout=5, env=_UTF8_ENV)
        return out.stdout.decode("utf-8", "replace")

    def clipboard_set(self, s) -> None:
        subprocess.run(["/usr/bin/pbcopy"], input=s.encode("utf-8"), timeout=5,
                       env=_UTF8_ENV, check=True)

    # ---- cleanup ----------------------------------------------------------

    def release_all(self) -> None:
        x, y = self.cursor()
        for b in list(self._buttons):
            self.button(b, False, x, y)
        for m in list(self._held):
            self.modifier(m, False)
