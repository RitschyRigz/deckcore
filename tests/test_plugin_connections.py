"""Anbindungen und Ereignisse am Plugin-Button (Strang deck-plugins-20261207-01, Bauabschnitt 4, Modell 10).

Vertrag: Der Host meldet je Instanz an, was angeschlossen ist — schaltbar (Wert in der Instanz-Config
``connections``) oder immer an (nur Anzeige). Ein Schalter kann einen anderen voraussetzen: beim
Speichern abgelehnt, beim Einlesen durchgesetzt. Ereignisse (Start/Ende/Stopp) auf Ebene des Buttons
gelten fuer jeden Titel, dessen Stil den Schluessel nicht selbst nennt.
"""
from __future__ import annotations

import threading

from deckcore.jukebox import Jukebox
from deckcore.tests.test_plugin_pages import _lib, _service

SPECS = [
    {"id": "show", "kind": "switch", "default": True, "requires": "reserve", "label": "Show", "help": "Ansage"},
    {"id": "reserve", "kind": "switch", "default": True, "label": "Reservieren", "help": "Medienvorrang"},
    {"id": "protocol", "kind": "always", "label": "Protokoll", "help": "immer"},
]


def _svc(tmp_path, **cfg):
    lib = _lib(**cfg)
    svc = _service(tmp_path / "rt", lib)
    svc.register_connections("jukebox", SPECS, events=True)
    return svc, lib


def test_connections_are_shown_with_defaults_and_written_into_the_instance(tmp_path):
    svc, lib = _svc(tmp_path)
    st = svc.plugin_settings("jukebox")
    by = {f["id"]: f for f in st["fields"]}
    assert by["conn.show"]["type"] == "bool" and by["conn.reserve"]["type"] == "bool"
    assert by["conn.protocol"]["type"] == "info" and "conn.protocol" not in st["values"]
    assert "Reservieren" in by["conn.show"]["help"]                         # Abhaengigkeit erklaert
    assert st["values"]["conn.show"] is True and st["values"]["conn.reserve"] is True   # Vorgabe
    assert "connections" not in lib.cfg                                     # Vorgabe ohne Schreiben
    assert svc.connection_values("jukebox") == {"show": True, "reserve": True}
    out = svc.set_plugin_settings("jukebox", {"conn.show": False})
    assert out["ok"] and lib.cfg["connections"] == {"show": False, "reserve": True}
    out = svc.set_plugin_settings("jukebox", {"conn.reserve": False})
    assert out["ok"] and svc.connection_values("jukebox") == {"show": False, "reserve": False}


def test_show_without_reserve_can_be_neither_saved_nor_read(tmp_path):
    svc, lib = _svc(tmp_path)
    before = dict(lib.cfg)
    out = svc.set_plugin_settings("jukebox", {"conn.reserve": False})            # Show an, Reservieren aus
    assert out["ok"] is False and "voraus" in out["reason"]
    out = svc.set_plugin_settings("jukebox", {"conn.show": True, "conn.reserve": False})
    assert out["ok"] is False and lib.cfg == before
    # Einlesen einer Hand-Aenderung: der vorausgesetzte Schalter gilt als an
    lib.cfg["connections"] = {"show": True, "reserve": False}
    assert svc.connection_values("jukebox") == {"show": True, "reserve": True}
    assert svc.plugin_settings("jukebox")["values"]["conn.reserve"] is True
    # immer aktive Anbindung ist nur Anzeige
    assert svc.set_plugin_settings("jukebox", {"conn.protocol": False})["ok"] is False
    assert svc.set_plugin_settings("jukebox", {"conn.show": "ja"})["ok"] is False


def test_a_new_instance_registered_with_switches_off_starts_without_them(tmp_path):
    svc, lib = _svc(tmp_path)
    svc.register_connections("jukebox", [dict(s, default=False) if s["kind"] == "switch" else s for s in SPECS])
    assert svc.connection_values("jukebox") == {"show": False, "reserve": False}
    assert not [f for f in svc.plugin_settings("jukebox")["fields"] if f["group"] == "events"]   # events=False


