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


# ── Codex R18: Ruecksicherung auf einen benutzten Stand (F05), Teilerfolg (F13), Snapshot-Zeitpunkt
#    (F23), unlesbare Quelle (F24) ─────────────────────────────────────────────────────────────


def _recent(svc, key):
    return svc.plugin_settings(key)["values"].get("recent_section")


def test_f05_restoring_onto_the_same_instance_drops_settings_made_after_the_backup(tmp_path):
    a, b = _music(tmp_path / "a", b"A"), _music(tmp_path / "b", b"B")
    rt = tmp_path / "rt"
    svc = _start(rt, a)
    key = svc.create_plugin_instance("jukebox", library_dir=str(b))["key"]
    svc.upsert_button(_opener("open_bett", key), place_on_deck="main")
    was = _recent(svc, key)
    assert "recent_section" not in svc._libraries[key]["get"]().config()
    backup = json.loads(json.dumps(svc.export_state()))
    assert svc.set_plugin_settings(key, {"recent_section": 8})["ok"] and _recent(svc, key) == 8
    res = svc.import_state(backup)
    assert res["ok"] and not res["partial"] and key in res["plugins"]["written"]
    for _round in (1, 2):                                                # Import, dann zweiter Start
        assert _recent(svc, key) == was
        assert "recent_section" not in svc._libraries[key]["get"]().config()
        svc = _start(rt, a)


def test_f05_an_old_snapshot_clears_button_events_set_up_later(tmp_path):
    old_svc = _service(tmp_path / "alt", _lib())
    old = json.loads(json.dumps(old_svc.export_state()))
    old.pop("plugins")
    lib = _lib()
    svc = _service(tmp_path / "neu", lib)
    svc.adopt_plugin_page("jukebox")
    svc.register_connections("jukebox", SWITCHES, events=True)
    ev = [{"type": "http", "url": "http://x"}]
    assert svc.set_plugin_settings("jukebox", {"events.on_start": ev})["ok"]
    assert svc.import_state(old)["ok"]
    for _round in (1, 2):
        assert svc.plugin_settings("jukebox")["values"]["events.on_start"] == []
        assert lib.cfg["events"] == {}
        svc = _service(tmp_path / "neu", lib)
        svc.register_connections("jukebox", SWITCHES, events=True)


def test_f13_a_refused_write_is_a_reported_partial_success_on_zip_import_and_snapshot_restore(tmp_path):
    from deckcore.tests.test_plugin_pages import LockedLib

    lib = _lib()
    svc = _service(tmp_path / "rt", lib)
    svc.adopt_plugin_page("jukebox")
    svc.register_connections("jukebox", SWITCHES, events=True)
    assert svc.set_plugin_settings("jukebox", {"conn.show": False, "conn.reserve": False})["ok"]
    new = svc.export_zip()
    old = json.loads(json.dumps(svc.export_state()))
    old.pop("plugins")
    bdir = tmp_path / "rt" / "streamdeck_backups"
    bdir.mkdir(parents=True, exist_ok=True)
    (bdir / "snap_20000101_000000.json").write_text(json.dumps(old), encoding="utf-8")
    lib.__class__ = LockedLib                                            # Config-Datei ab jetzt belegt
    for mode in ("raise", "silent"):
        LockedLib.mode = mode
        res = svc.import_zip(new)
        assert res["ok"] and res["partial"] is True
        assert {"key": "jukebox", "reason": "config_not_written"} in res["plugins"]["failed"]
        res = svc.restore_backup("snap_20000101_000000.json")            # Altstand: Vorgabe scheitert
        assert res["partial"] is True
        assert {"key": "jukebox", "reason": "defaults_not_written"} in res["plugins"]["failed"]
    assert svc.connection_values("jukebox") == {"show": False, "reserve": False}   # nichts still behauptet
    LockedLib.mode = "raise"


