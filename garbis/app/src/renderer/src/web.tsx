/** Entry for the browser build (vite.web.config.ts): bridge first, then a tap to start (audio needs a gesture). */
import { StrictMode, useState } from 'react'
import { createRoot } from 'react-dom/client'
import App from './App'
import { controller } from './controller'
import { installWebBridge, unlockAudioOnGesture } from './web/bridge'
import PullToRefresh from './web/PullToRefresh'
import './styles.css'

installWebBridge()
unlockAudioOnGesture()

function Start() {
  const [started, setStarted] = useState(false)
  if (started) return <App />
  return (
    <main className="web-start">
      <button
        type="button"
        className="primary"
        onClick={() => {
          setStarted(true)
          void window.garbis.getSettings().then((s) => {
            if (!s.token) void controller.openPanel('settings')
          })
        }}
      >
        Tap to start Garbis
      </button>
      <p className="hint">Uses this device's mic and speaker. Garbis moves here from any other device.</p>
    </main>
  )
}

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <Start />
    <PullToRefresh />
  </StrictMode>
)
