"""Server protocol tests against the simulated backend. Run: pytest -q"""
import asyncio
import json
import os
import struct
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["REACH_CONFIG_DIR"] = tempfile.mkdtemp(prefix="reach-test-")

from aiohttp import ClientSession, WSMsgType, web  # noqa: E402

from reach import config  # noqa: E402
from reach.backends import create  # noqa: E402
from reach.keymap import resolve  # noqa: E402
from reach.server import FRAME_HEADER, Server  # noqa: E402

CODE = "ABCDE23456"


async def _start():
    capture, inp = create("mock")
    server = Server(capture, inp, CODE, debug=True)
    runner = web.AppRunner(server.app())
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return server, runner, port


async def _connect(http, port, code=CODE):
    ws = await http.ws_connect("http://127.0.0.1:%d/ws" % port)
    await ws.send_json({"t": "hello", "code": code})
    return ws


async def _next_json(ws, want, timeout=5):
    async def go():
        while True:
            m = await ws.receive()
            if m.type == WSMsgType.TEXT:
                d = json.loads(m.data)
                if d.get("t") == want:
                    return d
            elif m.type == WSMsgType.BINARY:
                seq = struct.unpack_from("<I", m.data, 1)[0]
                await ws.send_json({"t": "ack", "seq": seq})
            elif m.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR):
                raise AssertionError("socket closed while waiting for %s" % want)
    return await asyncio.wait_for(go(), timeout)


async def _next_frame(ws, timeout=5):
    async def go():
        while True:
            m = await ws.receive()
            if m.type == WSMsgType.BINARY:
                return m.data
            if m.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR):
                raise AssertionError("socket closed while waiting for a frame")
    return await asyncio.wait_for(go(), timeout)


def run(coro):
    return asyncio.run(coro)


def test_wrong_code_is_refused_and_locks_out():
    async def go():
        server, runner, port = await _start()
        async with ClientSession() as http:
            for _ in range(5):
                ws = await _connect(http, port, "WRONGCODE1")
                d = await ws.receive_json()
                assert d == {"t": "denied", "reason": "code"}
                m = await ws.receive()
                assert m.type == WSMsgType.CLOSE and m.data == 4401
            # Sixth attempt: locked out even with the right code.
            ws = await _connect(http, port, CODE)
            d = await ws.receive_json()
            assert d == {"t": "denied", "reason": "locked"}
        await runner.cleanup()
    run(go())


def test_code_accepts_dash_and_lowercase():
    async def go():
        server, runner, port = await _start()
        async with ClientSession() as http:
            ws = await _connect(http, port, "abcde-23456")
            d = await _next_json(ws, "welcome")
            assert d["display"] == 1 and len(d["displays"]) == 2
            await ws.close()
        await runner.cleanup()
    run(go())


def test_frames_flow_control_and_view():
    async def go():
        server, runner, port = await _start()
        async with ClientSession() as http:
            ws = await _connect(http, port)
            await _next_json(ws, "welcome")
            f1 = await _next_frame(ws)
            typ, seq, cx, cy, flags = FRAME_HEADER.unpack_from(f1)
            assert typ == 1 and seq == 1 and flags == 1
            assert f1[FRAME_HEADER.size:FRAME_HEADER.size + 2] == b"\xff\xd8"   # JPEG SOI
            assert abs(cx - 32767) < 200 and abs(cy - 32767) < 200           # centered pointer
            # Without acks at most MAX_INFLIGHT frames arrive, however much changes.
            await ws.send_json({"t": "scroll", "dx": 0, "dy": -300})
            await _next_frame(ws)
            await ws.send_json({"t": "scroll", "dx": 0, "dy": -300})
            with pytest.raises(asyncio.TimeoutError):
                await _next_frame(ws, timeout=1.0)
            # Acks release the window.
            await ws.send_json({"t": "ack", "seq": 1})
            f3 = await _next_frame(ws)
            assert FRAME_HEADER.unpack_from(f3)[1] == 3
            await ws.send_json({"t": "ack", "seq": 2})
            await ws.send_json({"t": "ack", "seq": 3})
            # Smaller view -> smaller frame.
            await ws.send_json({"t": "view", "display": 1, "max_dim": 400, "quality": 0.5, "fps": 30})
            small = await _next_frame(ws)
            assert len(small) < len(f1) / 3
            await ws.close()
        await runner.cleanup()
    run(go())