def test_button_level_events_are_stored_as_action_lists(tmp_path):
    svc, lib = _svc(tmp_path)
    fields = {f["id"]: f for f in svc.plugin_settings("jukebox")["fields"]}
    assert {"events.on_start", "events.on_end", "events.on_stop"} <= set(fields)
    assert fields["events.on_start"]["type"] == "actions"
    acts = [{"type": "http", "url": "http://x/{jukebox.title}"}, {"type": "none"}]
    out = svc.set_plugin_settings("jukebox", {"events.on_start": acts})
    assert out["ok"] and lib.cfg["events"] == {"on_start": [acts[0]]}       # leere Aktion faellt weg
    assert out["values"]["events.on_start"] == [acts[0]]
    assert svc.set_plugin_settings("jukebox", {"events.on_end": "http"})["ok"] is False


def test_events_refuse_page_openers_even_nested_and_can_still_be_cleared(tmp_path):
    """F21 (Codex R15): Ein Seitenoeffner wirkt nur am Tablet (lokaler Tastendruck), nie als Ereignis;
    der Editor bietet ihn dort nicht an, der Server lehnt ihn ab — auch in einem Multi-Schritt.
    Ein schon gespeicherter (Hand-Aenderung) laesst sich entfernen."""
    svc, lib = _svc(tmp_path)
    page = {"type": "plugin_page", "plugin": "jukebox"}
    for acts in ([page], [{"type": "open_deck", "deck": "main"}],
                 [{"type": "multi", "steps": [{"type": "http", "url": "http://x"}, page]}]):
        out = svc.set_plugin_settings("jukebox", {"events.on_start": acts})
        assert out["ok"] is False and "Tablet" in out["reason"], acts
    assert "events" not in lib.cfg
    lib.cfg["events"] = {"on_start": [page]}                                # alter Stand von Hand
    assert svc.plugin_settings("jukebox")["values"]["events.on_start"] == [page]
    out = svc.set_plugin_settings("jukebox", {"events.on_start": []})
    assert out["ok"] and not (lib.cfg.get("events") or {}).get("on_start")


def _jukebox(tmp_path, ran):
    def run(actions, ctx):
        ran.append((ctx["jukebox"]["hook"], ctx["jukebox"]["style"], actions))
        done.set()
        return {"success": True}
    done = threading.Event()
    jb = Jukebox(tmp_path / "rt", mpv_resolver=lambda p: "", run_actions=run)
    return jb, done


def test_style_value_wins_empty_style_list_disables_and_missing_inherits_the_button(tmp_path):
    ran: list = []
    jb, done = _jukebox(tmp_path, ran)
    btn = [{"type": "http", "url": "http://button"}]
    jb.set_config(events={"on_start": btn, "on_end": btn})
    jb.set_styles({"dance": {"label": "Tanz", "on_start": [{"type": "http", "url": "http://dance"}]},
                   "quiet": {"label": "Leise", "on_start": []},
                   "metal": {"label": "Metal"}})
    assert jb.hook_actions("dance", "on_start") == [{"type": "http", "url": "http://dance"}]
    assert jb.hook_actions("quiet", "on_start") == []                       # ausdruecklich aus
    assert jb.hook_actions("metal", "on_start") == btn                      # erbt den Button
    assert jb.hook_actions("", "on_end") == btn                             # ohne Stil: Button
    assert jb.hook_actions("dance", "on_end") == btn                        # Stil nennt on_end nicht
    assert jb.hook_actions("metal", "on_stop") == []
    jb.set_config(events={"on_prepare": btn})
    assert jb.hook_actions("metal", "on_prepare") == []                     # Vorbereitung bleibt Stil-Sache
    jb.set_config(events={"on_start": btn})
    jb._fire("metal", "on_start", "r1", {"id": "t", "title": "T"})
    assert done.wait(2) and ran == [("on_start", "metal", btn)]
