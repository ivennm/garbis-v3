/**
 * "Always on top" that also stays above windowed-fullscreen (borderless) games (2026-11-20).
 *
 * Plain setAlwaysOnTop(true) loses to them: a borderless game is a topmost window too, and each time it
 * gets focus Windows puts it above Garbis. So: the highest level ('screen-saver'), and while another window
 * has focus, Garbis moves back to the top every second (moveTop: no activation), so the game
 * keeps focus and input. macOS: also shown over other apps' fullscreen Spaces.
 *
 * Exclusive fullscreen games (the "Fullscreen" option, not "Borderless"/"Windowed fullscreen") own the
 * display: no normal window can be drawn over them.
 */
import type { BrowserWindow } from 'electron'

const REASSERT_MS = 1000

let timer: ReturnType<typeof setInterval> | null = null
let blurListener: (() => void) | null = null

function raise(w: BrowserWindow): void {
  if (w.isDestroyed() || !w.isVisible() || w.isMinimized() || w.isFocused()) return
  // back to the top of the topmost windows, without taking focus (no off/on toggle: that can flicker)
  w.moveTop()
}

function stop(w: BrowserWindow): void {
  if (timer) clearInterval(timer)
  timer = null
  if (blurListener && !w.isDestroyed()) w.removeListener('blur', blurListener)
  blurListener = null
}

export function applyAlwaysOnTop(w: BrowserWindow, on: boolean): void {
  stop(w)
  if (!on) {
    w.setAlwaysOnTop(false)
    if (process.platform === 'darwin') w.setVisibleOnAllWorkspaces(false)
    return
  }
  w.setAlwaysOnTop(true, 'screen-saver')
  if (process.platform === 'darwin') {
    w.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true }) // over fullscreen apps' Spaces
    return // macOS keeps screen-saver level windows on top by itself
  }
  blurListener = () => setTimeout(() => raise(w), 100) // let the other window finish coming forward first
  w.on('blur', blurListener)
  timer = setInterval(() => raise(w), REASSERT_MS)
  w.once('closed', () => stop(w))
}
