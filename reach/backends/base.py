"""Interfaces every backend implements.

Coordinates passed to input methods are GLOBAL display points (the same space
macOS uses for CGEvent locations). The server converts the client's
normalized 0..1 coordinates using Display.x/y/w/h.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import List, Optional, Sequence, Tuple


@dataclass
class Display:
    id: int
    x: float      # origin in global points
    y: float
    w: float      # size in points
    h: float
    px_w: int     # size in pixels
    px_h: int
    main: bool = False

    def public(self) -> dict:
        d = asdict(self)
        return d


class CaptureBackend:
    name = "base"

    def displays(self) -> List[Display]:
        raise NotImplementedError

    def grab_jpeg(self, display_id: int, max_dim: int, quality: float) -> Optional[bytes]:
        """Capture one display and return JPEG bytes, longest side <= max_dim.

        Blocking; the server calls it from a worker thread. The cursor is NOT
        part of the image: the client draws its own pointer.
        """
        raise NotImplementedError

    def close(self) -> None:
        pass


class InputBackend:
    name = "base"

    def cursor(self) -> Tuple[float, float]:
        """Current pointer position in global points."""
        raise NotImplementedError

    def move(self, x: float, y: float, mods: Sequence[str] = ()) -> None:
        raise NotImplementedError

    def button(self, button: str, down: bool, x: float, y: float,
               count: int = 1, mods: Sequence[str] = ()) -> None:
        raise NotImplementedError

    def scroll(self, dx: float, dy: float) -> None:
        """Pixel scroll. Positive dy scrolls up, positive dx scrolls left."""
        raise NotImplementedError

    def key(self, key: str, action: str = "press", mods: Sequence[str] = ()) -> bool:
        """action: press | down | up. Returns False for an unknown key."""
        raise NotImplementedError

    def modifier(self, name: str, down: bool) -> None:
        """Hold or release a modifier key (for Cmd+Tab style sequences)."""
        raise NotImplementedError

    def text(self, s: str) -> None:
        raise NotImplementedError

    def clipboard_get(self) -> str:
        raise NotImplementedError

    def clipboard_set(self, s: str) -> None:
        raise NotImplementedError

    def release_all(self) -> None:
        """Release every held button and modifier. Called when a client leaves."""
        raise NotImplementedError

    def close(self) -> None:
        pass
