/**
 * Screen vision (2026-11-20): a JPEG of the MAIN monitor, scaled down to the width the renderer asks for (1920 px
 * since 2026-12-09; 768 missed small details). The renderer sends one every few seconds and on request; the
 * server only keeps the latest in RAM and only looks at it when you ask about your screen.
 *
 * macOS: needs the Screen & System Audio Recording permission. Without it, desktopCapturer returns only the
 * wallpaper or nothing, so this reports "not allowed" instead of sending a useless picture.
 */
import { desktopCapturer, screen, systemPreferences } from 'electron'
import type { HudBox, HudCapture, ScreenCapture } from '../shared/types'

export async function captureMainScreen(maxWidth: number): Promise<ScreenCapture> {
  if (process.platform === 'darwin' && systemPreferences.getMediaAccessStatus('screen') === 'denied') {
    return { ok: false, reason: 'Screen Recording is not allowed for Garbis (System Settings > Privacy & Security)' }
  }
  try {
    const primary = screen.getPrimaryDisplay()
    const { width, height } = primary.size
    const scale = Math.min(1, maxWidth / width)
    const sources = await desktopCapturer.getSources({
      types: ['screen'],
      thumbnailSize: { width: Math.round(width * scale), height: Math.round(height * scale) }
    })
    const source = sources.find((s) => s.display_id === String(primary.id)) ?? sources[0]
    if (!source || source.thumbnail.isEmpty()) return { ok: false, reason: 'no screen image available' }
    return { ok: true, jpeg: new Uint8Array(source.thumbnail.toJPEG(75)) }
  } catch (e) {
    return { ok: false, reason: `screen capture failed: ${(e as Error).message}` }
  }
}

/**
 * Constant watch HUD crops (2026-12-10, phase 5): the rectangles the server asked for, at full resolution and as
 * PNG (lossless: the server reads bar colours and small numbers from them). One capture per call, so the cost
 * doesn't grow with the number of boxes.
 */
export async function captureHudCrops(boxes: HudBox[]): Promise<HudCapture> {
  if (process.platform === 'darwin' && systemPreferences.getMediaAccessStatus('screen') === 'denied') {
    return { ok: false, reason: 'Screen Recording is not allowed for Garbis' }
  }
  try {
    const primary = screen.getPrimaryDisplay()
    const width = Math.round(primary.size.width * primary.scaleFactor)
    const height = Math.round(primary.size.height * primary.scaleFactor)
    const sources = await desktopCapturer.getSources({ types: ['screen'], thumbnailSize: { width, height } })
    const source = sources.find((s) => s.display_id === String(primary.id)) ?? sources[0]
    if (!source || source.thumbnail.isEmpty()) return { ok: false, reason: 'no screen image available' }
    const img = source.thumbnail
    const size = img.getSize()
    const crops = boxes.map((b) => {
      const x = Math.max(0, Math.min(size.width - 1, Math.round(b.x * size.width)))
      const y = Math.max(0, Math.min(size.height - 1, Math.round(b.y * size.height)))
      const w = Math.max(1, Math.min(size.width - x, Math.round(b.w * size.width)))
      const h = Math.max(1, Math.min(size.height - y, Math.round(b.h * size.height)))
      return { id: b.id, png: new Uint8Array(img.crop({ x, y, width: w, height: h }).toPNG()) }
    })
    return { ok: true, crops }
  } catch (e) {
    return { ok: false, reason: `HUD capture failed: ${(e as Error).message}` }
  }
}
