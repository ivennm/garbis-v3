/** Settings screen (ARCHITECTURE.md §4.5). The window grows while it's open. */
import { useEffect, useState } from 'react'
import type { Settings, UpdateStatus } from '../../../shared/types'
import { controller } from '../controller'
import { IS_WEB } from '../platform'
import { useGarbis } from '../state/store'

interface Devices {
  inputs: MediaDeviceInfo[]
  outputs: MediaDeviceInfo[]
}

function useDevices(): Devices {
  const [devices, setDevices] = useState<Devices>({ inputs: [], outputs: [] })
  useEffect(() => {
    const load = async () => {
      const all = await navigator.mediaDevices.enumerateDevices()
      const real = (d: MediaDeviceInfo) => d.deviceId !== 'default' && d.deviceId !== 'communications'
      setDevices({
        inputs: all.filter((d) => d.kind === 'audioinput' && real(d)),
        outputs: all.filter((d) => d.kind === 'audiooutput' && real(d))
      })
    }
    void load()
    navigator.mediaDevices.addEventListener('devicechange', load)
    return () => navigator.mediaDevices.removeEventListener('devicechange', load)
  }, [])
  return devices
}

/** The app's update status, live (main/updater.ts pushes every change). */
function useUpdates(): { status: UpdateStatus; version: string; platform: string } {
  const [status, setStatus] = useState<UpdateStatus>({ state: 'none' })
  const [info, setInfo] = useState({ version: '', platform: '' })
  useEffect(() => {
    void window.garbis.updateStatus().then(setStatus)
    void window.garbis.appInfo().then((i) => setInfo({ version: i.version, platform: i.platform }))
    return window.garbis.onUpdateStatus(setStatus)
  }, [])
  return { status, ...info }
}

function UpdatesSection() {
  const { status, version, platform } = useUpdates()
  const mac = platform === 'darwin'
  let text: string
  let button: { label: string; onClick: () => void; disabled?: boolean } | null = {
    label: 'Check for updates',
    onClick: () => void window.garbis.checkForUpdates()
  }
  switch (status.state) {
    case 'unsupported':
      text = 'Updates only work in the installed app (not in dev runs).'
      button = null
      break
    case 'none':
      text = 'Garbis also checks by itself a little after starting, and every few hours.'
      break
    case 'checking':
      text = 'Checking the Garbis server…'
      button = { label: 'Checking…', onClick: () => {}, disabled: true }
      break
    case 'up-to-date':
      text = `You're on the newest version (checked ${new Date(status.checkedAt).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })}).`
      break
    case 'downloading':
      text = `Downloading Garbis ${status.version}…` + (status.percent !== undefined && !mac ? ` ${status.percent}%` : '')
      button = { label: 'Downloading…', onClick: () => {}, disabled: true }
      break
    case 'ready':
      text = `Garbis ${status.version} is downloaded. Restart to switch to it (it also installs next time Garbis quits).`
      button = { label: 'Restart to update', onClick: () => void window.garbis.installUpdate() }
      break
    case 'available':
      text = `Garbis ${status.version} is out. Download it, then drag Garbis to Applications.`
      button = { label: 'Download update', onClick: () => void window.garbis.installUpdate() }
      break
    case 'error':
      text = `Couldn't update: ${status.message}`
      break
  }
  return (
    <section>
      <h2>Updates</h2>
      <p className="hint">
        {version ? `Version ${version}. ` : ''}
        {text}
      </p>
      {button && (
        <div className="update-row">
          <button
            type="button"
            className={status.state === 'ready' || status.state === 'available' ? 'primary' : ''}
            disabled={button.disabled}
            onClick={button.onClick}
          >
            {button.label}
          </button>
        </div>
      )}
    </section>
  )
}

/** The saved device, if it isn't plugged in right now (so the picker doesn't pretend it's "System default"). */
function MissingOption({ id, list }: { id: string; list: MediaDeviceInfo[] }) {
  if (!id || list.some((d) => d.deviceId === id)) return null
  return <option value={id}>Saved device (not connected)</option>
}

const KIND_LABEL: Record<string, string> = { person: 'Person', game: 'Game', preference: 'Likes', note: 'Note' }
const SOURCE_LABEL: Record<string, string> = { voice: 'learned a voice', twitch: 'set the game' }

/** Permanent memory (server longterm.py): what Garbis keeps for good. Deleting is one fact at a time, with a
 * second click to confirm; there's no "delete all" on purpose. */
