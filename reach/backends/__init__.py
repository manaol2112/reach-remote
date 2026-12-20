"""Backend selection: the real Mac, or a simulated one for development."""
from __future__ import annotations

import sys
from typing import Tuple

from .base import CaptureBackend, Display, InputBackend

__all__ = ["CaptureBackend", "Display", "InputBackend", "create"]


def create(kind: str = "auto", capture_method: str = "auto") -> Tuple[CaptureBackend, InputBackend]:
    if kind == "auto":
        kind = "mac" if sys.platform == "darwin" else "mock"
    if kind == "mac":
        from .mac_capture import MacCapture
        from .mac_input import MacInput
        return MacCapture(capture_method), MacInput()
    if kind == "mock":
        from .mock import MockCapture, MockInput, MockState
        state = MockState()
        return MockCapture(state), MockInput(state)
    raise ValueError("unknown backend %r" % kind)