def _boot_with_default_button(rt, music):
    """Start wie ``_boot``, aber mit einer neu zu ergaenzenden Standardtaste: ``_load`` speichert
    dann schon im Konstruktor (vor jeder Anmeldung) — der Fall aus Codex R18 F23."""
    from deckcore import jukebox as _jb
    from deckcore.service import DeckCoreService
    from deckcore.tests.test_plugin_instances import PAGE, Bus, _Player

    extra = [{"id": "neu_std", "label": "Neu", "action": {"type": "none"}, "monitor": {"type": "none"},
              "states": [], "default": {}}]
    svc = DeckCoreService(Bus(), runtime_dir=rt, default_buttons=extra)
    lib = _jb.Jukebox(rt, mpv_resolver=lambda p: "", run_actions=lambda a, c: {}, publish=None,
                      player_factory=_Player)
    if "page" not in (lib.config() or {}):
        lib.set_config(library_dir=str(music), label="Jukebox", icon="🎵", deck_id="jukebox",
                       audio_device="Music (Test)", search_slots=4, page=dict(PAGE))
    svc._jukebox = lib
    svc.register_library("jukebox", svc.jukebox, svc.populate_jukebox, action_type="jukebox",
                         monitor_type="jukebox_state", fallback_label="Jukebox", fallback_icon="🎵",
                         plugin="jukebox")

    def build(rec):
        return _jb.Jukebox(rt, mpv_resolver=lambda p: "", run_actions=lambda a, c: {}, publish=None,
                           subdir=rec["subdir"], cover_route=rec["cover_route"], player_factory=_Player)
    svc.register_plugin_kind("jukebox", build=build, action_type="jukebox", monitor_type="jukebox_state",
                             label="Jukebox", icon="🎵", prefix_base="jbi",
                             inherit=("audio_device", "mpv_path", "volume", "search_slots"))
    before = sorted((rt / "streamdeck_backups").glob("snap_*.json"))
    svc._restore_plugin_instances()
    svc.prepare_generated()
    return svc, before


def test_f23_a_snapshot_due_while_loading_waits_for_the_plugins_and_button_settings_snapshot(tmp_path):
    import shutil

    a, b = _music(tmp_path / "a", b"A"), _music(tmp_path / "b", b"B")
    rt = tmp_path / "rt"
    svc = _start(rt, a)
    key = svc.create_plugin_instance("jukebox", library_dir=str(b))["key"]
    svc.upsert_button(_opener("open_bett", key), place_on_deck="main")
    shutil.rmtree(rt / "streamdeck_backups")
    svc2, before = _boot_with_default_button(rt, a)
    assert before == []                                                  # im Konstruktor nur vorgemerkt
    snaps = sorted((rt / "streamdeck_backups").glob("snap_*.json"))
    assert len(snaps) == 1
    snap = json.loads(snaps[0].read_text(encoding="utf-8"))
    assert [r["id"] for r in snap["plugins"]["instances"]] == [key]
    assert {"jukebox", key} <= set(snap["plugins"]["configs"])
    # Nur ein Schalter am Button (kein _save): der gedrosselte Snapshot laeuft trotzdem
    svc2.register_connections("jukebox", SWITCHES, events=True)
    svc2._snap_t = -1e9
    assert svc2.set_plugin_settings("jukebox", {"conn.show": False})["ok"]
    newest = json.loads(sorted((rt / "streamdeck_backups").glob("snap_*.json"))[-1].read_text(encoding="utf-8"))
    assert newest["plugins"]["configs"]["jukebox"]["connections"]["show"] is False


def test_f24_an_unreadable_config_is_marked_missing_not_backed_up_as_defaults(tmp_path):
    a = _music(tmp_path / "a", b"A")
    rt = tmp_path / "rt"
    svc = _start(rt, a)
    ev = [{"type": "http", "url": "http://x"}]
    assert svc.set_plugin_settings("jukebox", {"layout.cols": 5, "conn.show": False, "conn.reserve": False,
                                               "events.on_start": ev})["ok"]
    path = svc._libraries["jukebox"]["get"]()._dir / "config.json"
    good = path.read_bytes()
    path.write_text("{kaputt", encoding="utf-8")                         # gerade unlesbar
    data = svc.export_state()
    assert data["plugins"]["incomplete"] == ["jukebox"] and "jukebox" not in data["plugins"]["configs"]
    n = len(svc.list_backups())
    svc._snap_t = -1e9
    svc._snapshot()
    assert len(svc.list_backups()) == n                                  # nicht in die Rotation
    other = _start(tmp_path / "kopie", a)
    assert other.set_plugin_settings("jukebox", {"layout.cols": 3})["ok"]
    other.import_state(json.loads(json.dumps(data)))
    assert other._deck("jukebox")["layout"]["cols"] == 3                 # Ziel bleibt unberuehrt
    path.write_bytes(good)                                               # wieder lesbar: Werte aus der Quelle
    cfg = svc.export_state()["plugins"]["configs"]["jukebox"]
    assert cfg["page"]["layout"]["cols"] == 5 and cfg["events"]["on_start"] == ev
    assert cfg["connections"] == {"show": False, "reserve": False}


