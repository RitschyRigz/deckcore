"""Plugin-Buttons (Strang deck-plugins-20261207-01, Richard 07.12.2026).

Vertrag: Eine Mediathek mit Plugin-Art ist eine Instanz. Ein Button ``plugin_page`` oeffnet ihre
Seite; die Seite lebt nur im Speicher, ihre Werte (Name, Symbol, Layout, Abschnitte) stehen in der
Instanz-Config unter ``page``. Der Datenschritt (``adopt_plugin_page``) wandelt den Altstand um:
gespeicherte Ordner-Seite -> ``page``, Ordner-Oeffner -> Plugin-Button mit gleichem Verhalten.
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
        self.scans = 0

    def scan(self):
        self.scans += 1

    def library(self, refresh=True):
        return list(self.tracks)

    def styles(self):
        return dict(self._styles)

    def config(self):
        return json.loads(json.dumps(self.cfg))

    def set_config(self, **kw):
        for k, v in kw.items():
            if v is not None:
                self.cfg[k] = json.loads(json.dumps(v))
        return self.config()


def _track(tid, style, mtime):
    return {"id": tid, "title": tid, "style": style, "rel": f"{style}/{tid}.wav", "mtime": mtime}


def _lib(**cfg):
    base = {"label": "Jukebox", "icon": "🎵", "deck_id": "jukebox", "library_dir": "C:/musik",
            "audio_device": "Music", "recent_section": 5}
    base.update(cfg)
    return FakeLib([_track("t1", "dance", 3), _track("t2", "metal", 2)],
                   {"dance": {"label": "Tanz"}, "metal": {"label": "Metal"}}, base)


LEGACY_LAYOUT = {"cols": 0, "button_size": 176, "gap": 12, "font_scale": 1.0, "free": False,
                 "show_label": True, "label_pos": "bottom", "show_title": True, "frame": True,
                 "show_category_titles": True}


def _service(rt, lib, *, legacy_deck=True, opener=True):
    svc = DeckCoreService(Bus(), runtime_dir=rt, default_buttons=[])
    if legacy_deck and svc._deck("jukebox") is None and not (lib.cfg.get("page")):
        d = svc._fresh_deck("jukebox", "🎵 Jukebox", "🎵", folder=True)
        d["layout"] = dict(LEGACY_LAYOUT)
        svc._decks.append(d)
    if opener and not any(b.get("id") == "open_jukebox" for b in svc._buttons):
        svc._buttons.append({"id": "open_jukebox", "label": "Jukebox",
                             "action": {"type": "open_deck", "deck": "jukebox", "mode": "replace",
                                        "close_on_action": True},
                             "monitor": {"type": "none"}, "states": [], "default": {"icon": "🎵"}})
        svc._deck("main")["items"].append({"button": "open_jukebox", "category": ""})
    pop = functools.partial(svc.populate_library, lib, prefix="jb_", meta_prefix="_jukebox",
                            action_type="jukebox", monitor_type="jukebox_state")
    svc.register_library("jukebox", lambda: lib, pop, prefix="jb_", meta_prefix="_jukebox",
                         action_type="jukebox", monitor_type="jukebox_state", plugin="jukebox")
    svc.prepare_generated()
    return svc


def _file(rt):
    return json.loads((rt / "streamdeck_buttons.json").read_text(encoding="utf-8"))


def test_legacy_page_is_reachable_before_the_data_step(tmp_path):
    lib = _lib()
    svc = _service(tmp_path / "rt", lib)
    assert svc._plugin_target({"type": "plugin_page", "plugin": "jukebox"}) == "jukebox"
    inst = svc.plugins()[0]["instances"][0]
    assert inst["reachable"] and not inst["page"]   # Altstand: Ziel ist die gespeicherte Ordner-Seite
    assert "page" not in lib.cfg


def test_adopt_moves_the_page_into_the_instance_and_turns_the_opener_into_a_plugin_button(tmp_path):
    rt = tmp_path / "rt"
    lib = _lib()
    svc = _service(rt, lib)
    res = svc.adopt_plugin_page("jukebox")
    assert res == {"ok": True, "page_written": True, "openers": 1, "deck": "jukebox"}
    page = lib.cfg["page"]
    assert page["layout"]["button_size"] == 176 and page["label"] == "🎵 Jukebox"
    assert page["categories"]                              # Abschnittsfolge wandert mit
    btn = next(b for b in svc._buttons if b["id"] == "open_jukebox")
    assert btn["action"] == {"type": "plugin_page", "plugin": "jukebox", "instance": "jukebox",
                             "mode": "replace", "close_on_action": True}
    data = _file(rt)
    assert "jukebox" not in [d["id"] for d in data["decks"]]   # Seite nicht mehr in der Datei
    assert svc._deck("jukebox")["plugin"] == "jukebox"
    # zweiter Lauf aendert nichts (Datenschritt zweimal auf der Kopie)
    again = svc.adopt_plugin_page("jukebox")
    assert again["page_written"] is False and again["openers"] == 0


def test_second_start_rebuilds_the_page_from_the_instance(tmp_path):
    rt = tmp_path / "rt"
    lib = _lib()
    svc = _service(rt, lib)
    svc.adopt_plugin_page("jukebox")
    first = svc._deck("jukebox")
    svc2 = _service(rt, lib, legacy_deck=False, opener=False)
    second = svc2._deck("jukebox")
    assert second["plugin"] == "jukebox"
    assert second["layout"] == first["layout"] and second["categories"] == first["categories"]
    assert [it["button"] for it in second["items"]] == [it["button"] for it in first["items"]]
    assert "jukebox" not in [d["id"] for d in _file(rt)["decks"]]


def test_registry_gives_the_panel_the_page_and_the_editor_no_folder_entry(tmp_path):
    lib = _lib()
    svc = _service(tmp_path / "rt", lib)
    svc.adopt_plugin_page("jukebox")
    reg = svc.registry()
    btn = next(b for b in reg["buttons"] if b["id"] == "open_jukebox")
    assert btn["action"]["deck"] == "jukebox"                      # Ziel nur in der Ausgabe
    assert "deck" not in next(b for b in svc._buttons if b["id"] == "open_jukebox")["action"]
    assert "jukebox" in [d["id"] for d in reg["decks"]]            # Panel kennt die Seite (?deck=)
    assert "jukebox" not in [d["id"] for d in reg["options"]["decks"]]   # keine Ordner-Auswahl
    assert reg["options"]["plugins"][0]["kind"] == "jukebox"
    assert svc.press("open_jukebox")["success"] is True


def test_page_settings_at_the_button_write_into_the_instance_not_the_deck_file(tmp_path):
    rt = tmp_path / "rt"
    lib = _lib()
    svc = _service(rt, lib)
    svc.adopt_plugin_page("jukebox")
    st = svc.plugin_settings("jukebox")
    assert st["ok"] and {"source", "content", "page", "tech"} <= {g["id"] for g in st["groups"]}
    # Anbindungen/Ereignisse nur, wenn der Host sie anmeldet (Bauabschnitt 4)
    assert not [f for f in st["fields"] if f["group"] in ("connections", "events")]
    ids = {f["id"] for f in st["fields"]}
    assert {"library_dir", "deck_view", "layout.button_size", "page_label", "audio_device"} <= ids
    assert "mpv_path" not in ids                     # Technik nur, was die Instanz kennt
    out = svc.set_plugin_settings("jukebox", {"layout.button_size": 140, "page_label": "Musik"})
    assert out["values"]["layout.button_size"] == 140
    assert lib.cfg["page"]["layout"]["button_size"] == 140 and lib.cfg["page"]["label"] == "Musik"
    assert "jukebox" not in [d["id"] for d in _file(rt)["decks"]]
    assert svc.set_plugin_settings("jukebox", {"nope": 1})["reason"] == "unknown_fields:nope"


def test_content_settings_go_through_the_library_card(tmp_path):
    lib = _lib()
    svc = _service(tmp_path / "rt", lib)
    svc.adopt_plugin_page("jukebox")
    svc.set_plugin_settings("jukebox", {"recent_section": 7})
    assert lib.cfg["recent_section"] == 7
    assert svc.set_plugin_settings("jukebox", {"deck_view": "quatsch"})["ok"] is False


def test_new_folder_is_a_deliberate_rescan(tmp_path):
    lib = _lib()
    svc = _service(tmp_path / "rt", lib)
    svc.adopt_plugin_page("jukebox")
    before = lib.scans
    other = tmp_path / "andere"
    other.mkdir()                                    # vorhandener, leerer Ordner = bewusste Wahl
    assert svc.set_plugin_settings("jukebox", {"library_dir": str(other)})["ok"] is True
    assert lib.cfg["library_dir"] == str(other) and lib.scans == before + 1
    assert svc.set_plugin_settings("jukebox", {"library_dir": "  "})["ok"] is False


def test_mistyped_folder_keeps_the_source_and_its_keys(tmp_path):
    """F14 (Codex R5): ein vertippter Ordner wechselt die Quelle nicht."""
    lib = _lib()
    svc = _service(tmp_path / "rt", lib)
    svc.adopt_plugin_page("jukebox")
    keys = [it["button"] for it in svc._deck("jukebox")["items"]]
    before = lib.scans
    out = svc.set_plugin_settings("jukebox", {"library_dir": str(tmp_path / "gibts_nicht")})
    assert out == {"ok": False, "reason": "invalid_value: Ordner nicht gefunden"}
    assert lib.cfg["library_dir"] == "C:/musik" and lib.scans == before
    assert [it["button"] for it in svc._deck("jukebox")["items"]] == keys


def test_deck_manager_and_import_keep_the_plugin_page(tmp_path):
    rt = tmp_path / "rt"
    lib = _lib()
    svc = _service(rt, lib)
    svc.adopt_plugin_page("jukebox")
    listed = [d for d in svc.decks() if not d.get("plugin")]
    svc.set_decks(listed)
    assert svc._deck("jukebox") is not None
    assert svc.delete_deck("jukebox")["reason"] == "plugin_page"
    svc.import_state(svc.export_state())
    assert svc._deck("jukebox")["plugin"] == "jukebox"
    assert svc._plugin_target({"type": "plugin_page", "plugin": "jukebox"}) == "jukebox"


class LockedLib(FakeLib):
    """Instanz-Config, deren Datei gerade belegt ist (Windows) bzw. unlesbar bleibt."""
    mode = "raise"

    def set_config(self, **kw):
        if self.mode == "raise":
            raise PermissionError("[WinError 5] Datei belegt")
        return self.config()      # unlesbar: kehrt ohne Uebernahme zurueck


def _locked(**cfg):
    good = _lib(**cfg)
    return LockedLib(good.tracks, good._styles, good.cfg)


def test_folder_integration_does_not_offer_the_plugin_page(tmp_path):
    """F11 (Codex R5): die Plugin-Seite ist kein Ordner zum Ankreuzen."""
    lib = _lib()
    svc = _service(tmp_path / "rt", lib)
    svc.adopt_plugin_page("jukebox")
    items = [it["id"] for g in svc._elements_raw("folders")["groups"] for it in g["items"]]
    assert "jukebox" not in items
    svc.integration_generate_selected("folders", {"groups": {"folders": ["jukebox"]}})
    assert not any(b.get("id") == "folder_jukebox" for b in svc._buttons)


def test_saved_folder_opener_on_the_plugin_page_survives_a_restart(tmp_path):
    """F11 (Codex R5): ein gespeicherter Ordner-Oeffner auf die Plugin-Seite bleibt samt Platz
    und wird beim Neustart ein Plugin-Button; ein wirklich geloeschter Ordner wird weiter geraeumt."""
    rt = tmp_path / "rt"
    lib = _lib()
    svc = _service(rt, lib)
    svc.adopt_plugin_page("jukebox")
    data = _file(rt)
    data["buttons"].append({"id": "folder_jukebox", "label": "Jukebox",
                            "action": {"type": "open_deck", "deck": "jukebox", "mode": "replace"},
                            "monitor": {"type": "none"}, "states": [], "default": {"icon": "🎵"}})
    data["buttons"].append({"id": "folder_weg", "label": "Weg",
                            "action": {"type": "open_deck", "deck": "geloescht", "mode": "replace"},
                            "monitor": {"type": "none"}, "states": [], "default": {"icon": "📁"}})
    main = next(d for d in data["decks"] if d["id"] == "main")
    main["items"] += [{"button": "folder_jukebox", "category": ""}, {"button": "folder_weg", "category": ""}]
    (rt / "streamdeck_buttons.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    svc2 = _service(rt, lib, legacy_deck=False, opener=False)
    btn = next(b for b in svc2._buttons if b["id"] == "folder_jukebox")
    # wirksames Altverhalten bleibt (F11, Codex R6): Raster, nach einem Titel offen
    assert btn["action"] == {"type": "plugin_page", "plugin": "jukebox", "instance": "jukebox",
                             "mode": "replace", "close_on_action": False}
    reg = next(b for b in svc2.registry()["buttons"] if b["id"] == "folder_jukebox")["action"]
    assert reg["close_on_action"] is False and reg["page_close"] is True   # Taste geht vor Seitenstandard
    placed = [it["button"] for it in svc2._deck("main")["items"]]
    assert "folder_jukebox" in placed and "folder_weg" not in placed
    assert not any(b["id"] == "folder_weg" for b in svc2._buttons)
    saved = next(b for b in _file(rt)["buttons"] if b["id"] == "folder_jukebox")
    assert saved["action"]["type"] == "plugin_page"


def test_renaming_a_plugin_button_does_not_store_its_derived_target(tmp_path):
    """F12 (Codex R5): Ziel und Seiten-Standard stehen nur in der Registry-Ausgabe."""
    rt = tmp_path / "rt"
    lib = _lib()
    svc = _service(rt, lib)
    svc.adopt_plugin_page("jukebox")
    btn = next(b for b in svc.registry()["buttons"] if b["id"] == "open_jukebox")
    btn = json.loads(json.dumps(btn))
    btn["long_action"] = dict(btn["action"])
    btn["label"] = "Musik"
    svc.upsert_button(btn)
    saved = next(b for b in _file(rt)["buttons"] if b["id"] == "open_jukebox")
    for k in ("action", "long_action"):
        assert not {"deck", "page_mode", "page_close"} & set(saved[k]), saved[k]
    assert saved["label"] == "Musik"


def test_page_change_is_only_confirmed_after_the_instance_config_holds_it(tmp_path):
    """F13 (Codex R5): belegte oder unlesbare Config -> kein „gespeichert“, Seite unveraendert."""
    lib = _locked()
    svc = _service(tmp_path / "rt", lib)
    svc._ensure_plugin_page("jukebox")         # Altstand: keine Seite -> Datenschritt schlaegt fehl
    assert svc.adopt_plugin_page("jukebox") == {"ok": False, "reason": "page_not_written", "deck": "jukebox"}
    assert next(b for b in svc._buttons if b["id"] == "open_jukebox")["action"]["type"] == "open_deck"
    good = _lib()
    svc_ok = _service(tmp_path / "rt2", good)
    svc_ok.adopt_plugin_page("jukebox")
    page = json.loads(json.dumps(good.cfg["page"]))
    locked = LockedLib(good.tracks, good._styles, good.cfg)
    svc3 = _service(tmp_path / "rt2", locked, legacy_deck=False, opener=False)
    for mode in ("raise", "silent"):
        locked.mode = mode
        out = svc3.set_plugin_settings("jukebox", {"layout.button_size": 99})
        assert out == {"ok": False, "reason": "page_not_written"}
        assert svc3._deck("jukebox")["layout"]["button_size"] == page["layout"]["button_size"]
        assert svc3.set_deck_theme("jukebox", {"vars": {"--bg": "#112233"}})["ok"] is False
        assert "theme" not in svc3._deck("jukebox")
    assert locked.cfg["page"] == page


def test_new_opener_follows_the_page_default_and_can_differ(tmp_path):
    """F01 (Codex R5): ein frisch angelegter Plugin-Button oeffnet wie der umgewandelte; der
    Standard steht an der Seite, „Nach einer Aktion“ am Button ist eine Abweichung."""
    lib = _lib()
    svc = _service(tmp_path / "rt", lib)
    svc.adopt_plugin_page("jukebox")
    assert lib.cfg["page"]["mode"] == "replace" and lib.cfg["page"]["close_on_action"] is True  # vom alten Oeffner
    svc.set_plugin_settings("jukebox", {"page_mode": "categories"})
    svc.upsert_button({"id": "neu", "label": "Jukebox 2", "action": {"type": "plugin_page", "plugin": "jukebox"},
                       "monitor": {"type": "none"}, "states": [], "default": {"icon": "🎵"}})
    a = next(b for b in svc.registry()["buttons"] if b["id"] == "neu")["action"]
    assert (a["deck"], a["page_mode"], a["page_close"]) == ("jukebox", "categories", True)
    assert "close_on_action" not in a and "mode" not in a
    svc.set_plugin_settings("jukebox", {"page_close": False})
    a = next(b for b in svc.registry()["buttons"] if b["id"] == "neu")["action"]
    assert a["page_close"] is False
    assert svc.set_plugin_settings("jukebox", {"page_mode": "quatsch"})["ok"] is False


def test_design_and_section_order_live_in_the_instance_and_survive_a_restart(tmp_path):
    """F01 (Codex R5): Design-Override und Abschnittsfolge am Button, nach Neustart gleich."""
    rt = tmp_path / "rt"
    lib = _lib()
    svc = _service(rt, lib)
    svc.adopt_plugin_page("jukebox")
    cats = list(svc._deck("jukebox")["categories"])
    assert len(cats) >= 2
    theme = {"name": "Eigenes", "vars": {"--accent": "#ff0000"}, "look": {"tile": "neon"}}
    out = svc.set_plugin_settings("jukebox", {"page_theme": theme, "page_categories": list(reversed(cats))})
    assert out["ok"] and out["values"]["page_categories"] == list(reversed(cats))
    assert lib.cfg["page"]["theme"]["vars"] == {"--accent": "#ff0000"}
    svc2 = _service(rt, lib, legacy_deck=False, opener=False)
    page = svc2._deck("jukebox")
    assert page["theme"]["vars"] == {"--accent": "#ff0000"} and page["theme"]["look"] == {"tile": "neon"}
    assert page["categories"][:len(cats)] == list(reversed(cats))
    svc2.set_plugin_settings("jukebox", {"page_theme": None})
    assert "theme" not in lib.cfg["page"]


def _fav_lib():
    lib = _lib()
    lib.tracks = [_track("t1", "dance", 3), _track("t2", "metal", 2), dict(_track("t3", "metal", 1), favorite=True)]
    return lib


def test_collection_sections_keep_their_role_order_and_the_answer_shows_it(tmp_path):
    """F01 (Codex R6): Favoriten vor Neueste wird nicht angeboten bzw. nicht bestaetigt; die
    Stil-Abschnitte bleiben frei, auch nach Abgleich und Neustart."""
    rt = tmp_path / "rt"
    lib = _fav_lib()
    svc = _service(rt, lib)
    svc.adopt_plugin_page("jukebox")
    st = svc.plugin_settings("jukebox")
    field = next(f for f in st["fields"] if f["id"] == "page_categories")
    cats = st["values"]["page_categories"]
    assert {"🆕 Neueste", "⭐ Favoriten"} <= set(field["fixed"])
    assert cats.index("🆕 Neueste") < cats.index("⭐ Favoriten")
    styles = [c for c in cats if c not in field["fixed"]]
    tanz, metal = next(c for c in styles if "Tanz" in c), next(c for c in styles if "Metal" in c)
    want = list(cats)
    i, j = want.index("🆕 Neueste"), want.index("⭐ Favoriten")
    want[i], want[j] = want[j], want[i]                      # Favoriten vor Neueste ...
    a, b = want.index(tanz), want.index(metal)
    want[a], want[b] = want[b], want[a]                      # ... und Metal vor Tanz
    out = svc.set_plugin_settings("jukebox", {"page_categories": want})
    eff = out["values"]["page_categories"]
    assert eff.index("🆕 Neueste") < eff.index("⭐ Favoriten")   # Antwort zeigt die wirksame Folge
    assert eff.index(metal) < eff.index(tanz)                     # freie Abschnitte folgen der Wahl
    svc.prepare_generated()                                       # Abgleich
    assert svc._deck("jukebox")["categories"] == eff
    svc2 = _service(rt, lib, legacy_deck=False, opener=False)     # Neustart
    assert svc2._deck("jukebox")["categories"] == eff


def test_page_defaults_are_offered_only_on_the_plugin_page(tmp_path):
    """F01 (Codex R6): vor dem Datenschritt kein Seitenstandard, der einen Neustart nicht uebersteht."""
    lib = _lib()
    svc = _service(tmp_path / "rt", lib)
    ids = {f["id"] for f in svc.plugin_settings("jukebox")["fields"]}
    assert not {"page_mode", "page_close"} & ids
    assert svc.set_plugin_settings("jukebox", {"page_close": False})["reason"] == "unknown_fields:page_close"
    svc.adopt_plugin_page("jukebox")
    ids = {f["id"] for f in svc.plugin_settings("jukebox")["fields"]}
    assert {"page_mode", "page_close"} <= ids
