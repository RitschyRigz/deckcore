"""Weitere Plugin-Instanzen (Strang deck-plugins-20261207-01, Bauabschnitt 2, Modell 6).

Vertrag: Ein Plugin-Button kann eine neue Instanz seiner Art bekommen (z. B. eine zweite Jukebox
auf einem anderen Ordner). Die Instanz hat eine stabile Kennung; daran haengen Laufzeitordner,
Seite, Tastenpraefix, Suche, Monitor und Cover-Route. Sie entsteht beim Start vor der
Seitenableitung. Wird der letzte Button, der sie oeffnet, geloescht oder umgebunden, endet sie:
Player und Ordnerwaechter hoeren auf, Seite und Tasten verschwinden, Ordner und Dateien bleiben.
"""
from __future__ import annotations

import json
import threading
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
    # Neustart: dieselbe Instanz, dieselbe Seite, dieselben Tasten (ein gespeicherter Button oeffnet
    # sie; ein Entwurf ohne Oeffner ueberlebt keinen Neustart, siehe F17-Test)
    svc.upsert_button(_opener("open_bett", key))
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


# ── Nachbau Codex R8 ─────────────────────────────────────────────────────────────────────────


def test_f03_a_press_accepted_before_the_end_never_starts_a_player_afterwards(tmp_path):
    """Druck haengt noch im Anlauf (Geraetesuche/Pegel-Haken), der letzte Oeffner wird geloescht:
    nach dem Ende darf kein Player mehr starten."""
    rt = tmp_path / "rt"
    a, b = _music(tmp_path / "a", b"A"), _music(tmp_path / "b", b"B")
    svc = _boot(rt, a)
    key = svc.create_plugin_instance("jukebox", library_dir=str(b))["key"]
    svc.upsert_button(_opener("open_bett", key))
    second = svc._libraries[key]["get"]()
    entered, gate, out = threading.Event(), threading.Event(), []

    def _stalled_base(track, style, rid):   # steht fuer den Anlauf ausserhalb der Start-Sperre
        entered.set()
        gate.wait(5)
        return None

    second.base_volume_for = _stalled_base
    _Player.started.clear()
    tb = _track_button(svc, svc._plugin_instances[key]["prefix"])
    th = threading.Thread(target=lambda: out.append(svc._act_jukebox(tb["action"], tb)))
    th.start()
    assert entered.wait(5)
    res = svc.delete_button("open_bett")
    assert key not in svc._libraries and "plugin_instance_errors" not in res
    gate.set()
    th.join(5)
    assert not th.is_alive()
    assert _Player.started == []                                   # kein Player nach dem Ende
    assert second.status().get("state") not in ("starting", "playing", "preparing")
    assert out and out[0]["success"] is False
    assert second.play(tb["action"]["track"])["reason"] == "closed"   # auch spaeter nicht


def test_f15_bind_write_failure_is_reported_retried_and_reconciled_on_restart(tmp_path):
    rt = tmp_path / "rt"
    a, b = _music(tmp_path / "a", b"A"), _music(tmp_path / "b", b"B")
    svc = _boot(rt, a)
    key = svc.create_plugin_instance("jukebox", library_dir=str(b))["key"]
    real = svc._write_plugin_instance_records
    svc._write_plugin_instance_records = lambda: False
    res = svc.upsert_button(_opener("open_bett", key))
    assert res["plugin_instance_errors"] == [{"key": key, "reason": "bind_not_written"}]
    assert "plugin_instance_errors" not in next(x for x in svc._buttons if x["id"] == "open_bett")
    disk = json.loads((rt / "plugin_instances.json").read_text(encoding="utf-8"))
    assert disk["instances"][0]["bound"] is False                  # Platte hinkt
    # Zweiter Start: der Abgleich bindet ueber den gespeicherten Oeffner
    svc2 = _boot(rt, a)
    assert key in svc2._libraries and svc2._plugin_instances[key]["bound"] is True
    disk = json.loads((rt / "plugin_instances.json").read_text(encoding="utf-8"))
    assert disk["instances"][0]["bound"] is True
    # Wiederholbar im laufenden Betrieb: die naechste Button-Aenderung schreibt erneut
    svc._write_plugin_instance_records = real
    assert "plugin_instance_errors" not in svc.upsert_button(_opener("x", "jukebox"))
    assert svc._plugin_instances_dirty is False


