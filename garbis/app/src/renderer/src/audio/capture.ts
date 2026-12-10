/**
 * Audio in: any MediaStream -> 16 kHz AudioContext -> pcm16k worklet -> 20 ms int16 frames.
 * Chromium resamples the input to the context's 16 kHz itself. Desktop audio (M3) reuses capture().
 */
import workletSource from './pcm16k.worklet.js?raw'

export interface Capture {
  stop(): void
}

export interface MicOptions {
  micDeviceId: string
  echoCancellation: boolean
  noiseSuppression: boolean
  autoGainControl: boolean
}

let contextPromise: Promise<AudioContext> | null = null
/** Set once a 16 kHz context couldn't take a mic stream (Firefox): use the device rate, the worklet resamples. */
let nativeRate = false

function captureContext(): Promise<AudioContext> {
  if (!contextPromise) {
    contextPromise = (async () => {
      const ctx = nativeRate ? new AudioContext() : new AudioContext({ sampleRate: 16000 })
      const url = URL.createObjectURL(new Blob([workletSource], { type: 'text/javascript' }))
      try {
        await ctx.audioWorklet.addModule(url)
      } finally {
        URL.revokeObjectURL(url)
      }
      return ctx
    })()
    contextPromise.catch(() => {
      contextPromise = null // let the next attempt try again
    })
  }
  return contextPromise
}

export async function capture(
  stream: MediaStream,
  onFrame: (pcm: ArrayBuffer) => void,
  onLevel: (peak: number) => void
): Promise<Capture> {
  let ctx = await captureContext()
  let source: MediaStreamAudioSourceNode
  try {
    source = ctx.createMediaStreamSource(stream)
  } catch (e) {
    if (nativeRate) throw e
    nativeRate = true
    contextPromise = null
    void ctx.close()
    ctx = await captureContext()
    source = ctx.createMediaStreamSource(stream)
  }
  if (ctx.state === 'suspended') void ctx.resume() // a browser may wait for a tap (web/bridge.ts resumes it)
  const node = new AudioWorkletNode(ctx, 'pcm16k')
  const sink = ctx.createGain()
  sink.gain.value = 0 // keeps the worklet pulled by the graph without playing anything
  source.connect(node)
  node.connect(sink)
  sink.connect(ctx.destination)
  node.port.onmessage = (event: MessageEvent<{ pcm: ArrayBuffer; peak: number }>) => {
    onLevel(event.data.peak)
    onFrame(event.data.pcm)
  }
  return {
    stop() {
      node.port.onmessage = null
      source.disconnect()
      node.disconnect()
      sink.disconnect()
      stream.getTracks().forEach((t) => t.stop())
    }
  }
}

export async function startMic(
  opts: MicOptions,
  onFrame: (pcm: ArrayBuffer) => void,
  onLevel: (peak: number) => void
): Promise<Capture> {
  const stream = await navigator.mediaDevices.getUserMedia({
    audio: {
      deviceId: opts.micDeviceId ? { exact: opts.micDeviceId } : undefined,
      echoCancellation: opts.echoCancellation,
      noiseSuppression: opts.noiseSuppression,
      autoGainControl: opts.autoGainControl,
      channelCount: 1
    }
  })
  return capture(stream, onFrame, onLevel)
}
