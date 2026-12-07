import { useEffect, useState, useRef, useMemo, useCallback } from 'preact/hooks'
import { getJSON, postJSON } from './api.js'
import { useEventStream, usePageVisible } from './sse.js'
import { startClientMetrics } from './clientMetrics.js'
import { DECK_LAYOUT_DEF, resolveStyle, keyClass, groupDeckItems, resolveColor, accentVar, applyDeckLook, LOOK_DEFAULT } from './deckstyle.js'
import { Clock, Gauge, Bar, Readout, FaderVU, fontStack, widgetFontSize } from './widgets.jsx'
import { Glyph, isGlyph, glyphName, hasGlyph, suggestGlyphName } from './icons.jsx'
import { CatalogDeck, catalogLabel } from './CatalogDeck.jsx'
import { catalogRole, isHitMonitor } from './catalogRole.js'
import './catalog.css'

// Theme-Farb-Variablen für das Deck-Theme-Override: ein Deck mit eigenem Theme färbt beim Aktivieren das
// ganze Panel um (Deck-Identität, z.B. rot=Dual / blau=Solo); verlässt man es, wird die globale Basis
// wiederhergestellt. Muss zur Hülle (theme.js) + service (_THEME_VAR_KEYS) passen.
const THEME_VAR_KEYS = ['--bg', '--bg2', '--bg3', '--line', '--fg', '--muted', '--accent', '--accent2', '--ok', '--warn', '--err', '--live', '--off', '--vu-low', '--vu-mid', '--vu-high']
import './deck.css'   // geteilte Deck-CSS (Editor .sd-* + Touch .t-*) — alle Hüllen

// 🎛 Deck — Soft-Stream-Deck: rendert die config-getriebene Registry wie das echte Plugin,
// live aufgelöst (Farbe/Icon/Bild/Titel) und per Tipp ausgelöst.
//
// Datenmodell v2 (Shared-Pool): die Button-FUNKTION ist global (`/resolved` per id); die
// Platzierung lebt PRO DECK als Item {button, category, style, hidden}. Jedes Deck hat sein
// EIGENES Layout (Raster/Größe/Gap/Schrift) + eigene Kategorien.
//
// ORDNER (open_deck): ein Button mit action.type==='open_deck' ist ein Ordner — beim Tippen
// öffnet sich das Ziel-Deck. mode='replace' → Unterseite (Navigations-Stack + Zurück-Pfeil);
// mode='radial' → die Buttons fächern im Kreis um den Anker auf (Overlay). Das Panel kennt die
// Aktion aus der Registry (`actionById`), navigiert lokal und löst KEINEN Press aus.
//
// VOLLBILD (fullscreen): ein ⛶-Knopf in der Deck-Leiste schaltet „nur das aktive Deck" — die
// Deck-Auswahl + der Knopf selbst verschwinden und es wird `body.dc-deck-fs` gesetzt, worüber die
// Host-Hülle ihre EIGENE Navigation ausblendet (Kern bleibt host-agnostisch). Zurück per Wisch von
// oben nach unten (oder Escape). Die Ordner-Navigation (.t-nav) bleibt im Vollbild nutzbar.

// PLUGIN-BUTTON (plugin_page, Strang deck-plugins-20261207-01): oeffnet die Seite seiner Instanz wie ein
// Ordner. Das Ziel (``action.deck``) loest der Server beim Ausliefern der Registry auf.
const openerTarget = (a) => (a && (a.type === 'open_deck' || a.type === 'plugin_page') && a.deck) ? a.deck : ''
// Wirksamer Oeffner: ein Plugin-Button ohne eigene Wahl nimmt den Standard seiner Seite (Ansicht,
// Schliessen nach einer Aktion; Registry-Ausgabe page_mode/page_close — Strang deck-plugins-20261207-01, F01).
const openerEntry = (a) => {
  if (!a || a.type !== 'plugin_page') return { ...a }
  return { ...a, mode: a.mode || a.page_mode || 'replace',
           close_on_action: typeof a.close_on_action === 'boolean' ? a.close_on_action : a.page_close !== false }
}

// Bild-Vorladung: alle State-Icons des Pools einmal in den Browser-Cache holen → kein Flackern.
const _preloadedIcons = new Set()
function preloadDeckImages(poolButtons) {
  const urls = new Set()
  for (const b of poolButtons || []) {
    const d = b.default || {}
    if (d.image) urls.add(d.image)
    for (const st of b.states || []) if (st && st.image) urls.add(st.image)
  }
  for (const u of urls) {
    if (_preloadedIcons.has(u)) continue
    _preloadedIcons.add(u)
    const img = new Image()
    img.src = u
  }
}

// Start-Deck wählen: URL-Param ?deck= (Pinning) → localStorage → erstes Deck → Default.
function pickInitialDeck(deckList, def) {
  const ids = new Set((deckList || []).map((d) => d.id))
  try {
    const fromUrl = new URLSearchParams(location.search).get('deck')
    if (fromUrl && ids.has(fromUrl)) return fromUrl
  } catch {}
  try {
    const stored = localStorage.getItem('sd.deck') || ''
    if (stored && ids.has(stored)) return stored
  } catch {}
  return (deckList && deckList[0] && deckList[0].id) || def
}

// Verlaufs-Puffer für Graph-Kacheln: bei jedem resolved-Push den Roh-`value` jedes Buttons anhängen
// (gedeckelt). Wird für ALLE numerischen Werte gesammelt; nur Graph-Kacheln lesen ihn. Schnell sampeln /
// grob anzeigen: hier sammelt das Frontend, was der Eval-Loop pusht — eine spätere High-Rate-Quelle
// (z.B. PresentMon-Frametimes) füllt denselben Puffer feiner.
const _HIST_CAP = 1300   // Backstop-Deckel je Kachel (deckt ein 1800-s-Fenster @ ~1,5-s-Push ab) — das Anzeige-Fenster ist zeitbasiert
function _accumHist(hist, tsHist, buttons, now) {
  for (const id in buttons) {
    const v = Number(buttons[id] && buttons[id].value)
    if (Number.isFinite(v)) {
      const arr = hist[id] || (hist[id] = [])
      const ts = tsHist[id] || (tsHist[id] = [])
      arr.push(v); ts.push(now)
      if (arr.length > _HIST_CAP) { arr.shift(); ts.shift() }
    }
  }
}
// Zeit-Fenster einer Graph-Kachel: aus dem gedeckelten Verlauf nur die Werte der letzten `winSec` Sekunden.
// Das Fenster ist ZEITbasiert (nicht Punkte-fix) → global + pro Kachel einstellbar; ohne winSec = voller Puffer.
function histWindow(vals, tss, winSec, now) {
  if (!vals || vals.length < 2) return vals || []
  if (!tss || tss.length !== vals.length || !(winSec > 0)) return vals
  const cutoff = now - winSec * 1000
  let start = 0
  while (start < tss.length && tss[start] < cutoff) start++
  if (start > vals.length - 2) start = Math.max(0, vals.length - 2)   // alles älter als das Fenster → letzte 2 behalten (Linie nie leer)
  return start === 0 ? vals : vals.slice(start)
}

// ── Per-Gerät-Leistungsstufe (localStorage 'rd.perf') ────────────────────────────────────────────
// Drosselt die Live-Render-Rate für schwache Tablets: 'full' = bisheriges Verhalten (KEIN Throttle),
// 'balanced'/'eco' zeichnen Verlaufs-Graph + Live-Werte seltener neu — optisch praktisch gleich (Status/
// Trend), aber drastisch weniger Client-Last. Pro Gerät wie das Theme: der starke S11 bleibt 'full', der
// schwache Lenovo wählt 'eco'. Wirkt auf FastGraph (fps/frametime-Poll) UND den buttons-Push (setVis).
// 'ultra' = ÜBER 'full', opt-in für sehr starke Geräte (z.B. Legion-Tab): kein Throttle (wie full) +
// schnellerer Frametime-Graph (Quelle = PresentMon 32-60 Hz, gibt echten Spielraum her). B-Option
// (eco/balanced) bleibt unberührt → best of both worlds; Default 'full' = null Regression.
export const PERF_GAPS = { ultra: 0, full: 0, balanced: 90, eco: 150 }   // ms Mindestabstand zwischen Live-Updates
export function perfMode() {
  try { const m = localStorage.getItem('rd.perf'); return PERF_GAPS[m] != null ? m : 'full' } catch { return 'full' }
}

// ── Per-Gerät-Deck-Größe (localStorage 'rd.scale') ───────────────────────────────────────────────
// Skaliert NUR die Anzeige dieses Geräts: multipliziert Kachel-Größe (--sd-size), Schrift (--sd-font)
// und Abstand mit einem Faktor. Das Deck-Layout (button_size) ist PRO DECK + geräteübergreifend geteilt —
// dieser Faktor lässt dasselbe 8-Zoll-Deck auf einem 11-Zoll-Tablet größer erscheinen, OHNE das Layout
// (und damit die anderen Geräte) zu verändern. Pro Gerät wie Theme/Leistungsstufe. Default 1 = unverändert.
export const SCALE_STEPS = [['0.85', 'S'], ['1', 'M'], ['1.25', 'L'], ['1.5', 'XL'], ['1.85', 'XXL']]
export function deckScale() {
  try { const v = parseFloat(localStorage.getItem('rd.scale')); return (v >= 0.5 && v <= 2.5) ? v : 1 } catch { return 1 }
}

// Haptik: kurzer Vibrationspuls bei bestätigtem Tap. Android-WebView leitet navigator.vibrate NICHT an den
// Motor durch → native APK-Bridge DeckHostNative.vibrate(ms) (v0.17.0, echter System-Vibrator + VIBRATE-Perm)
// bevorzugt, sonst Browser-navigator.vibrate. Per-Gerät abschaltbar (localStorage 'rd.haptic', Default an).
export function hapticOn() {
  try { return localStorage.getItem('rd.haptic') !== 'off' } catch { return true }
}
// Stärke = Pulslänge in ms (Amplitude ist auf den meisten Geräten eh schon ~max/DEFAULT_AMPLITUDE bzw. gar
// nicht steuerbar → Dauer ist der zuverlässige, geräteübergreifende Hebel). Default = Mittel (20 ms).
export const HAPTIC_STEPS = [['12', 'Sanft'], ['20', 'Mittel'], ['35', 'Stark']]
export function hapticMs() {
  try { const v = parseInt(localStorage.getItem('rd.hapticms'), 10); return (v >= 5 && v <= 80) ? v : 20 } catch { return 20 }
}
export function buzz(ms) {
  if (!hapticOn()) return
  const dur = ms || hapticMs()
  try {
    const n = typeof window !== 'undefined' && window.DeckHostNative
    if (n && typeof n.vibrate === 'function') { n.vibrate(dur); return }
    if (typeof navigator !== 'undefined' && navigator.vibrate) navigator.vibrate(dur)
  } catch (_) {}
}

// High-Rate-Graph für fps/frametime: pollt /api/frametime/series schnell (die Quelle = PresentMon
// sampelt im ms-Bereich; die Anzeige liest gröber). Zeigt einen klaren Hinweis, wenn keine Daten
// (kein Spiel / PresentMon fehlt) — nie stumm leer. ``ms`` = Poll-/Render-Intervall (per-Gerät gedrosselt).
function FastGraph({ kind, color, opts, ms }) {
  const [data, setData] = useState([])
  const [pct, setPct] = useState(null)
  const [fps, setFps] = useState(0)
  const [msg, setMsg] = useState(null)
  const visible = usePageVisible()
  useEffect(() => {
    if (!visible) return   // Tab/Display aus → den schnellsten Poll (~18 Hz) ganz aussetzen
    let alive = true, n = 0
    const tick = () => {
      getJSON('/api/frametime/series?kind=' + kind).then((d) => {
        if (!alive) return
        setData(d.data || [])
        setMsg((d.data && d.data.length > 1) ? null : (d.reason || (d.available ? 'warte auf ein Spiel' : 'PresentMon fehlt')))
      }).catch(() => {})
      if (n % 9 === 0) getJSON('/api/frametime/status').then((d) => { if (alive) { setPct(d.percentiles || null); setFps(d.fps || 0) } }).catch(() => {})  // ~2.5 Hz: Perzentile + fps fürs Zeitfenster
      n++
    }
    tick()
    const iv = setInterval(tick, ms || 55)   // full ~18 Hz; per-Gerät gedrosselt (balanced/eco → seltener)
    return () => { alive = false; clearInterval(iv) }
  }, [kind, visible, ms])
  if (msg && (!data || data.length < 2)) return <div class="t-spark-msg">{msg}</div>
  // Frametime: FESTES ~2,6-s-Zeitfenster (fps-abhängige Frame-Zahl, da echte Per-Frame-Daten) → ruhiger, RTSS-
  //   ähnlicher Verlauf statt sub-sekündlichem Geflacker. FPS: ~20 s, ausgedünnt + geglättet.
  if (kind === 'frametime') {
    // Backend liefert fixe ~32–60 Hz (Median je Loop, grobe Spikes durchgereicht) → kürzeres Fenster
    // (100 Samples ≈ 3 s) läuft RTSS-artig zügig durch, fps-unabhängig, gleichmäßiges Scrollen.
    return <FrametimeSpark data={data.slice(-100)} pct={pct} color={isDim(color) ? '#39d8ff' : color} opts={opts} />
  }
  return <Sparkline data={downsample(data, 240)} color={isDim(color) ? '#37e0a3' : color} minSpan={kind === 'fps' ? 40 : 0} pct={pct} opts={opts} />
}

// Spike-erhaltende Render-Verdichtung (Max je Bucket): eine SVG-Linie braucht nie mehr Punkte als die Kachel
// breit ist — 1000+ Per-Frame-Punkte bei hoher Rate würgen schwache Tablets ab (Ruckeln + Verbindungsabbruch,
// weil der Hauptthread den SSE-Stream nicht mehr bedient). Max je Bucket erhält Spikes (anders als „jeden N-ten").
function dsMaxBucket(arr, target) {
  if (arr.length <= target) return arr
  const out = new Array(target), step = arr.length / target
  for (let i = 0; i < target; i++) {
    let m = 0
    const a = Math.floor(i * step), b = Math.min(arr.length, Math.floor((i + 1) * step))
    for (let j = a; j < b; j++) if (arr[j] > m) m = arr[j]
    out[i] = m
  }
  return out
}