# ── Codex R19: Reste zu F13, F23, F24 ─────────────────────────────────────────────────────────


def _bound_second(tmp_path, rt, a):
    b = _music(tmp_path / "b", b"B")
    svc = _start(rt, a)
    key = svc.create_plugin_instance("jukebox", library_dir=str(b))["key"]
    svc.upsert_button(_opener("open_bett", key), place_on_deck="main")
    return svc, key


def test_f13_unreadable_or_unwritable_instance_file_is_a_reported_partial_import(tmp_path):
    a = _music(tmp_path / "a", b"A")
    svc, key = _bound_second(tmp_path, tmp_path / "rt", a)
    with_b = json.loads(json.dumps(svc.export_state()))
    # (a) Ziel mit unlesbarer Instanzdatei: B kommt nicht, und der Bericht sagt warum
    copy = tmp_path / "kopie"
    _start(copy, a)
    (copy / "plugin_instances.json").write_text("{kaputt", encoding="utf-8")
    target = _start(copy, a)
    res = target.import_state(with_b)
    assert res["partial"] is True and {"key": key, "reason": "instances_unreadable"} in res["plugins"]["failed"]
    # (b) Sicherung ohne B, Instanzdatei nicht schreibbar: B endet, der Schreibfehler steht im Bericht
    without_b = json.loads(json.dumps(with_b))
    without_b["buttons"] = [x for x in without_b["buttons"] if x["id"] != "open_bett"]
    for d in without_b["decks"]:
        d["items"] = [it for it in d.get("items") or [] if it.get("button") != "open_bett"]
    svc._write_plugin_instance_records = lambda: False
    res = svc.import_state(without_b)
    assert key not in svc._libraries
    assert res["partial"] is True and {"key": key, "reason": "instances_not_written"} in res["plugins"]["failed"]


def test_f23_one_editor_save_with_several_fields_lands_whole_in_the_snapshot(tmp_path):
    a = _music(tmp_path / "a", b"A")
    rt = tmp_path / "rt"
    svc = _start(rt, a)
    ev = [{"type": "http", "url": "http://x"}]
    svc._snap_t = -1e9                                                   # Snapshot faellig
    assert svc.set_plugin_settings("jukebox", {"layout.cols": 6, "conn.show": False,
                                               "events.on_start": ev})["ok"]
    name = svc.list_backups()[0]["name"]
    snap = json.loads((rt / "streamdeck_backups" / name).read_text(encoding="utf-8"))
    cfg = snap["plugins"]["configs"]["jukebox"]
    assert cfg["page"]["layout"]["cols"] == 6 and cfg["connections"]["show"] is False
    assert cfg["events"]["on_start"] == ev
    # Den erzeugten Snapshot zurueckspielen: genau dieser Stand kommt wieder
    assert svc.set_plugin_settings("jukebox", {"layout.cols": 2, "conn.show": True, "conn.reserve": True,
                                               "events.on_start": []})["ok"]
    assert svc.restore_backup(name)["ok"]
    st = svc.plugin_settings("jukebox")["values"]
    assert st["layout.cols"] == 6 and st["conn.show"] is False and st["events.on_start"] == ev


def test_f24_an_incomplete_instance_is_neither_created_nor_converted_and_is_reported(tmp_path):
    a = _music(tmp_path / "a", b"A")
    svc, key = _bound_second(tmp_path, tmp_path / "rt", a)
    path = svc._libraries[key]["get"]()._dir / "config.json"
    path.write_text("{kaputt", encoding="utf-8")
    data = json.loads(json.dumps(svc.export_state()))
    assert data["plugins"]["incomplete"] == [key]
    fresh = _start(tmp_path / "kopie", a)
    res = fresh.import_state(data)
    assert res["partial"] is True and {"key": key, "reason": "source_unreadable"} in res["plugins"]["failed"]
    assert key not in fresh._libraries and key not in res["plugins"]["created"]
    btn = next(x for x in fresh._buttons if x["id"] == "open_bett")
    assert fresh._plugin_target(btn["action"]) == ""                     # ehrlich: kein Ziel, gemeldet
    # Benutztes Deck: die Sicherung traegt noch die alte Ordnerseite der unvollstaendigen Jukebox
    used = _start(tmp_path / "benutzt", a)
    assert used.set_plugin_settings("jukebox", {"layout.cols": 7})["ok"]
    old = json.loads(json.dumps(used.export_state()))
    old["plugins"] = {"version": 1, "instances": [], "configs": {}, "incomplete": ["jukebox"]}
    old["decks"].append({"id": "jukebox", "label": "Alt", "icon": "🎵", "folder": True,
                         "layout": {"cols": 0}, "categories": [], "items": []})
    res = used.import_state(old)
    assert "jukebox" not in res["plugins"]["converted"]
    assert used._deck("jukebox")["layout"]["cols"] == 7                  # Ziel bleibt unberuehrt


