"""Treiber-Status blockiert nie eine Anfrage (Befund 08.12.2026).

Im Cockpit hing ``GET /api/interception/status`` (und damit ``/api/integrations/status`` und der
Schnellstart) nach jedem Neustart minutenlang: der erste Status-Aufruf lud die DLL und suchte
dabei per rekursivem glob das GANZE Benutzerverzeichnis ab — unter der Treiber-Sperre. Jede
weitere Anfrage wartete an der Sperre und belegte einen Server-Thread.

Vertrag:
- Die Treiber-Probe laeuft in hoechstens einem eigenen Arbeiter; eine Anfrage wartet hoechstens
  ihr Zeitlimit und bekommt sonst ``pending`` / „unbekannt".
- Haengt die Probe, starten weitere Anfragen keine neuen Threads und kehren sofort zurueck.
- Die DLL-Suche bricht beim konfigurierten Pfad ab und durchsucht nie das ganze Home.
"""
from __future__ import annotations

import os
import threading
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient

from deckcore import interception as itc_mod
from deckcore.api import build_streamdeck_router
from deckcore.bgprobe import BackgroundProbe
from deckcore.service import DeckCoreService


class Bus:
    def publish(self, *a, **k):
        pass


# ── BackgroundProbe ──────────────────────────────────────────────────────────

def test_hanging_probe_returns_within_wait_and_starts_one_thread():
    gate = threading.Event()
    calls = []

    def fn():
        calls.append(1)
        gate.wait(10)
        return "spaet"

    p = BackgroundProbe(fn, ttl=5.0, name="t")
    try:
        t0 = time.monotonic()
        snap = p.get(wait=0.2)
        assert time.monotonic() - t0 < 1.0
        assert snap["value"] is None and snap["running_s"] > 0
        t0 = time.monotonic()
        for _ in range(20):                       # weitere Anfragen: sofort zurueck, kein neuer Lauf
            p.get(wait=0.2)
        assert time.monotonic() - t0 < 0.5
        assert len(calls) == 1
    finally:
        gate.set()


def test_fast_probe_is_cached_within_ttl_and_invalidate_reprobes():
    calls = []

    def fn():
        calls.append(1)
        return len(calls)

    p = BackgroundProbe(fn, ttl=60.0, name="t")
    assert p.get(wait=2.0)["value"] == 1
    for _ in range(5):
        assert p.get(wait=2.0)["value"] == 1
    assert len(calls) == 1
    p.invalidate()
    assert p.get(wait=2.0)["value"] == 2
    assert len(calls) == 2


def test_probe_exception_is_reported_not_raised():
    def fn():
        raise RuntimeError("Treiber weg")

    snap = BackgroundProbe(fn, name="t").get(wait=2.0)
    assert snap["value"] is None
    assert "Treiber weg" in snap["error"]


# ── Service: interception_status / integration_status / Monitor ───────────────

class _FakeItc:
    def __init__(self, gate: threading.Event | None = None, keyboards=None):
        self.gate = gate
        self.keyboards = keyboards if keyboards is not None else [(4, "HID\\VID_1&PID_2&REV_0250&MI_01")]
        self.resolved_path = "C:\\x\\interception.dll"
        self.calls = 0

    def probe(self):
        self.calls += 1
        if self.gate is not None:
            self.gate.wait(10)
        return {"available": bool(self.keyboards), "keyboards": list(self.keyboards), "error": ""}


def _svc(tmp_path, fake):
    svc = DeckCoreService(Bus(), runtime_dir=tmp_path / "rt", default_buttons=[])
    svc._get_interception = lambda: fake
    return svc


