"""Plugin-Seite mit mehreren Quellen (Strang deck-plugins-20261207-01, Bauabschnitt 3, Modell 1).

Vertrag: Mehrere Mediatheken derselben Plugin-Art mit derselben ``deck_id`` sind EINE Seite. Die
zuerst angemeldete besitzt Seite, Design und Abschnittsfolge (``page`` in ihrer Config); jede weitere
ist eine Quelle mit eigenen Einstellungen (Ordner, Suche, Technik). Nachweis aus dem Plan: nur den
TTS-Ordner wechseln; beide Suchen und die gemeinsame Abschnittsfolge vor und nach dem Neustart.
"""
from __future__ import annotations

import functools
import json

from deckcore.service import DeckCoreService


class Bus:
    def publish(self, *a, **k):
        pass


class FolderLib:
    """Mediathek-Attrappe: der Inhalt haengt am Ordner (``library_dir``) wie bei der echten."""

    def __init__(self, by_dir, styles, cfg):
        self.by_dir, self._styles, self.cfg = dict(by_dir), dict(styles), dict(cfg)

    def scan(self):
        self.scans = getattr(self, "scans", 0) + 1

    def library(self, refresh=True):
        return list(self.by_dir.get(self.cfg.get("library_dir"), []))

    def styles(self):
        return dict(self._styles)

    def config(self):
        return json.loads(json.dumps(self.cfg))

    def set_config(self, **kw):
        for k, v in kw.items():
            if v is not None:
                self.cfg[k] = json.loads(json.dumps(v))
        return self.config()


def _t(tid, style, mtime):
    return {"id": tid, "title": tid, "style": style, "rel": f"{style}/{tid}.mp3", "mtime": mtime}


def _libs(tmp_path):
    tts_a, tts_b, clips = (tmp_path / "tts_a"), (tmp_path / "tts_b"), (tmp_path / "clips")
    for d in (tts_a, tts_b, clips):
        d.mkdir(exist_ok=True)
    tts = FolderLib({str(tts_a): [_t("a1", "alice", 3), _t("a2", "ansagen", 2)],
                     str(tts_b): [_t("b1", "bob", 5)]},
                    {"ansagen": {"label": "📣 Ansagen"}, "alice": {"label": "👥 alice"}, "bob": {"label": "👥 bob"}},
                    {"label": "Zuschauer-TTS", "icon": "🗣", "deck_id": "tts", "library_dir": str(tts_a),
                     "recent_section": 2, "sections_follow_library": True,
                     "search_slots": 2, "search_label": "🔍 TTS"})
    clip = FolderLib({str(clips): [_t("c1", "lustig", 4), _t("c2", "podcast", 1)]},
                     {"lustig": {"label": "🎞 Lustig"}, "podcast": {"label": "🎞 Podcast-Teaser"}},
                     {"label": "Clips", "icon": "🎞", "deck_id": "tts", "library_dir": str(clips),
                      "recent_section": 1, "recent_label": "🆕 Neueste Clips", "obs_source": "Nipple Clip",
                      "search_slots": 2, "search_label": "🔍 Clips"})
    return tts, clip, tts_b


NIPPLES = {"plugin": "nipples", "plugin_label": "Nipples", "plugin_icon": "🔘"}


def _service(rt, tts, clip, *, legacy=True):
    svc = DeckCoreService(Bus(), runtime_dir=rt, default_buttons=[])
    if legacy and svc._deck("tts") is None and not tts.cfg.get("page"):
        svc._decks.append(svc._fresh_deck("tts", "Nipples", "🔘", folder=True))
        svc._buttons.append({"id": "folder_tts", "label": "Nipples",
                             "action": {"type": "open_deck", "deck": "tts", "mode": "categories"},
                             "monitor": {"type": "none"}, "states": [], "default": {"icon": "🔘"}})
        svc._deck("main")["items"].append({"button": "folder_tts", "category": ""})
    for key, lib, prefix in (("ttsbox", tts, "tts_"), ("clipbox", clip, "nc_")):
        pop = functools.partial(svc.populate_library, lib, prefix=prefix, meta_prefix="_" + key,
                                action_type=key, monitor_type=key + "_state")
        svc.register_library(key, (lambda _l=lib: _l), pop, prefix=prefix, meta_prefix="_" + key,
                             action_type=key, monitor_type=key + "_state", **NIPPLES)
    svc.prepare_generated()
    return svc


