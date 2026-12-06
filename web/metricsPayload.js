// Meldungskörper der Client-Messung (clientMetrics.js) — ohne Abhängigkeiten, damit node --test ihn prüfen kann.

// Reine Funktion (testbar): Akkumulator eines Intervalls + Umgebung → Meldungskörper. Gibt null zurück,
// wenn die Seite im ganzen Intervall nicht sichtbar war (dann gibt es nichts Aussagekräftiges zu melden).
export function buildMetricsPayload(acc, env) {
  const visS = acc.visibleMs / 1000
  if (!(visS >= 1)) return null
  const body = {
    event: 'metrics',
    cid: env.cid,
    up_s: Math.round(env.uptimeMs / 1000),
    vis_s: Math.round(visS),
    nodes: env.nodes,
    anims: env.anims,
    fps: Math.round(acc.frames / visS),
    slow_frames: acc.slowFrames,
    max_gap_ms: Math.round(acc.maxGapMs),
    lt_n: acc.ltCount,
    lt_ms: Math.round(acc.ltMs),
    lt_max: Math.round(acc.ltMax),
    sse_msgs: env.sseMessages,
    sse_rc: env.sseReconnects,
    vw: env.vw,
    vh: env.vh,
  }
  if (Number.isFinite(env.heapBytes)) body.heap_kb = Math.round(env.heapBytes / 1024)
  if (env.perf) body.perf = env.perf
  return body
}
