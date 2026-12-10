// AudioWorklet: runs in a 16 kHz AudioContext and posts 20 ms int16 frames (ARCHITECTURE.md §4.3).
// Plain JS on purpose: it's loaded as a string (?raw) into a Blob URL, so it works from file:// too.
// If the context isn't 16 kHz (Firefox in the browser build refuses mic streams in one), it averages
// down to 16 kHz itself. `sampleRate` is the AudioWorkletGlobalScope's context rate.
const FRAME = 320
const OUT_RATE = 16000

class Pcm16k extends AudioWorkletProcessor {
  constructor() {
    super()
    this.buf = new Int16Array(FRAME)
    this.n = 0
    this.peak = 0
    this.acc = 0 // resampling: sum and count of input samples for the next output sample
    this.cnt = 0
    this.phase = 0
  }

  process(inputs) {
    const ch = inputs[0] && inputs[0][0]
    if (ch) {
      for (let i = 0; i < ch.length; i++) {
        let x = ch[i]
        if (sampleRate !== OUT_RATE) {
          this.acc += x
          this.cnt++
          this.phase += OUT_RATE
          if (this.phase < sampleRate) continue
          this.phase -= sampleRate
          x = this.acc / this.cnt
          this.acc = 0
          this.cnt = 0
        }
        const s = Math.max(-1, Math.min(1, x))
        const a = s < 0 ? -s : s
        if (a > this.peak) this.peak = a
        this.buf[this.n++] = s < 0 ? s * 0x8000 : s * 0x7fff
        if (this.n === FRAME) {
          this.port.postMessage({ pcm: this.buf.buffer, peak: this.peak }, [this.buf.buffer])
          this.buf = new Int16Array(FRAME)
          this.n = 0
          this.peak = 0
        }
      }
    }
    return true
  }
}

registerProcessor('pcm16k', Pcm16k)
