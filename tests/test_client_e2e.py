"""End-to-end: the real client in headless Chrome with touch emulation, against
the simulated Mac. Needs `pip install playwright` and a Chrome/Chromium.

    pytest -q tests/test_client_e2e.py

Set REACH_SHOTS=/some/dir to save screenshots of each layout.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

import pytest

pw = pytest.importorskip("playwright.sync_api")

ROOT = os.path.join(os.path.dirname(__file__), "..")
PORT = 8799
BASE = "http://127.0.0.1:%d" % PORT
CODE = "ABCDE23456"
SHOTS = os.environ.get("REACH_SHOTS")


def chrome_path():
    for name in ("google-chrome", "chromium", "chromium-browser"):
        p = shutil.which(name)
        if p:
            return p
    return None


@pytest.fixture(scope="module")
def server():
    cfg = tempfile.mkdtemp(prefix="reach-e2e-")
    with open(os.path.join(cfg, "pairing-code"), "w") as f:
        f.write(CODE + "\n")
    env = dict(os.environ, REACH_CONFIG_DIR=cfg)
    proc = subprocess.Popen([sys.executable, "-m", "reach", "serve", "--backend", "mock",
                             "--port", str(PORT)], cwd=ROOT, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    for _ in range(50):
        try:
            urllib.request.urlopen(BASE + "/healthz", timeout=0.5)
            break
        except Exception:
            time.sleep(0.1)
    else:
        proc.kill()
        raise RuntimeError("server did not start")
    yield proc
    proc.terminate()


@pytest.fixture(scope="module")
def browser(server):
    with pw.sync_playwright() as p:
        exe = chrome_path()
        b = p.chromium.launch(executable_path=exe, args=["--no-sandbox"]) if exe else p.chromium.launch()
        yield b
        b.close()


def events(since=0):
    with urllib.request.urlopen(BASE + "/debug/events?since=%d" % since) as r:
        return json.loads(r.read())


def mark():
    ev = events()["events"]
    return ev[-1]["i"] + 1 if ev else 0


class Phone:
    """A paired, connected page plus raw multi-touch through the DevTools protocol."""

    def __init__(self, browser, w, h, paired=True, video=True):
        self.ctx = browser.new_context(viewport={"width": w, "height": h}, device_scale_factor=3,
                                       is_mobile=True, has_touch=True)
        if not video:        # force the still-image path
            self.ctx.add_init_script(
                "try { if (!localStorage.getItem('reach.settings')) "
                "localStorage.setItem('reach.settings', JSON.stringify({video: 'off'})); } catch (e) {}")
        self.page = self.ctx.new_page()
        self.errors = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.page.on("console", lambda m: self.errors.append(m.text) if m.type == "error" else None)
        self.cdp = self.ctx.new_cdp_session(self.page)
        self.page.goto(BASE + "/")
        if paired:
            self.pair()

    def pair(self, code=CODE):
        self.page.fill("#pairCode", code)
        self.page.click("#pairForm button[type=submit]")
        self.page.wait_for_function("window.__reach.S.connected && window.__reach.S.frame", timeout=8000)

    def js(self, expr):
        return self.page.evaluate(expr)

    def box(self, sel):
        return self.page.locator(sel).bounding_box()

    def touch(self, kind, pts):
        self.cdp.send("Input.dispatchTouchEvent", {
            "type": kind,
            "touchPoints": [{"x": x, "y": y, "id": i, "radiusX": 8, "radiusY": 8, "force": 1}
                            for (x, y, i) in pts]})

    def tap(self, x, y):
        self.touch("touchStart", [(x, y, 0)])
        time.sleep(0.04)
        self.touch("touchEnd", [])

    def drag(self, x0, y0, x1, y1, steps=10, dt=0.012, hold=0.0, release=True):
        self.touch("touchStart", [(x0, y0, 0)])
        if hold:
            time.sleep(hold)
        for i in range(1, steps + 1):
            time.sleep(dt)
            self.touch("touchMove", [(x0 + (x1 - x0) * i / steps, y0 + (y1 - y0) * i / steps, 0)])
        if release:
            self.touch("touchEnd", [])

    def two(self, a0, b0, a1, b1, steps=10, dt=0.012):
        self.touch("touchStart", [(a0[0], a0[1], 0), (b0[0], b0[1], 1)])
        for i in range(1, steps + 1):
            time.sleep(dt)
            f = i / steps
            self.touch("touchMove", [(a0[0] + (a1[0] - a0[0]) * f, a0[1] + (a1[1] - a0[1]) * f, 0),
                                     (b0[0] + (b1[0] - b0[0]) * f, b0[1] + (b1[1] - b0[1]) * f, 1)])
        self.touch("touchEnd", [])

    def shot(self, name):
        if SHOTS:
            time.sleep(0.35)          # let sheet animations finish
            os.makedirs(SHOTS, exist_ok=True)
            self.page.screenshot(path=os.path.join(SHOTS, name + ".png"))

    def close(self):
        self.ctx.close()


def settle(t=0.25):
    time.sleep(t)


def of(kind, since):
    return [e for e in events(since)["events"] if e["t"] == kind]


def test_pairing_wrong_then_right(browser):
    ph = Phone(browser, 390, 780, paired=False, video=False)
    assert ph.page.locator("#pair").is_visible()
    ph.shot("pair")
    ph.page.fill("#pairCode", "ZZZZZ-ZZZZZ")
    ph.page.click("#pairForm button[type=submit]")
    ph.page.wait_for_selector("#pairError:not([hidden])")
    assert "did not match" in ph.page.inner_text("#pairError")
    ph.pair()
    assert not ph.page.locator("#pair").is_visible()
    assert ph.js("document.querySelector('#led').dataset.state") == "on"
    # The code is remembered: a reload connects without asking.
    ph.page.reload()
    ph.page.wait_for_function("window.__reach.S.connected && window.__reach.S.frame", timeout=8000)
    assert not ph.page.locator("#pair").is_visible()
    assert not ph.errors, ph.errors
    ph.close()


@pytest.mark.parametrize("name,w,h,layout", [
    ("folded-portrait", 390, 780, "pad"),
    ("unfolded-portrait", 744, 1000, "pad"),
    ("unfolded-landscape", 1000, 744, "overlay"),
    ("folded-landscape", 780, 390, "overlay"),
])
def test_layouts(browser, name, w, h, layout):
    ph = Phone(browser, w, h)
    settle(0.5)
    assert ph.js("document.querySelector('#app').dataset.layout") == layout
    g = ph.js("window.__reach.geom()")
    # The whole Mac screen is visible and uses the full width or height.
    assert abs(g["rw"] / g["rh"] - 1440 / 900) < 0.01
    assert g["rw"] <= g["sw"] + 0.5 and g["rh"] <= g["sh"] + 0.5
    assert abs(g["rw"] - g["sw"]) < 1 or abs(g["rh"] - g["sh"]) < 1
    # Nothing spills off the phone.
    bar = ph.box("#bar")
    assert bar["y"] + bar["height"] <= h + 0.5 and bar["x"] >= 0 and bar["width"] <= w + 0.5
    ph.shot(name)
    assert not ph.errors, ph.errors
    ph.close()


def test_trackpad_gestures(browser):
    ph = Phone(browser, 390, 780)
    pad = ph.box("#padSurface")
    cx, cy = pad["x"] + pad["width"] / 2, pad["y"] + pad["height"] / 2

    # Drag moves the pointer; nothing is clicked.
    m = mark()
    p0 = ph.js("({x: __reach.S.ptr.x, y: __reach.S.ptr.y})")
    ph.drag(cx - 40, cy, cx + 40, cy + 20)
    settle()
    p1 = ph.js("({x: __reach.S.ptr.x, y: __reach.S.ptr.y})")
    assert p1["x"] > p0["x"] + 0.05 and p1["y"] > p0["y"]
    moves = of("move", m)
    assert moves and not of("button", m)
    assert abs(moves[-1]["x"] - p1["x"] * 1440) < 2 and abs(moves[-1]["y"] - p1["y"] * 900) < 2
    time.sleep(0.4)

    # Tap clicks at the pointer; a second quick tap is a double click.
    m = mark()
    ph.tap(cx, cy)
    time.sleep(0.12)
    ph.tap(cx, cy)
    settle()
    downs = [e for e in of("button", m) if e["down"]]
    assert [e["n"] for e in downs] == [1, 2] and all(e["b"] == "left" for e in downs)
    assert abs(downs[0]["x"] - p1["x"] * 1440) < 2
    time.sleep(0.4)

    # Two-finger tap is a right click.
    m = mark()
    ph.touch("touchStart", [(cx - 30, cy, 0), (cx + 30, cy, 1)])
    time.sleep(0.05)
    ph.touch("touchEnd", [])
    settle()
    downs = [e for e in of("button", m) if e["down"]]
    assert len(downs) == 1 and downs[0]["b"] == "right"

    # Two-finger drag scrolls, then coasts after the fingers lift.
    m = mark()
    y0 = events()["scroll_y"]
    ph.two((cx - 30, cy + 60), (cx + 30, cy + 60), (cx - 30, cy - 60), (cx + 30, cy - 60), steps=8, dt=0.01)
    settle(0.05)
    during = sum(e["dy"] for e in of("scroll", m))
    assert during < -100, "fingers moving up should scroll the page down"
    time.sleep(1.2)
    total = sum(e["dy"] for e in of("scroll", m))
    assert total < during - 30, "expected momentum after release"
    assert events()["scroll_y"] > y0
    assert not of("button", m)

    # Hold, then drag: the Mac sees button down, dragged moves, button up.
    m = mark()
    ph.drag(cx, cy, cx + 50, cy + 10, hold=0.6)
    settle()
    b = of("button", m)
    assert [e["down"] for e in b] == [True, False]
    assert any(e["drag"] == ["left"] for e in of("move", m))

    # Tap, then drag right away, is also a drag.
    time.sleep(0.4)
    m = mark()
    ph.tap(cx, cy)
    time.sleep(0.08)
    ph.drag(cx, cy, cx - 50, cy)
    settle()
    b = of("button", m)
    assert [e["down"] for e in b] == [True, False, True, False]
    assert any(e["drag"] == ["left"] for e in of("move", m))

    # Scroll strip: one finger.
    m = mark()
    s = ph.box("#strip")
    ph.drag(s["x"] + s["width"] / 2, s["y"] + 30, s["x"] + s["width"] / 2, s["y"] + 120)
    settle()
    assert sum(e["dy"] for e in of("scroll", m)) > 50
    assert not ph.errors, ph.errors
    ph.close()


def test_pinch_zoom_requests_a_sharper_picture(browser):
    ph = Phone(browser, 390, 780, video=False)
    assert ph.js("__reach.S.picture") == "jpeg"
    st = ph.box("#stage")
    cx, cy = st["x"] + st["width"] / 2, st["y"] + st["height"] / 2
    # At 1x zoom the phone asks for no more pixels than it can show.
    ph.page.wait_for_function("__reach.S.frameW === 1280", timeout=5000)
    w0 = 1280
    m = mark()
    ph.two((cx - 30, cy), (cx + 30, cy), (cx - 110, cy), (cx + 110, cy), steps=12)
    settle(0.8)
    z = ph.js("__reach.S.view.zoom")
    assert 2.5 < z < 4.5, z
    assert ph.page.locator("#zoomChip").is_visible()
    assert ph.js("__reach.S.frameW") > w0 * 1.1, "zooming in should fetch more pixels"
    assert not of("scroll", m) and not of("button", m), "a pinch must not reach the Mac"
    # Zoomed in, moving the pointer to the edge pans the view to follow it.
    pad = ph.box("#padSurface")
    vx0 = ph.js("__reach.S.view.x")
    ph.drag(pad["x"] + 40, pad["y"] + 60, pad["x"] + 300, pad["y"] + 60, steps=14, dt=0.006)
    settle()
    assert ph.js("__reach.S.view.x") > vx0 + 0.05
    ph.shot("zoomed")
    ph.page.click("#zoomChip")
    assert ph.js("__reach.S.view.zoom") == 1
    assert not ph.errors, ph.errors
    ph.close()


def test_touch_mode(browser):
    ph = Phone(browser, 1000, 744)
    ph.page.click('[data-tool="mode"]')
    assert ph.js("__reach.S.set.mode") == "touch"
    g = ph.js("__reach.geom()")
    st = ph.box("#stage")
    tx = st["x"] + g["x0"] + 0.25 * g["rw"]
    ty = st["y"] + g["y0"] + 0.5 * g["rh"]

    m = mark()
    ph.tap(tx, ty)
    settle()
    downs = [e for e in of("button", m) if e["down"]]
    assert len(downs) == 1 and abs(downs[0]["x"] - 360) < 3 and abs(downs[0]["y"] - 450) < 3
    time.sleep(0.4)

    # Drag scrolls, with the content following the finger 1:1.
    m = mark()
    ph.drag(tx, ty + 100, tx, ty, steps=10, dt=0.03)
    settle(0.1)
    first = sum(e["dy"] for e in of("scroll", m)[:8])
    assert first < 0
    k = 1440 / g["rw"]
    time.sleep(1.2)
    assert not of("button", m)

    # Hold is a right click where the finger is.
    m = mark()
    ph.touch("touchStart", [(tx + 200, ty, 0)])
    time.sleep(0.6)
    ph.touch("touchEnd", [])
    settle()
    downs = [e for e in of("button", m) if e["down"]]
    assert len(downs) == 1 and downs[0]["b"] == "right"
    assert abs(downs[0]["x"] - (360 + 200 * k)) < 4
    ph.shot("touch-mode")
    assert not ph.errors, ph.errors
    ph.close()


def test_keys_typing_and_sheets(browser):
    ph = Phone(browser, 744, 1000)

    # Key bar.
    m = mark()
    ph.page.locator('.key[data-key="escape"]').tap()
    settle()
    assert [e["k"] for e in of("key", m)] == ["escape"]

    # command latches for one key, typed from the phone keyboard.
    m = mark()
    ph.page.locator('.key[data-mod="cmd"]').tap()
    assert ph.js("__reach.S.mods.cmd") == "once"
    ph.page.click('[data-tool="keyboard"]')
    assert ph.js("document.activeElement.id") == "kb"
    ph.page.keyboard.type("c")
    settle()
    k = of("key", m)
    assert k[-1]["k"] == "c" and k[-1]["mods"] == ["cmd"]
    assert ph.js("__reach.S.mods.cmd") == "off"

    # Live typing, return and backspace.
    m = mark()
    ph.page.keyboard.type("Hi there")
    ph.page.keyboard.press("Enter")
    ph.page.keyboard.press("Backspace")
    ph.page.keyboard.press("ArrowLeft")
    settle()
    assert "".join(e["s"] for e in of("text", m)) == "Hi there"
    assert [e["k"] for e in of("key", m)] == ["return", "backspace", "left"]
    assert ph.js("document.querySelector('#kb').value") == "\u200b"

    # Tapping a key on the deck keeps the phone keyboard open.
    ph.page.locator('.key[data-key="tab"]').tap()
    assert ph.js("document.activeElement.id") == "kb"
    ph.page.click('[data-tool="keyboard"]')
    assert ph.js("document.activeElement.id") != "kb"

    # Holding an arrow repeats it.
    m = mark()
    b = ph.box('.key[data-key="down"]')
    ph.touch("touchStart", [(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2, 0)])
    time.sleep(0.9)
    ph.touch("touchEnd", [])
    settle()
    assert len([e for e in of("key", m) if e["k"] == "down"]) >= 4

    # Type sheet.
    m = mark()
    ph.page.click('[data-tool="type"]')
    ph.page.fill("#compose", "Meeting moved to 3pm \u2014 see you there")
    ph.shot("type-sheet")
    ph.page.click("#composeSendReturn")
    settle()
    assert of("text", m)[-1]["s"] == "Meeting moved to 3pm \u2014 see you there\n"
    assert ph.js("document.querySelector('#compose').value") == ""
    ph.page.fill("#compose", "pasted text")
    ph.page.click("#composePaste")
    settle()
    assert events()["clipboard"] == "pasted text"
    assert of("key", m)[-1]["k"] == "v" and of("key", m)[-1]["mods"] == ["cmd"]
    ph.page.click("#sheet-type [data-close]")

    # Shortcuts, including the app switcher that holds command.
    m = mark()
    ph.page.click('[data-tool="shortcuts"]')
    ph.shot("shortcuts-sheet")
    ph.page.click("#shortcutGrid button:has-text('Copy')")
    settle()
    assert of("key", m)[-1]["k"] == "c" and of("key", m)[-1]["mods"] == ["cmd"]
    ph.page.click('[data-tool="shortcuts"]')
    ph.page.click("#shortcutGrid button:has-text('Switch apps')")
    ph.page.click('#switcher [data-sw="next"]')
    ph.page.click('#switcher [data-sw="prev"]')
    ph.shot("switcher")
    ph.page.click('#switcher [data-sw="open"]')
    settle()
    mods = of("modifier", m)
    assert [(e["k"], e["down"]) for e in mods] == [("cmd", True), ("cmd", False)]
    tabs = [e for e in of("key", m) if e["k"] == "tab"]
    assert [e["mods"] for e in tabs] == [["cmd"], ["cmd"], ["cmd", "shift"]]

    # Clipboard both ways.
    ph.page.click('[data-tool="clip"]')
    ph.page.wait_for_function("document.querySelector('#clipMac').value === 'pasted text'")
    ph.page.fill("#clipPhone", "from the phone")
    ph.page.click("#clipSet")
    settle()
    assert events()["clipboard"] == "from the phone"
    ph.shot("clipboard-sheet")
    ph.page.click("#sheet-clip [data-close]")

    # Settings: second display.
    ph.page.click('[data-tool="settings"]')
    ph.shot("settings-sheet")
    ph.page.click("#setDisplay button:has-text('Display 2')")
    ph.page.wait_for_function("__reach.S.frame && Math.abs(__reach.S.frameW / __reach.S.frameH - 1280/720) < 0.01", timeout=5000)
    ph.page.click("#setDisplay button:has-text('Main')")
    ph.page.click("#sheet-settings [data-close]")
    assert not ph.errors, ph.errors
    ph.close()


def test_leaving_releases_held_keys_and_reconnects(browser):
    ph = Phone(browser, 390, 780)
    m = mark()
    ph.page.click('[data-tool="shortcuts"]')
    ph.page.click("#shortcutGrid button:has-text('Switch apps')")
    settle()
    ph.close()                                # phone goes away with command held
    time.sleep(0.6)
    rel = of("release_all", m)
    assert rel and "cmd" in rel[-1]["had"]


def get(path):
    with urllib.request.urlopen(BASE + path) as r:
        return json.loads(r.read())


def pixel(ph, nx, ny):
    """Colour of the canvas at a point given as a fraction of the Mac's screen."""
    return ph.js("""(() => {
      const g = __reach.geom(), d = __reach.S.dpr, c = document.querySelector('#screen');
      const x = Math.round((g.x0 + %f * g.rw) * d), y = Math.round((g.y0 + %f * g.rh) * d);
      return Array.from(c.getContext('2d').getImageData(x, y, 1, 1).data);
    })()""" % (nx, ny))


