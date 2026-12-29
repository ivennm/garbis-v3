/**
 * PC control on Windows (CONTROL_PLAN.md step 2). Everything goes through run(), which refuses unless "Let Garbis control
 * this PC" is on here, whatever the server says. There is no action for raw commands, typing, clicking or files.
 *
 * Nothing here fakes key presses (anti-cheat): media goes through Windows' media sessions, volume through a window message.
 */
import { execFile, spawn } from 'node:child_process'
import { join } from 'node:path'
import { shell } from 'electron'
import { PC_MEDIA, cleanApps, safeUrl } from '../shared/pc'
import type { PcApp, PcMedia, PcResult, PcStatus } from '../shared/pc'
import { loadSettings } from './settings'
import { Soundpad } from './soundpad'

const APPS_MAX_AGE_MS = 5 * 60_000
const WINDOWS = process.env['SystemRoot'] ?? 'C:\\Windows'
const POWERSHELL = join(WINDOWS, 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe')

const soundpad = new Soundpad()
let apps: PcApp[] = []
let appsAt = -Infinity

/** Runs one of the fixed scripts below (never text from the server). */
function powershell(script: string): Promise<string> {
  return new Promise((resolve, reject) => {
    execFile(
      POWERSHELL,
      ['-NoProfile', '-NonInteractive', '-Command', script],
      { windowsHide: true, timeout: 10_000, maxBuffer: 4_000_000, encoding: 'utf8' },
      (error, stdout, stderr) => (error ? reject(new Error(stderr.trim().split('\n')[0] || error.message)) : resolve(stdout))
    )
  })
}

const APPS_SCRIPT = `$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'
[Console]::OutputEncoding=[Text.Encoding]::UTF8
ConvertTo-Json -Compress @(Get-StartApps | Select-Object Name,AppID)`

const MEDIA_SCRIPT = `$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTask=([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation\`1' })[0]
function Wait-Op($op,$type) { $t=$asTask.MakeGenericMethod($type).Invoke($null,@($op)); if (-not $t.Wait(3000)) { throw 'timeout' }; $t.Result }
$cls=[Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager,Windows.Media.Control,ContentType=WindowsRuntime]
$mgr=Wait-Op ($cls::RequestAsync()) $cls
$current=$mgr.GetCurrentSession()
if ($null -eq $current) { 'none'; exit }
`
const MEDIA: Record<Exclude<PcMedia, 'volume_up' | 'volume_down'>, string> = {
  // every session that's playing, not only the one Windows calls current
  pause: `$n=0; foreach ($s in $mgr.GetSessions()) { if ("$($s.GetPlaybackInfo().PlaybackStatus)" -eq 'Playing') { if (Wait-Op ($s.TryPauseAsync()) ([bool])) { $n++ } } }; if ($n) { 'ok' } else { 'none' }`,
  play: `if (Wait-Op ($current.TryPlayAsync()) ([bool])) { 'ok' } else { 'refused' }`,
  next: `if (Wait-Op ($current.TrySkipNextAsync()) ([bool])) { 'ok' } else { 'refused' }`,
  previous: `if (Wait-Op ($current.TrySkipPreviousAsync()) ([bool])) { 'ok' } else { 'refused' }`
}

/** WM_APPCOMMAND to the taskbar, five steps of 2%. 10 = volume up, 9 = volume down. */
const volumeScript = (command: 9 | 10): string => `$ErrorActionPreference='Stop'
Add-Type -Namespace Garbis -Name Win -MemberDefinition '[DllImport("user32.dll")] public static extern IntPtr SendMessageW(IntPtr h,int m,IntPtr w,IntPtr l); [DllImport("user32.dll")] public static extern IntPtr FindWindowW([MarshalAs(UnmanagedType.LPWStr)]string c,IntPtr t);'
$h=[Garbis.Win]::FindWindowW('Shell_TrayWnd',[IntPtr]::Zero)
if ($h -eq [IntPtr]::Zero) { throw 'no taskbar' }
1..5 | ForEach-Object { [void][Garbis.Win]::SendMessageW($h,0x319,$h,[IntPtr](${command} -shl 16)) }
'ok'`

async function startApps(): Promise<PcApp[]> {
  if (Date.now() - appsAt > APPS_MAX_AGE_MS) {
    apps = cleanApps(JSON.parse(await powershell(APPS_SCRIPT)))
    appsAt = Date.now()
  }
  return apps
}

/** null: this machine can't do any of it (Mac, Linux). */
export async function pcStatus(): Promise<PcStatus | null> {
  if (process.platform !== 'win32') return null
  if (!loadSettings().pcControl) return { allowed: false, apps: [], sounds: [], soundpad: false }
  const [list, sounds] = await Promise.all([
    startApps().catch((e) => {
      console.warn('pc: could not list the apps:', e)
      return apps
    }),
    soundpad.sounds().catch(() => null) // Soundpad isn't open
  ])
  return {
    allowed: true,
    apps: list,
    sounds: (sounds ?? []).map(({ title, seconds }) => ({ title, seconds })),
    soundpad: sounds !== null
  }
}

async function media(what: PcMedia): Promise<PcResult> {
  if (what === 'volume_up' || what === 'volume_down') {
    await powershell(volumeScript(what === 'volume_up' ? 10 : 9))
    return { ok: true }
  }
  const said = (await powershell(MEDIA_SCRIPT + MEDIA[what])).trim()
  return said === 'ok' ? { ok: true } : { ok: false, reason: said === 'none' ? 'nothing_playing' : 'refused' }
}

async function openApp(id: unknown): Promise<PcResult> {
  const app = (await startApps()).find((a) => a.id === id)
  if (!app) return { ok: false, reason: 'not_found' }
  return new Promise((resolve) => {
    const child = spawn(join(WINDOWS, 'explorer.exe'), [`shell:AppsFolder\\${app.id}`], { detached: true, stdio: 'ignore' })
    child.once('error', (e) => resolve({ ok: false, reason: e.message }))
    child.once('spawn', () => {
      child.unref()
      resolve({ ok: true }) // explorer's exit code is 1 even when it worked
    })
  })
}

export async function runPc(action: unknown, rawArgs: unknown): Promise<PcResult> {
  if (process.platform !== 'win32') return { ok: false, reason: 'not_windows' }
  if (!loadSettings().pcControl) return { ok: false, reason: 'off' }
  const args = (rawArgs && typeof rawArgs === 'object' ? rawArgs : {}) as Record<string, unknown>
  console.log('pc:', action, JSON.stringify(args).slice(0, 200))
  try {
    switch (action) {
      case 'open_app':
        return await openApp(args.id)
      case 'open_url': {
        const url = safeUrl(args.url)
        if (!url) return { ok: false, reason: 'bad_url' }
        await shell.openExternal(url)
        return { ok: true }
      }
      case 'media':
        return PC_MEDIA.includes(args.do as PcMedia) ? await media(args.do as PcMedia) : { ok: false, reason: 'unknown' }
      case 'sound':
        return (await soundpad.play(String(args.title ?? ''))) ? { ok: true } : { ok: false, reason: 'not_found' }
      case 'stop_sound':
        await soundpad.stop()
        return { ok: true }
      default:
        return { ok: false, reason: 'unknown' }
    }
  } catch (e) {
    console.warn('pc:', action, 'failed:', e)
    const code = (e as NodeJS.ErrnoException).code
    return { ok: false, reason: code === 'ENOENT' && String(action).includes('sound') ? 'no_soundpad' : (e as Error).message.slice(0, 200) }
  }
}
