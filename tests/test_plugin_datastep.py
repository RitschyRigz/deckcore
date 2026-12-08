"""Datenschritt (Strang deck-plugins-20261207-01, Plan Bauabschnitt 6, Modell 8/10).

``convert_legacy_plugins`` wandelt jede Plugin-Instanz mit gespeicherter Ordner-Seite um (dieselbe
Umwandlung wie der Import alter Sicherungen) und traegt die Schalter ohne eigenen Wert ausdruecklich
mit der Vorgabe der Anmeldung ein. Ein zweiter Lauf aendert nichts; scheitert das Schreiben der
Seite, bleibt der Altstand.
"""
from __future__ import annotations

from deckcore.tests.test_plugin_backup import SWITCHES
from deckcore.tests.test_plugin_pages import _file, _lib, _service


def _conv(rt, lib):
    svc = _service(rt, lib)
    svc.register_connections("jukebox", SWITCHES, events=True)
    return svc


def test_the_data_step_converts_the_page_writes_the_switches_and_a_second_run_changes_nothing(tmp_path):
    rt = tmp_path / "rt"
    lib = _lib()
    svc = _conv(rt, lib)
    res = svc.convert_legacy_plugins()
    assert res == {"converted": ["jukebox"], "openers": 1,
                   "switches": {"jukebox": {"show": True, "reserve": True}}, "failed": []}
    assert lib.cfg["page"]["layout"]["button_size"] == 176 and lib.cfg["page"]["categories"]
    assert lib.cfg["connections"] == {"show": True, "reserve": True}
    btn = next(b for b in svc._buttons if b["id"] == "open_jukebox")
    assert btn["action"] == {"type": "plugin_page", "plugin": "jukebox", "instance": "jukebox",
                             "mode": "replace", "close_on_action": True}
    assert "jukebox" not in [d["id"] for d in _file(rt)["decks"]]
    raw, cfg = (rt / "streamdeck_buttons.json").read_bytes(), dict(lib.cfg)
    again = svc.convert_legacy_plugins()                     # zweiter Lauf im selben Dienst
    assert again == {"converted": [], "openers": 0, "switches": {}, "failed": []}
    assert (rt / "streamdeck_buttons.json").read_bytes() == raw and lib.cfg == cfg
    fresh = _conv(rt, lib)                                   # und nach einem neuen Start
    assert fresh.convert_legacy_plugins() == again
    assert fresh._deck("jukebox")["plugin"] == "jukebox"


def test_an_explicit_switch_stays_and_only_the_missing_one_gets_the_default(tmp_path):
    lib = _lib(connections={"show": False})
    svc = _conv(tmp_path / "rt", lib)
    res = svc.convert_legacy_plugins()
    assert res["switches"] == {"jukebox": {"reserve": True}}
    assert lib.cfg["connections"] == {"show": False, "reserve": True}


def test_a_refused_page_write_keeps_the_legacy_page_and_opener(tmp_path):
    rt = tmp_path / "rt"
    lib = _lib()
    svc = _conv(rt, lib)
    real = lib.set_config

    def refuse(**kw):
        if "page" in kw:
            raise PermissionError("belegt")
        return real(**kw)

    lib.set_config = refuse
    res = svc.convert_legacy_plugins()
    assert res["converted"] == [] and {"key": "jukebox", "reason": "page_not_written"} in res["failed"]
    assert "page" not in lib.cfg
    btn = next(b for b in svc._buttons if b["id"] == "open_jukebox")
    assert btn["action"]["type"] == "open_deck"
    assert not svc._deck("jukebox").get("plugin")
