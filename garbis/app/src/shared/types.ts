/** Types shared by the main, preload and renderer processes. */
import type { PcResult, PcStatus } from './pc'

export interface AppInfo {
  version: string
  platform: string // process.platform: 'darwin' | 'win32' | ...
  deviceName: string
}

/** Per-device settings, stored as settings.json in Electron's userData folder (ARCHITECTURE.md §4.5). */
export interface Settings {
  serverUrl: string
  token: string
  micDeviceId: string // '' = system default
  outputDeviceId: string // '' = system default
  volume: number // 0..1
  echoCancellation: boolean
  noiseSuppression: boolean
  autoGainControl: boolean
  alwaysOnTop: boolean
  desktopAudio: boolean // listen to guests in desktop audio (M3)
  desktopDeviceId: string // '' = system audio loopback; else an input device such as BlackHole
  startInTray: boolean // launch hidden; Garbis listens from the tray (M4)
  screenVision: boolean // send the main monitor every few seconds so Garbis can look when asked
  chatEnabled: boolean // off: Garbis doesn't read Twitch chat or answer viewers' @garbis messages
  pcControl: boolean // Windows: Garbis may open apps, videos and sounds here (main/pc.ts checks it)
}

/** A screenshot of the main monitor for screen vision (JPEG), or why there isn't one. */
export type ScreenCapture = { ok: true; jpeg: Uint8Array } | { ok: false; reason: string }

/** A HUD rectangle to capture for constant watch (phase 5), in fractions of the main monitor (0-1). */
export interface HudBox {
  id: string
  x: number
  y: number
  w: number
  h: number
}

/** Lossless PNG crops of the HUD, one per box, or why there aren't any. */
export type HudCapture = { ok: true; crops: { id: string; png: Uint8Array }[] } | { ok: false; reason: string }

/** Window layouts: the face alone, the face + transcript, or settings. */
export type Layout = 'face' | 'transcript' | 'settings'

/** What each mode is called on screen (the protocol still says 'low' / 'high'). */
export const MODE_LABEL = { low: 'Regular', high: 'Locked in' } as const

/** What the tray menu shows; the renderer pushes it whenever it changes. */
export interface TrayState {
  status: string // e.g. "Idle", "Can't reach the server, retrying…"
  online: boolean // connected and this device is the active one
  mode: 'low' | 'high'
  modeLoading: boolean
  muted: boolean
  desktopAudio: boolean
  screenVision: boolean
  chatEnabled: boolean
  pcControl: boolean | null // null: not on this machine (Mac)
  transcriptOpen: boolean
  constantWatch: boolean // stackable modes (Garbis's own state, from the server)
  chatty: boolean
  chattyAuto: boolean
}

/** Tray menu clicks that the renderer carries out (it owns the socket, mic and settings). */
export type TrayAction =
  | 'mode:low'
  | 'mode:high'
  | 'toggle-mute'
  | 'toggle-desktop'
  | 'toggle-screen'
  | 'toggle-chat'
  | 'toggle-pc'
  | 'toggle-transcript'
  | 'toggle-watch'
  | 'toggle-chatty'

/** Where the app's own update stands (main/updater.ts), shown in settings and the tray. */
export type UpdateStatus =
  | { state: 'unsupported' } // dev run or Linux: no updates
  | { state: 'none' } // nothing checked yet
  | { state: 'checking' }
  | { state: 'up-to-date'; checkedAt: number }
  | { state: 'downloading'; version: string; percent?: number }
  | { state: 'ready'; version: string } // Windows: downloaded, installs on restart
  | { state: 'available'; version: string; file: string } // macOS: a .dmg to download
  | { state: 'error'; message: string }

/** The preload API, exposed on `window.garbis` (ARCHITECTURE.md §4.2). */
export interface GarbisBridge {
  appInfo(): Promise<AppInfo>
  getSettings(): Promise<Settings>
  setSettings(patch: Partial<Settings>): Promise<Settings>
  /** Resizes the window for a layout (remembers the face-only size). */
  setLayout(layout: Layout): Promise<void>
  setTrayState(state: TrayState): void
  /** Screenshot of the main monitor, scaled to at most `maxWidth` px wide. */
  captureScreen(maxWidth: number): Promise<ScreenCapture>
  captureHud(boxes: HudBox[]): Promise<HudCapture>
  /** PC control: what this PC offers (null: can't here), and doing one thing. */
  pcStatus(): Promise<PcStatus | null>
  runPc(action: string, args: unknown): Promise<PcResult>
  /** Returns an unsubscribe function. */
  onTrayAction(handler: (action: TrayAction) => void): () => void
  /** Settings were changed outside the renderer (the tray's "Start in the tray"). */
  onSettingsChanged(handler: () => void): () => void
  updateStatus(): Promise<UpdateStatus>
  /** Look for a new version now (Windows then downloads it by itself). */
  checkForUpdates(): Promise<void>
  /** Windows: restart into the downloaded version. macOS: download the .dmg and open it. */
  installUpdate(): Promise<void>
  onUpdateStatus(handler: (status: UpdateStatus) => void): () => void
}
