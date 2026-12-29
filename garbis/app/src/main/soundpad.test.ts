import { mkdtempSync } from 'node:fs'
import { createServer } from 'node:net'
import type { Server } from 'node:net'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, describe, expect, it } from 'vitest'
import { Soundpad } from './soundpad'

let pipes = 0
/** A path nobody listens on yet: a real named pipe on Windows, a Unix socket (the same thing to Node) elsewhere. */
const pipePath = (): string =>
  process.platform === 'win32'
    ? `\\\\.\\pipe\\garbis-test-${process.pid}-${++pipes}`
    : join(mkdtempSync(join(tmpdir(), 'garbis-')), 'pipe')

describe('Soundpad', () => {
  const XML =
    '<?xml version="1.0"?><Soundlist><Sound index="1" url="C:\\s\\bruh.mp3" artist="" title="Bruh" duration="0:02"/>' +
    '<Sound index="2" url="C:\\s\\what &amp; who.wav" title="" duration="1:05"/><Sound index="x" title="no"/></Soundlist>'

  let server: Server | undefined
  afterEach(() => server?.close())

  /** A stand-in for Soundpad's pipe. */
  async function pipe(answer: (cmd: string) => string): Promise<{ pad: Soundpad; asked: string[] }> {
    const path = pipePath()
    const asked: string[] = []
    server = createServer((s) => {
      s.on('error', () => undefined)
      s.on('data', (d) => {
        asked.push(d.toString())
        const a = answer(d.toString())
        s.write(a.slice(0, 40)) // long answers come in pieces
        setTimeout(() => s.write(a.slice(40) || '\0'), 20)
      })
    })
    await new Promise<void>((resolve, reject) => server!.once('error', reject).listen(path, resolve))
    return { pad: new Soundpad(path), asked }
  }

  it('plays by title on speakers and mic', async () => {
    const { pad, asked } = await pipe((c) => (c.startsWith('GetSoundlist') ? XML : 'R-200'))
    expect(await pad.play('what & who')).toBe(true)
    expect(asked).toEqual(['GetSoundlist()', 'DoPlaySound(2,true,true)'])
    expect(await pad.play('nope')).toBe(false)
  })

  it('says so when Soundpad refuses or is closed', async () => {
    const { pad } = await pipe((c) => (c.startsWith('GetSoundlist') ? XML : 'R-404: not found'))
    await expect(pad.play('Bruh')).rejects.toThrow('R-404')
    await expect(new Soundpad(pipePath()).sounds()).rejects.toMatchObject({ code: 'ENOENT' })
  })
})
