"""HTTP + WebSocket server.

Protocol (one WebSocket at /ws):

  client -> server (JSON text)
    {"t":"hello","code":"ABCDE-FGHJK"}            must be the first message
                                                  ("local":true when the page was opened on
                                                  the Mac itself: that viewer cannot control it)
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
    {"t":"stream","mode":"video"|"jpeg"}          switch picture mode (video needs an engine)
    {"t":"kf"}                                    video only: ask for a keyframe

  The hello may carry "video":["h264"] listing what the browser can decode. In
  video mode "view" also takes "vbitrate" (max bits per second).

  server -> client
    JSON: welcome, denied, cursor, clip, pong, error, vconfig, vstop, cshape
    binary still frame: <u8 type=1><u32 seq><u16 cx><u16 cy><u8 flags> + JPEG
      cx, cy: pointer position, 0..65535 across the display
      flags bit0: pointer is on this display
    binary video frame: <u8 type=2><u8 flags><u32 seq><u64 pts_us> + AVCC access unit
      flags bit0: keyframe. Preceded by {"t":"vconfig","codec","description","width","height"}.

Flow control, still images: at most MAX_INFLIGHT frames are un-acked, so a slow
link lowers the frame rate instead of building latency.
Flow control, video: acks measure delay; the bitrate drops when the phone falls
behind, and a badly backed-up queue is flushed and restarted from a keyframe.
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
VIDEO_HEADER = struct.Struct("<BBIQ")
MAX_VIDEO_QUEUE = 45          # frames waiting to be sent before we flush and resync
MIN_VIDEO_BITRATE = 400000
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
        self.jpeg_task = None
        # video mode
        self.mode = "jpeg"
        self.can_video = False
        self.view_only = False
        self.vq: asyncio.Queue = asyncio.Queue()
        self.vtasks = []
        self.vseq = 0
        self.vacked = 0
        self.vsent = {}               # seq -> send time, for delay measurement
        self.wait_key = True
        self.congested = False
        self.ack_delay = 0.0          # smoothed, milliseconds
        self.vbitrate_max = 8000000
        self.vbitrate = 8000000
        self.vfps = 60
        self.last_kf = 0.0
        self.engine = None

    # ---- video sink (called by the engine on the event loop) ---------------

    def on_config(self, cfg: dict) -> None:
        self.wait_key = True
        self.vq.put_nowait(("config", cfg))

    def on_frame(self, key: bool, pts: int, data: bytes) -> None:
        if self.wait_key and not key:
            return
        if self.vq.qsize() > MAX_VIDEO_QUEUE:
            # The phone is too far behind to catch up frame by frame: drop the
            # backlog and restart from a fresh keyframe.
            keep = []
            while not self.vq.empty():
                item = self.vq.get_nowait()
                if item[0] != "frame":
                    keep.append(item)
            for item in keep:
                self.vq.put_nowait(item)
            self.wait_key = True
            self.congested = True
            if self.engine is not None:
                self.engine.keyframe()
            return
        self.wait_key = False
        self.vq.put_nowait(("frame", key, pts, data))

    def on_cursor(self, c: dict) -> None:
        self.vq.put_nowait(("cursor", c))

    def on_stop(self, reason: str) -> None:
        self.vq.put_nowait(("stop", reason))


class Server:
    def __init__(self, capture: CaptureBackend, inp: InputBackend, code: str,
                 debug: bool = False, video=None, local_control: bool = True) -> None:
        # A page opened on the Mac it controls must never inject input: each
        # injected click would land back on the page and be injected again.
        self.local_control = local_control
        self.capture = capture
        self.inp = inp
        self.video = video            # a reach.video.VideoEngine, or None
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
            app.router.add_get("/debug/crash-video", self.debug_crash_video)
            app.router.add_get("/debug/corrupt-video", self.debug_corrupt_video)
        app.router.add_get("/{name}", self.static_file)
        app.on_shutdown.append(self._shutdown)
        return app

    async def _shutdown(self, app) -> None:
        for s in list(self.sessions):
            await s.ws.close()
        if self.video is not None:
            await self.video.stop()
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
                                  "cursor": list(state.cursor),
                                  "sessions": [{"mode": x.mode, "vseq": x.vseq, "vacked": x.vacked,
                                                "ack_delay": x.ack_delay, "vbitrate": x.vbitrate,
                                                "queue": x.vq.qsize()} for x in self.sessions],
                                  "video": getattr(self.video, "params", None),
                                  "keyframes": getattr(self.video, "keyframes_requested", 0)})

    async def debug_corrupt_video(self, request: web.Request) -> web.Response:
        if not hasattr(self.video, "corrupt"):
            raise web.HTTPNotFound()
        self.video.corrupt = int(_num(request.query.get("n"), 0, -1, 1000))
        return web.json_response({"ok": True})

    async def debug_crash_video(self, request: web.Request) -> web.Response:
        crash = getattr(self.video, "crash", None)
        if crash is None:
            raise web.HTTPNotFound()
        crash()
        return web.json_response({"ok": True})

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
        offered = hello.get("video")
        sess.view_only = bool(hello.get("local")) and not self.local_control
        sess.can_video = (self.video is not None and isinstance(offered, list)
                          and self.video.family in offered)
        self.sessions.add(sess)
        self.awake.start()
        log.info("client connected from %s (%d active)", request.remote, len(self.sessions))
        await ws.send_json({
            "t": "welcome", "version": __version__,
            "backend": self.capture.name,
            "method": getattr(self.capture, "method", None),
            "display": sess.display.id,
            "displays": [d.public() for d in displays],
            "video": self.video.family if sess.can_video else None,
            "view_only": sess.view_only,
        })

        sess.jpeg_task = asyncio.ensure_future(self._stream(sess))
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
            if sess.jpeg_task is not None:
                sess.jpeg_task.cancel()
            await self._leave_video(sess)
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
            now = time.monotonic()
            sess.last_ack = now
            if sess.mode == "video":
                seq = int(_num(m.get("seq"), 0, 0, 0xFFFFFFFF))
                sent = sess.vsent.pop(seq, None)
                if sent is not None:
                    ms = (now - sent) * 1000.0
                    sess.ack_delay = ms if not sess.ack_delay else sess.ack_delay * 0.8 + ms * 0.2
                    sess.vacked = seq
                if len(sess.vsent) > 600:
                    for k in sorted(sess.vsent)[:300]:
                        sess.vsent.pop(k, None)
                return
            sess.inflight = max(0, sess.inflight - 1)
            sess.ack.set()
            return
        if t == "stream":
            await self._set_mode(sess, "video" if m.get("mode") == "video" else "jpeg")
            return
        if t == "kf":
            now = time.monotonic()
            if sess.mode == "video" and now - sess.last_kf > 0.3:
                sess.last_kf = now
                sess.wait_key = True
                self.video.keyframe()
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
            sess.vfps = int(_num(m.get("fps"), sess.vfps, 5, 120))
            if m.get("vbitrate") is not None:
                sess.vbitrate_max = int(_num(m.get("vbitrate"), sess.vbitrate_max, MIN_VIDEO_BITRATE, 60e6))
                sess.vbitrate = min(sess.vbitrate, sess.vbitrate_max)
            sess.force = True
            sess.wake.set()
            if sess.mode == "video":
                await self._configure_video(sess)
            return
        if t == "clip_get":
            loop = asyncio.get_running_loop()
            s = await loop.run_in_executor(self.input_pool, inp.clipboard_get)
            await sess.ws.send_json({"t": "clip", "s": s[:200000]})
            return

        if sess.view_only:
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

    # ---- video mode -------------------------------------------------------

    async def _set_mode(self, sess: Session, mode: str) -> None:
        if mode == "video" and not sess.can_video:
            mode = "jpeg"
        if mode == sess.mode:
            return
        if mode == "video":
            if sess.jpeg_task is not None:
                sess.jpeg_task.cancel()
                sess.jpeg_task = None
            sess.mode = "video"
            sess.vq = asyncio.Queue()
            sess.vsent = {}
            sess.wait_key = True
            sess.congested = False
            sess.ack_delay = 0.0
            sess.vbitrate = sess.vbitrate_max
            sess.engine = self.video
            try:
                await self._configure_video(sess)
            except Exception as e:  # noqa: BLE001
                log.error("could not start the video engine: %s", e)
                sess.mode = "jpeg"
                sess.engine = None
                sess.jpeg_task = asyncio.ensure_future(self._stream(sess))
                await sess.ws.send_json({"t": "vstop", "reason": "The Mac's video encoder could not start."})
                return
            self.video.add(sess)
            sess.vtasks = [asyncio.ensure_future(self._vsend(sess)),
                           asyncio.ensure_future(self._vcontrol(sess)),
                           asyncio.ensure_future(self._vcursor(sess))]
            log.info("client switched to hardware video")
        else:
            await self._leave_video(sess)
            sess.mode = "jpeg"
            sess.inflight = 0
            sess.force = True
            if not sess.ws.closed:
                sess.jpeg_task = asyncio.ensure_future(self._stream(sess))

    async def _leave_video(self, sess: Session) -> None:
        if sess.engine is None:
            return
        self.video.remove(sess)
        sess.engine = None
        me = asyncio.current_task()
        for t in sess.vtasks:
            if t is not me:
                t.cancel()
        sess.vtasks = []
        if not self.video.sinks:
            await self.video.stop()

    async def _configure_video(self, sess: Session) -> None:
        d = sess.display
        longest_px = max(d.px_w, d.px_h) or sess.max_dim
        scale = min(1.0, sess.max_dim / float(longest_px))
        w = max(320, int(round(d.px_w * scale))) & ~1
        h = max(200, int(round(d.px_h * scale))) & ~1
        await self.video.configure(d.id, w, h, sess.vfps, sess.vbitrate)

    async def _vsend(self, sess: Session) -> None:
        ws = sess.ws
        try:
            while not ws.closed:
                item = await sess.vq.get()
                kind = item[0]
                if kind == "frame":
                    _, key, pts, data = item
                    sess.vseq = (sess.vseq + 1) & 0xFFFFFFFF
                    sess.vsent[sess.vseq] = time.monotonic()
                    await ws.send_bytes(VIDEO_HEADER.pack(2, 1 if key else 0, sess.vseq,
                                                          pts & 0xFFFFFFFFFFFFFFFF) + data)
                elif kind == "config":
                    cfg = item[1]
                    await ws.send_json({"t": "vconfig", "codec": cfg.get("codec"),
                                        "description": cfg.get("description"),
                                        "width": cfg.get("width"), "height": cfg.get("height")})
                elif kind == "cursor":
                    c = dict(item[1])
                    c["t"] = "cshape"
                    await ws.send_json(c)
                elif kind == "stop":
                    await ws.send_json({"t": "vstop", "reason": item[1]})
                    asyncio.ensure_future(self._set_mode(sess, "jpeg"))
                    return
        except asyncio.CancelledError:
            pass
        except (ConnectionError, RuntimeError) as e:
            log.info("video stream ended: %s", e)

    async def _vcontrol(self, sess: Session) -> None:
        """Once a second, fit the bitrate to what the link is actually carrying."""
        calm = 0
        try:
            while True:
                await asyncio.sleep(1.0)
                backlog = sess.vq.qsize()
                unacked = (sess.vseq - sess.vacked) & 0xFFFFFFFF
                target = sess.vbitrate
                if sess.congested or backlog > 8 or sess.ack_delay > 180 or unacked > 20:
                    target = max(MIN_VIDEO_BITRATE, int(sess.vbitrate * 0.7))
                    calm = 0
                    sess.congested = False
                elif backlog <= 1 and sess.ack_delay < 70:
                    calm += 1
                    if calm >= 3:
                        target = min(sess.vbitrate_max, int(sess.vbitrate * 1.15) + 1)
                else:
                    calm = 0
                target = min(target, sess.vbitrate_max)
                if abs(target - sess.vbitrate) > sess.vbitrate * 0.04:
                    sess.vbitrate = target
                    self.video.set_bitrate(target)
        except asyncio.CancelledError:
            pass

    async def _vcursor(self, sess: Session) -> None:
        """Video frames carry no pointer position, so report it separately."""
        last = None
        try:
            while not sess.ws.closed:
                d = sess.display
                cx, cy = self.inp.cursor()
                nx, ny = (cx - d.x) / d.w, (cy - d.y) / d.h
                on = 0.0 <= nx <= 1.0 and 0.0 <= ny <= 1.0
                cur = (round(min(max(nx, 0.0), 1.0), 5), round(min(max(ny, 0.0), 1.0), 5), on)
                if cur != last:
                    last = cur
                    await sess.ws.send_json({"t": "cursor", "x": cur[0], "y": cur[1], "on": on})
                await asyncio.sleep(1 / 30.0)
        except asyncio.CancelledError:
            pass
        except (ConnectionError, RuntimeError):
            pass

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