def test_hardware_video(browser):
    ph = Phone(browser, 390, 780)
    assert ph.js("__reach.S.videoFamilies") == ["h264"]
    ph.page.wait_for_function("__reach.S.picture === 'video' && __reach.S.frameW === 1440", timeout=8000)
    assert ph.js("__reach.S.frameH") == 900
    assert ph.js("__reach.S.frame.constructor.name") == "VideoFrame"
    assert ph.js("__reach.V.dec.state") == "configured"

    # Frames keep flowing and are acknowledged.
    ph.page.wait_for_function("__reach.S.fps >= 5", timeout=6000)
    time.sleep(1.0)
    sess = get("/debug/events")["sessions"][0]
    assert sess["mode"] == "video"
    assert 0 <= sess["vseq"] - sess["vacked"] <= 6, sess
    assert sess["ack_delay"] < 150 and sess["queue"] <= 2, sess

    # The decoded picture is really on the canvas: white window body, dark blue desktop.
    r, g, b, _ = pixel(ph, 0.8, 0.3)
    assert min(r, g, b) > 225, (r, g, b)
    r, g, b, _ = pixel(ph, 0.02, 0.5)
    assert b > r + 30 and b < 140, (r, g, b)

    # The Mac's own pointer shape replaces the built-in arrow.
    ph.page.wait_for_function("__reach.S.cursorImg !== null")
    pad = ph.box("#padSurface")
    ph.drag(pad["x"] + 100, pad["y"] + 100, pad["x"] + 180, pad["y"] + 130)
    settle()
    # Sample just beside the hot spot, clear of the simulated Mac's own crosshair.
    r, g, b, _ = ph.js("""(() => {
      const g = __reach.geom(), S = __reach.S, d = S.dpr, c = document.querySelector('#screen');
      const x = Math.round((g.x0 + S.ptr.x * g.rw + 5) * d), y = Math.round((g.y0 + S.ptr.y * g.rh + 3) * d);
      return Array.from(c.getContext('2d').getImageData(x, y, 1, 1).data);
    })()""")
    assert b > r + 25, "expected the blue test pointer beside the pointer position, got %s" % ((r, g, b),)

    # Input still lands, and the picture reflects it.
    m = mark()
    ph.tap(pad["x"] + 100, pad["y"] + 100)
    settle()
    assert [e["n"] for e in of("button", m) if e["down"]] == [1]

    # Zooming magnifies the same stream; it does not restart the encoder.
    cfg = ph.js("__reach.V.cfg")
    st = ph.box("#stage")
    cx, cy = st["x"] + st["width"] / 2, st["y"] + st["height"] / 2
    ph.two((cx - 30, cy), (cx + 30, cy), (cx - 100, cy), (cx + 100, cy), steps=10)
    settle(0.6)
    assert ph.js("__reach.S.view.zoom") > 2
    assert ph.js("__reach.V.cfg") == cfg and ph.js("__reach.S.frameW") == 1440
    ph.page.click("#zoomChip")
    ph.shot("video-mode")

    # Another display: new stream size.
    ph.page.click('[data-tool="settings"]')
    assert ph.page.locator("#videoField").is_visible()
    assert "Hardware video" in ph.page.inner_text("#stats")
    ph.shot("settings-video")
    ph.page.click("#setDisplay button:has-text('Display 2')")
    ph.page.wait_for_function("__reach.S.frameW === 1280 && __reach.S.frameH === 720", timeout=6000)
    ph.page.click("#setDisplay button:has-text('Main')")
    ph.page.wait_for_function("__reach.S.frameW === 1440", timeout=6000)

    # Turning smooth video off renegotiates to still images, and back.
    ph.page.click("#setVideo button:has-text('Still images')")
    ph.page.wait_for_function("__reach.S.connected && __reach.S.picture === 'jpeg' && __reach.S.frame "
                              "&& __reach.S.frame.constructor.name === 'ImageBitmap'", timeout=8000)
    assert get("/debug/events")["sessions"][0]["mode"] == "jpeg"
    ph.page.click("#setVideo button:has-text('Smooth video')")
    ph.page.wait_for_function("__reach.S.picture === 'video' && __reach.S.frame "
                              "&& __reach.S.frame.constructor.name === 'VideoFrame'", timeout=8000)
    ph.page.click("#sheet-settings [data-close]")

    # If the Mac's encoder dies, the phone carries on with still images.
    get("/debug/crash-video")
    ph.page.wait_for_function("__reach.S.picture === 'jpeg' && __reach.S.frame.constructor.name === 'ImageBitmap'",
                              timeout=8000)
    assert "still images" in ph.page.inner_text("#toast")
    assert get("/debug/events")["sessions"][0]["mode"] == "jpeg"
    assert not ph.errors, ph.errors
    ph.close()


