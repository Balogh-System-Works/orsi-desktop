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

// What O.R.S.I. says. A short buffer covers the uneven pace of a network.
class Playback extends AudioWorkletProcessor {
  constructor({ processorOptions: { rate } }) {
    super();
    this.step = rate / sampleRate; this.enough = rate * .12; this.patience = sampleRate * .2;
    this.chunks = []; this.stored = 0; this.at = 0; this.phase = 0; this.waited = 0; this.playing = false;
    this.last = this.next = 0; this.sum = 0; this.count = 0; this.loud = false;
    this.port.onmessage = ({ data }) => {
      if (data === null) { this.chunks = []; this.stored = this.at = 0; this.playing = false; }
      else if (data.length) { this.chunks.push(data); this.stored += data.length; }
    };
  }

  sample() {
    const chunk = this.chunks[0], value = chunk[this.at++] / 32768;
    this.stored--;
    if (this.at === chunk.length) { this.chunks.shift(); this.at = 0; }
    return value;
  }

  process(_, [[output]]) {
    if (!this.playing && this.stored) {
      this.waited += output.length;
      if (this.stored >= this.enough || this.waited > this.patience) { this.playing = true; this.waited = 0; }
    }
    for (let index = 0; index < output.length; index++) {
      for (this.phase += this.playing ? this.step : 0; this.playing && this.phase >= 1; this.phase -= 1) {
        if (!this.stored) { this.playing = false; this.phase = 0; break; }
        this.last = this.next; this.next = this.sample();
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
