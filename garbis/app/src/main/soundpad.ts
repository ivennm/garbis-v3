/**
 * Soundpad's remote control: a Windows named pipe (leppsoft.com/soundpad/rc). One short text command in, one answer
 * out: "R-200" for done, "R-404..." and so on for not, or XML for the sound list. No Electron in here (tests).
 */
import { connect } from 'node:net'
import { parseSoundlist } from '../shared/pc'
import type { PcSound } from '../shared/pc'

const PIPE = '\\\\.\\pipe\\sp_remote_control'
const TIMEOUT_MS = 3000
const QUIET_MS = 120 // answers have no length or end mark: done once nothing more comes for this long

export class Soundpad {
  private last: Promise<unknown> = Promise.resolve()

  constructor(private readonly path: string = PIPE) {}

  /** One at a time: its docs say overlapping requests can break the pipe. */
  request(command: string): Promise<string> {
    const next = this.last.then(() => this.send(command))
    this.last = next.catch(() => undefined)
    return next
  }

  private send(command: string): Promise<string> {
    return new Promise((resolve, reject) => {
      const chunks: Buffer[] = []
      let quiet: ReturnType<typeof setTimeout> | undefined
      const socket = connect(this.path)
      const finish = (error?: Error): void => {
        clearTimeout(quiet)
        clearTimeout(limit)
        socket.removeAllListeners()
        socket.on('error', () => undefined)
        socket.destroy()
        if (error && !chunks.length) reject(error)
        else resolve(Buffer.concat(chunks).toString('utf8').replace(/\0+$/, ''))
      }
      const limit = setTimeout(() => finish(new Error('Soundpad did not answer')), TIMEOUT_MS)
      socket.on('connect', () => socket.write(command, 'utf8'))
      socket.on('data', (data) => {
        chunks.push(Buffer.isBuffer(data) ? data : Buffer.from(data))
        clearTimeout(quiet)
        quiet = setTimeout(() => finish(), QUIET_MS)
      })
      socket.on('error', (e) => finish(e))
      socket.on('close', () => finish(new Error('Soundpad closed the connection')))
    })
  }

  async sounds(): Promise<PcSound[]> {
    const xml = await this.request('GetSoundlist()')
    if (/^R-\d/.test(xml)) throw new Error(`Soundpad: ${xml.slice(0, 80)}`)
    return parseSoundlist(xml)
  }

  /** On the speakers and the mic: me, the stream and the call all hear it. Looked up by title, since numbers move. */
  async play(title: string): Promise<boolean> {
    const sound = (await this.sounds()).find((s) => s.title === title)
    if (!sound) return false
    const answer = await this.request(`DoPlaySound(${sound.index},true,true)`)
    if (!answer.startsWith('R-200')) throw new Error(`Soundpad: ${answer.slice(0, 80)}`)
    return true
  }

  async stop(): Promise<void> {
    await this.request('DoStopSound()')
  }
}