def test_f15_end_write_failure_is_reported_and_the_instance_does_not_come_back(tmp_path):
    rt = tmp_path / "rt"
    a, b = _music(tmp_path / "a", b"A"), _music(tmp_path / "b", b"B")
    svc = _boot(rt, a)
    key = svc.create_plugin_instance("jukebox", library_dir=str(b))["key"]
    did = f"plugin_{key}"
    svc.upsert_button(_opener("open_bett", key))
    svc._write_plugin_instance_records = lambda: False
    res = svc.delete_button("open_bett")
    assert res["plugin_instance_errors"] == [{"key": key, "reason": "instances_not_written"}]
    assert key not in svc._libraries                               # beendet, spielt nicht weiter
    disk = json.loads((rt / "plugin_instances.json").read_text(encoding="utf-8"))
    assert [r["id"] for r in disk["instances"]] == [key]           # Platte hinkt
    # Zweiter Start: gebundener Datensatz ohne Oeffner kommt nicht wieder, Platte wird nachgezogen
    svc2 = _boot(rt, a)
    assert key not in svc2._libraries and svc2._deck(did) is None
    assert json.loads((rt / "plugin_instances.json").read_text(encoding="utf-8")) == {"instances": []}
    # DELETE-Route (Editor) meldet den Schreibfehler ebenfalls
    k2 = svc2.create_plugin_instance("jukebox", library_dir=str(b))["key"]
    svc2._write_plugin_instance_records = lambda: False
    gone = svc2.remove_plugin_instance(k2)
    assert gone["written"] is False and gone["warning"] == "instances_not_written"


def test_f16_a_missing_named_instance_never_falls_back_to_the_first(tmp_path):
    rt = tmp_path / "rt"
    a, b = _music(tmp_path / "a", b"A"), _music(tmp_path / "b", b"B")
    svc = _boot(rt, a)
    key = svc.create_plugin_instance("jukebox", library_dir=str(b))["key"]
    svc.upsert_button(_opener("open_bett", key))
    svc.upsert_button({"id": "open_juke", "label": "J", "action": {"type": "plugin_page", "plugin": "jukebox"},
                       "monitor": {"type": "none"}, "states": [], "default": {}})
    good = (rt / "plugin_instances.json").read_text(encoding="utf-8")
    (rt / "plugin_instances.json").write_text("{kaputt", encoding="utf-8")
    svc2 = _boot(rt, a)
    reg = {x["id"]: x for x in svc2.registry()["buttons"]}
    bett = reg["open_bett"]["action"]
    assert bett["deck"] == "" and bett["unavailable"] == "Instanz nicht verfügbar"
    press = svc2._act_plugin_page(bett, reg["open_bett"])
    assert press == {"success": False, "message": "Instanz nicht verfügbar"}
    # Ohne Instanzangabe: weiterhin die erste ihrer Art
    assert reg["open_juke"]["action"]["deck"] == "jukebox" and "unavailable" not in reg["open_juke"]["action"]
    # Wiederhergestellt: derselbe Button oeffnet wieder seine eigene Seite
    (rt / "plugin_instances.json").write_text(good, encoding="utf-8")
    svc3 = _boot(rt, a)
    bett3 = {x["id"]: x for x in svc3.registry()["buttons"]}["open_bett"]["action"]
    assert bett3["deck"] == f"plugin_{key}" and "unavailable" not in bett3


def test_f17_a_discarded_draft_is_removed_and_does_not_survive_a_restart(tmp_path):
    rt = tmp_path / "rt"
    a, b = _music(tmp_path / "a", b"A"), _music(tmp_path / "b", b"B")
    svc = _boot(rt, a)
    # Abbrechen im Editor: DELETE auf den Entwurf
    draft = svc.create_plugin_instance("jukebox", library_dir=str(b))["key"]
    assert svc.remove_plugin_instance(draft)["ok"]
    assert draft not in svc._libraries
    # Gegenfall: ein Entwurf, den inzwischen ein gespeicherter Button oeffnet, bleibt (in_use)
    kept = svc.create_plugin_instance("jukebox", library_dir=str(b))["key"]
    svc.upsert_button(_opener("open_bett", kept))
    assert svc.remove_plugin_instance(kept)["reason"] == "in_use"
    # Entwurf ohne Abbrechen (Tab zu, Absturz): der Neustart meldet ihn nicht wieder an
    stale = svc.create_plugin_instance("jukebox", library_dir=str(b))["key"]
    svc2 = _boot(rt, a)
    assert stale not in svc2._libraries and draft not in svc2._libraries
    assert kept in svc2._libraries
    ids = [r["id"] for r in json.loads((rt / "plugin_instances.json").read_text(encoding="utf-8"))["instances"]]
    assert ids == [kept]
    assert [i["id"] for i in svc2.plugins()[0]["instances"]] == ["jukebox", kept]


