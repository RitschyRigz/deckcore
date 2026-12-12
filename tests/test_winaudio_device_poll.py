"""Geräteliste sparsam lesen (Befund 12.12.2026): Der Helfer las alle 2 s für alle 107 Audiogeräte
sämtliche Eigenschaften über den Windows-Audiodienst (0,7–0,9 s je Durchlauf); zusammen mit TikTok
LIVE Studio ruckelte der ganze Rechner im 2-s-Takt. Jetzt: nur die Kennungen der aktiven
Render-Geräte vergleichen und die Namen erst bei einer Änderung (oder selten als Sicherheitsnetz) lesen."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import winaudio_helper as wh  # noqa: E402


class _FakeCom:
    def __init__(self, ids):
        self.ids = ids
        self.id_calls = 0
        self.full_calls = 0

    def render_ids(self):
        self.id_calls += 1
        return self.ids

    def devices(self):
        self.full_calls += 1
        return [{"id": i, "name": f"Gerät {i}"} for i in (self.ids or ())]


def test_unchanged_list_is_read_once():
    com, dl = _FakeCom(("a", "b")), wh._DeviceList()
    now = 100.0
    for _ in range(200):                       # 200 Ticks über ~16 s
        devs = dl.refresh(com, now)
        now += wh._TICK
    assert com.full_calls == 1
    assert [d["id"] for d in devs] == ["a", "b"]
    assert com.id_calls <= 16 / wh._DEV_EVERY + 2   # Kennungen nur im _DEV_EVERY-Raster


def test_first_call_reads_immediately_even_at_time_zero():
    com, dl = _FakeCom(("a",)), wh._DeviceList()
    assert dl.refresh(com, 0.0) == [{"id": "a", "name": "Gerät a"}]


def test_changed_ids_trigger_one_reread():
    com, dl = _FakeCom(("a",)), wh._DeviceList()
    dl.refresh(com, 10.0)
    com.ids = ("a", "c")                        # Gerät kommt dazu
    assert dl.refresh(com, 10.5) == [{"id": "a", "name": "Gerät a"}]   # noch im Raster: alter Stand
    devs = dl.refresh(com, 10.0 + wh._DEV_EVERY + 0.1)
    assert [d["id"] for d in devs] == ["a", "c"]
    dl.refresh(com, 20.0)
    assert com.full_calls == 2


def test_safety_net_rereads_names_rarely():
    com, dl = _FakeCom(("a",)), wh._DeviceList()
    dl.refresh(com, 0.0)
    dl.refresh(com, wh._DEV_FULL_EVERY - 1.0)
    assert com.full_calls == 1
    dl.refresh(com, wh._DEV_FULL_EVERY + wh._DEV_EVERY + 1.0)
    assert com.full_calls == 2


def test_unreadable_ids_do_not_fall_back_to_constant_full_reads():
    com, dl = _FakeCom(None), wh._DeviceList()
    now = 0.0
    for _ in range(100):                        # ~8 s
        dl.refresh(com, now)
        now += wh._TICK
    assert com.full_calls == 1


# ── Codex R1 F01: Namenslesung ohne GetAllDevices-Argumente (pycaw-Mindestversion kennt keine) ──
class _Dev:
    def __init__(self, did, name, state="AudioDeviceState.Active"):
        self.id, self.FriendlyName, self.state = did, name, state

    def GetId(self):
        return self.id


class _OldAudioUtilities:
    """Signatur der pycaw-Mindestversion: GetAllDevices() nimmt KEINE Argumente."""
    created = []

    @staticmethod
    def GetAllDevices():
        raise AssertionError("die Vollaufzählung aller Geräte darf nicht mehr laufen")

    @staticmethod
    def CreateDevice(dev):
        _OldAudioUtilities.created.append(dev.id)
        return dev


def test_devices_reads_only_active_render_endpoints_with_minimum_pycaw(monkeypatch):
    import types
    endpoints = [_Dev("{0.0.0.00000000}.{a}", "Lautsprecher"),
                 _Dev("{0.0.0.00000000}.{b}", ""),                                   # ohne Namen
                 _Dev("{0.0.1.00000000}.{c}", "Mikrofon"),                          # kein Render-Präfix
                 _Dev("{0.0.0.00000000}.{d}", "Abgezogen", "AudioDeviceState.Unplugged")]
    monkeypatch.setattr(wh._Com, "_active_render_endpoints", staticmethod(lambda: list(endpoints)))
    fake = types.ModuleType("pycaw.pycaw"); fake.AudioUtilities = _OldAudioUtilities
    pkg = types.ModuleType("pycaw"); pkg.pycaw = fake
    monkeypatch.setitem(sys.modules, "pycaw", pkg)
    monkeypatch.setitem(sys.modules, "pycaw.pycaw", fake)
    _OldAudioUtilities.created = []
    com = wh._Com()
    assert com.devices() == [{"id": "{0.0.0.00000000}.{a}", "name": "Lautsprecher"}]
    assert com.render_ids() == tuple(d.id for d in endpoints)
    assert len(_OldAudioUtilities.created) == len(endpoints)
