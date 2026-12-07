"""Weitere Plugin-Instanzen (Strang deck-plugins-20261207-01, Bauabschnitt 2, Modell 6).

Vertrag: Ein Plugin-Button kann eine neue Instanz seiner Art bekommen (z. B. eine zweite Jukebox
auf einem anderen Ordner). Die Instanz hat eine stabile Kennung; daran haengen Laufzeitordner,
Seite, Tastenpraefix, Suche, Monitor und Cover-Route. Sie entsteht beim Start vor der
Seitenableitung. Wird der letzte Button, der sie oeffnet, geloescht oder umgebunden, endet sie:
Player und Ordnerwaechter hoeren auf, Seite und Tasten verschwinden, Ordner und Dateien bleiben.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from deckcore import jukebox as _jb
from deckcore.service import DeckCoreService


class Bus:
    def publish(self, *a, **k):
        pass


class _Player:
    """Ersatz fuer mpv: meldet Laden und Fortschritt, spielt nichts ab."""
    started: list = []

    def __init__(self, mpv, pipe, on_event):
        self._on, self._alive, self.pipe = on_event, True, pipe

    def start(self, file, audio_device="", volume=None):
        _Player.started.append((self.pipe, file))
        self._on({"event": "loaded"})
        self._on({"event": "progress", "position": 1.0, "duration": 200.0})

    def stop(self):
        self._alive = False

    def pause(self, flag):
        return True

    def set_volume(self, v):
        return True

    def alive(self):
        return self._alive


PAGE = {"label": "", "icon": "", "layout": {}, "categories": [], "mode": "categories", "close_on_action": True}


def _music(root: Path, cover: bytes, extra: str = "") -> Path:
    """Ordner mit gleichnamigem Titel ``same/Song.wav`` und eigenem Cover daneben."""
    d = root / "same"
    d.mkdir(parents=True, exist_ok=True)
    (d / "Song.wav").write_bytes(b"RIFF")
    (d / "Song.png").write_bytes(cover)
    if extra:
        (d / f"{extra}.wav").write_bytes(b"RIFF")
    return root


def _boot(rt: Path, music_a: Path, *, listener=None) -> DeckCoreService:
    """Wie ``start()``: erste Jukebox anmelden, Art registrieren, Instanzen herstellen, ableiten."""
    svc = DeckCoreService(Bus(), runtime_dir=rt, default_buttons=[])
    lib = _jb.Jukebox(rt, mpv_resolver=lambda p: "", run_actions=lambda a, c: {}, publish=None,
                      player_factory=_Player)
    if "page" not in (lib.config() or {}):
        lib.set_config(library_dir=str(music_a), label="Jukebox", icon="🎵", deck_id="jukebox",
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
    if listener is not None:
        svc.add_plugin_instance_listener(listener)
    svc._restore_plugin_instances()
    svc.prepare_generated()
    # Erster Waechter-Takt: jede Mediathek liest ihren Ordner einmal ein und leitet ab.
    for e in list(svc._libraries.values()):
        svc._library_populate(e, str((e["get"]().config() or {}).get("deck_id") or ""), rescan=True)
    return svc


def _buttons(svc, prefix):
    return {b["id"]: b for b in svc._buttons if str(b.get("id") or "").startswith(prefix)}


def _track_button(svc, prefix):
    return next(b for b in _buttons(svc, prefix).values() if (b.get("action") or {}).get("mode") == "toggle")


def _opener(bid, instance):
    return {"id": bid, "label": "Bett", "action": {"type": "plugin_page", "plugin": "jukebox", "instance": instance},
            "monitor": {"type": "none"}, "states": [], "default": {"icon": "🛏"}}


def _settle(pred, timeout=2.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


def test_new_instance_has_its_own_folder_page_keys_and_covers_and_survives_a_restart(tmp_path):
    rt = tmp_path / "rt"
    a, b = _music(tmp_path / "a", b"COVER-A"), _music(tmp_path / "b", b"COVER-B")
    svc = _boot(rt, a)
    first_keys = sorted(_buttons(svc, "jb_"))
    res = svc.create_plugin_instance("jukebox", library_dir=str(b))
    assert res["ok"], res
    key, did = res["key"], res["deck"]
    assert key.startswith("jukebox_") and did == f"plugin_{key}" and res["label"] == "Jukebox 2"
    rec = svc._plugin_instances[key]
    assert rec["prefix"].startswith("jbi") and not rec["prefix"].startswith("jb_") and rec["bound"] is False
    # Eigener Laufzeitordner, Technik von der ersten Instanz, eigener Ordner
    cfg = json.loads((rt / key / "config.json").read_text(encoding="utf-8"))
    assert cfg["library_dir"] == str(b) and cfg["audio_device"] == "Music (Test)" and cfg["search_slots"] == 4
    # Eigene Seite, eigene Tasten mit Instanz-Bindung; die erste Jukebox bleibt unberuehrt
    assert svc._deck(did)["plugin"] == key
    tb = _track_button(svc, rec["prefix"])
    assert tb["action"]["library"] == key and tb["monitor"]["library"] == key
    assert tb["long_action"]["library"] == key
    assert sorted(_buttons(svc, "jb_")) == first_keys
    assert "library" not in _track_button(svc, "jb_")["action"]
    # Gleichnamiger Titel, verschiedene Cover: jede Instanz liefert ihr eigenes
    tid = tb["action"]["track"]
    assert tid == _track_button(svc, "jb_")["action"]["track"]
    assert svc.library_cover(key, tid).read_bytes() == b"COVER-B"
    assert svc.library_cover("jukebox", tid).read_bytes() == b"COVER-A"
    assert f"/api/streamdeck/library/{key}/cover/" in (tb["default"].get("image") or "")
    # Editor sieht beide Instanzen; die angelegte ist als solche markiert
    spec = svc.plugins()[0]
    assert spec["can_create"] and [i["id"] for i in spec["instances"]] == ["jukebox", key]
    assert [i["created"] for i in spec["instances"]] == [False, True]
    # Neustart: dieselbe Instanz, dieselbe Seite, dieselben Tasten
    svc2 = _boot(rt, a)
    assert key in svc2._libraries and svc2._deck(did)["plugin"] == key
    assert sorted(_buttons(svc2, rec["prefix"])) == sorted(_buttons(svc, rec["prefix"]))
    assert sorted(_buttons(svc2, "jb_")) == first_keys


def test_play_stop_monitor_and_search_reach_the_right_instance(tmp_path):
    rt = tmp_path / "rt"
    a, b = _music(tmp_path / "a", b"A"), _music(tmp_path / "b", b"B")
    svc = _boot(rt, a)
    key = svc.create_plugin_instance("jukebox", library_dir=str(b))["key"]
    prefix = svc._plugin_instances[key]["prefix"]
    second = svc._libraries[key]["get"]()
    tb = _track_button(svc, prefix)
    res = svc._act_jukebox(tb["action"], tb)
    assert res["success"], res
    assert _settle(lambda: second.status().get("state") == "playing")
    assert svc.jukebox().status().get("state") in ("idle", None)
    assert str(svc._mon_jukebox_state(tb["monitor"], tb)).startswith("playing")
    first_tb = _track_button(svc, "jb_")
    assert svc._mon_jukebox_state(first_tb["monitor"], first_tb) == "idle"
    stop = _buttons(svc, prefix)[prefix + "stop"]
    assert svc._act_jukebox(stop["action"], stop)["success"]
    assert _settle(lambda: svc._mon_jukebox_state(tb["monitor"], tb) == "idle")
    # Suche je Instanz: Treffer der zweiten, die erste bleibt leer
    hits = svc.library_search(key, "", "Song")
    assert hits["total"] == 1
    assert svc.library_search_state(key)["q"] == "Song"
    assert not svc.library_search_state("jukebox").get("q")
    # Unbekannte Instanz: abgelehnt statt still auf die erste ausgewichen
    bad = svc._act_jukebox({"type": "jukebox", "mode": "toggle", "track": tb["action"]["track"],
                            "library": "jukebox_weg"}, tb)
    assert not bad["success"]
    assert svc.jukebox().status().get("state") in ("idle", None)


def test_deleting_the_last_button_ends_player_watcher_page_and_keys(tmp_path):
    rt = tmp_path / "rt"
    a, b = _music(tmp_path / "a", b"A"), _music(tmp_path / "b", b"B")
    events = []
    svc = _boot(rt, a, listener=lambda e, k, lib: events.append((e, k)))
    key = svc.create_plugin_instance("jukebox", library_dir=str(b))["key"]
    rec = dict(svc._plugin_instances[key])
    second = svc._libraries[key]["get"]()
    svc.upsert_button(_opener("open_bett", key), place_on_deck="main")
    saved = json.loads((rt / "plugin_instances.json").read_text(encoding="utf-8"))
    assert saved["instances"][0]["bound"] is True
    tb = _track_button(svc, rec["prefix"])
    svc._act_jukebox(tb["action"], tb)
    assert _settle(lambda: second.status().get("state") == "playing")
    svc.delete_button("open_bett")
    assert key not in svc._libraries and key not in svc._plugin_instances
    assert second.status().get("state") not in ("playing", "starting", "preparing")
    assert svc._deck(f"plugin_{key}") is None and not _buttons(svc, rec["prefix"])
    assert rec["prefix"] not in svc._generated_prefixes
    assert json.loads((rt / "plugin_instances.json").read_text(encoding="utf-8")) == {"instances": []}
    assert ("created", key) in events and events[-1] == ("removed", key)
    assert (rt / key / "config.json").exists() and (b / "same" / "Song.wav").exists()   # Daten bleiben
    # Ein spaeter Abgleich (laufender Waechter-Takt) legt nichts mehr an
    assert svc.populate_library(second, f"plugin_{key}", prefix=rec["prefix"])["reason"] == "retired"
    assert not _buttons(svc, rec["prefix"])
    # Neustart: bleibt beendet
    svc2 = _boot(rt, a)
    assert key not in svc2._libraries and svc2._deck(f"plugin_{key}") is None


def test_rebinding_the_last_button_ends_the_instance(tmp_path):
    rt = tmp_path / "rt"
    a, b = _music(tmp_path / "a", b"A"), _music(tmp_path / "b", b"B")
    svc = _boot(rt, a)
    key = svc.create_plugin_instance("jukebox", library_dir=str(b))["key"]
    svc.upsert_button(_opener("open_bett", key))
    assert key in svc._libraries
    svc.upsert_button(_opener("open_bett", "jukebox"))
    assert key not in svc._libraries


def test_unbound_instance_and_a_second_opener_keep_it_alive(tmp_path):
    rt = tmp_path / "rt"
    a, b = _music(tmp_path / "a", b"A"), _music(tmp_path / "b", b"B")
    svc = _boot(rt, a)
    key = svc.create_plugin_instance("jukebox", library_dir=str(b))["key"]
    # Noch kein Button gespeichert (Editor waehlt gerade den Ordner): andere Aenderungen beenden sie nicht
    svc.upsert_button({"id": "x", "label": "x", "action": {"type": "none"}, "monitor": {"type": "none"},
                       "states": [], "default": {}})
    assert key in svc._libraries
    svc.upsert_button(_opener("open_bett", key))
    svc.upsert_button(_opener("open_bett_2", key))
    svc.delete_button("open_bett")
    assert key in svc._libraries                     # zweiter Oeffner haelt sie
    assert svc.remove_plugin_instance(key)["reason"] == "in_use"
    svc.delete_button("open_bett_2")
    assert key not in svc._libraries


def test_new_file_after_restart_and_the_first_instance_is_unchanged(tmp_path):
    rt = tmp_path / "rt"
    a, b = _music(tmp_path / "a", b"A"), _music(tmp_path / "b", b"B")
    svc = _boot(rt, a)
    key = svc.create_plugin_instance("jukebox", library_dir=str(b))["key"]
    prefix = svc._plugin_instances[key]["prefix"]
    svc.upsert_button(_opener("open_bett", key))
    first = sorted(_buttons(svc, "jb_"))
    before = sorted(_buttons(svc, prefix))
    _music(b, b"B", extra="Neu")
    svc2 = _boot(rt, a)
    after = sorted(_buttons(svc2, prefix))
    assert len(after) == len(before) + 1
    assert any(bid.endswith("neu") for bid in after)
    assert sorted(_buttons(svc2, "jb_")) == first


def test_creation_is_refused_for_unknown_kinds_missing_folders_and_an_unreadable_record_file(tmp_path):
    rt = tmp_path / "rt"
    a = _music(tmp_path / "a", b"A")
    svc = _boot(rt, a)
    assert svc.create_plugin_instance("videobox")["reason"] == "unknown_kind"
    assert svc.create_plugin_instance("jukebox", library_dir=str(tmp_path / "fehlt"))["reason"] == "library_dir_missing"
    (rt / "plugin_instances.json").write_text("{kaputt", encoding="utf-8")
    svc2 = _boot(rt, a)
    assert svc2.create_plugin_instance("jukebox")["reason"] == "instances_unreadable"
    assert (rt / "plugin_instances.json").read_text(encoding="utf-8") == "{kaputt"   # unberuehrt