def test_input_events_reach_the_backend_in_order():
    async def go():
        server, runner, port = await _start()
        state = server.inp.state
        async with ClientSession() as http:
            ws = await _connect(http, port)
            await _next_json(ws, "welcome")
            for m in (
                {"t": "move", "x": 0.25, "y": 0.5},
                {"t": "click", "b": "left", "x": 0.25, "y": 0.5, "n": 1},
                {"t": "click", "b": "left", "x": 0.25, "y": 0.5, "n": 2},
                {"t": "click", "b": "right", "x": 2, "y": -1, "n": 1},       # clamped
                {"t": "down", "b": "left", "x": 0.1, "y": 0.1, "n": 1, "mods": ["shift", "bogus"]},
                {"t": "move", "x": 0.2, "y": 0.2},
                {"t": "up", "b": "left", "x": 0.2, "y": 0.2},
                {"t": "scroll", "dx": 0, "dy": -120},
                {"t": "text", "s": "h\u00e9llo \U0001F600"},
                {"t": "key", "k": "return"},
                {"t": "key", "k": "c", "mods": ["cmd"]},
                {"t": "key", "k": "nonsense"},
                {"t": "mod", "k": "cmd", "down": True},
                {"t": "key", "k": "tab"},
                {"t": "paste", "s": "pasted"},
                {"t": "clip_set", "s": "from phone"},
                {"t": "clip_get"},
            ):
                await ws.send_json(m)
            clip = await _next_json(ws, "clip")
            assert clip["s"] == "from phone"
            await ws.send_json({"t": "ping", "ts": 42})
            assert (await _next_json(ws, "pong"))["ts"] == 42
            await ws.close()
        await asyncio.sleep(0.3)
        ev = state.events
        kinds = [e["t"] for e in ev]
        assert kinds[:4] == ["move", "button", "button", "button"]
        assert ev[0]["x"] == 360.0 and ev[0]["y"] == 450.0
        assert ev[3]["n"] == 2 and ev[3]["down"] is True
        rc = [e for e in ev if e["t"] == "button" and e["b"] == "right"][0]
        assert rc["x"] == 1439.0 and rc["y"] == 0.0
        shift_down = [e for e in ev if e["t"] == "button" and e.get("mods") == ["shift"]]
        assert shift_down, "modifier on mouse down was dropped or bogus mod leaked"
        drag = [e for e in ev if e["t"] == "move" and e["drag"] == ["left"]]
        assert drag, "move while button held should be a drag"
        assert {"t": "scroll", "dx": 0.0, "dy": -120.0}.items() <= [e for e in ev if e["t"] == "scroll"][0].items()
        assert [e for e in ev if e["t"] == "text"][0]["s"] == "h\u00e9llo \U0001F600"
        assert [e for e in ev if e["t"] == "key_unknown"][0]["k"] == "nonsense"
        cmd_c = [e for e in ev if e["t"] == "key" and e["k"] == "c"][0]
        assert cmd_c["mods"] == ["cmd"]
        tab = [e for e in ev if e["t"] == "key" and e["k"] == "tab"][0]
        assert tab["mods"] == ["cmd"], "held modifier should apply to later keys"
        paste_v = [e for e in ev if e["t"] == "key" and e["k"] == "v"][0]
        assert paste_v["mods"] == ["cmd"]
        # Leaving releases whatever was still held.
        assert ev[-1]["t"] == "release_all" and "cmd" in ev[-1]["had"]
        assert not state.mods and not state.buttons
        await runner.cleanup()
    run(go())


