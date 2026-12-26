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
    const context = new AudioContext({ latencyHint: "interactive" });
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

  // The window's orb: a round view into the dotted waves of the website. It is much larger here, so it has
  // more and finer dots instead of enlarged ones.
  const WIDTH = 1440, HEIGHT = 504, LENS = 136 * .85, LINES = 7, FINE = 4, STEP = 3.2;
  const PALETTE = [[70, 102, 150], [112, 158, 208], [226, 232, 244]];

  function height(x, line, layer, seconds, loud) {
    const phase = layer * 1.31, speed = 1 + layer * .13, base = (line + .5 + layer * .19) / LINES * HEIGHT, wave = line + layer * LINES;
    const dx = x / WIDTH, dy = base / HEIGHT - .5, influence = Math.exp(-(dx * dx * 11 + dy * dy * 22));
    return base - HEIGHT / 2 + Math.sin((x + WIDTH / 2) * .009 + seconds * .28 * speed + wave * .31 + phase) * (2.1 + layer * .45)
      + Math.sin((x + WIDTH / 2) * .016 - seconds * .2 * speed + wave * .47 + phase) * influence * (29 + layer * 4) * (1 + loud * .35);
  }

  function paint(canvas, seconds, loud) {
    sharp(canvas);
    const draw = canvas.getContext("2d"), radius = canvas.width / 2;
    if (radius <= 0) return;
    const pixel = canvas.width / canvas.clientWidth, scale = radius / LENS;
    draw.setTransform(1, 0, 0, 1, 0, 0);
    draw.clearRect(0, 0, canvas.width, canvas.height);
    draw.translate(radius, radius);
    const inside = draw.createRadialGradient(0, -radius * .25, 0, 0, 0, radius);
    inside.addColorStop(0, "#101a2e"); inside.addColorStop(.7, "#080d19"); inside.addColorStop(1, "#050912");
    draw.fillStyle = inside;
    draw.beginPath(); draw.arc(0, 0, radius - pixel, 0, 2 * Math.PI); draw.fill();
    for (let layer = 0; layer < 3; layer++) for (let row = -FINE; row < LINES * FINE; row++) {
      const line = row / FINE, tone = PALETTE[layer], strand = .66 + .34 * Math.sin(row * .9 + layer * 2);
      for (let x = -LENS; x <= LENS; x += STEP) {
        const y = height(x, line, layer, seconds, loud), away = Math.hypot(x, y) / LENS;
        if (away > .97) continue;
        const glow = Math.exp(-away * away * 1.6), rim = Math.min(1, (.97 - away) / .28), bright = loud * glow;
        const size = pixel * (.4 + glow * .4 + bright * .4);
        draw.fillStyle = `rgb(${tone.map(channel => Math.round(channel + (255 - channel) * bright * .8))})`;
        draw.globalAlpha = rim * Math.min(1, (.2 + glow * .8) * strand + bright * .3);
        draw.beginPath(); draw.arc(x * scale, y * scale, size, 0, 2 * Math.PI); draw.fill();
      }
    }
    draw.globalAlpha = 1;
    const edge = draw.createLinearGradient(0, -radius, 0, radius);
    edge.addColorStop(0, "#5d7798"); edge.addColorStop(.5, "#26334a"); edge.addColorStop(1, "#1a2436");
    draw.strokeStyle = edge; draw.lineWidth = pixel;
    draw.beginPath(); draw.arc(0, 0, radius - pixel, 0, 2 * Math.PI); draw.stroke();
  }

  class Orb {
    constructor(canvas) { this.canvas = canvas; this.phase = this.level = this.next = 0; this.frame = null; }
    hear(loud) { this.next = Math.max(this.next, Math.min(1, loud * 5)); }
    show(visible) {
      if (visible === (this.frame !== null)) return;
      if (!visible) { cancelAnimationFrame(this.frame); this.frame = null; this.level = this.next = 0; return; }
      let last = performance.now(), drawn = 0;
      const move = time => {
        this.frame = requestAnimationFrame(move);
        if (time - drawn < 15 && drawn) return;  // At most 60 pictures a second.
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
