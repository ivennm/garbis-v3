/**
 * Updates from the Garbis server (2026-11-20). The app checks http://<server>/updates/ (see
 * shared/updates.ts) a little after launch and every few hours; server/tools/pull_release.sh puts a
 * GitHub draft release's installers there.
 *
 * Windows: downloads the new version quietly and installs it when Garbis quits, or right away from the
 * tray's "Restart to update". macOS: can't install by itself (Apple's updater only accepts apps signed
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
import { updatesUrl } from '../shared/updates'
import { loadSettings } from './settings'

const FIRST_CHECK_MS = 30_000 // let Garbis connect and warm up first
const CHECK_EVERY_MS = 4 * 60 * 60 * 1000

export type UpdateStatus =
  | { state: 'none' }
  | { state: 'ready'; version: string } // Windows: downloaded, installs on quit
  | { state: 'available'; version: string; file: string } // macOS: a .dmg to download
  | { state: 'downloading'; version: string } // macOS: fetching the .dmg

const isMac = process.platform === 'darwin'
let status: UpdateStatus = { state: 'none' }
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

async function check(): Promise<void> {
  const f = feed()
  if (!f || status.state === 'ready' || status.state === 'downloading') return
  autoUpdater.setFeedURL({ provider: 'generic', url: f.url })
  autoUpdater.requestHeaders = f.headers
  try {
    await autoUpdater.checkForUpdates()
  } catch (e) {
    // server offline, no updates folder yet, ...: try again next time
    console.warn('update check failed:', (e as Error).message)
  }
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

export function setupUpdates(changed: () => void): void {
  onChange = changed
  if (!app.isPackaged || (process.platform !== 'win32' && !isMac)) return // dev runs and Linux: no updates

  autoUpdater.autoDownload = !isMac
  autoUpdater.autoInstallOnAppQuit = !isMac
  autoUpdater.logger = null

  autoUpdater.on('update-available', (info) => {
    if (!isMac) return // Windows: downloading, wait for update-downloaded
    if (status.state === 'available' && status.version === info.version) return // already told
    setStatus({ state: 'available', version: info.version, file: dmgOf(info) })
    notify(`Garbis ${info.version} is out. Click to download it.`, () => void downloadMacUpdate())
  })
  autoUpdater.on('update-downloaded', (info) => {
    setStatus({ state: 'ready', version: info.version })
    notify(`Garbis ${info.version} is ready. It installs next time Garbis restarts (or use the tray menu).`)
  })
  autoUpdater.on('error', (e) => console.warn('updater:', e.message))

  setTimeout(() => void check(), FIRST_CHECK_MS)
  setInterval(() => void check(), CHECK_EVERY_MS)
}
