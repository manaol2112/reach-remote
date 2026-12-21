/* Reach touch client. No build step, no dependencies.
 *
 * Sections: storage and settings, connection, frames and drawing, layout,
 * pointer and scroll output, gestures, keys and typing, sheets, boot.
 */
(() => {
  'use strict';

  const $ = (s) => document.querySelector(s);
  const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));

  // ---------------------------------------------------------------- storage

  const store = {
    get(k, d) {
      try { const v = localStorage.getItem('reach.' + k); return v === null ? d : JSON.parse(v); }
      catch (e) { return d; }
    },
    set(k, v) { try { localStorage.setItem('reach.' + k, JSON.stringify(v)); } catch (e) { /* private mode */ } },
    del(k) { try { localStorage.removeItem('reach.' + k); } catch (e) { /* ignore */ } },
  };

  // cap/q/fps: still-image mode. vcap/vfps/vbr: hardware video mode
  // (longest side in pixels, frames per second, top bitrate in bits per second).
  const QUALITY = {
    sharp: { cap: 3840, q: 0.72, fps: 30, vcap: 3840, vfps: 60, vbr: 16e6 },
    balanced: { cap: 2400, q: 0.58, fps: 24, vcap: 2560, vfps: 60, vbr: 8e6 },
    saver: { cap: 1280, q: 0.4, fps: 12, vcap: 1440, vfps: 30, vbr: 2.5e6 },
  };
  const STEPS = [640, 800, 960, 1280, 1600, 1920, 2400, 2880, 3456, 3840];

  const S = {
    code: store.get('code', ''),
    set: Object.assign({ pointer: 1, scroll: 1, reverse: false, quality: 'balanced', mode: 'trackpad', video: 'auto' },
      store.get('settings', {})),
    videoFamilies: [], videoOffered: null, picture: 'jpeg', cursorImg: null,
    ws: null, connected: false, denied: null, retry: 0, retryTimer: 0, wantClosed: false,
    displays: [], display: null, info: {},
    frame: null, frameW: 0, frameH: 0, frames: 0, fps: 0, rtt: null,
    view: { zoom: 1, x: 0.5, y: 0.5 }, viewKey: null, viewTimer: 0,
    ptr: { x: 0.5, y: 0.5 }, ptrLocalT: 0, ptrOn: true, viewOnly: false,
    moveDirty: false, scrollAcc: { x: 0, y: 0 }, dragging: false,
    mods: { ctrl: 'off', alt: 'off', cmd: 'off', shift: 'off' },
    kbOpen: false, composing: false, sheet: null, tickQueued: false, drawDirty: true,
    dpr: Math.min(3, window.devicePixelRatio || 1),
  };
  if (!QUALITY[S.set.quality]) S.set.quality = 'balanced';
  const saveSettings = () => store.set('settings', S.set);

  const app = $('#app'), stage = $('#stage'), canvas = $('#screen'), ctx = canvas.getContext('2d');
  const pad = $('#pad'), padSurface = $('#padSurface'), strip = $('#strip'), bar = $('#bar');
  const kb = $('#kb'), led = $('#led'), ledText = $('#ledText'), zoomChip = $('#zoomChip');
  const toastEl = $('#toast'), switcher = $('#switcher'), scrim = $('#scrim');

  // ------------------------------------------------------------- connection

  // Opened on the Mac itself, this page would control the screen it is shown
  // on: every click it sent would land back on the page and be sent again.
  const ON_THE_MAC = ['127.0.0.1', 'localhost', '::1', '[::1]'].includes(location.hostname);
  const INPUT_TYPES = ['move', 'down', 'up', 'click', 'scroll', 'key', 'mod', 'text', 'paste', 'clip_set'];

  function send(obj) {
    if (S.viewOnly && INPUT_TYPES.includes(obj.t)) return false;
    if (S.ws && S.ws.readyState === 1) { S.ws.send(JSON.stringify(obj)); return true; }
    return false;
  }

  function setLed(state, text) {
    led.dataset.state = state;
    ledText.textContent = text;
    led.classList.remove('quiet');
    clearTimeout(setLed.t);
    if (state === 'on') setLed.t = setTimeout(() => led.classList.add('quiet'), 2500);
  }

  function connect() {
    clearTimeout(S.retryTimer);
    if (!S.code) { showPair(); return; }
    if (S.ws) return;
    S.wantClosed = false;
    S.denied = null;
    setLed('wait', 'Connecting');
    const ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws');
    ws.binaryType = 'arraybuffer';
    S.ws = ws;
    ws.onopen = () => ws.send(JSON.stringify({
      t: 'hello', code: S.code, local: ON_THE_MAC,
      video: S.set.video === 'off' ? [] : S.videoFamilies,
    }));
    ws.onmessage = (ev) => {
      if (typeof ev.data === 'string') {
        let m; try { m = JSON.parse(ev.data); } catch (e) { return; }
        onJson(m);
      } else if (ev.data.byteLength > 0 && new Uint8Array(ev.data, 0, 1)[0] === 2) {
        onVideo(ev.data);
      } else {
        onFrame(ev.data);
      }
    };
    ws.onclose = (ev) => {
      if (S.ws !== ws) return;
      S.ws = null; S.connected = false; S.dragging = false;
      closeDecoder(); S.picture = 'jpeg';
      switcher.hidden = true;
      if (S.denied === 'code' || ev.code === 4401) {
        S.code = ''; store.del('code');
        showPair('That code did not match. Check it on the Mac and try again.');
        return;
      }
      if (S.denied === 'locked' || ev.code === 4429) {
        showPair('Too many wrong codes. Wait a minute, then try again.');
        return;
      }
      if (S.wantClosed) return;
      setLed('off', 'Reconnecting');
      S.retry = Math.min(S.retry + 1, 6);
      S.retryTimer = setTimeout(connect, Math.min(5000, 400 * Math.pow(1.7, S.retry)));
    };
    ws.onerror = () => { /* onclose follows */ };
  }

  function disconnect() {
    S.wantClosed = true;
    clearTimeout(S.retryTimer);
    if (S.ws) { try { S.ws.close(); } catch (e) { /* ignore */ } }
  }

  function onJson(m) {
    switch (m.t) {
      case 'welcome':
        S.connected = true; S.retry = 0; S.info = m;
        S.displays = m.displays || [];
        S.display = S.displays.find((d) => d.id === store.get('display', m.display)) ||
          S.displays.find((d) => d.id === m.display) || S.displays[0] || null;
        S.viewKey = null;
        S.viewOnly = !!m.view_only;
        $('#viewOnly').hidden = !S.viewOnly;
        S.videoOffered = m.video || null;
        S.picture = S.videoOffered ? 'video' : 'jpeg';
        V.errors = 0;
        hidePair();
        setLed('on', 'Connected');
        buildDisplayPicker();
        layout();
        requestView(true);
        if (S.picture === 'video') send({ t: 'stream', mode: 'video' });
        break;
      case 'vconfig': onVideoConfig(m); break;
      case 'vstop':
        closeDecoder(); S.picture = 'jpeg'; S.viewKey = null; requestView(true);
        toast('Switched to still images. ' + (m.reason || ''), 5000, true);
        break;
      case 'cshape': onCursorShape(m); break;
      case 'denied': S.denied = m.reason; break;
      case 'cursor': serverCursor(m.x, m.y, m.on); break;
      case 'clip': $('#clipMac').value = m.s || ''; break;
      case 'pong': S.rtt = Math.round(performance.now() - m.ts); break;
      case 'error': toast(m.msg, 7000, true); break;
    }
  }

  setInterval(() => {
    if (S.connected) send({ t: 'ping', ts: performance.now() });
    S.fps = S.frames; S.frames = 0;
    if (S.sheet === 'settings') renderStats();
  }, 1000);

  document.addEventListener('visibilitychange', () => {
    if (document.hidden) disconnect(); else { S.retry = 0; connect(); }
  });
  window.addEventListener('online', () => { S.retry = 0; if (!S.ws && !document.hidden) connect(); });

  // ------------------------------------------------------ frames and drawing

  let decodeChain = Promise.resolve();

  function decode(blob) {
    if (window.createImageBitmap) return createImageBitmap(blob);
    return new Promise((res, rej) => {
      const img = new Image(), url = URL.createObjectURL(blob);
      img.onload = () => { URL.revokeObjectURL(url); res(img); };
      img.onerror = (e) => { URL.revokeObjectURL(url); rej(e); };
      img.src = url;
    });
  }

  function onFrame(buf) {
    if (buf.byteLength < 12) return;
    const dv = new DataView(buf);
    if (dv.getUint8(0) !== 1) return;
    const seq = dv.getUint32(1, true);
    const cx = dv.getUint16(5, true) / 65535, cy = dv.getUint16(7, true) / 65535;
    const on = (dv.getUint8(9) & 1) === 1;
    const blob = new Blob([new Uint8Array(buf, 10)], { type: 'image/jpeg' });
    decodeChain = decodeChain.then(() => decode(blob)).then((img) => {
      if (S.frame && S.frame.close) S.frame.close();
      S.frame = img;
      S.frameW = img.width || img.naturalWidth; S.frameH = img.height || img.naturalHeight;
      S.frames++;
      serverCursor(cx, cy, on);
      dirty();
    }).catch(() => { /* a broken frame is skipped */ }).then(() => { send({ t: 'ack', seq }); });
  }

  // Hardware video: the Mac sends H.264, this phone's own decoder turns it
  // back into pictures. Browsers only offer the decoder on a secure page.
  const V = { dec: null, cfg: null, needKey: true, errors: 0 };

  async function probeVideo() {
    if (!('VideoDecoder' in window) || !('EncodedVideoChunk' in window)) return;
    try {
      const r = await VideoDecoder.isConfigSupported({ codec: 'avc1.640028', optimizeForLatency: true });
      if (r && r.supported) S.videoFamilies.push('h264');
    } catch (e) { /* no hardware video here */ }
  }

  function closeDecoder() {
    if (V.dec) { try { V.dec.close(); } catch (e) { /* already closed */ } }
    V.dec = null; V.needKey = true;
  }

  function onVideoConfig(m) {
    closeDecoder();
    V.cfg = m;
    const cfg = { codec: m.codec, optimizeForLatency: true };
    if (m.width && m.height) { cfg.codedWidth = m.width; cfg.codedHeight = m.height; }
    if (m.description) cfg.description = Uint8Array.from(atob(m.description), (c) => c.charCodeAt(0));
    try {
      V.dec = new VideoDecoder({ output: onVideoFrame, error: onVideoError });
      V.dec.configure(cfg);
    } catch (e) { onVideoError(e); }
  }

  function onVideo(buf) {
    if (buf.byteLength < 15) return;
    const dv = new DataView(buf);
    const key = (dv.getUint8(1) & 1) === 1, seq = dv.getUint32(2, true);
    if (!V.dec || V.dec.state !== 'configured' || (V.needKey && !key)) { send({ t: 'ack', seq }); return; }
    V.needKey = false;
    try {
      V.dec.decode(new EncodedVideoChunk({ type: key ? 'key' : 'delta', timestamp: seq, data: new Uint8Array(buf, 14) }));
    } catch (e) { send({ t: 'ack', seq }); onVideoError(e); }
  }

  function onVideoFrame(frame) {
    if (S.frame && S.frame.close) S.frame.close();
    S.frame = frame;
    S.frameW = frame.displayWidth; S.frameH = frame.displayHeight;
    S.frames++;
    V.errors = 0;
    send({ t: 'ack', seq: frame.timestamp });
    dirty();
  }

  function onVideoError() {
    V.errors++;
    closeDecoder();
    if (S.picture !== 'video') return;
    if (V.errors >= 3 || !V.cfg) {          // this phone cannot play the stream: use still images
      S.picture = 'jpeg'; S.viewKey = null;
      send({ t: 'stream', mode: 'jpeg' });
      requestView(true);
      toast('Hardware video failed on this phone. Using still images.', 5000, true);
      return;
    }
    onVideoConfig(V.cfg);
    send({ t: 'kf' });
  }

  function onCursorShape(m) {
    if (!m.png) return;
    const img = new Image();
    img.onload = () => { S.cursorImg = { img, w: m.w || img.width, h: m.h || img.height, hx: m.hx || 0, hy: m.hy || 0 }; dirty(); };
    img.src = 'data:image/png;base64,' + m.png;
  }

  // The Mac is the source of truth for the pointer, except while this
  // phone is the thing moving it.
  function serverCursor(x, y, on) {
    S.ptrOn = !!on;
    if (performance.now() - S.ptrLocalT < 600 || S.moveDirty) return;
    if (Math.abs(x - S.ptr.x) > 0.0005 || Math.abs(y - S.ptr.y) > 0.0005) {
      S.ptr.x = x; S.ptr.y = y; dirty();
    }
  }

  function geom() {
    const sw = stage.clientWidth, sh = stage.clientHeight;
    const d = S.display, a = d ? d.w / d.h : 1.6;
    const bw = Math.min(sw, sh * a), bh = bw / a;
    const rw = bw * S.view.zoom, rh = bh * S.view.zoom;
    return { sw, sh, bw, bh, rw, rh, x0: sw / 2 - S.view.x * rw, y0: sh / 2 - S.view.y * rh };
  }

  function clampView() {
    const g = geom(), v = S.view;
    v.x = g.rw <= g.sw ? 0.5 : clamp(v.x, g.sw / (2 * g.rw), 1 - g.sw / (2 * g.rw));
    v.y = g.rh <= g.sh ? 0.5 : clamp(v.y, g.sh / (2 * g.rh), 1 - g.sh / (2 * g.rh));
  }

  function toNorm(clientX, clientY) {
    const r = stage.getBoundingClientRect(), g = geom();
    return {
      x: clamp((clientX - r.left - g.x0) / g.rw, 0, 1),
      y: clamp((clientY - r.top - g.y0) / g.rh, 0, 1),
    };
  }

  function dirty() { S.drawDirty = true; needTick(); }
  function needTick() {
    if (!S.tickQueued) { S.tickQueued = true; requestAnimationFrame(tick); }
  }

  let lastTickT = 0;
  function tick(now) {
    S.tickQueued = false;
    const dt = lastTickT ? Math.min(50, now - lastTickT) : 16;
    lastTickT = now;
    stepMomentum(dt);
    flushOutput();
    if (S.drawDirty) { S.drawDirty = false; draw(); }
    if (G.mom) needTick(); else lastTickT = 0;
  }

  function draw() {
    const g = geom(), dpr = S.dpr;
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.fillStyle = '#0c0d0f';
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    if (S.frame) {
      ctx.imageSmoothingEnabled = true;
      ctx.imageSmoothingQuality = 'high';
      ctx.drawImage(S.frame, g.x0, g.y0, g.rw, g.rh);
    } else {
      ctx.fillStyle = '#a3a7ae';
      ctx.font = '15px -apple-system, system-ui, sans-serif';
      ctx.textAlign = 'center';
      ctx.fillText(S.connected ? 'Waiting for the Mac\u2019s screen' : 'Not connected to the Mac', g.sw / 2, g.sh / 2);
    }
    if (S.frame && S.ptrOn) drawPointer(g.x0 + S.ptr.x * g.rw, g.y0 + S.ptr.y * g.rh);
  }

  function drawPointer(x, y) {
    ctx.save();
    ctx.translate(x, y);
    if (S.dragging) {
      ctx.beginPath(); ctx.arc(0, 0, 15, 0, Math.PI * 2);
      ctx.strokeStyle = '#3ddc6a'; ctx.lineWidth = 2.5; ctx.stroke();
    }
    if (S.cursorImg) {                       // the Mac's real pointer shape
      const c = S.cursorImg, k = 1.1;
      ctx.drawImage(c.img, -c.hx * k, -c.hy * k, c.w * k, c.h * k);
      ctx.restore();
      return;
    }
    ctx.scale(1.15, 1.15);
    ctx.beginPath();
    ctx.moveTo(0, 0); ctx.lineTo(0, 16.5); ctx.lineTo(4.2, 12.8); ctx.lineTo(7.2, 19.6);
    ctx.lineTo(9.9, 18.4); ctx.lineTo(6.9, 11.8); ctx.lineTo(12.2, 11.8); ctx.closePath();
    ctx.lineJoin = 'round';
    ctx.lineWidth = 2.2; ctx.strokeStyle = '#ffffff'; ctx.stroke();
    ctx.fillStyle = '#000000'; ctx.fill();
    ctx.restore();
  }

  // Ask the Mac for only as many pixels as this screen can show at the
  // current zoom, so zooming in gets sharper instead of blurrier.
  function requestView(now) {
    clearTimeout(S.viewTimer);
    if (!now) { S.viewTimer = setTimeout(() => requestView(true), 220); return; }
    const d = S.display;
    if (!d || !S.connected) return;
    const q = QUALITY[S.set.quality], g = geom();
    if (S.picture === 'video') {
      // Video streams at one fixed size per setting; zooming just magnifies it.
      const vkey = ['v', d.id, q.vcap, q.vfps, q.vbr].join('|');
      if (vkey === S.viewKey) return;
      S.viewKey = vkey;
      send({ t: 'view', display: d.id, max_dim: q.vcap, fps: q.vfps, vbitrate: q.vbr });
      return;
    }
    const limit = Math.min(q.cap, d.px_w || q.cap);
    const need = g.rw * S.dpr;
    let px = STEPS.find((s) => s >= need * 0.98) || STEPS[STEPS.length - 1];
    px = Math.min(px, limit);
    const maxDim = Math.round(px * Math.max(1, d.h / d.w));
    const key = [d.id, maxDim, q.q, q.fps].join('|');
    if (key === S.viewKey) return;
    S.viewKey = key;
    send({ t: 'view', display: d.id, max_dim: maxDim, quality: q.q, fps: q.fps });
  }

  // ----------------------------------------------------------------- layout

  function layout() {
    const vv = window.visualViewport;
    const h = vv ? vv.height : window.innerHeight;
    const w = vv ? vv.width : window.innerWidth;
    const top = vv ? vv.offsetTop : 0;
    const root = document.documentElement;
    const kbInset = Math.max(0, root.clientHeight - h - top);
    root.style.setProperty('--vvh', h + 'px');
    root.style.setProperty('--vvtop', top + 'px');
    root.style.setProperty('--kb', kbInset + 'px');
    app.style.top = top + 'px';
    app.style.height = h + 'px';

    // Whatever height the Mac's screen does not need becomes a trackpad.
    const d = S.display, aspect = d ? d.w / d.h : 1.6;
    const spare = h - bar.offsetHeight - w / aspect;
    const padH = spare >= 140 ? Math.round(Math.min(spare, 300)) : 0;
    pad.style.height = padH ? padH + 'px' : '';
    app.dataset.layout = padH ? 'pad' : 'overlay';

    const sw = stage.clientWidth, sh = stage.clientHeight;
    S.dpr = Math.min(3, window.devicePixelRatio || 1);
    const cw = Math.max(1, Math.round(sw * S.dpr)), ch = Math.max(1, Math.round(sh * S.dpr));
    if (canvas.width !== cw || canvas.height !== ch) { canvas.width = cw; canvas.height = ch; }
    clampView();
    requestView(false);
    dirty();
  }

  window.addEventListener('resize', layout);
  window.addEventListener('orientationchange', () => setTimeout(layout, 60));
  if (window.visualViewport) {
    visualViewport.addEventListener('resize', layout);
    visualViewport.addEventListener('scroll', layout);
  }

  function updateZoomChip() {
    const z = S.view.zoom;
    zoomChip.hidden = z < 1.05;
    zoomChip.firstChild.nodeValue = z.toFixed(1) + '\u00d7 ';
  }
  zoomChip.addEventListener('click', () => {
    S.view.zoom = 1; clampView(); updateZoomChip(); requestView(false); dirty();
  });

  // ------------------------------------------------- pointer / scroll output

  function activeMods(consume) {
    const out = [];
    for (const k of Object.keys(S.mods)) {
      if (S.mods[k] !== 'off') {
        out.push(k);
        if (consume && S.mods[k] === 'once') S.mods[k] = 'off';
      }
    }
    if (consume) renderMods();
    return out;
  }

  function setPtr(p) {
    S.ptr.x = clamp(p.x, 0, 1); S.ptr.y = clamp(p.y, 0, 1);
    S.ptrLocalT = performance.now(); S.ptrOn = true;
    S.moveDirty = true;
    dirty();
  }

  function movePtrBy(dx, dy, dt) {
    const v = Math.hypot(dx, dy) / dt;                       // finger speed, px per ms
    const gain = S.set.pointer * clamp(0.7 + 1.7 * v, 0.7, 3.6);
    const g = geom();
    setPtr({ x: S.ptr.x + dx * gain / g.rw, y: S.ptr.y + dy * gain / g.rh });
    followPointer();
  }

  // When zoomed in, the view pans to keep the pointer on screen.
  function followPointer() {
    if (S.view.zoom <= 1.001) return;
    const g = geom(), m = Math.min(g.sw, g.sh) * 0.14;
    const sx = g.x0 + S.ptr.x * g.rw, sy = g.y0 + S.ptr.y * g.rh;
    if (sx < m) S.view.x -= (m - sx) / g.rw; else if (sx > g.sw - m) S.view.x += (sx - (g.sw - m)) / g.rw;
    if (sy < m) S.view.y -= (m - sy) / g.rh; else if (sy > g.sh - m) S.view.y += (sy - (g.sh - m)) / g.rh;
    clampView();
  }

  function flushMove() {
    if (!S.moveDirty) return;
    S.moveDirty = false;
    send({ t: 'move', x: +S.ptr.x.toFixed(5), y: +S.ptr.y.toFixed(5) });
  }

  // dx, dy in Mac points. Finger down = positive dy = content follows the finger.
  function scrollBy(dx, dy) {
    const s = S.set.reverse ? -1 : 1;
    S.scrollAcc.x += dx * s; S.scrollAcc.y += dy * s;
    needTick();
  }

  function flushOutput() {
    flushMove();
    const a = S.scrollAcc, ix = Math.trunc(a.x), iy = Math.trunc(a.y);
    if (ix || iy) { a.x -= ix; a.y -= iy; send({ t: 'scroll', dx: ix, dy: iy }); }
  }

  function click(button, n) {
    flushMove();
    send({ t: 'click', b: button, x: +S.ptr.x.toFixed(5), y: +S.ptr.y.toFixed(5), n: n || 1, mods: activeMods(true) });
  }

  function startDrag() {
    flushMove();
    S.dragging = true;
    padSurface.classList.add('dragging');
    send({ t: 'down', b: 'left', x: +S.ptr.x.toFixed(5), y: +S.ptr.y.toFixed(5), n: 1, mods: activeMods(true) });
    dirty();
  }

  function endDrag() {
    flushMove();
    S.dragging = false;
    padSurface.classList.remove('dragging');
    send({ t: 'up', b: 'left', x: +S.ptr.x.toFixed(5), y: +S.ptr.y.toFixed(5) });
    dirty();
  }

  // --------------------------------------------------------------- gestures
  //
  // Trackpad mode (and the pad, always):
  //   drag = move pointer, tap = click, tap twice = double click,
  //   tap then drag, or hold then drag = drag, two-finger tap = right click,
  //   two-finger drag = scroll, pinch (on the screen) = zoom this view.
  // Touch mode (on the screen):
  //   tap = click there, drag = scroll, hold = right click,
  //   tap then drag = drag, two fingers = zoom and pan this view.

  const SLOP = 8;
  const G = { touches: new Map(), g: null, lastTap: null, mom: null };

  const isDirect = (g) => S.set.mode === 'touch' && g.surface === 'stage';
  const two = () => { const it = G.touches.values(); return [it.next().value, it.next().value]; };

  function onDown(e, surface) {
    if (e.pointerType === 'mouse' && e.button !== 0) return;
    e.preventDefault();
    if (S.viewOnly) return;
    try { e.currentTarget.setPointerCapture(e.pointerId); } catch (err) { /* not capturable */ }
    G.mom = null;
    $('#padHint').classList.add('gone');
    const now = performance.now();
    const t = { x: e.clientX, y: e.clientY, sx: e.clientX, sy: e.clientY };
    G.touches.set(e.pointerId, t);
    const n = G.touches.size;
    if (n === 1 || !G.g) {
      const lt = G.lastTap;
      const g = G.g = {
        surface, kind: null, moved: false, max: 1, t0: now, lastT: now, travel: 0,
        vel: { x: 0, y: 0 }, velT: 0,
        tapDrag: !!(lt && lt.surface === surface && now - lt.t < 300 && Math.hypot(lt.x - t.x, lt.y - t.y) < 44),
      };
      g.long = setTimeout(() => longPress(g, t), 480);
      return;
    }
    const g = G.g;
    clearTimeout(g.long);
    g.max = Math.max(g.max, n);
    if (n === 2 && g.kind !== 'drag' && g.kind !== 'done' && g.surface !== 'strip') {
      const [a, b] = two();
      g.kind = 'two';
      g.d0 = g.dPrev = Math.hypot(a.x - b.x, a.y - b.y);
      g.c0 = g.cPrev = { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
      g.travel = 0;
    }
  }

  function longPress(g, t) {
    if (G.g !== g || g.moved || G.touches.size !== 1 || g.surface === 'strip') return;
    if (isDirect(g)) {
      setPtr(toNorm(t.sx, t.sy));
      click('right', 1);
      g.kind = 'done';
    } else {
      g.kind = 'drag'; g.moved = true;
      startDrag();
    }
  }

  function onMove(e) {
    const t = G.touches.get(e.pointerId), g = G.g;
    if (!t || !g) return;
    e.preventDefault();
    const now = performance.now();
    const dx = e.clientX - t.x, dy = e.clientY - t.y;
    t.x = e.clientX; t.y = e.clientY;
    if (g.kind === 'done') return;
    const dt = Math.max(1, now - g.lastT);
    const n = G.touches.size;

    if (n === 1) {
      if (g.kind === 'two' || g.kind === 'scroll' || g.kind === 'pinch') return;
      if (!g.moved) {
        if (Math.hypot(t.x - t.sx, t.y - t.sy) < SLOP) return;
        g.moved = true;
        clearTimeout(g.long);
        if (g.surface === 'strip') g.kind = 'strip';
        else if (g.tapDrag) {
          g.kind = 'drag';
          if (isDirect(g)) setPtr(toNorm(t.sx, t.sy));
          startDrag();
        } else g.kind = isDirect(g) ? 'dscroll' : 'move';
      }
      g.lastT = now;
      if (g.kind === 'move') movePtrBy(dx, dy, dt);
      else if (g.kind === 'drag') { if (isDirect(g)) setPtr(toNorm(t.x, t.y)); else movePtrBy(dx, dy, dt); }
      else if (g.kind === 'dscroll') {
        const d = S.display, k = d ? d.w / geom().rw : 1;     // content tracks the finger 1:1
        scrollBy(dx * k, dy * k); trackVel(g, dx * k, dy * k, dt, now);
      } else if (g.kind === 'strip') {
        const k = 3 * S.set.scroll;
        scrollBy(0, dy * k); trackVel(g, 0, dy * k, dt, now);
      }
      return;
    }

    if (n === 2 && (g.kind === 'two' || g.kind === 'scroll' || g.kind === 'pinch')) {
      const [a, b] = two();
      const c = { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
      const d = Math.hypot(a.x - b.x, a.y - b.y);
      const cdx = c.x - g.cPrev.x, cdy = c.y - g.cPrev.y;
      g.travel += Math.hypot(cdx, cdy);
      if (g.kind === 'two') {
        const spread = Math.abs(d - g.d0), pan = Math.hypot(c.x - g.c0.x, c.y - g.c0.y);
        const onStage = g.surface === 'stage';
        if (onStage && spread > 24 && spread > pan * 1.2) g.kind = 'pinch';
        else if (pan > 10) g.kind = isDirect(g) ? 'pinch' : 'scroll';
        if (g.kind === 'two') { g.cPrev = c; g.dPrev = d; return; }
        g.moved = true;
      }
      g.lastT = now;
      if (g.kind === 'scroll') {
        const k = 2.4 * S.set.scroll;
        scrollBy(cdx * k, cdy * k); trackVel(g, cdx * k, cdy * k, dt, now);
      } else {
        zoomAt(c, g.dPrev > 0 ? d / g.dPrev : 1, cdx, cdy);
      }
      g.cPrev = c; g.dPrev = d;
    }
  }

  function onUp(e) {
    const t = G.touches.get(e.pointerId);
    if (!t) return;
    G.touches.delete(e.pointerId);
    const g = G.g;
    if (!g) return;
    if (G.touches.size >= 1) {
      if (g.kind === 'scroll') { startMomentum(g); g.kind = 'done'; }
      else if (g.kind === 'pinch') g.kind = 'done';
      return;
    }
    clearTimeout(g.long);
    G.g = null;
    if (g.kind === 'drag') { endDrag(); return; }
    if (g.kind === 'dscroll' || g.kind === 'strip' || g.kind === 'scroll') { startMomentum(g); return; }
    if (g.kind === 'done' || g.kind === 'move' || g.kind === 'pinch') return;
    if (e.type === 'pointercancel' || performance.now() - g.t0 > 600 || g.surface === 'strip') return;

    if (g.max === 1) {
      const lt = G.lastTap;
      let n = 1;
      if (lt && lt.surface === g.surface && g.t0 - lt.t < 320 && Math.hypot(lt.x - t.sx, lt.y - t.sy) < 44) n = Math.min(3, lt.n + 1);
      G.lastTap = { t: performance.now(), x: t.sx, y: t.sy, n, surface: g.surface };
      if (isDirect(g)) setPtr(toNorm(t.sx, t.sy));
      click('left', n);
    } else if (g.max === 2 && g.travel < 14) {
      if (isDirect(g)) setPtr(toNorm(g.c0.x, g.c0.y));
      click('right', 1);
    }
  }

  function zoomAt(c, factor, cdx, cdy) {
    const r = stage.getBoundingClientRect();
    const px = c.x - r.left, py = c.y - r.top;
    const g0 = geom();
    // The point of the Mac screen that was under the fingers stays under them.
    const nx = (px - cdx - g0.x0) / g0.rw, ny = (py - cdy - g0.y0) / g0.rh;
    S.view.zoom = clamp(S.view.zoom * factor, 1, 8);
    const g1 = geom();
    S.view.x = nx - (px - g1.sw / 2) / g1.rw;
    S.view.y = ny - (py - g1.sh / 2) / g1.rh;
    clampView(); updateZoomChip(); requestView(false); dirty();
  }

  function trackVel(g, sx, sy, dt, now) {
    g.vel.x = g.vel.x * 0.6 + (sx / dt) * 0.4;
    g.vel.y = g.vel.y * 0.6 + (sy / dt) * 0.4;
    g.velT = now;
  }

  function startMomentum(g) {
    if (performance.now() - g.velT > 90) return;
    if (Math.hypot(g.vel.x, g.vel.y) < 0.35) return;
    G.mom = { vx: g.vel.x, vy: g.vel.y };
    needTick();
  }

  function stepMomentum(dt) {
    const m = G.mom;
    if (!m) return;
    scrollBy(m.vx * dt, m.vy * dt);
    const decay = Math.exp(-dt / 325);
    m.vx *= decay; m.vy *= decay;
    if (Math.hypot(m.vx, m.vy) < 0.03) G.mom = null;
  }

  for (const [el, name] of [[stage, 'stage'], [padSurface, 'pad'], [strip, 'strip']]) {
    el.addEventListener('pointerdown', (e) => {
      if (e.target.closest('button')) return;
      onDown(e, name);
    });
    el.addEventListener('pointermove', onMove);
    el.addEventListener('pointerup', onUp);
    el.addEventListener('pointercancel', onUp);
    el.addEventListener('contextmenu', (e) => e.preventDefault());
  }
  stage.addEventListener('wheel', (e) => {
    e.preventDefault();
    if (S.viewOnly) return;
    scrollBy(-e.deltaX, -e.deltaY);
  }, { passive: false });
  for (const ev of ['gesturestart', 'gesturechange', 'gestureend']) {
    document.addEventListener(ev, (e) => e.preventDefault());
  }
  document.addEventListener('dblclick', (e) => e.preventDefault());

  // -------------------------------------------------------- keys and typing

  function sendKey(k, mods) {
    send({ t: 'key', k, mods: (mods || []).concat(activeMods(true)) });
  }

  function typeText(s) {
    if (!s) return;
    const held = activeMods(false);
    if (held.length && s.length === 1 && s !== ' ') { sendKey(s.toLowerCase()); return; }   // e.g. command, then c
    if (held.length && s === ' ') { sendKey('space'); return; }
    send({ t: 'text', s });
  }

  function renderMods() {
    for (const b of document.querySelectorAll('.key.mod')) {
      const st = S.mods[b.dataset.mod];
      b.dataset.state = st;
      b.setAttribute('aria-pressed', st === 'off' ? 'false' : 'true');
    }
  }

  // Key bar. Keys fire on release so the row can still be swiped sideways;
  // holding a key repeats it.
  const hold = { id: null, btn: null, timer: 0, rep: 0, repeated: false };
  function releaseHold() {
    clearTimeout(hold.timer); clearInterval(hold.rep);
    if (hold.btn) hold.btn.classList.remove('down');
    hold.id = null; hold.btn = null;
  }
  const keysEl = $('#keys');
  keysEl.addEventListener('pointerdown', (e) => {
    const b = e.target.closest('.key');
    if (!b) return;
    releaseHold();
    hold.id = e.pointerId; hold.btn = b; hold.repeated = false;
    b.classList.add('down');
    if (b.dataset.key) {
      hold.timer = setTimeout(() => {
        hold.repeated = true;
        sendKey(b.dataset.key);
        hold.rep = setInterval(() => send({ t: 'key', k: b.dataset.key, mods: activeMods(false) }), 70);
      }, 420);
    }
  });
  keysEl.addEventListener('pointerup', (e) => {
    if (e.pointerId !== hold.id) return;
    const b = hold.btn, repeated = hold.repeated;
    releaseHold();
    if (!b || repeated) return;
    if (b.dataset.mod) {
      const m = b.dataset.mod, st = S.mods[m];
      S.mods[m] = st === 'off' ? 'once' : st === 'once' ? 'lock' : 'off';
      renderMods();
    } else if (b.dataset.key) {
      sendKey(b.dataset.key);
    } else if (b.id === 'moreKey') {
      app.classList.toggle('tools-open');
      layout();
    }
  });
  keysEl.addEventListener('pointercancel', releaseHold);
  keysEl.addEventListener('pointerleave', (e) => { if (e.pointerId === hold.id) releaseHold(); });
  // Tapping the deck must not take focus (and the phone keyboard) away.
  bar.addEventListener('mousedown', (e) => e.preventDefault());

  // Live typing: an off-screen textarea catches the phone keyboard. It always
  // holds one invisible character so that backspace has something to delete.
  const SENT = '\u200b';
  function resetKb() { kb.value = SENT; try { kb.setSelectionRange(1, 1); } catch (e) { /* ignore */ } }
  function drainKb() {
    const v = kb.value;
    if (v === SENT) return;
    if (v === '') sendKey('backspace');
    else typeText(v.split(SENT).join(''));
    resetKb();
  }

  kb.addEventListener('focus', () => { S.kbOpen = true; resetKb(); renderTools(); });
  kb.addEventListener('blur', () => { S.kbOpen = false; renderTools(); });
  kb.addEventListener('compositionstart', () => { S.composing = true; });
  kb.addEventListener('compositionend', () => { S.composing = false; setTimeout(drainKb, 0); });
  kb.addEventListener('beforeinput', (e) => {
    if (S.composing || e.isComposing) return;
    switch (e.inputType) {
      case 'insertText':
        if (e.data != null) { e.preventDefault(); typeText(e.data); }
        break;
      case 'insertLineBreak': case 'insertParagraph': e.preventDefault(); sendKey('return'); break;
      case 'deleteContentBackward': e.preventDefault(); sendKey('backspace'); break;
      case 'deleteWordBackward': e.preventDefault(); sendKey('backspace', ['alt']); break;
      case 'deleteSoftLineBackward': case 'deleteHardLineBackward': e.preventDefault(); sendKey('backspace', ['cmd']); break;
      case 'deleteContentForward': e.preventDefault(); sendKey('delete'); break;
      default: break;   // paste, autocorrect replacements, dictation: handled in 'input'
    }
  });
  kb.addEventListener('input', () => { if (!S.composing) drainKb(); });

  const HARD_KEYS = {
    Escape: 'escape', Tab: 'tab', ArrowLeft: 'left', ArrowRight: 'right', ArrowUp: 'up', ArrowDown: 'down',
    Home: 'home', End: 'end', PageUp: 'pageup', PageDown: 'pagedown', Delete: 'delete',
    F1: 'f1', F2: 'f2', F3: 'f3', F4: 'f4', F5: 'f5', F6: 'f6', F7: 'f7', F8: 'f8', F9: 'f9', F10: 'f10', F11: 'f11', F12: 'f12',
  };
  kb.addEventListener('keydown', (e) => {          // hardware keyboards
    if (e.isComposing) return;
    const mods = [];
    if (e.metaKey) mods.push('cmd');
    if (e.ctrlKey) mods.push('ctrl');
    if (e.altKey) mods.push('alt');
    if (e.shiftKey) mods.push('shift');
    const k = HARD_KEYS[e.key];
    if (k) { e.preventDefault(); sendKey(k, mods); return; }
    const chord = e.metaKey || e.ctrlKey;
    if (chord && e.key.length === 1) { e.preventDefault(); sendKey(e.key.toLowerCase(), mods); return; }
    if (chord && (e.key === 'Enter' || e.key === 'Backspace')) {
      e.preventDefault(); sendKey(e.key === 'Enter' ? 'return' : 'backspace', mods);
    }
  });

  // ------------------------------------------------------------------ tools

  function renderTools() {
    const mode = $('[data-tool="mode"]');
    const touch = S.set.mode === 'touch';
    mode.setAttribute('aria-pressed', touch ? 'true' : 'false');
    $('#modeLabel').textContent = touch ? 'Touch' : 'Trackpad';
    $('#modeIcon').setAttribute('d', touch
      ? 'M9 11V5.5a1.5 1.5 0 0 1 3 0V10l5.2 1.2a2 2 0 0 1 1.5 2.3l-.9 5A3 3 0 0 1 14.9 21H11a3 3 0 0 1-2.4-1.2l-3.9-5.2a1.4 1.4 0 0 1 2.1-1.8z'
      : 'M6 3.5v15l4-3.6 2.6 5.6 2.3-1-2.6-5.6H18z');
    $('[data-tool="keyboard"]').setAttribute('aria-pressed', S.kbOpen ? 'true' : 'false');
  }

  $('#tools').addEventListener('click', (e) => {
    const b = e.target.closest('button');
    if (!b) return;
    switch (b.dataset.tool) {
      case 'mode':
        S.set.mode = S.set.mode === 'touch' ? 'trackpad' : 'touch';
        saveSettings(); renderTools();
        toast(S.set.mode === 'touch'
          ? 'Touch: tap where you want to click, drag to scroll, hold for right click'
          : 'Trackpad: drag to move the pointer, tap to click, two fingers to scroll', 3200);
        break;
      case 'keyboard':
        if (S.kbOpen) kb.blur(); else kb.focus({ preventScroll: true });
        break;
      case 'type': openSheet('type'); $('#compose').focus(); break;
      case 'shortcuts': openSheet('shortcuts'); break;
      case 'clip': openSheet('clip'); send({ t: 'clip_get' }); break;
      case 'settings': openSheet('settings'); break;
    }
  });
  led.addEventListener('click', () => openSheet('settings'));

  // ----------------------------------------------------------------- sheets

  function openSheet(name) {
    closeSheet();
    S.sheet = name;
    $('#sheet-' + name).hidden = false;
    scrim.hidden = false;
    if (name === 'settings') renderSettings();
  }
  function closeSheet() {
    if (!S.sheet) return;
    const el = $('#sheet-' + S.sheet);
    el.hidden = true; scrim.hidden = true; S.sheet = null;
    if (document.activeElement && el.contains(document.activeElement)) document.activeElement.blur();
  }
  scrim.addEventListener('click', closeSheet);
  for (const b of document.querySelectorAll('[data-close]')) b.addEventListener('click', closeSheet);

  let toastTimer = 0;
  function toast(msg, ms, bad) {
    toastEl.textContent = msg;
    toastEl.classList.toggle('bad', !!bad);
    toastEl.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { toastEl.hidden = true; }, ms || 2200);
  }

  // Type sheet
  const compose = $('#compose');
  function sendCompose(how) {
    const s = compose.value;
    if (!s) { compose.focus(); return; }
    if (!S.connected) { toast('Not connected to the Mac. Nothing was sent.', 3000, true); return; }
    if (how === 'paste') send({ t: 'paste', s });
    else send({ t: 'text', s: how === 'return' ? s + '\n' : s });
    compose.value = '';
    compose.focus();
  }
  $('#composeSend').addEventListener('click', () => sendCompose('type'));
  $('#composeSendReturn').addEventListener('click', () => sendCompose('return'));
  $('#composePaste').addEventListener('click', () => sendCompose('paste'));

  // Shortcuts sheet
  const SHORTCUTS = [
    ['Copy', '\u2318C', 'c', ['cmd']], ['Paste', '\u2318V', 'v', ['cmd']], ['Cut', '\u2318X', 'x', ['cmd']],
    ['Undo', '\u2318Z', 'z', ['cmd']], ['Redo', '\u21e7\u2318Z', 'z', ['cmd', 'shift']], ['Select all', '\u2318A', 'a', ['cmd']],
    ['Switch apps', '\u2318\u21e5', '@switcher', []], ['Next window', '\u2318`', '`', ['cmd']], ['Spotlight', '\u2318 space', 'space', ['cmd']],
    ['Mission Control', '\u2303\u2191', 'up', ['ctrl']], ['Desktop left', '\u2303\u2190', 'left', ['ctrl']], ['Desktop right', '\u2303\u2192', 'right', ['ctrl']],
    ['Save', '\u2318S', 's', ['cmd']], ['Find', '\u2318F', 'f', ['cmd']], ['New tab', '\u2318T', 't', ['cmd']],
    ['Close tab', '\u2318W', 'w', ['cmd']], ['Reload', '\u2318R', 'r', ['cmd']], ['Full screen', '\u2303\u2318F', 'f', ['ctrl', 'cmd']],
    ['Screenshot tools', '\u21e7\u23185', '5', ['cmd', 'shift']], ['Hide app', '\u2318H', 'h', ['cmd']], ['Minimize', '\u2318M', 'm', ['cmd']],
    ['New window', '\u2318N', 'n', ['cmd']], ['Force quit', '\u2325\u2318 esc', 'escape', ['alt', 'cmd']], ['Quit app', '\u2318Q', 'q', ['cmd']],
  ];
  const grid = $('#shortcutGrid');
  SHORTCUTS.forEach((sc, i) => {
    const b = document.createElement('button');
    b.type = 'button'; b.dataset.i = i;
    const name = document.createElement('span'); name.textContent = sc[0];
    const keys = document.createElement('small'); keys.textContent = sc[1];
    b.append(name, keys);
    grid.append(b);
  });
  grid.addEventListener('click', (e) => {
    const b = e.target.closest('button');
    if (!b) return;
    const sc = SHORTCUTS[+b.dataset.i];
    if (!S.connected) { toast('Not connected to the Mac. Nothing was sent.', 3000, true); return; }
    closeSheet();
    if (sc[2] === '@switcher') {
      send({ t: 'mod', k: 'cmd', down: true });
      send({ t: 'key', k: 'tab' });
      switcher.hidden = false;
    } else {
      send({ t: 'key', k: sc[2], mods: sc[3] });
    }
  });
  switcher.addEventListener('click', (e) => {
    const b = e.target.closest('button');
    if (!b) return;
    if (b.dataset.sw === 'next') send({ t: 'key', k: 'tab' });
    else if (b.dataset.sw === 'prev') send({ t: 'key', k: 'tab', mods: ['shift'] });
    else { send({ t: 'mod', k: 'cmd', down: false }); switcher.hidden = true; }
  });

  // Clipboard sheet
  $('#clipRefresh').addEventListener('click', () => send({ t: 'clip_get' }));
  $('#clipCopy').addEventListener('click', async () => {
    const el = $('#clipMac'), text = el.value;
    if (!text) { toast('The Mac clipboard has no text'); return; }
    try {
      await navigator.clipboard.writeText(text);
      toast('Copied to this phone');
    } catch (err) {
      el.focus(); el.setSelectionRange(0, text.length);
      let ok = false;
      try { ok = document.execCommand('copy'); } catch (e2) { /* ignore */ }
      toast(ok ? 'Copied to this phone' : 'Could not copy automatically. Select the text and copy it.', 3500, !ok);
    }
  });
  $('#clipSet').addEventListener('click', () => {
    const s = $('#clipPhone').value;
    if (!s) return;
    toast(send({ t: 'clip_set', s }) ? 'Put on the Mac clipboard' : 'Not connected to the Mac. Nothing was sent.');
  });
  $('#clipPaste').addEventListener('click', () => {
    const s = $('#clipPhone').value;
    if (!s) return;
    if (send({ t: 'paste', s })) { $('#clipPhone').value = ''; closeSheet(); }
    else toast('Not connected to the Mac. Nothing was sent.', 3000, true);
  });

  // Settings sheet
  function renderSettings() {
    $('#setPointer').value = S.set.pointer;
    $('#setScroll').value = S.set.scroll;
    $('#setReverse').checked = S.set.reverse;
    for (const b of document.querySelectorAll('#setQuality button')) {
      b.setAttribute('aria-pressed', b.dataset.q === S.set.quality ? 'true' : 'false');
    }
    const vf = $('#videoField');
    vf.hidden = !S.videoFamilies.length;
    for (const b of document.querySelectorAll('#setVideo button')) {
      b.setAttribute('aria-pressed', b.dataset.v === S.set.video ? 'true' : 'false');
    }
    $('#videoNote').hidden = !!S.videoFamilies.length;
    buildDisplayPicker();
    renderStats();
  }
  function renderStats() {
    const el = $('#stats');
    if (!S.connected) { el.textContent = 'Not connected to the Mac'; return; }
    const parts = [S.picture === 'video' ? 'Hardware video' : 'Still images'];
    if (S.rtt != null) parts.push(S.rtt + ' ms delay');
    parts.push(S.fps + ' frames/s');
    if (S.frameW) parts.push(S.frameW + '\u00d7' + S.frameH);
    el.textContent = parts.join(', ');
  }
  function buildDisplayPicker() {
    const field = $('#displayField'), seg = $('#setDisplay');
    field.hidden = S.displays.length < 2;
    seg.textContent = '';
    S.displays.forEach((d, i) => {
      const b = document.createElement('button');
      b.type = 'button';
      b.textContent = d.main ? 'Main' : 'Display ' + (i + 1);
      b.setAttribute('aria-pressed', S.display && d.id === S.display.id ? 'true' : 'false');
      b.addEventListener('click', () => {
        S.display = d; store.set('display', d.id);
        S.view = { zoom: 1, x: 0.5, y: 0.5 }; S.frame = null;
        updateZoomChip(); buildDisplayPicker(); layout(); requestView(true);
      });
      seg.append(b);
    });
  }
  $('#setPointer').addEventListener('input', (e) => { S.set.pointer = +e.target.value; saveSettings(); });
  $('#setScroll').addEventListener('input', (e) => { S.set.scroll = +e.target.value; saveSettings(); });
  $('#setReverse').addEventListener('change', (e) => { S.set.reverse = e.target.checked; saveSettings(); });
  $('#setQuality').addEventListener('click', (e) => {
    const b = e.target.closest('button');
    if (!b) return;
    S.set.quality = b.dataset.q; saveSettings(); renderSettings(); requestView(true);
  });
  $('#setVideo').addEventListener('click', (e) => {
    const b = e.target.closest('button');
    if (!b || b.dataset.v === S.set.video) return;
    S.set.video = b.dataset.v; saveSettings(); renderSettings();
    disconnect(); S.ws = null; S.retry = 0; connect();      // renegotiate with the Mac
  });
  $('#forget').addEventListener('click', () => {
    S.code = ''; store.del('code');
    closeSheet(); disconnect(); S.ws = null; showPair();
  });

  // ---------------------------------------------------------------- pairing

  const pair = $('#pair'), pairCode = $('#pairCode'), pairError = $('#pairError');
  function showPair(error) {
    pair.hidden = false;
    pairError.hidden = !error;
    pairError.textContent = error || '';
    setLed('off', 'Not paired');
  }
  function hidePair() { pair.hidden = true; pairCode.blur(); }
  $('#pairForm').addEventListener('submit', (e) => {
    e.preventDefault();
    const code = pairCode.value.toUpperCase().replace(/[^A-Z0-9]/g, '');
    if (code.length < 6) { pairError.hidden = false; pairError.textContent = 'Enter the full code from the Mac.'; return; }
    S.code = code; store.set('code', code);
    pairError.hidden = true;
    S.ws = null;
    connect();
  });

  // ------------------------------------------------------------------- boot

  renderMods(); renderTools(); updateZoomChip(); layout();
  // Find out whether this browser has a hardware video decoder, then connect.
  Promise.race([probeVideo(), new Promise((r) => setTimeout(r, 1200))]).then(connect, connect);

  // Hooks for automated tests; harmless otherwise.
  window.__reach = { S, G, V, geom, layout, toNorm };
})();
