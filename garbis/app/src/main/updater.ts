/**
 * Updates from the Garbis server (2026-11-20). The app checks http://<server>/updates/ (see
 * shared/updates.ts) a little after launch and every few hours; server/tools/pull_release.sh puts a
 * GitHub draft release's installers there.
 *
 * Windows: downloads the new version quietly and installs it when Garbis quits, or right away from
 * "Restart to update" (tray or settings). "Check for updates" (tray or settings) looks right away
 * (2026-11-22) and shows each step: checking, downloading %, ready / up to date / error. macOS: can't install by itself (Apple's updater only accepts apps signed
 * with a paid Developer ID; ours is ad-hoc signed), so it downloads the .dmg to Downloads and opens it:
 * drag Garbis to Applications as usual.
 */
import { createWriteStream } from 'node:fs'
import { unlink } from 'node:fs/promises'
import { join } from 'node:path'
import { Readable } from 'node:stream'
import { pipeline } from 'node:stream/promises'
import { app, net, Notification, shell } from 'electron'
import { autoUpdater } from 'electron-updater'
import type { UpdateInfo } from 'electron-updater'
import type { UpdateStatus } from '../shared/types'
import { updatesUrl } from '../shared/updates'
import { loadSettings } from './settings'

const FIRST_CHECK_MS = 30_000 // let Garbis connect and warm up first
const CHECK_EVERY_MS = 4 * 60 * 60 * 1000

export type { UpdateStatus }

const isMac = process.platform === 'darwin'
const supported = () => app.isPackaged && (process.platform === 'win32' || isMac)
let status: UpdateStatus = { state: 'none' }
let manual = false // the current check was a button press: report "up to date" / errors
let onChange: () => void = () => {}

export function updateStatus(): UpdateStatus {
  return status
}

function setStatus(next: UpdateStatus): void {
  status = next
  onChange()
}

function feed(): { url: string; headers: Record<string, string> } | null {
  const s = loadSettings()
  const url = updatesUrl(s.serverUrl)
  return url ? { url, headers: s.token ? { Authorization: `Bearer ${s.token}` } : {} } : null
}

function notify(body: string, click?: () => void): void {
  if (!Notification.isSupported()) return
  const n = new Notification({ title: 'Garbis update', body })
  if (click) n.on('click', click)
  n.show()
}

function busy(): boolean {
  return status.state === 'checking' || status.state === 'downloading' || status.state === 'ready'
}

async function check(byHand = false): Promise<void> {
  if (!supported() || busy()) return
  const f = feed()
  if (!f) {
    if (byHand) setStatus({ state: 'error', message: 'Set the server address in Settings first.' })
    return
  }
  const before = status
  manual = byHand
  if (byHand) setStatus({ state: 'checking' })
  autoUpdater.setFeedURL({ provider: 'generic', url: f.url })
  autoUpdater.requestHeaders = f.headers
  try {
    await autoUpdater.checkForUpdates()
  } catch (e) {
    // server offline, no updates folder yet, ...: background checks just try again next time
    const message = (e as Error).message
    console.warn('update check failed:', message)
    if (byHand) setStatus({ state: 'error', message: friendlyError(message) })
    else if (status.state === 'checking') setStatus(before)
  }
}

function friendlyError(message: string): string {
  if (/404/.test(message)) return 'The server has no updates folder yet (run tools/pull_release.sh).'
  if (/401/.test(message)) return 'The server refused the token in Settings.'
  if (/ECONNREFUSED|ENOTFOUND|ETIMEDOUT|net::ERR/i.test(message)) return "Can't reach the Garbis server."
  return message.split('\n')[0].slice(0, 160)
}

/** "Check for updates" button (tray or settings). */
export function checkNow(): Promise<void> {
  return check(true)
}

/** The .dmg listed in latest-mac.yml (it also lists the .zip, which is only there for the updater). */
function dmgOf(info: UpdateInfo): string {
  return info.files.find((f) => f.url.endsWith('.dmg'))?.url ?? `Garbis-${info.version}-arm64.dmg`
}

/** macOS: downloads the .dmg to Downloads and opens it. */
export async function downloadMacUpdate(): Promise<void> {
  const f = feed()
  if (status.state !== 'available' || !f) return
  const { version, file } = status
  setStatus({ state: 'downloading', version })
  const dest = join(app.getPath('downloads'), file)
  try {
    const res = await net.fetch(new URL(encodeURIComponent(file), f.url).toString(), { headers: f.headers })
    if (!res.ok || !res.body) throw new Error(`server said ${res.status}`)
    await pipeline(Readable.fromWeb(res.body as import('node:stream/web').ReadableStream), createWriteStream(dest))
    setStatus({ state: 'available', version, file })
    const err = await shell.openPath(dest)
    if (err) throw new Error(err)
    notify(`Drag Garbis to Applications, then quit and reopen Garbis to finish updating to ${version}.`)
  } catch (e) {
    await unlink(dest).catch(() => {})
    setStatus({ state: 'available', version, file })
    notify(`Couldn't download Garbis ${version}: ${(e as Error).message}`)
  }
}

/** Windows: quit and install the downloaded update now (Garbis reopens by itself). */
export function installUpdateNow(): void {
  if (status.state === 'ready') autoUpdater.quitAndInstall(true, true)
}

/** The settings panel's one button: restart (Windows) or fetch the .dmg (macOS). */
export function installUpdate(): void {
  if (status.state === 'ready') installUpdateNow()
  else if (status.state === 'available') void downloadMacUpdate()
}

export function setupUpdates(changed: () => void): void {
  onChange = changed
  if (!supported()) {
    status = { state: 'unsupported' } // dev runs and Linux: no updates
    return
  }

  autoUpdater.autoDownload = !isMac
  autoUpdater.autoInstallOnAppQuit = !isMac
  autoUpdater.logger = null

  autoUpdater.on('checking-for-update', () => {
    if (manual) setStatus({ state: 'checking' })
  })
  autoUpdater.on('update-not-available', () => {
    if (manual || status.state === 'checking') setStatus({ state: 'up-to-date', checkedAt: Date.now() })
    manual = false
  })
  autoUpdater.on('download-progress', (p) => {
    if (status.state === 'downloading') setStatus({ ...status, percent: Math.round(p.percent) })
  })
  autoUpdater.on('update-available', (info) => {
    manual = false
    if (!isMac) {
      setStatus({ state: 'downloading', version: info.version, percent: 0 }) // Windows downloads by itself
      return
    }
    if (status.state === 'available' && status.version === info.version) return // already told
    setStatus({ state: 'available', version: info.version, file: dmgOf(info) })
    notify(`Garbis ${info.version} is out. Click to download it.`, () => void downloadMacUpdate())
  })
  autoUpdater.on('update-downloaded', (info) => {
    setStatus({ state: 'ready', version: info.version })
    notify(`Garbis ${info.version} is ready. It installs next time Garbis restarts (or use the tray menu).`)
  })
  autoUpdater.on('error', (e) => {
    console.warn('updater:', e.message)
    if (status.state === 'downloading' && !isMac) setStatus({ state: 'error', message: `Download failed: ${friendlyError(e.message)}` })
  })

  setTimeout(() => void check(), FIRST_CHECK_MS)
  setInterval(() => void check(), CHECK_EVERY_MS)
}
