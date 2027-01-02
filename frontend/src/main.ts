import { createApp } from 'vue'
import './style.css'
import App from './App.vue'

const PRELOAD_RELOAD_KEY = 'omnigate_preload_reload_ts'
const PRELOAD_RELOAD_COOLDOWN_MS = 30_000

window.addEventListener('vite:preloadError', (event) => {
  try {
    const raw = sessionStorage.getItem(PRELOAD_RELOAD_KEY)
    const lastTs = raw ? Number(raw) : 0
    const now = Date.now()
    if (!lastTs || Number.isNaN(lastTs) || now - lastTs > PRELOAD_RELOAD_COOLDOWN_MS) {
      sessionStorage.setItem(PRELOAD_RELOAD_KEY, String(now))
      event.preventDefault()
      window.location.reload()
    }
  } catch {
    // Storage unavailable; avoid risking an infinite reload loop and let error UI handle it
  }
})

createApp(App).mount('#app')