def test_a_broken_stream_recovers_then_gives_up_gracefully(browser):
    ph = Phone(browser, 390, 780)
    ph.page.wait_for_function("__reach.S.picture === 'video' && __reach.S.frameW === 1440", timeout=8000)

    # One corrupt frame: the phone resets its decoder, asks for a keyframe, and video continues.
    kf0 = get("/debug/events")["keyframes"]
    get("/debug/corrupt-video?n=1")
    deadline = time.time() + 6
    while time.time() < deadline and get("/debug/events")["keyframes"] == kf0:
        time.sleep(0.1)
    assert get("/debug/events")["keyframes"] > kf0, "the phone never asked for a keyframe"
    n = ph.js("__reach.S.frames + __reach.S.fps")
    ph.page.wait_for_function("__reach.V.errors === 0 && __reach.V.dec && __reach.V.dec.state === 'configured'",
                              timeout=6000)
    time.sleep(1.2)
    assert ph.js("__reach.S.picture") == "video"
    assert ph.js("__reach.S.fps") >= 3, "video should be playing again"

    # A stream that never decodes: after three tries the phone switches to still images.
    get("/debug/corrupt-video?n=-1")
    ph.page.wait_for_function("__reach.S.picture === 'jpeg' && __reach.S.frame "
                              "&& __reach.S.frame.constructor.name === 'ImageBitmap'", timeout=10000)
    assert "Using still images" in ph.page.inner_text("#toast")
    assert get("/debug/events")["sessions"][0]["mode"] == "jpeg"
    get("/debug/corrupt-video?n=0")
    ph.close()


