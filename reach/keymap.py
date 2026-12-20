"""macOS virtual key codes (US ANSI layout) and modifier flag masks.

Key names are what the client sends in {"t": "key", "k": ...}.
Typed text does NOT go through this table (it is sent as Unicode), so this
only matters for shortcuts such as Cmd+C and for non-printing keys.
"""
from __future__ import annotations

KEYCODES = {
    # letters
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8,
    "v": 9, "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17,
    "o": 31, "u": 32, "i": 34, "p": 35, "l": 37, "j": 38, "k": 40, "n": 45,
    "m": 46,
    # digits
    "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "9": 25, "7": 26,
    "8": 28, "0": 29,
    # punctuation
    "=": 24, "-": 27, "]": 30, "[": 33, "'": 39, ";": 41, "\\": 42, ",": 43,
    "/": 44, ".": 47, "`": 50,
    # non-printing
    "return": 36, "tab": 48, "space": 49, "backspace": 51, "escape": 53,
    "delete": 117, "home": 115, "end": 119, "pageup": 116, "pagedown": 121,
    "left": 123, "right": 124, "down": 125, "up": 126,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97, "f7": 98,
    "f8": 100, "f9": 101, "f10": 109, "f11": 103, "f12": 111,
}

# Characters produced with Shift on a US layout, mapped to their base key.
SHIFTED = {
    "~": "`", "!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6",
    "&": "7", "*": "8", "(": "9", ")": "0", "_": "-", "+": "=", "{": "[",
    "}": "]", "|": "\\", ":": ";", '"': "'", "<": ",", ">": ".", "?": "/",
}

MODIFIER_KEYCODES = {"cmd": 55, "shift": 56, "alt": 58, "ctrl": 59}

# CGEventFlags
FLAG_SHIFT = 1 << 17
FLAG_CTRL = 1 << 18
FLAG_ALT = 1 << 19
FLAG_CMD = 1 << 20

MODIFIER_FLAGS = {
    "cmd": FLAG_CMD,
    "shift": FLAG_SHIFT,
    "alt": FLAG_ALT,
    "ctrl": FLAG_CTRL,
}

MOD_NAMES = tuple(MODIFIER_FLAGS)


def resolve(key: str):
    """Return (keycode, extra_mods) for a key name, or None if unknown."""
    if not isinstance(key, str) or not key:
        return None
    k = key if len(key) == 1 else key.lower()
    if len(k) == 1:
        if k in SHIFTED:
            return KEYCODES[SHIFTED[k]], ("shift",)
        if k.isalpha() and k.isupper():
            low = k.lower()
            if low in KEYCODES:
                return KEYCODES[low], ("shift",)
            return None
        if k == " ":
            return KEYCODES["space"], ()
    if k in KEYCODES:
        return KEYCODES[k], ()
    return None
