// Rolle einer Taste in der Kategorie-Ansicht einer Suche (Praesentationsdaten, keine Host-Namen):
// 'search' = Suchfeld, 'hint' = Stand-/Hinweiszeile, 'hit' = Trefferplatz, 'clear' = ueberfluessige
// „Suche loeschen“-Taste, '' = normale Taste.
//
// Die Rolle steht als ``role`` am Monitor der Taste (hint | hit): jede Suche — Mediathek, Raid, kuenftige —
// nutzt dieselbe Ansicht, ohne dass hier ein Monitor-Typ stehen muss. Fuer Mediathek-Tasten ohne
// Rollenangabe (aeltere Seiten) bleibt der bisherige Rueckschluss ueber ``library_find``.

export function catalogRole(monitor, action, render) {
  const m = monitor || {}
  const a = action || {}
  if (render === 'search') return 'search'
  if (m.role === 'hint' || m.role === 'hit') return m.role
  if (m.type === 'library_find') return m.slot === 0 ? 'hint' : (Number(m.slot) > 0 ? 'hit' : '')
  if (a.type === 'library_search' && a.mode === 'clear') return 'clear'
  return ''
}

// Trefferzeile: leere Plaetze fehlen ganz (wie in der Mediathek).
export function isHitMonitor(monitor) {
  const m = monitor || {}
  return m.role === 'hit' || (m.type === 'library_find' && Number(m.slot) > 0)
}
