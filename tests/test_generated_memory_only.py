"""Erzeugte Tasten leben nur im Speicher (Richard 06.12.2026, Strang mediathek-tasten-virtuell).

Vertrag: Mediathek- und Seiten-Tasten werden nach dem Laden aus ihrem Erzeuger abgeleitet und nie
in ``streamdeck_buttons.json`` geschrieben; die Abschnitte der Decks bleiben gespeichert. Erster
und zweiter Start liefern dieselbe gruppierte Deck-Sicht, auch wenn sich zwei Mediatheken ein Deck
und einen Abschnitt teilen (Codex R1 F02).
"""
from __future__ import annotations

import functools
import json

from deckcore.service import DeckCoreService


class Bus:
    def publish(self, *a, **k):
        pass


class FakeLib:
    def __init__(self, tracks, styles, cfg):
        self.tracks, self._styles, self.cfg = list(tracks), dict(styles), dict(cfg)

    def library(self, refresh=True):
        return list(self.tracks)

    def styles(self):
        return dict(self._styles)

    def config(self):
        return dict(self.cfg)

    def set_config(self, **kw):
        self.cfg.update(kw)


def _track(tid, style, mtime):
    return {"id": tid, "title": tid, "style": style, "rel": f"{style}/{tid}.wav", "mtime": mtime}


def _libs():
    a = FakeLib([_track("a1", "shared", 3), _track("a2", "own_a", 2)],
                {"shared": {"label": "Gemeinsam"}, "own_a": {"label": "Nur A"}},
                {"label": "A", "icon": "🅰", "deck_id": "geteilt"})
    b = FakeLib([_track("b1", "shared", 5), _track("b2", "own_b", 4)],
                {"shared": {"label": "Gemeinsam"}, "own_b": {"label": "Nur B"}},
                {"label": "B", "icon": "🅱", "deck_id": "geteilt"})
    return a, b


def _service(rt, a, b, *, order=("lib_a", "lib_b")):
    svc = DeckCoreService(Bus(), runtime_dir=rt, default_buttons=[])
    if svc._deck("geteilt") is None:
        svc._decks.append(svc._fresh_deck("geteilt", "Geteilt", "🗂"))
    if svc._deck("eigen") is None:
        svc._decks.append(svc._fresh_deck("eigen", "Eigen", "⭐"))
    spec = {"lib_a": (a, "ta_", "_ta"), "lib_b": (b, "tb_", "_tb")}
    for key in order:
        lib, prefix, meta = spec[key]
        pop = functools.partial(svc.populate_library, lib, prefix=prefix, meta_prefix=meta,
                                action_type="jukebox", monitor_type="jukebox_state")
        svc.register_library(key, (lambda l=lib: l), pop, prefix=prefix, meta_prefix=meta,
                             action_type="jukebox", monitor_type="jukebox_state")
    return svc


def _grouped(deck):
    cats = list(deck.get("categories") or [])
    by = {c: [] for c in cats}
    for it in deck.get("items") or []:
        if it.get("category") in by:
            by[it["category"]].append(it["button"])
    return [(c, by[c]) for c in cats if by[c]]


def test_first_and_second_start_show_the_same_deck_and_the_file_stays_slim(tmp_path):
    a, b = _libs()
    rt = tmp_path / "rt"
    svc = _service(rt, a, b)
    svc.upsert_button({"id": "mein_knopf", "label": "Mein Knopf", "action": {"type": "none"}})
    out = svc.prepare_generated()
    assert out == {"lib_a": "ok", "lib_b": "ok"}
    first = _grouped(svc._deck("geteilt"))
    shared = dict(first)["Gemeinsam"]
    # Erst angemeldete Mediathek zuerst im geteilten Abschnitt (wie beim Erstabgleich).
    assert shared.index("ta_a1") < shared.index("tb_b1")
    disk = json.loads((rt / "streamdeck_buttons.json").read_text(encoding="utf-8"))
    assert [x["id"] for x in disk["buttons"]] == ["mein_knopf"]
    deck_on_disk = next(d for d in disk["decks"] if d["id"] == "geteilt")
    assert deck_on_disk["items"] == [] and "Gemeinsam" in deck_on_disk["categories"]
    again = _service(rt, a, b)
    assert not any(x["id"].startswith(("ta_", "tb_")) for x in again._buttons)   # vor der Ableitung
    again.prepare_generated()
    assert _grouped(again._deck("geteilt")) == first
    assert {x["id"] for x in again._buttons} == {x["id"] for x in svc._buttons}


def test_resync_in_either_order_keeps_the_shared_section(tmp_path):
    a, b = _libs()
    svc = _service(tmp_path / "rt", a, b)
    svc.prepare_generated()
    before = _grouped(svc._deck("geteilt"))
    for key in ("lib_b", "lib_a", "lib_a", "lib_b"):
        e = svc._libraries[key]
        svc._library_populate(e, "geteilt", rescan=False)
        assert _grouped(svc._deck("geteilt")) == before


