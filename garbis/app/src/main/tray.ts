/**
 * Tray / menu bar icon (M4). Garbis keeps listening while the window is hidden, so the tray is
 * where you show him again, switch modes, mute, and quit.
 */
import { readFileSync } from 'node:fs'
import { Menu, Tray, nativeImage } from 'electron'
import type { MenuItemConstructorOptions } from 'electron'
import trayColor from '../../resources/tray.png?asset'
import trayTemplate from '../../resources/trayTemplate.png?asset'
import trayTemplate2x from '../../resources/trayTemplate@2x.png?asset'
import type { TrayAction, TrayState } from '../shared/types'

export interface TrayHandlers {
  isWindowVisible(): boolean
  toggleWindow(): void
  showWindow(): void
  action(action: TrayAction): void
  startInTray(): boolean
  setStartInTray(on: boolean): void
  /** "Restart to update" / "Download Garbis 0.2.0", or null when there's no update. */
  updateItem(): { label: string; enabled: boolean; click(): void } | null
  quit(): void
}

const INITIAL: TrayState = {
  status: 'Starting…',
  online: false,
  mode: 'low',
  modeLoading: false,
  muted: false,
  desktopAudio: true,
  screenVision: true,
  chatEnabled: true,
  pcControl: null,
  transcriptOpen: false,
  constantWatch: false,
  chatty: false,
  chattyAuto: false
}

function icon(): Electron.NativeImage {
  if (process.platform === 'darwin') {
    // black + alpha "template" image: macOS tints it for light/dark menu bars
    const img = nativeImage.createFromPath(trayTemplate)
    img.addRepresentation({ scaleFactor: 2, buffer: readFileSync(trayTemplate2x) })
    img.setTemplateImage(true)
    return img
  }
  return nativeImage.createFromPath(trayColor)
}

export class GarbisTray {
  private readonly tray: Tray
  private state: TrayState = INITIAL
  private menu: Menu | null = null // the open one: kept so it isn't garbage collected while showing

  constructor(private readonly h: TrayHandlers) {
    this.tray = new Tray(icon())
    // Windows/Linux: a left click shows/hides Garbis; the menu is on right click.
    // macOS: any click opens the menu, as menu bar icons do.
    if (process.platform !== 'darwin') this.tray.on('click', () => h.toggleWindow())
    // Windows: build the menu when it's opened. The status changes with every sentence heard, so rebuilding it
    // each time made thousands of native menus over a long session (2026-12-25).
    if (process.platform === 'win32') {
      this.tray.on('right-click', () => {
        this.menu = this.buildMenu()
        this.tray.popUpContextMenu(this.menu)
      })
    }
    this.render()
  }

  update(state: TrayState): void {
    this.state = state
    this.render()
  }

  /** Redraws the menu (an update became available, ...). */
  refresh(): void {
    this.render()
  }

  /** Windows: tell the user once that closing the window didn't quit Garbis. */
  noteHidden(): void {
    if (process.platform === 'win32') {
      this.tray.displayBalloon({
        title: 'Garbis is still listening',
        content: 'He lives in the tray now. Right-click the icon to quit.'
      })
    }
  }

  private modeLabel(): string {
    return this.state.mode.toUpperCase() + (this.state.modeLoading ? ' (loading…)' : '')
  }

  private render(): void {
    this.tray.setToolTip(`Garbis · ${this.state.status} · ${this.modeLabel()}`)
    if (process.platform !== 'win32') this.tray.setContextMenu(this.buildMenu())
  }

  private buildMenu(): Menu {
    const s = this.state
    const h = this.h
    const canSwitch = s.online && !s.modeLoading

    const items: MenuItemConstructorOptions[] = [
      { label: `Garbis: ${s.status}`, enabled: false },
      {
        label: h.isWindowVisible() ? 'Hide Garbis' : 'Show Garbis',
        click: () => {
          h.toggleWindow()
          this.render()
        }
      },
      { type: 'separator' },
      {
        label: 'Regular mode (quick and funny)',
        type: 'radio',
        checked: s.mode === 'low',
        enabled: canSwitch,
        click: () => h.action('mode:low')
      },
      {
        label: 'Locked in mode (thinks harder)',
        type: 'radio',
        checked: s.mode === 'high',
        enabled: canSwitch,
        click: () => h.action('mode:high')
      },
      {
        label: 'Constant watch (comments on my game)',
        type: 'checkbox',
        checked: s.constantWatch,
        enabled: s.online,
        click: () => h.action('toggle-watch')
      },
      {
        label: s.chattyAuto ? 'Chatty mode (Garbis turned it on)' : 'Chatty mode (talks more)',
        type: 'checkbox',
        checked: s.chatty,
        enabled: s.online,
        click: () => h.action('toggle-chatty')
      },
      { type: 'separator' },
      { label: 'Mute mic', type: 'checkbox', checked: s.muted, click: () => h.action('toggle-mute') },
      {
        label: 'Hear desktop audio (guests)',
        type: 'checkbox',
        checked: s.desktopAudio,
        click: () => h.action('toggle-desktop')
      },
      {
        label: 'Garbis can see my screen',
        type: 'checkbox',
        checked: s.screenVision,
        click: () => h.action('toggle-screen')
      },
      {
        label: 'Read and answer Twitch chat',
        type: 'checkbox',
        checked: s.chatEnabled,
        click: () => h.action('toggle-chat')
      },
      ...(s.pcControl === null
        ? []
        : [
            {
              label: 'Let Garbis control this PC',
              type: 'checkbox' as const,
              checked: s.pcControl,
              click: () => h.action('toggle-pc')
            }
          ]),
      {
        label: 'Show transcript',
        type: 'checkbox',
        checked: s.transcriptOpen,
        click: () => {
          h.showWindow()
          h.action('toggle-transcript')
        }
      },
      { type: 'separator' },
      {
        label: 'Start in the tray',
        type: 'checkbox',
        checked: h.startInTray(),
        click: (item) => h.setStartInTray(item.checked)
      },
      { label: 'Quit Garbis', click: () => h.quit() }
    ]
    const update = h.updateItem()
    if (update) items.splice(1, 0, { label: update.label, enabled: update.enabled, click: () => update.click() })
    return Menu.buildFromTemplate(items)
  }
}
