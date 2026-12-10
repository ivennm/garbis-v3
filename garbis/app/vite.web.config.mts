/**
 * The browser build of the app (2026-12-10): the same React UI, served by the Garbis server at /
 * and reached over Tailscale HTTPS (tailscale serve), so a phone or laptop can use Garbis without the app.
 * `npm run build:web` writes it to ../server/static/web/ (git-ignored).
 */
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

const here = dirname(fileURLToPath(import.meta.url))

export default defineConfig({
  mode: 'web', // IS_WEB in src/renderer/src/platform.ts
  root: resolve(here, 'src/renderer'),
  base: '/web/',
  publicDir: resolve(here, 'web-public'),
  resolve: { alias: { '@renderer': resolve(here, 'src/renderer/src') } },
  plugins: [react()],
  build: {
    outDir: resolve(here, '../server/static/web'),
    emptyOutDir: true,
    rollupOptions: { input: resolve(here, 'src/renderer/web.html') }
  }
})
