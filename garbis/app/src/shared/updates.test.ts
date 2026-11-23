import { describe, expect, it } from 'vitest'
import { updatesUrl } from './updates'

describe('updates address', () => {
  it('sits next to the server socket', () => {
    expect(updatesUrl('ws://mc-server:8765/ws')).toBe('http://mc-server:8765/updates/')
    expect(updatesUrl('wss://garbis.example.ts.net/ws?x=1')).toBe('https://garbis.example.ts.net/updates/')
    expect(updatesUrl('http://100.64.0.1:8765')).toBe('http://100.64.0.1:8765/updates/')
  })

  it('gives up on addresses it cannot use', () => {
    expect(updatesUrl('mc-server:8765')).toBeNull()
    expect(updatesUrl('')).toBeNull()
    expect(updatesUrl('file:///etc/passwd')).toBeNull()
  })
})
