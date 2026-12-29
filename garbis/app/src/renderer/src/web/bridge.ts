/**
 * window.garbis for the browser build: what the Electron preload does, done with browser APIs.
 * Settings live in localStorage; the server is the page's own origin (wss:// through tailscale serve).
 * No tray, window sizing, updates, desktop audio or screen capture in a browser.
 */
import { DEFAULT_SETTINGS, sanitizeSettings } from '../../../shared/settings'
import type { AppInfo, GarbisBridge, Settings } from '../../../shared/types'

const KEY = 'garbis.settings'

function sameOriginWs(): string {
  return `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws`
}

/** Browser defaults: this server, echo cancellation on (phones and laptops play through speakers). */
function webDefaults(): Settings {
  return {
    ...DEFAULT_SETTINGS,
    serverUrl: sameOriginWs(),
    echoCancellation: true,
    desktopAudio: false,
    screenVision: false
  }
}

function load(): Settings {
  let raw: unknown = null
  try {
    raw = JSON.parse(localStorage.getItem(KEY) ?? 'null')
  } catch {
    raw = null
  }
  const s = sanitizeSettings(raw, webDefaults())
  // never in a browser, whatever was saved
  s.desktopAudio = false
  s.screenVision = false
  return s
}

function save(s: Settings): void {
  localStorage.setItem(KEY, JSON.stringify(s))
}

/** "https://…/#token=abc" once: saves the token and takes it out of the address bar. */
function takeTokenFromHash(): void {
  const m = /(?:^#|&)token=([^&]+)/.exec(location.hash)
  if (!m) return
  save({ ...load(), token: decodeURIComponent(m[1]) })
  history.replaceState(null, '', location.pathname + location.search)
}

function deviceName(): string {
  const ua = navigator.userAgent
  const kind = /iPhone/.test(ua)
    ? 'iPhone'
    : /iPad/.test(ua)
      ? 'iPad'
      : /Android/.test(ua)
        ? 'Android'
        : /Mac/.test(ua)
          ? 'Mac'
          : /Windows/.test(ua)
            ? 'Windows'
            : 'Linux'
  return `${kind} (browser)`
}

export function installWebBridge(): void {
  takeTokenFromHash()
  const settingsListeners = new Set<() => void>()
  const info: AppInfo = { version: 'web', platform: 'web', deviceName: deviceName() }

  const bridge: GarbisBridge = {
    appInfo: async () => info,
    getSettings: async () => load(),
    setSettings: async (patch) => {
      const next = sanitizeSettings(patch, load())
      next.desktopAudio = false
      next.screenVision = false
      save(next)
      return next
    },
    setLayout: async () => undefined,
    setTrayState: () => undefined,
    captureScreen: async () => ({ ok: false, reason: 'screen vision only works in the desktop app' }),
    captureHud: async () => ({ ok: false, reason: 'screen vision only works in the desktop app' }),
    pcStatus: async () => null,
    runPc: async () => ({ ok: false, reason: 'not_windows' }),
    onTrayAction: () => () => undefined,
    onSettingsChanged: (handler) => {
      settingsListeners.add(handler)
      return () => settingsListeners.delete(handler)
    },
    updateStatus: async () => ({ state: 'unsupported' }),
    checkForUpdates: async () => undefined,
    installUpdate: async () => undefined,
    onUpdateStatus: () => () => undefined
  }
  window.garbis = bridge

  // another tab changed the settings
  window.addEventListener('storage', (e) => {
    if (e.key === KEY) settingsListeners.forEach((h) => h())
  })
}

/**
 * Browsers start audio suspended until the user touches the page (iOS Safari per AudioContext).
 * Track every AudioContext and resume the suspended ones on each tap or key press.
 */
export function unlockAudioOnGesture(): void {
  const contexts = new Set<AudioContext>()
  const Native = window.AudioContext
  class Tracked extends Native {
    constructor(options?: AudioContextOptions) {
      super(options)
      contexts.add(this)
    }
  }
  window.AudioContext = Tracked
  const resume = () => {
    for (const ctx of contexts) if (ctx.state !== 'running' && ctx.state !== 'closed') void ctx.resume()
  }
  for (const type of ['pointerdown', 'touchend', 'keydown']) {
    document.addEventListener(type, resume, { capture: true, passive: true })
  }
  // back from the background on a phone
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') resume()
  })
}
