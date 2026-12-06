// Client-Messung des Touch-Panels (Diagnose „Deck wird über die Zeit zäh", 06.12.2026).
//
// Einmal pro Minute meldet die Seite feste Zahlen an den Host (POST /api/streamdeck/client_event,
// event=metrics): Laufzeit seit dem Laden, JS-Speicher, Elementzahl, laufende Animationen, Bildrate,
// ruckelnde Bilder, lange Hauptthread-Aufgaben und Verbindungs-Neuaufbauten. Der Host schreibt daraus
// EINE Logzeile (`deck client_metrics …`) — so lässt sich über einen Abend sehen, was mit der Zeit
// wächst. Nur Zahlen, keine Inhalte, keine Personendaten. Läuft genau einmal je Seite (nicht je Mount)
// und zählt Bilder nur, solange die Seite sichtbar ist (Display aus → kein rAF, keine Meldung).
import { postJSON } from './api.js'
import { sseStats } from './sse.js'
import { buildMetricsPayload } from './metricsPayload.js'

export const METRICS_PERIOD_MS = 60000
export const SLOW_FRAME_MS = 50          // Abstand zweier Bilder ab hier = sichtbares Ruckeln (< 20 fps)

let _started = false

function freshAcc() {
  return { frames: 0, slowFrames: 0, maxGapMs: 0, visibleMs: 0, ltCount: 0, ltMs: 0, ltMax: 0 }
}

// Startet die Messung einmal je Seite. ``getPerf`` liefert die Leistungsstufe des Geräts (für die Zuordnung).
export function startClientMetrics({ getPerf } = {}) {
  if (_started || typeof window === 'undefined' || typeof document === 'undefined') return
  _started = true
  const cid = Math.random().toString(36).slice(2, 8)   // je Seitenaufruf: trennt Tablets und Neuladen im Log
  let acc = freshAcc()
  let raf = 0, lastFrame = 0, visSince = document.hidden ? 0 : performance.now()

  const frame = (now) => {
    if (lastFrame) {
      const gap = now - lastFrame
      acc.frames++
      if (gap > SLOW_FRAME_MS) acc.slowFrames++
      if (gap > acc.maxGapMs) acc.maxGapMs = gap
    }
    lastFrame = now
    raf = requestAnimationFrame(frame)
  }
  const startFrames = () => { if (!raf) { lastFrame = 0; raf = requestAnimationFrame(frame) } }
  const stopFrames = () => { if (raf) { cancelAnimationFrame(raf); raf = 0 } }
  const closeVisible = () => { if (visSince) { acc.visibleMs += performance.now() - visSince; visSince = performance.now() } }

  document.addEventListener('visibilitychange', () => {
    if (document.hidden) { closeVisible(); visSince = 0; stopFrames() }
    else { visSince = performance.now(); startFrames() }
  })
  if (!document.hidden) startFrames()

  try {
    new PerformanceObserver((list) => {
      for (const e of list.getEntries()) {
        acc.ltCount++
        acc.ltMs += e.duration
        if (e.duration > acc.ltMax) acc.ltMax = e.duration
      }
    }).observe({ type: 'longtask', buffered: false })
  } catch (_) { /* Browser ohne Long-Task-API: lt_* bleiben 0 */ }

  setInterval(() => {
    closeVisible()
    let anims = 0
    try { anims = document.getAnimations ? document.getAnimations().length : 0 } catch (_) {}
    const mem = performance && performance.memory
    const body = buildMetricsPayload(acc, {
      cid,
      uptimeMs: performance.now(),
      nodes: document.getElementsByTagName('*').length,
      anims,
      heapBytes: mem ? mem.usedJSHeapSize : NaN,
      perf: getPerf ? getPerf() : '',
      sseMessages: sseStats.messages,
      sseReconnects: sseStats.reconnects,
      vw: window.innerWidth || 0,
      vh: window.innerHeight || 0,
    })
    acc = freshAcc()
    sseStats.messages = 0
    if (body) postJSON('/api/streamdeck/client_event', body).catch(() => {})
  }, METRICS_PERIOD_MS)
}