def test_old_file_with_saved_generated_buttons_is_cleaned_after_derivation(tmp_path):
    a, b = _libs()
    rt = tmp_path / "rt"
    rt.mkdir()
    (rt / "streamdeck_buttons.json").write_text(json.dumps({
        "buttons": [{"id": "ta_a1", "label": "alt"}, {"id": "ta_weg", "label": "weg"},
                    {"id": "mein_knopf", "label": "Mein Knopf"}],
        "decks": [{"id": "geteilt", "label": "Geteilt", "categories": ["Gemeinsam"],
                   "items": [{"button": "ta_weg"}, {"button": "ta_a1"}]}],
        "removed": ["ta_a2", "tb_b2", "default_x"]}), encoding="utf-8")
    svc = _service(rt, a, b)
    # Anmeldung verwirft gemerkte Abwahlen erzeugter Tasten (Neueste regelt das Ausblenden).
    assert svc._removed == {"default_x"}
    svc.prepare_generated()
    ids = {x["id"] for x in svc._buttons}
    assert {"ta_a1", "ta_a2", "tb_b2", "mein_knopf"} <= ids and "ta_weg" not in ids
    disk = json.loads((rt / "streamdeck_buttons.json").read_text(encoding="utf-8"))
    assert [x["id"] for x in disk["buttons"]] == ["mein_knopf"] and disk["removed"] == ["default_x"]


def test_library_without_catalog_keeps_its_saved_buttons_until_it_derives(tmp_path):
    a, b = _libs()
    rt = tmp_path / "rt"
    rt.mkdir()
    (rt / "streamdeck_buttons.json").write_text(json.dumps({
        "buttons": [{"id": "ta_a1", "label": "gespeichert"}],
        "decks": [{"id": "geteilt", "label": "Geteilt", "categories": [], "items": [{"button": "ta_a1"}]}]}),
        encoding="utf-8")
    a.has_catalog = lambda: False          # kein vorbereiteter Stand: rescan=False leitet nichts ab
    svc = _service(rt, a, b)
    out = svc.prepare_generated()
    assert out["lib_a"] == "catalog_not_loaded"
    disk = json.loads((rt / "streamdeck_buttons.json").read_text(encoding="utf-8"))
    assert [x["id"] for x in disk["buttons"]] == ["ta_a1"]
    assert [i["button"] for i in next(d for d in disk["decks"] if d["id"] == "geteilt")["items"]] == ["ta_a1"]


def test_library_without_deck_creates_nothing(tmp_path):
    a, b = _libs()
    a.cfg["deck_id"] = ""
    svc = _service(tmp_path / "rt", a, b)
    out = svc.prepare_generated()
    assert out["lib_a"] == "no_deck"
    assert not any(x["id"].startswith("ta_") for x in svc._buttons)
    assert any(x["id"].startswith("tb_") for x in svc._buttons)


def test_deleting_a_generated_button_is_not_remembered(tmp_path):
    a, b = _libs()
    svc = _service(tmp_path / "rt", a, b)
    svc.prepare_generated()
    svc.delete_button("ta_a1")
    assert "ta_a1" not in svc._removed
    svc.upsert_button({"id": "mein_knopf", "label": "x", "action": {"type": "none"}})
    svc.delete_button("mein_knopf")
    assert "mein_knopf" in svc._removed       # eigene Tasten merkt der Kern wie bisher


def test_registry_marks_generated_buttons_and_export_matches_the_file(tmp_path):
    a, b = _libs()
    svc = _service(tmp_path / "rt", a, b)
    svc.prepare_generated()
    reg = {x["id"]: x for x in svc.registry()["buttons"]}
    assert reg["ta_a1"]["generated"] == "lib_a" and reg["tb_b1"]["generated"] == "lib_b"
    exported = svc.export_state()
    assert not any(x["id"].startswith(("ta_", "tb_")) for x in exported["buttons"])


def test_generated_page_is_built_by_the_readiness_step_and_never_saved(tmp_path):
    a, b = _libs()
    svc = _service(tmp_path / "rt", a, b)
    svc._decks.append(svc._fresh_deck("seite", "Seite", "🚀"))

    def build():
        return svc.replace_generated_page("seite", "pg_", [
            {"category": "", "placement": "toolbar",
             "button": {"id": "pg_refresh", "label": "Neu laden", "action": {"type": "none"}}}])

    svc.register_generated_page("seite_key", "pg_", build)
    out = svc.prepare_generated()
    assert out["seite_key"] == "ok"
    assert [i["button"] for i in svc._deck("seite")["items"]] == ["pg_refresh"]
    disk = json.loads((tmp_path / "rt" / "streamdeck_buttons.json").read_text(encoding="utf-8"))
    assert not any(x["id"].startswith("pg_") for x in disk["buttons"])
    assert svc.registry()["buttons"] and svc._generated_owner("pg_refresh") == "seite_key"


