/**
 * PC control (CONTROL_PLAN.md step 2, 2026-12-28): the parts without Electron or Windows in them, so they can be tested.
 * The server only ever names things from these lists; the app looks them up again itself before doing anything.
 */
export interface PcApp {
  id: string // Start menu AppID, what shell:AppsFolder opens
  name: string
}

export interface PcSound {
  index: number // Soundpad's own number; changes when sounds are added or moved
  title: string
  seconds: number
}

export type PcMedia = 'pause' | 'play' | 'next' | 'previous' | 'volume_up' | 'volume_down'
export const PC_MEDIA: readonly PcMedia[] = ['pause', 'play', 'next', 'previous', 'volume_up', 'volume_down']

/** What this PC offers, sent to the server. `allowed`: "Let Garbis control this PC". */
export interface PcStatus {
  allowed: boolean
  apps: PcApp[]
  sounds: { title: string; seconds: number }[]
  soundpad: boolean // Soundpad answered
}

export type PcResult = { ok: true } | { ok: false; reason: string }

/** Never offered, so never opened: ways to run commands, change the system, or see passwords. */
const BLOCKED_NAMES =
  /\b(terminal|power ?shell|command prompt|cmd|registry|regedit|uninstall\w*|un-install|setup|install\w*|console|bash|git (gui|cmd)|wsl|ubuntu|debian|kali|administrative|management|services|policy|task scheduler|event viewer|system configuration|component services|odbc|iscsi|disk cleanup|recovery drive|memory diagnostic|firewall|remote desktop|control panel|credential|password\w*|1password|bitwarden|keepass\w*|lastpass|dashlane|keeper|nordpass|proton pass|authenticator|python|idle|node\.?js|putty|winscp|hyper-v|developer command|cross tools|native tools)\b/i
/** "Run" alone is the Run box ("Temple Run" is fine). */
const BLOCKED_WHOLE = /^run\W*$/i
const BLOCKED_IDS = /(cmd|powershell(_ise)?|pwsh|regedit|mmc|wt|wsl|bash|msconfig|mstsc)\.exe$|RunDialog|WindowsTerminal/i
/** Start menu entries that aren't programs: web links, manuals, folders of tools. */
const NOT_APPS = /^https?:|\.(html?|chm|txt|pdf|url|rtf|msc|bat|cmd|ps1|vbs)$/i

export function cleanApps(raw: unknown): PcApp[] {
  const list = Array.isArray(raw) ? raw : []
  const out: PcApp[] = []
  const seen = new Set<string>()
  for (const item of list) {
    const name = typeof item?.Name === 'string' ? item.Name.trim() : ''
    const id = typeof item?.AppID === 'string' ? item.AppID.trim() : ''
    if (!name || !id || name.length > 80 || id.length > 400 || seen.has(name.toLowerCase())) continue
    if (BLOCKED_NAMES.test(name) || BLOCKED_WHOLE.test(name) || BLOCKED_IDS.test(id) || NOT_APPS.test(id)) continue
    seen.add(name.toLowerCase())
    out.push({ id, name })
  }
  return out.slice(0, 500)
}

const ENTITIES: Record<string, string> = { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'" }

function unescapeXml(s: string): string {
  return s.replace(/&(?:#x([0-9a-f]+)|#(\d+)|(\w+));/gi, (all, hex, dec, name) => {
    if (name) return ENTITIES[name.toLowerCase()] ?? all
    const code = hex ? parseInt(hex, 16) : Number(dec)
    return code > 0 && code <= 0x10ffff ? String.fromCodePoint(code) : all
  })
}

/** "0:02" / "1:02:03" / "2" -> seconds. */
export function seconds(duration: string): number {
  const parts = duration.split(':').map(Number)
  return parts.some((n) => !Number.isFinite(n)) ? 0 : parts.reduce((sum, n) => sum * 60 + n, 0)
}

/** Soundpad's GetSoundlist() answer: <Soundlist><Sound index="1" url="C:\..." title="Bruh" duration="0:02" .../></Soundlist> */
export function parseSoundlist(xml: string): PcSound[] {
  const out: PcSound[] = []
  for (const m of xml.matchAll(/<Sound\b((?:\s+[\w:-]+="[^"]*")*)\s*\/?>/g)) {
    const attrs: Record<string, string> = {}
    for (const a of m[1].matchAll(/([\w:-]+)="([^"]*)"/g)) attrs[a[1].toLowerCase()] = unescapeXml(a[2])
    const index = Number(attrs.index)
    const file = (attrs.url ?? '').split(/[\\/]/).pop() ?? ''
    const title = (attrs.title || file.replace(/\.\w{2,4}$/, '')).trim()
    if (Number.isInteger(index) && index > 0 && title) {
      out.push({ index, title: title.slice(0, 120), seconds: seconds(attrs.duration ?? '') })
    }
  }
  return out.slice(0, 2000)
}

/** Only plain https:// pages; "" for anything else. */
export function safeUrl(raw: unknown): string {
  if (typeof raw !== 'string' || raw.length > 2000) return ''
  try {
    const url = new URL(raw)
    return url.protocol === 'https:' && !url.username && !url.password ? url.href : ''
  } catch {
    return ''
  }
}