def _searches(svc):
    ids = {str(it.get("button") or "") for it in svc._deck("tts")["items"]}
    return {"tts": "tts_find_input" in ids, "clips": "nc_find_input" in ids}


def test_two_sources_are_one_page_owned_by_the_first(tmp_path):
    tts, clip, _ = _libs(tmp_path)
    svc = _service(tmp_path / "rt", tts, clip)
    kinds = svc.plugins()
    assert [k["kind"] for k in kinds] == ["nipples"]
    assert (kinds[0]["label"], kinds[0]["icon"]) == ("Nipples", "🔘")
    inst = kinds[0]["instances"]
    assert [i["id"] for i in inst] == ["ttsbox"]                  # eine Seite = ein Eintrag
    assert [s["id"] for s in inst[0]["sources"]] == ["clipbox"]
    assert svc._plugin_target({"type": "plugin_page", "plugin": "nipples"}) == "tts"
    assert _searches(svc) == {"tts": True, "clips": True}

    owner = svc.plugin_settings("ttsbox")
    assert [s["id"] for s in owner["sources"]] == ["clipbox"] and owner["source_of"] is None
    assert any(f["group"] == "page" for f in owner["fields"])
    src = svc.plugin_settings("clipbox")
    assert src["ok"] and src["source_of"]["id"] == "ttsbox" and src["sources"] == []
    assert not any(f["group"] == "page" for f in src["fields"])   # Seite und Design beim Besitzer
    assert src["values"]["obs_source"] == "Nipple Clip"
    assert {"id": "obs_source", "group": "tech", "type": "text", "label": "OBS-Quelle (Name)"} in src["fields"]
    assert svc.set_plugin_settings("clipbox", {"page_label": "x"})["reason"] == "unknown_fields:page_label"


def test_data_step_via_either_source_moves_the_page_into_the_owner_and_keeps_the_opener_open(tmp_path):
    rt = tmp_path / "rt"
    tts, clip, _ = _libs(tmp_path)
    svc = _service(rt, tts, clip)
    cats = list(svc._deck("tts")["categories"])
    res = svc.adopt_plugin_page("clipbox")                        # ueber die Quelle: geht an den Besitzer
    assert res["ok"] and res["page_written"] and res["openers"] == 1
    assert tts.cfg["page"]["label"] == "Nipples" and "page" not in clip.cfg
    assert tts.cfg["page"]["categories"] == cats
    assert svc._deck("tts")["plugin"] == "ttsbox"
    btn = next(b for b in svc._buttons if b["id"] == "folder_tts")
    # Nipples blieb nach einem Tastendruck offen (Ordner-Oeffner ohne eigene Wahl, Modell 2)
    assert btn["action"] == {"type": "plugin_page", "plugin": "nipples", "instance": "ttsbox",
                             "mode": "categories", "close_on_action": False}