def test_library_card_reads_writes_and_rederives(tmp_path):
    a, b = _libs()
    a.cfg["all_button"] = False
    svc = _service(tmp_path / "rt", a, b)
    svc.prepare_generated()
    card = svc.library_card("lib_a")
    assert card["ok"] and card["fields"][-1] == "all_button" and card["values"]["search_slots"] == 0
    assert "all_button" not in svc.library_card("lib_b")["fields"]
    res = svc.set_library_card("lib_a", {"search_slots": 2, "deck_view": "newest_favorites"})
    assert res["ok"] and a.cfg["search_slots"] == 2 and a.cfg["deck_view"] == "newest_favorites"
    assert "ta_find_slot_2" in {x["id"] for x in svc._buttons}
    assert not any(x["id"].startswith("tb_find_slot") for x in svc._buttons)   # andere Mediathek unberuehrt
    assert svc.set_library_card("lib_b", {"all_button": True})["reason"].startswith("unknown_fields")
    assert svc.set_library_card("lib_a", {"category_pick": "zaubern"})["reason"].startswith("invalid_value")
    assert svc.library_card("gibt_es_nicht")["reason"] == "unknown_library"


def test_start_returns_with_resolved_visuals_and_watchers_after(tmp_path):
    """Codex R4 F01: ``start()`` kehrt erst zurueck, wenn der Anzeige-Cache die erzeugten Tasten
    traegt; die Ordnerwaechter laufen erst danach."""
    import asyncio
    a, b = _libs()
    svc = _service(tmp_path / "rt", a, b)
    seen = {}

    async def run():
        orig = svc._library_watch_loop

        async def watch(key):
            seen.setdefault("resolved_at_watch", len(svc.resolved().get("buttons") or {}))
            await asyncio.sleep(0)
        svc._library_watch_loop = watch
        await svc.start()
        try:
            res = svc.resolved().get("buttons") or {}
            seen["ta_a1"] = "ta_a1" in res and "tb_b1" in res
            await asyncio.sleep(0.05)
        finally:
            await svc.stop()
            svc._library_watch_loop = orig

    asyncio.run(run())
    assert seen["ta_a1"], "erster Stand nach start() traegt die erzeugten Tasten"
    assert seen["resolved_at_watch"] > 0, "Waechter starten erst nach der ersten Auswertung"


def test_card_keeps_every_declared_pick_selectable(tmp_path):
    """Codex R4 F05: eine Mediathek mit eigener Auswahl (``rotate``) bietet sie auch nach einem
    Wechsel weiter an; ohne Angabe gelten die Auswahlarten der deckcore-Jukebox."""
    from deckcore import jukebox as jb
    a, b = _libs()
    svc = _service(tmp_path / "rt", a, b)
    a.cfg["category_pick"] = "rotate"
    pop = svc._libraries["lib_a"]["populate"]
    svc.register_library("lib_a", (lambda: a), pop, prefix="ta_", meta_prefix="_ta",
                         action_type="jukebox", monitor_type="jukebox_state",
                         picks=("rotate", "random", "newest"))
    svc.prepare_generated()
    for target in ("newest", "rotate", "random", "rotate"):
        assert svc.set_library_card("lib_a", {"category_pick": target})["ok"], target
        ids = [o["id"] for o in svc.library_card("lib_a")["options"]["category_pick"]]
        assert ids == ["rotate", "random", "newest"]
    assert [o["id"] for o in svc.library_card("lib_b")["options"]["category_pick"]] == list(jb.PICKS)
    assert svc.set_library_card("lib_b", {"category_pick": "rotate"})["reason"].startswith("invalid_value")


def test_shared_section_keeps_owner_order_when_another_section_grows(tmp_path):
    """Codex R4 F09: mehr Suchplaetze einer Mediathek verschieben die Folge im geteilten
    Abschnitt nicht — weder sofort noch nach erneutem Laden."""
    a, b = _libs()
    rt = tmp_path / "rt"
    svc = _service(rt, a, b)
    svc.prepare_generated()
    shared = lambda s: dict(_grouped(s._deck("geteilt")))["Gemeinsam"]   # noqa: E731
    before = shared(svc)
    assert before.index("ta_a1") < before.index("tb_b1")
    assert svc.set_library_card("lib_a", {"search_slots": 6})["ok"]
    assert shared(svc) == before
    assert svc.set_library_card("lib_a", {"search_slots": 0})["ok"]
    assert shared(svc) == before
    again = _service(rt, a, b)
    again.prepare_generated()
    assert shared(again) == before