function MemorySection({ canEdit }: { canEdit: boolean }) {
  const facts = useGarbis((s) => s.longterm)
  const max = useGarbis((s) => s.longtermMax)
  const [confirming, setConfirming] = useState<string | null>(null)

  if (facts === null) return null // a server without permanent memory
  return (
    <section>
      <h2>Memory</h2>
      <p className="hint">
        Things Garbis remembers for good ({facts.length} of {max}). Say "garbis, remember that ..." to add one,
        "garbis, forget that ..." to remove one.
      </p>
      {facts.length === 0 && <p className="hint">Nothing yet.</p>}
      <ul className="facts">
        {facts.map((f) => (
          <li key={f.id}>
            <span className="fact-kind">{KIND_LABEL[f.kind] ?? f.kind}</span>
            <span className="fact-text">
              {f.text}
              <span className="hint">
                {' '}
                · {f.added}
                {SOURCE_LABEL[f.source] ? ` · ${SOURCE_LABEL[f.source]}` : ''}
              </span>
            </span>
            {canEdit &&
              (confirming === f.id ? (
                <span className="fact-confirm">
                  <button
                    type="button"
                    className="danger"
                    onClick={() => {
                      controller.deleteFact(f.id)
                      setConfirming(null)
                    }}
                  >
                    Forget it
                  </button>
                  <button type="button" onClick={() => setConfirming(null)}>
                    Keep
                  </button>
                </span>
              ) : (
                <button type="button" title="Forget this" onClick={() => setConfirming(f.id)}>
                  Delete
                </button>
              ))}
          </li>
        ))}
      </ul>
    </section>
  )
}

