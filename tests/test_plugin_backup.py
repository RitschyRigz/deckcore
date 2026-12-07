"""Sicherung, Export und Import der Plugins (Strang deck-plugins-20261207-01, Bauabschnitt 5, Modell 8).

Seiten, Schalter und Ereignisse der Plugins stehen in der Instanz-Config, nicht in der Button-Datei.
Nachweise aus dem Plan:
- ein neuer Export (geaendertes Design, zweite Audio-Instanz mit eigenen Schaltern) laesst sich auf eine
  frische Kopie zurueckspielen; Layout, Platzierungen und Bindungen stimmen, auch beim zweiten Start;
- ein alter Snapshot (Ordner-Seite, Ordner-Oeffner, kein Plugin-Teil) wird beim Import umgewandelt wie
  im Datenschritt: Ordner-Seite -> Seiten-Einstellung, Oeffner -> Plugin-Button, Schalter -> Vorgabe;
- der Auto-Snapshot traegt den Plugin-Teil, der Import-Hinweis zaehlt ausfuehrbare Ereignisse mit.
"""
from __future__ import annotations

import json

from deckcore.tests.test_plugin_instances import _boot, _music, _opener
from deckcore.tests.test_plugin_pages import _lib, _service

SWITCHES = [
    {"id": "show", "kind": "switch", "default": True, "requires": "reserve", "label": "Show"},
    {"id": "reserve", "kind": "switch", "default": True, "label": "Reservieren"},
    {"id": "protocol", "kind": "always", "label": "Protokoll"},
]
OFF = [dict(s, default=False) if s["kind"] == "switch" else s for s in SWITCHES]


def _start(rt, music):
    """Wie der Cockpit-Start: Kern hochfahren, der Host meldet die Anbindungen an (erste Jukebox
    Vorgabe an, jede angelegte Instanz Vorgabe aus — auch eine, die erst der Import anlegt)."""
    svc = _boot(rt, music)
    svc.register_connections("jukebox", SWITCHES, events=True)
    svc.add_plugin_instance_listener(
        lambda ev, key, lib: ev == "created" and svc.register_connections(key, OFF, events=True))
    return svc


def _placed(svc, bid):
    return [d["id"] for d in svc._decks for it in d.get("items") or [] if it.get("button") == bid]


def _state_of(svc, key, opener):
    did = f"plugin_{key}" if key != "jukebox" else "jukebox"
    deck = svc._deck(did)
    btn = next(b for b in svc._buttons if b["id"] == opener)
    return {"plugin": deck.get("plugin"), "cols": deck["layout"]["cols"], "label": deck["label"],
            "target": svc._plugin_target(btn["action"]), "placed": _placed(svc, opener),
            "conn": svc.connection_values(key)}


def test_new_export_restores_design_second_instance_switches_and_events_on_a_fresh_copy(tmp_path):
    a, b = _music(tmp_path / "a", b"A"), _music(tmp_path / "b", b"B")
    svc = _start(tmp_path / "rt", a)
    svc.upsert_button(_opener("open_musik", "jukebox"), place_on_deck="main")
    ev = [{"type": "http", "url": "http://x/{jukebox.title}"}]
    assert svc.set_plugin_settings("jukebox", {"layout.cols": 5, "page_label": "Musik",
                                               "conn.show": False, "conn.reserve": False,
                                               "events.on_start": ev})["ok"]
    key = svc.create_plugin_instance("jukebox", library_dir=str(b))["key"]
    svc.upsert_button(_opener("open_bett", key), place_on_deck="main")
    assert svc.set_plugin_settings(key, {"layout.cols": 3, "conn.reserve": True})["ok"]
    want = {"jukebox": _state_of(svc, "jukebox", "open_musik"), key: _state_of(svc, key, "open_bett")}
    assert want["jukebox"]["cols"] == 5 and want[key]["cols"] == 3
    assert want[key]["conn"] == {"show": False, "reserve": True}
    backup = json.loads(json.dumps(svc.export_state()))
    assert backup["plugins"]["configs"]["jukebox"]["page"]["layout"]["cols"] == 5
    assert [r["id"] for r in backup["plugins"]["instances"]] == [key]
    assert "plugin_" + key not in [d["id"] for d in backup["decks"]]     # Seite nicht in der Button-Datei

    copy = tmp_path / "kopie"                                            # frische Kopie (Umzug)
    other = _start(copy, a)
    assert key not in other._plugin_instances
    res = other.import_state(backup)
    assert res["ok"] and res["plugins"]["created"] == [key] and "jukebox" in res["plugins"]["written"]
    for _round in (1, 2):                                                # Import, dann zweiter Start
        assert {"jukebox": _state_of(other, "jukebox", "open_musik"), key: _state_of(other, key, "open_bett")} == want
        assert other.plugin_settings("jukebox")["values"]["events.on_start"] == ev
        assert list(other._plugin_instances) == [key]
        assert other._plugin_instances[key]["bound"] is True
        other = _start(copy, a)