def test_switching_only_the_tts_folder_keeps_both_searches_and_the_shared_order_across_a_restart(tmp_path):
    rt = tmp_path / "rt"
    tts, clip, tts_b = _libs(tmp_path)
    svc = _service(rt, tts, clip)
    svc.adopt_plugin_page("ttsbox")
    clip_cats = ["🔍 Clips", "🆕 Neueste Clips", "🎞 Lustig", "🎞 Podcast-Teaser"]
    before = svc._deck("tts")["categories"]
    assert all(c in before for c in clip_cats + ["🔍 TTS", "👥 alice"])

    out = svc.set_plugin_settings("ttsbox", {"library_dir": str(tts_b)})
    assert out["ok"] and tts.cfg["library_dir"] == str(tts_b)
    assert clip.cfg["library_dir"] == str(tmp_path / "clips")    # die Clip-Quelle bleibt
    after = list(svc._deck("tts")["categories"])
    assert "👥 bob" in after and "🔍 TTS" in after
    assert [c for c in after if c in clip_cats] == [c for c in before if c in clip_cats]
    assert _searches(svc) == {"tts": True, "clips": True}
    ids = {b["id"] for b in svc._buttons}
    assert "tts_b1" in ids and "tts_a1" not in ids and {"nc_c1", "nc_c2"} <= ids
    assert tts.cfg["page"]["categories"] == after               # die Folge steht beim Besitzer

    svc2 = _service(rt, tts, clip, legacy=False)
    assert svc2._deck("tts")["plugin"] == "ttsbox"
    assert svc2._deck("tts")["categories"] == after
    assert _searches(svc2) == {"tts": True, "clips": True}
    assert [i["id"] for i in svc2.plugins()[0]["instances"]] == ["ttsbox"]


def test_a_set_order_of_the_shared_page_survives_a_restart(tmp_path):
    rt = tmp_path / "rt"
    tts, clip, _ = _libs(tmp_path)
    svc = _service(rt, tts, clip)
    svc.adopt_plugin_page("ttsbox")
    cats = list(svc._deck("tts")["categories"])
    # Clip-Abschnitte vor die TTS-Stile ziehen (die TTS-Box bestimmt nur ihre eigenen vorn)
    want = [c for c in cats if not c.startswith("🎞")] + [c for c in cats if c.startswith("🎞")][::-1]
    out = svc.set_plugin_settings("ttsbox", {"page_categories": want})
    assert out["ok"]
    got = out["values"]["page_categories"]
    svc2 = _service(rt, tts, clip, legacy=False)
    assert svc2._deck("tts")["categories"] == got
    assert [c for c in got if c.startswith("🎞")] == ["🎞 Podcast-Teaser", "🎞 Lustig"]


def test_single_source_kinds_show_their_obs_source_as_a_tech_field(tmp_path):
    """Videos (OBS-Quelle) und Witze (Audio-Gerät, mpv) — Technik nur, was die Config traegt."""
    vids = FolderLib({"v": [_t("v1", "trailer", 1)]}, {"trailer": {"label": "🎬 Trailer"}},
                     {"label": "Videos", "icon": "🎬", "deck_id": "videos", "library_dir": "v",
                      "obs_source": "Video Stage"})
    svc = DeckCoreService(Bus(), runtime_dir=tmp_path / "rt", default_buttons=[])
    pop = functools.partial(svc.populate_library, vids, prefix="vb_", meta_prefix="_videobox",
                            action_type="videobox", monitor_type="videobox_state")
    svc.register_library("videobox", lambda: vids, pop, prefix="vb_", meta_prefix="_videobox",
                         action_type="videobox", monitor_type="videobox_state", plugin="videobox")
    svc.prepare_generated()
    st = svc.plugin_settings("videobox")
    assert st["ok"] and st["source_of"] is None and st["sources"] == []
    assert [f["id"] for f in st["fields"] if f["group"] == "tech"] == ["obs_source"]
    assert st["values"]["obs_source"] == "Video Stage"
    assert svc.set_plugin_settings("videobox", {"obs_source": "Video Stage 2"})["values"]["obs_source"] == "Video Stage 2"
    assert vids.cfg["obs_source"] == "Video Stage 2"


def _new_opener(svc, bid="neu_nipples"):
    """Frisch angelegter Plugin-Button ohne eigene Wahl: folgt dem Seitenstandard."""
    svc._buttons.append({"id": bid, "label": "Nipples", "action": {"type": "plugin_page", "plugin": "nipples"},
                         "monitor": {"type": "none"}, "states": [], "default": {"icon": "🔘"}})
    return next(b for b in svc.registry()["buttons"] if b["id"] == bid)["action"]