def test_f24_an_instance_file_unreadable_at_the_source_marks_the_bound_instance_missing(tmp_path):
    a = _music(tmp_path / "a", b"A")
    rt = tmp_path / "rt"
    svc, key = _bound_second(tmp_path, rt, a)
    good = (rt / "plugin_instances.json").read_text(encoding="utf-8")
    (rt / "plugin_instances.json").write_text("{kaputt", encoding="utf-8")
    src = _start(rt, a)                                                  # Quelle startet mit unlesbarer Datei
    assert key not in src._libraries
    data = src.export_state()
    assert data["plugins"]["instances"] == [] and data["plugins"]["incomplete"] == [key]
    before = sorted(p.name for p in (rt / "streamdeck_backups").glob("snap_*.json"))
    src._snap_t = -1e9                                                   # faelliger Auto-Snapshot entsteht nicht
    src._snapshot()
    assert sorted(p.name for p in (rt / "streamdeck_backups").glob("snap_*.json")) == before
    fresh = _start(tmp_path / "kopie", a)                                # ZIP-Rundlauf auf ein frisches Ziel
    res = fresh.import_zip(src.export_zip())
    assert res["partial"] is True and {"key": key, "reason": "source_unreadable"} in res["plugins"]["failed"]
    btn = next(x for x in fresh._buttons if x["id"] == "open_bett")
    assert fresh._plugin_target(btn["action"]) == ""
    # Quelldatei wieder lesbar: derselbe Rundlauf bringt die Seite
    (rt / "plugin_instances.json").write_text(good, encoding="utf-8")
    src = _start(rt, a)
    assert src.export_state()["plugins"]["incomplete"] == []
    fresh2 = _start(tmp_path / "kopie2", a)
    res = fresh2.import_zip(src.export_zip())
    assert res["partial"] is False and res["plugins"]["created"] == [key]
    btn = next(x for x in fresh2._buttons if x["id"] == "open_bett")
    assert fresh2._plugin_target(btn["action"]) == "plugin_" + key


class _Page:
    """Seiten-Plugin ohne Mediathek (wie Raid): Config mit Seite, gelesen ueber ``config()``."""

    def __init__(self):
        self.cfg = {"deck_id": "seite", "label": "Seite", "icon": "🚀"}

    def config(self):
        return json.loads(json.dumps(self.cfg))

    def set_config(self, **kw):
        self.cfg.update(json.loads(json.dumps(kw)))
        return self.config()


def _with_page(svc):
    inst = _Page()
    svc.register_page_plugin("seite", lambda: inst, plugin="seite", fallback_label="Seite")
    return inst


def test_f24_an_unreadable_instance_file_leaves_a_readable_page_plugin_out_of_incomplete(tmp_path):
    a = _music(tmp_path / "a", b"A")
    rt = tmp_path / "rt"
    svc, key = _bound_second(tmp_path, rt, a)
    _with_page(svc)
    svc.upsert_button(_opener("open_seite", "seite"), place_on_deck="main")
    (rt / "plugin_instances.json").write_text("{kaputt", encoding="utf-8")
    src = _start(rt, a)
    _with_page(src).cfg["page"] = {"layout": {"cols": 6}}
    data = src.export_state()
    assert data["plugins"]["incomplete"] == [key]                        # nur die fehlende Jukebox
    assert data["plugins"]["configs"]["seite"]["page"]["layout"]["cols"] == 6
    fresh = _start(tmp_path / "kopie", a)
    page = _with_page(fresh)
    page.cfg["page"] = {"layout": {"cols": 3}}
    res = fresh.import_zip(src.export_zip())
    assert res["partial"] is True and res["plugins"]["failed"] == [{"key": key, "reason": "source_unreadable"}]
    assert page.cfg["page"]["layout"]["cols"] == 6                       # lesbare Seite kommt zurueck