def test_importing_a_backup_without_the_instance_ends_it_and_restores_the_switches(tmp_path):
    a, b = _music(tmp_path / "a", b"A"), _music(tmp_path / "b", b"B")
    rt = tmp_path / "rt"
    svc = _start(rt, a)
    before = json.loads(json.dumps(svc.export_state()))                  # Schalter an (Vorgabe)
    key = svc.create_plugin_instance("jukebox", library_dir=str(b))["key"]
    svc.upsert_button(_opener("open_bett", key), place_on_deck="main")
    assert svc.set_plugin_settings("jukebox", {"conn.show": False, "conn.reserve": False})["ok"]
    res = svc.import_state(before)
    assert res["ok"] and key not in svc._plugin_instances and key not in svc._libraries
    assert svc.connection_values("jukebox") == {"show": True, "reserve": True}
    assert key not in [r["id"] for r in json.loads((rt / "plugin_instances.json").read_text("utf-8"))["instances"]]
    assert key not in _start(rt, a)._plugin_instances                    # auch nach dem Neustart weg


def test_an_old_snapshot_is_converted_like_the_data_step(tmp_path):
    """Alter Stand (vor dem Datenschritt): Ordner-Deck ``jukebox`` mit eigenem Design, Ordner-Oeffner,
    kein Plugin-Teil. Ziel ist ein Stand nach dem Datenschritt mit geaenderten Schaltern."""
    old_lib = _lib()
    old_svc = _service(tmp_path / "alt", old_lib)                        # Ordner-Seite + open_deck-Oeffner
    old = json.loads(json.dumps(old_svc.export_state()))
    old.pop("plugins")                                                   # so schrieb der alte Code
    folder = next(d for d in old["decks"] if d["id"] == "jukebox")
    folder["layout"]["cols"], folder["label"] = 6, "🎵 Alt"
    opener = next(b for b in old["buttons"] if b["id"] == "open_jukebox")
    assert opener["action"]["type"] == "open_deck"

    lib = _lib()
    svc = _service(tmp_path / "neu", lib)
    svc.adopt_plugin_page("jukebox")                                     # Datenschritt schon gelaufen
    svc.register_connections("jukebox", SWITCHES, events=True)
    assert svc.set_plugin_settings("jukebox", {"conn.show": False, "conn.reserve": False})["ok"]
    res = svc.import_state(old)
    assert res["ok"] and res["plugins"]["converted"] == ["jukebox"] and res["plugins"]["defaults"] == ["jukebox"]
    for _round in (1, 2):
        deck = svc._deck("jukebox")
        assert deck["plugin"] == "jukebox" and deck["layout"]["cols"] == 6 and deck["label"] == "🎵 Alt"
        assert lib.cfg["page"]["layout"]["cols"] == 6
        btn = next(b for b in svc._buttons if b["id"] == "open_jukebox")
        assert btn["action"]["type"] == "plugin_page" and btn["action"]["instance"] == "jukebox"
        assert btn["action"]["close_on_action"] is True                # Verhalten des alten Oeffners
        assert svc._plugin_target(btn["action"]) == "jukebox"
        assert svc.connection_values("jukebox") == {"show": True, "reserve": True}   # Vorgabe der Anmeldung
        saved = json.loads((tmp_path / "neu" / "streamdeck_buttons.json").read_text(encoding="utf-8"))
        assert "jukebox" not in [d["id"] for d in saved["decks"]]        # die Ordner-Seite ist umgewandelt
        svc = _service(tmp_path / "neu", lib)                            # zweiter Start
        svc.register_connections("jukebox", SWITCHES, events=True)


def test_auto_snapshot_carries_the_plugin_part_and_restores_it(tmp_path):
    a = _music(tmp_path / "a", b"A")
    svc = _start(tmp_path / "rt", a)
    assert svc.set_plugin_settings("jukebox", {"layout.cols": 4})["ok"]
    svc._snap_t = -1e9
    svc._save()
    name = svc.list_backups()[0]["name"]
    snap = json.loads((tmp_path / "rt" / "streamdeck_backups" / name).read_text(encoding="utf-8"))
    assert snap["plugins"]["configs"]["jukebox"]["page"]["layout"]["cols"] == 4
    assert snap["plugins"]["configs"]["jukebox"]["connections"] == {"show": True, "reserve": True}
    assert svc.set_plugin_settings("jukebox", {"layout.cols": 7})["ok"]
    assert svc.restore_backup(name)["ok"]
    assert svc._deck("jukebox")["layout"]["cols"] == 4


def test_import_hint_counts_executable_events_and_drops_page_openers(tmp_path):
    a = _music(tmp_path / "a", b"A")
    svc = _start(tmp_path / "rt", a)
    assert svc.set_plugin_settings("jukebox", {"events.on_end": [{"type": "http", "url": "http://x"}]})["ok"]
    raw = svc.export_zip()
    other = _start(tmp_path / "kopie", a)
    res = other.import_zip(raw)
    assert res["ok"] and res["executable"] == 1                          # Ereignis zaehlt im Hinweis
    # Eine von Hand ergaenzte Sicherung mit Seitenoeffner im Ereignis: faellt beim Import weg (F21)
    data = svc.export_state()
    data["plugins"]["configs"]["jukebox"]["events"]["on_start"] = [{"type": "plugin_page", "plugin": "jukebox"}]
    other.import_state(data)
    assert other.plugin_settings("jukebox")["values"]["events.on_start"] == []
