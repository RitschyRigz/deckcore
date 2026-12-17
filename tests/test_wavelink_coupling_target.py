"""Kopplung „Wave Link folgt Windows-Standard" (Stream 17.12.2026): Windows legte die Creative Pebble
nach einem Neustart unter neuer Kennung an, Wave Link behielt die alte. Die Kopplung schickte alle
1,5 s einen Befehl mit der Windows-Kennung, den Wave Link nie uebernahm (12.081 Logzeilen am Tag).

Jetzt: Ziel ist nur ein Ausgang, den Wave Link kennt (Kennung, sonst genau ein gleicher Name);
derselbe Befehl fuer dieselbe Lage geht hoechstens alle ``_COUPLING_RETRY_SEC`` erneut raus."""
import logging

import deckcore.service as svcmod
from deckcore.service import DeckCoreService

OLD = "{0.0.0.00000000}.{42d90ba3}"
NEW = "{0.0.0.00000000}.{951b4c80}"
NEO = "{0.0.0.00000000}.{fbc31f31}"
PEBBLE = "Lautsprecher (Creative Pebble X Plus)"


class Bus:
    def publish(self, topic, payload):
        pass


class FakeWL:
    def __init__(self, main, outputs, sticky=False):
        self.main = main
        self.out = outputs
        self.sticky = sticky
        self.sent = []

    def main_output(self):
        return {"outputDeviceId": self.main, "outputId": self.main}

    def outputs(self):
        return self.out

    def set_main_output(self, did, oid=""):
        self.sent.append(did)
        if not self.sticky:
            self.main = did
        return {"success": True}

    def close(self):
        pass


class FakeWin:
    def __init__(self, default, devices):
        self.default = default
        self.devs = devices

    def available(self):
        return True

    def default_render_id(self, role="multimedia"):
        return self.default

    def render_devices(self):
        return self.devs


def _svc(tmp_path, wl, win):
    svc = DeckCoreService(Bus(), runtime_dir=tmp_path / "rt", default_buttons=[])
    svc._flags_dir.mkdir(parents=True, exist_ok=True)
    (svc._flags_dir / "wavelink_follow_default.flag").write_text("1", encoding="utf-8")
    svc._wl = wl
    svc._winaudio = win
    svc._winaudio_cache = (None, 0.0)
    svc._winaudio_devs_cache = (None, 0.0)
    return svc


def _outs(*pairs):
    return [{"id": i, "name": n} for i, n in pairs]


def test_same_device_new_windows_id_maps_by_name_no_command(tmp_path):
    wl = FakeWL(OLD, _outs((OLD, PEBBLE), (NEO, "Elgato Wave Neo")))
    svc = _svc(tmp_path, wl, FakeWin(NEW, [{"id": NEW, "name": PEBBLE}]))
    for _ in range(5):
        svc._coupling_tick()
    assert wl.sent == []          # schon auf dem Pebble-Ausgang von Wave Link


def test_switch_to_known_device_sends_once(tmp_path):
    wl = FakeWL(NEO, _outs((OLD, PEBBLE), (NEO, "Elgato Wave Neo")))
    svc = _svc(tmp_path, wl, FakeWin(NEW, [{"id": NEW, "name": PEBBLE}]))
    svc._coupling_tick()
    svc._coupling_tick()
    assert wl.sent == [OLD]       # die Wave-Link-Kennung, nicht die Windows-Kennung


def test_unknown_device_never_sends_and_warns_once(tmp_path, caplog):
    wl = FakeWL(NEO, _outs((OLD, PEBBLE), (NEO, "Elgato Wave Neo")))
    svc = _svc(tmp_path, wl, FakeWin(NEW, [{"id": NEW, "name": "USB-Kopfhoerer"}]))
    with caplog.at_level(logging.WARNING, logger=svcmod.log.name):
        for _ in range(5):
            svc._coupling_tick()
    assert wl.sent == []
    assert sum("nicht als Ausgang" in r.getMessage() for r in caplog.records) == 1


def test_ambiguous_name_never_sends(tmp_path):
    wl = FakeWL(NEO, _outs((OLD, PEBBLE), ("{x}", PEBBLE), (NEO, "Elgato Wave Neo")))
    svc = _svc(tmp_path, wl, FakeWin(NEW, [{"id": NEW, "name": PEBBLE}]))
    svc._coupling_tick()
    assert wl.sent == []


def test_wave_link_ignores_command_retries_only_after_backoff(tmp_path, monkeypatch):
    wl = FakeWL(NEO, _outs((NEW, PEBBLE), (NEO, "Elgato Wave Neo")), sticky=True)
    svc = _svc(tmp_path, wl, FakeWin(NEW, [{"id": NEW, "name": PEBBLE}]))
    clock = [1000.0]
    monkeypatch.setattr(svcmod.time, "monotonic", lambda: clock[0])
    for _ in range(20):           # 30 s in 1,5-s-Takten
        svc._winaudio_cache = (None, 0.0)
        svc._coupling_tick()
        clock[0] += 1.5
    assert wl.sent == [NEW]
    clock[0] += svcmod._COUPLING_RETRY_SEC
    svc._winaudio_cache = (None, 0.0)
    svc._coupling_tick()
    assert wl.sent == [NEW, NEW]


def test_flag_off_is_noop(tmp_path):
    wl = FakeWL(NEO, _outs((NEW, PEBBLE)))
    svc = _svc(tmp_path, wl, FakeWin(NEW, [{"id": NEW, "name": PEBBLE}]))
    (svc._flags_dir / "wavelink_follow_default.flag").unlink()
    svc._coupling_tick()
    assert wl.sent == []