def test_f15_a_one_time_unreadable_button_file_costs_neither_buttons_nor_instances(tmp_path):
    """Codex R9 F15: einmaliger Lesefehler, zwei Starts — Oeffner und Instanz bleiben."""
    rt = tmp_path / "rt"
    a, b = _music(tmp_path / "a", b"A"), _music(tmp_path / "b", b"B")
    svc = _boot(rt, a)
    key = svc.create_plugin_instance("jukebox", library_dir=str(b))["key"]
    svc.upsert_button(_opener("open_bett", key))
    bf = rt / "streamdeck_buttons.json"
    good = bf.read_text(encoding="utf-8")
    bf.write_text("{kaputt", encoding="utf-8")                     # erster Start: Lesefehler
    svc2 = _boot(rt, a)
    assert key in svc2._libraries                                  # Abgleich aus, nichts verworfen
    # Codex R10: Speichern/Loeschen werden VOR der Aenderung abgelehnt, mit klarer Meldung
    pool_before = [dict(x) for x in svc2._buttons]
    new_opener = _opener("open_neu", key)
    for attempt in (lambda: svc2.upsert_button(new_opener), lambda: svc2.delete_button("open_bett")):
        try:
            attempt()
            raise AssertionError("nicht abgelehnt")
        except ValueError as e:
            assert "nach dem Neustart erneut speichern" in str(e)
    assert svc2._buttons == pool_before                            # Pool unveraendert
    assert "nach dem Neustart" in svc2.registry()["buttons_unreadable"]
    assert bf.read_text(encoding="utf-8") == "{kaputt"              # nie mit dem Ersatzstand ueberschrieben
    backups = list((rt / "streamdeck_backups").glob("unreadable_*.json"))
    assert backups and backups[0].read_text(encoding="utf-8") == "{kaputt"
    ids = [r["id"] for r in json.loads((rt / "plugin_instances.json").read_text(encoding="utf-8"))["instances"]]
    assert ids == [key]
    bf.write_text(good, encoding="utf-8")                          # Lesefehler war einmalig
    svc3 = _boot(rt, a)                                            # zweiter Start: alles da
    assert any(x["id"] == "open_bett" for x in svc3._buttons)
    assert key in svc3._libraries and svc3._plugin_instances[key]["bound"] is True
    ids = [r["id"] for r in json.loads((rt / "plugin_instances.json").read_text(encoding="utf-8"))["instances"]]
    assert ids == [key]
    assert svc3.registry()["buttons_unreadable"] == ""
    svc3.upsert_button(new_opener)                                 # nach dem Neustart wieder dauerhaft
    saved = json.loads(bf.read_text(encoding="utf-8"))
    assert {"open_bett", "open_neu"} <= {x["id"] for x in saved["buttons"]}