def test_status_with_hanging_driver_answers_fast_as_unknown(tmp_path):
    gate = threading.Event()
    fake = _FakeItc(gate)
    svc = _svc(tmp_path, fake)
    svc.ITC_STATUS_WAIT_S = 0.2
    try:
        t0 = time.monotonic()
        st = svc.interception_status()
        assert time.monotonic() - t0 < 1.0
        assert st["available"] is False and st["pending"] is True
        assert "unbekannt" in st["error"]

        t0 = time.monotonic()
        integ = svc.integration_status("hotkey")
        assert integ["state"] == "unknown" and "unbekannt" in integ["detail"]
        assert svc.interception_button_state() == "unknown"
        for _ in range(10):
            svc.interception_status()
        assert time.monotonic() - t0 < 0.5      # haengende Probe: weitere Aufrufe warten nicht erneut
        assert fake.calls == 1
    finally:
        gate.set()


def test_status_ready_and_button_states(tmp_path):
    fake = _FakeItc()
    svc = _svc(tmp_path, fake)
    st = svc.interception_status(wait=2.0)
    assert st["available"] is True and st["pending"] is False
    assert st["keyboards"] == [{"device": 4, "hwid": "HID\\VID_1&PID_2&REV_0250&MI_01"}]
    assert st["resolved_dll"] == "C:\\x\\interception.dll"
    assert svc.integration_status("hotkey")["state"] == "ok"
    assert svc.interception_button_state() == "ready"            # ohne Kalibrierung → erste Tastatur

    svc.interception_set_config(keyboard_hwid="HID\\VID_1&PID_2&REV_0230&MI_01")   # REV egal
    svc.interception_status(wait=2.0)
    assert svc.interception_button_state() == "ready"
    svc.interception_set_config(keyboard_hwid="HID\\VID_9&PID_9&REV_0001&MI_01")
    svc.interception_status(wait=2.0)
    assert svc.interception_button_state() == "fallback"


def test_route_answers_while_driver_hangs(tmp_path):
    gate = threading.Event()
    svc = _svc(tmp_path, _FakeItc(gate))
    svc.ITC_STATUS_WAIT_S = 0.2
    app = FastAPI()
    app.state.streamdeck = svc
    app.include_router(build_streamdeck_router(lambda request: svc))
    try:
        with TestClient(app) as c:
            t0 = time.monotonic()
            r = c.get("/api/interception/status")
            assert r.status_code == 200 and r.json()["pending"] is True
            assert c.get("/api/integrations/status").status_code == 200
            assert time.monotonic() - t0 < 2.0
    finally:
        gate.set()


# ── DLL-Suche ────────────────────────────────────────────────────────────────

def test_candidates_stop_at_configured_path_without_globbing(monkeypatch):
    patterns = []
    monkeypatch.setattr(itc_mod.glob, "glob", lambda pat, **k: patterns.append(pat) or [])
    gen = itc_mod._candidate_dll_paths("C:\\cfg\\interception.dll")
    assert next(gen) == "C:\\cfg\\interception.dll"
    assert patterns == []                          # Verbraucher hoert beim Treffer auf → kein glob


def test_candidates_never_search_whole_home(monkeypatch):
    patterns = []
    monkeypatch.setattr(itc_mod.glob, "glob", lambda pat, **k: patterns.append(pat) or [])
    list(itc_mod._candidate_dll_paths(None))
    home = os.path.expanduser("~")
    assert patterns, "Standard-Download-Ort wird weiter gesucht"
    for pat in patterns:
        assert not pat.startswith(os.path.join(home, "**")), pat


def test_load_uses_configured_dll_without_globbing(monkeypatch, tmp_path):
    dll = tmp_path / "interception.dll"
    dll.write_bytes(b"")
    monkeypatch.setattr(itc_mod.glob, "glob", lambda *a, **k: (_ for _ in ()).throw(AssertionError("glob")))

    class _Dll:
        def __getattr__(self, name):
            fn = type("F", (), {})()
            setattr(self, name, fn)
            return fn

    monkeypatch.setattr(itc_mod.ctypes, "WinDLL", lambda p: _Dll(), raising=False)
    i = itc_mod.Interception(str(dll))
    assert i._load() is True
    assert i.resolved_path == str(dll)