def test_static_files_and_traversal():
    async def go():
        server, runner, port = await _start()
        base = "http://127.0.0.1:%d" % port
        async with ClientSession() as http:
            for path in ("/", "/app.js", "/style.css", "/manifest.webmanifest", "/healthz"):
                r = await http.get(base + path)
                assert r.status == 200, path
            for path in ("/..%2f__main__.py", "/.env", "/nope.js", "/%2e%2e/config.py"):
                r = await http.get(base + path)
                assert r.status == 404, path
        await runner.cleanup()
    run(go())


def test_keymap():
    assert resolve("a") == (0, ())
    assert resolve("A") == (0, ("shift",))
    assert resolve("?") == (44, ("shift",))
    assert resolve("return") == (36, ())
    assert resolve("Return") == (36, ())
    assert resolve(" ") == (49, ())
    assert resolve("nonsense") is None
    assert resolve("") is None


def test_pairing_code_file():
    code = config.new_code()
    assert len(code) == config.CODE_LEN
    assert config.load_code() == code
    mode = os.stat(os.path.join(os.environ["REACH_CONFIG_DIR"], "pairing-code")).st_mode & 0o777
    assert mode == 0o600
    assert config.normalize(config.pretty(code).lower()) == code


# ----------------------------------------------------------- hardware video

av = pytest.importorskip("av")

from reach import video as videomod  # noqa: E402
from reach.server import VIDEO_HEADER, MAX_VIDEO_QUEUE, Session  # noqa: E402


async def _start_video():
    capture, inp = create("mock")
    engine = videomod.create("mock", capture)
    server = Server(capture, inp, CODE, debug=True, video=engine)
    runner = web.AppRunner(server.app())
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return server, runner, port, engine


async def _recv(ws, timeout=6):
    m = await asyncio.wait_for(ws.receive(), timeout)
    if m.type == WSMsgType.TEXT:
        return json.loads(m.data)
    if m.type == WSMsgType.BINARY:
        return m.data
    raise AssertionError("socket closed: %r" % (m,))


async def _until(ws, pred, timeout=6):
    async def go():
        while True:
            m = await _recv(ws, timeout)
            if isinstance(m, bytes) and m[0] == 2:
                await ws.send_json({"t": "ack", "seq": VIDEO_HEADER.unpack_from(m)[2]})
            if pred(m):
                return m
    return await asyncio.wait_for(go(), timeout)


