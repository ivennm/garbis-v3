/** True in the browser build (vite.web.config.ts, served by the Garbis server), false in the Electron app. */
export const IS_WEB = import.meta.env.MODE === 'web'