// Frametime-Spike-Graph im RTSS/Afterburner-Stil: FESTE, ruhige Y-Skala (base×4, Median über mehrere Sekunden →
// atmet NICHT bei jedem Spike), Spikes clippen oben statt die ganze Kurve zu reskalieren. Fixe ms-Referenzlinien
// (60/120/144 fps), Flächen-Glow, scharfe Per-Frame-Linie, rote Glow-Beams bei echten Spikes (>2.2× Baseline) +
// 1%-low/avg-Readout aus echten PresentMon-Perzentilen. Quelle = pmConsumeFrames (jeder Frame erfasst),
// Anzeige-Ring = 60-Hz-Fixrate (schlimmster Frame je Loop) → Spikes erhalten + gleichmäßiges Scrollen.
function FrametimeSpark({ data, pct, color, opts }) {
  const o = opts || {}
  const arr = (data || []).filter((v) => v > 0)
  if (arr.length < 2) return <div class="t-spark t-spark-wait" />
  const sorted = arr.slice().sort((a, b) => a - b)
  const base = sorted[Math.floor(sorted.length * 0.5)] || 1        // Median über das ganze (mehrsekündige) Fenster = sehr stabil
  const disp = dsMaxBucket(arr, 220)                               // nur ~220 SVG-Punkte rendern (Spikes erhalten) → kein Tablet-Ruckeln/Disconnect
  const W = 100, H = 36, n = disp.length
  // FESTE Skala = base×4: der Median ist über Sekunden stabil → die Skala ATMET NICHT mehr bei jedem Spike.
  // Spikes clippen oben („an die Decke", prominent) statt die ganze Kurve groß/klein zu reskalieren (= das Geflacker).
  const scale = Math.max(base * 4, 0.1)
  const px = (i) => (i / (n - 1)) * W
  const py = (v) => H - Math.max(0, Math.min(1, v / scale)) * (H - 2) - 1
  // Pro-Element-Farben/Stärke wie die Sparkline (PresentMon-Graphen sind so einstellbar wie HWiNFO-Graphen).
  const lineC = vizColor(o.lineColor) || vizColor(o.color) || vizColor(color) || '#39d8ff'
  const fillC = vizColor(o.fillColor) || lineC
  const dotC = vizColor(o.dotColor) || lineC
  const showLine = o.line !== false, showFill = o.fill !== false, showDot = o.dot !== false
  const lw = (Number.isFinite(+o.lineWidth) && +o.lineWidth > 0) ? +o.lineWidth : 1.3
  const line = disp.map((v, i) => px(i).toFixed(1) + ',' + py(v).toFixed(1)).join(' ')
  const refs = [[16.67, '60'], [8.33, '120'], [6.94, '144']].filter(([ms]) => ms < scale * 0.96)   // fixe ms-Linien, nur wenn im Bild
  const beams = []
  for (let i = 0; i < n; i++) {
    if (disp[i] > base * 2.2) {                                    // echter Spike (deutlich über Baseline)
      const inten = Math.max(0.3, Math.min(1, (disp[i] - base * 2.2) / (base * 4)))
      beams.push({ x: px(i), y: py(disp[i]), inten, k: i })
    }
  }
  const lx = px(n - 1), ly = py(disp[n - 1])
  const gid = 'ftg_' + String(fillC).replace(/[^a-z0-9]/gi, '')
  return (
    <div class="t-graph">
      <svg class="t-spark" viewBox={`0 0 ${W} ${H}`} preserveAspectRatio="none">
        {showFill && <defs><linearGradient id={gid} x1="0" x2="0" y1="0" y2="1">
          <stop offset="0" style={`stop-color:${fillC};stop-opacity:0.30`} /><stop offset="1" style={`stop-color:${fillC};stop-opacity:0`} />
        </linearGradient></defs>}
        {showFill && <polygon points={`0,${H} ${line} ${W},${H}`} fill={`url(#${gid})`} />}
        {refs.map(([ms, lbl]) => <line key={lbl} x1="0" y1={py(ms).toFixed(1)} x2={W} y2={py(ms).toFixed(1)}
              stroke="#6c84a0" stroke-width="0.5" stroke-dasharray="1.5 3" opacity="0.4" vector-effect="non-scaling-stroke" />)}
        {beams.map((s) => <line key={s.k} x1={s.x.toFixed(1)} y1={H} x2={s.x.toFixed(1)} y2={s.y.toFixed(1)}
              stroke="#ff5d5d" stroke-width={(0.6 + s.inten).toFixed(1)} opacity={(0.18 + s.inten * 0.4).toFixed(2)}
              vector-effect="non-scaling-stroke" style={`filter:drop-shadow(0 0 ${(1 + s.inten * 2.5).toFixed(0)}px #ff5d5d)`} />)}
        {showLine && <polyline points={line} fill="none" stroke-linejoin="round" stroke-linecap="round"
                  vector-effect="non-scaling-stroke" style={`stroke:${lineC};stroke-width:${lw};filter:drop-shadow(0 0 2px ${lineC})`} />}
      </svg>
      {showDot && <span class="t-graph-dot" style={`left:${lx.toFixed(1)}%;top:${(ly / H * 100).toFixed(1)}%;background:${dotC};box-shadow:0 0 6px ${dotC}`} />}
      {refs.map(([ms, lbl]) => <span key={lbl} class="t-graph-ref" style={`top:${(py(ms) / H * 100).toFixed(1)}%`}>{lbl}</span>)}
      {pct && pct.frametime_1pct ? <span class="t-graph-lbl t-graph-max" style="color:#ff8a8a">1%↑ {pct.frametime_1pct}ms</span> : null}
    </div>
  )
}

// Mini-Verlaufskurve (Sparkline) aus einer Zahlenreihe — autoskaliert auf Min/Max der Daten.
// Politur: Fläche unter der Kurve gefüllt, Live-Punkt am aktuellen Wert, Min/Max-Werte in den Ecken.
// Stat-Kachelfarbe: opts.color (fam:-Token/Theme/Hex) bevorzugt, sonst die Tasten-Farbe (v.color); bei festem
// Bereich + oberste 20% (crit) → ROT. Sonst CSS-Gold. Farbe via resolveColor (löst fam:/Theme live auf → Stat
// folgt dem Theme), Glow-Alpha via color-mix (funktioniert mit CSS-Var; früher brach `${sc}88` bei Tokens).
export function statStyle(v, o) {
  o = o || {}
  let sc = o.color || ((v.color && !isDim(v.color)) ? v.color : null)
  if (Number.isFinite(+o.min) && Number.isFinite(+o.max) && o.crit !== false && v.value != null && v.value !== '') {
    const t = (+v.value - +o.min) / ((+o.max - +o.min) || 1)
    if (t >= 0.8) sc = '#ff5252'
  }
  if (!sc) return ''
  const c = resolveColor(sc)
  return `color:${c};text-shadow:0 0 9px color-mix(in srgb, ${c} 53%, transparent),0 0 2px ${c}`
}

// Mini-Verlaufskurve. Jedes Element EINZELN einstellbar (opts, alle optional → Default = an, Farbe folgt der Basis):
//   line/lineColor/lineWidth · fill/fillColor · dot/dotColor · labels (Min/Max-Eckwerte) · color (Basis-/Familienfarbe).
// Farben via resolveColor → fam:-Token / Theme-Keyword lösen sich LIVE auf (theme-follow); SVG-tauglich über style
// (stroke/stop-color) statt Attribut. Basis-Farbe = lineColor → opts.color (Familien-Token) → color-Prop (Tasten-Farbe).
export function Sparkline({ data, color, minSpan, pct, opts, uid }) {
  const arr = data || []
  if (arr.length < 2) return <div class="t-spark t-spark-wait" />
  const o = opts || {}
  const fixed = Number.isFinite(+o.min) && Number.isFinite(+o.max) && +o.max > +o.min   // feste Skala aus min/max (genagelt)
  let dmin = Infinity, dmax = -Infinity
  for (const v of arr) { if (v < dmin) dmin = v; if (v > dmax) dmax = v }
  let lo, hi
  if (fixed) { lo = +o.min; hi = +o.max }
  else {
    lo = dmin; hi = dmax
    if (lo === hi) { lo -= 1; hi += 1 }            // flache Linie nicht durch 0 teilen
    const mid = (lo + hi) / 2
    const span = Math.max((hi - lo) * 1.3, minSpan || 0)   // ≥ minSpan (FPS: 40 fps fest) → kleine Wackler bleiben klein
    lo = mid - span / 2; hi = mid + span / 2
  }
  const W = 100, H = 36, n = arr.length
  const px = (i) => (i / (n - 1)) * W
  const py = (v) => Math.max(1, Math.min(H - 1, H - ((v - lo) / (hi - lo)) * H))   // bei fester Skala in der Kachel halten
  const path = smoothPath(arr.map((v, i) => [px(i), py(v)]))   // weiche Bezier-Kurve statt kantiger Geraden
  const lx = px(n - 1), ly = py(arr[n - 1])
  // Pro-Element-Farben (geteilter vizColor: fam:/Theme → var(); Hex bleibt; dim/leer → Fallback).
  const lineC = vizColor(o.lineColor) || vizColor(o.color) || vizColor(color) || '#39d8ff'
  const fillC = vizColor(o.fillColor) || lineC
  const dotC = vizColor(o.dotColor) || lineC
  // 🎨 Variante (rein kosmetisch, generisch): '' = Klassisch (unverändert). neon = starker Glow · minimal =
  // dünne Linie ohne Füllung/Punkt/Eckwerte · dashed = Strichlinie · bars = Balken-Verlauf · gradient = Verlaufs-Linie.
  const variant = o.variant || ''
  const dFill = !(variant === 'minimal' || variant === 'dashed' || variant === 'bars')
  const dDot = !(variant === 'minimal' || variant === 'bars')
  const dLabels = variant !== 'minimal'
  const showLine = variant === 'bars' ? false : (o.line !== false)
  const showFill = (o.fill === undefined ? dFill : o.fill !== false)
  const showDot = (o.dot === undefined ? dDot : o.dot !== false)
  const showLabels = (o.labels === undefined ? dLabels : o.labels !== false)
  const dLW = variant === 'neon' ? 2.6 : variant === 'minimal' ? 1.4 : 2
  const lw = (Number.isFinite(+o.lineWidth) && +o.lineWidth > 0) ? +o.lineWidth : dLW
  const glow = variant === 'neon' ? 5.5 : variant === 'minimal' ? 0 : 2.5
  const fillOp = variant === 'neon' ? 0.45 : 0.32
  const dash = variant === 'dashed' ? 'stroke-dasharray:3.5 2.6;' : ''
  const fmt = (v) => (Math.abs(v) >= 100 ? String(Math.round(v)) : String(Math.round(v * 10) / 10))
  // Kritischer Bereich = oberste 20% (nur bei fester Skala + crit !== false): rote Zone + Linie wird darin rot.
  const crit = fixed && o.crit !== false
  const critY = crit ? py(lo + (hi - lo) * 0.8) : 0
  const curCrit = crit && arr[n - 1] >= lo + (hi - lo) * 0.8
  const sid = String(uid || 'x').replace(/[^a-z0-9_]/gi, '')
  const cid = 'crit_' + sid, gid = 'gfill_' + sid, stid = 'sgrad_' + sid
  const lineStroke = variant === 'gradient' ? `url(#${stid})` : lineC
  const lineGlowC = variant === 'gradient' ? fillC : lineC
  const lineStyle = `stroke:${lineStroke};stroke-width:${lw};${dash}` + (glow ? `filter:drop-shadow(0 0 ${glow}px ${lineGlowC})` : '')
  // Balken-Verlauf: ~36 vertikale Balken (Max je Bucket erhält Spitzen) statt Linie/Fläche.
  let barEls = null
  if (variant === 'bars') {
    const N = Math.min(40, n), bw = (W / N) * 0.66
    barEls = []
    for (let i = 0; i < N; i++) {
      const a = Math.floor(i * n / N), b = Math.max(a + 1, Math.floor((i + 1) * n / N))
      let m = -Infinity; for (let j = a; j < b; j++) if (arr[j] > m) m = arr[j]
      const x = (i / N) * W + (W / N - bw) / 2, y = py(m)
      const hot = crit && m >= lo + (hi - lo) * 0.8
      barEls.push(<rect key={i} x={x.toFixed(1)} y={y.toFixed(1)} width={bw.toFixed(1)} height={(H - y).toFixed(1)}
        rx="0.6" fill={hot ? '#ff5252' : lineC} style={glow ? `filter:drop-shadow(0 0 1.6px ${lineC})` : ''} opacity="0.92" />)
    }
  }
  return (
    <div class="t-graph">
      <svg class="t-spark" viewBox={`0 0 ${W} ${H}`} preserveAspectRatio="none">
        <defs>
          {showFill && <linearGradient id={gid} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0" style={`stop-color:${fillC};stop-opacity:${fillOp}`} />
            <stop offset="1" style={`stop-color:${fillC};stop-opacity:0`} />
          </linearGradient>}
          {variant === 'gradient' && <linearGradient id={stid} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0" style={`stop-color:color-mix(in srgb, ${lineC} 35%, #ffffff)`} />
            <stop offset="1" style={`stop-color:${lineC}`} />
          </linearGradient>}
          {crit && <clipPath id={cid}><rect x="0" y="0" width={W} height={critY.toFixed(1)} /></clipPath>}
        </defs>
        {crit && <rect x="0" y="0" width={W} height={critY.toFixed(1)} fill="#ff4d4d" opacity="0.1" />}
        {variant === 'bars' ? barEls : <>
          {showFill && <path d={`${path} L ${W} ${H} L 0 ${H} Z`} fill={`url(#${gid})`} stroke="none" />}
          {showLine && <path d={path} fill="none" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"
                style={lineStyle} />}
          {showLine && crit && <path d={path} fill="none" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"
                clip-path={`url(#${cid})`} style={`stroke:#ff5252;stroke-width:${lw};${dash}` + (glow ? `filter:drop-shadow(0 0 2.5px #ff5252)` : '')} />}
        </>}
        {crit && <line x1="0" y1={critY.toFixed(1)} x2={W} y2={critY.toFixed(1)} stroke="#ff5252" stroke-width="0.5"
              stroke-dasharray="2 2" opacity="0.5" vector-effect="non-scaling-stroke" />}
      </svg>
      {showDot && <span class="t-graph-dot" style={`left:${lx.toFixed(1)}%;top:${(ly / H * 100).toFixed(1)}%;background:${curCrit ? '#ff5252' : dotC};box-shadow:0 0 6px ${curCrit ? '#ff5252' : dotC}`} />}
      {showLabels && (pct && pct.fps_1pct_low
        ? <span class="t-graph-lbl t-graph-max" style="color:#ff8a8a">1%↓ {Math.round(pct.fps_1pct_low)}</span>
        : <span class="t-graph-lbl t-graph-max">{fmt(dmax)}</span>)}
      {showLabels && (pct && pct.fps_avg
        ? <span class="t-graph-lbl t-graph-min">Ø {Math.round(pct.fps_avg)}</span>
        : <span class="t-graph-lbl t-graph-min">{fmt(dmin)}</span>)}
    </div>
  )
}