def test_video_mode_end_to_end():
    async def go():
        server, runner, port, engine = await _start_video()
        async with ClientSession() as http:
            ws = await http.ws_connect("http://127.0.0.1:%d/ws" % port)
            await ws.send_json({"t": "hello", "code": CODE, "video": ["h264"]})
            w = await _until(ws, lambda m: isinstance(m, dict) and m.get("t") == "welcome")
            assert w["video"] == "h264"
            await ws.send_json({"t": "view", "display": 1, "max_dim": 720, "fps": 60, "vbitrate": 2000000})
            await ws.send_json({"t": "stream", "mode": "video"})

            cfg = await _until(ws, lambda m: isinstance(m, dict) and m.get("t") == "vconfig")
            assert cfg["codec"].startswith("avc1.") and cfg["width"] == 720 and cfg["height"] == 450
            import base64
            desc = base64.b64decode(cfg["description"])
            assert desc[0] == 1 and cfg["codec"] == "avc1.%02x%02x%02x" % (desc[1], desc[2], desc[3])

            first = await _until(ws, lambda m: isinstance(m, bytes))
            typ, flags, seq, pts = VIDEO_HEADER.unpack_from(first)
            assert typ == 2 and flags & 1 and seq == 1, "the first video frame must be a keyframe"
            body = first[VIDEO_HEADER.size:]
            nal_len = int.from_bytes(body[:4], "big")
            assert 0 < nal_len <= len(body) - 4, "frames are length-prefixed (AVCC), not Annex B"

            delta = await _until(ws, lambda m: isinstance(m, bytes) and not m[1] & 1)
            assert VIDEO_HEADER.unpack_from(delta)[2] > 1

            # No still images arrive while in video mode.
            got = [await _recv(ws) for _ in range(8)]
            assert not any(isinstance(m, bytes) and m[0] == 1 for m in got)

            # A keyframe on request.
            before = engine.keyframes_requested
            await ws.send_json({"t": "kf"})
            await _until(ws, lambda m: isinstance(m, bytes) and m[0] == 2 and m[1] & 1)
            assert engine.keyframes_requested == before + 1

            # Pointer position is reported separately in video mode.
            await ws.send_json({"t": "move", "x": 0.1, "y": 0.9})
            cur = await _until(ws, lambda m: isinstance(m, dict) and m.get("t") == "cursor"
                               and abs(m["x"] - 0.1) < 0.001)
            assert abs(cur["y"] - 0.9) < 0.001 and cur["on"] is True

            # A resolution change restarts the stream with a new config and keyframe.
            await ws.send_json({"t": "view", "display": 1, "max_dim": 480, "fps": 60})
            cfg2 = await _until(ws, lambda m: isinstance(m, dict) and m.get("t") == "vconfig"
                                and m["width"] == 480)
            assert cfg2["height"] == 300
            await _until(ws, lambda m: isinstance(m, bytes) and m[0] == 2 and m[1] & 1)

            # Back to still images.
            await ws.send_json({"t": "stream", "mode": "jpeg"})
            still = await _until(ws, lambda m: isinstance(m, bytes) and m[0] == 1)
            assert still[FRAME_HEADER.size:FRAME_HEADER.size + 2] == b"\xff\xd8"
            await asyncio.sleep(0.3)
            assert engine._thread is None, "the engine should stop when nobody is watching"
            await ws.close()
        await runner.cleanup()
    run(go())


def test_video_is_not_offered_to_a_browser_that_cannot_decode_it():
    async def go():
        server, runner, port, engine = await _start_video()
        async with ClientSession() as http:
            ws = await _connect(http, port)                      # hello without "video"
            w = await _next_json(ws, "welcome")
            assert w["video"] is None
            await ws.send_json({"t": "stream", "mode": "video"})  # ignored
            f = await _next_frame(ws)
            assert f[0] == 1
            assert engine._thread is None
            await ws.close()
        await runner.cleanup()
    run(go())


def test_engine_crash_falls_back_to_still_images():
    async def go():
        server, runner, port, engine = await _start_video()
        async with ClientSession() as http:
            ws = await http.ws_connect("http://127.0.0.1:%d/ws" % port)
            await ws.send_json({"t": "hello", "code": CODE, "video": ["h264"]})
            await _until(ws, lambda m: isinstance(m, dict) and m.get("t") == "welcome")
            await ws.send_json({"t": "view", "display": 1, "max_dim": 480, "fps": 30})
            await ws.send_json({"t": "stream", "mode": "video"})
            await _until(ws, lambda m: isinstance(m, bytes) and m[0] == 2)
            engine.crash()
            stop = await _until(ws, lambda m: isinstance(m, dict) and m.get("t") == "vstop")
            assert "crash" in stop["reason"]
            still = await _until(ws, lambda m: isinstance(m, bytes) and m[0] == 1)
            assert still[0] == 1
            await ws.close()
        await runner.cleanup()
    run(go())


