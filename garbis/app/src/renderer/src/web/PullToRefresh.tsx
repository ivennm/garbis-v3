/**
 * Pull down from the top to reload, like Safari (same feel as the Memories app). The page doesn't scroll (body
 * overflow: hidden), so phones have no pull-to-refresh of their own here, home-screen app or not. Reloading also
 * picks up a new version: the server never caches web.html, and the scripts have hashed names.
 * Browser build only (web.tsx); touch screens only.
 */
import { useEffect, useState } from 'react'

const PULL_TO_RELOAD = 70 // px the circle moves before letting go reloads
const MAX_PULL = 100

/** Something scrollable under the finger that isn't at its top: that drag is a scroll, not a pull. */
function scrolledDown(el: Element | null): boolean {
  for (let n = el; n && n !== document.body; n = n.parentElement) {
    if (n.scrollTop > 0) return true
  }
  return false
}

export default function PullToRefresh() {
  const [pull, setPull] = useState(0)
  const [reloading, setReloading] = useState(false)

  useEffect(() => {
    let start: { x: number; y: number } | null = null
    let pulling = false
    let distance = 0

    function onStart(event: TouchEvent) {
      const target = event.target as Element | null
      if (event.touches.length !== 1 || scrolledDown(target) || target?.closest('input, textarea, select')) {
        start = null
        return
      }
      start = { x: event.touches[0].clientX, y: event.touches[0].clientY }
      pulling = false
      distance = 0
    }

    function onMove(event: TouchEvent) {
      if (!start) return
      const dx = event.touches[0].clientX - start.x
      const dy = event.touches[0].clientY - start.y
      if (!pulling) {
        // only a mostly-downward drag
        if (dy < 8 || Math.abs(dx) > dy) {
          if (dy < -4 || Math.abs(dx) > 8) start = null
          return
        }
        pulling = true
      }
      distance = Math.min(MAX_PULL, Math.max(0, (dy - 8) * 0.55)) // resistance, so it feels like stretching
      setPull(distance)
    }

    function onEnd() {
      if (pulling && distance >= PULL_TO_RELOAD) {
        setReloading(true)
        setPull(PULL_TO_RELOAD)
        window.setTimeout(() => window.location.reload(), 150)
      } else {
        setPull(0)
      }
      start = null
      pulling = false
      distance = 0
    }

    window.addEventListener('touchstart', onStart, { passive: true })
    window.addEventListener('touchmove', onMove, { passive: true })
    window.addEventListener('touchend', onEnd)
    window.addEventListener('touchcancel', onEnd)
    return () => {
      window.removeEventListener('touchstart', onStart)
      window.removeEventListener('touchmove', onMove)
      window.removeEventListener('touchend', onEnd)
      window.removeEventListener('touchcancel', onEnd)
    }
  }, [])

  if (pull === 0 && !reloading) return null
  const ready = pull >= PULL_TO_RELOAD
  return (
    <div
      className={`pull-refresh${ready ? ' ready' : ''}${reloading ? ' reloading' : ''}`}
      style={{ transform: `translate(-50%, ${pull}px)`, opacity: Math.min(1, pull / 40) }}
      role="status"
      aria-label={reloading ? 'Reloading' : ready ? 'Release to reload' : 'Pull to reload'}
    >
      <svg
        viewBox="0 0 24 24"
        width="18"
        height="18"
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
        aria-hidden
        style={reloading ? undefined : { transform: `rotate(${pull * 3.6}deg)` }}
      >
        <path d="M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8" />
        <path d="M21 3v5h-5" />
      </svg>
    </div>
  )
}
