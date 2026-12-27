/**
 * One long-lived capture of the main monitor (2026-12-25), for screen vision and the HUD crops.
 *
 * Before, every screenshot was a desktopCapturer.getSources() call in the main process: it builds a whole screen
 * capturer, copies a full-resolution frame and throws it all away, up to ~90 times a minute with constant watch on.
 * Now one low-frame-rate stream stays open and each shot is just a draw of its latest frame.
 * The main process answers getDisplayMedia() with the primary monitor, no picker (main/desktopAudio.ts).
 */
import type { HudBox } from '../../shared/types'

const FPS = 2 // the HUD crops are the fastest user (every 750 ms)
const RETRY_MS = 60_000 // after a failure, the caller uses the old way this long before the stream is tried again
const JPEG_QUALITY = 0.75

export interface Rect {
  x: number
  y: number
  w: number
  h: number
}

/** A box in fractions of the screen -> whole pixels, at least 1x1 and inside the frame. */
export function boxToPixels(b: Rect, width: number, height: number): Rect {
  const x = Math.max(0, Math.min(width - 1, Math.round(b.x * width)))
  const y = Math.max(0, Math.min(height - 1, Math.round(b.y * height)))
  return {
    x,
    y,
    w: Math.max(1, Math.min(width - x, Math.round(b.w * width))),
    h: Math.max(1, Math.min(height - y, Math.round(b.h * height)))
  }
}

export class ScreenStream {
  private video: HTMLVideoElement | null = null
  private opening: Promise<HTMLVideoElement | null> | null = null
  private generation = 0
  private failedAt = -Infinity

  /** JPEG of the whole monitor, at most maxWidth wide; null = no stream (use the fallback). */
  async jpeg(maxWidth: number): Promise<Uint8Array | null> {
    const v = await this.ready()
    if (!v) return null
    const scale = Math.min(1, maxWidth / v.videoWidth)
    const full = { x: 0, y: 0, w: v.videoWidth, h: v.videoHeight }
    return this.draw(v, full, Math.round(full.w * scale), Math.round(full.h * scale), 'image/jpeg')
  }

  /** Lossless full-resolution crops; null = no stream (use the fallback). */
  async crops(boxes: HudBox[]): Promise<{ id: string; png: Uint8Array }[] | null> {
    const v = await this.ready()
    if (!v) return null
    return Promise.all(
      boxes.map(async (b) => {
        const r = boxToPixels(b, v.videoWidth, v.videoHeight)
        return { id: b.id, png: await this.draw(v, r, r.w, r.h, 'image/png') }
      })
    )
  }

  /** Lets go of the screen (vision off, offline, another device active). The next shot opens it again. */
  stop(): void {
    this.generation++
    this.opening = null
    if (this.video) release(this.video)
    this.video = null
  }

  private async draw(v: HTMLVideoElement, r: Rect, w: number, h: number, type: string): Promise<Uint8Array> {
    const canvas = new OffscreenCanvas(w, h)
    const ctx = canvas.getContext('2d')
    if (!ctx) throw new Error('no 2d canvas')
    ctx.imageSmoothingQuality = 'high' // small text has to survive the downscale
    ctx.drawImage(v, r.x, r.y, r.w, r.h, 0, 0, w, h)
    const blob = await canvas.convertToBlob({ type, quality: JPEG_QUALITY })
    return new Uint8Array(await blob.arrayBuffer())
  }

  private ready(): Promise<HTMLVideoElement | null> {
    if (this.video) return Promise.resolve(this.video)
    if (performance.now() - this.failedAt < RETRY_MS) return Promise.resolve(null)
    this.opening ??= this.open(this.generation)
    return this.opening
  }

  private async open(generation: number): Promise<HTMLVideoElement | null> {
    let stream: MediaStream | null = null
    try {
      stream = await navigator.mediaDevices.getDisplayMedia({ video: { frameRate: { max: FPS } }, audio: false })
      const video = document.createElement('video')
      video.muted = true
      video.srcObject = stream
      await video.play()
      if (!video.videoWidth) throw new Error('no picture in the screen stream')
      if (generation !== this.generation) {
        release(video) // stopped while opening
        return null
      }
      // the monitor went away, the PC slept, ...: the next shot opens a new one
      stream.getVideoTracks()[0].addEventListener('ended', () => {
        if (this.video === video) this.stop()
      })
      this.video = video
      return video
    } catch (e) {
      stream?.getTracks().forEach((t) => t.stop())
      if (generation === this.generation) this.failedAt = performance.now()
      console.warn('screen stream unavailable, using single screenshots:', e)
      return null
    } finally {
      if (generation === this.generation) this.opening = null
    }
  }
}

function release(video: HTMLVideoElement): void {
  ;(video.srcObject as MediaStream | null)?.getTracks().forEach((t) => t.stop())
  video.srcObject = null
}
