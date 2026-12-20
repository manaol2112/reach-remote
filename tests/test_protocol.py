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
