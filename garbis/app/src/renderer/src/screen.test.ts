import { describe, expect, it } from 'vitest'
import { boxToPixels } from './screen'

describe('boxToPixels', () => {
  it('scales fractions to the frame', () => {
    expect(boxToPixels({ x: 0.5, y: 0.25, w: 0.1, h: 0.05 }, 3440, 1440)).toEqual({ x: 1720, y: 360, w: 344, h: 72 })
  })
  it('stays inside the frame and never gets empty', () => {
    expect(boxToPixels({ x: 1, y: 1, w: 1, h: 1 }, 1920, 1080)).toEqual({ x: 1919, y: 1079, w: 1, h: 1 })
    expect(boxToPixels({ x: 0, y: 0, w: 0, h: 0 }, 1920, 1080)).toEqual({ x: 0, y: 0, w: 1, h: 1 })
  })
})