def test_opened_on_the_mac_itself_it_can_only_view(browser):
    """Regression: on a real Mac a locally opened page clicked itself forever."""
    cfg = tempfile.mkdtemp(prefix="reach-e2e-local-")
    with open(os.path.join(cfg, "pairing-code"), "w") as f:
        f.write(CODE + "\n")
    port = PORT + 1
    proc = subprocess.Popen([sys.executable, "-m", "reach", "serve", "--backend", "mock",
                             "--port", str(port), "--local-control", "off"], cwd=ROOT,
                            env=dict(os.environ, REACH_CONFIG_DIR=cfg),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    base = "http://127.0.0.1:%d" % port
    try:
        for _ in range(50):
            try:
                urllib.request.urlopen(base + "/healthz", timeout=0.5)
                break
            except Exception:
                time.sleep(0.1)
        ctx = browser.new_context(viewport={"width": 1280, "height": 800})   # a desktop browser with a mouse
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(base + "/")
        page.fill("#pairCode", CODE)
        page.click("#pairForm button[type=submit]")
        page.wait_for_function("window.__reach.S.connected && window.__reach.S.frame", timeout=8000)
        assert page.evaluate("__reach.S.viewOnly") is True
        assert page.locator("#viewOnly").is_visible()
        assert "Viewing only" in page.inner_text("#viewOnly")

        # The picture still arrives; clicks, drags, the wheel and keys send nothing.
        box = page.locator("#stage").bounding_box()
        cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        for _ in range(3):
            page.mouse.click(cx, cy)
        page.mouse.move(cx, cy)
        page.mouse.down()
        page.mouse.move(cx + 80, cy + 40, steps=5)
        page.mouse.up()
        page.mouse.wheel(0, 300)
        page.locator('.key[data-key="return"]').click()
        page.click('[data-tool="shortcuts"]')
        page.click("#shortcutGrid button:has-text('Quit app')")
        time.sleep(0.5)
        with urllib.request.urlopen(base + "/debug/events") as r:
            ev = json.loads(r.read())["events"]
        assert ev == [], ev
        if SHOTS:
            page.keyboard.press("Escape")
            page.screenshot(path=os.path.join(SHOTS, "view-only.png"))
        assert not errors, errors
        ctx.close()
    finally:
        proc.terminate()
