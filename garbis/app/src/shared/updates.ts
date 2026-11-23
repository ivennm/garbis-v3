/**
 * Where the app looks for updates: the Garbis server's /updates/ folder, next to its /ws socket
 * (ws://mc-server:8765/ws -> http://mc-server:8765/updates/). Only reachable over Tailscale, so the
 * installers stay private. server/tools/pull_release.sh fills that folder from a GitHub draft release.
 */
export function updatesUrl(serverUrl: string): string | null {
  try {
    const u = new URL(serverUrl)
    if (u.protocol === 'ws:') u.protocol = 'http:'
    else if (u.protocol === 'wss:') u.protocol = 'https:'
    else if (u.protocol !== 'http:' && u.protocol !== 'https:') return null
    u.pathname = '/updates/'
    u.search = ''
    u.hash = ''
    return u.toString()
  } catch {
    return null
  }
}