// Vertikaler Fader: Schieberegler (vertikal ziehen = Level setzen) + Live-VU-Säule daneben;
// Tippen OHNE Ziehen = Mute-Toggle. REINE Panel-Kachel — das physische Stream Deck zeigt stattdessen
// Titel/Level% + Druck=Mute (Backend _act_wavelink / _act_winaudio). Zwei Quellen über den Monitor-Typ:
//   • wavelink_level → Wave-Link Mix/Channel (meters/state = geteilte Wave-Link-Polls).
//   • winaudio_volume → der allgemeine Windows-Master-Lautstärkeregler (wa = geteilter winaudio-Poll).
// Alle Polls sind vom Deck GETEILT (ein Request für ALLE Fader, nicht pro Kachel).
// (Das frühere JS-`darken` für --acc-dim ist weg: --acc-dim leitet sich jetzt in deck.css via
//  color-mix aus --acc ab → folgt auch Theme-gebundenen Akzentfarben statt nur reiner Hex.)

// Windows-Audio liefert einen ROHEN Linear-Peak (0..1) — optisch sehr niedrig (anders als Wave Links
// perzeptueller Prozent-Pegel). Auf eine dBFS-Skala (-48..0 dB) mappen, damit die VU genauso lebendig
// füllt wie die Wave-Link-Säulen. (-48 dB = leer, 0 dB = voll; Empfindlichkeit über die 48 justierbar.)
function waMeter(p) {
  p = +p
  if (!(p > 0)) return 0
  const db = 20 * Math.log10(p)
  return Math.max(0, Math.min(1, (db + 48) / 48))
}

// Dunkle/leere Linienfarbe (z.B. die #222-Kachelfarbe) → durch eine kräftige Glow-Farbe ersetzen, damit
// Graphen NIE „grau auf grau" sind. Luminanz < 70 = zu dunkel.
function isDim(hex) {
  const m = /^#?([0-9a-f]{6})$/i.exec(hex || '')
  if (!m) return true
  const n = parseInt(m[1], 16)
  return (0.299 * ((n >> 16) & 255) + 0.587 * ((n >> 8) & 255) + 0.114 * (n & 255)) < 70
}

// Eine Viz-Farbe auflösen (geteilt von Sparkline + FrametimeSpark): fam:/Theme-Token → var(); Hex bleibt.
// Dim-Sentinel (#222 …) oder leer → null, damit der Aufrufer auf seine Standardfarbe zurückfällt.
function vizColor(x) { if (!x) return null; const r = resolveColor(x); if (!r) return null; return (r[0] === '#' && isDim(r)) ? null : r }

// Catmull-Rom → kubische Bezier: weiche Kurve durch die Punkte (statt kantiger Geraden).
function smoothPath(pts) {
  if (!pts || pts.length < 3) return 'M ' + (pts || []).map((p) => p[0].toFixed(1) + ' ' + p[1].toFixed(1)).join(' L ')
  let d = 'M ' + pts[0][0].toFixed(1) + ' ' + pts[0][1].toFixed(1)
  for (let i = 0; i < pts.length - 1; i++) {
    const p0 = pts[i - 1] || pts[i], p1 = pts[i], p2 = pts[i + 1], p3 = pts[i + 2] || p2
    const c1x = p1[0] + (p2[0] - p0[0]) / 6, c1y = p1[1] + (p2[1] - p0[1]) / 6
    const c2x = p2[0] - (p3[0] - p1[0]) / 6, c2y = p2[1] - (p3[1] - p1[1]) / 6
    d += ' C ' + c1x.toFixed(1) + ' ' + c1y.toFixed(1) + ' ' + c2x.toFixed(1) + ' ' + c2y.toFixed(1) + ' ' + p2[0].toFixed(1) + ' ' + p2[1].toFixed(1)
  }
  return d
}
// Auf ~target Punkte ausdünnen (kleine Kachel braucht keine 1200 Punkte; hält den Spline performant).
function downsample(arr, target) {
  if (!arr || arr.length <= target) return arr || []
  const step = arr.length / target, out = []
  for (let i = 0; i < target; i++) out.push(arr[Math.floor(i * step)])
  return out
}

// Button-Symbol mit Fallback-Kette: Bild (z. B. echtes Programm-Icon vom Desktop-Ordner) → SVG-Glyph
// (g:name, zeichnet mit currentColor → folgt der Kachelfarbe) → Emoji-Text → '•'. Schlägt ein Bild fehl
// (404 — kein extrahierbares Icon), fällt es sauber auf das Glyph/Emoji zurück statt ein kaputtes Bild.
function KeyImg({ image, icon }) {
  const [err, setErr] = useState(false)
  if (!err && image) return <img class="t-key-img" src={image} alt="" onError={() => setErr(true)} />
  if (isGlyph(icon) && hasGlyph(glyphName(icon)))
    return <span class="t-key-icon t-key-glyph"><Glyph name={glyphName(icon)} /></span>
  return <span class="t-key-icon">{(isGlyph(icon) ? glyphName(icon) : icon) || '•'}</span>
}

// ── Langer Druck (generisch, docs/deck_long_press/DESIGN.md im Haupt-Repo) ──────────────
// Nur Tasten, deren resolved-Eintrag ``has_long`` meldet, bekommen Halte-Handler — alle anderen
// behalten exakt den bisherigen Klickpfad (kein Timer, keine Verzögerung). Halten ≥ Schwelle löst
// GENAU den langen Druck aus; der danach folgende Klick wird verworfen. Bewegung über die Toleranz
// (resolved.long_press_slop_px, global im Look), Verlassen, Abbruch oder ein Deck-Wisch brechen ab,
// ohne etwas auszulösen — auch keinen kurzen Druck. Tastatur-Klick = kurzer Druck.
// Touch (Fixrunde 26.09. F01): Tasten mit langem Druck tragen `t-hold` (touch-action/user-select/
// callout aus, Bild nicht ziehbar) und fangen den Zeiger ein — der Browser darf die Geste nicht
// mehr als Schwenk/Bild-Ziehen übernehmen (pointercancel). Jeder Abbruch wird als client_event gemeldet.
const _hold = { id: '', timer: null, x: 0, y: 0, t0: 0, ptr: '', fired: '', setHolding: null }
function _holdStop() {
  if (_hold.timer) { clearTimeout(_hold.timer); _hold.timer = null }
  if (_hold.id && _hold.setHolding) _hold.setHolding('')
  _hold.id = ''
}
// Gedrosselte Diagnose an den Host (POST /api/streamdeck/client_event): nur feste Felder, keine
// Personendaten. Der Server drosselt verbindlich; hier nur ein leichter Schutz gegen Dauerfeuer.
const _gestureReports = []
function reportGesture(fields) {
  const now = Date.now()
  while (_gestureReports.length && now - _gestureReports[0] > 10000) _gestureReports.shift()
  if (_gestureReports.length >= 10) return
  _gestureReports.push(now)
  postJSON('/api/streamdeck/client_event', fields).catch(() => {})
}
const holdMs = (v) => Math.max(250, Number(v && v.long_press_ms) || 600)
const holdSlop = (v) => Math.max(1, Number(v && v.long_press_slop_px) || 16)
function holdHandlers(id, v, onTap, { stop = false, setHolding = null } = {}) {
  const click = (e) => {
    if (stop) e.stopPropagation()
    if (_hold.fired === id) {                            // Klick nach Langdruck/Abbruch derselben Geste verwerfen
      _hold.fired = ''
      if (e.detail !== 0) { e.preventDefault(); return } // Tastatur-Klick (detail 0) bleibt ein kurzer Druck
    }
    onTap(id, e)
  }
  if (!v || !v.has_long) return { onClick: click }
  const ms = holdMs(v), slop = holdSlop(v)
  const report = (event, reason, extra = {}) => reportGesture({ bid: id, event, reason, variant: 'long',
    pointer: _hold.ptr, held_ms: Date.now() - _hold.t0, threshold_ms: ms, slop, ...extra })
  const release = () => { if (_hold.id === id) _holdStop() }   // Loslassen vor der Schwelle → Klick = kurzer Druck
  const abort = (reason, extra) => {                    // Geste verworfen: weder lang noch kurz
    if (_hold.id !== id) return
    report('abort', reason, extra)
    _holdStop()
    _hold.fired = id                                     // gilt bis zur nächsten Geste (pointerdown), kein Zeitfenster
  }
  return {
    onClick: click,
    onContextMenu: (e) => {                              // Android: Langdruck öffnet sonst das Kontextmenü
      e.preventDefault()
      if (_hold.id === id) report('info', 'contextmenu')
    },
    onDragStart: (e) => { e.preventDefault(); if (_hold.id === id) report('info', 'dragstart') },
    onPointerDown: (e) => {
      if (e.pointerType === 'mouse' && e.button !== 0) return
      _holdStop()
      _hold.fired = ''
      _hold.id = id; _hold.x = e.clientX; _hold.y = e.clientY; _hold.t0 = Date.now(); _hold.ptr = e.pointerType || ''
      const el = e.currentTarget
      try { el.setPointerCapture(e.pointerId) } catch (_) {}   // Zeiger bleibt bei dieser Taste
      _hold.setHolding = setHolding
      if (setHolding) setHolding(id)               // Fortschritt als Render-Zustand (überlebt Live-Updates)
      _hold.timer = setTimeout(() => {
        _hold.timer = null
        report('fire', 'threshold')
        _holdStop()
        _hold.fired = id                           // der folgende Klick dieser Geste löst nichts mehr aus
        onTap(id, { currentTarget: el }, 'long')
      }, ms)
    },
    onPointerMove: (e) => {
      if (_hold.id !== id) return
      const dx = Math.round(e.clientX - _hold.x), dy = Math.round(e.clientY - _hold.y)
      if (Math.abs(dx) > slop || Math.abs(dy) > slop) abort('move', { dx, dy })
    },
    onPointerUp: release,
    onPointerCancel: () => abort('cancel'),              // abgebrochene Geste: auch der Klick löst nichts aus
    onPointerLeave: () => abort('leave'),
    onLostPointerCapture: () => abort('lostcapture'),    // nach pointerup ist die Geste schon beendet → nichts
  }
}
const holdStyle = (v) => (v && v.has_long) ? `;--hold-ms:${holdMs(v)}ms;` : ''
const holdClass = (v) => (v && v.has_long) ? ' t-hold' : ''
const LongBadge = () => <><span class="t-long-badge" aria-hidden="true">⏱</span><span class="t-long-bar" aria-hidden="true" /></>

