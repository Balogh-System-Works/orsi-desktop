"use strict";
// Runs beside the page, so drawing never interrupts the sound. Everything is mono with 16 bits.

// The microphone, at the rate that was asked for.
class Capture extends AudioWorkletProcessor {
  constructor({ processorOptions: { rate } }) {
    super();
    this.step = sampleRate / rate; this.size = Math.round(rate / 25);
    this.phase = 0; this.last = 0; this.used = 0; this.muted = false;
    this.block = new Int16Array(this.size);
    this.port.onmessage = ({ data }) => { this.muted = data.muted; };
  }

  process([input]) {
    for (const value of input[0] || []) {
      for (; this.phase < 1; this.phase += this.step) {
        const sample = Math.max(-1, Math.min(1, this.last + (value - this.last) * this.phase));
        this.block[this.used++] = this.muted ? 0 : Math.round(sample * 32767);
        if (this.used < this.size) continue;
        this.port.postMessage(this.block, [this.block.buffer]);
        this.block = new Int16Array(this.size); this.used = 0;
      }
      this.phase -= 1;
      this.last = value;
    }
    return true;
  }
}

// What O.R.S.I. says. A buffer covers the uneven pace of a network. It arrives as it is spoken, so a buffer that ran
// empty stays short, and one that filled up after a stall stays late. Both are corrected where nothing is heard.
const LEAST = .3, MOST = .8, SPARE = .1, SOON = .12, QUIET = .004, PAUSE = .04;  // Seconds, and the loudness of a pause.

class Playback extends AudioWorkletProcessor {
  constructor({ processorOptions: { rate } }) {
    super();
    this.rate = rate; this.step = rate / sampleRate; this.goal = LEAST;
    this.chunks = []; this.waited = 0; this.steady = 0;
    this.came = 0; this.pace = this.since = null; this.worst = 0;
    this.last = this.next = 0; this.sum = 0; this.count = 0; this.loud = false;
    this.clear();
    this.port.onmessage = ({ data }) => {
      if (data === null) this.clear();
      else if (data.length) { this.chunks.push(data); this.stored += data.length; this.watch(data.length / rate); }
    };
  }

  // How late sound comes compared with its usual pace. A held up network catches up again, and that is how much
  // the buffer has to cover. When she just stopped talking nothing catches up, and a new pace begins.
  watch(seconds) {
    this.came += seconds;
    const at = currentTime - this.came;
    if (this.pace === null || at < this.pace) this.pace = at;
    const late = at - this.pace;
    if (late < .05) {
      if (this.worst) { this.goal = Math.max(this.goal, Math.min(MOST, this.worst + seconds + .02)); this.steady = 0; }
      this.worst = 0; this.since = null;
      return;
    }
    if (this.since === null) this.since = currentTime;
    this.worst = Math.max(this.worst, late);
    if (late > 5 || currentTime - this.since > 2) { this.pace = at; this.worst = 0; this.since = null; }
  }

  clear() { this.chunks = []; this.stored = this.at = this.phase = this.quiet = 0; this.playing = false; this.enough = this.goal; }

  sample() {
    const chunk = this.chunks[0], value = chunk[this.at++] / 32768;
    this.stored--;
    if (this.at === chunk.length) { this.chunks.shift(); this.at = 0; }
    this.quiet = Math.abs(value) < QUIET ? this.quiet + 1 : 0;
    return value;
  }

  // The next sample to play, or null while the buffer fills.
  advance() {
    const paused = () => this.quiet > PAUSE * this.rate;
    while (paused() && this.stored > (this.goal + SPARE) * this.rate) this.sample();
    if (paused() && this.stored < (this.goal - SPARE) * this.rate) { this.playing = false; this.enough = this.goal; return null; }
    if (this.stored) return this.sample();
    // In the middle of a word it goes on soon. The next pause fills the buffer.
    this.playing = false; this.enough = paused() ? this.goal : SOON;
    return null;
  }

  process(_, [[output]]) {
    if (!this.playing && this.stored) {
      this.waited += output.length;
      // The end of a sentence can be shorter than the buffer.
      if (this.stored >= this.enough * this.rate || this.waited > (this.enough + SPARE) * sampleRate) { this.playing = true; this.waited = this.quiet = 0; }
    }
    if (this.playing && (this.steady += output.length) > 30 * sampleRate) { this.steady = 0; this.goal = Math.max(LEAST, this.goal - .05); }
    for (let index = 0; index < output.length; index++) {
      for (this.phase += this.playing ? this.step : 0; this.playing && this.phase >= 1; this.phase -= 1) {
        const value = this.advance();
        if (value === null) { this.phase = 0; break; }
        this.last = this.next; this.next = value;
      }
      if (!this.playing) this.last = this.next *= .98;  // Fades instead of clicking.
      output[index] = this.last + (this.next - this.last) * this.phase;
      this.sum += output[index] ** 2;
    }
    this.count += output.length;
    if (this.count > sampleRate / 25) {
      const level = Math.sqrt(this.sum / this.count);
      if (level > .001 || this.loud) this.port.postMessage(level);
      this.loud = level > .001; this.sum = this.count = 0;
    }
    return true;
  }
}

registerProcessor("capture", Capture);
registerProcessor("playback", Playback);