def test_backlog_is_flushed_and_resynced_from_a_keyframe():
    class FakeEngine:
        keyframes = 0

        def keyframe(self):
            self.keyframes += 1

    async def go():
        sess = Session(None, None)
        sess.engine = FakeEngine()
        sess.on_config({"codec": "avc1.640028"})
        sess.on_frame(False, 0, b"d")                 # delta before any keyframe: dropped
        assert sess.vq.qsize() == 1
        sess.on_frame(True, 1, b"k")
        for i in range(MAX_VIDEO_QUEUE + 5):
            sess.on_frame(False, 2 + i, b"d")
        kinds = []
        while not sess.vq.empty():
            kinds.append(sess.vq.get_nowait()[0])
        assert kinds == ["config"], "a backed-up queue keeps the config and drops every frame"
        assert sess.wait_key and sess.congested and sess.engine.keyframes == 1
        sess.on_frame(False, 99, b"d")
        assert sess.vq.empty(), "deltas are dropped until the keyframe arrives"
        sess.on_frame(True, 100, b"k")
        assert sess.vq.qsize() == 1 and not sess.wait_key
    run(go())


def test_bitrate_drops_when_the_phone_falls_behind():
    async def go():
        server, runner, port, engine = await _start_video()
        async with ClientSession() as http:
            ws = await http.ws_connect("http://127.0.0.1:%d/ws" % port)
            await ws.send_json({"t": "hello", "code": CODE, "video": ["h264"]})
            await _until(ws, lambda m: isinstance(m, dict) and m.get("t") == "welcome")
            await ws.send_json({"t": "view", "display": 1, "max_dim": 480, "fps": 30, "vbitrate": 4000000})
            await ws.send_json({"t": "stream", "mode": "video"})
            await _until(ws, lambda m: isinstance(m, bytes) and m[0] == 2)
            sess = next(iter(server.sessions))
            assert sess.vbitrate == 4000000
            sess.congested = True
            t0 = asyncio.get_running_loop().time()
            while asyncio.get_running_loop().time() - t0 < 2.5 and sess.vbitrate == 4000000:
                await _until(ws, lambda m: isinstance(m, bytes) and m[0] == 2)
            assert sess.vbitrate == 2800000 and engine.bitrate_log[-1] == 2800000
            await ws.close()
        await runner.cleanup()
    run(go())


def test_a_page_opened_on_the_mac_itself_is_view_only():
    """Regression: local control caused an endless click loop on a real Mac."""
    async def go():
        capture, inp = create("mock")
        server = Server(capture, inp, CODE, debug=True, local_control=False)
        runner = web.AppRunner(server.app())
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        async with ClientSession() as http:
            # Opened on the Mac: sees the screen, cannot touch it.
            ws = await http.ws_connect("http://127.0.0.1:%d/ws" % port)
            await ws.send_json({"t": "hello", "code": CODE, "local": True})
            w = await _next_json(ws, "welcome")
            assert w["view_only"] is True
            assert (await _next_frame(ws))[0] == 1
            for m in ({"t": "click", "b": "left", "x": 0.5, "y": 0.5, "n": 1},
                      {"t": "move", "x": 0.1, "y": 0.1}, {"t": "scroll", "dx": 0, "dy": -50},
                      {"t": "key", "k": "q", "mods": ["cmd"]}, {"t": "mod", "k": "cmd", "down": True},
                      {"t": "text", "s": "x"}, {"t": "paste", "s": "x"}, {"t": "clip_set", "s": "x"}):
                await ws.send_json(m)
            await ws.send_json({"t": "ping", "ts": 1})
            await _next_json(ws, "pong")
            await asyncio.sleep(0.2)
            assert [e for e in inp.state.events if e["t"] != "release_all"] == []
            assert inp.state.clipboard == "mock clipboard" and not inp.state.mods
            await ws.close()

            # Opened on the phone (not local): full control.
            ws = await http.ws_connect("http://127.0.0.1:%d/ws" % port)
            await ws.send_json({"t": "hello", "code": CODE})
            w = await _next_json(ws, "welcome")
            assert w["view_only"] is False
            await ws.send_json({"t": "click", "b": "left", "x": 0.5, "y": 0.5, "n": 1})
            await ws.send_json({"t": "ping", "ts": 2})
            await _next_json(ws, "pong")
            await asyncio.sleep(0.2)
            assert [e["t"] for e in inp.state.events if e["t"] == "button"] == ["button", "button"]
            await ws.close()
        await runner.cleanup()
    run(go())