function Fader({ id, v, mon, meters, state, wa, dev, app, proc, onMute, onPress, meter, iconOnly, skin, opts }) {
  const isWa = mon.type === 'winaudio_volume'
  const isApp = mon.type === 'app_volume'
  // Pegel per HTTP (level_http): Regler = Monitor-Zustand der Taste (vom Server gepollt), Schreiben über
  // den Deck-Proxy; VU nur, wenn die Taste ein eigenes ``meter`` (Wave Link) trägt — Regler und VU getrennt.
  const isLh = mon.type === 'level_http'
  const lh = isLh ? ((v.value && typeof v.value === 'object') ? v.value : {}) : null
  const lhLocked = isLh && lh.editable !== true
  const lhMeterId = isLh && meter && meter.type === 'wavelink' ? String(meter.id || '') : ''
  const ttype = mon.target_type || 'mix'
  const targetId = mon.id || mon.target || ''
  const mixId = mon.mix_id || ''
  const meterId = mon.id || mon.target || targetId
  const trackRef = useRef(null)
  const movedRef = useRef(false)
  const downYRef = useRef(null)                 // Start-Y eines aktiven Zeigers (null = inaktiv) — Tap/Drag-Guard
  const downXRef = useRef(null)                 // Start-X — für die Richtungs-Erkennung (vertikal=Fader / horizontal=Wisch)
  const lockRef = useRef(null)                  // null | 'drag' (vertikal) | 'swipe' (horizontal) — einmal entschieden, fix
  const sentRef = useRef(0)
  const lhSeqRef = useRef(0)                    // level_http: laufende Nummer je Senden — nur die NEUESTE Antwort zählt
  const lhTargetRef = useRef('')                // level_http: Ziel-Kennung, die beim Greifen angezeigt war
  const [drag, setDrag] = useState(null)        // lokaler Level beim Ziehen (0..100) | null
  const [optMute, setOptMute] = useState(null)  // optimistischer Mute direkt nach Tap | null
  const [optLevel, setOptLevel] = useState(null) // Finger-Position nach dem Loslassen kurz „einfrieren" (0..100) | null
  const [imgErr, setImgErr] = useState(false)   // Symbol-Bild (App-/Wave-Link-Icon) konnte nicht laden → Emoji-Fallback
  const holdT = useRef(null)                    // Timer fürs Einfrieren — danach wieder Live-State
  const [lhResp, setLhResp] = useState(null)    // level_http: letzte bestätigte Antwort {value, label, target, at}

  const st = isLh ? lh : isWa ? (wa || {}) : isApp ? (app || {}) : (state[targetId] || {})
  const baseLevel = isLh ? (Number.isFinite(lh.value) ? lh.value : 0) : Number.isFinite(st.level) ? st.level : (Number(v.value) || 0)
  // Beim Ziehen = Finger-Wert; kurz nach dem Loslassen = gehaltene Position (kein Zurückspringen, während
  // Set + Geräte-Roundtrip + nächster Live-Wert unterwegs sind); sonst der Live-State.
  const level = drag != null ? drag : (optLevel != null ? optLevel : baseLevel)
  // level_http (Codex R6 F19): Füllung und Fußzeile zeigen den WIRKSAMEN, bestätigten Pegel samt Kontext
  // (z. B. „Duck · 15%", auch wenn der Finger die Obergrenze auf 80 zieht) — nie den Fingerwert. Der Knopf
  // folgt beim Ziehen dem Finger (Eingabe), sonst ebenfalls dem wirksamen Wert.
  // Nur gültig, solange sie zum SELBEN Ziel gehört wie der aktuelle Monitor (Codex R7 F19): Anzeige und
  // Bedienziel beschreiben immer denselben Zustand — nach einem Song-/Duck-Wechsel zählt sofort der Monitor.
  const lhFresh = isLh && lhResp && Date.now() - lhResp.at < 1500 && lhResp.target === String(lh.target || '')
  const lhEff = isLh ? (lhFresh && Number.isFinite(lhResp.value) ? lhResp.value : baseLevel) : level
  const lhLabel = isLh ? ((lhFresh && lhResp.label) || lh.label || '') : ''
  const fillLevel = isLh ? lhEff : level
  const knobLevel = isLh ? (drag != null ? drag : lhEff) : level
  const muted = optMute != null ? optMute : !!st.muted
  const mlvl = isLh ? (lhMeterId ? Math.max(0, Math.min(1, (meters[lhMeterId]) || 0)) : 0)
    : (isWa || isApp) ? waMeter(st.peak) : Math.max(0, Math.min(1, (meters[meterId]) || 0))
  // Akzent wie bei flachen Tasten: Theme-Schlüsselwort (resolveColor → var(--x)) ODER feste Hex, sonst
  // Fallback. --acc-dim wird in deck.css via color-mix aus --acc abgeleitet (kein JS-darken mehr).
  const accCss = accentVar(v.color)
  // Zwei getrennte Farben: der RAHMEN/Kachel-Stil (--acc) folgt dem THEME (var(--accent), kaskaden-bewusst:
  // löst innerhalb .t-deck zur Deck-Theme-Farbe auf, sonst global), die FÜLLUNG/Knopf/Symbol (--fill) trägt
  // die Identitätsfarbe des Faders (Button-Farbe: grün=Windows-Audio, blau=Wave-Link). So überschreibt die
  // unterste Ebene (Button-Farbe) NUR den Fader selbst, NICHT den Rahmen (User-Wunsch 2026-06-26).
  // Per-Fader-Overrides (optional, leer = folgt Theme): Hintergrund (opts.bg) + VU-Zonen (opts.vuLow/Mid/High).
  const _fo = opts || {}
  let faderStyle = `--acc:var(--accent);--fill:${accCss}`
  if (_fo.bg) { const c = resolveColor(_fo.bg); faderStyle += `;--fbg-top:${c};--fbg-bot:color-mix(in srgb, ${c} 55%, #06080c)` }
  if (_fo.vuLow) faderStyle += `;--vu-low:${resolveColor(_fo.vuLow)}`
  if (_fo.vuMid) faderStyle += `;--vu-mid:${resolveColor(_fo.vuMid)}`
  if (_fo.vuHigh) faderStyle += `;--vu-high:${resolveColor(_fo.vuHigh)}`
  // Größen pro Fader (Multiplikator auf die cqw-Basis, leer/1 = Default): Name-Schrift · Wert-Schrift · Symbol.
  const _k = (x) => { const n = +x; return (n >= 0.4 && n <= 3) ? n : 0 }
  if (_k(_fo.nameK)) faderStyle += `;--f-name:calc(10cqw * ${_k(_fo.nameK)})`
  if (_k(_fo.valK)) faderStyle += `;--f-val:calc(10cqw * ${_k(_fo.valK)})`
  if (_k(_fo.iconK)) faderStyle += `;--f-icon:calc(17cqw * ${_k(_fo.iconK)})`
  const name = v.label || v.title || id
  // Symbol-Bild: explizit gesetztes v.image, sonst live — App-Fader aus der .exe, Wave-Link-CHANNEL aus dem
  // 1:1-Wave-Link-Icon (Channels tragen ein echtes Bild; Mixes liefern nur einen Namen → bleiben beim Emoji).
  // Bei Ladefehler (kein Icon / WL aus) fällt der Slot sauber aufs Emoji-Symbol zurück (imgErr).
  const isWlChan = mon.type === 'wavelink_level' && ttype === 'channel'
  // Symbol-Quelle (opts.iconSrc): 'wl' = echtes Wave-Link-Icon (Default für Channels) · 'glyph' = einheitliches
  // Auto-Glyph aus unserer Bibliothek (aus dem Namen) · sonst Auto (Channel→WL-Bild, Mix→gemapptes Glyph).
  // Ein selbst gesetztes Symbol (v.icon/v.image) gewinnt immer.
  const iconSrc = _fo.iconSrc || 'auto'
  const wantWlPng = isWlChan && iconSrc !== 'glyph'
  const imgSrc = v.image || (isApp && proc ? '/api/winaudio/app_icon?proc=' + encodeURIComponent(proc)
    : wantWlPng && targetId ? '/api/wavelink/icon?id=' + encodeURIComponent(targetId) : '')
  const showImg = imgSrc && !imgErr
  // Glyph-Symbol, wenn kein Bild: explizit (g:) > Channel-als-Glyph (Quelle=glyph, aus dem Namen) > Mix-Mapping
  // (wlState.glyph, nur solange Default 🎚). Reuse der generischen Auto-Symbol-Engine für „Channel als Glyph".
  let glyphSym = ''
  if (isGlyph(v.icon) && hasGlyph(glyphName(v.icon))) glyphSym = glyphName(v.icon)
  else if (isWlChan && iconSrc === 'glyph') glyphSym = suggestGlyphName({ label: name, monitor: mon })
  else if (!isWa && !isApp && !v.image && st.glyph && (!v.icon || v.icon === '🎚')) glyphSym = st.glyph
  const liveGlyph = glyphSym   // (Name beibehalten — unten genutzt)

  // Peak-Hold („Schlepp-Zeiger"): trackt den Spitzenpegel, hält ihn ~1,2 s, fällt dann weich.
  // Bewegt das Marker-Element direkt per DOM (rAF) → kein Re-Render, butterweich.
  const peakRef = useRef(null)
  const mlvlRef = useRef(0); mlvlRef.current = mlvl
  const mutedRef = useRef(false); mutedRef.current = muted
  useEffect(() => {
    let raf, last = 0
    const pk = { v: 0, t: 0 }, HOLD = 1200, FALL = 0.0011
    const loop = (now) => {
      if (!last) last = now
      const dt = now - last; last = now
      const m = mutedRef.current ? 0 : mlvlRef.current
      if (m >= pk.v) { pk.v = m; pk.t = now }
      else if (now - pk.t > HOLD) { pk.v = Math.max(0, pk.v - FALL * dt) }
      const el = peakRef.current
      if (el) { el.style.bottom = (pk.v * 100) + '%'; el.style.opacity = (!mutedRef.current && pk.v > 0.04) ? '1' : '0' }
      raf = requestAnimationFrame(loop)
    }
    raf = requestAnimationFrame(loop)
    return () => cancelAnimationFrame(raf)
  }, [])
  useEffect(() => () => { if (holdT.current) clearTimeout(holdT.current) }, [])   // Hold-Timer beim Unmount räumen

  const levelAt = (clientY) => {
    const el = trackRef.current
    if (!el) return level
    const r = el.getBoundingClientRect()
    return Math.max(0, Math.min(100, Math.round((1 - (clientY - r.top) / r.height) * 100)))
  }
  // level_http: Ziel lehnt ab (ok:false, z. B. target_changed) oder Anfrage scheitert → lokale Stellung
  // verwerfen, Geste beenden, wieder die gepollte Wahrheit zeigen (sichtbares Zurückspringen, kein Retry).
  const lhFail = () => {
    downYRef.current = null; downXRef.current = null; lockRef.current = null
    if (holdT.current) { clearTimeout(holdT.current); holdT.current = null }
    setDrag(null); setOptLevel(null); setLhResp(null)   // bestätigte Altanzeige verwerfen
  }
  const push = (lvl, force) => {
    const t = Date.now()
    if (!force && t - sentRef.current < 45) return     // ~22 Hz drosseln
    sentRef.current = t
    if (isLh) {
      const seq = ++lhSeqRef.current
      postJSON('/api/streamdeck/level_http/' + encodeURIComponent(id), { value: lvl, target: lhTargetRef.current })
        .then((r) => {                                  // ältere Antworten ignorieren
          if (seq !== lhSeqRef.current || !r) return
          if (r.ok === false) { lhFail(); return }
          setLhResp({ value: Number(r.fader_value), label: String(r.fader_label || ''), target: String(r.fader_target || ''), at: Date.now() })
        })
        .catch(() => { if (seq === lhSeqRef.current) lhFail() })
    }
    else if (isApp) postJSON('/api/winaudio/app_volume', { proc: proc || '', level: lvl }).catch(() => {})
    else if (isWa) postJSON('/api/winaudio/volume', { level: lvl, device_id: dev || '' }).catch(() => {})
    else postJSON('/api/wavelink/level', { target_type: ttype, id: targetId, level: lvl, mix_id: mixId }).catch(() => {})
  }
  // Tap vs. Drag NUR über Refs (kein State-Timing/Closure-Problem): „bewegt" = >4 px gegen die DOWN-
  // Position (NICHT gegen den Füllstand — sonst gilt jeder Tap neben dem Knopf als Drag → kein Mute).
  const onDown = (e) => {
    if (lhLocked) return                            // nicht bedienbar (editable=false / n/v): kein Ziehen, kein Tippen
    e.stopPropagation()
    if (isLh) lhTargetRef.current = String(lh.target || '')   // Ziel beim Greifen festhalten
    movedRef.current = false
    downYRef.current = e.clientY
    downXRef.current = e.clientX
    lockRef.current = null
    if (holdT.current) { clearTimeout(holdT.current); holdT.current = null }   // erneut gegriffen → Hold weg
    setOptLevel(null)
    try { e.currentTarget.setPointerCapture(e.pointerId) } catch (_) {}
  }
  const onMove = (e) => {
    if (downYRef.current == null) return
    e.stopPropagation()
    const dy = e.clientY - downYRef.current, dx = e.clientX - (downXRef.current ?? e.clientX)
    // Richtungs-Lock: die erste klare Bewegung (>8 px) entscheidet — horizontal = Deck-Wisch (Fader NICHT
    // anfassen, das Panel wechselt das Deck), vertikal = echter Fader-Drag. Danach bleibt die Wahl fix.
    if (lockRef.current == null && (Math.abs(dx) > 8 || Math.abs(dy) > 8))
      lockRef.current = Math.abs(dx) > Math.abs(dy) ? 'swipe' : 'drag'
    if (lockRef.current !== 'drag') return        // 'swipe' oder noch unentschieden → Pegel NICHT verändern
    movedRef.current = true
    const l = levelAt(e.clientY)
    setDrag(l)
    push(l, false)
  }
  const onCancel = (e) => {                         // System hat die Geste abgebrochen → nichts auslösen
    if (downYRef.current == null) return
    e.stopPropagation()
    downYRef.current = null; downXRef.current = null; lockRef.current = null
    setDrag(null)
  }
  const onUp = (e) => {
    if (downYRef.current == null) return
    e.stopPropagation()
    const swiped = lockRef.current === 'swipe'
    downYRef.current = null; downXRef.current = null; lockRef.current = null
    if (swiped) { setDrag(null); return }            // war ein horizontaler Deck-Wisch → Fader-Eingabe verwerfen
    if (movedRef.current) {
      const fin = levelAt(e.clientY)
      push(fin, true)                                 // finalen Wert sicher senden
      if (!isLh) {                                    // level_http zeigt die bestätigte Antwort, keinen Fingerwert
        setOptLevel(fin)                              // Position halten, bis der Live-Wert nachgezogen ist
        if (holdT.current) clearTimeout(holdT.current)
        holdT.current = setTimeout(() => { holdT.current = null; setOptLevel(null) }, 700)
      }
    } else if (isLh) {                                // level_http: Tippen = normaler Tastendruck (konfigurierte Aktion)
      if (onPress) onPress(lhTargetRef.current)       // … mit dem angezeigten Ziel als „shown" (bind_shown)
    } else {                                          // Tap ohne Bewegung = Mute (toggle)
      setOptMute(!muted)
      if (isApp) postJSON('/api/winaudio/app_mute', { proc: proc || '' }).catch(() => {})
      else if (isWa) postJSON('/api/winaudio/mute', { device_id: dev || '' }).catch(() => {})
      else onMute()                                   // Wave Link: über den Button-Press (mix/channel_mute)
      setTimeout(() => setOptMute(null), 1500)
    }
    setDrag(null)
  }

  // VU-Stil (opts.vu) + Body-Variante (opts.variant) — beide rein kosmetisch, generisch (jede Quelle). Der
  // VU-Renderer ist mit der Editor-Vorschau geteilt (FaderVU); der Peak-Hold-Marker wird live per rAF bewegt.
  const fbVariant = _fo.variant || ''
  return (
    <div class={'t-fader s-' + (skin || 'brackets') + (fbVariant ? ' v-' + fbVariant : '') + (muted ? ' muted' : '') + ((isApp && st.available === false) || lhLocked ? ' off' : '') + (_fo.nameLines === 2 ? ' ml-name' : '')} style={faderStyle}
         onPointerDown={onDown} onPointerMove={onMove} onPointerUp={onUp} onPointerCancel={onCancel}>
      <div class="t-fader-name" title={name}>
        {iconOnly
          ? (showImg ? <img class="t-fader-name-img" src={imgSrc} alt={name} onError={() => setImgErr(true)} />
             : liveGlyph
               ? <span class="t-fader-name-emo t-fader-glyph"><Glyph name={liveGlyph} /></span>
               : isGlyph(v.icon) && hasGlyph(glyphName(v.icon))
                 ? <span class="t-fader-name-emo t-fader-glyph"><Glyph name={glyphName(v.icon)} /></span>
                 : <span class="t-fader-name-emo">{(isGlyph(v.icon) ? glyphName(v.icon) : v.icon) || name}</span>)
          : name}
      </div>
      <div class="t-fader-body">
        <div class="t-fader-track" ref={trackRef}>
          <div class="t-fader-fill" style={`height:${fillLevel}%`} />
          <div class="t-fader-knob" style={`bottom:${knobLevel}%`} />
        </div>
        {(!isLh || lhMeterId) && <FaderVU vu={_fo.vu} mlvl={mlvl} peakEl={<div class="t-vu-peak" ref={peakRef} />} />}
      </div>
      <div class="t-fader-foot">{isLh ? (lh.available === false || lh.value == null ? '— n/v'
          : lhLabel || (Math.round(lhEff) + '%'))
        : isApp && st.available === false ? '— App aus' : isWa && st.available === false ? '— n/v' : muted ? '🔇 stumm' : level + '%'}</div>
      {!iconOnly && (showImg
        ? <div class="t-fader-icon t-fader-img" title={name}><img src={imgSrc} alt="" onError={() => setImgErr(true)} /></div>
        : liveGlyph
          ? <div class="t-fader-icon t-fader-glyph" title={name}><Glyph name={liveGlyph} /></div>
          : isGlyph(v.icon) && hasGlyph(glyphName(v.icon))
            ? <div class="t-fader-icon t-fader-glyph" title={name}><Glyph name={glyphName(v.icon)} /></div>
            : v.icon ? <div class="t-fader-icon" title={name}>{v.icon}</div> : null)}
    </div>
  )
}

