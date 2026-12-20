"""HTTP + WebSocket server.

Protocol (one WebSocket at /ws):

  client -> server (JSON text)
    {"t":"hello","code":"ABCDE-FGHJK"}            must be the first message
    {"t":"view","display":id,"max_dim":n,"quality":0..1,"fps":n}
    {"t":"ack","seq":n}                           frame was decoded
    {"t":"move","x":0..1,"y":0..1}                pointer, normalized to the display
    {"t":"down"|"up","b":"left"|"right","x","y","n":clicks,"mods":[...]}
    {"t":"click","b","x","y","n","mods"}          down + up
    {"t":"scroll","dx":px,"dy":px}                +dy scrolls up, +dx scrolls left
    {"t":"key","k":"return"|"c"|...,"a":"press"|"down"|"up","mods":[...]}
    {"t":"mod","k":"cmd"|"alt"|"ctrl"|"shift","down":bool}   hold a modifier
    {"t":"text","s":"..."}                        type Unicode text
    {"t":"paste","s":"..."}                       set Mac clipboard, then Cmd+V
    {"t":"clip_get"} / {"t":"clip_set","s":"..."}
    {"t":"ping","ts":n}

  server -> client
    JSON: welcome, denied, cursor, clip, pong, error
    binary frame: <u8 type=1><u32 seq><u16 cx><u16 cy><u8 flags> + JPEG
      cx, cy: pointer position, 0..65535 across the display
      flags bit0: pointer is on this display

Flow control: at most MAX_INFLIGHT frames are un-acked, so a slow link lowers
the frame rate instead of building latency.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import struct
import subprocess
import sys
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

from aiohttp import WSMsgType, web

from . import __version__, config
from .backends import CaptureBackend, Display, InputBackend
from .keymap import MOD_NAMES

log = logging.getLogger("reach")

STATIC = Path(__file__).parent / "static"
MAX_INFLIGHT = 2
IDLE_INTERVAL = 0.25          # seconds between captures when nothing changes
ACTIVE_WINDOW = 1.5           # stay at full rate this long after input/change
MAX_TEXT = 20000
FRAME_HEADER = struct.Struct("<BIHHB")
CLOSE_DENIED = 4401
CLOSE_LOCKED = 4429


def _num(v, default, lo, hi):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    if f != f:  # NaN
        return default
    return min(hi, max(lo, f))


def _mods(v):
    if not isinstance(v, (list, tuple)):
        return ()
    return tuple(m for m in v if m in MOD_NAMES)


class KeepAwake:
    """Hold the display awake while someone is connected (macOS only)."""

    def __init__(self) -> None:
        self.proc: Optional[subprocess.Popen] = None
        self.enabled = sys.platform == "darwin"

    def start(self) -> None:
        if not self.enabled or self.proc is not None:
            return
        try:
            subprocess.Popen(["/usr/bin/caffeinate", "-u", "-t", "2"])   # wake the display
            self.proc = subprocess.Popen(["/usr/bin/caffeinate", "-d", "-i"])
        except OSError as e:
            log.warning("caffeinate unavailable: %s", e)

    def stop(self) -> None:
        if self.proc is not None:
            self.proc.terminate()
            self.proc = None


class Session:
    def __init__(self, ws: web.WebSocketResponse, display: Display) -> None:
        self.ws = ws
        self.display = display
        self.max_dim = 1600
        self.quality = 0.6
        self.fps = 20.0
        self.seq = 0
        self.inflight = 0
        self.ack = asyncio.Event()
        self.wake = asyncio.Event()
        self.force = True
        self.last_input = 0.0
        self.last_ack = time.monotonic()


class Server:
    def __init__(self, capture: CaptureBackend, inp: InputBackend, code: str,
                 debug: bool = False) -> None:
        self.capture = capture
        self.inp = inp
        self.code = config.normalize(code)
        self.debug = debug
        self.sessions = set()
        self.fail_times = []
        self.awake = KeepAwake()
        # One thread each: input stays ordered, capture never blocks input.
        self.input_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="reach-input")
        self.capture_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="reach-capture")

    # ---- app --------------------------------------------------------------

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/", self.index)
        app.router.add_get("/ws", self.ws_handler)
        app.router.add_get("/healthz", self.health)
        if self.debug:
            app.router.add_get("/debug/events", self.debug_events)
        app.router.add_get("/{name}", self.static_file)
        app.on_shutdown.append(self._shutdown)
        return app

    async def _shutdown(self, app) -> None:
        for s in list(self.sessions):
            await s.ws.close()
        self.awake.stop()
        self.input_pool.shutdown(wait=False)
        self.capture_pool.shutdown(wait=False)
        self.capture.close()
        self.inp.close()

    @staticmethod
    def _file(path: Path) -> web.StreamResponse:
        resp = web.FileResponse(path)
        if path.suffix == ".webmanifest":
            resp.content_type = "application/manifest+json"
        resp.headers["Cache-Control"] = "no-cache"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        return resp

    async def index(self, request: web.Request) -> web.StreamResponse:
        return self._file(STATIC / "index.html")

    async def static_file(self, request: web.Request) -> web.StreamResponse:
        name = request.match_info["name"]
        path = STATIC / name
        # Flat directory only: no separators, no dotfiles, must exist.
        if "/" in name or "\\" in name or name.startswith(".") or not path.is_file():
            raise web.HTTPNotFound()
        return self._file(path)

    async def health(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "version": __version__})

    async def debug_events(self, request: web.Request) -> web.Response:
        state = getattr(self.inp, "state", None)
        if state is None:
            raise web.HTTPNotFound()
        since = int(_num(request.query.get("since"), 0, 0, 1e9))
        with state.lock:
            evs = [e for e in state.events if e["i"] >= since]
        return web.json_response({"events": evs, "typed": state.typed,
                                  "clipboard": state.clipboard,
                                  "scroll_y": state.scroll_y,
                                  "cursor": list(state.cursor)})

    # ---- auth -------------------------------------------------------------

    def _locked(self) -> bool:
        now = time.monotonic()
        self.fail_times = [t for t in self.fail_times if now - t < 60]
        return len(self.fail_times) >= 5

    def _check_code(self, given) -> bool:
        ok = hmac.compare_digest(config.normalize(given or "").encode(), self.code.encode())
        if not ok:
            self.fail_times.append(time.monotonic())
        return ok

    # ---- websocket --------------------------------------------------------

    async def ws_handler(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=256 * 1024)
        await ws.prepare(request)

        async def refuse(reason: str, code: int) -> web.WebSocketResponse:
            try:
                await ws.send_json({"t": "denied", "reason": reason})
            except (ConnectionError, RuntimeError):
                pass
            await ws.close(code=code)
            return ws

        if self._locked():
            return await refuse("locked", CLOSE_LOCKED)
        try:
            first = await ws.receive(timeout=10)
            hello = json.loads(first.data) if first.type == WSMsgType.TEXT else {}
        except (asyncio.TimeoutError, ValueError):
            hello = {}
        if not isinstance(hello, dict) or hello.get("t") != "hello" \
                or not self._check_code(hello.get("code")):
            log.warning("pairing refused from %s", request.remote)
            return await refuse("code", CLOSE_DENIED)

        loop = asyncio.get_running_loop()
        displays = await loop.run_in_executor(self.capture_pool, self.capture.displays)
        if not displays:
            await ws.send_json({"t": "error", "msg": "No display found on the Mac."})
            await ws.close()
            return ws
        sess = Session(ws, displays[0])
        self.sessions.add(sess)
        self.awake.start()
        log.info("client connected from %s (%d active)", request.remote, len(self.sessions))
        await ws.send_json({
            "t": "welcome", "version": __version__,
            "backend": self.capture.name,
            "method": getattr(self.capture, "method", None),
            "display": sess.display.id,
            "displays": [d.public() for d in displays],
        })

        stream = asyncio.ensure_future(self._stream(sess))
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    m = json.loads(msg.data)
                except ValueError:
                    continue
                if isinstance(m, dict):
                    try:
                        await self._handle(sess, m, displays)
                    except Exception:  # noqa: BLE001
                        log.exception("error handling %r", m.get("t"))
        finally:
            stream.cancel()
            self.sessions.discard(sess)
            self._input(self.inp.release_all)
            if not self.sessions:
                self.awake.stop()
            log.info("client left (%d active)", len(self.sessions))
        return ws

    def _input(self, fn, *args) -> None:
        fut = self.input_pool.submit(fn, *args)

        def done(f):
            e = f.exception()
            if e is not None:
                log.error("input call %s failed: %s", getattr(fn, "__name__", fn), e)

        fut.add_done_callback(done)

    @staticmethod
    def _point(d: Display, m: dict):
        nx = _num(m.get("x"), 0.5, 0.0, 1.0)
        ny = _num(m.get("y"), 0.5, 0.0, 1.0)
        return (d.x + min(nx * d.w, d.w - 1), d.y + min(ny * d.h, d.h - 1))

    async def _handle(self, sess: Session, m: dict, displays) -> None:
        t = m.get("t")
        d = sess.display
        inp = self.inp

        if t == "ack":
            sess.inflight = max(0, sess.inflight - 1)
            sess.last_ack = time.monotonic()
            sess.ack.set()
            return
        if t == "ping":
            await sess.ws.send_json({"t": "pong", "ts": m.get("ts")})
            return
        if t == "view":
            want = m.get("display")
            for cand in displays:
                if cand.id == want:
                    sess.display = cand
            sess.max_dim = int(_num(m.get("max_dim"), sess.max_dim, 320, 6016))
            sess.quality = _num(m.get("quality"), sess.quality, 0.2, 0.95)
            sess.fps = _num(m.get("fps"), sess.fps, 2, 60)
            sess.force = True
            sess.wake.set()
            return
        if t == "clip_get":
            loop = asyncio.get_running_loop()
            s = await loop.run_in_executor(self.input_pool, inp.clipboard_get)
            await sess.ws.send_json({"t": "clip", "s": s[:200000]})
            return

        # Everything below is input: wake the stream so the result shows up fast.
        sess.last_input = time.monotonic()
        sess.wake.set()

        if t == "move":
            x, y = self._point(d, m)
            self._input(inp.move, x, y, _mods(m.get("mods")))
        elif t in ("down", "up"):
            x, y = self._point(d, m)
            b = "right" if m.get("b") == "right" else "left"
            self._input(inp.button, b, t == "down", x, y,
                        int(_num(m.get("n"), 1, 1, 3)), _mods(m.get("mods")))
        elif t == "click":
            x, y = self._point(d, m)
            b = "right" if m.get("b") == "right" else "left"
            n = int(_num(m.get("n"), 1, 1, 3))
            mods = _mods(m.get("mods"))
            self._input(inp.button, b, True, x, y, n, mods)
            self._input(inp.button, b, False, x, y, n, mods)
        elif t == "scroll":
            dx = _num(m.get("dx"), 0, -4000, 4000)
            dy = _num(m.get("dy"), 0, -4000, 4000)
            if dx or dy:
                self._input(inp.scroll, dx, dy)
        elif t == "key":
            a = m.get("a") if m.get("a") in ("press", "down", "up") else "press"
            k = m.get("k")
            if isinstance(k, str) and 0 < len(k) <= 16:
                self._input(inp.key, k, a, _mods(m.get("mods")))
        elif t == "mod":
            if m.get("k") in MOD_NAMES:
                self._input(inp.modifier, m["k"], bool(m.get("down")))
        elif t == "text":
            s = m.get("s")
            if isinstance(s, str) and s:
                self._input(inp.text, s[:MAX_TEXT])
        elif t == "paste":
            s = m.get("s")
            if isinstance(s, str) and s:
                self._input(inp.clipboard_set, s[:MAX_TEXT * 10])
                self._input(time.sleep, 0.08)
                self._input(inp.key, "v", "press", ("cmd",))
        elif t == "clip_set":
            s = m.get("s")
            if isinstance(s, str):
                self._input(inp.clipboard_set, s[:MAX_TEXT * 10])

    # ---- frames -----------------------------------------------------------

    def _grab(self, d: Display, max_dim: int, quality: float):
        jpeg = self.capture.grab_jpeg(d.id, max_dim, quality)
        cx, cy = self.inp.cursor()
        return jpeg, (cx - d.x) / d.w, (cy - d.y) / d.h

    async def _stream(self, sess: Session) -> None:
        loop = asyncio.get_running_loop()
        ws = sess.ws
        last_digest = None
        last_change = 0.0
        last_cursor = None
        failures = 0
        try:
            while not ws.closed:
                # Flow control: wait for acks; recover if one was lost.
                while sess.inflight >= MAX_INFLIGHT:
                    sess.ack.clear()
                    try:
                        await asyncio.wait_for(sess.ack.wait(), 2.0)
                    except asyncio.TimeoutError:
                        if time.monotonic() - sess.last_ack > 4.0:
                            sess.inflight = 0
                t0 = time.monotonic()
                sess.wake.clear()
                d = sess.display
                try:
                    jpeg, cx, cy = await loop.run_in_executor(
                        self.capture_pool, self._grab, d, sess.max_dim, sess.quality)
                except Exception as e:  # noqa: BLE001
                    failures += 1
                    if failures in (1, 20):
                        log.error("capture failed: %s", e)
                        await ws.send_json({"t": "error", "msg": "Screen capture failed on the Mac: %s" % e})
                    await asyncio.sleep(1.0)
                    continue
                if jpeg is None:
                    failures += 1
                    if failures in (1, 20):
                        await ws.send_json({"t": "error", "msg": "The Mac returned no image. Check the Screen Recording permission."})
                    await asyncio.sleep(1.0)
                    continue
                failures = 0

                on = 0.0 <= cx <= 1.0 and 0.0 <= cy <= 1.0
                cur = (int(min(max(cx, 0.0), 1.0) * 65535), int(min(max(cy, 0.0), 1.0) * 65535), on)
                digest = zlib.crc32(jpeg)
                now = time.monotonic()
                if digest != last_digest or sess.force:
                    sess.force = False
                    sess.seq = (sess.seq + 1) & 0xFFFFFFFF
                    sess.inflight += 1
                    await ws.send_bytes(FRAME_HEADER.pack(1, sess.seq, cur[0], cur[1], 1 if on else 0) + jpeg)
                    last_digest = digest
                    last_change = now
                    last_cursor = cur
                elif cur != last_cursor:
                    last_cursor = cur
                    await ws.send_json({"t": "cursor", "x": cur[0] / 65535.0,
                                        "y": cur[1] / 65535.0, "on": on})

                min_gap = 1.0 / sess.fps
                active = (now - max(last_change, sess.last_input)) < ACTIVE_WINDOW
                gap = min_gap if active else IDLE_INTERVAL
                remaining = t0 + gap - time.monotonic()
                if remaining > 0:
                    try:
                        await asyncio.wait_for(sess.wake.wait(), remaining)
                        # Woken by input: still respect the frame-rate cap.
                        rest = t0 + min_gap - time.monotonic()
                        if rest > 0:
                            await asyncio.sleep(rest)
                    except asyncio.TimeoutError:
                        pass
        except asyncio.CancelledError:
            pass
        except (ConnectionError, RuntimeError) as e:
            log.info("stream ended: %s", e)
