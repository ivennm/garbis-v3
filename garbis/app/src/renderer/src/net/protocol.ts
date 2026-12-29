/**
 * Wire format between the app and the server (ARCHITECTURE.md §5).
 * Mirrors server/garbis_server/protocol.py; bump PROTOCOL_VERSION on both sides together.
 */
import type { PcStatus } from '../../../shared/pc'
import type { HudBox } from '../../../shared/types'

export const PROTOCOL_VERSION = 1
export const MIC = 0x01 // app -> server: 16 kHz mono int16 LE, 20 ms per frame
export const DESKTOP = 0x02 // app -> server: same, desktop audio
export const SCREEN = 0x03 // app -> server: u8 type, u32 LE request_id (0 = the regular one), JPEG
export const HUD = 0x04 // app -> server: u8 type, u8 count, per crop: u8 id length, id, u32 LE PNG length, PNG
export const CLIP = 0x10 // server -> app: u8 type, u32 LE turn_id, u16 LE seq, mp3 bytes
export const FRAME_SAMPLES = 320
const CLIP_HEADER = 7

export type FaceState = 'idle' | 'listen' | 'think' | 'speak'
export type Mode = 'low' | 'high'
export type ModeStatus = 'loading' | 'ready'
// the server adds more over time (search, heard, refused, ...): unknown ones show as they come
export type HeardAction = 'reply' | 'followup' | 'ignored' | 'stop' | 'merged' | 'command' | 'mentioned' | 'look' | (string & {})

/** Stackable modes (BIG_UPDATE_PLAN.md §1): Garbis's own state, the same on every app. */
export interface Switches {
  constant_watch: boolean
  chatty: boolean
  chatty_auto: boolean // chatty was turned on by Garbis himself
}
export type SwitchName = 'constant_watch' | 'chatty'

/** Permanent memory (server longterm.py): facts Garbis keeps for good, written as me ("I", "my"). */
export interface Fact {
  id: string
  kind: 'person' | 'game' | 'preference' | 'note' | (string & {})
  text: string
  added: string // YYYY-MM-DD
  source: 'me' | 'voice' | 'twitch' | (string & {})
}

export type ServerMessage =
  | {
      type: 'welcome'
      server_version: string
      protocol: number
      mode: Mode
      mode_status: ModeStatus
      model: string
      switches?: Switches // servers before 2026-12-10 don't send it
    }
  | ({ type: 'switches' } & Switches)
  | { type: 'longterm'; facts: Fact[]; max: number }
  | { type: 'session'; active: boolean; active_device: string | null }
  | { type: 'state'; state: FaceState; source: string | null }
  | { type: 'heard'; source: string; text: string; action: HeardAction; speaker?: string } // speaker: not me, on my mic
  | { type: 'say'; turn_id: number; seq: number; text: string }
  | { type: 'turn_end'; turn_id: number }
  | { type: 'stop_audio'; turn_id: number }
  | { type: 'mode'; mode: Mode; status: ModeStatus; model: string }
  | { type: 'chat_off'; off: boolean } // "garbis, turn off/on chat commands"
  | {
      type: 'timing'
      turn_id: number
      heard_s: number
      first_text_s: number
      first_audio_s: number
      total_s: number
    }
  | { type: 'error'; code: string; message: string }
  | { type: 'capture_screen'; request_id: number }
  | { type: 'pc_action'; id: number; action: string; args: Record<string, unknown> } // also when not the active app
  | { type: 'hud_crops'; every_ms: number; boxes: HudBox[] } // constant watch: [] = send none

export interface Hello {
  type: 'hello'
  token: string
  protocol: number
  device_name: string
  os: string
  app_version: string
}

export type ClientMessage =
  | Hello
  | { type: 'take_over' }
  | { type: 'set_mode'; mode: Mode }
  | { type: 'clip_started'; turn_id: number; seq: number }
  | { type: 'clip_ended'; turn_id: number; seq: number; interrupted: boolean }
  | { type: 'mic_muted'; muted: boolean }
  | { type: 'chat_off'; off: boolean }
  | { type: 'set_switch'; name: SwitchName; on: boolean }
  | { type: 'longterm_get' }
  | { type: 'longterm_delete'; id: string }
  | { type: 'screen_unavailable'; request_id: number; reason: string }
  | ({ type: 'pc_status' } & PcStatus) // older servers ignore it
  | { type: 'pc_result'; id: number; ok: boolean; reason: string }

/** Error codes after which the server closes the socket and retrying won't help. */
export const REFUSAL_CODES = new Set(['bad_token', 'protocol_mismatch', 'bad_hello'])

export function packAudio(type: number, pcm: ArrayBuffer): ArrayBuffer {
  const out = new Uint8Array(1 + pcm.byteLength)
  out[0] = type
  out.set(new Uint8Array(pcm), 1)
  return out.buffer
}

export function packHud(crops: { id: string; png: Uint8Array }[]): ArrayBuffer {
  const enc = new TextEncoder()
  const ids = crops.map((c) => enc.encode(c.id).slice(0, 255))
  const size = 2 + crops.reduce((n, c, i) => n + 1 + ids[i].length + 4 + c.png.byteLength, 0)
  const out = new Uint8Array(size)
  const view = new DataView(out.buffer)
  out[0] = HUD
  out[1] = crops.length
  let pos = 2
  crops.forEach((c, i) => {
    out[pos] = ids[i].length
    out.set(ids[i], pos + 1)
    pos += 1 + ids[i].length
    view.setUint32(pos, c.png.byteLength, true)
    out.set(c.png, pos + 4)
    pos += 4 + c.png.byteLength
  })
  return out.buffer
}

export function packScreen(requestId: number, jpeg: Uint8Array): ArrayBuffer {
  const out = new Uint8Array(5 + jpeg.byteLength)
  out[0] = SCREEN
  new DataView(out.buffer).setUint32(1, requestId, true)
  out.set(jpeg, 5)
  return out.buffer
}

export interface Clip {
  turnId: number
  seq: number
  mp3: ArrayBuffer
}

export function unpackClip(buf: ArrayBuffer): Clip | null {
  if (buf.byteLength < CLIP_HEADER) return null
  const view = new DataView(buf)
  if (view.getUint8(0) !== CLIP) return null
  return { turnId: view.getUint32(1, true), seq: view.getUint16(5, true), mp3: buf.slice(CLIP_HEADER) }
}