def test_library_wide_keys_live_at_the_deck_root(tmp_path):
    """Richard 07.12.2026: Stop, „Alle Titel laden" und der Wuerfel „alle" brauchen keine
    Kategorie; sie liegen im Stamm in der oberen Leiste. Eine alte Schein-Ablage nach dem
    Mediathek-Namen verschwindet, wenn nichts mehr darin liegt — mit eigener Taste bleibt sie."""
    a, b = _libs()
    a.cfg["all_button"] = True
    a.play_request = lambda *x, **k: {"ok": True}    # Wuerfel „alle" braucht die Auftragsaktion
    rt = tmp_path / "rt"
    rt.mkdir()
    (rt / "streamdeck_buttons.json").write_text(json.dumps({
        "buttons": [{"id": "mein_knopf", "label": "Mein Knopf", "action": {"type": "none"}}],
        "decks": [{"id": "geteilt", "label": "Geteilt", "categories": ["🅰 A", "Gemeinsam", "🅱 B"],
                   "items": [{"button": "mein_knopf", "category": "🅱 B"}]}]}), encoding="utf-8")
    svc = _service(rt, a, b)
    svc.prepare_generated()
    deck = svc._deck("geteilt")
    items = {it["button"]: it for it in deck["items"]}
    for bid in ("ta_stop", "ta_random_all", "tb_stop"):
        assert items[bid]["category"] == "" and items[bid]["style"]["placement"] == "toolbar", bid
    assert "🅰 A" not in deck["categories"], "leere Schein-Ablage faellt weg"
    assert "🅱 B" in deck["categories"], "Ablage mit eigener Taste bleibt"
    assert next(x for x in svc._buttons if x["id"] == "ta_stop")["pool_cat"] == "🅰 A"


def test_renamed_library_drops_its_former_root_section_when_empty(tmp_path):
    """Codex R5 F11: Hiess die Mediathek beim letzten Speichern anders (z. B. „🎸 Audio-Show",
    jetzt „🎵 Jukebox"), faellt der Abschnitt, in dem Stop lag, nach dem Umsetzen in den Stamm
    weg. Liegt dort eine handgebaute Taste, bleibt er."""
    a, b = _libs()
    rt = tmp_path / "rt"
    rt.mkdir()
    (rt / "streamdeck_buttons.json").write_text(json.dumps({
        "buttons": [{"id": "mein_knopf", "label": "Mein Knopf", "action": {"type": "none"}},
                    {"id": "ta_stop", "label": "Stop", "action": {"type": "none"}},
                    {"id": "tb_stop", "label": "Stop", "action": {"type": "none"}}],
        "decks": [{"id": "geteilt", "label": "Geteilt",
                   "categories": ["🎸 Alt-A", "Gemeinsam", "🎸 Alt-B"],
                   "items": [{"button": "ta_stop", "category": "🎸 Alt-A"},
                             {"button": "tb_stop", "category": "🎸 Alt-B"},
                             {"button": "mein_knopf", "category": "🎸 Alt-B"}]}]}), encoding="utf-8")
    svc = _service(rt, a, b)
    svc.prepare_generated()
    deck = svc._deck("geteilt")
    assert "🎸 Alt-A" not in deck["categories"], "leerer frueherer Stop-Abschnitt faellt weg"
    assert "🎸 Alt-B" in deck["categories"], "Abschnitt mit handgebauter Taste bleibt"
    items = {it["button"]: it for it in deck["items"]}
    assert items["ta_stop"]["category"] == "" and items["tb_stop"]["category"] == ""


def test_owner_returning_to_a_shared_section_takes_its_registration_place(tmp_path):
    """Codex R5 F12: Verschwindet die letzte eigene Taste einer Mediathek aus einem geteilten
    Abschnitt (letzter Stern entfernt) und kommt eine zurueck, steht ihr Block sofort dort, wo
    ihn auch ein Neustart hinlegt (Anmeldereihenfolge), nicht hinter der spaeteren Mediathek."""
    a, b = _libs()
    rt = tmp_path / "rt"
    svc = _service(rt, a, b)
    svc.prepare_generated()
    shared = lambda s: dict(_grouped(s._deck("geteilt"))).get("Gemeinsam", [])   # noqa: E731
    assert shared(svc).index("ta_a1") < shared(svc).index("tb_b1")
    pop_a = lambda: svc._library_populate(svc._libraries["lib_a"], "geteilt", rescan=False)   # noqa: E731
    a.tracks = [t for t in a.tracks if t["style"] != "shared"]
    pop_a()
    assert not any(x.startswith("ta_") for x in shared(svc))
    a.tracks.append(_track("a3", "shared", 6))
    pop_a()
    now = shared(svc)
    assert now.index("ta_a3") < now.index("tb_b1"), now
    again = _service(rt, a, b)
    again.prepare_generated()
    assert shared(again) == now