def test_f15_both_routes_report_the_refusal_to_the_editor(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from deckcore.api import build_streamdeck_router
    rt = tmp_path / "rt"
    a = _music(tmp_path / "a", b"A")
    svc = _boot(rt, a)
    svc.upsert_button({"id": "k", "label": "k", "action": {"type": "none"}, "monitor": {"type": "none"},
                       "states": [], "default": {}})
    (rt / "streamdeck_buttons.json").write_text("{kaputt", encoding="utf-8")
    svc2 = _boot(rt, a)
    app = FastAPI()
    app.include_router(build_streamdeck_router(lambda request: svc2))
    c = TestClient(app)
    r = c.post("/api/streamdeck/buttons", json={"id": "n", "label": "n", "action": {"type": "none"}})
    assert r.status_code == 400 and "nach dem Neustart" in r.json()["detail"]
    r = c.delete("/api/streamdeck/buttons/k")
    assert r.status_code == 409 and "nach dem Neustart" in r.json()["detail"]


def test_f15_restoring_a_backup_may_replace_an_unreadable_button_file(tmp_path):
    rt = tmp_path / "rt"
    a = _music(tmp_path / "a", b"A")
    svc = _boot(rt, a)
    svc.upsert_button({"id": "keep_me", "label": "k", "action": {"type": "none"}, "monitor": {"type": "none"},
                       "states": [], "default": {}})
    backup = svc.export_state()
    (rt / "streamdeck_buttons.json").write_text("{kaputt", encoding="utf-8")
    svc2 = _boot(rt, a)
    assert svc2.import_state(backup)["ok"]                         # bewusstes Zurueckspielen schreibt
    saved = json.loads((rt / "streamdeck_buttons.json").read_text(encoding="utf-8"))
    assert any(x["id"] == "keep_me" for x in saved["buttons"])


def test_f18_a_track_started_under_a_holder_begins_ducked_and_returns_on_release(tmp_path):
    rt = tmp_path / "rt"
    vols = []

    class _VolPlayer(_Player):
        def start(self, file, audio_device="", volume=None):
            vols.append(("start", volume))
            super().start(file, audio_device, volume)

        def set_volume(self, v):
            vols.append(("set", v))
            return True

    music = tmp_path / "m" / "same"
    music.mkdir(parents=True)
    (music / "A.wav").write_bytes(b"RIFF")
    (music / "B.wav").write_bytes(b"RIFF")
    lib = _jb.Jukebox(rt, mpv_resolver=lambda p: "", run_actions=lambda a, c: {}, publish=None,
                      subdir="jukebox_test", player_factory=_VolPlayer)
    lib.set_config(library_dir=str(tmp_path / "m"), volume=80)
    held = {"level": None}
    lib.held_duck_level = lambda: held["level"]
    ids = {t["title"]: t["id"] for t in lib.library()}
    assert lib.play(ids["A"])["ok"]
    assert vols[-1] == ("start", 80)
    # Alert senkt A (Halter 0.25), dann Wechsel zu B waehrend des Alerts
    held["level"] = 0.25
    assert lib.duck(0.25)["ok"]
    assert lib.play(ids["B"])["ok"]
    st = lib.status()
    assert st["ducked"] is True and st["duck_level"] == 0.25
    assert [v for v in vols if v[0] == "start"][-1] == ("start", 20.0)   # 80 * 0.25, nicht laut
    # Alert vorbei: Halter laesst los, B kehrt zum Grundpegel zurueck
    held["level"] = None
    assert lib.duck(None)["ok"]
    assert _settle(lambda: vols[-1] == ("set", 80.0))
    assert lib.status()["ducked"] is False
    # Ohne Halter startet ein Titel normal
    assert lib.play(ids["A"])["ok"] and [v for v in vols if v[0] == "start"][-1] == ("start", 80)
    lib.stop()


def test_f18_a_holder_released_right_at_the_player_start_is_caught_up(tmp_path):
    """Codex R9 F18: Alert endet zwischen dem Lesen des Halters und dem Prozessstart."""
    rt = tmp_path / "rt"
    vols = []

    class _VolPlayer(_Player):
        def start(self, file, audio_device="", volume=None):
            vols.append(("start", volume))
            super().start(file, audio_device, volume)

        def set_volume(self, v):
            vols.append(("set", v))
            return True

    music = tmp_path / "m" / "same"
    music.mkdir(parents=True)
    (music / "B.wav").write_bytes(b"RIFF")
    lib = _jb.Jukebox(rt, mpv_resolver=lambda p: "", run_actions=lambda a, c: {}, publish=None,
                      subdir="jukebox_test", player_factory=_VolPlayer)
    lib.set_config(library_dir=str(tmp_path / "m"), volume=80)
    reads = iter([0.25])                                            # erstes Lesen: Halter da, danach frei
    lib.held_duck_level = lambda: next(reads, None)
    assert lib.play(lib.library()[0]["id"])["ok"]
    assert vols[0] == ("start", 20.0)
    assert _settle(lambda: vols[-1] == ("set", 80.0))               # auf den Grundpegel nachgezogen
    assert lib.status()["ducked"] is False and lib.status()["duck_level"] is None
    lib.stop()