export default function SettingsPanel() {
  const saved = useGarbis((s) => s.settings)
  const level = useGarbis((s) => s.micLevel)
  const micError = useGarbis((s) => s.micError)
  const desktopLevel = useGarbis((s) => s.desktopLevel)
  const desktopLive = useGarbis((s) => s.desktopLive)
  const desktopError = useGarbis((s) => s.desktopError)
  const screenError = useGarbis((s) => s.screenError)
  const conn = useGarbis((s) => s.conn)
  const connDetail = useGarbis((s) => s.connDetail)
  const switches = useGarbis((s) => s.switches)
  const canToggle = useGarbis((s) => s.conn === 'online' && s.active)
  const devices = useDevices()
  const [draft, setDraft] = useState<Settings | null>(saved)
  const [isWindows, setIsWindows] = useState(false)
  useEffect(() => {
    void window.garbis.appInfo().then((i) => setIsWindows(i.platform === 'win32'))
  }, [])

  const [base, setBase] = useState<Settings | null>(saved)
  useEffect(() => {
    // settings changed elsewhere (tray, corner buttons): take them unless the user is mid-edit
    if (saved && (!draft || JSON.stringify(draft) === JSON.stringify(base))) {
      setDraft(saved)
      setBase(saved)
    }
  }, [saved])

  if (!draft || !saved) return null

  const set = <K extends keyof Settings>(key: K, value: Settings[K]) => setDraft({ ...draft, [key]: value })
  const dirty = JSON.stringify(draft) !== JSON.stringify(saved)

  const save = async () => {
    await controller.updateSettings(draft)
  }
  const close = async () => {
    if (dirty) await save()
    await controller.openPanel('none')
  }

  return (
    <form
      className="settings"
      onSubmit={(e) => {
        e.preventDefault()
        void close()
      }}
    >
      <h1>Settings</h1>

      <section>
        <h2>Server</h2>
        <label>
          Address
          <input
            type="text"
            value={draft.serverUrl}
            spellCheck={false}
            onChange={(e) => set('serverUrl', e.target.value)}
            placeholder="ws://mc-server:8765/ws"
          />
        </label>
        <label>
          Token
          <input
            type="password"
            value={draft.token}
            autoComplete="off"
            onChange={(e) => set('token', e.target.value)}
            placeholder="GARBIS_TOKEN from server/.env"
          />
        </label>
        <p className={`hint conn-${conn}`}>
          {conn === 'online' ? 'Connected' : conn === 'refused' ? (connDetail ?? 'Refused') : 'Not connected'}
        </p>
      </section>

      <section>
        <h2>Modes</h2>
        <p className="hint">
          They stack: any of them can be on with Regular or Locked in. They're Garbis's own, so every device shows
          the same, and they change right away.
        </p>
        <label className="check">
          <input
            type="checkbox"
            checked={switches.constant_watch}
            disabled={!canToggle}
            onChange={() => controller.toggleSwitch('constant_watch')}
          />
          Constant watch <span className="hint">(he keeps watching your game and comments now and then; switches to Locked in, needs screen vision)</span>
        </label>
        <label className="check">
          <input
            type="checkbox"
            checked={switches.chatty}
            disabled={!canToggle}
            onChange={() => controller.toggleSwitch('chatty')}
          />
          Chatty mode{' '}
          <span className="hint">
            {switches.chatty && switches.chatty_auto
              ? '(Garbis turned this on himself; he turns it off when things calm down)'
              : '(talks more; he also turns it on himself when you need help)'}
          </span>
        </label>
        {!canToggle && <p className="hint">Connect (and use Garbis on this device) to change them.</p>}
      </section>

      <MemorySection canEdit={canToggle} />

      <section>
        <h2>Microphone</h2>
        <label>
          Device
          <select value={draft.micDeviceId} onChange={(e) => set('micDeviceId', e.target.value)}>
            <option value="">System default</option>
            <MissingOption id={draft.micDeviceId} list={devices.inputs} />
            {devices.inputs.map((d) => (
              <option key={d.deviceId} value={d.deviceId}>
                {d.label || 'Microphone'}
              </option>
            ))}
          </select>
        </label>
        <div className="meter" aria-label="mic level">
          <div style={{ width: `${Math.min(100, level * 140)}%` }} />
        </div>
        {micError && <p className="hint error">{micError}</p>}
        <label className="check">
          <input
            type="checkbox"
            checked={draft.echoCancellation}
            onChange={(e) => set('echoCancellation', e.target.checked)}
          />
          Echo cancellation{' '}
          <span className="hint">(only with speakers: it can swallow "stop" while Garbis talks; headphones are best)</span>
        </label>
        <label className="check">
          <input
            type="checkbox"
            checked={draft.noiseSuppression}
            onChange={(e) => set('noiseSuppression', e.target.checked)}
          />
          Noise suppression
        </label>
        <label className="check">
          <input
            type="checkbox"
            checked={draft.autoGainControl}
            onChange={(e) => set('autoGainControl', e.target.checked)}
          />
          Auto gain
        </label>
      </section>

      {!IS_WEB && (
        <>
          <section>
            <h2>Desktop audio (guests)</h2>
            <label className="check">
              <input type="checkbox" checked={draft.desktopAudio} onChange={(e) => set('desktopAudio', e.target.checked)} />
              Garbis hears desktop audio <span className="hint">(calls, streams, videos; guests need "garbis")</span>
            </label>
            <label>
              Source
              <select
                value={draft.desktopDeviceId}
                disabled={!draft.desktopAudio}
                onChange={(e) => set('desktopDeviceId', e.target.value)}
              >
                <option value="">System audio</option>
                <MissingOption id={draft.desktopDeviceId} list={devices.inputs} />
                {devices.inputs.map((d) => (
                  <option key={d.deviceId} value={d.deviceId}>
                    {d.label || 'Input device'}
                  </option>
                ))}
              </select>
            </label>
            <div className="meter" aria-label="desktop audio level">
              <div style={{ width: `${Math.min(100, desktopLevel * 140)}%` }} />
            </div>
            {draft.desktopAudio && desktopError && <p className="hint error">{desktopError}</p>}
            {draft.desktopAudio && !desktopError && (
              <p className="hint">
                {desktopLive
                  ? 'Listening. The meter moves when something plays (it stays still while Garbis talks).'
                  : 'Starting…'}
              </p>
            )}
          </section>

          <section>
            <h2>Screen vision</h2>
            <label className="check">
              <input type="checkbox" checked={draft.screenVision} onChange={(e) => set('screenVision', e.target.checked)} />
              Garbis can see my main monitor{' '}
              <span className="hint">
                (a screenshot every 5 s, kept only in the server's memory; he looks only when you ask, like "what am I
                looking at?")
              </span>
            </label>
            {draft.screenVision && screenError && <p className="hint error">{screenError}</p>}
          </section>

          {isWindows && (
            <section>
              <h2>PC control</h2>
              <label className="check">
                <input type="checkbox" checked={draft.pcControl} onChange={(e) => set('pcControl', e.target.checked)} />
                Let Garbis control this PC{' '}
                <span className="hint">
                  (opens apps from your Start menu, web pages and Soundpad sounds, and pauses videos, only when you ask in
                  your own voice; never terminals, passwords or files)
                </span>
              </label>
            </section>
          )}
        </>
      )}

      <section>
        <h2>Voice</h2>
        <label>
          Output
          <select value={draft.outputDeviceId} onChange={(e) => set('outputDeviceId', e.target.value)}>
            <option value="">System default</option>
            <MissingOption id={draft.outputDeviceId} list={devices.outputs} />
            {devices.outputs.map((d) => (
              <option key={d.deviceId} value={d.deviceId}>
                {d.label || 'Speaker'}
              </option>
            ))}
          </select>
        </label>
        <label>
          Volume
          <input
            type="range"
            min={0}
            max={1}
            step={0.05}
            value={draft.volume}
            onChange={(e) => set('volume', Number(e.target.value))}
          />
        </label>
      </section>

      {!IS_WEB && (
        <>
          <section>
            <h2>Window</h2>
            <label className="check">
              <input type="checkbox" checked={draft.alwaysOnTop} onChange={(e) => set('alwaysOnTop', e.target.checked)} />
              Always on top
            </label>
            <label className="check">
              <input type="checkbox" checked={draft.startInTray} onChange={(e) => set('startInTray', e.target.checked)} />
              Start in the tray <span className="hint">(closing the window always keeps Garbis listening in the tray)</span>
            </label>
          </section>

          <UpdatesSection />
        </>
      )}

      <div className="actions">
        <button type="button" disabled={!dirty} onClick={() => void save()}>
          Apply
        </button>
        <button type="submit" className="primary">
          Done
        </button>
      </div>
    </form>
  )
}
