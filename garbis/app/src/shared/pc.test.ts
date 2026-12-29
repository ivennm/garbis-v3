import { describe, expect, it } from 'vitest'
import { cleanApps, parseSoundlist, safeUrl, seconds } from './pc'
import { DEFAULT_SETTINGS, sanitizeSettings } from './settings'

const app = (Name: string, AppID = Name): { Name: string; AppID: string } => ({ Name, AppID })

describe('apps', () => {
  it('keeps normal programs, from the Start menu list of a real PC', () => {
    const names = ['Google Chrome', 'Discord', 'Roblox Player', 'OBS Studio (64bit)', 'Paint', 'Steam', 'Spotify', 'Calculator', 'Temple Run']
    expect(cleanApps(names.map((n) => app(n))).map((a) => a.name)).toEqual(names)
  })

  it('never offers ways to run commands, change the system or see passwords', () => {
    const bad = [
      app('Command Prompt', '{1AC14E77}\\cmd.exe'), app('Windows PowerShell'), app('Windows PowerShell ISE (x86)'),
      app('Terminal', 'Microsoft.WindowsTerminal_8wekyb3d8bbwe!App'), app('Run', 'Microsoft.Windows.Shell.RunDialog'),
      app('Registry Editor', '{F38BF404}\\regedit.exe'), app('Shell thing', 'C:\\x\\pwsh.exe'), app('Git Bash'),
      app('Uninstall Foo'), app('Computer Management'), app('Control Panel'), app('1Password'), app('Bitwarden'),
      app('Download Oculus', 'https://www.oculus.com/setup'), app('Manual', 'C:\\x\\help.chm'), app('Node.js')
    ]
    expect(cleanApps(bad)).toEqual([])
  })

  it('survives junk', () => {
    expect(cleanApps(null)).toEqual([])
    expect(cleanApps([null, 3, {}, app('', 'x'), app('Paint', 'a'), app('paint', 'b')])).toEqual([{ id: 'a', name: 'Paint' }])
  })
})

describe('sounds', () => {
  const XML =
    '<?xml version="1.0"?><Soundlist><Sound index="1" url="C:\\s\\bruh.mp3" artist="" title="Bruh" duration="0:02"/>' +
    '<Sound index="2" url="C:\\s\\what &amp; who.wav" title="" duration="1:05"/><Sound index="x" title="no"/></Soundlist>'

  it('reads the list, with the file name when there is no title', () => {
    expect(parseSoundlist(XML)).toEqual([
      { index: 1, title: 'Bruh', seconds: 2 },
      { index: 2, title: 'what & who', seconds: 65 }
    ])
    expect([seconds('0:02'), seconds('1:02:03'), seconds('?')]).toEqual([2, 3723, 0])
  })
})

describe('safety', () => {
  it('opens only plain https pages', () => {
    expect(safeUrl('https://www.youtube.com/watch?v=abc')).toBe('https://www.youtube.com/watch?v=abc')
    for (const bad of ['http://x.com', 'file:///c:/x.exe', 'javascript:alert(1)', 'steam://run/1', 'https://a:b@x.com', 'x', 5]) {
      expect(safeUrl(bad)).toBe('')
    }
  })

  it('is off until I turn it on', () => {
    expect(DEFAULT_SETTINGS.pcControl).toBe(false)
    expect(sanitizeSettings({ pcControl: 'yes' }).pcControl).toBe(false)
    expect(sanitizeSettings({ pcControl: true }).pcControl).toBe(true)
  })
})
