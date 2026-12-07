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
    assert st["ok"] and {g["id"] for g in st["groups"]} == {"source", "content", "page", "tech"}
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
    svc.set_plugin_settings("jukebox", {"library_dir": "D:/andere"})
    assert lib.cfg["library_dir"] == "D:/andere" and lib.scans == before + 1
    assert svc.set_plugin_settings("jukebox", {"library_dir": "  "})["ok"] is False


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