def test_page_default_is_the_effective_behaviour_of_the_old_opener(tmp_path):
    """F01 (Codex R12): folder_tts hatte keinen eigenen Schliesswert und blieb offen. Die Seite
    bekommt denselben wirksamen Wert; ein neuer Button ohne eigene Wahl springt nicht zurueck."""
    rt = tmp_path / "rt"
    tts, clip, _ = _libs(tmp_path)
    svc = _service(rt, tts, clip)
    svc.adopt_plugin_page("ttsbox")
    assert tts.cfg["page"]["close_on_action"] is False and tts.cfg["page"]["mode"] == "categories"
    act = _new_opener(svc)
    assert act["page_close"] is False and act["page_mode"] == "categories"
    svc2 = _service(rt, tts, clip, legacy=False)
    assert _new_opener(svc2, "neu2")["page_close"] is False


def test_prepared_plugin_opener_defines_the_page_default_before_the_data_step(tmp_path):
    """F01 (Codex R12), Reihenfolge Apply vor Datenschritt: der Oeffner ist schon Plugin-Button."""
    rt = tmp_path / "rt"
    tts, clip, _ = _libs(tmp_path)
    svc = _service(rt, tts, clip)
    btn = next(b for b in svc._buttons if b["id"] == "folder_tts")
    btn["action"] = {"type": "plugin_page", "plugin": "nipples", "instance": "ttsbox",
                     "mode": "categories", "close_on_action": False}
    res = svc.adopt_plugin_page("ttsbox")
    assert res["ok"] and res["page_written"]
    assert tts.cfg["page"]["close_on_action"] is False
    assert _new_opener(svc)["page_close"] is False


def test_file_patterns_of_the_clip_source_are_a_list_and_a_deliberate_rescan(tmp_path):
    """F02 (Codex R12): die Dateimuster der Clips stehen am Button (Technik, Liste); eine
    Aenderung ist ein Abgleich. Seite und TTS-Quelle bleiben."""
    rt = tmp_path / "rt"
    tts, clip, _ = _libs(tmp_path)
    clip.cfg["include"] = ["short_*/video.mp4"]
    svc = _service(rt, tts, clip)
    svc.adopt_plugin_page("ttsbox")
    st = svc.plugin_settings("clipbox")
    assert {"id": "include", "group": "tech", "type": "list", "label": "Dateimuster (eins je Zeile)"} in st["fields"]
    assert st["values"]["include"] == ["short_*/video.mp4"]
    cats, scans = list(svc._deck("tts")["categories"]), getattr(clip, "scans", 0)
    out = svc.set_plugin_settings("clipbox", {"include": ["short_*/video.mp4", " *_reel/video.mp4 ", ""]})
    assert out["ok"] and out["values"]["include"] == ["short_*/video.mp4", "*_reel/video.mp4"]
    assert clip.cfg["include"] == ["short_*/video.mp4", "*_reel/video.mp4"] and getattr(clip, "scans", 0) > scans
    assert svc._deck("tts")["categories"] == cats and tts.cfg["library_dir"].endswith("tts_a")
    assert svc.set_plugin_settings("clipbox", {"include": "short_*"})["ok"] is False   # Liste erwartet
    assert "include" not in [f["id"] for f in svc.plugin_settings("ttsbox")["fields"]]  # nur wo die Config es traegt


def test_host_hint_is_shown_at_its_field(tmp_path):
    tts, clip, _ = _libs(tmp_path)
    svc = DeckCoreService(Bus(), runtime_dir=tmp_path / "rt", default_buttons=[])
    pop = functools.partial(svc.populate_library, tts, prefix="tts_", meta_prefix="_ttsbox",
                            action_type="ttsbox", monitor_type="ttsbox_state")
    svc.register_library("ttsbox", lambda: tts, pop, prefix="tts_", meta_prefix="_ttsbox", action_type="ttsbox",
                         monitor_type="ttsbox_state", field_help={"library_dir": "nur das Archiv des Alert-Servers"},
                         **NIPPLES)
    f = next(f for f in svc.plugin_settings("ttsbox")["fields"] if f["id"] == "library_dir")
    assert f["help"] == "nur das Archiv des Alert-Servers"