// Interaktives Audio-Mixer-Deck (deck.auto==='audio_mixer'): rendert LIVE den Windows-Master + je
// laufendem Programm einen Fader (minus Ausblend-Liste). Daten kommen vom Eltern-Panel via SSE-Push
// (streamdeck:audio mit all_apps) — KEIN eigenes Polling mehr. Reine Render-Schicht, dieselbe <Fader>-
// Kachel. Master IMMER zuerst. Nicht manuell editierbar (kein statisches Item-Modell).
function AudioMixer({ hidden, sessions, waSnap, appSnap, gridStyle, w, h, iconOnly, skin }) {
  const hideSet = new Set((hidden || []).map((x) => String(x).toLowerCase()))
  const apps = (sessions || []).filter((s) => s.proc && !hideSet.has(String(s.proc).toLowerCase()))
  const noop = () => {}
  const fw = Math.max(1, Math.min(4, w || 1)), fh = Math.max(1, Math.min(4, h || 2))   // Fader-Spannweite (Felder), in der Kategorie einstellbar
  // ⚠ .t-key ist per Default quadratisch (aspect-ratio 1/1) — erst die Klasse .spanned löst das auf und
  // lässt die Kachel die gespannte Grid-Fläche füllen (sonst bleibt der Fader 1×1, nur mit Lücke darunter).
  const tileCls = 't-key t-fader-key cqsize' + ((fw > 1 || fh > 1) ? ' spanned' : '')
  const tileStyle = `background:var(--bg);grid-column:span ${fw};grid-row:span ${fh}`
  return (
    <div class="t-deck-grid" style={gridStyle + ';grid-auto-rows:var(--sd-size)'}>
      <div class={tileCls} style={tileStyle}>
        <Fader id="__master__" v={{ label: 'Windows', color: 'ok', icon: '🔊' }} mon={{ type: 'winaudio_volume' }}
               meters={{}} state={{}} wa={waSnap[''] || {}} dev="" onMute={noop} iconOnly={iconOnly} skin={skin} />
      </div>
      {apps.map((a) => (
        <div key={a.proc} class={tileCls} style={tileStyle}>
          <Fader id={'app_' + a.proc} v={{ label: a.name || a.proc, color: 'accent2' }} mon={{ type: 'app_volume' }}
                 meters={{}} state={{}} app={appSnap[a.proc] || {}} proc={a.proc} onMute={noop} iconOnly={iconOnly} skin={skin} />
        </div>
      ))}
      {!apps.length && <div class="t-empty" style="grid-column:1/-1;margin:14px auto;font-size:13px">Warte auf Programme mit Ton … (der Master links regelt die Windows-Gesamtlautstärke)</div>}
    </div>
  )
}

// Radial-Menü: fächert die (sichtbaren) Buttons eines Ziel-Decks im Kreis um den Anker (den
// getippten Ordner-Button) auf. Reines Overlay — schließt bei Tap auf den Hintergrund oder nach
// einer ausgeführten Aktion. Ein Ordner-Button IM Radial öffnet wieder ein Radial (eine Ebene).
function RadialMenu({ deck, vis, actionById, optsById, defSkin, anchor, onTap, onClose, scale = 1, holding = '', setHolding = null }) {
  const [shown, setShown] = useState(false)
  useEffect(() => { const t = setTimeout(() => setShown(true), 10); return () => clearTimeout(t) }, [])
  const items = (deck && deck.items || []).filter((it) => !it.hidden)
  const N = items.length
  // Tasten-Größe = button_size des Ordner-Decks (derselbe Layout-Schieber wie im Raster; bei Ordnern
  // sonst ungenutzt) → die Radial-Größe ist ganz normal im UI einstellbar. Default 88 = wie bisher.
  const size = Math.max(48, Math.min(240, ((deck && deck.layout && deck.layout.button_size) || 88) * scale))
  const margin = 14, keyHalf = Math.round(size / 2) + 2
  const vw = (typeof window !== 'undefined' ? window.innerWidth : 1024)
  const vh = (typeof window !== 'undefined' ? window.innerHeight : 768)
  // Radius wächst mit Knopf-Zahl UND -Größe → genug Bogen-Abstand, dass sich nichts überlappt.
  const minR = (size * N) / (2 * Math.PI) * 1.08
  let R = Math.max(60 + N * 16, minR)
  // Randerkennung 1/2: Radius so weit verkleinern, dass der ganze Kreis in den Viewport passt.
  const maxR = Math.max(64, Math.min((vw - 2 * margin) / 2 - keyHalf, (vh - 2 * margin) / 2 - keyHalf))
  R = Math.min(R, maxR)
  // Randerkennung 2/2: Mittelpunkt so klemmen, dass kein Knopf über den Rand ragt (am Anker, sonst rein).
  const ext = R + keyHalf
  const cx = Math.min(Math.max(anchor.x, margin + ext), vw - margin - ext)
  const cy = Math.min(Math.max(anchor.y, margin + ext), vh - margin - ext)
  return (
    <div class="t-radial-backdrop" onClick={onClose}>
      <div class={'t-radial' + (shown ? ' in' : '')} style={`left:${cx}px;top:${cy}px;--rk:${size}px`}
           onClick={(e) => e.stopPropagation()}>
        <span class="t-radial-hub" title="schließen" onClick={(e) => { e.stopPropagation(); onClose() }}>{(deck && deck.icon) || '📁'}</span>
        {N === 0 && <div class="t-radial-empty">leer</div>}
        {items.map((it, i) => {
          const ang = (-90 + i * (360 / N)) * Math.PI / 180
          const rx = Math.round(Math.cos(ang) * R), ry = Math.round(Math.sin(ang) * R)
          const id = it.button
          const v = vis[id] || {}
          const o = (optsById && optsById[id]) || {}
          const folder = !!openerTarget(actionById[id])
          // Wie im Hauptdeck/Editor: Tasten OHNE Bild sind flache Kacheln mit Akzent-Glow + Kachel-Stil (s-<skin>)
          // statt eines flachen Vollfarb-Hintergrunds. So sehen Radial-Buttons identisch zur Vorschau aus.
          const skin = o.skin || defSkin || 'brackets'
          const isFlat = !v.image
          return (
            <button key={id}
                    class={'t-key t-radial-key' + (v.image ? ' has-img' : '') + (folder ? ' is-folder' : '')
                           + (isFlat ? ' t-flat s-' + skin : '') + (v.blink ? ' blink' : '') + holdClass(v) + (holding === id ? ' holding' : '')}
                    style={`--rx:${rx}px;--ry:${ry}px;--i:${i};` + holdStyle(v)
                           + (isFlat ? `--acc:${accentVar(v.color)}` : `background:${resolveColor(v.color) || '#222'}`)}
                    {...holdHandlers(id, v, onTap, { stop: true, setHolding })}>
              <KeyImg image={v.image} icon={v.icon} />
              {v.title ? <span class="t-key-title">{v.title}</span> : null}
              <span class="t-key-label">{v.label || id}</span>
              {folder && <span class="t-folder-badge">⋯</span>}
              {v.has_long && <LongBadge />}
            </button>
          )
        })}
      </div>
    </div>
  )
}

// Wave-Link-Mix-Icon-NAME → Glyph aus UNSERER Bibliothek (themen-/akzent-gefärbt via currentColor → einheitlich
// statt Emoji-Mix). Wave Link liefert für Mixes nur einen Icon-Namen (kein Bild) — Channels haben ein echtes PNG.
// Unbekannte Namen: direkter Treffer in unserer Bibliothek, sonst generischer Mixer-Glyph „sliders".
const WL_GLYPH = {
  headphones: 'headphones', headset: 'headphones', stream: 'broadcast', broadcast: 'broadcast', live: 'broadcast',
  game: 'gamepad', gaming: 'gamepad', gamepad: 'gamepad', podcast: 'podcast', lens: 'search', monitor: 'search',
  mic: 'mic', microphone: 'mic', voice: 'mic', music: 'music', song: 'music', chat: 'chat', discord: 'message-circle',
  browser: 'globe', web: 'globe', internet: 'globe', system: 'cpu', pc: 'cpu', computer: 'cpu', desktop: 'monitor',
  display: 'monitor', camera: 'camera', cam: 'camera', video: 'video', speaker: 'speaker', sound: 'speaker',
  radio: 'radio', cast: 'cast', alert: 'bell', notification: 'bell', bell: 'bell', star: 'star', heart: 'heart',
  gift: 'gift', crown: 'crown', rocket: 'rocket', coffee: 'coffee', bluetooth: 'bluetooth', wifi: 'wifi',
  film: 'film', movie: 'film', sparkles: 'sparkles', twitch: 'twitch', youtube: 'youtube', record: 'record',
}
function wlGlyphFor(name) {
  if (!name) return ''
  const k = String(name).toLowerCase().trim()
  if (WL_GLYPH[k]) return WL_GLYPH[k]
  if (hasGlyph(k)) return k          // WL-Name deckt sich direkt mit einem unserer Glyphs
  return 'sliders'                   // generischer Mixer-Glyph als sauberer Fallback (statt Emoji)
}

// Wave-Link-Snapshot ({mixes,channels}) → {id:{level(0..100),muted,glyph?}} fürs Fader-Lesen. Geteilt von
// früherem Poll und jetzt dem SSE-Push. Pegel/Mute pro Mix UND Channel; ``glyph`` nur für Mixes (aus image.name →
// unsere Bibliothek). Channels tragen ein echtes Bild → kein Glyph (der Fader holt das PNG live).
function buildWlState(snap) {
  const m = {}
  for (const x of ((snap || {}).mixes || [])) m[x.id] = { level: Math.round((x.level || 0) * 100), muted: !!x.isMuted, glyph: wlGlyphFor((x.image || {}).name) }
  for (const c of ((snap || {}).channels || [])) m[c.id] = { level: Math.round((c.level || 0) * 100), muted: !!c.isMuted }
  return m
}

// Kachel-Memoization: ein streamdeck:buttons-Push ersetzt die GANZE resolved-Map → ohne das re-rendert
// das komplette Deck bei JEDER Wertänderung (FPS/HWiNFO/Szene/Uhr), was auf schwachen Tablets die Ordner-
// Animation + Touch-Eingabe ruckeln lässt (Last-Befund 2026-06-27). DeckTile merkt sich das gerenderte
// Vnode pro Signatur (useMemo[sig]): ist die sig gleich, gibt es das IDENTISCHE Vnode zurück → Preact
// überspringt den Teilbaum (kein Re-Render). ⚠ sig MUSS alles kodieren, was die Kachel zeichnet (sonst
// stale). Fader/Graph rendern bewusst OHNE Memo weiter (Audio-VU bzw. Verlaufs-Sparkline brauchen jeden
// Push). Die Handler sind ref-stabil (s. onTap) → eine übersprungene Kachel hält keine veraltete Closure.
function DeckTile({ sig, render }) {
  return useMemo(render, [sig])
}

// Suchfeld einer Mediathek (Richard 29.10.2026): eine Pool-Taste mit ``render: "search"``. Tippen = Druck
// auf diese Taste mit dem Text als Anzeigewert (``shown``) — derselbe Pfad wie jede andere Taste, kein
// eigener Endpunkt im Panel. Eingaben werden gebuendelt (250 ms), ein laufender Druck sammelt den naechsten
// Text statt ihn zu verwerfen. Der Wert aus dem Deck-Push (Suchstand des Hosts) fuellt das Feld, solange
// niemand tippt — Tablet und Elgato desselben Hosts sehen so denselben Suchtext.
function SearchTile({ id, v, extraClass, place, onSearch }) {
  const [text, setText] = useState(String(v.value ?? ''))
  const focused = useRef(false)
  const timer = useRef(0)
  useEffect(() => { if (!focused.current) setText(String(v.value ?? '')) }, [v.value])
  const fire = (val, now = false) => {
    clearTimeout(timer.current)
    if (now) onSearch(id, val)
    else timer.current = setTimeout(() => onSearch(id, val), 250)
  }
  const stop = (e) => e.stopPropagation()
  return (
    <div key={id} data-button-id={id} class={'t-key t-search' + extraClass} style={place}
         onPointerDown={stop} onTouchStart={stop} onClick={stop}>
      <input type="search" class="t-search-input" value={text} placeholder="Suchen …"
             enterkeyhint="search" autocapitalize="off" autocorrect="off" spellcheck={false} aria-label={v.label || 'Suche'}
             onFocus={() => { focused.current = true }} onBlur={() => { focused.current = false }}
             onInput={(e) => { setText(e.currentTarget.value); fire(e.currentTarget.value) }}
             onKeyDown={(e) => { if (e.key === 'Enter') { e.preventDefault(); fire(e.currentTarget.value, true); e.currentTarget.blur() } }} />
    </div>
  )
}

