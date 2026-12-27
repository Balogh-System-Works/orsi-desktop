"use strict";
// The microphone and speaker of this device, and what is drawn while they are used.
const Voice = (() => {
  const REFUSED = {
    NotAllowedError: "Allow this page to use the microphone in your browser.",
    NotFoundError: "No microphone was found.",
    NotReadableError: "Another app is using the microphone.",
  };
  const still = matchMedia("(prefers-reduced-motion: reduce)");

  // Call this from a tap: a browser only starts sound for one.
  async function open({ rate, heard, lost, played }) {
    if (!navigator.mediaDevices || !window.AudioWorkletNode)
      throw new Error("Voice needs a current browser and the secure address of O.R.S.I. (https).");
    const context = new AudioContext({ latencyHint: played ? "balanced" : "interactive" });
    let stream = null, closed = false;
    const close = () => {
      if (closed) return;
      closed = true;
      if (stream) for (const track of stream.getTracks()) track.stop();
      context.close().catch(() => {});
    };
    try {
      const started = context.resume();
      stream = await navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
      await context.audioWorklet.addModule("/sound.js");
      await started;
      const options = { channelCount: 1, channelCountMode: "explicit", processorOptions: { rate } };
      const capture = new AudioWorkletNode(context, "capture", { ...options, numberOfOutputs: 0 });
      capture.port.onmessage = ({ data }) => { if (!closed) heard(data); };
      // Removes what the lower rate can't hold.
      let last = context.createMediaStreamSource(stream);
      for (let pass = 0; pass < 2; pass++) {
        const filter = context.createBiquadFilter();
        filter.type = "lowpass"; filter.frequency.value = Math.min(rate, context.sampleRate) * .42;
        last = last.connect(filter);
      }
      last.connect(capture);
      let playback = null;
      if (played) {
        playback = new AudioWorkletNode(context, "playback", { ...options, numberOfInputs: 0, outputChannelCount: [1] });
        playback.port.onmessage = ({ data }) => { if (!closed) played(data); };
        playback.connect(context.destination);
      }
      stream.getAudioTracks()[0].addEventListener("ended", () => { if (!closed) lost("The microphone was disconnected."); });
      return {
        close,
        resume: () => { if (!closed && context.state !== "running") context.resume().catch(() => {}); },
        mute: muted => capture.port.postMessage({ muted }),
        play: pcm => playback.port.postMessage(pcm, [pcm.buffer]),
        clear: () => playback.port.postMessage(null),
      };
    } catch (error) {
      close();
      throw new Error(REFUSED[error.name] || "The microphone could not be started.");
    }
  }

  function level(pcm) {
    let sum = 0;
    for (const value of pcm) sum += (value / 32768) ** 2;
    return Math.sqrt(sum / (pcm.length || 1));
  }

  function wav(chunks, rate) {
    const size = chunks.reduce((total, chunk) => total + chunk.byteLength, 0), head = new DataView(new ArrayBuffer(44));
    const word = (at, text) => [...text].forEach((letter, index) => head.setUint8(at + index, letter.charCodeAt(0)));
    word(0, "RIFF"); head.setUint32(4, 36 + size, true); word(8, "WAVEfmt "); head.setUint32(16, 16, true);
    head.setUint16(20, 1, true); head.setUint16(22, 1, true); head.setUint32(24, rate, true); head.setUint32(28, rate * 2, true);
    head.setUint16(32, 2, true); head.setUint16(34, 16, true); word(36, "data"); head.setUint32(40, size, true);
    return new Blob([head, ...chunks], { type: "audio/wav" });
  }

  function sharp(canvas) {
    const ratio = Math.min(devicePixelRatio || 1, 3), wide = Math.round(canvas.clientWidth * ratio), high = Math.round(canvas.clientHeight * ratio);
    if (canvas.width !== wide || canvas.height !== high) { canvas.width = wide; canvas.height = high; }
    return ratio;
  }

  // The window's orb, app/ui/voice_orb.py: the same lines, colors and motion. It is larger here, so every step
  // between two of its dots is drawn as FINE smaller and thinner ones instead of enlarging them.
  const WIDTH = 1440, HEIGHT = 504, LENS = 136 * .85, LINES = 7, FINE = 3, THIN = 1.8, OPACITY = .82, SHADES = 12;
  const PALETTE = [[36, 50, 71], [59, 86, 117], [228, 229, 235]];

  function height(x, line, layer, seconds) {
    const phase = layer * 1.31, speed = 1 + layer * .13, base = (line + .5 + layer * .19) / LINES * HEIGHT, wave = line + layer * LINES;
    const dx = x / WIDTH - .5, dy = base / HEIGHT - .5, influence = Math.exp(-(dx * dx * 11 + dy * dy * 22));
    return base + Math.sin(x * .009 + seconds * .28 * speed + wave * .31 + phase) * (2.1 + layer * .45)
      + Math.sin(x * .016 - seconds * .2 * speed + wave * .47 + phase) * influence * (29 + layer * 4);
  }

  function paint(canvas, seconds, loud) {
    sharp(canvas);
    const draw = canvas.getContext("2d"), radius = canvas.width / 2, scale = radius / LENS;
    if (radius <= 0) return;
    draw.setTransform(1, 0, 0, 1, 0, 0);
    draw.clearRect(0, 0, canvas.width, canvas.height);
    draw.translate(radius, radius);
    draw.fillStyle = "#060a14";
    draw.beginPath(); draw.arc(0, 0, radius - 1, 0, 2 * Math.PI); draw.fill();
    // Dots of one shade are filled together. One by one they would keep a phone too busy for the sound.
    const shades = new Map();
    const dot = (x, y, size, color, bright, alpha) => {
      const shade = Math.round(alpha * SHADES), white = Math.round(bright * SHADES), key = (color * 32 + white) * 32 + shade;
      let path = shades.get(key);
      if (!path) shades.set(key, path = new Path2D());
      path.moveTo((x + size) * scale, y * scale);
      path.arc(x * scale, y * scale, size * scale, 0, 2 * Math.PI);
    };
    for (let layer = 0; layer < 3; layer++) for (let line = 0; line < LINES; line++) {
      const faint = .5 + layer % 2 * .06;
      for (let step = -10 * FINE; step <= 10 * FINE; step++) {
        const x = step * 12 / FINE, y = height(x + WIDTH / 2, line, layer, seconds) - HEIGHT / 2, away = Math.hypot(x, y);
        if (away < LENS - 1) {
          const glow = Math.exp(-away * away / (2 * LENS * LENS)), bright = loud * glow;
          dot(x, y, (1.6 + glow * 1.1 + bright * 1.6) / 2 / THIN,
            (line + layer + Math.floor((x + WIDTH / 2) / 32)) % 3, bright, Math.min(.98, .5 + glow * .48 + bright * .18));
        }
        const between = x + 6 / FINE, level = height(between + WIDTH / 2, line, layer, seconds) - HEIGHT / 2;
        if (Math.hypot(between, level) < LENS - 1) dot(between, level, .65 / THIN, (line + layer) % 3, 0, faint);
      }
    }
    for (const [key, path] of shades) {
      const white = (key >> 5 & 31) / SHADES;
      draw.globalAlpha = OPACITY * (key & 31) / SHADES;
      draw.fillStyle = `rgb(${PALETTE[key >> 10].map(channel => Math.round(channel + (255 - channel) * white))})`;
      draw.fill(path);
    }
    draw.globalAlpha = 1;
  }

  class Orb {
    constructor(canvas) { this.canvas = canvas; this.phase = this.level = this.next = 0; this.frame = null; }
    // From -48 to -12 decibels, like the window.
    hear(loud) { this.next = Math.max(this.next, Math.min(1, Math.max(0, (20 * Math.log10(loud || 1e-9) + 48) / 36))); }
    show(visible) {
      if (visible === (this.frame !== null)) return;
      if (!visible) { cancelAnimationFrame(this.frame); this.frame = null; this.level = this.next = 0; return; }
      let last = performance.now(), drawn = 0;
      const move = time => {
        this.frame = requestAnimationFrame(move);
        if (time - drawn < 30 && drawn) return;  // 30 pictures a second, like the window. The sound needs the rest.
        const passed = Math.min(.1, Math.max(0, time - last) / 1000);
        last = drawn = time;
        this.phase += still.matches ? 0 : passed;
        // Rises quickly and falls slowly, so it moves with speech without flickering.
        this.next *= Math.exp(-passed / .12);
        this.level += (this.next - this.level) * (1 - Math.exp(-passed / (this.next > this.level ? .05 : .2)));
        paint(this.canvas, this.phase, still.matches ? 0 : this.level);
      };
      this.frame = requestAnimationFrame(move);
    }
  }

  // The recent loudness of a dictation, newest at the right.
  class Wave {
    constructor(canvas) { this.canvas = canvas; this.levels = []; }
    hear(loud) { this.levels.push(Math.min(1, loud * 6)); this.levels = this.levels.slice(-400); this.paint(); }
    clear() { this.levels = []; this.paint(); }
    paint() {
      const ratio = sharp(this.canvas), draw = this.canvas.getContext("2d"), { width, height: high } = this.canvas;
      draw.clearRect(0, 0, width, high);
      draw.fillStyle = "#c7cad2";
      for (let index = 0, x = width - 3 * ratio; x > 0; index++, x -= 5 * ratio) {
        const loud = this.levels[this.levels.length - 1 - index];
        draw.globalAlpha = loud === undefined ? .25 : 1;
        const tall = Math.max(2 * ratio, (loud || 0) * high * .9);
        draw.fillRect(x, (high - tall) / 2, 2 * ratio, tall);
      }
    }
  }

  return { open, level, wav, Orb, Wave };
})();
