"""Status-Probe im eigenen Arbeiter: eine Anfrage wartet nie laenger als ihr Zeitlimit.

Manche Statusabfragen gehen an Treiber, Geraete oder das Dateisystem und koennen im schlimmsten
Fall unbegrenzt haengen (ein Kernel-Aufruf ist aus Python nicht abbrechbar). Synchrone
HTTP-Routen belegen dann pro Anfrage dauerhaft einen Server-Thread.

``BackgroundProbe`` entkoppelt das: die Probe laeuft in hoechstens EINEM Daemon-Thread zur Zeit,
der Aufrufer wartet hoechstens ``wait`` Sekunden und bekommt sonst den letzten bekannten Stand
(oder ``None`` = unbekannt). Haengt die Probe, bleibt genau ein Thread stehen — nie einer pro
Anfrage.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)


class BackgroundProbe:
    def __init__(self, fn: Callable[[], Any], *, ttl: float = 5.0, name: str = "probe"):
        self._fn = fn
        self._ttl = float(ttl)
        self._name = name
        self._lock = threading.Lock()
        self._value: Any = None
        self._error = ""
        self._ts: Optional[float] = None          # monotonic des letzten fertigen Laufs
        self._gen = 0                             # erhoeht bei invalidate(): alte Laeufe gelten als veraltet
        self._run_gen = -1                        # Generation des zuletzt gestarteten Laufs
        self._running_since: Optional[float] = None
        self._done = threading.Event()
        self._done.set()

    def invalidate(self) -> None:
        """Konfiguration hat sich geaendert: der naechste ``get`` startet eine neue Probe
        (sofern keine mehr laeuft). Der letzte Stand bleibt bis dahin sichtbar."""
        with self._lock:
            self._gen += 1

    def _run(self, gen: int) -> None:
        try:
            value, err = self._fn(), ""
        except Exception as e:  # noqa: BLE001
            value, err = None, f"{type(e).__name__}: {e}"
            log.warning("%s: Probe fehlgeschlagen: %s", self._name, err)
        with self._lock:
            self._value, self._error = value, err
            self._ts = time.monotonic()
            self._running_since = None
            self._run_gen = gen
            self._done.set()

    def get(self, wait: float = 1.0) -> dict:
        """Startet bei Bedarf eine Probe und wartet hoechstens ``wait`` Sekunden auf sie.

        Rueckgabe ``{value, error, age_s, running_s, fresh}``: ``value`` ist ``None``, solange noch
        kein Lauf fertig ist; ``running_s`` > 0 heisst, eine Probe laeuft (oder haengt) seit so
        vielen Sekunden; ``fresh`` = innerhalb ``ttl`` und nach dem letzten ``invalidate``."""
        now = time.monotonic()
        with self._lock:
            stale = (self._ts is None or now - self._ts >= self._ttl or self._run_gen != self._gen)
            if stale and self._running_since is None:
                self._running_since = now
                self._done.clear()
                threading.Thread(target=self._run, args=(self._gen,), daemon=True,
                                 name=f"bgprobe-{self._name}").start()
            done = self._done
            # Zeitlimit gilt ab Start der Probe, nicht je Aufrufer: haengt sie schon laenger als
            # ``wait``, kehren weitere Anfragen sofort zurueck statt jede erneut zu warten.
            remaining = wait - (now - self._running_since) if self._running_since is not None else 0.0
        if remaining > 0:
            done.wait(remaining)
        with self._lock:
            now = time.monotonic()
            fresh = (self._ts is not None and now - self._ts < self._ttl and self._run_gen == self._gen)
            return {
                "value": self._value,
                "error": self._error,
                "age_s": None if self._ts is None else round(now - self._ts, 1),
                "running_s": 0.0 if self._running_since is None else round(now - self._running_since, 1),
                "fresh": fresh,
            }
