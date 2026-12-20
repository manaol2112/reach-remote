"""Hardware video: runs the native encoder and fans its output out to viewers.

The still-image path in server.py works everywhere. This is the fast path:
the Mac's H.264 hardware encoder at up to 60 fps, decoded by the phone's
hardware decoder. The phone's browser only offers that decoder on a secure
(HTTPS) page, so this needs the Tailscale Serve address.

Engines call the sink methods below on the event loop:

    on_config(dict)                 codec, description (base64 avcC), width, height
    on_frame(key, pts_us, data)     one AVCC access unit
    on_cursor(dict)                 pointer image + hot spot, when the shape changes
    on_stop(reason)                 the engine died; fall back to still images
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Optional

log = logging.getLogger("reach.video")

REPO = Path(__file__).resolve().parent.parent
NATIVE_BINARY = REPO / ".build" / "reach-video"
MAX_RECORD = 64 * 1024 * 1024


class VideoEngine:
    family = "h264"
    name = "base"

    def __init__(self) -> None:
        self.sinks = set()
        self.config: Optional[dict] = None
        self.cursor: Optional[dict] = None
        self.params = None
        self.stats = {}

    # ---- viewers ----------------------------------------------------------

    def add(self, sink) -> None:
        self.sinks.add(sink)
        if self.config is not None:
            sink.on_config(self.config)
        if self.cursor is not None:
            sink.on_cursor(self.cursor)
        self.keyframe()

    def remove(self, sink) -> None:
        self.sinks.discard(sink)

    # ---- engine -> viewers (event loop thread) ----------------------------

    def _config(self, cfg: dict) -> None:
        self.config = cfg
        for s in list(self.sinks):
            s.on_config(cfg)

    def _frame(self, key: bool, pts: int, data: bytes) -> None:
        for s in list(self.sinks):
            s.on_frame(key, pts, data)

    def _cursor(self, c: dict) -> None:
        self.cursor = c
        for s in list(self.sinks):
            s.on_cursor(c)

    def _stopped(self, reason: str) -> None:
        self.config = None
        for s in list(self.sinks):
            s.on_stop(reason)

    # ---- control ----------------------------------------------------------

    async def configure(self, display_id: int, width: int, height: int, fps: int, bitrate: int) -> None:
        raise NotImplementedError

    def keyframe(self) -> None:
        raise NotImplementedError

    def set_bitrate(self, bps: int) -> None:
        raise NotImplementedError

    async def stop(self) -> None:
        raise NotImplementedError


class NativeVideoEngine(VideoEngine):
    """macOS: the reach-video binary built from macvideo/main.swift."""

    name = "native"

    def __init__(self, binary: Path = NATIVE_BINARY) -> None:
        super().__init__()
        self.binary = str(binary)
        self.proc: Optional[asyncio.subprocess.Process] = None
        self._tasks = []

    async def configure(self, display_id, width, height, fps, bitrate) -> None:
        params = (int(display_id), int(width), int(height), int(fps))
        if self.proc is not None and params == self.params:
            self.set_bitrate(bitrate)
            return
        await self.stop()
        self.params = params
        self.config = None
        proc = await asyncio.create_subprocess_exec(
            self.binary, "--display", str(params[0]), "--width", str(params[1]),
            "--height", str(params[2]), "--fps", str(params[3]), "--bitrate", str(int(bitrate)),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, limit=4 * 1024 * 1024)
        self.proc = proc
        self._tasks = [asyncio.ensure_future(self._read(proc)),
                       asyncio.ensure_future(self._errors(proc))]
        log.info("video engine started: %dx%d at %d fps", params[1], params[2], params[3])

    async def _read(self, proc) -> None:
        reason = "ended"
        try:
            while True:
                head = await proc.stdout.readexactly(5)
                n = int.from_bytes(head[1:5], "little")
                if n > MAX_RECORD:
                    reason = "bad record"
                    break
                payload = await proc.stdout.readexactly(n)
                typ = head[0]
                if typ == 2 and n >= 9:
                    self._frame(bool(payload[0] & 1), int.from_bytes(payload[1:9], "little"), payload[9:])
                elif typ == 1:
                    self._config(json.loads(payload.decode("utf-8")))
                elif typ == 3:
                    self.stats = json.loads(payload.decode("utf-8"))
                elif typ == 4:
                    self._cursor(json.loads(payload.decode("utf-8")))
        except (asyncio.IncompleteReadError, ConnectionError, ValueError):
            pass
        except asyncio.CancelledError:
            return
        if self.proc is proc:           # it died on its own; a restart clears self.proc first
            self.proc = None
            self.params = None
            try:
                rc = await asyncio.wait_for(proc.wait(), 2)
            except asyncio.TimeoutError:
                rc = "?"
            log.error("video engine exited (%s, code %s)", reason, rc)
            self._stopped("The Mac's video encoder stopped (code %s)." % rc)

    async def _errors(self, proc) -> None:
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    return
                log.info("%s", line.decode("utf-8", "replace").rstrip())
        except (asyncio.CancelledError, ConnectionError, ValueError):
            return

    def _command(self, obj: dict) -> None:
        proc = self.proc
        if proc is None or proc.stdin is None or proc.stdin.is_closing():
            return
        try:
            proc.stdin.write((json.dumps(obj) + "\n").encode("utf-8"))
        except (ConnectionError, RuntimeError):
            pass

    def keyframe(self) -> None:
        self._command({"cmd": "keyframe"})

    def set_bitrate(self, bps: int) -> None:
        self._command({"cmd": "bitrate", "bps": int(bps)})

    async def stop(self) -> None:
        proc, self.proc = self.proc, None
        self.params = None
        if proc is None:
            return
        try:
            proc.stdin.close()              # the engine exits when stdin closes
        except Exception:  # noqa: BLE001
            pass
        try:
            await asyncio.wait_for(proc.wait(), 1.5)
        except asyncio.TimeoutError:
            proc.kill()
        for t in self._tasks:
            t.cancel()
        self._tasks = []


class MockVideoEngine(VideoEngine):
    """Simulated Mac: encodes the fake desktop with libx264 (needs the `av`
    package). It produces the same packaging as the real engine: an avcC
    description plus length-prefixed access units."""

    name = "mock"

    def __init__(self, capture) -> None:
        super().__init__()
        self.capture = capture
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._force_key = threading.Event()
        self._bitrate = 1_500_000
        self.bitrate_log = []
        self.keyframes_requested = 0
        self.corrupt = 0              # test hook: emit this many undecodable keyframes (-1 = forever)

    async def configure(self, display_id, width, height, fps, bitrate) -> None:
        fps = min(int(fps), 20)
        params = (int(display_id), int(width) & ~1, int(height) & ~1, fps)
        if self._thread is not None and params == self.params:
            self.set_bitrate(bitrate)
            return
        await self.stop()
        self.params = params
        self.config = None
        self._bitrate = int(bitrate)
        self._stop = threading.Event()
        self._force_key.set()
        loop = asyncio.get_running_loop()
        self._thread = threading.Thread(target=self._run, args=(loop, params, self._stop),
                                        name="reach-mock-video", daemon=True)
        self._thread.start()

    def _run(self, loop, params, stop) -> None:
        import av
        from fractions import Fraction
        from PIL import Image

        display_id, width, height, fps = params
        try:
            cc = av.CodecContext.create("libx264", "w")
            cc.width, cc.height = width, height
            cc.pix_fmt = "yuv420p"
            cc.time_base = Fraction(1, 1000000)
            cc.framerate = Fraction(fps, 1)
            cc.bit_rate = self._bitrate
            cc.gop_size = 1000000
            cc.max_b_frames = 0
            cc.flags |= av.codec.context.Flags.global_header
            cc.options = {"preset": "ultrafast", "tune": "zerolatency",
                          "x264-params": "annexb=0", "forced-idr": "1"}
            cc.open()
            desc = bytes(cc.extradata or b"")
            import base64
            cfg = {"family": "h264", "codec": "avc1.%02x%02x%02x" % (desc[1], desc[2], desc[3]),
                   "width": width, "height": height,
                   "description": base64.b64encode(desc).decode("ascii")}
            loop.call_soon_threadsafe(self._config, cfg)
            loop.call_soon_threadsafe(self._cursor, _mock_cursor())
            t0 = time.monotonic()
            n = 0
            while not stop.is_set():
                img = self.capture.render(display_id)
                if img is None:
                    break
                if img.size != (width, height):
                    img = img.resize((width, height), Image.BILINEAR)
                frame = av.VideoFrame.from_image(img).reformat(format="yuv420p")
                frame.pts = int((time.monotonic() - t0) * 1000000)
                if self._force_key.is_set():
                    self._force_key.clear()
                    frame.pict_type = av.video.frame.PictureType.I
                for pkt in cc.encode(frame):
                    if self.corrupt:
                        if self.corrupt > 0:
                            self.corrupt -= 1
                        junk = b"\x00\x00\x00\x09\x65" + b"\xff" * 8
                        loop.call_soon_threadsafe(self._frame, True, int(pkt.pts or 0), junk)
                        continue
                    loop.call_soon_threadsafe(self._frame, bool(pkt.is_keyframe), int(pkt.pts or 0), bytes(pkt))
                n += 1
                delay = t0 + n / float(fps) - time.monotonic()
                if delay > 0:
                    stop.wait(delay)
                else:
                    t0, n = time.monotonic() - 0.0, 0   # fell behind; restart the clock
        except Exception as e:  # noqa: BLE001
            log.exception("mock video engine failed")
            if not stop.is_set():
                loop.call_soon_threadsafe(self._stopped, "mock encoder failed: %s" % e)

    def keyframe(self) -> None:
        self.keyframes_requested += 1
        self._force_key.set()

    def set_bitrate(self, bps: int) -> None:
        self._bitrate = int(bps)
        self.bitrate_log.append(int(bps))

    def crash(self) -> None:
        """Test hook: behave like an engine that died."""
        self._stop.set()
        self._thread = None
        self.params = None
        self._stopped("simulated crash")

    async def stop(self) -> None:
        t, self._thread = self._thread, None
        self.params = None
        if t is None:
            return
        self._stop.set()
        await asyncio.get_running_loop().run_in_executor(None, t.join, 2.0)


def _mock_cursor() -> dict:
    """A recognisable fake pointer (a hollow blue diamond) for tests."""
    import base64
    import io
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (36, 36), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.polygon([(18, 1), (35, 18), (18, 35), (1, 18)], outline=(0, 90, 255, 255), fill=(0, 90, 255, 70))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return {"png": base64.b64encode(buf.getvalue()).decode("ascii"),
            "w": 18.0, "h": 18.0, "hx": 9.0, "hy": 9.0}


def create(kind: str, capture) -> Optional[VideoEngine]:
    """Return a video engine for this backend, or None if it is unavailable."""
    if kind == "auto":
        kind = "mac" if sys.platform == "darwin" else "mock"
    if kind == "mac":
        if NATIVE_BINARY.is_file() and os.access(str(NATIVE_BINARY), os.X_OK):
            return NativeVideoEngine()
        log.warning("video engine not built (%s missing); using still images. "
                    "Run ./setup.sh with the Xcode command line tools installed.", NATIVE_BINARY)
        return None
    if kind == "mock":
        try:
            import av  # noqa: F401
        except ImportError:
            return None
        return MockVideoEngine(capture)
    return None