export function TouchDeck() {
  const [decks, setDecks] = useState([])        // volle Templates [{id,label,icon,layout,categories,items}]
  const [defaultDeck, setDefaultDeck] = useState('main')
  const [deck, setDeck] = useState('')          // Tab-gewähltes Deck (Top-Level)
  const [vis, setVis] = useState({})            // button-id → {label,title,icon,image,color} (live)
  const [pressed, setPressed] = useState('')
  const [holding, setHolding] = useState('')          // Taste, die gerade für einen langen Druck gehalten wird
  const [pressError, setPressError] = useState('')
  // Suchfeld (render: "search"): Text als Anzeigewert an die Taste schicken; waehrend ein Druck laeuft,
  // wird nur der juengste Text gemerkt und danach geschickt (nie verworfen, nie gestapelt).
  const searchRef = useRef({})
  const onSearch = useCallback(async (id, text) => {
    const s = searchRef.current[id] || (searchRef.current[id] = { busy: false, next: null })
    if (s.busy) { s.next = text; return }
    s.busy = true
    let t = text
    try {
      for (;;) {
        const r = await postJSON('/api/streamdeck/press/' + encodeURIComponent(id), { src: 'panel', shown: String(t) })
        if (r && r.success === false) setPressError(r.message || 'Suche nicht angenommen.')
        if (s.next === null) break
        t = s.next; s.next = null
      }
    } catch {
      setPressError('Suche: keine Bestaetigung erhalten.')
    } finally { s.busy = false }
  }, [])
  const navigationRef = useRef(0)
  const pendingRef = useRef(new Set())
  const [longById, setLongById] = useState({})       // button-id → long_action (langer Druck; Ordner navigiert im Client)
  const [actionById, setActionById] = useState({})   // button-id → action (für „ist Ordner?")
  const [renderById, setRenderById] = useState({})   // button-id → Darstellung ('value' | 'graph')
  const [monById, setMonById] = useState({})         // button-id → monitor (für High-Rate-Graphen fps/frametime)
  const [meterById, setMeterById] = useState({})     // button-id → meter (optionales VU einer level_http-Fader-Kachel)
  const [optsById, setOptsById] = useState({})       // button-id → opts (Schrift/Farbe/Uhr-Modus für Text/Uhr-Buttons)
  const histRef = useRef({})                         // button-id → Zahlenreihe (Verlauf für Graph-Kacheln)
  const tsRef = useRef({})                            // button-id → Zeitstempel je Verlaufswert (für das zeitbasierte Graph-Fenster)
  const [wlMeters, setWlMeters] = useState({})       // Wave-Link VU-Pegel {id:0..1} (geteilter schneller Poll)
  const [wlState, setWlState] = useState({})         // Wave-Link {id:{level,muted}} (geteilter langsamer Poll)
  const [waSnap, setWaSnap] = useState({})           // Windows-Master {available,level,muted,peak} (geteilter Poll)
  const [appSnap, setAppSnap] = useState({})         // App-Mixer pro Programm {proc:{available,level,muted,peak}} (SSE-Push)
  const [mixSessions, setMixSessions] = useState([]) // App-Session-Liste fürs Mixer-Deck (aus dem SSE-Push, all_apps)
  const tokenRef = useRef('')                         // eindeutiges Panel-Token für die Audio-Subscription (pro Mount)
  if (!tokenRef.current) tokenRef.current = 'p' + Math.random().toString(36).slice(2) + Date.now().toString(36)
  const [navStack, setNavStack] = useState([])       // opening actions: target + mode + return policy per navigation level
  const [overlay, setOverlay] = useState(null)       // {deck, anchor:{x,y}} — Radial-Menü
  // Vollbild-Deck: nur das aktive Deck, Chrome weg. Beim Laden den LETZTEN Zustand wiederherstellen
  // (App-Neustart / Reconnect-Reload landen sonst auf der Nicht-Vollbild-Ansicht). Das aktive Deck merkt
  // sich `sd.deck` bereits → zusammen wird die Ansicht 1:1 wiederhergestellt.
  const [fullscreen, setFullscreen] = useState(() => {
    try { return localStorage.getItem('sd.fullscreen') === '1' } catch { return false }
  })
  const [deckFlash, setDeckFlash] = useState('')     // kurz eingeblendeter Deck-Name beim Vollbild-Wisch
  const [slideDir, setSlideDir] = useState(0)        // Slide-Animation beim Side-Scroll: +1 nächstes / -1 voriges / 0 keine
  const [sysMenu, setSysMenu] = useState(false)      // System-Knopf (unten links): Menü mit „Neu laden" + Vollbild auf/zu
  const swipeRef = useRef(null)                       // Touch-Start für den horizontalen Deck-Wisch
  const flashT = useRef(null)
  const swipeAtRef = useRef(0)                         // ts der letzten klar horizontalen Wisch-Geste — sperrt Button-Taps kurz danach
  const pageVisible = usePageVisible()                // Tab/Display aus → die schweren Live-Polls pausieren (Phase 3)
  const [perf, setPerf] = useState(() => perfMode())  // per-Gerät-Leistungsstufe (full/balanced/eco), localStorage
  const [scale, setScale] = useState(() => deckScale())  // per-Gerät-Deck-Größe (Faktor 0.5–2.5, localStorage 'rd.scale')
  const [haptic, setHaptic] = useState(() => hapticOn())  // per-Gerät-Haptik (Vibrieren beim Tap), localStorage 'rd.haptic'
  const [hapMs, setHapMs] = useState(() => hapticMs())    // per-Gerät-Haptik-Stärke (Pulslänge ms), localStorage 'rd.hapticms'
  const liveGap = PERF_GAPS[perf] || 0                 // ms Mindestabstand zwischen Live-Updates (0 = kein Throttle)
  // FastGraph-Intervall: ultra→33 (~30 Hz, PresentMon-Quelle gibt es her), full→55 (~18 Hz), balanced→90, eco→150.
  const fastMs = perf === 'ultra' ? 33 : (liveGap ? Math.max(55, liveGap) : 55)
  const visThrottleRef = useRef({ last: 0, timer: null, pending: null })  // Trailing-Throttle für setVis
  const [globalLook, setGlobalLook] = useState({})    // globaler Deck-Look (registry.look) — per Deck überschreibbar

  const loadReg = () => getJSON('/api/streamdeck/registry').then((d) => {
    setGlobalLook(d.look || {})   // globaler Deck-Look in State → der Deck-Effekt merged ihn mit dem per-Deck-Override
    const dks = d.decks || []
    setDecks(dks)
    const def = d.default_deck || 'main'
    setDefaultDeck(def)
    setDeck((cur) => (cur && dks.some((x) => x.id === cur)) ? cur : pickInitialDeck(dks, def))
    const am = {}, rm = {}, mm = {}, om = {}, lm = {}, vm = {}
    for (const b of d.buttons || []) { am[b.id] = b.action || {}; rm[b.id] = b.render || 'value'; mm[b.id] = b.monitor || {}; om[b.id] = b.opts || {}; if (b.long_action) lm[b.id] = b.long_action; if (b.meter) vm[b.id] = b.meter }
    setActionById(am); setRenderById(rm); setMonById(mm); setOptsById(om); setLongById(lm); setMeterById(vm)
    setNavStack((s) => s.filter((entry) => dks.some((x) => x.id === entry.deck)))
    preloadDeckImages(d.buttons || [])
  }).catch(() => {})

  useEffect(() => { startClientMetrics({ getPerf: perfMode }) }, [])   // Diagnose: 1 Meldung/Minute je Seite (clientMetrics.js)
  useEffect(() => {
    loadReg()
    getJSON('/api/streamdeck/resolved').then((d) => { _accumHist(histRef.current, tsRef.current, d.buttons || {}, Date.now()); setVis(d.buttons || {}) }).catch(() => {})
  }, [])
  useEffect(() => () => { const t = visThrottleRef.current; if (t.timer) { clearTimeout(t.timer); t.timer = null } }, [])
  // Live-Werte gedrosselt anwenden (per-Gerät): Verlauf IMMER akkumulieren (billig, kein Render), aber setVis
  // höchstens alle ``liveGap`` ms (full=0 → sofort). Trailing-Edge → der letzte Stand landet garantiert. Presses
  // bleiben sofort (lokaler ``pressed``-State, läuft NICHT über vis) → die Drossel kostet keine Tap-Reaktion.
  const pushVis = (buttons) => {
    _accumHist(histRef.current, tsRef.current, buttons, Date.now())
    if (!liveGap) { setVis(buttons); return }
    const t = visThrottleRef.current
    t.pending = buttons
    const now = Date.now()
    const due = t.last + liveGap
    if (now >= due) { t.last = now; t.pending = null; setVis(buttons) }
    else if (!t.timer) {
      t.timer = setTimeout(() => {
        t.timer = null; t.last = Date.now()
        const b = t.pending; t.pending = null
        if (b) setVis(b)
      }, due - now)
    }
  }
  useEventStream(['streamdeck:buttons', 'streamdeck:layout', 'streamdeck:audio'], {
    'streamdeck:buttons': (d) => { if (d.buttons) pushVis(d.buttons) },
    // Deck-Template- ODER Button-Änderung aus dem Editor → Registry neu lesen (hält actionById frisch).
    'streamdeck:layout': () => loadReg(),
    // Variante 2: Live-Audio (VU/Pegel) kommt jetzt GEPUSHT über DENSELBEN stabilen Stream — kein 90-ms-
    // HTTP-Poll mehr. Speist die Fader (waSnap/appSnap/wlMeters/wlState) UND das Mixer-Deck (sessions).
    'streamdeck:audio': (d) => {
      const wa = d.winaudio || {}
      const wm = { '': wa.master || {} }
      for (const id in (wa.devices || {})) wm[id] = wa.devices[id]
      setWaSnap(wm)
      setAppSnap(wa.apps || {})
      if (d.sessions) setMixSessions(d.sessions)
      if (d.wavelink) { setWlMeters((d.wavelink.meters || {}).meters || {}); setWlState(buildWlState(d.wavelink.state || {})) }
    },
  })

  // Phase 1 (Effizienz): NUR die Fader des SICHTBAREN Decks brauchen Live-Daten — der aktive Tab bzw.
  // der oberste Ordner im navStack, plus (falls offen) das Radial-Overlay-Deck. Ein Fader auf einem nicht
  // angezeigten Deck pollte sonst dauerhaft mit → skaliert nicht (viele Decks × Fader). Sichtbare ids:
  const _tabSel = (deck && decks.some((d) => d.id === deck)) ? deck : defaultDeck
  const _shownId = navStack.length ? navStack[navStack.length - 1].deck : _tabSel
  const _visIds = new Set()
  for (const _d of [decks.find((d) => d.id === _shownId), overlay && decks.find((d) => d.id === overlay.deck)])
    for (const it of (_d && _d.items) || []) if (it && !it.hidden) _visIds.add(it.button)
  // Fader brauchen Live-Daten — EIN geteilter Poll JE QUELLE (nicht pro Kachel), nur für Fader-Kacheln,
  // die auf dem sichtbaren Deck liegen. Wave Link: VU schnell + Level/Mute langsam. Windows-Master: ein
  // Poll (Peak ändert schnell, Level/Mute kommen gratis mit). Quelle = der Monitor-Typ des Fader-Buttons.
  const faderMons = Object.entries(monById).filter(([fid]) => renderById[fid] === 'fader' && _visIds.has(fid))
  // level_http braucht Wave Link nur für sein optionales VU (meter.type=wavelink); der Regler kommt vom Monitor.
  const hasWlFader = faderMons.some(([fid, m]) => { const ty = (m || {}).type; return ty !== 'winaudio_volume' && ty !== 'app_volume' && (ty !== 'level_http' || ((meterById[fid] || {}).type === 'wavelink' && !!(meterById[fid] || {}).id)) })
  // Windows-Volume-Fader zeigen je auf ein Gerät ('' = Standard) — das Gerät steht an der AKTION (device_id).
  const waDevices = [...new Set(faderMons.filter(([fid, m]) => (m || {}).type === 'winaudio_volume')
    .map(([fid]) => (actionById[fid] || {}).device_id || ''))]
  // App-Fader: pro Programm (app_proc, an der Aktion).
  const appProcs = [...new Set(faderMons.filter(([fid, m]) => (m || {}).type === 'app_volume')
    .map(([fid]) => (actionById[fid] || {}).app_proc || '').filter(Boolean))]
  // Mixer-Deck? Dann will das Panel ALLE tönenden Programme (Server zählt die Sessions, all_apps).
  const _activeMixer = (decks.find((d) => d.id === _shownId) || {}).auto === 'audio_mixer'
  // Variante 2: statt zu POLLEN meldet das Panel dem Server seine sichtbaren Audio-Targets (scoped) und
  // hält sie per Keepalive frisch → der Server PUSHT nur deren Live-Snapshot über streamdeck:audio (auf der
  // schon offenen, stabilen SSE-Verbindung — kein Konkurrieren um HTTP/1.1-Slots, kein 90-ms-Poll). Nichts
  // sichtbar / Display aus → leere Meldung = abmelden (Server idlet, kein Helfer/COM).
  const subKey = JSON.stringify([waDevices, appProcs, hasWlFader, _activeMixer, pageVisible])
  useEffect(() => {
    const token = tokenRef.current
    const send = (body) => postJSON('/api/streamdeck/audio_sub', body).catch(() => {})
    if (!(pageVisible && (waDevices.length || appProcs.length || hasWlFader || _activeMixer))) {
      send({ token }); return   // abmelden
    }
    const body = { token, devices: waDevices.filter(Boolean), procs: appProcs, wavelink: hasWlFader, all_apps: _activeMixer }
    send(body)                                        // sofort abonnieren …
    const iv = setInterval(() => send(body), 5000)    // … + Keepalive (Server-TTL 12 s)
    return () => clearInterval(iv)
  }, [subKey])
  useEffect(() => () => { postJSON('/api/streamdeck/audio_sub', { token: tokenRef.current }).catch(() => {}) }, [])   // Unmount → abmelden

  // Vollbild: body-Klasse umschalten (die Host-Hülle blendet darüber ihre EIGENE Nav aus), Escape
  // beendet (Desktop). Aufräumen beim Unmount, damit die Klasse nie hängenbleibt.
  useEffect(() => {
    try { document.body.classList.toggle('dc-deck-fs', fullscreen) } catch {}
    try { localStorage.setItem('sd.fullscreen', fullscreen ? '1' : '0') } catch {}
  }, [fullscreen])
  useEffect(() => () => { try { document.body.classList.remove('dc-deck-fs') } catch {} }, [])

  // Globaler + per-Deck-LOOK (Kachel-Stil/Druck/Ordner-Rahmen/Rahmen) auf body/:root anwenden — das sind KEINE
  // Theme-Farben (die liegen scoped im .t-deck-Wrapper via deckStyle), sondern body-Data-Attribute + Look-Vars
  // (--press/--folder/--fam-*), die nicht mit dem globalen Hüllen-Theme kollidieren. Folgt dem Tab (Top-Deck),
  // NICHT dem Ordner-Drilldown (ein Ordner gehört zur Identität seines Decks).
  useEffect(() => {
    const topId = (deck && decks.some((d) => d.id === deck)) ? deck : defaultDeck
    const dk = decks.find((d) => d.id === topId) || {}
    try { applyDeckLook({ ...globalLook, ...((dk.theme && dk.theme.look) || {}) }) } catch {}
  }, [deck, defaultDeck, decks, globalLook])
  useEffect(() => {
    if (!fullscreen) return
    const onKey = (e) => { if (e.key === 'Escape') setFullscreen(false) }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [fullscreen])

  const switchDeck = (id) => {
    navigationRef.current++; setPressError('')
    setDeck(id); setNavStack([]); setOverlay(null)
    try { localStorage.setItem('sd.deck', id) } catch {}
  }
  // Vollbild-Side-Scroll: zum nächsten/vorigen Top-Level-Deck (dir=+1/-1), umlaufend. Blendet kurz den
  // Deck-Namen ein (im Vollbild gibt's keine Tableiste → man sieht sonst nicht, auf welchem Deck man landet).
  const cycleDeck = (dir) => {
    const list = visibleDecks
    if (list.length < 2) return
    const i = Math.max(0, list.findIndex((d) => d.id === tabSel))
    const nd = list[(i + dir + list.length) % list.length]
    setSlideDir(dir)   // löst die Slide-Animation aus (nur beim Side-Scroll, nicht bei Tab/Ordner)
    switchDeck(nd.id)
    setDeckFlash(nd.label || nd.id)
    clearTimeout(flashT.current)
    flashT.current = setTimeout(() => setDeckFlash(''), 1100)
  }
  const goBack = () => { navigationRef.current++; setPressError(''); buzz(); setSlideDir(0); setNavStack((s) => s.slice(0, -1)) }
  const closeOverlay = () => { navigationRef.current++; buzz(); setOverlay(null) }

  // Cache-umgehender Hard-Reload (frische index.html → frisches Bundle; Tablet muss die App nicht mehr
  // schließen/öffnen). Cache-Bust per Query-Param + replace (keine History-Einträge).
  const hardReload = () => {
    try { const u = new URL(location.href); u.searchParams.set('_r', String(Date.now())); location.replace(u.toString()) }
    catch (_) { location.reload() }
  }
  // Horizontaler Wisch = Deck wechseln (nur Vollbild, Top-Level). Die früheren VERTIKALEN Pull-Gesten
  // (Refresh / Vollbild-raus) sind RAUS — sie kollidierten mit dem vertikalen Fader-Ziehen. Das macht jetzt
  // der immer sichtbare System-Knopf unten links (↻ Neu laden / ⛶ Vollbild).
  const onTouchStart = (e) => {
    const t = e.touches && e.touches[0]
    swipeRef.current = t ? { x: t.clientX, y: t.clientY } : null
  }
  const onTouchMove = (e) => {
    const s = swipeRef.current; if (!s) return
    const t = e.touches && e.touches[0]; if (!t) return
    const dy = t.clientY - s.y, dx = t.clientX - s.x
    // Klar horizontale Geste → als Wisch markieren: ein Button-Tap, der gleich danach feuert, wird verworfen
    // (die Fader regeln das selbst über ihren Richtungs-Lock). Schwelle bei 64 px = klar UNTER dem 80-px-
    // Deck-Wechsel (Guard armt rechtzeitig), aber weit ÜBER Tap-Jitter — sonst tötet ein hyper-sensibler
    // Digitizer (165-Hz-Legion) normale Marker-Taps client-seitig (blauer Rahmen blitzt, kein /press).
    if (Math.abs(dx) > 64 && Math.abs(dx) > Math.abs(dy) * 1.2) swipeAtRef.current = Date.now()
    // Horizontaler Wisch (klar seitlich) im Vollbild auf Top-Level → Deck wechseln (eine Geste = ein Wechsel).
    if (fullscreen && !navStack.length && Math.abs(dx) > 80 && Math.abs(dx) > Math.abs(dy) * 1.5) {
      cycleDeck(dx < 0 ? 1 : -1); swipeRef.current = null
    }
  }
  const onTouchEnd = () => { swipeRef.current = null }
  // ⛶ Vollbild-Knopf (rechts in der Deck-Leiste). Im Vollbild selbst ausgeblendet → Rückkehr per Wisch.
  const FsBtn = () => (
    <button class="t-fs-btn" title="Vollbild" aria-label="Vollbild"
            onClick={(e) => { e.stopPropagation(); setFullscreen(true) }}>
      <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor"
           stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
        <path d="M8 3H5a2 2 0 0 0-2 2v3" /><path d="M16 3h3a2 2 0 0 1 2 2v3" />
        <path d="M8 21H5a2 2 0 0 1-2-2v-3" /><path d="M16 21h3a2 2 0 0 0 2-2v-3" />
      </svg>
    </button>
  )

  // EINHEITLICHER Tap-Handler (Haupt-Raster UND Radial): Ordner → navigieren; sonst → Press.
  // Ref-stabil (useCallback []): liest den aktuellen State über _liveRef → eine memoizte (übersprungene)
  // Kachel tappt NIE mit veralteter Closure (sonst falsches actionById/overlay/navStack nach einem Push).
  const _liveRef = useRef({})
  _liveRef.current = { actionById, longById, overlay, navStack, vis, decks }
  const onTap = useCallback(async (id, evt, variant = 'short', shownOverride) => {
    const { actionById, longById, overlay, navStack, vis, decks } = _liveRef.current
    if (Date.now() - swipeAtRef.current < 350) {        // gerade gewischt → diesen Tap verwerfen (kein Fehl-Press)
      reportGesture({ bid: id, event: 'ignored', reason: 'swipe', variant })
      return
    }
    buzz()                                               // bestätigter Tap → kurzer Haptik-Puls (falls aktiviert)
    const isLong = variant === 'long'
    const a = (isLong ? longById[id] : actionById[id]) || {}
    if (openerTarget(a)) {
      navigationRef.current++; setPressError('')
      const op = openerEntry(a)
      if ((op.mode || 'replace') === 'radial') {
        const el = evt && evt.currentTarget
        const r = el ? el.getBoundingClientRect() : { left: innerWidth / 2, top: innerHeight / 2, width: 0, height: 0 }
        setOverlay({ deck: a.deck, opener: op, anchor: { x: r.left + r.width / 2, y: r.top + r.height / 2 } })
      } else {
        setSlideDir(0); setOverlay(null); setNavStack((s) => [...s, op])
      }
      return
    }
    if (pendingRef.current.has(id)) {                    // voriger Druck dieser Taste noch unterwegs → verworfen, aber gemeldet UND sichtbar
      // Stream 28.09.2026: Push to Duck 4× gedrückt, 1 Druck kam an. Die Taste war während des
      // laufenden Drucks (3–5 s) `disabled` — der Browser schluckte weitere Taps ohne Meldung.
      // Jetzt erreicht der Tap diesen Zweig: Server-Log (client_event ignored/pending) + Hinweis.
      reportGesture({ bid: id, event: 'ignored', reason: 'pending', variant })
      setPressError('Voriger Druck dieser Taste läuft noch – nicht ausgeführt. Nach der Rückmeldung erneut drücken.')
      return
    }
    pendingRef.current.add(id)
    const navigation = navigationRef.current
    setPressed(id); setPressError('')
    let accepted = false
    try {
      // Der Wert, den DIESE Kachel gerade zeigt, reist mit (Wunschsong 2026-10-17): Aktionen mit
      // bind_shown entscheiden genau fuer das Angezeigte, nie fuer einen inzwischen anderen Zustand.
      // Eine Kachel mit eigenem Anzeigewert (level_http-Fader: das angezeigte Ziel) gibt ihn explizit mit.
      const shown = shownOverride !== undefined ? shownOverride : vis[id]?.value
      const body = (typeof shown === 'string' || typeof shown === 'number') ? { src: 'panel', shown: String(shown) } : { src: 'panel' }
      const result = await postJSON('/api/streamdeck/press/' + encodeURIComponent(id) + (isLong ? '?variant=long' : ''), body)
      accepted = result?.success === true
      if (!accepted && navigation === navigationRef.current) setPressError(result?.message || 'Auftrag nicht angenommen. Bitte erneut versuchen.')
    } catch {
      if (navigation === navigationRef.current) setPressError('Keine Bestätigung erhalten. Bitte den Status prüfen, bevor du erneut anfragst.')
    } finally {
      pendingRef.current.delete(id)
      setTimeout(() => setPressed(cur => cur === id ? '' : cur), 220)
    }
    if (!accepted || navigation !== navigationRef.current) return
    // Ordner-Verhalten NACH einer Aktion: „direkt zurück zum Original-Deck" ODER „offen lassen"
    // (Radial bis Mitte/Display-Tap, Sub-Deck bis „‹ Zurück"). Pro Ordner-Öffner wählbar über
    // action.close_on_action; Default = bisheriges Verhalten (Radial schließt · Sub-Deck bleibt offen).
    const inRadial = !!overlay
    const opener = inRadial ? overlay.opener : navStack[navStack.length - 1]
    if (opener) {
      const auto = (opener && typeof opener.close_on_action === 'boolean') ? opener.close_on_action : inRadial
      // Steuertasten der Kategorie-Ansicht (Werkzeugleiste: Stop, „alle laden“ …) lassen den Ordner
      // offen — nur eine Taste IM Inhalt (Titel, Wuerfel, Treffer) verlaesst ihn (Richard 29.10.2026).
      const openDeck = decks.find((d) => d.id === (opener && opener.deck))
      const control = ((openDeck && openDeck.items) || []).some((x) => x.button === id && (x.style || {}).placement === 'toolbar')
      if (auto && !control) { navigationRef.current++; setOverlay(null); setNavStack([]) }   // direkt zurück zum Original-Deck
    } else {
      setOverlay(null)
    }
  }, [])

  if (!decks.length) return <div class="t-empty" style="margin:30px auto">Keine Decks in der Registry.</div>

  const tabSel = (deck && decks.some((d) => d.id === deck)) ? deck : defaultDeck
  const shownId = navStack.length ? navStack[navStack.length - 1].deck : tabSel
  const active = decks.find((d) => d.id === shownId) || decks[0]
  const layout = { ...DECK_LAYOUT_DEF, ...(active.layout || {}) }
  const groups = groupDeckItems(active.items || [], active.categories || [], false)
    .filter((g) => g.items.length)
  // Rolle einer Taste in der Kategorie-Ansicht (Praesentationsdaten, keine Host-Namen): Suchfeld, Hinweis,
  // Trefferzeile oder die ueberfluessige „Suche loeschen“-Taste (das Suchfeld loescht selbst).
  const catalogKind = (it) => catalogRole(monById[it.button], actionById[it.button], renderById[it.button])

  const size = Math.round((layout.button_size || 116) * scale) + 'px'
  const gridCols = (layout.cols > 0) ? `repeat(${layout.cols}, 1fr)` : `repeat(auto-fill, minmax(${size}, 1fr))`
  const gridStyle = `grid-template-columns:${gridCols};gap:${Math.round((layout.gap || 12) * scale)}px`
  const _topId = (deck && decks.some((d) => d.id === deck)) ? deck : defaultDeck
  const _topDeck = decks.find((d) => d.id === _topId) || {}
  // Per-Deck-Theme-Farben: SCOPED auf den .t-deck-Wrapper (NICHT :root!). So bleibt das globale Hüllen-Theme
  // auf :root unangetastet — das Deck-Theme überschreibt nur INNERHALB seines Panels, die Button-Farben darunter.
  // Klare Kaskade: global(:root) → Deck(.t-deck) → Taste(inline). Früher mutierte ein Effekt :root und kämpfte
  // mit dem globalen Theme (gleiche Inline-Deklaration) → „folgt global" ging verloren, Fader blieben slate-blau.
  // Plugin-Seite mit eigenem Design: ihre Werte gehen vor, was sie offen laesst, erbt sie vom Deck,
  // von dem aus sie geoeffnet wurde (je Wert). Gewoehnliche Ordner bleiben wie bisher beim Deck-Theme.
  const _pageTheme = (active.plugin && active.theme) || {}
  const _dtvTop = (_topDeck.theme && _topDeck.theme.vars) || null
  const _dtv = (_pageTheme.vars || _dtvTop) ? { ...(_dtvTop || {}), ...(_pageTheme.vars || {}) } : null
  const deckThemeCss = _dtv ? THEME_VAR_KEYS.map((k) => (_dtv[k] ? `${k}:${_dtv[k]}` : '')).filter(Boolean).join(';') : ''
  const deckStyle = `--sd-size:${size};--sd-font:${(layout.font_scale || 1) * scale}` + (deckThemeCss ? ';' + deckThemeCss : '')
  const showCatTitles = layout.show_category_titles !== false
  // Effektiver Kachel-Stil-Default = globaler Look + per-Deck-Override (reaktiv, damit Deck-Wechsel sofort greift).
  // Pro Taste via opts.skin überschreibbar.
  const _effLook = { ...LOOK_DEFAULT, ...globalLook, ...((_topDeck.theme || {}).look || {}), ...(_pageTheme.look || {}) }
  const defSkin = _effLook.tile || 'brackets'
  // Layout-Signatur fürs Kachel-Memo (eff/Platzierung hängen am Layout; ändert sich selten).
  const layoutKey = JSON.stringify(layout)

  const crumb = [tabSel, ...navStack.map(entry => entry.deck)].map((id) => (decks.find((d) => d.id === id) || {}).label || id)
  const overlayDeck = overlay ? decks.find((d) => d.id === overlay.deck) : null
  const visibleDecks = decks.filter((d) => !d.folder)   // Ordner NICHT in der Tableiste (nur per open_deck)

  // Freie Platzierung: Deck-Flag `layout.free` (im Editor umgeschaltet) → festes Quadrat-Raster mit freien
  // Positionen (Item x/y; un-platzierte Items fließen in die Lücken). Ohne das Flag = bisheriges responsives
  // Kategorie-Raster → un-editierte Decks bleiben EXAKT wie sie waren („nichts springt").
  const freeMode = !!layout.free
  const catalogMode = navStack[navStack.length - 1]?.mode === 'categories'
  const freeCols = layout.cols > 0 ? layout.cols : 6
  const freeStyle = `grid-template-columns:repeat(${freeCols},var(--sd-size));gap:${Math.round((layout.gap || 12) * scale)}px;justify-content:start`
  const tile = (it, compact = false) => {
    const id = it.button
    const w = Math.max(1, it.w || 1), h = Math.max(1, it.h || 1)
    const spanned = w > 1 || h > 1   // große/breite Kachel — NUR Panel (physisch bleibt 1×1)
    // Freie x/y-Position gilt NUR im Frei-Modus. Sonst (Kategorie-Raster) ignorieren — sonst „springt"
    // ein Deck, das mal frei platziert war, im Grid-Modus herum (Items kleben an alten x/y).
    const positioned = freeMode && Number.isInteger(it.x) && Number.isInteger(it.y)
    const place = catalogMode ? '' : positioned ? `;grid-column:${it.x + 1}/span ${w};grid-row:${it.y + 1}/span ${h}`
      : (spanned ? `;grid-column:span ${w};grid-row:span ${h}` : '')
    const v = vis[id] || {}
    const eff = resolveStyle(it.style, layout)
    const folder = !!openerTarget(actionById[id])
    const render = renderById[id]
    const isGraph = render === 'graph'
    const isGauge = render === 'gauge'
    const isStat = render === 'stat'
    const isBar = render === 'bar'
    const isClock = render === 'clock', isText = render === 'text', isReadout = render === 'readout'
    const isWidget = isClock || isText || isReadout
    const isFader = render === 'fader'
    // Same resolved visual, style, widget renderer and action on every template.
    // The category template only arranges these keys; it owns no button definitions.
    const card = catalogMode && !compact && !isWidget && !isGraph && !isGauge && !isStat && !isBar && !isFader
    const caption = catalogLabel(v.label || id)
    const categoryClass = catalogMode ? (compact ? ' catalog-compact' : ' catalog-item') : ''
    const isFlat = !v.image && !isWidget && !isGraph && !isGauge && !isStat && !isBar   // normale Emoji/Farb-Kachel (kein Bild/Widget/Graph/Gauge/Stat/Bar/Fader)
    const isViz = isGraph || isGauge || isStat || isBar   // Daten-Viz: nimmt jetzt am Look teil (Skin/Rahmen/Glow/--acc/BG) wie flache Tasten
    const o = optsById[id] || {}
    const skin = o.skin || defSkin   // Kachel-Stil: Tasten-Override (opts.skin) vor globalem Default
    const statSty = isStat ? statStyle(v, o) : ''
    // Graph-Verlaufsfenster in Sekunden: pro Kachel (opts.window) vor globalem Look-Default (_effLook.graphWindow).
    const gWin = isGraph ? (o.window > 0 ? o.window : (_effLook.graphWindow || 135)) : 0
    const findMon = monById[id] || {}
    if (isHitMonitor(findMon)) {
      // Trefferzeile der Mediathek-Suche: Titel gross, Herkunft darunter, leere Plaetze fehlen ganz.
      // Der Druck traegt den angezeigten Trefferstand (v.value) mit, wie jede Taste.
      if (!v.value) return null
      return (
        <button key={id} data-button-id={id} aria-label={v.label || id}
                aria-busy={pendingRef.current.has(id) ? 'true' : undefined}
                class={'t-key t-hit' + (v.blink ? ' blink' : '') + holdClass(v) + (pressed === id ? ' pressed' : '') + (pendingRef.current.has(id) ? ' is-pending' : '') + (holding === id ? ' holding' : '')}
                style={holdStyle(v)}
                {...holdHandlers(id, v, onTap, { setHolding })}>
          <KeyImg image={v.image} icon={v.icon} />
          <span class="t-hit-text"><strong>{v.meta ? (v.label || v.title) : (v.title || v.label)}</strong>{v.meta ? <small>{v.meta}</small> : null}</span>
        </button>
      )
    }
    if (render === 'search') {
      // Suchfeld der Mediathek: Eingabe statt Druck; Bildschirmtastatur kommt vom Geraet.
      return <SearchTile key={id} id={id} v={v} extraClass={categoryClass} place={place} onSearch={onSearch} />
    }
    if (isFader) {
      // Fader-Kachel: eigenes Touch-Handling (Ziehen=Level, Tippen=Mute) statt Button-onClick.
      return (
        <div key={id} data-button-id={id} class={keyClass(eff, 't-key') + ' t-fader-key cqsize' + categoryClass + (spanned ? ' spanned' : '')}
             style={'background:var(--bg)' + place}>
          <Fader id={id} v={v} mon={monById[id] || {}} meters={wlMeters} state={wlState} skin={skin} opts={o}
                 dev={(actionById[id] || {}).device_id || ''} wa={waSnap[(actionById[id] || {}).device_id || ''] || {}}
                 proc={(actionById[id] || {}).app_proc || ''} app={appSnap[(actionById[id] || {}).app_proc || ''] || {}}
                 meter={meterById[id]} onPress={(shown) => onTap(id, null, 'short', shown)}
                 onMute={() => onTap(id)} />
        </div>
      )
    }
    return (
      <button key={id}
              data-button-id={id} aria-label={v.label || id} title={v.label || id}
              aria-busy={pendingRef.current.has(id) ? 'true' : undefined}
              class={keyClass(eff, 't-key') + categoryClass + (card ? ' catalog-card' : '') + (v.image ? ' has-img' : '') + (folder ? ' is-folder' : '') + (isGraph ? ' is-graph' : '') + (isGauge ? ' is-gauge' : '') + (isStat ? ' is-stat' : '') + (isBar ? ' is-bar' : '') + (isClock ? ' is-clock' : '') + (isReadout ? ' is-readout' : '') + (isWidget ? ' t-widget' : '') + ((isFlat || isViz) ? ' s-' + skin : '') + (isFlat ? ' t-flat' : '') + ((isWidget || isGauge || isStat || isBar || o.size) ? ' cqsize' : '') + (spanned ? ' spanned' : '') + (v.blink ? ' blink' : '') + holdClass(v) + (pressed === id ? ' pressed' : '') + (pendingRef.current.has(id) ? ' is-pending' : '') + (holding === id ? ' holding' : '')}
              style={((isFlat || isViz) ? `--acc:${accentVar(v.color)};` : '') + (isFlat ? '' : ('background:' + (isWidget ? 'transparent' : (isViz ? (o.bg ? resolveColor(o.bg) : 'var(--bg)') : (resolveColor(v.color) || 'var(--bg3)'))))) + place + holdStyle(v)}
              {...holdHandlers(id, v, onTap, { setHolding })}>
        {isClock ? <Clock opts={o} skin={skin} />
          : isText ? <span class="t-label-text" style={`font-size:${widgetFontSize(o, 'text')};font-family:${fontStack(o.font)};color:${o.color || 'var(--fg)'}`}>{v.title || v.label || ''}</span>
          : isReadout ? <Readout v={v} opts={o} skin={skin} />
          : isGraph ? (
            <>
              {v.title ? <span class="t-key-title">{v.title}</span> : null}
              {['fps', 'frametime'].includes((monById[id] || {}).type)
                ? <FastGraph kind={(monById[id] || {}).type} color={v.color} opts={o} ms={fastMs} />
                : <Sparkline data={histWindow(histRef.current[id], tsRef.current[id], gWin, Date.now())} color={v.color} opts={o} uid={id} />}
            </>
          ) : isGauge ? (
            <Gauge value={v.value} opts={o} />
          ) : isBar ? (
            <Bar value={v.value} opts={o} />
          ) : isStat ? (
            <span class="t-stat-v" style={statSty}>{v.title || (v.value != null ? String(v.value) : '—')}</span>
          ) : card ? (
            <div class="catalog-art"><KeyImg key={v.image || v.icon} image={v.image} icon={v.icon} />
              {eff.title && v.title && (!eff.label || !String(v.label || '').startsWith(v.title)) && <span class="t-key-title">{v.title}</span>}
            </div>
          ) : (
            <>
              <KeyImg image={v.image} icon={v.icon} />
              {v.title ? <span class="t-key-title" style={o.size ? `font-size:${widgetFontSize(o, 'text')}` : ''}>{v.title}</span> : null}
            </>
          )}
        {!isWidget && (card ? eff.label && <span class="catalog-caption t-key-label"><strong>{caption.title}</strong>{caption.date && <span>{caption.date}</span>}</span> : <span class="t-key-label">{v.label || id}</span>)}
        {folder && <span class="t-folder-badge">⋯</span>}
        {v.has_long && <LongBadge />}
      </button>
    )
  }

  // Memo-Wrapper: Fader/Graph rendern bewusst IMMER (Audio-VU bzw. Verlaufs-Sparkline brauchen jeden Push);
  // alle anderen Kacheln nur, wenn sich ihre Signatur ändert (resolved-Eintrag + Layout/Opts/Skin/Ordner/
  // Render/Press). So unterbricht ein Push, der nur fremde Kacheln ändert, NICHT die laufende Ordner-Animation.
  const tileMemo = (it) => {
    const id = it.button
    const rnd = renderById[id]
    if (rnd === 'fader' || rnd === 'graph') return tile(it)
    const sig = JSON.stringify([
      id, it.w || 0, it.h || 0, it.x, it.y, it.style || 0, freeMode,
      vis[id] || 0, optsById[id] || 0, (actionById[id] || {}).type || 0,
      rnd || 0, (monById[id] || {}).type || 0, defSkin, pressed === id, holding === id, layoutKey,
    ])
    return <DeckTile key={id} sig={sig} render={() => tile(it)} />
  }

  return (
    <div class={'t-deck' + (catalogMode ? ' is-catalog' : '')} style={deckStyle} onTouchStart={onTouchStart} onTouchMove={onTouchMove}
         onTouchEnd={onTouchEnd} onTouchCancel={onTouchEnd}>
      {fullscreen && deckFlash && <div class="t-deck-flash">{deckFlash}</div>}
      {catalogMode ? <CatalogDeck key={shownId} groups={groups} layout={layout} renderItem={tile} kindOf={catalogKind} textOf={(it) => (vis[it.button] || {}).title || ''}
        scale={scale} back={navStack.length ? goBack : null}
        title={active.label || active.id} extra={<>{!navStack.length && visibleDecks.length > 1 && <select aria-label="Hauptdeck wählen" value={tabSel} onChange={e => switchDeck(e.currentTarget.value)}>{visibleDecks.map(d => <option value={d.id}>{d.label || d.id}</option>)}</select>}<FsBtn /></>} error={pressError} /> : <>
      {pressError && <div class="t-press-error" role="alert">{pressError}</div>}
      {navStack.length > 0 ? (
        <div class="t-nav">
          <button class="t-nav-back" onClick={goBack}>‹ Zurück</button>
          <span class="t-nav-crumb">{crumb.join('  ›  ')}</span>
          <FsBtn />
        </div>
      ) : visibleDecks.length > 1 ? (
        <div class="t-deck-tabs">
          {visibleDecks.map((dk) => (
            <button key={dk.id} class={'t-deck-tab' + (dk.id === tabSel ? ' active' : '')}
                    onClick={() => { setSlideDir(0); switchDeck(dk.id) }}>
              <span class="t-deck-tab-icon">{dk.icon || '🎛'}</span>
              <span class="t-deck-tab-label">{dk.label || dk.id}</span>
            </button>
          ))}
          <FsBtn />
        </div>
      ) : (
        <div class="t-deck-bar-min"><FsBtn /></div>
      )}
      <div class={'t-deck-body' + (slideDir > 0 ? ' t-slide-next' : slideDir < 0 ? ' t-slide-prev' : '')} key={shownId}>
        {active.auto === 'audio_mixer'
          ? <AudioMixer hidden={active.mixer_hidden} sessions={mixSessions} waSnap={waSnap} appSnap={appSnap}
                        gridStyle={gridStyle} w={active.mixer_w} h={active.mixer_h} iconOnly={active.mixer_icon_only} skin={defSkin} />
          : !(active.items || []).length
          ? <div class="t-empty" style="margin:30px auto">Dieses Deck ist leer.</div>
          : freeMode ? (
            <div class="t-deck-grid t-deck-free" style={freeStyle}>
              {(active.items || []).filter((it) => !it.hidden).map((it) => tileMemo(it))}
            </div>
          ) : (
            groups.map((g) => (
              <section class="t-deck-grp" key={g.name}>
                {showCatTitles && <h2 class="t-col-h">{g.name}</h2>}
                <div class="t-deck-grid" style={gridStyle}>
                  {g.items.map((it) => tileMemo(it))}
                </div>
              </section>
            ))
          )}
      </div>
      </>}
      {/* System-Knopf unten links — IMMER sichtbar (auch im Vollbild). Ersetzt die vertikalen Pull-Gesten:
          Menü (öffnet nach oben) mit „Neu laden" + Vollbild auf/zu. (Verbindungen bleiben der native ☰-Griff.) */}
      {sysMenu && <div class="t-sysmenu-backdrop" onClick={() => setSysMenu(false)} />}
      {sysMenu && (
        <div class="t-sysmenu">
          <button class="t-sysmenu-item" onClick={() => { setSysMenu(false); hardReload() }}>↻ Neu laden</button>
          <button class="t-sysmenu-item" onClick={() => { setSysMenu(false); setFullscreen((f) => !f) }}>
            {fullscreen ? '⛶ Vollbild beenden' : '⛶ Vollbild'}
          </button>
          {typeof window !== 'undefined' && window.DeckHostNative && window.DeckHostNative.hosts && (
            <button class="t-sysmenu-item" onClick={() => { setSysMenu(false); try { window.DeckHostNative.hosts() } catch (_) {} }}>
              🔌 Verbindungen
            </button>
          )}
          {/* Per-Gerät-Leistungsstufe — drosselt die Live-Render-Rate. Menü bleibt offen → sofortiges A/B-Gefühl
              ohne Neuladen (starkes Tablet = Voll, schwaches = Sparsam). Pro Gerät in localStorage gespeichert. */}
          <div class="t-sysmenu-perf">
            <span class="t-sysmenu-perflbl">⚡ Update-Rate</span>
            <div class="t-sysmenu-perfrow">
              {[['ultra', 'Ultra'], ['full', 'Voll'], ['balanced', 'Mittel'], ['eco', 'Sparsam']].map(([k, lbl]) => (
                <button key={k} class={'t-sysmenu-perfbtn' + (perf === k ? ' on' : '')}
                        onClick={() => { try { localStorage.setItem('rd.perf', k) } catch (_) {} setPerf(k) }}>{lbl}</button>
              ))}
            </div>
            <span class="t-sysmenu-perfhint">Sparsam = flüssiger auf schwachen Tablets · Ultra = nur starke Geräte</span>
          </div>
          {/* Per-Gerät-Deck-Größe — skaliert NUR die Anzeige dieses Geräts (Kachel/Schrift/Abstand), nicht das
              geteilte Layout. Menü bleibt offen → sofortiges A/B (8-Zoll-Deck am 11-Zoll-Tablet größer ziehen). */}
          <div class="t-sysmenu-perf">
            <span class="t-sysmenu-perflbl">🔍 Deck-Größe</span>
            <div class="t-sysmenu-perfrow">
              {SCALE_STEPS.map(([k, lbl]) => (
                <button key={k} class={'t-sysmenu-perfbtn' + (Math.abs(scale - parseFloat(k)) < 0.001 ? ' on' : '')}
                        onClick={() => { try { localStorage.setItem('rd.scale', k) } catch (_) {} setScale(parseFloat(k)) }}>{lbl}</button>
              ))}
            </div>
            <span class="t-sysmenu-perfhint">Nur dieses Gerät · M = Standard</span>
          </div>
          {/* Per-Gerät-Haptik — Vibrieren beim Tap. Auf Android braucht es die native APK-Bridge (v0.17.0);
              im normalen Browser wirkt nur navigator.vibrate (viele Desktops ignorieren es). */}
          <div class="t-sysmenu-perf">
            <span class="t-sysmenu-perflbl">📳 Haptik</span>
            <div class="t-sysmenu-perfrow">
              <button class={'t-sysmenu-perfbtn' + (!haptic ? ' on' : '')}
                      onClick={() => { try { localStorage.setItem('rd.haptic', 'off') } catch (_) {} setHaptic(false) }}>Aus</button>
              {HAPTIC_STEPS.map(([k, lbl]) => (
                <button key={k} class={'t-sysmenu-perfbtn' + (haptic && Math.abs(hapMs - parseInt(k, 10)) < 1 ? ' on' : '')}
                        onClick={() => { const ms = parseInt(k, 10); try { localStorage.setItem('rd.haptic', 'on'); localStorage.setItem('rd.hapticms', k) } catch (_) {} setHaptic(true); setHapMs(ms); buzz(ms) }}>{lbl}</button>
              ))}
            </div>
            <span class="t-sysmenu-perfhint">Vibrieren beim Tippen · Stärke = Pulslänge · nur dieses Gerät</span>
          </div>
        </div>
      )}
      <button class={'t-sysbtn' + (sysMenu ? ' open' : '')} title="System" aria-label="System"
              onClick={(e) => { e.stopPropagation(); setSysMenu((v) => !v) }}>☰</button>
      {overlay && overlayDeck && (
        <RadialMenu deck={overlayDeck} vis={vis} actionById={actionById} optsById={optsById} defSkin={defSkin}
                    anchor={overlay.anchor} onTap={onTap} onClose={closeOverlay} scale={scale}
                    holding={holding} setHolding={setHolding} />
      )}
    </div>
  )
}
