// Client-Messung des Touch-Panels (06.12.2026: Deck wird über die Zeit zäh, Neuladen hilft).
import test from 'node:test'
import assert from 'node:assert/strict'
import { buildMetricsPayload } from '../web/metricsPayload.js'

const env = { cid: 'ab12cd', uptimeMs: 3723400, nodes: 459, anims: 4, heapBytes: 12 * 1048576, perf: 'full',
  sseMessages: 640, sseReconnects: 1, vw: 1280, vh: 800 }

test('Intervall ohne Sichtbarkeit meldet nichts', () => {
  assert.equal(buildMetricsPayload({ frames: 0, slowFrames: 0, maxGapMs: 0, visibleMs: 0, ltCount: 0, ltMs: 0, ltMax: 0 }, env), null)
})

test('Feste Zahlenfelder, Bildrate je sichtbarer Sekunde', () => {
  const acc = { frames: 1800, slowFrames: 12, maxGapMs: 183.6, visibleMs: 30000, ltCount: 3, ltMs: 210.4, ltMax: 96.2 }
  assert.deepEqual(buildMetricsPayload(acc, env), {
    event: 'metrics', cid: 'ab12cd', up_s: 3723, vis_s: 30, nodes: 459, anims: 4, fps: 60, slow_frames: 12,
    max_gap_ms: 184, lt_n: 3, lt_ms: 210, lt_max: 96, sse_msgs: 640, sse_rc: 1, vw: 1280, vh: 800,
    heap_kb: 12288, perf: 'full',
  })
})

test('Ohne Speicher-API und Leistungsstufe fehlen die Felder statt falscher Werte', () => {
  const acc = { frames: 60, slowFrames: 0, maxGapMs: 17, visibleMs: 1000, ltCount: 0, ltMs: 0, ltMax: 0 }
  const body = buildMetricsPayload(acc, { ...env, heapBytes: NaN, perf: '' })
  assert.equal('heap_kb' in body, false)
  assert.equal('perf' in body, false)
})
