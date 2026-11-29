// Rolle der Suchtasten in der Kategorie-Ansicht (Stream 29.11.2026: die Raid-Suche zeigte nichts,
// weil nur der Monitor-Typ der Mediathek als Treffer galt).
import test from 'node:test'
import assert from 'node:assert/strict'
import { catalogRole, isHitMonitor } from '../web/catalogRole.js'

test('Suchfeld ueber render=search, unabhaengig vom Monitor', () => {
  assert.equal(catalogRole({ type: 'raid_picker_find', slot: 'input' }, {}, 'search'), 'search')
  assert.equal(catalogRole({ type: 'library_find', slot: 'input' }, {}, 'search'), 'search')
})

test('Raid-Suche: Hinweis und Treffer ueber die Rolle am Monitor, ohne Typnamen', () => {
  assert.equal(catalogRole({ type: 'raid_picker_find', slot: 0, role: 'hint' }, {}, undefined), 'hint')
  assert.equal(catalogRole({ type: 'raid_picker_find', slot: 3, role: 'hit' }, {}, undefined), 'hit')
  assert.equal(isHitMonitor({ type: 'raid_picker_find', slot: 3, role: 'hit' }), true)
})

test('Ohne Rolle zaehlt ein unbekannter Monitor nicht als Treffer', () => {
  assert.equal(catalogRole({ type: 'raid_picker_find', slot: 2 }, {}, undefined), '')
  assert.equal(isHitMonitor({ type: 'raid_picker_find', slot: 2 }), false)
})

test('Rueckfall Mediathek ohne Rolle bleibt wie bisher', () => {
  assert.equal(catalogRole({ type: 'library_find', slot: 0 }, {}, undefined), 'hint')
  assert.equal(catalogRole({ type: 'library_find', slot: 4 }, {}, undefined), 'hit')
  assert.equal(isHitMonitor({ type: 'library_find', slot: 4 }), true)
  assert.equal(isHitMonitor({ type: 'library_find', slot: 0 }), false)
  assert.equal(catalogRole({}, { type: 'library_search', mode: 'clear' }, undefined), 'clear')
})

test('Normale Taste und leere Eingaben', () => {
  assert.equal(catalogRole(undefined, undefined, undefined), '')
  assert.equal(isHitMonitor(undefined), false)
})
