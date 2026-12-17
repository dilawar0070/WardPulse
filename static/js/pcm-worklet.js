// AudioWorklet: converts microphone audio to 16 kHz mono 16-bit PCM in 100 ms packets.
// If the AudioContext already runs at 16 kHz (Chrome / Edge) no resampling is done.
class PcmCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.ratio = sampleRate / 16000;
    this.out = new Int16Array(1600);
    this.n = 0;
    this.pos = 0;           // fractional read position for resampling
    this.prev = 0;
    this.lp1 = 0; this.lp2 = 0;
    // 2-pole low-pass (~7 kHz) before downsampling to stop aliasing
    const fc = Math.min(7000, sampleRate / 2.2) / sampleRate;
    this.a = Math.exp(-2 * Math.PI * fc);
  }

  push(v) {
    const s = Math.max(-1, Math.min(1, v));
    this.out[this.n++] = s < 0 ? s * 0x8000 : s * 0x7fff;
    if (this.n === this.out.length) {
      this.port.postMessage(this.out.buffer, [this.out.buffer]);
      this.out = new Int16Array(1600);
      this.n = 0;
    }
  }

  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (!ch) return true;
    if (Math.abs(this.ratio - 1) < 1e-6) {
      for (let i = 0; i < ch.length; i++) this.push(ch[i]);
      return true;
    }
    for (let i = 0; i < ch.length; i++) {
      this.lp1 = (1 - this.a) * ch[i] + this.a * this.lp1;
      this.lp2 = (1 - this.a) * this.lp1 + this.a * this.lp2;
      const cur = this.lp2;
      while (this.pos <= 1) {
        this.push(this.prev + (cur - this.prev) * this.pos);
        this.pos += this.ratio;
      }
      this.pos -= 1;
      this.prev = cur;
    }
    return true;
  }
}
registerProcessor("pcm-capture", PcmCapture);
