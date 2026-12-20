"""Simulated Mac for development and tests on any OS.

Draws a fake desktop with Pillow and records every input event instead of
injecting it. Nothing here touches the real machine.
"""
from __future__ import annotations

import io
import threading
import time
from typing import List, Optional, Sequence, Tuple

from .base import CaptureBackend, Display, InputBackend

W, H = 1440, 900


class MockState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.cursor = (W / 2.0, H / 2.0)
        self.scroll_y = 0.0
        self.scroll_x = 0.0
        self.typed = ""
        self.clipboard = "mock clipboard"
        self.buttons = set()
        self.mods = set()
        self.clicks: List[Tuple[float, float, str, int]] = []
        self.events: List[dict] = []
        self.started = time.time()

    def log(self, **ev) -> None:
        with self.lock:
            ev["i"] = len(self.events)
            self.events.append(ev)
            if len(self.events) > 5000:
                del self.events[:1000]


class MockCapture(CaptureBackend):
    name = "mock"

    def __init__(self, state: MockState) -> None:
        self.state = state
        from PIL import ImageFont
        try:
            self.font = ImageFont.load_default(size=22)
            self.small = ImageFont.load_default(size=15)
        except TypeError:  # very old Pillow
            self.font = ImageFont.load_default()
            self.small = self.font

    def displays(self) -> List[Display]:
        return [
            Display(id=1, x=0, y=0, w=W, h=H, px_w=W, px_h=H, main=True),
            Display(id=2, x=W, y=0, w=1280, h=720, px_w=1280, px_h=720),
        ]

    def grab_jpeg(self, display_id: int, max_dim: int, quality: float) -> Optional[bytes]:
        from PIL import Image
        img = self.render(display_id)
        if img is None:
            return None
        w, h = img.size
        longest = max(w, h)
        if max_dim and longest > max_dim:
            f = max_dim / float(longest)
            img = img.resize((max(1, int(w * f)), max(1, int(h * f))), Image.BILINEAR)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=int(max(10, min(95, quality * 100))))
        return buf.getvalue()

    def render(self, display_id: int):
        """Draw the fake desktop at full size and return it as a PIL image."""
        from PIL import Image, ImageDraw
        s = self.state
        disp = next((d for d in self.displays() if d.id == display_id), None)
        if disp is None:
            return None
        w, h = int(disp.w), int(disp.h)
        img = Image.new("RGB", (w, h), (38, 62, 92) if display_id == 1 else (70, 48, 82))
        d = ImageDraw.Draw(img)
        # menu bar
        d.rectangle([0, 0, w, 28], fill=(232, 232, 236))
        d.text((14, 4), "Mock Mac   File   Edit   View", fill=(20, 20, 24), font=self.small)
        d.text((w - 190, 4), "display %d   t=%ds" % (display_id, int(time.time() - s.started)),
               fill=(20, 20, 24), font=self.small)
        # window with a scrolling list
        wx0, wy0, wx1, wy1 = 80, 80, w - 80, h - 120
        d.rectangle([wx0, wy0, wx1, wy1], fill=(250, 250, 252), outline=(150, 150, 160))
        d.rectangle([wx0, wy0, wx1, wy0 + 34], fill=(222, 222, 228))
        for i, c in enumerate(((255, 95, 86), (255, 189, 46), (39, 201, 63))):
            d.ellipse([wx0 + 14 + i * 22, wy0 + 10, wx0 + 28 + i * 22, wy0 + 24], fill=c)
        with s.lock:
            sy = s.scroll_y
            typed = s.typed
            cur = s.cursor
            clicks = list(s.clicks[-6:])
            mods = sorted(s.mods)
            buttons = sorted(s.buttons)
        row_h = 30
        first = int(sy // row_h)
        off = sy % row_h
        y = wy0 + 44 - off
        i = first
        while y < wy1 - 70:
            if y > wy0 + 36:
                d.text((wx0 + 24, y), "Row %04d  the quick brown fox jumps over the lazy dog" % i,
                       fill=(40, 40, 48), font=self.font)
            y += row_h
            i += 1
        # typed text box
        d.rectangle([wx0 + 16, wy1 - 60, wx1 - 16, wy1 - 14], fill=(255, 255, 255),
                    outline=(90, 130, 220), width=2)
        shown = typed[-90:].replace("\n", "\u21b5 ")
        d.text((wx0 + 26, wy1 - 50), shown + "|", fill=(20, 20, 24), font=self.font)
        # status line
        d.text((80, h - 96), "held: %s %s   scroll_y=%d" % (",".join(mods) or "-",
               ",".join(buttons) or "-", int(sy)), fill=(235, 235, 240), font=self.small)
        # click markers (global -> local)
        for (cx, cy, b, n) in clicks:
            lx, ly = cx - disp.x, cy - disp.y
            col = (255, 80, 80) if b == "left" else (80, 160, 255)
            r = 8 + 5 * n
            d.ellipse([lx - r, ly - r, lx + r, ly + r], outline=col, width=3)
        # where the server thinks the pointer is (the client draws its own arrow)
        lx, ly = cur[0] - disp.x, cur[1] - disp.y
        d.line([lx - 14, ly, lx + 14, ly], fill=(255, 220, 0), width=1)
        d.line([lx, ly - 14, lx, ly + 14], fill=(255, 220, 0), width=1)
        return img


class MockInput(InputBackend):
    name = "mock"

    def __init__(self, state: MockState) -> None:
        self.state = state

    def cursor(self) -> Tuple[float, float]:
        return self.state.cursor

    def move(self, x, y, mods: Sequence[str] = ()) -> None:
        self.state.cursor = (x, y)
        self.state.log(t="move", x=round(x, 1), y=round(y, 1),
                       drag=sorted(self.state.buttons))

    def button(self, button, down, x, y, count=1, mods: Sequence[str] = ()) -> None:
        s = self.state
        s.cursor = (x, y)
        if down:
            s.buttons.add(button)
            s.clicks.append((x, y, button, count))
        else:
            s.buttons.discard(button)
        s.log(t="button", b=button, down=down, x=round(x, 1), y=round(y, 1),
              n=count, mods=sorted(mods))

    def scroll(self, dx, dy) -> None:
        s = self.state
        s.scroll_y = max(0.0, s.scroll_y - dy)
        s.scroll_x -= dx
        s.log(t="scroll", dx=round(dx, 1), dy=round(dy, 1))

    def key(self, key, action="press", mods: Sequence[str] = ()) -> bool:
        from ..keymap import resolve
        if resolve(key) is None:
            self.state.log(t="key_unknown", k=key)
            return False
        s = self.state
        allmods = sorted(set(mods) | s.mods)
        if action in ("press", "down") and not allmods:
            if key == "backspace":
                s.typed = s.typed[:-1]
            elif key == "return":
                s.typed += "\n"
            elif key == "space":
                s.typed += " "
            elif len(key) == 1:
                s.typed += key
        s.log(t="key", k=key, a=action, mods=allmods)
        return True

    def modifier(self, name, down) -> None:
        if down:
            self.state.mods.add(name)
        else:
            self.state.mods.discard(name)
        self.state.log(t="modifier", k=name, down=down)

    def text(self, s) -> None:
        self.state.typed += s
        self.state.log(t="text", s=s)

    def clipboard_get(self) -> str:
        return self.state.clipboard

    def clipboard_set(self, s) -> None:
        self.state.clipboard = s
        self.state.log(t="clip_set", s=s)

    def release_all(self) -> None:
        s = self.state
        had = sorted(s.buttons) + sorted(s.mods)
        s.buttons.clear()
        s.mods.clear()
        s.log(t="release_all", had=had)
