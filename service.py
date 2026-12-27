"""
StreamDeck-Service — config-getriebene Button-Registry für ein eigenes
Elgato-Stream-Deck-Plugin.

Philosophie (identisch zu ``bots.py`` / ``monitors.py``): **Registry =
Single-Source-of-Truth**. Das Stream-Deck-Plugin ist absichtlich *dumm* — es
kennt keinen einzigen konkreten Button. Es rendert nur, was die Host-App ihm
über SSE pusht, und feuert beim Tastendruck ``POST /api/streamdeck/press/{id}``.
Die GESAMTE Logik (welche Aktion, welche Überwachung, welcher Zustand →
welche Farbe) liegt hier. Neuer Button = ein Eintrag in
``runtime/streamdeck_buttons.json`` (per Editor anlegbar) — KEINE
Plugin-Änderung, kein Stream-Deck-Reinstall.

Lifecycle wie die anderen Services: ``async start()`` / ``async stop()``,
publiziert auf den EventBus (Topic ``streamdeck:buttons``).

──────────────────────────────────────────────────────────────────────────────
Datenmodell (2026-06-13/v2 — Shared-Pool): ZWEI getrennte Ebenen.

(1) ``buttons`` = globaler FUNKTIONS-POOL — nur „was tut der Button"; kein Tablet-/
    Deck-Belang. Eine Liste davon in der Registry-JSON:

    {
      "id":     "obs_rec",                 # stabiler Schlüssel, eindeutig
      "label":  "Aufnahme",                # Anzeigename (Fallback-/Pool-Name)
      "action": { "type": "...", ... },    # was bei Tastendruck passiert
      "monitor":{ "type": "...", ... },    # was die Darstellung treibt
      "states": [ {"when": {...}, "title","icon","image","color"} ], # Wert → Look
      "default":{ "title","icon","image","color" }, # Fallback wenn kein State matcht
      "refresh_seconds": 10  # optional: eigener Refresh-Takt; fehlt = globaler Takt
    }

(2) ``decks`` = eigenständige Ansichts-TEMPLATES (Tablet/Touch). Jedes Deck:

    { "id","label","icon",
      "layout":     { cols, button_size, gap, font_scale, show_label, label_pos,
                      show_title, frame, show_category_titles },   # PRO DECK
      "categories": ["Steuerung", ...],                            # PRO DECK
      "items":      [ {"button":"obs_rec","category":"OBS",
                       "style":{frame,label,label_pos,title}, "hidden":false} ] }
      #  Reihenfolge der items = Render-Reihenfolge; Vorhandensein = Mitgliedschaft.

Ein Pool-Button darf in MEHREREN Decks als Item liegen (je Deck eigene category/
style/hidden/Reihenfolge). Die Auswertung (``_resolved``) ist global per Button-id —
die Tablet-Ansicht schlägt pro Item ``resolved[item.button]`` nach. Das physische
Stream-Deck-Plugin nutzt nur den Pool (+ /resolved) und ignoriert Decks komplett.

Refresh: ein globaler Eval-Loop rechnet alle Buttons neu und pusht EINMAL. Ohne
``refresh_seconds`` läuft ein Button im globalen Takt (siehe ``set_tick``); mit
Override nur so oft wie angegeben (kann schneller ODER langsamer als global sein —
die Loop-Granularität passt sich ans kürzeste Intervall an). poll-Monitore haben
zusätzlich ihr eigenes HTTP-Cache-``interval`` (wie oft die URL neu geholt wird).

Pro State optional ein ``image`` (z.B. ``/static/sd_icons/mic-muted.png``):
ein fertiges, von der Host-App ausgeliefertes PNG, das das Plugin bildschirmfüllend
auf die Taste rendert (Text+Label gebacken). Ohne ``image`` fällt das Plugin auf
das Emoji+Titel-Canvas-Compositing (``icon``/``title``/``color``) zurück.

GENERISCHE Aktions-Typen (``action.type``) im Kern:
  • launch        {"path":"C:/…/app.exe","args":"…"}      → Programm/Datei/Verknüpfung starten
  • http          {"method":"POST","url":"...","body":{}} → beliebiger HTTP-Call
  • flag_toggle   {"flag":"do_not_disturb.flag"}          → Flag im runtime-Verzeichnis an/aus
  • flag_set      {"flag":"trigger.flag"}                 → Flag IMMER setzen (Konsument löscht es)
  • displayfusion {"profile":"3 Monitore"}                → DisplayFusion-Monitorprofil laden
  • media         {"action":"playpause"}                  → Media-Taste (playpause/next/prev/
                                                            volup/voldown/mute), Windows-nativ
  • hotkey        {"keys":"ctrl+shift+1"} ODER            → Makro/Tastenkürzel SYSTEM-WEIT senden
                  {"steps":[{"keys":"ctrl+1"},…]}            (Stream-Deck-Stil; löst globale Hotkeys
                                                            auch im Hintergrund aus, z.B. TikTok Live Studio)
  • none                                                   → reiner Anzeige-Button

GENERISCHE Monitor-Typen (``monitor.type``) — was die Button-Darstellung treibt:
  • flag          {"flag":"do_not_disturb.flag"}          → bool (Flag existiert)
  • file_field    {"file":"state.json","path":"is_live"}  → Wert aus lokaler JSON
  • sse_field     {"topic":"health","path":"level"}       → letztes Bus-Event
  • poll          {"url":"http://...","path":"a.b","interval":10}
                                                          → JSON von URL (periodisch)
  • displayfusion_profile {}                              → Name des aktiven DF-Profils
  • none                                                   → zustandslos

Eine Host-App kann über ``register_action`` / ``register_monitor`` (bzw. den Hook
``_register_extra_handlers``) weitere, app-spezifische Typen ergänzen.

State-Match (``states[].when.op``): any | truthy | falsy | eq | ne |
  gt | lt | gte | lte | contains. Erster passender State gewinnt, sonst
  ``default``.
"""
from __future__ import annotations

import asyncio
import functools
import json
import logging
import re
import secrets
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Optional, Sequence

from .obs import ObsDirect   # direkter obs-websocket-Client (lazy obsws — Import bleibt schlank)
from .hwinfo import HwinfoReader   # HWiNFO-Sensoren (Shared Memory / Registry, lazy + graceful)
from .frametime import FrametimeSource, set_deny_extra as _ft_set_deny, deny_extra as _ft_deny_extra   # PresentMon-FPS/Frametime (lazy-Sampler, graceful, erkannt) + config-erweiterbare Deny-Liste (§0)
from .wavelink import WaveLinkDirect   # Wave-Link-Audio-JSON-RPC (Mixes/Channels/Meter/Main; lazy)
from .obsbot_uvc import ObsBotUVC   # OBSBOT-Kamerasteuerung CENTER-FREI via rohes UVC (rein Python, echtes Readback)
from .weather import WeatherSource   # Wetter (Open-Meteo + IP-Auto-Standort, gratis/key-frei, gecacht, opt-in)
from .winaudio import WinAudio   # Windows-Standard-Ausgabegerät lesen/setzen (Core Audio/IPolicyConfig, lazy)
from .presets import button_preset as _button_preset   # Editor-/Generator-Vorlagen (Symbol + Logik je Typ)
from . import integrations as _integrations   # deklarative Integrations-Registry (Basis + Fremd-App; host-erweiterbar)
from .scene_media import resolve_media_file
from .bgprobe import BackgroundProbe   # Statusproben im eigenen Arbeiter (Anfrage wartet nie unbegrenzt)

log = logging.getLogger("deckcore")

# DeckCore ist standalone-fähig: KEINE Annahme über eine bestimmte Host-Verzeichnisstruktur.
# Basis-Pfade kommen über den Konstruktor (runtime_dir / flags_dir / files_base).
_PKG_DIR = Path(__file__).resolve().parent

_TICK_SEC = 1.5            # Default-Basis-Takt der Neuberechnung (global, einstellbar)
_TICK_MIN, _TICK_MAX = 0.3, 10.0   # Klemmgrenzen für die globale Rate
_AUDIO_PUSH_SEC = 1.0 / 15.0   # ~15 Hz: Live-Audio-Push (VU/Pegel) über SSE-Topic streamdeck:audio
_AUDIO_SUB_TTL = 12.0     # s — eine Panel-Audio-Subscription gilt so lange ohne Keepalive-Refresh
_REFRESH_MIN, _REFRESH_MAX = 0.3, 600.0   # Klemmgrenzen für den Pro-Button-Override
_HTTP_TIMEOUT = 4.0       # Sekunden für poll/http
# Abgelehnter Verbindungsaufbau (Dienst laeuft noch nicht): dasselbe Ziel (Schema/Host/Port) so
# lange nicht erneut anfragen. Unter Windows kostet jede Ablehnung auf 127.0.0.1 rund 2 s; zehn
# Tasten auf denselben Dienst hielten den Takt vor dem Stack-Start 20 s fest (Stream 30.10., F54).
_REFUSED_BACKOFF_SEC = 10.0
_COUPLING_RETRY_SEC = 60.0  # Kopplung: derselbe Wave-Link-Befehl fuer dieselbe Lage hoechstens so oft (Stream 17.12.2026)
# Stream 30.09. (F10): eine Neuberechnung aller Tasten dauerte im Stream 3-6 s und hing am
# Druck-Rueckweg. Ab dieser Dauer wird ein periodischer Takt mit Aufschluesselung geloggt
# (Druck-Laeufe immer) — die Messung entscheidet, welche Monitor-Art korrigiert wird.
_RECOMPUTE_LOG_MS = 500.0
# Startablauf: so lange wartet ``start()`` hoechstens auf den ersten Auswertungslauf (nur Cache-Werte).
_FIRST_EVAL_WAIT_SEC = 20.0


def _http_endpoint(url: str) -> str:
    """Ziel einer URL fuer die Ablehnungs-Pause: Schema, Host, Port (Pfad egal)."""
    try:
        parts = urllib.parse.urlsplit(str(url))
        return f"{parts.scheme}://{parts.hostname}:{parts.port or ''}"
    except ValueError:
        return str(url)


def _is_refused(exc: BaseException) -> bool:
    """Verbindungsaufbau abgelehnt (urllib verpackt ihn in URLError.reason)."""
    if isinstance(exc, urllib.error.URLError):
        exc = exc.reason if isinstance(exc.reason, BaseException) else exc
    return isinstance(exc, ConnectionRefusedError)
_JUKEBOX_WATCH_SEC = 5.0  # Ordnerwaechter der Jukebox-Bibliothek (Fingerabdruck, kein Dateiwatcher)
_LIBRARY_HOOK_MAX_WRITES = 3   # Host-Haken-Schreibrunden je Aenderung, dann gleicht der Waechter ab
_PROC_CACHE_TTL = 1.0     # Sekunden: streamdeck-interner Prozess-Status-Cache (Anti-tasklist-Sturm)

# Deck-Layout = PRO DECK (Raster/Stil). Jedes Deck hat sein EIGENES Layout (Spalten/Größe/
# Gap/Schrift) + eigene Stil-Defaults; pro Item (item.style im Deck) überschreibbar. Rein
# optisch — ändert KEINE Button-Funktion. cols=0 → responsiv (auto-fill).
# „hidden" ist KEINE Layout-Eigenschaft mehr → pro Item (item.hidden), weil ein Button auf
# Deck A sichtbar und auf Deck B ausgeblendet sein kann.
_LAYOUT_DEFAULT = {
    "cols": 0,            # 0 = auto (responsiv), sonst feste Spaltenzahl
    "button_size": 116,   # px Kachelgröße
    "gap": 12,            # px Abstand
    "font_scale": 1.0,    # Skalierung Icon/Titel/Label
    "free": False,        # True = freie Drag-Platzierung (gridstack, Item x/y) statt Kategorie-Auto-Flow
    # ── Stil-DEFAULTS des Decks (pro Item via item.style überschreibbar) ──
    "show_label": True,           # Button-Name anzeigen (Default)
    "label_pos": "bottom",        # "top" | "bottom" (Default)
    "show_title": True,           # großer Titel-Text anzeigen (Default)
    "frame": True,                # True = Kachel mit Rahmen/Box; False = nur Symbol (größer) (Default)
    "show_category_titles": True, # Kategorie-Überschriften am Deck anzeigen
}
_LAYOUT_BOUNDS = {  # (min, max) für die numerischen Felder
    "cols": (0, 16), "button_size": (60, 260), "gap": (0, 48), "font_scale": (0.6, 2.0),
}
_LAYOUT_BOOLS = ("show_label", "show_title", "frame", "show_category_titles", "free")
# Pro-Item-Stil-Felder (was ein Item im Deck an Stil überschreiben darf).
# title_pos = Position des großen Titel-Texts (über dem Bild), "top"|"bottom" (wie Stream Deck).
_STYLE_KEYS = ("frame", "label", "label_pos", "title", "title_pos", "placement")

# Kachel-Span im Touch-Panel — w = Spalten, h = Reihen (Default 1). ⚠ REIN ANZEIGE: das physische
# Stream-Deck-Plugin liest nur resolved[button] und rendert IMMER 1×1; Größe betrifft nur das Web-Panel.
# Geclampt auf sinnvolle Grenzen; nur >1 wird gespeichert (Default-Items bleiben byte-identisch).
_SPAN_W_MAX = 6
_SPAN_H_MAX = 6


def _clamp_span(v, hi: int) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return 1
    return 1 if n < 1 else (hi if n > hi else n)


# Freie Kachel-POSITION (x/y im Raster) — OPTIONAL. Nur gesetzt, wenn im Editor frei platziert; fehlt sie,
# rendert das Panel das Item per Auto-Flow (= bisheriges Verhalten). ⚠ Wie w/h: reine Panel-Eigenschaft.
_POS_MAX = 50


def _clamp_pos(v):
    """Rasterposition → int in [0, _POS_MAX] oder None (= keine Position gesetzt → Auto-Flow)."""
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return 0 if n < 0 else (_POS_MAX if n > _POS_MAX else n)


# Widget-Button-Darstellung (render=text|clock|readout) — opts = Schrift/Farbe/Uhr-Modus/Auto-Emoji + Größe, serverseitig auf
# erlaubte Werte begrenzt (_sanitize_opts). ⚠ reine Panel-Darstellung; das physische Plugin rendert resolved[button].
_WIDGET_FONTS = ("sans", "serif", "mono", "condensed", "rounded")
_CLOCK_MODES = ("digital", "analog")
# Kachel-Stile (Verzierung einer flachen Taste) — Whitelist fuer opts.skin; muss zu deck.css .s-* passen.
_TILE_SKINS = ("brackets", "neon", "double", "inset", "underline", "dashed", "gradient",
               "scan", "cut", "ring", "topbar", "plate", "cornerglow", "plain")
# Daten-Viz-Design-Varianten (opts.variant) — Union ALLER Typen (Graph/Gauge/Balken/Fader); ein Button hat
# genau einen render-Typ, der Renderer nimmt nur seine Werte. Muss zu deckstyle.js (*_VARIANTS) passen.
_VIZ_VARIANTS = ("classic", "neon", "minimal", "dashed", "bars", "gradient",
                 "ring", "half", "ticks", "segments", "striped", "flat", "glow", "modern")
# VU-Meter-Stile des Faders (opts.vu) — orthogonal zur Fader-Variante. Muss zu deckstyle.js VU_VARIANTS passen.
_VU_STYLES = ("segments", "bar", "line", "dots", "none")
# Theme-CSS-Variablen, die ein Deck-Theme-Override setzen darf (Farben). Muss zur Huelle (theme.js) +
# TouchDeck (THEME_VAR_KEYS) passen. Werte werden gegen _is_hex_color geprueft (import-sicher).
_THEME_VAR_KEYS = ("--bg", "--bg2", "--bg3", "--line", "--fg", "--muted",
                   "--accent", "--accent2", "--ok", "--warn", "--err", "--live",
                   "--off", "--vu-low", "--vu-mid", "--vu-high")
# Globaler „Look" (Deck-Verzierung) — generische deckcore-Einstellung, von BEIDEN Huellen (Cockpit + RigzDeck)
# im geteilten Editor gesetzt. Druck-Modi/Farb-Schluesselwoerter muessen zu deck.css passen.
_PRESS_MODES = ("ring", "innerglow", "backlight", "pop", "lift")
_LOOK_COLOR_KW = ("accent", "accent2", "ok", "warn", "err", "live", "off")
_LOOK_DEFAULT = {"tile": "brackets", "press": "ring", "pressColor": "accent2",
                 "folder": True, "folderColor": "#c8a44e", "frame": True, "colorMode": "source",
                 "graphWindow": 135, "longPressMs": 600, "longPressSlopPx": 16}


def _look_overrides(o) -> dict:
    """Nur die GUELTIGEN, gesetzten Look-Felder (Partial-Override). Basis fuer global (auf Default) UND
    per-Deck (nur die ueberschriebenen Keys; fehlende folgen global). Import-sicher (Whitelist + Farben)."""
    o = o if isinstance(o, dict) else {}
    out = {}
    if o.get("tile") in _TILE_SKINS:
        out["tile"] = o["tile"]
    if o.get("press") in _PRESS_MODES:
        out["press"] = o["press"]
    pc = o.get("pressColor")
    if pc in _LOOK_COLOR_KW or _is_hex_color(pc):
        out["pressColor"] = pc
    if "folder" in o:
        out["folder"] = bool(o.get("folder"))
    fc = o.get("folderColor")
    if fc in _LOOK_COLOR_KW or _is_hex_color(fc):
        out["folderColor"] = fc
    if "frame" in o:
        out["frame"] = bool(o.get("frame"))
    if o.get("colorMode") in ("source", "theme"):   # Daten-Viz-Farbmodus (HWiNFO-Familien): Quelle ODER Theme
        out["colorMode"] = o["colorMode"]
    pal = o.get("palette")                            # editierte Familien-Farben (nur gültige fam-Keys + Hex)
    if isinstance(pal, dict):
        clean = {k: v for k, v in pal.items() if k in _SMART and _is_hex_color(v)}
        if clean:
            out["palette"] = clean
    try:                                              # Graph-Verlaufsfenster in Sekunden (globaler Default + pro Deck)
        gw = o.get("graphWindow")
        if gw not in (None, ""):
            gw = float(gw)
            out["graphWindow"] = 5.0 if gw < 5 else (1800.0 if gw > 1800 else round(gw, 1))
    except (TypeError, ValueError):
        pass
    return out


def _clamp_long_press_ms(v) -> Optional[int]:
    """Halteschwelle fuer den langen Druck in ms (250..3000); ungueltig/leer -> None."""
    try:
        if v in (None, ""):
            return None
        n = int(float(v))
    except (TypeError, ValueError):
        return None
    return 250 if n < 250 else (3000 if n > 3000 else n)


def _clamp_long_press_slop_px(v) -> Optional[int]:
    """Bewegungstoleranz beim Halten in CSS-px (4..64); ungueltig/leer -> None.
    Mehr Fingerbewegung als das bricht einen langen Druck im Touch-Panel ab."""
    try:
        if v in (None, ""):
            return None
        n = int(float(v))
    except (TypeError, ValueError):
        return None
    return 4 if n < 4 else (64 if n > 64 else n)


def _sanitize_look(o) -> dict:
    """Globaler Look = Default + gueltige Overrides (immer alle Felder gefuellt).
    ``longPressMs``/``longPressSlopPx`` gelten NUR global (plus Schwelle je Taste) — keine Werte je
    Deck, weil das Elgato-Plugin keinen Deck-Kontext hat und ``resolved`` einen Eintrag je Taste liefert."""
    out = {**_LOOK_DEFAULT, **_look_overrides(o)}
    lp = _clamp_long_press_ms(o.get("longPressMs") if isinstance(o, dict) else None)
    if lp is not None:
        out["longPressMs"] = lp
    slop = _clamp_long_press_slop_px(o.get("longPressSlopPx") if isinstance(o, dict) else None)
    if slop is not None:
        out["longPressSlopPx"] = slop
    return out


# ── Client-Telemetrie der Tasten-Geste (docs/deck_long_press/DESIGN.md im Haupt-Repo) ──────────
# Das Touch-Panel meldet, WARUM eine Geste nichts ausgeloest hat (Abbruch/Verwerfen). Nur feste
# Schluessel und Aufzaehlungen, keine freien Texte, keine Geraete-/Personendaten. Technische
# Schutzgrenzen (keine Produktschwellen): Groesse je Meldung und Meldungen je Zeitfenster.
_CLIENT_EVENT_MAX_BYTES = 1024
_CLIENT_EVENT_WINDOW_S = 10.0
_CLIENT_EVENT_MAX_PER_WINDOW = 20
_CLIENT_EVENTS = ("abort", "ignored", "fire", "info")
_CLIENT_REASONS = ("cancel", "leave", "move", "swipe", "pending", "contextmenu", "lostcapture",
                   "dragstart", "threshold")
_CLIENT_POINTERS = ("touch", "mouse", "pen")
# Client-Messung (event=metrics, web/clientMetrics.js): eigene Drossel, damit sie die Gesten-Meldungen
# nie verdrängt; feste Zahlenfelder mit Bereich, sonst nichts. Eine Meldung je Seite und Minute.
_CLIENT_METRICS_WINDOW_S = 60.0
_CLIENT_METRICS_MAX_PER_WINDOW = 30
_CLIENT_METRICS_FIELDS = (("up_s", 0, 10**8), ("vis_s", 0, 3600), ("heap_kb", 0, 10**8), ("nodes", 0, 10**7),
                          ("anims", 0, 10**6), ("fps", 0, 1000), ("slow_frames", 0, 10**6),
                          ("max_gap_ms", 0, 10**8), ("lt_n", 0, 10**6), ("lt_ms", 0, 10**8), ("lt_max", 0, 10**8),
                          ("sse_msgs", 0, 10**8), ("sse_rc", 0, 10**6), ("vw", 0, 100000), ("vh", 0, 100000))
_CLIENT_PERF_MODES = ("ultra", "full", "balanced", "eco")
_CID_SAFE = re.compile(r"[^a-z0-9]")
_BID_SAFE = re.compile(r"[^A-Za-z0-9_.:\-]")
_SRC_SAFE = re.compile(r"[^a-z0-9_\-]")


def _clean_bid(v) -> str:
    return _BID_SAFE.sub("", str(v or ""))[:80]


def _clean_int(v, lo: int, hi: int) -> Optional[int]:
    try:
        n = int(round(float(v)))
    except (TypeError, ValueError, OverflowError):
        return None
    return lo if n < lo else (hi if n > hi else n)


def _press_source(v) -> str:
    """Herkunft eines Drucks fuer die Log-Zeile (z. B. ``panel``); nur [a-z0-9_-], max. 16."""
    return _SRC_SAFE.sub("", str(v or "").strip().lower())[:16]


def _is_hex_color(c) -> bool:
    c = str(c or "")
    if len(c) != 7 or c[0] != "#":
        return False
    try:
        int(c[1:], 16)
        return True
    except ValueError:
        return False


def _is_fam_color(c) -> bool:
    """Familien-Farb-Token ``fam:<key>`` (gpu/cpu/…) — löst sich im Frontend zur Quellen-Palette ODER zum
    Theme auf (--fam-* CSS-Vars). Ein generierter Familien-Look, KEIN manueller Override."""
    return isinstance(c, str) and c.startswith("fam:") and c[4:] in _SMART


def _is_color(c) -> bool:
    """Gueltige Button-/Look-/Fader-Farbe: Theme-Schluesselwort, Familien-Token (fam:<key>) ODER feste Hex."""
    return c in _LOOK_COLOR_KW or _is_fam_color(c) or _is_hex_color(c)


def _sanitize_opts(o) -> dict:
    o = o if isinstance(o, dict) else {}
    out = {}
    if o.get("font") in _WIDGET_FONTS:
        out["font"] = o["font"]
    if o.get("size") in ("s", "m", "l", "xl"):
        out["size"] = o["size"]
    if _is_color(o.get("color")):                      # Widget-/Readout-Akzent: Theme-Keyword ODER Hex
        out["color"] = o["color"]
    for k in ("bg", "vuLow", "vuMid", "vuHigh"):       # Per-Fader-Overrides (Hintergrund + 3 VU-Zonen)
        if _is_color(o.get(k)):
            out[k] = o[k]
    if o.get("mode") in _CLOCK_MODES:
        out["mode"] = o["mode"]
    if "seconds" in o:
        out["seconds"] = bool(o.get("seconds"))
    if "format24" in o:
        out["format24"] = bool(o.get("format24"))
    if "date" in o:
        out["date"] = bool(o.get("date"))              # Uhr: Datumszeile mit anzeigen
    if "frame" in o:
        out["frame"] = bool(o.get("frame"))            # Uhr/Status-Karte: Rahmen/Glow-Kachel (Default an) ein/aus
    if o.get("kind") in ("audio", "generic"):
        out["kind"] = o["kind"]                         # Status-Karte: Quelle fürs Auto-Emoji (🎧/🔊/📺 …)
    if "noIcon" in o:
        out["noIcon"] = bool(o.get("noIcon"))          # Status-Karte: Auto-/Symbol ausblenden (nur Wert)
    if o.get("skin") in _TILE_SKINS:
        out["skin"] = o["skin"]                         # Kachel-Stil (Rahmen/Glow/Muster) je Taste; leer = globaler Default
    if o.get("iconSrc") in ("wl", "glyph"):
        out["iconSrc"] = o["iconSrc"]                   # Fader-Symbolquelle: Wave-Link-Icon ODER einheitliches Glyph (leer=Auto)
    if o.get("nameLines") in (2, "2"):
        out["nameLines"] = 2                            # Fader-Name zweizeilig
    for k in ("nameK", "valK", "iconK"):                # Fader-Größen (Multiplikator 0.5..2.5)
        try:
            v = float(o.get(k))
            if 0.4 <= v <= 3 and abs(v - 1.0) >= 0.05:
                out[k] = round(v, 2)
        except (TypeError, ValueError):
            pass
    for k in ("min", "max"):                          # Gauge-Wertebereich
        try:
            if o.get(k) is not None and o.get(k) != "":
                out[k] = float(o[k])
        except (TypeError, ValueError):
            pass
    if isinstance(o.get("unit"), str) and o["unit"].strip():
        out["unit"] = o["unit"].strip()[:8]            # Gauge-/Balken-Einheit (°C, %, …)
    if "crit" in o:
        out["crit"] = bool(o.get("crit"))              # Kritisch-Rot (oberste 20%) ein/aus (False = z.B. Lüfter/Pumpe, hoch=gut)
    if o.get("orient") in ("h", "v"):
        out["orient"] = o["orient"]                     # Balken-Ausrichtung (horizontal/vertikal)
    # Graph (Sparkline) — jedes Element einzeln: Linie/Füllung/Punkt/Eckwerte an-aus, eigene Farben
    # (Theme-Keyword / fam:-Token / Hex), Linienstärke. Alle optional → fehlt = Default (Element an, Farbe folgt color).
    for k in ("line", "fill", "dot", "labels"):
        if k in o:
            out[k] = bool(o.get(k))
    for k in ("lineColor", "fillColor", "dotColor"):
        if _is_color(o.get(k)):
            out[k] = o[k]
    try:
        if o.get("lineWidth") not in (None, ""):
            lw = float(o["lineWidth"])
            out["lineWidth"] = 0.5 if lw < 0.5 else (6.0 if lw > 6 else lw)
    except (TypeError, ValueError):
        pass
    try:                                               # Graph-Verlaufsfenster in Sekunden pro Kachel; leer = folgt global
        w = o.get("window")
        if w not in (None, ""):
            w = float(w)
            out["window"] = 5.0 if w < 5 else (1800.0 if w > 1800 else round(w, 1))
    except (TypeError, ValueError):
        pass
    # 🎨 Design-Variante (rein kosmetisch, generisch je Viz-Typ). EIN Feld pro Button (ein Button hat genau
    # einen render-Typ) → Union-Whitelist; der jeweilige Renderer interpretiert seine Werte, fremde fallen auf
    # Klassisch zurück. ``vu`` = VU-Meter-Stil des Faders (orthogonal). ``showValue`` = Zahl ein/aus (Gauge/Balken).
    if o.get("variant") in _VIZ_VARIANTS:
        out["variant"] = o["variant"]
    if o.get("vu") in _VU_STYLES:
        out["vu"] = o["vu"]
    if "showValue" in o:
        out["showValue"] = bool(o.get("showValue"))
    return out


def _generated_label(prev_gen: dict, label: str, badge_icon: str) -> str:
    """Der Tastenname, den ein Mediathek-Generator zuletzt selbst gesetzt hat — oder ``""``.

    Neue Tasten merken ihn in ``_gen_title.label``. Aeltere kennen nur den generierten Tastentext
    (``title``: Titel, auf 26/28 Zeichen gekuerzt, evtl. mit Neu-Abzeichen); ein Name, der mit
    genau diesem Text beginnt, stammt vom Generator. Alles andere hat der Nutzer vergeben."""
    if not prev_gen or not label:
        return ""
    if "label" in prev_gen:
        return label if label == prev_gen.get("label") else ""
    base = str(prev_gen.get("title") or "")
    if badge_icon and base.startswith(badge_icon + " "):
        base = base[len(badge_icon) + 1:]
    if base and (label == base or (len(base) >= 26 and label.startswith(base))):
        return label
    return ""


def _artist_title(tr: dict) -> str:
    """Titel mit vorangestelltem Urheber (Metafeld ``artist``), falls der Titel ihn nicht schon
    traegt — fuer Sammel-Abschnitte, in denen Tracks verschiedener Stile nebeneinander liegen."""
    title = str(tr.get("title") or "")
    artist = str((tr.get("meta") or {}).get("artist") or "").strip()
    if not artist or title.lower().startswith(artist.lower()):
        return title
    return f"{artist}: {title}"


def _generated_stem_default(default, stem: str, icon: str, image: str, badge_icon: str) -> bool:
    """Ruhe-Beschriftung (``default``) einer Mediathek-Taste, die der Generator frueher aus dem
    Dateinamen gebaut hat: nur Symbol/Text/Farbe/Bild, Generator-Symbol, Farbe ``off``, eigenes
    Artwork, und die erste Textzeile ist der (evtl. auf 26/28 Zeichen gekuerzte) Dateiname."""
    if not isinstance(default, dict) or not stem or set(default) - {"icon", "title", "color", "image"}:
        return False
    if default.get("icon") != icon or default.get("color") != "off" or default.get("image", "") not in ("", image):
        return False
    first = str(default.get("title") or "").split("\n", 1)[0]
    if badge_icon and first.startswith(badge_icon + " "):
        first = first[len(badge_icon) + 1:]
    return bool(first) and (first == stem or (len(first) >= 26 and stem.startswith(first)))


# Kosmetik-Felder, die der NUTZER besitzt — beim Neu-Generieren eines bestehenden Buttons
# behalten (action/monitor + interne Marker bleiben die Funktions-Wahrheit des Generators).
_REGEN_PRESERVE_KEYS = ("label", "default", "states", "opts", "render", "color", "refresh_seconds", "_v", "pool_cat")

# Besitzer-Registry der generierten Buttons: Generator-Praefix → Integration. EINE Tabelle fuer alle
# Kern-Generatoren (``_integration_bid`` ist die Vorwaertsrichtung); Hosts und Mediatheken melden
# ihre Praefixe zur Laufzeit ueber ``register_owner_prefix`` bzw. ``register_library`` an. Ein
# Button ohne Besitzer gilt als handgemacht („Custom Buttons"); darum darf hier KEIN Generator fehlen.
_CORE_OWNER_PREFIXES: tuple[tuple[str, str], ...] = (
    ("wl_mix_", "wavelink"), ("wl_chan_", "wavelink"), ("wl_out_", "wavelink"),
    ("hw_", "hwinfo"),
    ("scene_", "obs"), ("obssrc_", "obs"), ("sceneflow_", "obs"),
    ("df_", "displayfusion"),
    ("obsbot_c", "obsbot"),
    ("wa_dev_", "audio"), ("wa_vol_", "audio"), ("app_", "audio"),
    ("folder_", "folders"), ("desktop_", "folders"),
    ("np_", "hotkey"),
)
# Feste Einzel-ids (kein Praefix-Muster).
_CORE_OWNER_IDS: dict[str, str] = {
    "wl_couple_toggle": "wavelink", "obs_stream": "obs", "obs_record": "obs",
    "pm_fps": "presentmon", "pm_frametime": "presentmon", "wa_master": "audio",
}


def _regen_preserve(existing: dict, fresh: dict) -> dict:
    """Einen per Generator/Sync neu gebauten Button (``fresh``) mit der USER-Kosmetik eines
    bereits bestehenden Buttons (``existing``) zusammenführen: ein „Sync" frischt die FUNKTION
    auf (action/monitor + interne ``_scene``/``_df_profile``-Marker), überschreibt aber NICHT
    mehr Symbol/Label/Icon/Farbe/PNG. Ohne das setzt jeder Wave-Link-/OBS-/DisplayFusion-Sync
    Custom-Symbole (🎚/🎙-Reset) und zugewiesene PNG-Icons auf die Generator-Defaults zurück."""
    if not isinstance(existing, dict):
        return fresh
    out = dict(fresh)  # Funktions-Wahrheit + Generator-Defaults als Basis …
    for k in _REGEN_PRESERVE_KEYS:  # … dann die vom User anpassbaren Felder beibehalten.
        if k in existing:
            out[k] = existing[k]
    return out


# Buttons mit AUSFÜHRENDER Aktion (Programm/Script starten · URL · Tastenmakro · Prozess/Ordner). Für den
# Import-Sicherheits-Hinweis: ein FREMDES Backup kann solche Buttons enthalten — sie laufen zwar erst beim
# DRÜCKEN (nie beim Import), aber der Nutzer soll vorab gewarnt sein, sie vor dem Drücken zu prüfen.
_EXEC_ACTIONS = {"launch", "open_folder", "http", "hotkey", "process_action", "run_script", "events_action"}


def _action_types(action, _depth: int = 0):
    """Alle Aktionstypen eines Aktionsbaums (inkl. verschachtelter ``multi``-Schritte)."""
    if not isinstance(action, dict) or _depth > 6:
        return
    t = str(action.get("type") or "")
    if t:
        yield t
    if t == "multi":
        for step in action.get("steps") or []:
            yield from _action_types(step, _depth + 1)


def _button_action_types(btn) -> set:
    """Aktionstypen von kurzem UND langem Druck einer Taste."""
    if not isinstance(btn, dict):
        return set()
    return set(_action_types(btn.get("action"))) | set(_action_types(btn.get("long_action")))


def _is_fader(btn) -> bool:
    return isinstance(btn, dict) and btn.get("render") == "fader"


def _retarget_track_refs(btn: dict, old_tid: str, new_tid: str) -> bool:
    """Alle Verweise einer Taste auf eine Track-Kennung umhaengen: Kurz-/Langdruck, Monitor und
    die Zustandsregeln (``<zustand>:<track>``), an denen die Taste beim Abspielen leuchtet.
    Rueckgabe: etwas geaendert."""
    changed = False
    for part in ("action", "long_action", "monitor"):
        p = btn.get(part)
        if isinstance(p, dict) and p.get("track") == old_tid:
            p["track"] = new_tid
            changed = True
    suffix = ":" + old_tid
    for st in btn.get("states") or []:
        when = st.get("when") if isinstance(st, dict) else None
        value = when.get("value") if isinstance(when, dict) else None
        if isinstance(value, str) and value.endswith(suffix):
            when["value"] = value[: -len(suffix)] + ":" + new_tid
            changed = True
    return changed


def _has_long_action(btn) -> bool:
    """Wirksamer langer Druck. Fader sind ausgenommen (Richard 26.09.: Tippen = Mute, Halten und
    Ziehen = Pegel — eine dritte Funktion wäre zu viel). Eine dort noch gespeicherte long_action
    bleibt erhalten (der Editor zeigt den Konflikt), wirkt aber nirgends."""
    if _is_fader(btn):
        return False
    la = btn.get("long_action") if isinstance(btn, dict) else None
    return isinstance(la, dict) and bool(str(la.get("type") or "").strip()) and la.get("type") != "none"


def _count_executable(buttons) -> int:
    return sum(1 for b in (buttons or []) if _button_action_types(b) & _EXEC_ACTIONS)


def _count_executable_events(plugins) -> int:
    """Ausfuehrbare Aktionen in den Ereignissen am Plugin-Button einer Sicherung (Import-Hinweis):
    sie laufen bei jedem Titel, ohne dass eine Taste sie zeigt (Strang deck-plugins-20261207-01)."""
    configs = (plugins or {}).get("configs") if isinstance(plugins, dict) else None
    n = 0
    for cfg in (configs or {}).values():
        events = (cfg or {}).get("events") if isinstance(cfg, dict) else None
        for acts in (events or {}).values() if isinstance(events, dict) else ():
            for a in acts if isinstance(acts, list) else ():
                if set(_action_types(a)) & _EXEC_ACTIONS:
                    n += 1
    return n


# ── Wave-Link-Button-Factory: EINE Wahrheit fürs Aussehen generierter WL-Buttons ──────
# Sowohl die „1-Klick"-Generatoren (populate_wavelink) ALS AUCH der Integrationen-Tab
# (integration_generate_selected) bauen exakt dieselben Wave-Link-Buttons. Diese reinen Helfer
# liefern die Button-FUNKTION (id/label/render/action/monitor/states/default); Platzierung
# (Deck-Item) + pool_cat setzt der Aufrufer. So kann das Aussehen nicht zwischen den beiden Wegen
# driften (sonst sähe „🎚 Wave-Link-Fader generieren" anders aus als das Anhaken im Tab). Die
# Farb-/Symbol-Konvention bleibt unverändert (grün=aktiv · grau=inaktiv).
def _wl_mix_def(mix_id: str, name: str) -> dict:
    return {"id": "wl_mix_" + _slug(mix_id), "label": name, "render": "fader",
            "action": {"type": "wavelink", "wl_action": "mix_mute", "mix_id": mix_id},
            "monitor": {"type": "wavelink_level", "target_type": "mix", "id": mix_id},
            "states": [], "default": {"icon": "🎚", "title": "{value}%", "color": "accent"}}


def _wl_chan_def(chan_id: str, name: str) -> dict:
    return {"id": "wl_chan_" + _slug(chan_id), "label": name, "render": "fader",
            "action": {"type": "wavelink", "wl_action": "channel_mute", "channel_id": chan_id},
            "monitor": {"type": "wavelink_level", "target_type": "channel", "id": chan_id},
            "states": [], "default": {"icon": "🎙", "title": "{value}%", "color": "accent2"}}


def _wl_out_def(dev_id: str, name: str) -> dict:
    return {"id": "wl_out_" + _slug(dev_id), "label": name,
            "action": {"type": "wavelink", "wl_action": "main_output",
                       "output_device_id": dev_id, "output_id": dev_id},
            "monitor": {"type": "wavelink_main_output", "output_device_id": dev_id},
            "states": [{"when": {"op": "truthy"}, "icon": "🔊", "title": name, "color": "ok"}],
            "default": {"icon": "🔈", "title": name, "color": "off"}}


def _wl_couple_def() -> dict:
    return {"id": "wl_couple_toggle", "label": "Kopplung Win↔WL",
            "action": {"type": "flag_toggle", "flag": "wavelink_follow_default.flag"},
            "monitor": {"type": "flag", "flag": "wavelink_follow_default.flag"},
            "states": [{"when": {"op": "truthy"}, "icon": "🔗", "title": "Kopplung AN", "color": "ok"}],
            "default": {"icon": "🔓", "title": "Kopplung AUS", "color": "off"}}


def _obs_scene_def(bid: str, name: str, active_color: str = "ok", idle_color: str = "off") -> dict:
    """OBS-Szenen-Wechsel-Button (Aktiv-Highlight via obs_scene-Monitor). Wird von populate_obs_scenes
    UND generate_obs_scene_buttons genutzt → EINE Wahrheit. ``bid`` bestimmt der Aufrufer (Slug-
    Kollisions-Logik); ``pool_cat``/Deck-Platzierung setzt ebenfalls der Aufrufer."""
    return {"id": bid, "label": name, "_scene": name,
            "action": {"type": "obs", "obs_action": "scene", "scene": name},
            "monitor": {"type": "obs_scene"},
            "states": [{"when": {"op": "eq", "value": name}, "icon": "📺", "title": name, "color": active_color}],
            "default": {"icon": "🎬", "title": name, "color": idle_color}}


_NUMPAD_SKIN = {"skin": "plate"}   # „Tasten-Platte"-Look (Keycap) für alle Ziffernblock-Kacheln


def _numpad_dual_def(bid: str, token: str, digit: str, nav_icon: str, nav_color: str = "accent2") -> dict:
    """Dual-Funktions-Ziffernblock-Kachel (0-9 + Dezimal): sendet immer die echte Keypad-Usage (Windows
    macht je nach NumLock Zahl ODER Navigation). Die ANZEIGE folgt dem ``lock_state``-Monitor: NumLock an
    → Ziffer-Glyph (gross/zentriert wie die Steuertasten); NumLock aus → Navigations-Glyph (theme-farbig)."""
    digit_icon = "g:num-dot" if digit == "." else "g:num-" + digit
    return {"id": bid, "label": digit, "opts": dict(_NUMPAD_SKIN),
            "action": {"type": "hotkey", "keys": token, "send_via": "arduino"},
            "monitor": {"type": "lock_state", "key": "numlock"}, "render": "value",
            "states": [{"when": {"op": "eq", "value": "off"}, "icon": nav_icon, "title": "", "color": nav_color}],
            "default": {"icon": digit_icon, "title": "", "color": "accent"}}


def _numpad_ctrl_def(bid: str, token: str, glyph: str) -> dict:
    """Steuer-/Rechen-Taste (÷ × − + ⏎) — Funktion IMMER gleich, unabhängig von NumLock. Glyph statt Text.
    Monitor ``arduino_status`` → Kachel wird rot, wenn das HID-Board nicht erreichbar ist."""
    return {"id": bid, "label": "", "opts": dict(_NUMPAD_SKIN),
            "action": {"type": "hotkey", "keys": token, "send_via": "arduino"},
            "monitor": {"type": "arduino_status"}, "render": "value",
            "states": [{"when": {"op": "eq", "value": "unavailable"}, "icon": glyph, "title": "", "color": "err"}],
            "default": {"icon": glyph, "title": "", "color": "accent"}}


def _numpad_numlock_def(bid: str) -> dict:
    """NumLock-Umschalter mit LED-Anzeige: grünes Schloss (zu) wenn an (Zahlenmodus), gedämpftes offenes
    Schloss wenn aus (Navigationsmodus). Toggelt den echten Windows-NumLock → alle Dual-Kacheln flippen mit."""
    return {"id": bid, "label": "NumLock", "opts": dict(_NUMPAD_SKIN),
            "action": {"type": "hotkey", "keys": "numlock", "send_via": "arduino"},
            "monitor": {"type": "lock_state", "key": "numlock"}, "render": "value",
            "states": [{"when": {"op": "eq", "value": "on"}, "icon": "g:lock", "title": "", "color": "ok"}],
            "default": {"icon": "g:unlock", "title": "", "color": "off"}}


_SCENE_SUGGEST_BLUE = "#4ea1ff"   # festes Blau für „wahrscheinlich nächste" (Ampel-Logik, theme-unabhängig)


def _scene_suggest_def(bid: str, name: str) -> dict:
    """„Logischer" Szenen-Button: wechselt zur Szene UND hebt sich kontextabhängig hervor (scene_suggest-
    Monitor liefert current/suggested/return/idle aus aktueller Szene + Ablauf-Graph + Verlauf). Ampel-Logik:
    aktive Szene = GRÜN (current), wahrscheinlich-nächste = BLAU + blinkt (suggested), die Rücksprung-Szene =
    ROT + blinkt (return, nur wenn aus einer Pausen-Szene gewählt), der Rest ausgegraut — aber IMMER klickbar."""
    ic = _scene_icon(name)   # passendes Glyph je Szene (Gamepad/Chat/Coffee/Cam/…) — Symbol = Szenen-Identität,
    # Pool-Kategorie wie die importierten Szenen-Buttons — beides sind OBS-Szenen (sonst „Ohne Kategorie").
    return {"id": bid, "label": name, "_scene": name, "pool_cat": "OBS-Szenen",   # die FARBE (grün/blau/rot) trägt den Zustand, kein „Pfeil überall".
            "action": {"type": "obs", "obs_action": "scene", "scene": name},
            "monitor": {"type": "scene_suggest", "scene": name},
            "states": [
                {"when": {"op": "eq", "value": "current"}, "icon": ic, "title": name, "color": "ok"},
                {"when": {"op": "eq", "value": "suggested"}, "icon": ic, "title": name, "color": _SCENE_SUGGEST_BLUE, "blink": True},
                {"when": {"op": "eq", "value": "return"}, "icon": ic, "title": name, "color": "err", "blink": True},
            ],
            "default": {"icon": ic, "title": name, "color": "off"}}


# Szenen-Rollen rein per Stichwort im NAMEN (mehrsprachig, generisch — KEINE festen Szenennamen, kein
# Hardcoding). Reihenfolge = Spezifität (erster Treffer gewinnt).
_SCENE_ROLE_KW = (
    # „exclusive" ZUERST: On-Demand-Szenen (VDO Ninja-Gast-Cam o.ä.) kommen nur im Bedarfsfall vor → sie
    # dürfen NIE als wahrscheinlich-nächste vorgeschlagen werden. Vor „chat" prüfen (sonst fängt „cam"/„ninja cam").
    ("exclusive", ("vdo", "ninja", "gast", "guest", "co-host", "cohost", "remote")),
    ("start", ("start", "begin", "warte", "soon", "intro", "bald", "gleich")),
    ("end", ("end", "ende", "outro", "tschü", "tschau", "bye", "credits", "abspann")),
    ("pause", ("brb", "right back", "gleich zurück", "coffee", "kaffee", "pause", "break", "bbl", "afk")),
    ("recap", ("recap", "rückblick", "ruckblick", "zusammenfass", "replay", "highlight")),
    ("capture", ("game", "capture", "gameplay", "spiel", "konsole", "console", "switch",
                 "ps5", "ps4", "playstation", "xbox", "gaming", "ingame", "in-game")),
    ("chat", ("chat", "talk", "just chatting", "irl", "cam", "face", "webcam", "reden")),
)


def _scene_role(name: str) -> str:
    s = (name or "").lower()
    for role, kws in _SCENE_ROLE_KW:
        if any(w in s for w in kws):
            return role
    return "other"


# Passendes Symbol je Szene aus der Glyph-Bibliothek (g:<name>, siehe web/icons.jsx) — Stichwort-getrieben,
# Rolle als Fallback. Generisch (keine festen Szenennamen); jedes Symbol im Editor überschreibbar. Reihenfolge
# = Spezifität (erster Treffer gewinnt). Muss zu vorhandenen GLYPHS-Keys passen.
_SCENE_ICON_KW = (
    (("coffee", "kaffee"), "g:coffee"),
    (("co-host", "cohost", "co host"), "g:users"),                          # Gastgeber + Co-Host = zwei Personen
    (("jukebox", "musik", "music", "song", "playlist", " dj"), "g:music"),
    (("recap", "replay", "rückblick", "ruckblick", "highlight", "mp4", "clip"), "g:film"),
    (("vdo", "ninja", "handycam", "webcam", "guest", "gast", "cam"), "g:video"),
    (("monitor", "bildschirm", "screen", "desktop", "display"), "g:monitor"),   # Bildschirm-/Monitoraufnahme (vor „capture")
    (("game", "gaming", "konsole", "console", "ps5", "ps4", "xbox", "switch", "ingame", "in-game", "spiel", "capture"), "g:gamepad"),
    (("chat", "talk", "irl", "reden", "face"), "g:message-circle"),
    (("mic", "voice", "podcast", "audio", "sound", " ton"), "g:sliders"),
    (("brb", "right back", "afk", "pause", "break", "bbl"), "g:pause"),
    (("start", "begin", "soon", "intro", "bald", "warte"), "g:rocket"),
    (("end", "ende", "outro", "bye", "credits", "abspann"), "g:flag"),
)
_SCENE_ICON_ROLE = {"start": "g:rocket", "chat": "g:message-circle", "capture": "g:gamepad",
                    "pause": "g:pause", "recap": "g:film", "end": "g:flag", "exclusive": "g:video"}


def _scene_icon(name: str, role: str = "") -> str:
    """Glyph (g:<name>) das zur Szene passt: erst Stichwörter, sonst die Rolle, sonst ein neutraler Monitor."""
    n = (name or "").lower()
    for kws, ic in _SCENE_ICON_KW:
        if any(w in n for w in kws):
            return ic
    return _SCENE_ICON_ROLE.get(role or _scene_role(name), "g:monitor")


def _default_scene_flow(names: list) -> dict:
    """Sinnvoller Standard-Ablauf-Graph aus den Szenen-NAMEN (Schlagwort-Heuristik, generisch).
    ``map``: von-Szene → wahrscheinlich-nächste Szenen; ``return``: Pausen-Szenen (BRB/Coffee …),
    die per Verlauf zur vorherigen Szene zurückspringen. Rein als editierbarer Default gedacht."""
    names = [str(n) for n in (names or []) if str(n).strip()]
    roles = {n: _scene_role(n) for n in names}
    by: dict[str, list] = {}
    for n in names:
        by.setdefault(roles[n], []).append(n)
    chat, cap = by.get("chat", []), by.get("capture", [])
    pause, end = by.get("pause", []), by.get("end", [])
    recap = by.get("recap", [])
    main = chat + cap                                  # die „Haupt"-Szenen des Streams
    nxt: dict[str, list] = {}
    for n in names:
        r = roles[n]
        if r == "start":
            cand = chat or main
        elif r == "chat":
            cand = cap + pause + recap + end
        elif r == "capture":
            cand = chat + pause + recap + end
        elif r in ("recap", "exclusive", "other"):     # exclusive (VDO/Gast): eigener Rückweg zu den Haupt-Szenen
            cand = main or [x for x in names]
        else:                                          # pause/end: Rücksprung bzw. Schluss → kein Vorwärts-Default
            cand = []
        # On-Demand-Szenen (exclusive) NIE als Vorschlag bei IRGENDWEM (sie kommen nur im Bedarfsfall).
        seen: set = set()
        nxt[n] = [x for x in cand if x != n and roles.get(x) != "exclusive" and not (x in seen or seen.add(x))]
    return {"map": {k: v for k, v in nxt.items() if v}, "return": pause}


def _sanitize_scene_flow(o) -> dict:
    """Ablauf-Graph säubern: ``map`` = {Szenenname: [Szenennamen]}, ``return`` = [Szenennamen]
    (nur nicht-leere Strings; import-/eingabe-sicher)."""
    o = o if isinstance(o, dict) else {}
    out_map: dict[str, list] = {}
    raw_map = o.get("map") if isinstance(o.get("map"), dict) else {}
    for k, v in raw_map.items():
        ks = str(k).strip()
        if not ks or not isinstance(v, (list, tuple)):
            continue
        tos = [str(x).strip() for x in v if str(x).strip()]
        if tos:
            out_map[ks] = tos
    rets = ([str(x).strip() for x in o.get("return") if str(x).strip()]
            if isinstance(o.get("return"), (list, tuple)) else [])
    return {"map": out_map, "return": rets}


def _winaudio_master_def(bid: str) -> dict:
    """Windows-Lautstärke-Fader (Ziehen=Lautstärke, Tippen=Mute, Live-VU). WELCHES Gerät der Fader
    regelt, wählt man danach an der Aktion. Wird von populate_winaudio_volume UND dem Integrationen-Tab
    genutzt; ``pool_cat``/Deck-Platzierung setzt der Aufrufer."""
    return {"id": bid, "label": "Windows-Lautstärke", "render": "fader",
            "action": {"type": "winaudio", "wa_action": "toggle_mute"},
            "monitor": {"type": "winaudio_volume"},
            "states": [], "default": {"icon": "🔊", "title": "{value}%", "color": "ok"}}


def _winaudio_device_def(dev_id: str, name: str) -> dict:
    """Standard-Ausgabegerät-Umschalt-Button (set_default; grün, wenn dieses Gerät aktiv ist). EINE
    Wahrheit für den Integrationen-Tab UND den Schnellstart-Ausgabegerät-Ordner."""
    return {"id": "wa_dev_" + _slug(dev_id), "label": name,
            "action": {"type": "winaudio", "wa_action": "set_default", "device_name": name},
            "monitor": {"type": "winaudio_default", "device_name": name},
            "states": [{"when": {"op": "truthy"}, "icon": "🔊", "title": name, "color": "ok"}],
            "default": {"icon": "🔈", "title": name, "color": "off"}}


def _clamp_num(v, lo, hi, fallback):
    try:
        return max(lo, min(hi, type(fallback)(v)))
    except (TypeError, ValueError):
        return fallback


def _clamp_tick(value: Any, fallback: float = _TICK_SEC) -> float:
    try:
        return max(_TICK_MIN, min(_TICK_MAX, float(value)))
    except (TypeError, ValueError):
        return fallback


def _clamp_refresh(value: Any) -> Optional[float]:
    """Pro-Button-Refresh-Override klemmen. None = kein Override (globaler Takt)."""
    if value is None or value == "":
        return None
    try:
        return max(_REFRESH_MIN, min(_REFRESH_MAX, float(value)))
    except (TypeError, ValueError):
        return None

# Fertige State-Icons (288×288-PNG mit gebackenem Text+Label), ausgeliefert von
# der Host-App unter /static/sd_icons/. Das Plugin lädt das Bild und rendert es
# bildschirmfüllend auf die Taste (ersetzt das Emoji+Titel-Canvas-Compositing).
_ICON = "/static/sd_icons/"   # + "<name>.png"

# ── Decks: eigenständige Ansichts-TEMPLATES (Shared-Pool-Modell, 2026-06-13/v2) ──────
# Ein Deck ist ein komplett unabhängiges Tablet-Panel mit EIGENEM Layout (Raster/Größe/
# Gap/Schrift/Stil-Defaults), EIGENEN Kategorien und einer geordneten ITEM-Liste. Ein Item
# referenziert per ``button`` einen Button aus dem GLOBALEN Funktions-Pool und trägt die
# DECK-spezifische Platzierung (category / style / hidden). Damit darf derselbe Pool-Button
# auf MEHREREN Decks liegen — je Deck anders platziert/gestylt. Die Button-DEFINITIONEN
# (action/monitor/states) sind global (Pool) und kennen kein Deck. Die physische Stream-
# Deck-Hardware ignoriert Decks (jede Taste referenziert eine Button-id direkt) — Decks sind
# rein eine Tablet-/Touch-Ansichts-Sache. Das Default-Deck kann nie gelöscht werden.
_DEFAULT_DECK = "main"
_DEFAULT_DECK_META = {"id": _DEFAULT_DECK, "label": "Hauptdeck", "icon": "🎛"}

# obs_scene-Monitor: ein GEMEINSAMER Cache der aktiven OBS-Szene für ALLE Szenen-Buttons
# (statt pro-Button-Poll). Quelle = der billige In-Memory-Snapshot von obs_control über
# /api/obs/current_scene (kein OBS-WebSocket-Call pro Abfrage). URL aus ``self_base_url``.
_OBS_SCENE_TTL = 1.0   # s

# ── DisplayFusion-Integration ─────────────────────────────────────────────────
# Monitor-Profile liegen in der Registry unter HKCU\…\DisplayFusion\MonitorConfig\<guid>
# (Value ``Name`` = Profilname, ``DateTimeLastUsedUTC`` = .NET-Ticks des letzten Ladens).
# Das zuletzt geladene Profil = „aktives" Profil (Highlight). Geladen wird per
# ``DisplayFusionCommand.exe -monitorloadprofile "<Name>"``.
_DF_REG_PATH = r"Software\Binary Fortress Software\DisplayFusion\MonitorConfig"
_DF_CMD_CANDIDATES = (
    r"C:\Program Files\DisplayFusion\DisplayFusionCommand.exe",
    r"C:\Program Files (x86)\DisplayFusion\DisplayFusionCommand.exe",
)
_DF_ACTIVE_TTL = 2.0   # s — Cache für das aktive Profil (Eval-Loop)


def _df_command_path() -> Optional[str]:
    for p in _DF_CMD_CANDIDATES:
        if Path(p).exists():
            return p
    return None


def _df_list_profiles() -> list[dict]:
    """Alle DisplayFusion-Monitor-Profile aus der Registry: [{name, last_used}], aktiv-sortiert.
    Aktiv = größtes DateTimeLastUsedUTC (zuletzt geladen)."""
    try:
        import winreg
    except Exception:  # noqa: BLE001
        return []
    out: list[dict] = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _DF_REG_PATH) as base:
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(base, i)
                except OSError:
                    break
                i += 1
                try:
                    with winreg.OpenKey(base, sub) as k:
                        name = _df_reg_val(k, "Name")
                        if not name:
                            continue
                        try:
                            last = int(_df_reg_val(k, "DateTimeLastUsedUTC") or 0)
                        except (TypeError, ValueError):
                            last = 0
                        out.append({"name": str(name), "last_used": last})
                except OSError:
                    continue
    except OSError:
        return []
    out.sort(key=lambda p: p["last_used"], reverse=True)
    for idx, p in enumerate(out):
        p["active"] = (idx == 0 and p["last_used"] > 0)
    return out


def _df_reg_val(key, name: str):
    import winreg
    try:
        v, _ = winreg.QueryValueEx(key, name)
        return v
    except OSError:
        return None


_ICON_PNG_CACHE: dict = {}   # exe-Pfad(lower) -> PNG-Bytes | None (App-Icon, einmal extrahiert)


def _extract_icon_png(exe_path: str):
    """App-Icon einer ``.exe`` als PNG-Bytes (Windows, PowerShell ExtractAssociatedIcon, 32px). Pro exe
    gecacht; None, wenn nicht extrahierbar (kein Windows / kein Icon / Fehler) — Aufrufer fällt dann auf
    Emoji/Titel zurück."""
    key = (exe_path or "").strip().lower()
    if not key:
        return None
    if key in _ICON_PNG_CACHE:
        return _ICON_PNG_CACHE[key]
    png = None
    try:
        import os, subprocess, tempfile
        tmp = os.path.join(tempfile.gettempdir(), "dc_appicon_%x.png" % (abs(hash(key)) & 0xFFFFFFFF))
        esc, tesc = exe_path.replace("'", "''"), tmp.replace("'", "''")
        ps = ("Add-Type -AssemblyName System.Drawing;"
              "$i=[System.Drawing.Icon]::ExtractAssociatedIcon('%s');"
              "if($i){$i.ToBitmap().Save('%s',[System.Drawing.Imaging.ImageFormat]::Png)}" % (esc, tesc))
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                       capture_output=True, timeout=15, creationflags=0x08000000 if os.name == "nt" else 0)
        if os.path.exists(tmp):
            with open(tmp, "rb") as f:
                png = f.read() or None
            try:
                os.unlink(tmp)
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        png = None
    _ICON_PNG_CACHE[key] = png
    return png


def _slug(s: str) -> str:
    """ASCII-Slug für Button-/Deck-IDs (a-z0-9 + Unterstrich), wie die Frontend-Normierung."""
    out: list[str] = []
    for ch in str(s).strip().lower():
        if ("a" <= ch <= "z") or ("0" <= ch <= "9"):
            out.append(ch)
        elif out and out[-1] != "_":
            out.append("_")
    return "".join(out).strip("_") or "x"


# ── Smart-Import / Klassifizierung (mehrsprachig DE/EN) → zwei ORTHOGONALE Achsen statt starrer
#    Keyword-Reihenfolge: KOMPONENTE (per Name) × MESSART (per Einheit). Daraus folgen Kategorie, Render,
#    Wertebereich und Familien-Farbe. So zieht JEDER HWiNFO-Import ein fertig gestyltes, sortiertes Deck aus
#    der EIGENEN Hardware (kein fester Sensorname). Hardware-agnostisch: Lüfter ≠ Wasserkühlung; Wasser/Radiator
#    nur über echte Loop-Begriffe. Bereiche = Typ-Defaults (Feintuning via Editor / Auto-Bereich).
#
# Familien-Palette (Quellen-Farben). Generierte Kacheln tragen das Token ``fam:<key>`` statt einer Hex →
# das Frontend (resolveColor + ``--fam-*``-CSS-Vars) löst es zur Quellen-Palette ODER zum Theme auf (Modus
# umschaltbar, ohne die Kachel neu zu bauen). Ein echter manueller Farb-Override ist eine Hex/Theme-Keyword
# (≠ ``fam:*``) und bleibt davon unberührt.
_SMART = {"gpu": "#35d07f", "cpu": "#e0a92e", "ram": "#1fc9b0", "board": "#b07cf0", "power": "#f5d423",
          "fan": "#5bb0ff", "water": "#3a9bf0", "radiator": "#37c6e0", "storage": "#e0773a",
          "net": "#7cc4f0", "other": "#8aa0b8"}
# Kategorie-Reihenfolge — EINE Wahrheit für Smart-Import, Integrations-Gruppierung und Dashboard.
_HW_FAM_ORDER = ["🟢 GPU", "🟡 CPU", "🧠 RAM", "🧩 Mainboard", "🔌 Strom",
                 "🌀 Lüfter", "💧 Wasserkühlung", "🔆 Radiator", "💾 Festplatten", "🌐 Netzwerk", "📊 Sensoren"]
_FAM_CAT = {"gpu": ("🟢 GPU", "gpu"), "cpu": ("🟡 CPU", "cpu"), "ram": ("🧠 RAM", "ram"),
            "board": ("🧩 Mainboard", "board"), "power": ("🔌 Strom", "power"), "fan": ("🌀 Lüfter", "fan"),
            "water": ("💧 Wasserkühlung", "water"), "radiator": ("🔆 Radiator", "radiator"),
            "storage": ("💾 Festplatten", "storage"), "net": ("🌐 Netzwerk", "net"), "other": ("📊 Sensoren", "other")}


def _hw_component(n: str, group: str = "") -> str:
    """Komponente aus HWiNFO-GRUPPE (stärkstes Signal) + Name — mehrsprachig, Reihenfolge = Spezifität.
    Die Gruppe trennt, was der Name allein nicht kann: Drive-Raten/Wasser-Temps haben generische Namen
    (Identität steckt in „Drive: …"/„Aqua …"), und iGPU/NPU/FPS-Overlays/WHEA sind Nebenkomponenten, die
    NICHT in die kuratierten Familien gehören (→ ``other`` = 📊 Sensoren, nur unter „Alle" sichtbar)."""
    n = (n or "").lower()
    g = (group or "").lower()
    has = lambda *ws: any(w in n for w in ws)    # noqa: E731
    ghas = lambda *ws: any(w in g for w in ws)   # noqa: E731
    # 1) Gruppe zuerst (eindeutig, wo der Name generisch ist).
    if ghas("igpu", "npu", "rtss", "presentmon", "whea", "hardware error"):
        return "other"   # bewusst NICHT-kuriert: integrierte GPU / NPU / FPS-Overlay / WHEA
    if ghas("dgpu", "geforce", "radeon", "nvidia"):
        return "gpu"
    if g.startswith("drive") or ghas("s.m.a.r.t"):
        return "storage"
    if ghas("dimm", "zeitangaben", "memory timing"):
        return "ram"
    if g.startswith("system:"):
        return "ram"   # „System: <Board>" trägt physikalischen/virtuellen Speicher + Page File
    if ghas("netzwerk", "network", "ethernet", "wi-fi", "wlan"):
        return "net"
    if ghas("aqua", "octo", "quadro", "highflow", "d5 next", "farbwerk", "mps", "corsair", "nzxt", "kraken"):
        return "water"   # Wasserkühlungs-Controller (Lüfter darauf → _smart_classify routet via Messart trotzdem auf 🌀)
    if ghas("nuvoton", "nct", "(intel pch)", "superio", "it86", "it87"):
        return "board"
    if g.startswith("cpu ") or ghas("core ultra", "ryzen", ": dts", "c-state", "enhanced", "processor"):
        return "cpu"
    if ghas("gpu"):
        return "gpu"
    # 2) Name-Fallback (gruppen-lose Aufrufe / Sensoren ohne Gruppe).
    if has("gpu", "grafik", "graphics", "vram", "geforce", "radeon", "video"):
        return "gpu"
    if has("cpu", "kern", "core", "prozessor", "package", "paket", "ryzen", "ccd", "tctl", "tdie", "tjmax"):
        return "cpu"
    if has("nvme", "ssd", "hdd", "festplatt", "laufwerk", "disk", "drive", "datenträg"):
        return "storage"
    if has("ethernet", "network", "netzwerk", "wlan", "wi-fi", "wifi"):
        return "net"
    if has("mainboard", "motherboard", "chipsatz", "chipset", "board", "vrm", "pch", "mosfet"):
        return "board"
    if has("ram", "arbeitsspeicher", "dimm", "spd"):
        return "ram"
    if has("memory", "speicher"):   # generisch „Memory/Speicher" (GPU-VRAM ist oben schon abgefangen) → RAM
        return "ram"
    return "none"


def _hw_measure(n: str, u: str) -> str:
    """Messart aus Einheit (+ Namens-Hinweise). Steuert Render + Default-Bereich."""
    has = lambda *ws: any(w in n for w in ws)   # noqa: E731
    if u.startswith("°") or u in ("c", "grad", "celsius", "f", "fahrenheit"):
        return "temp"
    if u == "%":
        return "load"
    if u in ("rpm", "u/min"):
        return "fan"
    if u in ("l/h", "lph", "l/min", "gpm"):
        return "flow"
    if u in ("w", "watt"):
        return "power"
    if u in ("v", "volt", "mv"):
        return "voltage"
    if u in ("a", "amp", "ampere", "ma"):
        return "current"
    if u in ("mhz", "ghz", "khz"):
        return "clock"
    if u in ("mb/s", "gb/s", "kb/s", "mbit/s", "mbps", "gbit/s", "gt/s", "b/s"):
        return "rate"
    if u in ("mb", "gb", "kb", "tb", "mib", "gib"):
        return "fill" if has("used", "belegt", "usage", "auslast", "commit", "alloc") else "other"
    if u in ("ms", "fps"):
        return "rate"
    return "other"


# Default-Wertebereiche je (Messart, Komponente) — luft-normal, NICHT wasserkühlungs-exklusiv. (min, max, crit).
def _hw_range(meas: str, fam: str, is_f: bool) -> tuple:
    if meas == "temp":
        if is_f:   # Fahrenheit-Skala (sonst wirkte 90 „kalt")
            return ((77, 194, True) if fam == "gpu" else (68, 203, True) if fam == "cpu"
                    else (68, 131, True) if fam in ("water", "radiator") else (68, 212, True))
        return ((25, 90, True) if fam == "gpu" else (20, 95, True) if fam == "cpu"
                else (20, 55, True) if fam in ("water", "radiator") else (20, 100, True) if fam == "board"
                else (20, 90, True))
    if meas == "load":
        return (0, 100, True)
    if meas == "power":
        return ((0, 600, True) if fam == "gpu" else (0, 250, True) if fam == "cpu"
                else (0, 300, True) if fam == "power" else (0, 500, True))
    if meas == "fan":
        return (0, 6000, False) if fam == "water" else (0, 2200, False)   # Pumpe schneller; Lüfter/Radiator luft-normal
    if meas == "flow":
        return (0, 300, False)
    return (0, 100, True)


def _smart_classify(name: str, unit: str, group: str = "") -> dict:
    """→ {render, color, cat, fam, component, measure, opts}. `color` = Familien-Hex (Back-Compat),
    `fam` = Token-Schlüssel (für ``fam:<fam>``). `opts` = None bei Stat. ``group`` = HWiNFO-Sensorgruppe
    (schärft die Komponente: Drive/Wasser/DIMM/iGPU/NPU sind über den Namen allein nicht trennbar)."""
    n = (name or "").lower()
    u = (unit or "").lower().strip()
    has = lambda *ws: any(w in n for w in ws)   # noqa: E731
    comp = _hw_component(n, group)
    meas = _hw_measure(n, u)
    is_pumpish = has("wasser", "water", "coolant", "kühl", "kuhl", "loop", "mora", "aio", "pump", "pumpe", "durchfluss")
    is_rad = has("radiator")
    # Familie: Lüfter/Durchfluss zuerst (sie überschreiben die Komponente — alle Lüfter zusammen, nicht unter CPU/GPU),
    # dann un-zugeordnete Elektrik → Strom, sonst die Komponente.
    if meas == "fan":
        fam = "radiator" if is_rad else ("water" if is_pumpish else "fan")
    elif meas == "flow":
        fam = "water"
    elif comp == "none" and (is_pumpish or is_rad):   # Coolant/Radiator-Temp ohne Komponenten-Name = Wasserseite
        fam = "water"
    elif meas in ("power", "voltage", "current") and comp == "none":
        fam = "power"
    elif comp != "none":
        fam = comp
    else:
        fam = "other"
    cat, famkey = _FAM_CAT[fam]
    color = _SMART.get(famkey, _SMART["other"])   # Hex (Back-Compat fürs `color`-Feld); Kacheln nutzen das Token
    coltok = "fam:" + famkey                        # Familien-Token → Frontend löst zur Palette/zum Theme auf

    def ret(render, opts):
        # Graph/Stat tragen die Familienfarbe jetzt AUCH als `fam:`-Token in den Opts (wie Gauge/Bar) → das
        # Frontend löst sie live zur Palette/zum Theme auf (theme-follow). Gauge/Bar setzen ihre Farbe schon
        # selbst in opts; hier nur die zuvor farblosen Graph/Stat ergänzen.
        o = dict(opts) if opts else {}
        if render in ("graph", "stat"):
            o.setdefault("color", coltok)
        return {"render": render, "color": color, "cat": cat, "fam": famkey,
                "component": comp, "measure": meas, "opts": (o or None)}
    if meas == "temp":
        is_f = ("f" in u)
        lo, hi, crit = _hw_range("temp", fam, is_f)
        return ret("gauge", {"min": lo, "max": hi, "crit": crit, "color": coltok})
    if meas == "load":
        return ret("gauge", {"min": 0, "max": 100, "unit": "%", "crit": True, "color": coltok})
    if meas == "fan":   # Lüfter/Pumpe → Graph (Verlauf zeigt den Ramp), fester Maßstab, NICHT kritisch (hoch=gut)
        lo, hi, crit = _hw_range("fan", fam, False)
        return ret("graph", {"min": lo, "max": hi, "crit": crit})
    if meas == "flow":  # Durchfluss → Graph (Verlauf), nicht kritisch
        lo, hi, crit = _hw_range("flow", fam, False)
        return ret("graph", {"min": lo, "max": hi, "crit": crit})
    if meas == "power":
        lo, hi, crit = _hw_range("power", fam, False)
        return ret("gauge", {"min": lo, "max": hi, "unit": "W", "crit": crit, "color": coltok})
    if meas in ("voltage", "current"):
        return ret("stat", None)
    if meas == "clock":                                   # Takt → Graph (Verlauf); KEIN fester Max (variiert je HW)
        return ret("graph", {"crit": False})
    if meas == "rate":                                    # Datenrate / Zeit / FPS → Graph
        return ret("graph", {"crit": False})
    if meas == "fill":                                    # Belegung: % → Balken; absolut (GB/MB) → Graph
        if u == "%":                                      #   (der Dashboard-Builder hebt absolute auf Balken+Total)
            return ret("bar", {"min": 0, "max": 100, "unit": "%", "crit": True, "color": coltok})
        return ret("graph", {"crit": False})
    return ret("stat", None)                              # Rest → Stat-Zahl


def _nice_ceil(x: float) -> float:
    """Auf eine „runde" Obergrenze aufrunden (für Auto-Bereiche): 1/2/5×10ⁿ."""
    import math
    if x <= 0:
        return 1.0
    exp = math.floor(math.log10(x))
    base = 10 ** exp
    for m in (1, 2, 2.5, 5, 10):
        if m * base >= x:
            return float(m * base)
    return float(10 * base)


def _auto_range(meas: str, fam: str, value=None, total=None) -> Optional[dict]:
    """Sinnvoller Wertebereich, der NICHT aus einem einzelnen Idle-Wert abgeleitet wird: Typ-Default ist
    primär; der Live-Wert WEITET nur (nie schrumpfen); Mindest-Span bleibt; Belegung nutzt Total falls da.
    Gibt None zurück, wenn der statische Default (Temp/Last/Leistung) bereits passt."""
    try:
        v = float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        v = None
    if meas == "fill":
        if total not in (None, ""):
            try:
                return {"min": 0, "max": float(total)}
            except (TypeError, ValueError):
                pass
        if v is not None:
            return {"min": 0, "max": _nice_ceil(max(v * 1.6, v + 1))}
        return {"min": 0, "max": 100, "unit": "%"}
    if meas == "clock":
        mx = 6000.0                                       # generöser MHz-Default (deckt Boost ab) — kein Idle-Clip
        if v is not None and v * 1.25 > mx:
            mx = _nice_ceil(v * 1.25)
        return {"min": 0, "max": mx, "crit": False}
    if meas == "fan":
        lo, hi, _ = _hw_range("fan", fam, False)
        if v is not None and v * 1.2 > hi:
            hi = _nice_ceil(v * 1.2)
        return {"min": lo, "max": hi, "crit": False}
    return None   # temp/load/power: statische Defaults sind sinnvoll → kein Auto


def _hw_bid(sensor) -> str:
    """EINE Wahrheit für die Pool-Button-id eines Sensors (Smart-Import / Integration / Dashboard) →
    keine Duplikate. id bleibt aus Back-Compat ``hw_<slug(key)>`` (bestehende Buttons + _integration_bid matchen)."""
    key = sensor.get("key") if isinstance(sensor, dict) else sensor
    return "hw_" + _slug(str(key or ""))


def _hw_monitor(sensor) -> dict:
    """Monitor-Dict eines Sensors. ``sensor`` bleibt der (eindeutige) Key — direkter, schneller Lookup
    wie bisher (Back-Compat). Zusätzlich ``group`` (HWiNFO-Sensorgruppe) + ``source`` als robuster Fallback,
    falls sich die Sensor-Reihenfolge verschiebt (Wert über Gruppe+Basis-Label wiederfindbar)."""
    if not isinstance(sensor, dict):
        sensor = {"key": sensor}
    mon = {"type": "hwinfo", "sensor": str(sensor.get("key") or "")}
    grp = str(sensor.get("group") or sensor.get("sensor") or "").strip()
    if grp:
        mon["group"] = grp
    src = str(sensor.get("source") or "").strip()
    if src:
        mon["source"] = src
    return mon


def _hw_dcolor(c: dict, render: str) -> str:
    """``default.color`` einer Sensor-Kachel. Gauge/Bar lösen das ``fam:``-Token live auf (Farb-Modus
    umschaltbar, via style/--acc). Graph/Stat brauchen eine konkrete Farbe (SVG-Attribute / Alpha-Suffix)
    → Familien-Hex. EINE Wahrheit für Smart-Import / Integration / Dashboard."""
    return ("fam:" + c["fam"]) if render in ("gauge", "bar") else c["color"]


# Opts-Keys, die der NUTZER besitzt (Kachel-Stil / Hintergrund / Graph-Element-Look) — beim Dashboard-Rebuild
# (der render/opts sonst AUTORITATIV frisch erzwingt) erhalten, damit ein erneutes „Bauen" handgesetzte Farben/
# Stärken nicht wegwirft. Strukturelle Keys (min/max/crit/color/unit/orient) bleiben Generator-Wahrheit.
_HW_OPT_COSMETIC = ("skin", "bg", "size", "font", "line", "lineColor", "lineWidth",
                    "fill", "fillColor", "dot", "dotColor", "labels")


# HWiNFO kann (v.a. via Shared Memory) HUNDERTE Sensoren liefern → der Auto-Import kuratiert ab hier.
_HW_AUTO_CAP = 50
_DESKTOP_CAP = 24   # max. Desktop-Programme im „🖥 Desktop"-Ordner (Schnellstart), sonst zu voll
_HWINFO_ENABLE_STEPS = (
    "Empfohlen (kostenlos, ohne Admin/Pro): im HWiNFO-SENSOREN-Fenster (nicht das Hauptfenster) auf "
    "Einstellungen → Reiter 'HWiNFO Gadget' → unten 'Aktivieren der Berichterstellung im Gadget' anhaken; "
    "dann bei jedem gewünschten Sensor 'Wert zum Gadget melden' ankreuzen. Danach hier erneut öffnen. "
    "Optional (HWiNFO-Pro): 'Shared Memory Support' liest alle Sensoren auf einmal (HWiNFO als Admin → "
    "App muss ebenfalls erhöht laufen).")
_HWINFO_SETUP_HINT = ("HWiNFO nicht erreichbar oder keine Sensoren freigegeben. So aktivierst du sie: "
                      + _HWINFO_ENABLE_STEPS)


def _label_has_subindex(nl: str, base: str) -> bool:
    """True, wenn auf ``base`` (z.B. ``temperatur``) direkt eine Ziffer folgt (ggf. nach einem Leerzeichen) →
    nummerierter Sub-Sensor (``Laufwerkstemperatur 2``), den die Kuration auslässt. ``(2)`` (= 2. Gerät) NICHT."""
    i = nl.find(base)
    if i < 0:
        return False
    rest = nl[i + len(base):].lstrip(" ")
    return bool(rest) and rest[0].isdigit()


def _hwinfo_essential(name: str, unit: str, group: str = "") -> bool:
    """Kuratierte Allow-Liste: ist das ein Wert, den ein „normaler" User aufs Dashboard will? Genau die
    Kern-Kennzahlen je Komponente (CPU/GPU/RAM/Festplatte/Lüfter/Wasser) — Temp, Last, Takt, Leistung,
    Belegung, Lüfter-/Pumpen-Drehzahl, Durchfluss, Drive-Lese-/Schreibrate. RAUS: Pro-Instanz-/Detail-Werte
    (Per-Core/Thread, Effizienz, Verhältnis, C-States, PCIe-Fehler, Per-Rail-Leistung, Spannungen, Timings,
    virtueller Speicher, Page File, Drive-Lebensdauer) UND Nebenkomponenten (iGPU/NPU/FPS-Overlay/WHEA).
    Gruppen-bewusst (Drive-/Wasser-/DIMM-/iGPU-Identität steckt in der Gruppe), mehrsprachig (DE+EN). Wird NUR
    bei „Empfohlen"/sehr vielen Sensoren genutzt; „Alle"/kleine User-Listen bleiben ungefiltert."""
    nl = (name or "").strip().lower()
    u = (unit or "").lower().strip()
    g = (group or "").lower()
    comp = _hw_component(nl, group)
    m = _hw_measure(nl, u)
    has = lambda *ws: any(w in nl for w in ws)   # noqa: E731
    # Nebenkomponenten/Overlays komplett raus (Gruppe ODER → ``other``).
    if any(k in g for k in ("igpu", "npu", "rtss", "presentmon", "whea", "hardware error", "zeitangaben")):
        return False
    if comp == "other":
        return False
    # Lüfter-/Pumpen-Drehzahlen (RPM) sind immer Kern-Werte.
    if m == "fan":
        return True
    if comp == "cpu":
        if m == "load" and has("gesamt", "total") and "cpu" in nl and not has("effizien", "efficiency", "thread"):
            return True
        if m == "temp" and has("paket", "package", "tctl", "tdie") and "(" not in nl:
            return True
        if m == "clock" and has("durchschnitt", "average") and "effektiv" in nl:
            return True
        if m == "power" and has("gesamt-leistung", "gesamtleistung", "package power", "total power", "cpu power"):
            return True
        return False
    if comp == "gpu":
        if m == "temp" and (has("gpu-temp", "gpu temp") or has("sperrschicht", "junction", "hot spot", "hotspot")):
            return True
        if m == "power" and nl in ("gpu leistung", "gpu-leistung", "gpu power"):
            return True
        if m == "clock" and nl in ("gpu-takt", "gpu takt", "gpu speicher-takt", "gpu-speicher-takt", "gpu clock", "gpu memory clock"):
            return True
        if m == "load" and has("kernlast", "core load", "gpu load", "utiliz") and not has("speicher", "memory", "controller"):
            return True
        if m in ("load", "fill") and has("speichernutzung", "memory usage", "memory used"):
            return True
        return False
    if comp == "ram":
        if m == "load" and has("physikalischen speicher", "physical memory") and "virtuel" not in nl:
            return True
        if m == "temp" and has("spd", "dimm"):
            return True
        return False
    if comp == "storage":
        if m == "temp" and has("laufwerkstemperatur", "drive temp", "festplattentemp") and not _label_has_subindex(nl, "temperatur"):
            return True
        if m == "load" and has("gesamtaktivität", "total activity"):
            return True
        if m == "rate" and has("leserate", "schreibrate", "read rate", "write rate"):
            return True
        return False
    if comp == "water":
        if m in ("temp", "flow"):
            return True
        return False
    if comp == "board":
        # Mainboard-Health-Trias: Board-Temp + VRM/MOSFET-Temp + Chipsatz-Temp (je primäre, keine Spannungs-/
        # Nummern-Duplikate). Board-„CPU"-Temp bewusst raus (redundant zur echten CPU-Paket-Temp).
        if m == "temp" and not _label_has_subindex(nl, "temperatur") and (
                has("hauptplatine", "motherboard", "mainboard", "system temp", "system-temp")
                or has("mos", "vrm", "mosfet", "vcore-mos", "vrm temp")
                or has("pch", "chipsatz", "chipset")):
            return True
        return False
    return False


# Default-Buttons sind HÜLLEN-Sache: die Hülle übergibt ihre eigenen über
# ``default_buttons=`` an den Konstruktor. Der generische Kern bringt KEINE mit.


def _dig(obj: Any, path: str) -> Any:
    """Punkt-Pfad in verschachteltem dict/list lesen ('a.b.0.c')."""
    if not path:
        return obj
    cur = obj
    for part in path.split("."):
        if cur is None:
            return None
        if isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return None
        elif isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


# ── Pegel per HTTP (level_http): lineare Abbildung Rohwert [min,max] <-> Fader-Prozent [0,100] ──
def _level_num(x: Any) -> Optional[float]:
    """Zahl aus einem Rohwert (bool zählt nicht als Zahl); sonst None."""
    if isinstance(x, bool) or x is None:
        return None
    try:
        n = float(x)
    except (TypeError, ValueError):
        return None
    return n if n == n and n not in (float("inf"), float("-inf")) else None


def _level_bounds(mon: dict) -> tuple:
    """``min``/``max`` aus den Monitor-Daten (Default 0..100). min > max = umgekehrte Skala."""
    lo = _level_num((mon or {}).get("min"))
    hi = _level_num((mon or {}).get("max"))
    return (0.0 if lo is None else lo), (100.0 if hi is None else hi)


def _level_to_pct(raw: Any, lo: float, hi: float) -> Optional[int]:
    """Rohwert → Fader-Prozent 0..100 (linear, geklemmt, gerundet). Kein Zahlenwert → None."""
    n = _level_num(raw)
    if n is None:
        return None
    if hi == lo:
        return 0
    return int(round(max(0.0, min(100.0, (n - lo) / (hi - lo) * 100.0))))


def _pct_to_level(pct: float, lo: float, hi: float, integer: bool = True) -> Any:
    """Fader-Prozent (geklemmt 0..100) → Rohwert in [min,max]; Ganzzahl, sofern die Daten nichts anderes sagen."""
    p = max(0.0, min(100.0, float(pct)))
    val = lo + (hi - lo) * p / 100.0
    return int(round(val)) if integer else round(val, 4)


def _level_state(obj: Any, mon: dict) -> dict:
    """Monitor-Zustand eines level_http-Faders aus einer JSON-Antwort (Pfade aus den Daten).
    Kein lesbarer Zahlenwert → nicht verfügbar (nicht bedienbar)."""
    lo, hi = _level_bounds(mon)
    raw = _dig(obj, mon.get("value_path") or "value") if isinstance(obj, (dict, list)) else None
    pct = _level_to_pct(raw, lo, hi)
    if pct is None:
        return dict(_LEVEL_UNAVAILABLE)
    tgt = _dig(obj, mon["target_path"]) if mon.get("target_path") else None
    lbl = _dig(obj, mon["label_path"]) if mon.get("label_path") else None
    ed = _dig(obj, mon["editable_path"]) if mon.get("editable_path") else None
    return {"available": True, "value": pct, "raw": raw,
            "target": "" if tgt is None else str(tgt),
            "label": "" if lbl is None else str(lbl),
            "editable": True if ed is None else bool(ed)}


_LEVEL_UNAVAILABLE = {"available": False, "value": None, "raw": None, "target": "", "label": "", "editable": False}


def _render_shown(obj: Any, shown: str) -> Any:
    """``{shown}`` in allen Zeichenketten eines Aktions-Koerpers ersetzen (rekursiv, Struktur bleibt)."""
    if isinstance(obj, str):
        return obj.replace("{shown}", shown)
    if isinstance(obj, list):
        return [_render_shown(v, shown) for v in obj]
    if isinstance(obj, dict):
        return {k: _render_shown(v, shown) for k, v in obj.items()}
    return obj


def _match(value: Any, when: dict) -> bool:
    op = (when or {}).get("op", "any")
    target = (when or {}).get("value")
    try:
        if op == "any":
            return True
        if op == "truthy":
            return bool(value)
        if op == "falsy":
            return not bool(value)
        if op == "eq":
            return value == target
        if op == "ne":
            return value != target
        if op == "gt":
            return float(value) > float(target)
        if op == "lt":
            return float(value) < float(target)
        if op == "gte":
            return float(value) >= float(target)
        if op == "lte":
            return float(value) <= float(target)
        if op == "contains":
            return str(target) in str(value)
    except (TypeError, ValueError):
        return False
    return False


# ── Eingabe-Simulation (generische Capabilities media/hotkey) — Windows-nativ via ctypes ──────
# Media-Tasten + Makro-/Hotkey-Kombos SYSTEM-WEIT senden (wie ein echtes Stream Deck). Die Kombo
# geht in den OS-Eingabestrom → globale Hotkeys (z.B. TikTok Live Studio, OBS) lösen auch aus,
# wenn deren Fenster im HINTERGRUND ist — es muss NICHT fokussiert sein. Kein schwerer Dep.
_MEDIA_VK = {
    "playpause": 0xB3, "play": 0xB3, "pause": 0xB3, "toggle": 0xB3,
    "next": 0xB0, "nexttrack": 0xB0, "prev": 0xB1, "previous": 0xB1, "prevtrack": 0xB1,
    "stop": 0xB2, "mute": 0xAD, "volup": 0xAF, "volume_up": 0xAF,
    "voldown": 0xAE, "volume_down": 0xAE,
}
_VK_MODS = {"ctrl": 0x11, "control": 0x11, "alt": 0x12, "menu": 0x12,
            "shift": 0x10, "win": 0x5B, "super": 0x5B, "cmd": 0x5B, "meta": 0x5B}
_VK_SPECIAL = {
    "enter": 0x0D, "return": 0x0D, "numenter": 0x0D, "esc": 0x1B, "escape": 0x1B,
    "space": 0x20, "tab": 0x09, "backspace": 0x08, "delete": 0x2E, "del": 0x2E,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27, "insert": 0x2D, "ins": 0x2D,
    "printscreen": 0x2C, "capslock": 0x14, "apps": 0x5D, "contextmenu": 0x5D,
    "numlock": 0x90, "scrolllock": 0x91,
    # Satzzeichen (OEM-VKs, US-Layout)
    "plus": 0xBB, "minus": 0xBD, "comma": 0xBC, "period": 0xBE, "slash": 0xBF,
    "backslash": 0xDC, "semicolon": 0xBA, "quote": 0xDE, "bracketleft": 0xDB,
    "bracketright": 0xDD, "tilde": 0xC0, "backquote": 0xC0, "equal": 0xBB,
    # Ziffernblock
    "num0": 0x60, "num1": 0x61, "num2": 0x62, "num3": 0x63, "num4": 0x64, "num5": 0x65,
    "num6": 0x66, "num7": 0x67, "num8": 0x68, "num9": 0x69,
    # ⚠ KEIN literales '+' als Token (das ist der Kombo-Trenner!) → Ziffernblock-Plus = "numadd".
    "num*": 0x6A, "numadd": 0x6B, "numplus": 0x6B, "num-": 0x6D, "num.": 0x6E, "num/": 0x6F,
}
# Tasten, die das KEYEVENTF_EXTENDEDKEY-Flag brauchen, damit Windows sie als die „grauen"
# Navigations-/Sondertasten erkennt (sonst tippt z.B. ↑ als Numpad-8). Pflicht für Pfeile,
# Nav-Block, Win/Apps, Numpad-/ und PrintScreen.
_EXT_VKS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E,
            0x5B, 0x5C, 0x5D, 0x6F, 0x2C}


def _vk_for_token(tok: str):
    """Ein Hotkey-Token (z.B. 'ctrl', 'f5', 'a', 'up') → Windows-VK-Code, oder None."""
    tok = str(tok).strip().lower()
    if not tok:
        return None
    if tok in _VK_MODS:
        return _VK_MODS[tok]
    if tok in _VK_SPECIAL:
        return _VK_SPECIAL[tok]
    if len(tok) == 1:
        c = tok.upper()
        if ("A" <= c <= "Z") or ("0" <= c <= "9"):
            return ord(c)
    if tok[0] == "f" and tok[1:].isdigit():
        n = int(tok[1:])
        if 1 <= n <= 24:
            return 0x70 + (n - 1)
    return None


def _parse_hotkey(spec: str) -> list:
    """'ctrl+shift+m' → [VK_CONTROL, VK_SHIFT, 0x4D]. Unbekanntes Token → [] (= ungültig)."""
    parts = [p for p in str(spec or "").replace(" ", "").split("+") if p]
    vks: list = []
    for p in parts:
        vk = _vk_for_token(p)
        if vk is None:
            return []
        vks.append(vk)
    return vks


def _send_vk_combo(vks: list, hold_ms: int = 18) -> bool:
    """VK-Codes als Kombo drücken (alle runter in Reihenfolge, ``hold_ms`` halten, dann hoch in
    Gegenreihenfolge). Injiziert SYSTEM-WEIT via ``SendInput`` MIT echtem Hardware-Scancode
    (``MapVirtualKey``) — sieht für die Ziel-App wie eine echte Tastatur aus. ⭐ WICHTIG: das alte
    ``keybd_event(vk, 0, …)`` schickte Scancode 0; manche Apps (Electron-/Stream-Tools wie TikTok
    Live Studio, die die Eingabe wie Raw-Input prüfen) verwerfen scancode-lose Tasten → Hotkey kam
    NIE an, obwohl die echte Tastatur ging. Mit echtem Scancode + Extended-Flag (Pfeile/Nav/Win)
    greifen ihre globalen Hotkeys auch im Hintergrund. Fallback auf ``keybd_event``; Nicht-Windows
    → False."""
    if not vks:
        return False
    try:
        import ctypes
        import time
        from ctypes import wintypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)   # nur Windows; sonst OSError → Fallback
        ULONG_PTR = wintypes.WPARAM

        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                        ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                        ("dwExtraInfo", ULONG_PTR)]

        class MOUSEINPUT(ctypes.Structure):   # nur fürs korrekte Union-/Struct-Sizing
            _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                        ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]

        class _INPUTUNION(ctypes.Union):
            _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]

        class INPUT(ctypes.Structure):
            _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]

        INPUT_KEYBOARD = 1
        KEYEVENTF_EXTENDEDKEY = 0x0001
        KEYEVENTF_KEYUP = 0x0002
        KEYEVENTF_SCANCODE = 0x0008
        MAPVK_VK_TO_VSC = 0

        def _mk(vk: int, up: bool) -> "INPUT":
            scan = int(user32.MapVirtualKeyW(vk, MAPVK_VK_TO_VSC)) & 0xFF
            ext = vk in _EXT_VKS
            if scan:                                   # echte Scancode-Eingabe (wie Hardware)
                flags = KEYEVENTF_SCANCODE | (KEYEVENTF_EXTENDEDKEY if ext else 0)
                wvk, wscan = 0, scan
            else:                                      # kein Scancode (z.B. Media-VK) → VK-Modus
                flags = KEYEVENTF_EXTENDEDKEY if ext else 0
                wvk, wscan = vk, 0
            if up:
                flags |= KEYEVENTF_KEYUP
            ki = KEYBDINPUT(wVk=wvk, wScan=wscan, dwFlags=flags, time=0, dwExtraInfo=0)
            return INPUT(type=INPUT_KEYBOARD, u=_INPUTUNION(ki=ki))

        size = ctypes.sizeof(INPUT)
        downs = (INPUT * len(vks))(*[_mk(vk, False) for vk in vks])
        user32.SendInput(len(vks), ctypes.byref(downs), size)
        if hold_ms > 0:
            time.sleep(hold_ms / 1000.0)               # Press läuft in to_thread → Sleep unkritisch
        ups = (INPUT * len(vks))(*[_mk(vk, True) for vk in reversed(vks)])
        user32.SendInput(len(vks), ctypes.byref(ups), size)
        return True
    except Exception:  # noqa: BLE001
        # Fallback: altes keybd_event (Scancode 0) — besser als gar nichts, falls SendInput scheitert.
        try:
            import ctypes
            import time
            u = ctypes.windll.user32
            KEYUP, EXT = 0x0002, 0x0001
            def _f(vk, up):
                return (EXT if vk in _EXT_VKS else 0) | (KEYUP if up else 0)
            for vk in vks:
                u.keybd_event(vk, 0, _f(vk, False), 0)
            if hold_ms > 0:
                time.sleep(hold_ms / 1000.0)
            for vk in reversed(vks):
                u.keybd_event(vk, 0, _f(vk, True), 0)
            return True
        except Exception:  # noqa: BLE001
            return False


def _vks_to_scans(vks: list):
    """VK-Codes → Liste ``(scancode, extended)`` via ``MapVirtualKey`` (für den Interception-Weg,
    der echte Scancodes braucht). None, wenn eine Taste keinen Scancode hat (z.B. reine Media-VKs)
    oder nicht unter Windows — dann ist der Treiber-Weg nicht möglich."""
    if not vks:
        return None
    try:
        import ctypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        MAPVK_VK_TO_VSC = 0
        out = []
        for vk in vks:
            scan = int(user32.MapVirtualKeyW(vk, MAPVK_VK_TO_VSC)) & 0xFF
            if not scan:
                return None
            out.append((scan, vk in _EXT_VKS))
        return out
    except Exception:  # noqa: BLE001
        return None


# VK-Code → kanonisches Firmware-Token (für den Arduino-HID-Weg). Die Bridge-Firmware kennt genau
# dieselben Token wie _parse_hotkey (num1, numadd, up, f5, a, ctrl …) → Tastendrücke laufen über die
# Position, layout-treu für Ziffernblock/Hotkeys/F-Tasten. Mehrfach belegte VKs: ERSTES Token gewinnt.
_VK_TO_TOKEN: dict = {}
for _tok, _vk in {**_VK_MODS, **_VK_SPECIAL}.items():
    _VK_TO_TOKEN.setdefault(_vk, _tok)
for _c in range(ord("a"), ord("z") + 1):             # a..z  (VK = Großbuchstabe)
    _VK_TO_TOKEN.setdefault(_c - 32, chr(_c))
for _d in range(10):                                  # 0..9
    _VK_TO_TOKEN.setdefault(0x30 + _d, str(_d))
for _n in range(1, 25):                               # F1..F24
    _VK_TO_TOKEN.setdefault(0x6F + _n, f"f{_n}")


def _vks_to_tokens(vks: list):
    """VK-Codes → Firmware-Token-Liste (für den Arduino-Weg). None, wenn eine Taste kein Token hat
    (z.B. reine Media-VKs, die die Bridge-Firmware nicht kennt) → Weg nicht möglich."""
    if not vks:
        return None
    out = []
    for vk in vks:
        tok = _VK_TO_TOKEN.get(vk)
        if not tok:
            return None
        out.append(tok)
    return out



def _sanitize_deck_theme(theme) -> dict:
    """Deck-Theme-Override pruefen: nur bekannte CSS-Vars mit Hex-Farbe und Look-Teilwerte.
    Leeres Ergebnis = kein Override (folgt global bzw. dem oeffnenden Deck)."""
    th: dict = {}
    if isinstance(theme, dict):
        if isinstance(theme.get("vars"), dict):
            v = {k: theme["vars"][k] for k in _THEME_VAR_KEYS if _is_hex_color(theme["vars"].get(k))}
            if v:
                th["vars"] = v
                th["name"] = str(theme.get("name") or "")[:40]
        lk = _look_overrides(theme.get("look"))   # per-Deck-Look-Override (Partial)
        if lk:
            th["look"] = lk
    return th


def _strip_plugin_targets(button: dict) -> dict:
    """Plugin-Buttons tragen ihr Ziel nicht selbst: ``deck`` liefert nur die Registry-Ausgabe
    (aus Instanz und deren Seite). Ein vom Editor zurueckgesandter Button verliert es hier
    wieder, kurz wie lang (Strang deck-plugins-20261207-01, F12 Codex R5)."""
    for k in ("action", "long_action"):
        a = button.get(k) if isinstance(button, dict) else None
        if isinstance(a, dict) and a.get("type") == "plugin_page":
            for f in ("deck", "page_mode", "page_close"):
                a.pop(f, None)
    return button

class DeckCoreService:
    """Generischer Stream-Deck-Kern: Registry + Monitor-Evaluation + Aktions-Ausführung.
    Eine Hülle (z.B. die RigzDeck-App) erbt davon und registriert über
    ``_register_extra_handlers`` / ``_extra_options`` ihre eigenen Capabilities + seedet ihre
    Default-Buttons (``default_buttons=``). Der Kern selbst kennt keine konkrete Host-App."""

    def __init__(self, bus, *, runtime_dir: Path | None = None,
                 flags_dir: Path | None = None, files_base: Path | None = None,
                 self_base_url: str = "http://127.0.0.1:7883",
                 default_buttons: list | None = None,
                 obs_host: str = "127.0.0.1", obs_port: int = 4455, obs_password: str = "",
                 obsbot_host: str = "127.0.0.1", obsbot_port: int = 16284,
                 integrations_seed_all: bool = False):
        self.bus = bus
        # Basis für HTTP-Selfcalls (z.B. obs/alert in einer Hülle). Generische Handler brauchen sie nicht.
        self._self_base = str(self_base_url or "").rstrip("/")
        self._runtime = Path(runtime_dir) if runtime_dir else (_PKG_DIR / "runtime")
        # Pfad-Basen der generischen flag-/file_field-Capabilities (eine Hülle gibt ihre eigenen
        # Verzeichnisse rein; Default = das eigene runtime-Verzeichnis).
        self._flags_dir = Path(flags_dir) if flags_dir else self._runtime
        self._files_base = Path(files_base) if files_base else self._runtime
        self._default_buttons = list(default_buttons or [])   # Hülle seedet ihre Default-Buttons
        self._file = self._runtime / "streamdeck_buttons.json"
        self._buttons: list[dict] = []   # GLOBALER Funktions-Pool (id/label/action/monitor/states/default)
        self._pool_categories: list[str] = []   # rein ORGANISATORISCH: klappbare Gruppen des Pools im Editor (≠ Deck-Item-categories)
        self._removed: set[str] = set()   # bewusst gelöschte Default-Button-IDs → NIE re-seeden
        self._decks: list[dict] = []   # Deck-TEMPLATES [{id,label,icon,layout,categories,items}] (Default-Deck garantiert in _load)
        # Seiten-ID -> Plugin-Instanz der Plugin-Seiten (in der Datei vermerkt), damit die Bereinigung
        # beim Laden Oeffner auf eine noch nicht wiederhergestellte Plugin-Seite nicht fuer tot haelt.
        self._plugin_page_ids: dict[str, str] = {}
        # Seiten-Plugins ohne Mediathek (z. B. Raid: Seite aus Live-Daten), Schluessel = Instanz.
        self._page_plugins: dict[str, dict] = {}
        # Anbindungen je Instanz, vom Host angemeldet (Modell 10): Instanz -> {"specs": [...], "events": bool}
        self._connections: dict[str, dict] = {}
        self._look: dict = dict(_LOOK_DEFAULT)     # globaler Deck-„Look" (Kachel-Stil-Default/Druck/Ordner)
        self._tick = float(_TICK_SEC)              # globale Aktualisierungs-Rate (einstellbar)
        self._snap_t = -1e9                        # monotonic des letzten Auto-Snapshots (Backup-Drossel)
        # Auto-Snapshots erst, wenn alle Hosts angemeldet haben (``prepare_generated``): vorher fehlten
        # ihm Instanzen und Plugin-Configs (F23, Codex R18). Ein frueher faelliger wird vorgemerkt.
        self._snap_ready = False
        self._snap_pending = False
        # Ein Speichervorgang am Button schreibt mehrere Stellen nacheinander (Seite, Schalter,
        # Ereignisse): ein waehrenddessen faelliger Snapshot wartet bis zum Ende (F23, Codex R19).
        self._snap_hold = 0
        self._snap_held = False
        self._resolved: dict[str, dict] = {}      # id → {label,title,icon,image,color}
        self._last_eval: dict[str, float] = {}    # button-id → monotonic der letzten Auswertung
        self._sse_cache: dict[str, Any] = {}      # topic → letztes Payload
        self._poll_cache: dict[str, Any] = {}     # button-id → (value, last_fetch_ts)
        self._refused_until: dict[str, float] = {}  # Ziel (scheme://host:port) → monotonic Ende der Pause
        # Per-Thread-Flag „nur Cache, kein Live-IO": die FORCIERTE Recompute nach einem Press
        # (_schedule_recompute, läuft SYNCHRON im Press-Thread) setzt ihn → blockierende Monitore
        # (poll-Self-HTTP, obs-Scene-WS) liefern den letzten Cache-Wert statt zu fetchen, damit ein
        # Tastendruck NIE auf IO wartet. Der async Eval-Loop läuft in EIGENEM Thread → Flag ungesetzt
        # → dort weiterhin voll Live-IO (er ist der eigentliche Auffrischer). threadlocal = race-frei.
        self._tls = threading.local()
        self._poll_labels: dict = {}      # bid -> zweite Anzeigezeile aus monitor.label_path
        # F10: Neuberechnung nach Druck/Edit laeuft NICHT mehr im Press-Thread, sondern als
        # angeforderter Lauf des EINEN Eval-Loops (zusammengefasst, nie zwei Schreiber).
        self._recompute_requested = threading.Event()
        self._recompute_wake: "asyncio.Event | None" = None
        self._last_recompute_stats: dict = {}
        self._obs_scene_cache: tuple = (None, 0.0)  # (aktive Szene, ts) — von einer obs_scene-Hülle genutzt
        self._scene_flow: dict = {"map": {}, "return": []}  # „logischer" Szenen-Ablauf (von→nächste, Rücksprung-Szenen)
        self._scene_hist: list = []                 # zuletzt gesehene aktive Szenen (für scene_suggest „vorherige Szene")
        self._df_active_cache: tuple = (None, 0.0)  # (aktives DisplayFusion-Profil, ts) — geteilt
        self._desktop_refresh_ts: float = 0.0     # gedrosselter Auto-Refresh des „🖥 Desktop"-Ordners (kein Watcher)
        self._proc_cache: dict[str, Any] = {}     # process → (status_dict, monotonic) — für Hüllen-Prozess-Monitore
        # Direkter OBS-Client (generische Kern-Capability) — verbindet erst beim ersten echten Zugriff.
        # Eine Hülle kann obs/obs_scene/obs_source_visible über _register_extra_handlers überschreiben
        # (z.B. eine größere Host-App mit EINER geteilten OBS-Verbindung) — dann bleibt dieser ungenutzt.
        self._obs = ObsDirect(obs_host, obs_port, obs_password)
        self._hwinfo = HwinfoReader()   # HWiNFO-Sensoren (generische Kern-Quelle; liest erst bei Bedarf)
        self._frametime = FrametimeSource()   # PresentMon-FPS/Frametime (Sampler startet LAZY, nur wenn genutzt)
        self._load_frametime_cfg()            # runtime/frametime.json {deny:[…]} → Extra-Deny (config statt hartcodiert)
        self._weather = WeatherSource(config_path=str(self._runtime / "weather.json"))   # Wetter (lazy, gecacht, opt-in)
        self._wl = WaveLinkDirect()   # Wave-Link-Audio: Mixes/Channels/Meter/Main-Output (lazy, Idle-Stop)
        self._obsbot = ObsBotUVC()   # OBSBOT-Kamerasteuerung CENTER-FREI (rohes UVC, eigener COM-Worker, echtes byte24-Readback)
        self._winaudio = WinAudio()   # Windows-Standard-Ausgabegerät (Kopplung „WL folgt Standard" + Setzen-Knöpfe)
        self._interception = None   # Interception-Treiber (lazy) — Hardware-Tasten für Apps, die SendInput verwerfen (TTLS)
        self._itc_cfg: Optional[dict] = None   # runtime/interception.json (dll_path + keyboard_hwid), lazy geladen
        self._itc_state_cache: tuple = (None, 0.0)   # (button-state, monotonic) — Treiber-Status-Monitor gecacht (~5s)
        # Treiber-Probe im eigenen Arbeiter: DLL-Suche/Kernel-Aufrufe können hängen → Status-Anfragen
        # warten höchstens ITC_STATUS_WAIT_S und liefern sonst den letzten Stand bzw. „unbekannt".
        self._itc_probe = BackgroundProbe(self._interception_probe, ttl=5.0, name="interception")
        self._arduino = None        # Arduino-HID-Bridge (lazy) — echter USB-HID-Chip, noch „echter" als der Treiber
        self._akb_cfg: Optional[dict] = None   # runtime/arduino.json (port), lazy geladen
        self._akb_state_cache: tuple = (None, 0.0)   # (button-state, monotonic) — Bridge-Status-Monitor gecacht (~5s)
        self._mp_cfg: Optional[dict] = None   # runtime/media_player.json (mpv_path), lazy geladen
        self._jukebox = None   # deckcore.jukebox.Jukebox, lazy (runtime/jukebox/*.json)
        # Weitere Plugin-Instanzen (Strang deck-plugins-20261207-01, Bauabschnitt 2): Arten, die neu
        # angelegt werden koennen (``register_plugin_kind``), und die angelegten Instanzen
        # (``runtime/plugin_instances.json``). Zuhoerer erfahren Anlegen/Beenden (Host: Ducking).
        self._plugin_kinds: dict[str, dict] = {}
        self._plugin_instances: dict[str, dict] = {}
        self._plugin_instance_listeners: list = []
        self._plugin_instance_failures: list = []   # letzter Abgleich: nicht geschriebene Bindung/Ende (F15)
        self._plugin_instances_dirty = False         # letzter Schreibversuch gescheitert -> erneut versuchen
        self._retired_prefixes: set = set()   # beendete Instanzen: ein spaeter Abgleich legt nichts mehr an
        self._winaudio_cache: tuple = (None, 0.0)   # (Standard-Render-id, ts) — geteilt für alle winaudio_default-Buttons
        self._winaudio_devs_cache: tuple = (None, 0.0)   # (aktive Render-Geräteliste, ts) — für Namens-Auflösung
        self._app_exe_cache: dict = {}   # proc(lower) -> exe-Pfad (für App-Icon-Extraktion, gecacht)
        # Live-Audio-Push (Variante 2): Panels MELDEN ihre sichtbaren Audio-Targets (scoped), der
        # _audio_loop pusht deren Snapshot ~15 Hz über SSE `streamdeck:audio` → KEIN 90-ms-HTTP-Poll mehr.
        self._audio_subs: dict[str, tuple] = {}   # client-token -> (targets:dict, expiry:monotonic)
        self._audio_last: Optional[dict] = None   # letzter gepushter Frame (Change-Diff → kein Push bei Stille)
        # Client-Telemetrie der Tasten-Geste (client_event): Zeitstempel im Fenster + verworfene Meldungen.
        self._client_ev_lock = threading.Lock()
        self._client_ev_times: list[float] = []
        self._client_ev_dropped = 0
        self._client_metrics_times: list[float] = []
        # ── Capability-Registry (Handler-Naht) ───────────────────────────────
        # action.type / monitor.type → Handler. Der Kern registriert die GENERISCHEN Handler;
        # eine Hülle ergänzt über _register_extra_handlers() ihre eigenen (z.B. Prozess-Steuerung).
        self._action_handlers: dict[str, Any] = {}
        self._monitor_handlers: dict[str, Any] = {}
        self._register_core_handlers()
        self._register_extra_handlers()
        # ── Integrations-Registry (Basis + generische + host-injizierte) ─────
        self._integrations_seed_all = bool(integrations_seed_all)
        self._extra_integrations: list[dict] = []   # eine Host-App injiziert via _register_extra_integrations()
        self._integrations_enabled: set[str] = set()
        self._integrations_seen: set[str] = set()   # je gesehene Integrationen → NEUE einmalig korrekt seeden
        self._register_extra_integrations()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._eval_task: Optional[asyncio.Task] = None
        self._sse_task: Optional[asyncio.Task] = None
        self._coupling_task: Optional[asyncio.Task] = None
        self._coupling_state: Optional[tuple] = None   # ((ziel, main), monotonic) des letzten Befehls
        self._coupling_noted: Optional[tuple] = None   # zuletzt gemeldete Lage (einmal statt je Tick)
        self._audio_task: Optional[asyncio.Task] = None
        # Mediatheken (Ordner = Wahrheit, Ordnerwaechter je Instanz): key -> {"get": Instanz-
        # Getter, "populate": Tasten ableiten, "sig": letzter Fingerabdruck, "task": Waechter}.
        # Die Musik-Jukebox registriert sich beim Start selbst; ein Host haengt weitere
        # Mediatheken (z.B. eine Videobox) ueber ``register_library`` an — kein Sondercode.
        self._libraries: dict[str, dict] = {}
        # Deck-Sicht je Mediathek, per Taste umgeschaltet (Schluessel = Tasten-Praefix). Nur im
        # Speicher: nach einem Neustart gilt wieder ``config.json -> deck_view``.
        self._library_view_override: dict[str, str] = {}
        # Suchstand je Mediathek (Schluessel = Tasten-Praefix, nur im Speicher): {q, gen, hits, total,
        # slots}. Tablet und Elgato desselben Hosts teilen ihn bewusst; ein anderer Host hat seinen eigenen.
        self._library_search: dict[str, dict] = {}
        self._search_lock = threading.Lock()
        self._search_gen: dict[str, int] = {}     # je Praefix: zuletzt RESERVIERTE Laufnummer (Codex R18 F55)
        # Host-Matcher fuer den Sammel-Abschnitt ``match_section`` einer Mediathek (Name aus der
        # Mediathek-Config → ``matcher()``; siehe ``register_library_matcher``).
        self._library_matchers: dict[str, Any] = {}
        # Host-Tor fuer den vollen Ordnerlauf der Waechter (``set_library_scan_gate``): liefert
        # einen Pausengrund, laeuft je Takt nur der billige Vorfilter ``tree_signature``.
        self._library_scan_gate: Optional[Callable[[], Optional[str]]] = None
        # Besitzer-Registry (Praefix → Integration, feste id → Integration); Kern-Generatoren vorab,
        # Hosts/Mediatheken haengen ihre ueber register_owner_prefix()/register_library() an.
        self._owner_prefixes: dict[str, str] = dict(_CORE_OWNER_PREFIXES)
        self._owner_ids: dict[str, str] = dict(_CORE_OWNER_IDS)
        # Erzeugte Tasten leben nur im Speicher (Richard 06.12.2026: „ich brauche nicht 700 buttons"):
        # Praefix → Erzeuger (Mediathek oder generierte Seite). Hat ein Erzeuger seinen Stand seit dem
        # Laden einmal abgeleitet (``_derived_prefixes``), schreibt ``_save`` dessen Tasten, Deck-Items
        # und Abwahlen nicht mehr in die Datei; beim Start leitet ``prepare_generated`` sie neu ab.
        self._generated_prefixes: dict[str, str] = {}
        self._derived_prefixes: set[str] = set()
        self._generated_pages: dict[str, dict] = {}    # key -> {"prefix", "build"} (z. B. Raid-Seite)
        self._save_deferred = False
        self._save_pending = False
        # Startablauf (Codex R4 F01): Ordnerwaechter laufen erst, wenn die erste Auswertung den
        # Anzeige-Cache gefuellt hat; ``_first_eval`` meldet diesen ersten Lauf an ``start()``.
        self._watchers_started = False
        self._first_eval: "asyncio.Event | None" = None
        self._stop = asyncio.Event()
        self._load()
        self._load_integrations()

    # ── Capability-Registry: Handler registrieren ────────────────────────
    def register_action(self, atype: str, handler) -> None:
        """Aktions-Handler registrieren. ``handler(action: dict, btn: dict) -> {success,message}``.
        Erneute Registrierung überschreibt (so kann eine Hülle z.B. ``obs`` durch einen direkten
        Client ersetzen)."""
        self._action_handlers[str(atype)] = handler

    def register_monitor(self, mtype: str, handler) -> None:
        """Monitor-Handler registrieren. ``handler(mon: dict, btn: dict) -> Wert`` (für State-Match)."""
        self._monitor_handlers[str(mtype)] = handler

    def _self_url(self, path: str) -> str:
        """URL für einen HTTP-Selfcall an die eigene App (Basis aus ``self_base_url``)."""
        return self._self_base + path

    def _register_core_handlers(self) -> None:
        """Generische DeckCore-Capabilities — laufen überall, auch in einer Standalone-App."""
        A, M = self.register_action, self.register_monitor
        A("none", self._act_none)
        A("launch", self._act_launch)
        A("open_folder", self._act_open_folder)
        A("displayfusion", self._act_displayfusion)
        A("media", self._act_media)
        A("play_media", self._act_play_media)   # Videodatei in randlosem mpv-Fenster (Fensterquelle), In-Place-Restart
        A("jukebox", self._act_jukebox)         # Soundbibliothek: Track spielen/stoppen/toggeln, Zufall je Stil (deckcore.jukebox)
        A("library_view", self._act_library_view)   # Deck-Sicht einer Mediathek umschalten (alle Titel <-> Config-Sicht)
        A("library_search", self._act_library_search)   # Suchtext einer Mediathek setzen/loeschen (Text = Anzeigewert des Drucks)
        A("library_find", self._act_library_find)       # Trefferplatz spielen, gebunden an den angezeigten Trefferstand
        A("hotkey", self._act_hotkey)
        A("flag_toggle", self._act_flag_toggle)
        A("flag_set", self._act_flag_set)
        A("http", self._act_http_action)
        A("obs", self._act_obs)
        A("open_deck", self._act_open_deck)
        A("plugin_page", self._act_plugin_page)      # Plugin-Button: oeffnet die Seite seiner Instanz (Navigation im Panel)
        A("wavelink", self._act_wavelink)
        A("winaudio", self._act_winaudio)
        A("app_audio", self._act_app_audio)
        A("obsbot", self._act_obsbot)
        A("multi", self._act_multi)                  # mehrere Aktionen auf EINEM Button (generisch, jede Art)
        M("none", self._mon_none)
        M("jukebox_state", self._mon_jukebox_state)   # <state>:<track|style> der Jukebox (idle wenn nichts laeuft)
        M("library_view", self._mon_library_view)     # aktive Deck-Sicht einer Mediathek (all | newest_favorites | newest_by_style)
        M("library_find", self._mon_library_find)     # Trefferplatz/Hinweis/Suchfeld: Darstellung + Kennung aus dem Suchstand
        M("aggregate", self._mon_aggregate)          # mehrere Monitore kombinieren (alle/eine/Anzahl)
        M("flag", self._mon_flag)
        M("file_field", self._mon_file_field)
        M("poll", self._mon_poll)
        M("level_http", self._mon_level_http)   # Pegel per HTTP lesen (Fader); Schreiben über level_http_set()
        M("sse_field", self._mon_sse_field)
        M("displayfusion_profile", self._mon_displayfusion_profile)
        M("obs_scene", self._mon_obs_scene)
        M("obs_source_visible", self._mon_obs_source_visible)
        M("scene_suggest", self._mon_scene_suggest)
        M("hwinfo", self._mon_hwinfo)
        M("weather", self._mon_weather)
        M("fps", self._mon_fps)
        M("frametime", self._mon_frametime)
        M("wavelink_meter", self._mon_wavelink_meter)
        M("wavelink_level", self._mon_wavelink_level)
        M("wavelink_mute", self._mon_wavelink_mute)
        M("wavelink_main_output", self._mon_wavelink_main_output)
        M("winaudio_default", self._mon_winaudio_default)
        M("winaudio_volume", self._mon_winaudio_volume)
        M("app_volume", self._mon_app_volume)
        M("obsbot_cam", self._mon_obsbot_cam)
        M("obsbot_track", self._mon_obsbot_track)
        M("interception_status", self._mon_interception_status)   # Hardware-Treiber-Status für Makro-Buttons
        M("arduino_status", self._mon_arduino_status)   # Arduino-HID-Bridge-Status für Makro-Buttons
        M("lock_state", self._mon_lock_state)   # NumLock/CapsLock/ScrollLock-Umschaltstatus (animierter Ziffernblock)

    def _register_extra_handlers(self) -> None:
        """Hook für Hüllen: zusätzliche (hüllen-spezifische) Capabilities registrieren.
        Im reinen Kern ein No-op — die generische Teilmenge kommt über _register_core_handlers()."""
        pass

    # ── Integrations-Registry (Basis + generische Fremd-App + host-injizierte) ────────────
    def _register_extra_integrations(self) -> None:
        """Hook für Hüllen: host-eigene Integrationen registrieren (z.B. die Eigensteuerung einer
        größeren App). Im reinen Kern ein No-op — der Kern bringt nur Basis + die generischen
        Fremd-App-Integrationen (siehe ``deckcore.integrations``) mit."""
        pass

    def register_integration(self, entry: dict) -> None:
        """Eine host-eigene Integration anmelden (im ``_register_extra_integrations()``-Hook genutzt).
        ``entry`` = {id, emoji, label, description, actions[], monitors[], requires?}. Gleiche id
        überschreibt (zuletzt registrierte gewinnt)."""
        eid = str(entry.get("id") or "").strip()
        if not eid:
            return
        self._extra_integrations = [e for e in self._extra_integrations if e.get("id") != eid]
        self._extra_integrations.append({**entry, "id": eid})

    def integrations(self) -> list[dict]:
        """Vollständige Integrations-Liste (Basis + generische + host-injizierte)."""
        return _integrations.all_integrations(self._extra_integrations)

    def _used_integration_ids(self, ids: set) -> set:
        """Teilmenge von ``ids``, deren Caps von BESTEHENDEN Buttons genutzt werden (egal ob seed_all).
        → garantiert, dass kein in Benutzung befindlicher Button-Typ aus dem Editor verschwindet."""
        ids = set(ids)
        owners = _integrations.cap_owners(self.integrations())
        used: set[str] = set()
        for b in self._buttons:
            for cap in _button_action_types(b) | {(b.get("monitor") or {}).get("type")}:
                if owners.get(cap) in ids:
                    used.add(owners[cap])
        return used

    def _seed_default_enabled(self, ids: set) -> set:
        """Welche der ``ids`` sollen standardmäßig AN sein? Host mit ``integrations_seed_all`` → alle;
        sonst nur die, deren Caps bestehende Buttons schon nutzen (kein Button-Typ verschwindet)."""
        return set(ids) if self._integrations_seed_all else self._used_integration_ids(ids)

    def _load_integrations(self) -> None:
        """Lädt ``runtime/integrations.json`` (``{enabled:[…], seen:[…]}``). Fehlt die Datei → einmalige
        Voll-Migration. Existiert sie → der gespeicherte Aktiv-Stand gilt, ABER **neu eingeführte**
        Integrationen (nicht in ``seen``) werden einmalig korrekt geseedet (``seen`` fehlt ganz =
        Alt-Datei → nur in-Benutzung-aber-fehlende nachziehen, damit kein Button-Typ aus dem Editor
        verschwindet). So bleiben bewusste User-Abschaltungen bekannter Integrationen erhalten."""
        non_base_ids = {it["id"] for it in self.integrations() if not it.get("base")}
        f = self._runtime / "integrations.json"
        if not f.exists():
            self._integrations_enabled = self._seed_default_enabled(non_base_ids)
            self._integrations_seen = set(non_base_ids)
            self._save_integrations()
            return
        try:
            raw = json.loads(f.read_text(encoding="utf-8-sig"))
        except Exception as e:  # noqa: BLE001
            log.warning("integrations.json unlesbar: %s", e)
            raw = {}
        self._integrations_enabled = {str(x) for x in (raw.get("enabled") or [])}
        has_seen = "seen" in (raw or {})
        self._integrations_seen = {str(x) for x in (raw.get("seen") or [])}
        if has_seen:
            new_ids = non_base_ids - self._integrations_seen          # echte Neuzugänge
            if new_ids:
                self._integrations_enabled |= self._seed_default_enabled(new_ids)
        else:
            # Alt-Datei ohne seen-Tracking: konservativ — NUR in-Benutzung-aber-fehlende nachziehen
            # (ignoriert seed_all, damit bewusst abgeschaltete bekannte Integrationen AUS bleiben).
            self._integrations_enabled |= self._used_integration_ids(non_base_ids)
        self._integrations_seen = set(non_base_ids)
        self._save_integrations()

    def _save_integrations(self) -> None:
        f = self._runtime / "integrations.json"
        try:
            f.write_text(json.dumps({"enabled": sorted(self._integrations_enabled),
                                     "seen": sorted(self._integrations_seen)}, indent=2,
                                    ensure_ascii=False), encoding="utf-8")
        except Exception as e:  # noqa: BLE001
            log.warning("integrations.json nicht speicherbar: %s", e)

    def enabled_integration_ids(self) -> set:
        """Aktive Integrationen (Basis zählt implizit immer als aktiv)."""
        return set(self._integrations_enabled)

    def integrations_public(self) -> list[dict]:
        """Für API/Tab: jede Integration + ``enabled``-Flag (Basis immer True)."""
        return [{**it, "enabled": bool(it.get("base")) or it["id"] in self._integrations_enabled}
                for it in self.integrations()]

    def set_integration_enabled(self, iid: str, on: bool) -> bool:
        """Integration an-/abschalten (Basis nicht abschaltbar). Rückgabe True = ok/geändert.
        ⚠ Reines Editor-Gating — Handler bleiben registriert, bestehende Buttons laufen weiter."""
        it = next((x for x in self.integrations() if x["id"] == iid), None)
        if not it or it.get("base"):
            return False
        if on:
            self._integrations_enabled.add(iid)
        else:
            self._integrations_enabled.discard(iid)
        self._save_integrations()
        return True

    def visible_cap_types(self) -> set:
        """Cap-Typen, die im Editor sichtbar sein sollen (Basis + aktive Integrationen). Ab P2 vom
        Gating in ``options()`` genutzt; in P1 nur bereitgestellt (options() bleibt ungefiltert)."""
        return _integrations.visible_cap_types(self.integrations(), self._integrations_enabled)

    def integration_status(self, iid: str, probe: bool = False) -> dict:
        """Live-Voraussetzungs-Status einer Integration für den Tab: ``{state, detail}`` mit
        state ∈ ``ok`` (App/Dienst erreichbar/verbunden) · ``off`` (nicht erreichbar/läuft nicht) ·
        ``na`` (im Build nicht enthalten) · ``unknown`` (kein externer Check — z.B. Host-eigene
        Integrationen). ``probe`` erzwingt bei den verbindungsbasierten einen frischen Versuch.
        Defensiv: eine fehlende/abgestürzte App ergibt ``off``, crasht nie."""
        try:
            if iid in self._libraries:
                lib = self._libraries[iid]["get"]()
                n = len(lib.library() or [])
                lib_dir = str((lib.config() or {}).get("library_dir") or "")
                if not lib_dir:
                    return {"state": "off", "detail": "Kein Ordner (config.json library_dir)"}
                return {"state": "ok", "detail": f"{n} Titel im Ordner"} if n \
                    else {"state": "off", "detail": "Ordner leer oder nicht erreichbar"}
            if iid == "obs":
                s = self.obs_status(probe=probe) or {}
                if not s.get("available", True):
                    return {"state": "na", "detail": "Kein OBS-Support in diesem Build"}
                return {"state": "ok", "detail": "verbunden"} if s.get("connected") \
                    else {"state": "off", "detail": s.get("error") or "OBS nicht erreichbar (WebSocket aus?)"}
            if iid == "wavelink":
                s = self.wavelink_status(probe=probe) or {}
                return {"state": "ok", "detail": "verbunden"} if s.get("connected") \
                    else {"state": "off", "detail": "Wave Link läuft nicht / nicht gefunden"}
            if iid == "hwinfo":
                s = self.hwinfo_sensors() or {}
                n = len(s.get("sensors") or [])
                return {"state": "ok", "detail": f"{n} Sensoren"} if s.get("available") \
                    else {"state": "off", "detail": "HWiNFO nicht erreichbar / keine Sensoren freigegeben"}
            if iid == "presentmon":
                s = self.frametime_status() or {}
                return {"state": "ok", "detail": s.get("reason") or "Dienst bereit"} if s.get("available") \
                    else {"state": "off", "detail": s.get("reason") or "Intel-PresentMon-Dienst nicht gefunden"}
            if iid == "displayfusion":
                return {"state": "ok", "detail": "installiert"} if _df_command_path() \
                    else {"state": "off", "detail": "DisplayFusion nicht installiert"}
            if iid == "obsbot":
                st = (self.obsbot_status(probe=probe) or {}).get("state")
                if st == "ready":
                    return {"state": "ok", "detail": "Center-frei steuerbar (UVC)"}
                labels = {"no_cam": "Keine OBSBOT-Kamera gefunden (USB? in OBS wach?)",
                          "unavailable": "UVC nicht verfügbar (comtypes/pygrabber fehlen)"}
                return {"state": "off", "detail": labels.get(st, "nicht erreichbar")}
            if iid == "audio":
                ok = bool((self.winaudio_status() or {}).get("available"))
                return {"state": "ok", "detail": "Windows-Audio steuerbar" if ok else "Windows-Audio nicht steuerbar"}
            if iid == "hotkey":
                # Makros gehen IMMER (SendInput) — der Treiber ist optional. „ok" wenn Hardware-Treiber
                # bereit (TTLS-tauglich), sonst neutral (grau): Standard-Tasten funktionieren trotzdem.
                st = self.interception_status() or {}
                if st.get("available"):
                    return {"state": "ok", "detail": "Hardware-Treiber bereit (Interception)"}
                if st.get("pending"):
                    return {"state": "unknown", "detail": "Treiber-Status unbekannt (Abfrage läuft) · Standard-Tasten (SendInput) gehen"}
                return {"state": "unknown", "detail": "Standard-Tasten (SendInput) · Treiber optional"}
        except Exception as e:  # noqa: BLE001
            return {"state": "off", "detail": f"Status-Fehler: {e}"}
        return {"state": "unknown", "detail": ""}   # Host-eigene Integrationen ohne externe Voraussetzung

    def integrations_status(self, probe: bool = False) -> dict:
        """Live-Status ALLER Integrationen ``{id: {state, detail}}`` — speist den Tab."""
        return {it["id"]: self.integration_status(it["id"], probe=probe) for it in self.integrations()}

    def integration_elements(self, iid: str) -> dict:
        """LIVE ausgelesene, generierbare Elemente einer Integration — fürs Checkbox-Panel des Tabs.
        ``{available, reason?, groups:[{key,label,items:[{id,label,bid?,present?}]}], toggles, options}``.
        Reichert jedes 1:1-synchronisierbare Item um ``bid`` (Pool-Button-id) + ``present`` (existiert
        schon) an → das Panel hakt Vorhandenes vor, und Generieren kann Abgewähltes gezielt entfernen.
        (obsbot/base sind additiv → kein bid/present.)"""
        el = self._elements_raw(iid)
        if not el.get("available"):
            return el
        pool_ids = {b.get("id") for b in self._buttons}
        for g in el.get("groups", []):
            for it in g.get("items", []):
                bid = it.get("bid") or self._integration_bid(iid, g["key"], it["id"])
                if bid:
                    it["bid"] = bid
                    # „present" = angehakt = der Button existiert im Pool. Abwählen LÖSCHT ihn (Pool +
                    # alle Decks) — kein verstecktes „hidden"-Zwischending mehr (eine Button-Klasse).
                    it["present"] = bid in pool_ids
                    if it.get("present") and it.get("renders"):   # aktuelle Darstellung des vorhandenen Buttons vorwählen
                        cur = (next((b for b in self._buttons if b.get("id") == bid), {}) or {}).get("render")
                        it["render"] = cur if cur in ("graph", "gauge") else "value"
        if iid == "wavelink":
            for tg in el.get("toggles", []):
                if tg.get("key") == "couple":
                    tg["bid"] = "wl_couple_toggle"
                    tg["present"] = "wl_couple_toggle" in pool_ids
        if iid == "obsbot":
            # present je Funktion = existiert ein obsbot-Button dieser Funktion (irgendeine Cam)?
            # cameras-Default = höchste vorhandene Cam-Nummer + 1 (damit „Anwenden" nicht versehentlich
            # Kameras dazu/weg generiert).
            _fsuf = {"center": ("recenter",), "track": ("track",), "move": ("up", "down", "left", "right")}
            obids = [b for b in pool_ids if b and b.startswith("obsbot_c")]
            for g in el.get("groups", []):
                if g.get("key") != "functions":
                    continue
                for it in g.get("items", []):
                    sufs = _fsuf.get(it["id"], ())
                    it["present"] = bool(sufs) and any(b.endswith(tuple("_" + s for s in sufs)) for b in obids)
            cams_seen = [int(b[8]) for b in obids if len(b) > 8 and b[8].isdigit()]
            if cams_seen:
                for op in el.get("options", []):
                    if op.get("key") == "cameras":
                        op["default"] = min(max(cams_seen) + 1, 4)
            # Live-Discovery (opportunistisch): OBSBOT Center meldet pro Slot Verbindung + Name, WENN es
            # antwortet. Erkannte Namen als Hinweis + (nur bei noch leerem Pool) als Anzahl-Vorbelegung; die
            # manuelle Anzahl bleibt Fallback/Override. EHRLICH: Steuerung läuft live, der Tracking-Status
            # ist deck-getrieben (OBSBOT liefert dafür keine OSC-Rückmeldung).
            try:
                _st = self._obsbot.status()
            except Exception:  # noqa: BLE001
                _st = {}
            _det = sorted((int(di), str((info or {}).get("name") or "").strip())
                          for di, info in ((_st or {}).get("devices") or {}).items()
                          if (info or {}).get("connected"))
            if _det and not cams_seen:
                for op in el.get("options", []):
                    if op.get("key") == "cameras":
                        op["default"] = min(max(d for d, _ in _det) + 1, 4)
            _names = [nm for _, nm in _det if nm]
            _honest = ("Steuerung läuft live über rohes UVC (kein OBSBOT Center nötig) — "
                       "Tracking inkl. echtem Readback.")
            if _names:
                el["note"] = "🔍 Erkannt: " + ", ".join(_names) + " · " + _honest
            elif (_st or {}).get("reachable"):
                el["note"] = "🔍 OBSBOT erreichbar — Geräteliste lädt, ggf. erneut öffnen. " + _honest
            else:
                el["note"] = _honest
        return el

    def _elements_raw(self, iid: str) -> dict:
        """Rohe Element-Auslese (ohne bid/present). Defensiv: fehlende App → available:false + Grund."""
        try:
            if iid in self._libraries:
                return self._library_elements(iid)
            if iid == "folders":
                # Jeder angelegte Ordner (Sub-Deck) als ankreuzbares Element → bid folder_<slug>.
                items = [{"id": d["id"], "label": d.get("label") or d["id"]}
                         for d in self._decks if d.get("folder") and not d.get("plugin")]
                return {"available": True, "groups": [
                    {"key": "folders", "label": "Ordner — ankreuzen legt den Öffnen-Button an", "items": items}]}
            if iid == "wavelink":
                snap = self._wl.snapshot()
                if not snap.get("app"):
                    return {"available": False, "reason": "Wave Link läuft nicht"}
                def _mk(lst):
                    return [{"id": str(x.get("id")), "label": str(x.get("name") or x.get("id"))}
                            for x in (lst or []) if x.get("id")]
                return {"available": True, "groups": [
                    {"key": "mixes", "label": "Mixe — Fader + VU", "items": _mk(snap.get("mixes"))},
                    {"key": "channels", "label": "Channels — Fader + VU", "items": _mk(snap.get("channels"))},
                    {"key": "outputs", "label": "Ausgänge — Main-Output-Wähler", "items": _mk(snap.get("outputDevices"))},
                ], "toggles": [{"key": "couple", "label": "Windows-Standardgerät ↔ Wave-Link-Main koppeln"}]}
            if iid == "hwinfo":
                s = self.hwinfo_sensors() or {}
                if not s.get("available"):
                    return {"available": False, "reason": _HWINFO_SETUP_HINT}
                RND = [["auto", "Auto"], ["value", "Wert"], ["graph", "Graph"], ["gauge", "Gauge"], ["bar", "Balken"]]
                raw = [x for x in (s.get("sensors") or []) if x.get("key")]
                _many = len(raw) > _HW_AUTO_CAP   # sehr viele Sensoren → nur „primäre" vorauswählen (sonst „alles" = Chaos)
                # Nach Familie gruppieren (GPU/CPU/RAM/Board/Strom/Lüfter/Wasser/…) → bei vielen Sensoren navigierbar
                # statt einer 300er-Liste. Gruppen-KEYS sind für hwinfo egal (alle Gruppen = Sensoren →
                # _integration_bid/generate behandeln sie einheitlich); Reihenfolge stabil (_HW_FAM_ORDER), leere Familien weg.
                FAM_ORDER = _HW_FAM_ORDER
                buckets = {}
                for x in raw:
                    label = str(x.get("label") or x.get("key"))
                    unit = str(x.get("unit") or "")
                    it = {"id": str(x.get("key")), "label": "%s (%s%s)" % (label, x.get("value"), unit),
                          "render": "auto", "renders": RND}
                    grp = str(x.get("group") or x.get("sensor") or "")
                    if _many:
                        it["recommend"] = _hwinfo_essential(label, unit, grp)
                    buckets.setdefault(_smart_classify(label, unit, grp)["cat"], []).append(it)
                ordered = [c for c in FAM_ORDER if c in buckets] + [c for c in buckets if c not in FAM_ORDER]
                groups = [{"key": "fam_" + _slug(cat), "label": cat, "items": buckets[cat]} for cat in ordered]
                _srcname = {"shm": "Shared Memory", "registry": "Registry/Gadget"}.get(str(s.get("source") or ""), "")
                note = ("💡 Gelesen werden die in HWiNFO freigegebenen Sensoren"
                        + (" (Quelle: %s)" % _srcname if _srcname else "") + ". Mehr/weniger Sensoren: " + _HWINFO_ENABLE_STEPS)
                if _many:
                    note += " ⚠ Sehr viele erkannt — vorausgewählt sind nur die empfohlenen; hake bei Bedarf weitere an."
                return {"available": True, "note": note, "groups": groups, "dashboard": True,
                        "options": [
                            {"key": "render_mode", "label": "Darstellung",
                             "choices": [["graph", "📈 Graphen (Smart-Skala)"], ["smart", "🎯 Gemischt (mit Gauges/Balken)"]],
                             "default": "graph"},
                            {"key": "color_mode", "label": "Farben",
                             "choices": [["source", "Quelle (GPU grün, CPU gelb …)"], ["theme", "Theme-gebunden"]],
                             "default": (self._look.get("colorMode") or "source")},
                            {"key": "curation", "label": "Umfang",
                             "choices": [["essential", "Empfohlen (wichtigste)"], ["all", "Alle Sensoren"]],
                             "default": "essential"},
                            {"key": "override_colors", "label": "Alte Farbwerte überschreiben",
                             "type": "bool", "default": False}]}
            if iid == "obs":
                sc = (self.obs_scenes() or {}).get("scenes") or []
                if not sc:
                    return {"available": False, "reason": "OBS nicht verbunden / keine Szenen"}
                srcs = (self.obs_scene_items() or {}).get("sources") or []
                return {"available": True, "groups": [
                    {"key": "scenes", "label": "Szenen — Wechsel-Buttons", "items": [{"id": str(n), "label": str(n)} for n in sc]},
                    {"key": "sources", "label": "Quellen — ein-/ausblenden", "items": [{"id": str(s), "label": str(s)} for s in srcs]},
                    {"key": "controls", "label": "Steuerung", "items": [
                        {"id": "stream", "label": "Stream starten/stoppen"}, {"id": "record", "label": "Aufnahme starten/stoppen"}]},
                ]}
            if iid == "presentmon":
                return {"available": True, "groups": [{"key": "metrics", "label": "Metriken",
                        "items": [{"id": "fps", "label": "FPS"}, {"id": "frametime", "label": "Frametime (ms)"}]}]}
            if iid == "displayfusion":
                profs = (self.displayfusion_profiles() or {}).get("profiles") or []
                if not profs:
                    return {"available": False, "reason": "DisplayFusion nicht installiert / keine Profile"}
                # ⚠ profs sind dicts {name,last_used,active} — die item-id MUSS der reine Profil-NAME sein,
                # weil generate_displayfusion_buttons(only=…) per Name matcht. str(p) (stringifizierter dict)
                # hätte nie gematcht → „0 Buttons erstellt" + Häkchen springen zurück (Bug 2026-06-26).
                _pn = lambda p: str(p.get("name") if isinstance(p, dict) else p)
                return {"available": True, "groups": [{"key": "profiles", "label": "Monitor-Profile",
                        "items": [{"id": _pn(p), "label": _pn(p)} for p in profs]}]}
            if iid == "obsbot":
                return {"available": True,
                        "options": [{"key": "cameras", "label": "Kameras", "type": "number", "default": 2}],
                        "groups": [{"key": "functions", "label": "Funktionen je Kamera", "items": [
                            {"id": "center", "label": "Zentrieren"}, {"id": "track", "label": "Tracking-Toggle"},
                            {"id": "move", "label": "Schwenken (hoch/runter/links/rechts)"}]}]}
            if iid == "audio":
                groups = [{"key": "audio", "label": "Windows-Lautstärke (Master-Fader)",
                           "items": [{"id": "volume", "label": "Windows-Lautstärke-Fader"}]}]
                apps = (self.audio_sessions() or {}).get("sessions") or []
                if apps:
                    groups.append({"key": "apps",
                                   "label": "App-Lautstärke — je Programm ein Fader (App-Mixer)",
                                   "items": [{"id": str(a.get("proc")), "label": str(a.get("name") or a.get("proc"))}
                                             for a in apps if a.get("proc")]})
                devs = (self.winaudio_devices() or {}).get("devices") or []
                if devs:
                    groups.append({"key": "devices",
                                   "label": "Standard-Ausgabegerät — je Gerät ein Umschalt-Button",
                                   "items": [{"id": str(d.get("id")), "label": str(d.get("name") or d.get("id"))}
                                             for d in devs if d.get("id")]})
                return {"available": True, "groups": groups}
        except Exception as e:  # noqa: BLE001
            return {"available": False, "reason": f"Auslese-Fehler: {e}"}
        return {"available": True, "groups": []}   # host-eigene (z.B. cockpit_*) — nichts generierbares

    def integrations_elements(self) -> dict:
        """Elemente ALLER Integrationen ``{id: {...}}`` — fürs Tab (ein Aufruf, lazy pro Panel-Öffnung sinnvoller)."""
        return {it["id"]: self.integration_elements(it["id"]) for it in self.integrations()}

    def _pool_upsert(self, fn: dict, pool_cat: str = "") -> bool:
        """Einen Button additiv/idempotent in den Pool legen (stabile id; User-Kosmetik bleibt via
        _regen_preserve). Rückgabe True = neu erstellt, False = aktualisiert. Speichert NICHT (Aufrufer bündelt)."""
        if pool_cat:
            fn["pool_cat"] = pool_cat
        idx = next((i for i, b in enumerate(self._buttons) if b.get("id") == fn["id"]), None)
        if idx is not None:
            self._buttons[idx] = _regen_preserve(self._buttons[idx], fn)
            created = False
        else:
            self._buttons.append(fn)
            created = True
        self._removed.discard(fn["id"])
        if pool_cat and pool_cat not in self._pool_categories:
            self._pool_categories.append(pool_cat)
        return created

    def _pool_remove(self, bid: str, remember: bool = True) -> bool:
        """Einen generierten Button aus Pool + ALLEN Deck-Items entfernen (wie delete_button, aber
        ohne save — der Aufrufer bündelt). Rückgabe True, wenn etwas entfernt wurde.
        ``remember=False`` = die Quelle ist verschwunden (Track/Sensor weg), KEINE bewusste
        Abwahl → der Button darf wiederkommen, sobald die Quelle wieder da ist."""
        bid = str(bid or "")
        n0 = len(self._buttons)
        self._buttons = [b for b in self._buttons if b.get("id") != bid]
        for d in self._decks:
            d["items"] = [it for it in d["items"] if it["button"] != bid]
        self._resolved.pop(bid, None)
        self._poll_cache.pop(bid, None)
        if len(self._buttons) < n0:
            if remember:
                self._remember_removed(bid)   # kein Re-Seed
            return True
        return False

    def _remember_removed(self, bid: str) -> None:
        """Bewusst geloeschte Taste merken (kein Re-Seed). Erzeugte Tasten merkt der Kern nie:
        sie kommen aus ihrem Erzeuger, ausblenden regelt dessen Sicht (Neueste/Favoriten)."""
        if not self._generated_owner(bid):
            self._removed.add(str(bid))

    def _btn_hidden(self, bid) -> bool:
        """True, wenn der Pool-Button als AUSGEBLENDET markiert ist (existiert weiter, ist nur aus
        Palette/Vorschlägen genommen — bleibt platzierbar + auf platzierten Decks aktiv). Pool-Ebene,
        getrennt vom Deck-Item-``hidden`` (das nur EIN Deck betrifft)."""
        b = next((x for x in self._buttons if x.get("id") == bid), None)
        return bool(b and b.get("hidden"))

    def _pool_set_hidden(self, bid, hidden: bool = True) -> bool:
        """Pool-Button aus-/einblenden statt löschen — er bleibt im Pool + auf platzierten Decks.
        Rückgabe True, wenn sich der Zustand geändert hat. Speichert NICHT (Aufrufer bündelt)."""
        for b in self._buttons:
            if b.get("id") == bid:
                if bool(b.get("hidden")) == bool(hidden):
                    return False
                if hidden:
                    b["hidden"] = True
                else:
                    b.pop("hidden", None)
                return True
        return False

    def _is_hide_group(self, iid: str, gk: str) -> bool:
        """DEPRECATED (2026-06-21): Abwählen LÖSCHT jetzt EINHEITLICH (Pool + alle Decks). Es gibt
        kein „Ausblenden statt Löschen" mehr — EINE Button-Klasse, kein verstecktes Zwischending.
        No-op, damit Alt-Aufrufer nicht brechen (immer löschen)."""
        return False

    def _button_owner(self, bid: str) -> str:
        """Welche Integration „besitzt" diesen Button (eigene vs. generierte Buttons trennen)?
        "" = keiner → eigener/freier Button (lebt im „Eigene Buttons"-Verwalter). Rein anhand der
        deterministischen Generator-IDs (keine Live-App-Abfrage). Hüllen erweitern für ihre
        Host-Integrationen (Prozesse/Bots …) via super() + eigener Logik. Quelle ist die
        Besitzer-Registry (``_CORE_OWNER_PREFIXES``/``_CORE_OWNER_IDS`` + zur Laufzeit angemeldete
        Praefixe der Mediatheken und Host-Generatoren) — keine Praefix-Liste im Code-Zweig."""
        s = str(bid or "")
        if not s:
            return ""
        own = self._owner_ids.get(s)
        if own:
            return own
        # Laengster passender Praefix gewinnt (z.B. „wl_mix_" vor einem hypothetischen „wl_").
        best = ""
        for pref, owner in self._owner_prefixes.items():
            if pref and s.startswith(pref) and len(pref) > len(best):
                best, own = pref, owner
        return own or ""

    def register_owner_prefix(self, prefix: str, owner: str) -> None:
        """Einen Generator-Praefix (oder eine feste Button-id ohne Praefix-Charakter) einer
        Integration als Besitzer zuordnen. Mediatheken melden sich ueber ``register_library``
        automatisch; Host-Generatoren rufen das direkt. Gleicher Praefix ueberschreibt."""
        p, o = str(prefix or ""), str(owner or "")
        if p and o:
            self._owner_prefixes[p] = o

    def register_generated_prefix(self, prefix: str, owner: str) -> None:
        """Praefix eines Erzeugers anmelden, dessen Tasten nur im Speicher leben: Besitzer wie
        ``register_owner_prefix``, dazu nie gespeichert, sobald der Erzeuger einmal abgeleitet hat,
        und keine gemerkten Abwahlen (alte ``removed``-Eintraege mit dem Praefix fallen weg)."""
        p, o = str(prefix or ""), str(owner or "")
        if not (p and o):
            return
        self.register_owner_prefix(p, o)
        self._generated_prefixes[p] = o
        self._removed = {r for r in self._removed if not str(r).startswith(p)}

    def register_generated_page(self, key: str, prefix: str, build) -> None:
        """Eine aus Live-Daten erzeugte Seite (``replace_generated_page``) anmelden. ``build()``
        baut ihren Grundstand (z. B. leere Seite mit Steuerzeile) und laeuft im
        Bereitschaftsschritt ``prepare_generated`` nach dem Laden."""
        self.register_generated_prefix(prefix, key)
        self._generated_pages[str(key)] = {"prefix": str(prefix), "build": build}

    def _generated_owner(self, bid) -> str:
        """Erzeuger einer nur im Speicher lebenden Taste, sonst ""."""
        s = str(bid or "")
        best, own = "", ""
        for pref, owner in self._generated_prefixes.items():
            if pref and s.startswith(pref) and len(pref) > len(best):
                best, own = pref, owner
        return own

    def _mark_derived(self, prefix: str) -> None:
        """Erzeuger hat seinen Stand abgeleitet: ab jetzt bleiben seine Tasten aus der Datei."""
        if str(prefix or "") in self._generated_prefixes:
            self._derived_prefixes.add(str(prefix))

    def _integration_bid(self, iid: str, gk: str, item_id) -> str:
        """Deterministische Pool-Button-id eines generierbaren Elements — für present-Markierung +
        Sync-Remove. Gibt "" zurück, wenn das Element NICHT 1:1-synchronisierbar ist (obsbot/base =
        additiv: ein Häkchen ⇒ mehrere/nicht-deterministische Buttons)."""
        if iid in self._libraries:
            # Mediathek: Track-ids sind bereits Slugs (Jukebox.library()); Gruppen = Stile.
            return str(self._libraries[iid].get("prefix") or "") + str(item_id)
        s = _slug(str(item_id))
        if iid == "wavelink":
            pref = {"mixes": "wl_mix_", "channels": "wl_chan_", "outputs": "wl_out_"}.get(gk)
            return (pref + s) if pref else ""
        if iid == "hwinfo":   # alle HWiNFO-Gruppen sind Sensoren (nach Familie gruppiert) → einheitlich hw_<slug>
            return "hw_" + s
        if iid == "obs":
            if gk == "scenes":
                return "scene_" + s
            if gk == "sources":
                return "obssrc_" + s
            if gk == "controls":
                return "obs_" + str(item_id)   # obs_stream / obs_record
        if iid == "presentmon" and gk == "metrics":
            return "pm_" + str(item_id)
        if iid == "displayfusion" and gk == "profiles":
            return "df_" + s
        if iid == "audio" and gk == "audio" and str(item_id) == "volume":
            return "wa_master"
        if iid == "audio" and gk == "apps":
            return "app_" + s
        if iid == "audio" and gk == "devices":
            return "wa_dev_" + s
        if iid == "folders" and gk == "folders":
            return "folder_" + s
        return ""

    def integration_generate_selected(self, iid: str, sel: dict) -> dict:
        """Baut NUR die ausgewählten Elemente einer Integration in den Pool (additiv + idempotent).
        ``sel = {groups:{key:[ids]}, toggles:{key:bool}, options:{key:val}}``. Rückgabe
        ``{ok, created, updated}`` (oder ``{ok:False, reason}``). Die einfachen/komplexen Generatoren
        (obs/displayfusion/obsbot/base) werden über die bewährten Methoden gebaut; Wave Link/HWiNFO/
        PresentMon selektiv inline."""
        sel = sel or {}
        groups = sel.get("groups") or {}
        options = sel.get("options") or {}
        toggles = sel.get("toggles") or {}
        created = updated = removed = hidden = 0
        if iid in self._libraries:
            return self._library_generate_selected(iid, groups)

        def _u(fn, cat):
            nonlocal created, updated
            if self._pool_upsert(fn, cat):
                created += 1
            else:
                updated += 1
        try:
            if iid == "wavelink":
                snap = self._wl.snapshot()
                if not snap.get("app"):
                    return {"ok": False, "reason": "wavelink_offline"}
                by = lambda lst: {str(x.get("id")): x for x in (lst or []) if x.get("id")}
                mixes, chans, outs = by(snap.get("mixes")), by(snap.get("channels")), by(snap.get("outputDevices"))
                for mid in groups.get("mixes", []):
                    m = mixes.get(str(mid))
                    if not m:
                        continue
                    nm = str(m.get("name") or mid)
                    _u(_wl_mix_def(mid, nm), "Wave Link")
                for cid in groups.get("channels", []):
                    c = chans.get(str(cid))
                    if not c:
                        continue
                    nm = str(c.get("name") or cid)
                    _u(_wl_chan_def(cid, nm), "Wave Link")
                for did in groups.get("outputs", []):
                    d = outs.get(str(did))
                    if not d:
                        continue
                    nm = str(d.get("name") or did)
                    _u(_wl_out_def(did, nm), "Wave Link")
                if toggles.get("couple"):
                    _u(_wl_couple_def(), "Wave Link")
            elif iid == "hwinfo":
                data = self._hwinfo.sensors() or {}
                if not data.get("available"):
                    return {"ok": False, "reason": "hwinfo_unavailable"}
                renders = sel.get("renders") or {}   # {sensor_key: 'auto'|'value'|'graph'|'gauge'}
                by = {str(s.get("key")): s for s in (data.get("sensors") or []) if s.get("key")}
                # Sensoren kommen jetzt nach Familie gruppiert (fam_*) — alle Gruppen einsammeln
                # (rückwärtskompatibel zur alten Einzel-Gruppe „sensors").
                for key in [k for ks in groups.values() for k in (ks or [])]:
                    s = by.get(str(key))
                    if not s:
                        continue
                    nm = str(s.get("label") or key)
                    unit = str(s.get("unit") or "").strip()
                    rnd = str(renders.get(str(key), "auto")).lower()
                    sm = _smart_classify(nm, unit, str(s.get("group") or s.get("sensor") or ""))
                    eff = sm["render"] if rnd == "auto" else rnd   # effektiver Render (auto = Klassifizierer-Wahl)
                    fn = {"id": _hw_bid(s), "label": nm, "pool_cat": "HWiNFO",
                          "action": {"type": "none"}, "monitor": _hw_monitor(s), "states": [],
                          "default": {"icon": "📊", "title": "{value}" + (" " + unit if unit else ""),
                                      "color": _hw_dcolor(sm, eff)}}
                    if rnd == "auto":
                        fn["pool_cat"] = sm["cat"]
                    if eff != "value":
                        fn["render"] = eff
                    opts = dict(sm["opts"]) if sm.get("opts") else None
                    if eff in ("gauge", "bar") and not opts:   # erzwungener Gauge/Bar ohne Klassifizier-Bereich → Default
                        opts = {"min": 0, "max": 100, "unit": unit, "color": "fam:" + sm["fam"]}
                    if eff in ("graph", "stat"):               # Graph/Stat: Familien-Token in opts → theme-follow
                        opts = {**(opts or {}), "color": "fam:" + sm["fam"]}
                    elif eff not in ("gauge", "bar"):          # value: keine Widget-Opts
                        opts = None
                    if opts:
                        fn["opts"] = opts
                    _u(fn, fn["pool_cat"])
            elif iid == "presentmon":
                for mid in groups.get("metrics", []):
                    pm = {"fps": ("FPS", "🎯", "{value}"), "frametime": ("Frametime", "📉", "{value} ms")}.get(str(mid))
                    if not pm:
                        continue
                    _u({"id": "pm_" + str(mid), "label": pm[0], "render": "graph",
                        "action": {"type": "none"}, "monitor": {"type": str(mid)}, "states": [],
                        "default": {"icon": pm[1], "title": pm[2], "color": "#222"}}, "⚡ Performance")
            elif iid == "obs":
                r = self.generate_obs_scene_buttons(groups.get("scenes", []))
                if not r.get("ok") and r.get("reason") != "no_scenes":
                    return r
                created += r.get("created", 0); updated += r.get("updated", 0)
                for name in groups.get("sources", []):
                    nm = str(name)
                    _u({"id": "obssrc_" + _slug(nm), "label": nm,
                        "action": {"type": "obs", "obs_action": "source_toggle", "scene": "*", "source": nm, "mode": "toggle"},
                        "monitor": {"type": "obs_source_visible", "scene": "*", "source": nm},
                        "states": [{"when": {"op": "truthy"}, "icon": "👁", "title": nm, "color": "ok"},
                                   {"when": {"op": "falsy"}, "icon": "🙈", "title": nm, "color": "off"}],
                        "default": {"icon": "👁", "title": nm, "color": "off"}}, "OBS-Quellen")
                _ctrl = {"stream": ("🔴", "Stream", "stream"), "record": ("⏺", "Aufnahme", "record")}
                for cid in groups.get("controls", []):
                    c = _ctrl.get(str(cid))
                    if not c:
                        continue
                    _u({"id": "obs_" + str(cid), "label": c[1],
                        "action": {"type": "obs", "obs_action": c[2], "mode": "toggle"},
                        "monitor": {"type": "none"}, "states": [],
                        "default": {"icon": c[0], "title": c[1], "color": "live"}}, "OBS-Steuerung")
            elif iid == "displayfusion":
                r = self.generate_displayfusion_buttons(only=groups.get("profiles", []))
                if not r.get("ok") and r.get("reason") != "no_profiles":
                    return r
                created += r.get("created", 0); updated += r.get("updated", 0)
            elif iid == "obsbot":
                cams = int(options.get("cameras", 2) or 2)
                funcs = set(str(x) for x in groups.get("functions", []))
                r = self.generate_obsbot_buttons(cams, only_funcs=list(funcs))
                if not r.get("ok"):
                    return r
                created += r.get("created", 0); updated += r.get("updated", 0)
                # OBSBOT-Sync: Buttons ABGEWÄHLTER Funktionen über ALLE Kameras entfernen. Ein Funktions-
                # Häkchen = mehrere Button-Suffixe je Cam → kein generisches 1:1-bid, daher hier speziell.
                _fsuf = {"center": ("recenter",), "track": ("track",), "move": ("up", "down", "left", "right")}
                _drop = tuple("_" + s for fk, sufs in _fsuf.items() if fk not in funcs for s in sufs)
                if _drop:
                    for bid in [b.get("id") for b in self._buttons]:
                        if bid.startswith("obsbot_c") and bid.endswith(_drop) and self._pool_remove(bid):
                            removed += 1
            elif iid == "audio":
                if "volume" in groups.get("audio", []):
                    _u(_winaudio_master_def("wa_master"), "Audio")
                want_apps = set(str(x) for x in groups.get("apps", []))
                if want_apps:
                    for a in ((self.audio_sessions() or {}).get("sessions") or []):
                        proc = str(a.get("proc") or "")
                        if not proc or proc not in want_apps:
                            continue
                        nm = str(a.get("name") or proc)
                        _u({"id": "app_" + _slug(proc), "label": nm, "render": "fader",
                            "action": {"type": "app_audio", "aa_action": "toggle_mute", "app_proc": proc},
                            "monitor": {"type": "app_volume"}, "states": [],
                            "default": {"icon": "🎵", "title": "{value}%", "color": "accent2"}}, "App-Lautstärke")
                want_devs = set(str(x) for x in groups.get("devices", []))
                if want_devs:
                    for d in ((self.winaudio_devices() or {}).get("devices") or []):
                        did = str(d.get("id") or "")
                        if not did or did not in want_devs:
                            continue
                        nm = str(d.get("name") or did)
                        _u(_winaudio_device_def(did, nm), "Audio-Geräte")
            elif iid == "folders":
                # Jeder angekreuzte Ordner → ein open_deck-Button (id folder_<slug>). Standard-Look =
                # Ordner-Symbol; via „🎨 Aussehen einfügen" frei überschreibbar. Abwählen entfernt ihn (Sync unten).
                by_deck = {d["id"]: d for d in self._decks if d.get("folder") and not d.get("plugin")}
                for did in groups.get("folders", []):
                    d = by_deck.get(str(did))
                    if not d:
                        continue
                    _u(self._folder_opener_def(d), "📁 Ordner")
            else:
                return {"ok": False, "reason": "Keine generierbaren Elemente"}
            # SYNC: 1:1-synchronisierbare Elemente, die NICHT (mehr) angehakt sind, aber als Button
            # existieren → entfernen (nur generator-eigene ids via bid; User-Buttons NIE). Macht das
            # Panel zum „so soll's aussehen"-Verwalter. (OBSBOT synct sich im eigenen Zweig oben, da
            # ein Häkchen mehreren Buttons × Kameras entspricht.)
            elx = self.integration_elements(iid)
            if elx.get("available"):
                pool_ids = {b.get("id") for b in self._buttons}
                for g in elx.get("groups", []):
                    want = set(str(x) for x in groups.get(g["key"], []))
                    for it in g.get("items", []):
                        bid = it.get("bid")
                        if not bid or str(it["id"]) in want or bid not in pool_ids:
                            continue
                        if self._is_hide_group(iid, g["key"]):
                            if self._pool_set_hidden(bid, True):   # abgewählt → ausblenden (nicht löschen)
                                hidden += 1
                        elif self._pool_remove(bid):
                            removed += 1
                for tg in elx.get("toggles", []):
                    bid = tg.get("bid")
                    if bid and not toggles.get(tg["key"]) and bid in pool_ids and self._pool_remove(bid):
                        removed += 1
            self._save(); self._schedule_recompute(); self._publish_cfg()
            return {"ok": True, "created": created, "updated": updated, "removed": removed, "hidden": hidden}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "reason": str(e)}

    # ── Schnellstart: proaktiver Einrichtungs-Assistent ───────────────────────────────
    def quickstart_scan(self) -> dict:
        """Schritt 1: welche Integrationen sind ERKANNT und haben generierbare Starter-Elemente?
        Eine Antwort (statt N Einzel-Calls) fürs Schnellstart-Panel. base/custom/folders übersprungen
        (keine Hardware/App-Erkennung mit Starter-Buttons; Windows-Audio bleibt drin = immer verfügbar).
        ``available`` = es gibt Elemente UND die Integration meldet sich nicht als offline."""
        SKIP = {"base", "custom", "folders"}
        try:
            statuses = self.integrations_status(probe=False) or {}
        except Exception:  # noqa: BLE001
            statuses = {}
        out = []
        for it in self.integrations():
            iid = it.get("id")
            if iid in SKIP:
                continue
            try:
                el = self._elements_raw(iid)
            except Exception:  # noqa: BLE001
                el = {"available": False}
            count = sum(len(g.get("items") or []) for g in (el.get("groups") or []))
            st = str((statuses.get(iid) or {}).get("state") or "unknown")
            avail = bool(el.get("available")) and count > 0 and st != "off"
            if iid == "weather":   # Monitor-only + holt selbst Daten → immer anbietbar (Kachel ist graceful)
                avail, count = True, max(count, 1)
            out.append({"id": iid, "emoji": it.get("emoji"), "label": it.get("label"),
                        "available": avail, "count": count, "state": st, "reason": el.get("reason") or ""})
        return {"integrations": out}

    def quickstart_apply(self, ids) -> dict:
        """Baut das kuratierte „✨ Start"-Deck — der erste Eindruck. IMMER-DA-Kern (kein Setup nötig):
        Desktop-Ordner (Windows) + Uhr, und — wenn Windows-Audio gewählt — Master-Lautstärke (2 hoch) +
        Ausgabegerät-Radial-Ordner + interaktiver App-Mixer. Dazu Highlights der ERKANNTEN Integrationen
        (OBS Live/Aufnahme · FPS). Reine Wiederverwendung vorhandener Generatoren/Ordner; danach alles
        frei editierbar. Frei-Layout, sauber gepackt. Idempotent (verschiebt/dupliziert nichts)."""
        want = set(str(x) for x in (ids or []))
        deck_id = self._start_deck()
        deck = self._deck(deck_id)
        if deck is None:
            return {"ok": False, "reason": "Start-Deck nicht anlegbar"}
        deck["layout"] = self._sanitize_layout({"free": True, "cols": 6}, deck["layout"])
        occ = set()
        for it in deck["items"]:   # bestehende Positionen reservieren (Idempotenz: nichts verschieben)
            if isinstance(it.get("x"), int) and isinstance(it.get("y"), int):
                for dx in range(max(1, int(it.get("w") or 1))):
                    for dy in range(max(1, int(it.get("h") or 1))):
                        occ.add((it["x"] + dx, it["y"] + dy))

        def _pack(w, h):
            y = 0
            while True:
                for x in range(6 - w + 1):
                    if all((x + dx, y + dy) not in occ for dx in range(w) for dy in range(h)):
                        for dx in range(w):
                            for dy in range(h):
                                occ.add((x + dx, y + dy))
                        return x, y
                y += 1
        placed = []

        def _tile(fn, pool_cat, w=1, h=1):
            self._pool_upsert(fn, pool_cat)
            bid = fn["id"]
            if any(i["button"] == bid for i in deck["items"]):
                return   # schon platziert → nicht verschieben (idempotent)
            x, y = _pack(w, h)
            it = {"button": bid, "category": "", "style": {}, "hidden": False, "x": x, "y": y}
            if w > 1:
                it["w"] = w
            if h > 1:
                it["h"] = h
            deck["items"].append(it)
            placed.append(bid)

        if "audio" in want:   # Audio-Kern (Master-Fader 2 hoch · Ausgabegerät-Radial · App-Mixer)
            _tile(_winaudio_master_def("wa_master"), "Audio", h=2)
            odf = self._outdev_folder()
            if odf:
                _tile({"id": "start_outdev", "label": "Ausgabegerät",
                       "action": {"type": "open_deck", "deck": odf, "mode": "radial"},
                       "monitor": {"type": "none"}, "states": [],
                       "default": {"icon": "🔊", "title": "Ausgabegerät"}}, "Audio")
            self.set_audio_mixer(True)   # interaktives Live-Mixer-Deck (App-Lautstärke) — Ordner öffnet es
            _tile({"id": "start_mixer", "label": "App-Mixer",
                   "action": {"type": "open_deck", "deck": "audio_mixer", "mode": "replace"},
                   "monitor": {"type": "none"}, "states": [],
                   "default": {"icon": "🎚", "title": "App-Mixer"}}, "Audio")
        dt = self.populate_desktop()   # Desktop-Ordner (Windows-universal) — immer, kein Setup
        if dt.get("ok"):
            # Den STANDARD-Ordner-Öffner (folder_<deck>, von populate_desktop angelegt) platzieren —
            # nicht mehr einen Einzel-Button „start_desktop". So lebt der Desktop-Öffner in der
            # „📁 Ordner"-Kategorie wie jeder andere Ordner (ankreuzbar/platzierbar/„present").
            dd = self._deck(dt["deck"])
            if dd is not None:
                _tile(self._folder_opener_def(dd), "📁 Ordner")
        _tile({"id": "start_clock", "label": "Uhr", "render": "clock",
               "action": {"type": "none"}, "monitor": {"type": "none"}, "states": [], "default": {}},
              "Widgets", w=2, h=2)
        if "weather" in want:   # Wetter-Kachel (opt-in; holt Daten aus dem Netz, ~20 min gecacht)
            _tile({"id": "start_weather", "label": "Wetter", "render": "readout",
                   "action": {"type": "none"}, "monitor": {"type": "weather"}, "states": [],
                   "default": {"icon": "🌤", "title": "{value}"}}, "Wetter", w=2)
        if "obs" in want:   # erkannte Integration: Live/Aufnahme (kuratiert, nicht „alles")
            for cid, ic, lbl in (("stream", "🔴", "Live"), ("record", "⏺", "Aufnahme")):
                _tile({"id": "obs_" + cid, "label": lbl,
                       "action": {"type": "obs", "obs_action": cid, "mode": "toggle"},
                       "monitor": {"type": "none"}, "states": [],
                       "default": {"icon": ic, "title": lbl, "color": "live"}}, "OBS-Steuerung")
        if "presentmon" in want:   # erkannte Integration: FPS-Graph
            _tile({"id": "pm_fps", "label": "FPS", "render": "graph",
                   "action": {"type": "none"}, "monitor": {"type": "fps"}, "states": [],
                   "default": {"icon": "🎯", "title": "{value}", "color": "#222"}}, "⚡ Performance", w=2)
        self._save(); self._schedule_recompute(); self._publish_cfg()
        return {"ok": True, "deck": deck_id, "placed": len(placed)}

    def _start_deck(self) -> str:
        """Das „✨ Start"-Deck finden oder anlegen (normales Deck in der Tableiste — der erste Eindruck)."""
        return self._named_deck("✨ Start", "✨", folder=False)

    def _named_deck(self, label: str, icon: str, folder: bool) -> str:
        """Ein Deck per Label finden oder anlegen. Rückgabe id ("" bei Fehlschlag)."""
        for d in self._decks:
            if d.get("label") == label:
                return d["id"]
        self.add_deck(label, icon, folder=folder)
        for d in self._decks:
            if d.get("label") == label:
                return d["id"]
        return ""

    def _named_folder(self, label: str, icon: str = "📁") -> str:
        """Ein Ordner-Deck (folder=True, nicht in der Tableiste) per Label finden oder anlegen.
        Defensiv: ein bereits existierendes gleichnamiges Deck wird zum Ordner gemacht (sonst taucht
        es nicht in der „📁 Ordner"-Kategorie auf → nicht platzierbar)."""
        did = self._named_deck(label, icon, folder=True)
        d = self._deck(did)
        if d is not None and not d.get("folder"):
            d["folder"] = True
        return did

    def _outdev_folder(self) -> str:
        """„🔊 Ausgabegerät"-Ordner: je Windows-Ausgabegerät ein set_default-Button (aktives grün) fürs
        Radial-Menü. Rückgabe deck-id ("" wenn keine Geräte). Nutzt die geteilte _winaudio_device_def."""
        devs = (self.winaudio_devices() or {}).get("devices") or []
        if not devs:
            return ""
        deck_id = self._named_folder("🔊 Ausgabegerät", "🔊")
        deck = self._deck(deck_id)
        for d in devs:
            did = str(d.get("id") or "")
            if not did:
                continue
            fn = _winaudio_device_def(did, str(d.get("name") or did))
            self._pool_upsert(fn, "Audio-Geräte")
            if deck and not any(it["button"] == fn["id"] for it in deck["items"]):
                deck["items"].append({"button": fn["id"], "category": "", "style": {}, "hidden": False})
        return deck_id

    def populate_desktop(self, refresh_only: bool = False) -> dict:
        """„🖥 Desktop"-Ordner: scannt den Windows-Desktop (User + Public) nach Verknüpfungen/Programmen
        und hält pro Eintrag einen launch-Button in einem Ordner. Zero-config, Windows-universal.
        Idempotent; bei sehr vielen Einträgen gedeckelt. **Voll synchronisierend:** neue Programme
        kommen dazu, entfernte fliegen raus. ``refresh_only=True`` aktualisiert NUR einen bereits
        bestehenden Desktop-Ordner (legt keinen an) — der leichte Auto-Refresh beim Panel-Laden.
        Speichert/pusht NUR bei echter Änderung (kein Publish-Sturm/keine Reload-Schleife)."""
        import os
        if os.name != "nt":
            return {"ok": False, "reason": "nur Windows"}
        existing = next((d for d in self._decks if d.get("folder") and d.get("label") == "🖥 Desktop"), None)
        if refresh_only and existing is None:
            return {"ok": False, "reason": "kein Desktop-Ordner", "changed": False}
        EXT = {".lnk": "🔗", ".url": "🌐", ".exe": "🚀", ".bat": "⚙", ".cmd": "⚙"}
        seen, items = set(), []
        for base_dir in (os.path.join(os.environ.get("USERPROFILE", ""), "Desktop"),
                         os.path.join(os.environ.get("PUBLIC", ""), "Desktop")):
            if not base_dir or not os.path.isdir(base_dir):
                continue
            try:
                names = sorted(os.listdir(base_dir))
            except OSError:
                continue
            for nm in names:
                stem, ext = os.path.splitext(nm)
                if ext.lower() not in EXT or stem.lower() in seen:
                    continue
                seen.add(stem.lower())
                items.append((stem, os.path.join(base_dir, nm), EXT[ext.lower()]))
        if not items and not refresh_only:
            return {"ok": False, "reason": "keine Desktop-Programme gefunden"}
        items = items[:_DESKTOP_CAP]
        deck_id = self._named_folder("🖥 Desktop", "🖥")
        deck = self._deck(deck_id)
        import urllib.parse
        changed = False
        if "🖥 Desktop" not in self._pool_categories:
            self._pool_categories.append("🖥 Desktop"); changed = True
        # Standard-Öffner „folder_<deck>" anlegen (wie jeder Ordner) → der Desktop-Ordner ist damit in der
        # „📁 Ordner"-Kategorie ankreuzbar + platzierbar (vorher gab es nur den Schnellstart-Einzelbutton).
        op_bid = "folder_" + _slug(deck_id)
        op_existed = any(b.get("id") == op_bid for b in self._buttons)
        self._make_folder_opener(deck_id)
        if not op_existed:
            changed = True   # nur ein FRISCH angelegter Öffner zählt als Änderung (kein Refresh-Sturm)
        by_id = {b.get("id"): i for i, b in enumerate(self._buttons)}
        want_bids = set()
        for stem, path, icon in items:
            bid = "desktop_" + _slug(stem)
            want_bids.add(bid)
            # ECHTES Programm-Icon (aus .lnk/.exe, lazy via /api/streamdeck/file_icon, browser-gecacht) als
            # Bild; das Typ-Emoji bleibt Fallback.
            fn = {"id": bid, "label": stem, "pool_cat": "🖥 Desktop",
                  "action": {"type": "launch", "path": path},
                  "monitor": {"type": "none"}, "states": [],
                  "default": {"icon": icon, "title": stem,
                              "image": "/api/streamdeck/file_icon?path=" + urllib.parse.quote(path)}}
            # Nur bei echtem Inhaltsunterschied ersetzen (sonst würde der Auto-Refresh jedes Mal „ändern"
            # melden → Save+Publish-Schleife). Vergleich über stabile JSON-Serialisierung.
            cur = self._buttons[by_id[bid]] if bid in by_id else None
            if cur is None:
                self._buttons.append(fn); changed = True
            elif json.dumps(cur, sort_keys=True, ensure_ascii=False) != json.dumps(fn, sort_keys=True, ensure_ascii=False):
                self._buttons[self._buttons.index(cur)] = fn; changed = True
            if bid in self._removed:
                self._removed.discard(bid); changed = True
            if deck and not any(it["button"] == bid for it in deck["items"]):
                deck["items"].append({"button": bid, "category": "", "style": {}, "hidden": False}); changed = True
        # Entfernte Desktop-Symbole: zugehörige Auto-Buttons (desktop_*) aus Pool + allen Decks raus.
        for b in [x for x in self._buttons if str(x.get("id", "")).startswith("desktop_") and x.get("id") not in want_bids]:
            if self._pool_remove(b["id"]):
                changed = True
        if changed:
            self._save(); self._schedule_recompute(); self._publish_cfg()
        return {"ok": True, "deck": deck_id, "count": len(items), "changed": changed}

    def _migrate_buttons(self, data: list) -> bool:
        """Hook für Hüllen: hüllen-spezifische Legacy-Migrationen am rohen Button-Pool
        (z.B. umbenannte Monitor-Typen). Im reinen Kern ein No-op. Rückgabe True, wenn
        etwas geändert wurde (dann wird die Registry neu gespeichert)."""
        return False

    # ── Registry-Persistenz ──────────────────────────────────────────────
    def _load(self) -> None:
        self._buttons_unreadable = False
        data: list = []
        raw_decks = None
        legacy_layout = None
        legacy_cats = None
        if self._file.exists():
            try:
                raw = json.loads(self._file.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict):
                    data = raw.get("buttons", [])
                    self._tick = _clamp_tick(raw.get("tick_seconds", self._tick), self._tick)
                    if isinstance(raw.get("removed"), list):
                        self._removed = {str(x) for x in raw["removed"]}
                    if isinstance(raw.get("decks"), list):
                        raw_decks = raw["decks"]
                    if isinstance(raw.get("pool_categories"), list):
                        _seen: set = set()
                        self._pool_categories = [s for s in (str(x).strip() for x in raw["pool_categories"])
                                                 if s and not (s in _seen or _seen.add(s))]
                    self._look = _sanitize_look(raw.get("look"))   # globaler Deck-Look (Stil/Druck/Ordner)
                    self._scene_flow = _sanitize_scene_flow(raw.get("scene_flow"))   # „logischer" Szenen-Ablauf
                    if isinstance(raw.get("plugin_pages"), dict):
                        self._plugin_page_ids.update({str(k): str(v) for k, v in raw["plugin_pages"].items() if k and v})
                    # Legacy-Top-Level (v1): EIN globales Layout + EINE globale Kategorie-Liste.
                    if isinstance(raw.get("layout"), dict):
                        legacy_layout = raw["layout"]
                    if isinstance(raw.get("categories"), list):
                        legacy_cats = [str(x) for x in raw["categories"]]
                else:
                    data = raw
            except Exception as e:  # noqa: BLE001
                log.error("streamdeck_buttons.json unlesbar — Datei bleibt unberuehrt, Sicherung daneben: %s", e)
                data = []
                # Codex R9 F15: Die Datei ist die einzige Wahrheit ueber alle Buttons. Ein einmaliger
                # Lesefehler darf sie nicht durch den leeren Ersatzstand ersetzen (vorher: Migration +
                # _save -> Deck weg, beim naechsten Start auch die Plugin-Instanzen). Bis zum naechsten
                # erfolgreichen Lesen wird nicht geschrieben (Ausnahme: bewusstes Zurueckspielen einer
                # Sicherung), und der Wiederanlauf-Abgleich der Plugin-Instanzen bleibt aus.
                self._buttons_unreadable = True
                self._keep_unreadable_copy()
        # Additives Seeding + Schema-Migration der Default-Buttons (Funktions-Pool). Fehlende
        # ergänzen; bestehende NUR bei höherem "_v" ersetzen (Schema-Upgrade). Buttons ohne
        # "_v" bleiben unangetastet → User-Anpassungen an eigenen Buttons gehen nicht verloren.
        by_id = {b.get("id"): i for i, b in enumerate(data)}
        seeded = False
        newly_seeded: list[dict] = []   # frisch ergänzte Default-Buttons → aufs Default-Deck legen
        for d in self._default_buttons:
            fresh = json.loads(json.dumps(d))
            if d["id"] in self._removed:
                continue   # User hat diesen Default bewusst gelöscht → nie wieder anlegen
            if d["id"] not in by_id:
                data.append(fresh); seeded = True; newly_seeded.append(fresh)
            else:
                cur = data[by_id[d["id"]]]
                if int(d.get("_v", 0)) > int(cur.get("_v", 0)):
                    # Funktion auffrischen; etwaige Platzierungs-Reste behalten (werden eh migriert).
                    for keep in ("deck", "group", "style"):
                        if keep in cur and keep not in fresh:
                            fresh[keep] = cur[keep]
                    data[by_id[d["id"]]] = fresh; seeded = True
        # Hüllen-spezifische Legacy-Migrationen am rohen Pool (Hook; Kern = No-op).
        if self._migrate_buttons(data):
            seeded = True

        # Platzierungs-Felder (deck/group/style) VOR dem Strippen für die Migration sichern.
        order = [b.get("id") for b in data if b.get("id")]
        placement = {b["id"]: {"deck": b.get("deck"), "group": b.get("group"),
                               "style": b.get("style")}
                     for b in data if b.get("id")}
        # Pool = reine FUNKTION (Platzierung raus → wandert in die Deck-Items).
        self._buttons = []
        for b in data:
            if not b.get("id"):
                continue
            for f in ("deck", "group", "style"):
                b.pop(f, None)
            self._buttons.append(b)
        valid_ids = {b["id"] for b in self._buttons}

        # ── Decks bestimmen: schon v2 (haben items/layout) → nur sanitizen; sonst migrieren ──
        migrated = False
        decks_are_v2 = bool(raw_decks) and all(
            isinstance(d, dict) and ("items" in d or "layout" in d) for d in raw_decks)
        if decks_are_v2:
            self._decks = self._sanitize_decks(raw_decks, valid_ids)
        else:
            self._decks = self._migrate_to_decks(order, placement, raw_decks,
                                                 legacy_layout, legacy_cats, valid_ids)
            migrated = True

        # Default-Deck garantieren + frisch geseedete Default-Buttons aufs Default-Deck legen.
        self._decks = self._ensure_default_deck(self._decks)
        placed = {it["button"] for d in self._decks for it in d.get("items", [])}
        seeded_placed = False
        for fresh in newly_seeded:
            bid = fresh.get("id")
            if bid and bid in valid_ids and bid not in placed:
                dd = self._deck(_DEFAULT_DECK)
                cat = str(fresh.get("group") or "")
                if cat and cat not in dd["categories"]:
                    dd["categories"].append(cat)
                dd["items"].append({"button": bid, "category": cat, "style": {}, "hidden": False})
                placed.add(bid); seeded_placed = True

        # Selbstheilung: tote „Ordner öffnen"-Buttons (Ziel-Deck gelöscht) aus Pool + Decks räumen.
        pruned = self._prune_dangling_openers()
        # Plugin-Seiten leben nicht in der Datei: nach jedem (Neu-)Laden aus ihren Instanzen herstellen.
        self._restore_plugin_pages()

        if seeded or migrated or seeded_placed or pruned or not self._file.exists():
            self._save()

    def _migrate_to_decks(self, order, placement, raw_decks, legacy_layout,
                          legacy_cats, valid_ids) -> list[dict]:
        """v1→v2-Migration (oder Frischinstallation): aus den alten Platzierungs-Feldern
        (button.deck/group/style) + globalem Layout/Kategorien echte Deck-Templates bauen.
        Jedes Deck bekommt eine KOPIE des alten Layouts + der Kategorien → Tag 1 sieht optisch
        identisch aus; nur ist das Layout jetzt pro Deck frei änderbar."""
        base_layout = (self._sanitize_layout(legacy_layout, _LAYOUT_DEFAULT)
                       if legacy_layout else dict(_LAYOUT_DEFAULT))
        legacy_hidden = {str(x) for x in (legacy_layout or {}).get("hidden", [])}
        if legacy_cats is not None:
            cats = list(legacy_cats)
        else:   # keine globale Liste → aus den vorhandenen Gruppen in Auftritts-Reihenfolge
            cats = []
            for bid in order:
                g = (placement.get(bid, {}).get("group") or "").strip()
                if g and g not in cats:
                    cats.append(g)
        # Alte (v1-)Deck-Metas (id/label/icon) übernehmen; Default-Deck garantieren.
        metas: list[dict] = []
        for d in (raw_decks or []):
            if isinstance(d, dict):
                did = _slug(d.get("id") or d.get("label") or "")
                if did and not any(m["id"] == did for m in metas):
                    metas.append({"id": did, "label": str(d.get("label") or did),
                                  "icon": str(d.get("icon") or "🎛")})
        if not any(m["id"] == _DEFAULT_DECK for m in metas):
            metas.insert(0, dict(_DEFAULT_DECK_META))
        decks = [{**m, "layout": dict(base_layout), "categories": list(cats), "items": []}
                 for m in metas]
        deck_by_id = {d["id"]: d for d in decks}
        for bid in order:
            pl = placement.get(bid, {})
            deck = deck_by_id.get(pl.get("deck") or _DEFAULT_DECK) or deck_by_id[_DEFAULT_DECK]
            deck["items"].append({
                "button": bid,
                "category": str(pl.get("group") or ""),
                "style": {k: v for k, v in (pl.get("style") or {}).items() if k in _STYLE_KEYS},
                "hidden": bid in legacy_hidden,
            })
        return self._sanitize_decks(decks, valid_ids)

    def _persisted_state(self) -> dict:
        """Was in die Datei gehoert: alles ausser den Tasten und Deck-Items abgeleiteter Erzeuger
        und ausser Abwahlen erzeugter Tasten. Abschnitte (``deck.categories``) bleiben gespeichert,
        damit die Reihenfolge des Decks nach dem Neustart dieselbe ist. Erzeuger, die seit dem
        Laden noch nicht abgeleitet haben (z. B. ohne vorbereiteten Katalog), behalten ihren
        gespeicherten Stand, bis eine Ableitung gelingt."""
        strip = tuple(p for p in self._derived_prefixes if p)
        gen = tuple(p for p in self._generated_prefixes if p)

        def kept(bid) -> bool:
            return not (strip and str(bid or "").startswith(strip))

        decks = []
        for d in self._decks:
            if d.get("plugin"):
                continue    # Plugin-Seite: Wahrheit ist die Instanz-Config (``page``), nicht diese Datei
            if strip and any(not kept(it.get("button")) for it in d.get("items") or []):
                d = dict(d)
                d["items"] = [it for it in d["items"] if kept(it.get("button"))]
            decks.append(d)
        return {"buttons": [_strip_plugin_targets(json.loads(json.dumps(b))) for b in self._buttons if kept(b.get("id"))],
                "tick_seconds": round(self._tick, 2),
                "decks": decks, "pool_categories": self._pool_categories,
                "removed": sorted(r for r in self._removed if not (gen and str(r).startswith(gen))),
                "look": self._look, "scene_flow": self._scene_flow,
                "plugin_pages": dict(sorted(self._plugin_page_ids.items()))}

    BUTTONS_UNREADABLE_MSG = ("Die Button-Datei konnte beim Start nicht gelesen werden. Nichts wird gespeichert — "
                              "bitte nach dem Neustart erneut speichern (oder eine Sicherung zurückspielen).")

    def _refuse_while_buttons_unreadable(self) -> None:
        """Codex R10 F15: Pool-Aenderungen VOR der Aenderung ablehnen, solange die Button-Datei beim
        Laden unlesbar war (``_save`` schreibt dann nicht) — sonst meldet der Editor „gespeichert",
        und nach dem Neustart ist die Taste weg. ``ValueError``: beide Hosts melden es dem Editor."""
        if getattr(self, "_buttons_unreadable", False):
            raise ValueError(self.BUTTONS_UNREADABLE_MSG)

    def _keep_unreadable_copy(self) -> None:
        """Unlesbare Button-Datei zusaetzlich sichern (eigener Name, faellt nie aus der Snapshot-Rotation)."""
        try:
            bdir = self._runtime / "streamdeck_backups"
            bdir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(self._file, bdir / ("unreadable_" + time.strftime("%Y%m%d_%H%M%S") + ".json"))
        except Exception as e:  # noqa: BLE001
            log.error("Sicherung der unlesbaren streamdeck_buttons.json fehlgeschlagen: %s", e)

    def _save(self) -> None:
        if getattr(self, "_buttons_unreadable", False):
            # F15 (Codex R9): nie den leeren Ersatzstand ueber die unlesbare Datei schreiben.
            if not getattr(self, "_unreadable_save_logged", False):
                self._unreadable_save_logged = True
                log.error("streamdeck_buttons.json war beim Laden unlesbar — Aenderungen werden bis zum "
                          "naechsten Start bzw. bis zum Zurueckspielen einer Sicherung nicht gespeichert")
            return
        if self._save_deferred:
            self._save_pending = True    # Bereitschaftsschritt: einmal am Ende schreiben
            return
        self._sync_plugin_pages()
        try:
            self._runtime.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(self._persisted_state(), ensure_ascii=False, indent=2)
            self._file.write_text(payload, encoding="utf-8")
            self._snapshot()            # Snapshot = Export (mit Plugin-Teil), nicht nur die Button-Datei
        except Exception as e:  # noqa: BLE001
            log.error("streamdeck_buttons.json schreiben fehlgeschlagen: %s", e)

    # ── Backup / Umzug: portable Export-/Import-Datei (Config + Icons) + rollierende Auto-Snapshots ──
    def _snapshot(self, payload: "Optional[str]" = None, force: bool = False) -> None:
        """Rollierender Auto-Snapshot (gedrosselt ~5 min, letzte 12) — Sicherheitsnetz gegen Fehl-Edits/Verlust.
        Ohne ``payload`` der vollstaendige Export samt Plugin-Teil (Seiten, Schalter, Instanzen), erst
        gebaut, wenn ein Snapshot faellig ist."""
        try:
            if not force and not self._snap_ready:
                self._snap_pending = True
                return
            if not force and self._snap_hold:
                self._snap_held = True
                return
            now = time.monotonic()
            if not force and now - self._snap_t < 300.0:
                return
            if payload is None:
                state = self.export_state()
                missing = (state.get("plugins") or {}).get("incomplete") or []
                if missing and not force:
                    # F24 (Codex R18): eine gerade unlesbare Instanz-Config gehoert nicht als
                    # Vorgabewert in die Rotation; der naechste Speichervorgang versucht es erneut.
                    log.warning("Auto-Snapshot ausgelassen: Config unlesbar (%s)", ", ".join(missing))
                    return
                payload = json.dumps(state, ensure_ascii=False, indent=2)
            self._snap_t = now
            bdir = self._runtime / "streamdeck_backups"
            bdir.mkdir(parents=True, exist_ok=True)
            (bdir / ("snap_" + time.strftime("%Y%m%d_%H%M%S") + ".json")).write_text(payload, encoding="utf-8")
            for old in sorted(bdir.glob("snap_*.json"))[:-12]:
                try: old.unlink()
                except Exception: pass  # noqa: BLE001
        except Exception:  # noqa: BLE001
            pass

    def export_state(self) -> dict:
        """Vollständige, portable Config (= was _save schreibt) plus Plugin-Teil (``plugins``: Seiten,
        Schalter, Ereignisse, angelegte Instanzen — sie stehen in den Instanz-Configs, nicht in der
        Button-Datei). Für Backup/Umzug auf einen anderen Rechner."""
        out = json.loads(json.dumps(self._persisted_state()))
        out["plugins"] = self._plugins_backup()
        return out

    def import_state(self, data: dict) -> dict:
        """Config aus einem Backup ZURÜCKSPIELEN (überschreibt Buttons/Decks/Pool-Kategorien/Tick). Sichert vorher den alten Stand."""
        if not isinstance(data, dict) or not isinstance(data.get("buttons"), list):
            raise ValueError("kein gültiges Backup (Buttons fehlen)")
        try: self._snapshot(json.dumps(self.export_state(), ensure_ascii=False, indent=2), force=True)   # Undo-Punkt
        except Exception: pass  # noqa: BLE001
        self._buttons = json.loads(json.dumps(data["buttons"]))
        self._decks = json.loads(json.dumps(data.get("decks") or []))
        self._pool_categories = [s for s in (str(x).strip() for x in (data.get("pool_categories") or [])) if s]
        self._removed = {str(x) for x in (data.get("removed") or [])}
        self._look = _sanitize_look(data.get("look"))
        self._scene_flow = _sanitize_scene_flow(data.get("scene_flow"))
        self._tick = _clamp_tick(data.get("tick_seconds", self._tick), self._tick)
        # Erzeugte Tasten aus alten Sicherungen gelten nicht: ihr Erzeuger leitet sie neu ab
        # (gleiche Regel wie beim Start, je Erzeuger, auch ohne vorbereiteten Katalog).
        gen = tuple(p for p in self._generated_prefixes if p)
        if gen:
            self._buttons = [b for b in self._buttons if not str(b.get("id") or "").startswith(gen)]
            for d in self._decks:
                if isinstance(d, dict):
                    d["items"] = [it for it in (d.get("items") or [])
                                  if not str((it or {}).get("button") or "").startswith(gen)]
            self._removed = {r for r in self._removed if not r.startswith(gen)}
        self._buttons_unreadable = False      # bewusstes Zurueckspielen darf die Datei ersetzen (F15)
        with self._library_mutation_lock:
            # Plugin-Teil VOR dem Speichern/Neuladen: _load baut die Plugin-Seiten aus den Instanz-
            # Configs und wandelt Ordner-Oeffner um (Modell 8).
            plugins = self._restore_plugins_backup(data)
            self._apply_library_aliases()     # umgezogene Tracks: Tasten auf die aktuelle Kennung
            self._save()
        self._load()          # normalisieren: Default-Deck garantieren, Decks sanitizen, Defaults additiv seeden
        self._reap_plugin_instances()          # angelegte Instanz ohne Oeffner in der Sicherung endet
        # Fehler des Instanzabgleichs (Datensatzdatei nicht geschrieben) gehoeren in den Bericht (F13, R19).
        plugins["failed"].extend(dict(f) for f in getattr(self, "_plugin_instance_failures", None) or [])
        if gen:
            self.prepare_generated(rescan=True)    # Zurueckspielen = bewusster Abgleich
        # F13 (Codex R18): ein Teilerfolg ist kein stiller Erfolg — der Editor zeigt Instanz und Grund.
        return {"ok": True, "partial": bool(plugins.get("failed")), "buttons": len(self._buttons),
                "decks": len(self._decks), "plugins": plugins}

    def export_zip(self, icons_dir=None) -> bytes:
        """Portable Backup-Datei (ZIP): Config + Custom-Icons. ``icons_dir`` = Host-Icon-Ordner (optional)."""
        import io, zipfile
        cfg = self.export_state()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("streamdeck_buttons.json", json.dumps(cfg, ensure_ascii=False, indent=1))
            z.writestr("manifest.json", json.dumps({"kind": "rigzdeck-backup", "version": 1,
                       "created": time.strftime("%Y-%m-%d %H:%M:%S"),
                       "buttons": len(cfg.get("buttons") or []), "decks": len(cfg.get("decks") or []),
                       "plugins": len((cfg.get("plugins") or {}).get("configs") or {})}))
            if icons_dir and Path(icons_dir).is_dir():
                for f in Path(icons_dir).iterdir():
                    if f.is_file():
                        z.write(f, "icons/" + f.name)
        return buf.getvalue()

    def import_zip(self, raw: bytes, icons_dir=None) -> dict:
        """Backup-ZIP zurückspielen: Config + Icons. Gibt {buttons, decks, icons} zurück."""
        import io, zipfile
        z = zipfile.ZipFile(io.BytesIO(raw))
        cfg = json.loads(z.read("streamdeck_buttons.json").decode("utf-8-sig"))
        n_ic = 0
        if icons_dir:
            d = Path(icons_dir); d.mkdir(parents=True, exist_ok=True)
            for nm in z.namelist():
                if nm.startswith("icons/") and not nm.endswith("/"):
                    safe = Path(nm).name
                    if safe:
                        (d / safe).write_bytes(z.read(nm)); n_ic += 1
        res = self.import_state(cfg)
        res["icons"] = n_ic
        res["executable"] = (_count_executable(cfg.get("buttons") or [])     # für den Import-Sicherheits-Hinweis
                             + _count_executable_events(cfg.get("plugins")))
        return res

    def list_backups(self) -> list:
        """Vorhandene Auto-Snapshots (neueste zuerst)."""
        bdir = self._runtime / "streamdeck_backups"
        if not bdir.is_dir():
            return []
        out = []
        for f in sorted(bdir.glob("snap_*.json"), reverse=True):
            try:
                st = f.stat()
                out.append({"name": f.name, "bytes": st.st_size, "mtime": round(st.st_mtime)})
            except Exception:  # noqa: BLE001
                pass
        return out

    def restore_backup(self, name: str) -> dict:
        """Einen Auto-Snapshot zurückspielen (kein Pfad-Ausbruch — nur snap_*.json im Backup-Ordner)."""
        f = self._runtime / "streamdeck_backups" / Path(str(name)).name
        if not f.is_file() or not f.name.startswith("snap_"):
            raise ValueError("Snapshot nicht gefunden")
        return self.import_state(json.loads(f.read_text(encoding="utf-8-sig")))

    # ── Deck-Templates (eigenständige Ansichten, Shared-Pool-Modell) ─────
    def _sanitize_layout(self, patch: dict, base: dict) -> dict:
        """Layout-Patch auf eine Basis anwenden + klemmen. ``base`` = aktuelles Deck-Layout
        (oder ``_LAYOUT_DEFAULT``). Es bleiben nur bekannte Layout-Felder übrig."""
        out = dict(base or _LAYOUT_DEFAULT)
        patch = patch or {}
        for k, (lo, hi) in _LAYOUT_BOUNDS.items():
            if k in patch:
                out[k] = _clamp_num(patch[k], lo, hi, _LAYOUT_DEFAULT[k])
        for k in _LAYOUT_BOOLS:
            if k in patch:
                out[k] = bool(patch[k])
        if patch.get("label_pos") in ("top", "bottom"):
            out["label_pos"] = patch["label_pos"]
        return {k: out.get(k, _LAYOUT_DEFAULT[k]) for k in _LAYOUT_DEFAULT}

    def _sanitize_item(self, it, valid_ids: set, seen: set) -> Optional[dict]:
        it = it or {}
        bid = str(it.get("button") or "")
        if not bid or bid not in valid_ids or bid in seen:
            return None   # nur echte Pool-Buttons (Stray __lbl_/__clk_-Altlasten fallen hier weg)
        seen.add(bid)
        raw_style = it.get("style")
        raw_style = raw_style if isinstance(raw_style, dict) else {}
        style = {k: raw_style[k] for k in _STYLE_KEYS if k in raw_style}
        out = {"button": bid, "category": str(it.get("category") or ""),
               "style": style, "hidden": bool(it.get("hidden"))}
        w = _clamp_span((it or {}).get("w"), _SPAN_W_MAX)   # Panel-Span (nur >1 speichern)
        h = _clamp_span((it or {}).get("h"), _SPAN_H_MAX)
        if w > 1:
            out["w"] = w
        if h > 1:
            out["h"] = h
        x = _clamp_pos((it or {}).get("x"))                 # freie Position (nur wenn x UND y gesetzt)
        y = _clamp_pos((it or {}).get("y"))
        if x is not None and y is not None:
            out["x"] = x
            out["y"] = y
        return out

    def _sanitize_deck(self, d, valid_ids: set) -> Optional[dict]:
        if not isinstance(d, dict):
            return None
        did = _slug(d.get("id") or d.get("label") or "")
        if not did:
            return None
        cats, cseen = [], set()
        for c in (d.get("categories") or []):
            s = str(c).strip()
            if s and s not in cseen:
                cseen.add(s); cats.append(s)
        items, iseen = [], set()
        for it in (d.get("items") or []):
            si = self._sanitize_item(it, valid_ids, iseen)
            if si:
                items.append(si)
        out = {"id": did, "label": str(d.get("label") or did).strip() or did,
               "icon": str(d.get("icon") or "🎛"), "folder": bool(d.get("folder")),
               "layout": self._sanitize_layout(d.get("layout") or {}, _LAYOUT_DEFAULT),
               "categories": cats, "items": items}
        if d.get("plugin"):
            out["plugin"] = str(d["plugin"])
        # Interaktives Auto-Deck (z.B. „audio_mixer") + dessen Ausblend-Liste (procnames) erhalten —
        # sonst strippt der Sanitizer beim Laden den Deck-Typ und es wird ein normales (leeres) Deck.
        if d.get("auto"):
            out["auto"] = str(d.get("auto"))
            mh = [str(x).lower() for x in (d.get("mixer_hidden") or []) if str(x).strip()]
            if mh:
                out["mixer_hidden"] = sorted(set(mh))
            for k in ("mixer_w", "mixer_h"):       # Fader-Spannweite im Mixer-Deck (1..4 Felder)
                v = d.get(k)
                if isinstance(v, int) and 1 <= v <= 4:
                    out[k] = v
            if d.get("mixer_icon_only"):           # nur App-Symbol statt Titel
                out["mixer_icon_only"] = True
        # Deck-Theme-Override (Farben) erhalten — die Huelle setzt es, das Panel faerbt sich auf diesem Deck
        # damit komplett um (Deck-Identitaet, z.B. rot=Dual / blau=Solo). Nur bekannte CSS-Vars + Hex (import-sicher).
        tv = d.get("theme")
        if isinstance(tv, dict):
            th = {}
            if isinstance(tv.get("vars"), dict):
                v = {k: tv["vars"][k] for k in _THEME_VAR_KEYS if _is_hex_color(tv["vars"].get(k))}
                if v:
                    th["vars"] = v
                    th["name"] = str(tv.get("name") or "")[:40]
            lk = _look_overrides(tv.get("look"))   # per-Deck-Look-Override (nur ueberschriebene Keys, Rest folgt global)
            if lk:
                th["look"] = lk
            if th:
                out["theme"] = th
        return out

    def _sanitize_decks(self, decks, valid_ids: set) -> list[dict]:
        out, seen = [], set()
        for d in (decks or []):
            sd = self._sanitize_deck(d, valid_ids)
            if sd and sd["id"] not in seen:
                seen.add(sd["id"]); out.append(sd)
        return out

    def _fresh_deck(self, did: str, label: str, icon: str, folder: bool = False) -> dict:
        return {"id": did, "label": label, "icon": icon, "folder": bool(folder),
                "layout": dict(_LAYOUT_DEFAULT), "categories": [], "items": []}

    def _ensure_default_deck(self, decks) -> list[dict]:
        decks = list(decks or [])
        if not any(d.get("id") == _DEFAULT_DECK for d in decks):
            decks = [self._fresh_deck(_DEFAULT_DECK, _DEFAULT_DECK_META["label"],
                                      _DEFAULT_DECK_META["icon"])] + decks
        return decks

    def _deck_ids(self) -> set:
        return {d["id"] for d in self._decks}

    def _deck(self, deck_id: str) -> Optional[dict]:
        return next((d for d in self._decks if d["id"] == str(deck_id or "")), None)

    def _valid_ids(self) -> set:
        return {b["id"] for b in self._buttons if b.get("id")}

    def decks(self) -> list[dict]:
        return [json.loads(json.dumps(d)) for d in self._decks]

    def set_decks(self, decks: list) -> dict:
        """Deck-Existenz/Reihenfolge/Label/Icon setzen (Deck-Manager). Layout/Kategorien/Items
        BLEIBEN je Deck erhalten (per id gemerged); unbekannte ids = neue, leere Decks."""
        existing = {d["id"]: d for d in self._decks}
        out, seen = [], set()
        for d in (decks or []):
            if not isinstance(d, dict):
                continue
            did = _slug(d.get("id") or d.get("label") or "")
            if not did or did in seen:
                continue
            seen.add(did)
            label = str(d.get("label") or did).strip() or did
            icon = str(d.get("icon") or "🎛")
            if did in existing:
                cur = dict(existing[did]); cur["label"] = label; cur["icon"] = icon
                out.append(cur)
            else:
                out.append(self._fresh_deck(did, label, icon, bool(d.get("folder"))))
        # Plugin-Seiten stehen nicht in der Ordner-Liste des Editors: sie bleiben, auch wenn die
        # gesendete Liste sie nicht nennt (ihr Button gehoert der Instanz, nicht dem Deck-Manager).
        out += [d for d in self._decks if d.get("plugin") and d["id"] not in seen]
        self._decks = self._ensure_default_deck(out)
        self._save(); self._publish_cfg()
        return {"ok": True, "decks": self.decks()}

    def _folder_opener_def(self, deck: dict) -> dict:
        """Standard-Definition des „Ordner öffnen"-Buttons (open_deck, 📁-Look) für ein Ordner-Deck.
        EINE Wahrheit — genutzt vom „➕ Ordner"-Anlegen, vom „📁 Ordner"-Generator und (als Basis)
        beim Umwandeln. Die id ``folder_<slug>`` macht ihn in der „📁 Ordner"-Kategorie ankreuzbar."""
        lbl = deck.get("label") or deck["id"]
        return {"id": "folder_" + _slug(deck["id"]), "label": lbl,
                "action": {"type": "open_deck", "deck": str(deck["id"]), "mode": "replace"},
                "monitor": {"type": "none"}, "states": [],
                "default": {"icon": deck.get("icon") or "📁", "title": lbl}}

    def _make_folder_opener(self, deck_id: str) -> str:
        """Öffnen-Button für ein Ordner-Deck anlegen (idempotent). So ist ein frisch erstellter Ordner
        sofort „aktiv" (angehakt) in der „📁 Ordner"-Kategorie und sein Button bleibt nach dem Neuladen
        erhalten — sonst würde er ohne Opener als unaktiv gelten und beim nächsten Sync verschwinden.
        Rückgabe = Button-id ("" bei unbekanntem Deck). Speichert NICHT (Aufrufer bündelt)."""
        d = self._deck(deck_id)
        if not d:
            return ""
        fn = self._folder_opener_def(d)
        self._pool_upsert(fn, "📁 Ordner")
        return fn["id"]

    def add_deck(self, label: str, icon: str = "🎛", copy_from: str = "", folder=None,
                 make_opener: bool = False) -> dict:
        """Neues Deck. ``copy_from`` = id eines bestehenden Decks → dessen Layout+Kategorien+
        Items klonen (= „Deck duplizieren"). Sonst leeres Deck mit Default-Layout. ``folder``:
        True = als Ordner anlegen (nicht in der Panel-Tableiste, nur per open_deck erreichbar);
        None = von der Quelle erben (Duplizieren) bzw. kein Ordner. ``make_opener`` (nur für Ordner):
        legt direkt den Öffnen-Button an → der Ordner ist sofort „aktiv"/angehakt und bleibt erhalten."""
        label = str(label or "").strip() or "Deck"
        ids = self._deck_ids()
        base = _slug(label); did = base; n = 2
        while did in ids:
            did = f"{base}_{n}"; n += 1
        icon = str(icon or "🎛")
        src = self._deck(copy_from) if copy_from else None
        is_folder = bool(src.get("folder")) if (folder is None and src is not None) else bool(folder)
        if src is not None:
            deck = {"id": did, "label": label, "icon": icon, "folder": is_folder,
                    "layout": dict(src["layout"]), "categories": list(src["categories"]),
                    "items": json.loads(json.dumps(src["items"]))}
        else:
            deck = self._fresh_deck(did, label, icon, is_folder)
        self._decks.append(deck)
        opener = self._make_folder_opener(did) if (is_folder and make_opener) else ""
        self._save(); self._publish_cfg()
        out = {"ok": True, "id": did, "decks": self.decks()}
        if opener:
            out["opener"] = opener
        return out

    # ── Interaktives Audio-Mixer-Deck (Deck-Typ auto='audio_mixer', live-getrieben) ──
    def audio_mixer_status(self) -> dict:
        """{enabled, hidden:[procname,…], w, h} des interaktiven Audio-Mixer-Decks (w/h = Fader-Spannweite)."""
        d = self._deck("audio_mixer")
        return {"enabled": bool(d and d.get("auto") == "audio_mixer"),
                "hidden": list((d or {}).get("mixer_hidden") or []),
                "w": int((d or {}).get("mixer_w") or 1), "h": int((d or {}).get("mixer_h") or 2),
                "icon_only": bool((d or {}).get("mixer_icon_only"))}

    def set_audio_mixer(self, enabled: bool) -> dict:
        """Interaktives Audio-Mixer-Deck an/aus. AN: legt ein Deck „🔊 Audio Mixer" mit auto='audio_mixer'
        an — das Panel rendert darin LIVE den Master + alle tönenden Programme (nichts manuell platziert),
        Programme kommen/gehen automatisch. AUS: entfernt das Deck. Idempotent (feste id 'audio_mixer')."""
        did = "audio_mixer"
        d = self._deck(did)
        if enabled:
            if not d:
                deck = self._fresh_deck(did, "Audio Mixer", "🔊", False)
                deck["auto"] = "audio_mixer"
                deck["layout"] = {**deck["layout"], "button_size": 120}   # etwas größer für Fader (frei justierbar)
                self._decks.append(deck)
            elif d.get("auto") != "audio_mixer":
                d["auto"] = "audio_mixer"
        elif d:
            self._decks = [x for x in self._decks if x["id"] != did]
        self._save(); self._publish_cfg()
        return {"ok": True, **self.audio_mixer_status()}

    def set_audio_mixer_hidden(self, proc: str, hidden: bool = True) -> dict:
        """Ein Programm im interaktiven Mixer dauerhaft aus-/einblenden (Ausblend-Liste am Deck).
        Abgewählte Programme tauchen im Live-Mixer nicht mehr auf, bis wieder eingeblendet."""
        d = self._deck("audio_mixer")
        if not d:
            return {"ok": False, "reason": "kein Audio-Mixer-Deck"}
        p = str(proc or "").lower()
        if not p:
            return {"ok": False, "reason": "kein Programm"}
        cur = set(str(x).lower() for x in (d.get("mixer_hidden") or []))
        cur.add(p) if hidden else cur.discard(p)
        if cur:
            d["mixer_hidden"] = sorted(cur)
        else:
            d.pop("mixer_hidden", None)
        self._save(); self._publish_cfg()
        return {"ok": True, **self.audio_mixer_status()}

    def set_audio_mixer_size(self, w=None, h=None, icon_only=None) -> dict:
        """Darstellung des interaktiven Mixer-Decks: ``w``/``h`` = Fader-Spannweite (Felder 1..4),
        ``icon_only`` = nur App-Symbol statt Titel anzeigen. So macht man die Fader z.B. 1×3 (schmal+hoch)."""
        d = self._deck("audio_mixer")
        if not d:
            return {"ok": False, "reason": "kein Audio-Mixer-Deck"}
        if w is not None:
            d["mixer_w"] = max(1, min(4, int(w)))
        if h is not None:
            d["mixer_h"] = max(1, min(4, int(h)))
        if icon_only is not None:
            if icon_only:
                d["mixer_icon_only"] = True
            else:
                d.pop("mixer_icon_only", None)
        self._save(); self._publish_cfg()
        return {"ok": True, **self.audio_mixer_status()}

    def _prune_dangling_openers(self) -> int:
        """Entfernt „Ordner öffnen"-Buttons (open_deck), deren Ziel-Deck nicht (mehr) existiert.
        Ohne das bleibt nach dem Löschen eines Ordner-Decks ein toter Öffnen-Button im Pool UND
        auf den Decks zurück — er zeigt ins Leere und lässt sich im „📁 Ordner"-Tab nicht mehr
        abwählen (kein Backing-Deck). Läuft als Selbstheilung beim Laden + als Kaskade beim
        Deck-Löschen. Rückgabe = Anzahl entfernter Buttons. Speichert NICHT (Aufrufer bündelt)."""
        # Plugin-Seiten zaehlen als Ziel, auch bevor ihre Instanz sich angemeldet hat (beim Laden):
        # ihre Oeffner wandelt ``_ensure_plugin_page`` danach in Plugin-Buttons (F11, Codex R5).
        ids = set(self._deck_ids()) | set(self._plugin_page_ids)
        dead = [b.get("id") for b in self._buttons
                if isinstance(b.get("action"), dict)
                and b["action"].get("type") == "open_deck"
                and str(b["action"].get("deck") or "") not in ids]
        for bid in dead:
            self._pool_remove(bid)
        # Langer Druck mit totem Ordner-Ziel: NUR den langen Zweig entfernen — die kurze
        # Aktion der Taste bleibt gueltig und die Taste bleibt erhalten.
        for b in self._buttons:
            la = b.get("long_action")
            if isinstance(la, dict) and la.get("type") == "open_deck" and str(la.get("deck") or "") not in ids:
                b.pop("long_action", None)
                self._last_eval.pop(b.get("id"), None)
        return len(dead)

    def delete_deck(self, deck_id: str) -> dict:
        """Deck löschen. Die Pool-Buttons bleiben (sie können auf anderen Decks liegen bzw.
        im Pool verfügbar bleiben). Ausnahme: „Ordner öffnen"-Buttons, die auf dieses Deck
        zeigten, werden mitentfernt (sonst tote Buttons). Das Default-Deck ist unlöschbar."""
        deck_id = str(deck_id or "")
        if deck_id == _DEFAULT_DECK:
            return {"ok": False, "reason": "cannot_delete_default"}
        if not self._deck(deck_id):
            return {"ok": False, "reason": "unknown_deck"}
        if (self._deck(deck_id) or {}).get("plugin"):
            return {"ok": False, "reason": "plugin_page"}   # gehoert der Plugin-Instanz, nicht dem Deck-Manager
        self._decks = [d for d in self._decks if d["id"] != deck_id]
        removed_openers = self._prune_dangling_openers()   # Kaskade: tote Öffnen-Buttons mitlöschen
        self._save(); self._publish_cfg()
        return {"ok": True, "decks": self.decks(), "removed_openers": removed_openers}

    def set_deck_folder(self, deck_id: str, folder: bool) -> dict:
        """Deck ↔ Ordner umschalten. Ordner-Decks tauchen NICHT in der Panel-Tableiste auf
        (nur per open_deck-Button erreichbar) — sonst identisch zu einem Deck. Das Default-Deck
        kann kein Ordner sein (es ist die Startseite)."""
        deck_id = str(deck_id or "")
        if deck_id == _DEFAULT_DECK:
            return {"ok": False, "reason": "default_not_folder"}
        deck = self._deck(deck_id)
        if not deck:
            return {"ok": False, "reason": "unknown_deck"}
        deck["folder"] = bool(folder)
        self._save(); self._publish_cfg()
        return {"ok": True, "id": deck_id, "folder": deck["folder"]}

    def set_deck_theme(self, deck_id: str, theme) -> dict:
        """Deck-Theme-Override setzen/entfernen. ``theme`` = {name, vars:{--bg…:#hex}} oder None/leer.
        Das Panel faerbt sich auf diesem Deck komplett um (Deck-Identitaet, z.B. rot=Dual / blau=Solo);
        andere Decks folgen weiter dem globalen Theme. Nur bekannte CSS-Vars + Hex (import-sicher)."""
        deck = self._deck(deck_id)
        if not deck:
            return {"ok": False, "reason": "unknown_deck"}
        before = self._page_snapshot(deck)
        th = _sanitize_deck_theme(theme)
        if th:
            deck["theme"] = th
        else:
            deck.pop("theme", None)        # None/leer = Override ganz entfernen → folgt global
        if not self._commit_plugin_page(deck, before):
            return {"ok": False, "reason": "page_not_written"}
        self._save(); self._publish_cfg()
        return {"ok": True, "id": deck_id, "theme": deck.get("theme")}

    def look(self) -> dict:
        """Globaler Deck-Look (Kachel-Stil-Default / Druck-Bestaetigung / Ordner-Rahmen)."""
        return dict(self._look)

    def set_look(self, patch) -> dict:
        """Globalen Deck-Look setzen (Teil-Patch). Generische deckcore-Einstellung → Cockpit + RigzDeck."""
        self._look = _sanitize_look({**self._look, **(patch or {})})
        self._save(); self._publish_cfg()
        return {"ok": True, "look": dict(self._look)}

    def scene_flow(self) -> dict:
        """„Logischer" Szenen-Ablauf (für scene_suggest): von-Szene → wahrscheinlich-nächste + Rücksprung-Szenen."""
        return {"map": {k: list(v) for k, v in (self._scene_flow.get("map") or {}).items()},
                "return": list(self._scene_flow.get("return") or [])}

    def set_scene_flow(self, flow) -> dict:
        """Szenen-Ablauf-Graph KOMPLETT setzen (der Editor verwaltet das Ganze). Wirkt sofort (scene_suggest)."""
        self._scene_flow = _sanitize_scene_flow(flow)
        self._save(); self._schedule_recompute()
        return {"ok": True, "scene_flow": self.scene_flow()}

    # ── Pro Deck: Layout / Kategorien / Items (Platzierung) ──────────────
    def set_deck_layout(self, deck_id: str, patch: dict) -> dict:
        deck = self._deck(deck_id)
        if not deck:
            return {"ok": False, "reason": "unknown_deck"}
        before = self._page_snapshot(deck)
        deck["layout"] = self._sanitize_layout(patch or {}, deck["layout"])
        if not self._commit_plugin_page(deck, before):
            return {"ok": False, "reason": "page_not_written"}
        self._save(); self._publish_cfg()
        return {"ok": True, "layout": dict(deck["layout"])}

    def set_deck_categories(self, deck_id: str, names: list) -> dict:
        deck = self._deck(deck_id)
        if not deck:
            return {"ok": False, "reason": "unknown_deck"}
        out, seen = [], set()
        for nm in (names or []):
            s = str(nm).strip()
            if s and s not in seen:
                seen.add(s); out.append(s)
        before = self._page_snapshot(deck)
        deck["categories"] = out
        if not self._commit_plugin_page(deck, before):
            return {"ok": False, "reason": "page_not_written"}
        self._save(); self._publish_cfg()
        return {"ok": True, "categories": list(out)}

    def rename_deck_category(self, deck_id: str, old: str, new: str) -> dict:
        deck = self._deck(deck_id)
        if not deck:
            return {"ok": False, "reason": "unknown_deck"}
        old, new = str(old).strip(), str(new).strip()
        if not new or new == old:
            return {"ok": False, "reason": "invalid"}
        if new in deck["categories"]:
            return {"ok": False, "reason": "exists"}
        deck["categories"] = [new if c == old else c for c in deck["categories"]]
        for it in deck["items"]:
            if it.get("category") == old:
                it["category"] = new
        self._save(); self._publish_cfg()
        return {"ok": True, "categories": list(deck["categories"])}

    def delete_deck_category(self, deck_id: str, name: str) -> dict:
        deck = self._deck(deck_id)
        if not deck:
            return {"ok": False, "reason": "unknown_deck"}
        name = str(name).strip()
        deck["categories"] = [c for c in deck["categories"] if c != name]
        moved = 0
        for it in deck["items"]:
            if it.get("category") == name:
                it["category"] = ""; moved += 1
        self._save(); self._publish_cfg()
        return {"ok": True, "categories": list(deck["categories"]), "uncategorized": moved}

    # ── Pool-Kategorien (rein organisatorisch: klappbare Gruppen des Button-Pools im Editor) ─────
    # Spiegelt das Deck-categories-Muster, aber für den GLOBALEN Pool (nicht pro Deck). Wirkt nur im
    # Editor — das Panel/Plugin liest sie nicht (kein _publish_cfg nötig; der Editor lädt die Registry neu).
    def set_pool_categories(self, names: list) -> dict:
        out, seen = [], set()
        for nm in (names or []):
            s = str(nm).strip()
            if s and s not in seen:
                seen.add(s); out.append(s)
        self._pool_categories = out
        self._save()
        return {"ok": True, "pool_categories": list(out)}

    def add_pool_category(self, name: str) -> dict:
        s = str(name or "").strip()
        if not s:
            return {"ok": False, "reason": "invalid"}
        if s not in self._pool_categories:
            self._pool_categories.append(s); self._save()
        return {"ok": True, "pool_categories": list(self._pool_categories)}

    def rename_pool_category(self, old: str, new: str) -> dict:
        old, new = str(old).strip(), str(new).strip()
        if not new or new == old:
            return {"ok": False, "reason": "invalid"}
        if new in self._pool_categories:
            return {"ok": False, "reason": "exists"}
        self._pool_categories = [new if c == old else c for c in self._pool_categories]
        for b in self._buttons:
            if b.get("pool_cat") == old:
                b["pool_cat"] = new
        self._save()
        return {"ok": True, "pool_categories": list(self._pool_categories)}

    def delete_pool_category(self, name: str) -> dict:
        name = str(name).strip()
        self._pool_categories = [c for c in self._pool_categories if c != name]
        moved = 0
        for b in self._buttons:
            if b.get("pool_cat") == name:
                b.pop("pool_cat", None); moved += 1
        self._save()
        return {"ok": True, "pool_categories": list(self._pool_categories), "uncategorized": moved}

    def set_button_pool_category(self, bid: str, category: str) -> dict:
        bid = str(bid or "")
        cat = str(category or "").strip()
        b = next((x for x in self._buttons if x.get("id") == bid), None)
        if b is None:
            return {"ok": False, "reason": "unknown_button"}
        if cat:
            b["pool_cat"] = cat
            if cat not in self._pool_categories:
                self._pool_categories.append(cat)
        else:
            b.pop("pool_cat", None)
        self._save()
        return {"ok": True, "pool_cat": cat}

    def assign_item_category(self, deck_id: str, button_id: str, category: str) -> dict:
        deck = self._deck(deck_id)
        if not deck:
            return {"ok": False, "reason": "unknown_deck"}
        category = str(category or "").strip()
        if category and category not in deck["categories"]:
            return {"ok": False, "reason": "unknown_category"}
        it = next((x for x in deck["items"] if x["button"] == button_id), None)
        if it is None:
            return {"ok": False, "reason": "not_in_deck"}
        it["category"] = category
        self._save(); self._publish_cfg()
        return {"ok": True, "id": button_id, "category": category}

    def reorder_deck(self, deck_id: str, button_ids: list) -> dict:
        """Item-Reihenfolge eines Decks setzen (Drag&Drop im Raster). Unbekannte ids ignoriert,
        fehlende Items hinten angehängt — kein Item geht verloren."""
        deck = self._deck(deck_id)
        if not deck:
            return {"ok": False, "reason": "unknown_deck"}
        order = [str(x) for x in (button_ids or [])]
        pos = {bid: i for i, bid in enumerate(order)}
        deck["items"].sort(key=lambda it: pos.get(it["button"], 10_000))
        self._save(); self._publish_cfg()
        return {"ok": True, "order": [it["button"] for it in deck["items"]]}

    def set_item_style(self, deck_id: str, button_id: str, style: dict) -> dict:
        deck = self._deck(deck_id)
        if not deck:
            return {"ok": False, "reason": "unknown_deck"}
        it = next((x for x in deck["items"] if x["button"] == button_id), None)
        if it is None:
            return {"ok": False, "reason": "not_in_deck"}
        raw = style or {}
        it["style"] = {k: raw[k] for k in _STYLE_KEYS if k in raw}
        self._save(); self._publish_cfg()
        return {"ok": True, "style": dict(it["style"])}

    def set_item_hidden(self, deck_id: str, button_id: str, hidden: bool) -> dict:
        deck = self._deck(deck_id)
        if not deck:
            return {"ok": False, "reason": "unknown_deck"}
        it = next((x for x in deck["items"] if x["button"] == button_id), None)
        if it is None:
            return {"ok": False, "reason": "not_in_deck"}
        it["hidden"] = bool(hidden)
        self._save(); self._publish_cfg()
        return {"ok": True, "hidden": it["hidden"]}

    def set_item_size(self, deck_id: str, button_id: str, w=None, h=None) -> dict:
        """Panel-Span eines Items setzen (w=Spalten, h=Reihen). ⚠ NUR Web-Panel — das physische Stream
        Deck bleibt 1×1. Default 1 → Schlüssel wird entfernt (saubere Speicherung)."""
        deck = self._deck(deck_id)
        if not deck:
            return {"ok": False, "reason": "unknown_deck"}
        it = next((x for x in deck["items"] if x["button"] == button_id), None)
        if it is None:
            return {"ok": False, "reason": "not_in_deck"}
        for key, val, hi in (("w", w, _SPAN_W_MAX), ("h", h, _SPAN_H_MAX)):
            if val is None:
                continue
            n = _clamp_span(val, hi)
            if n > 1:
                it[key] = n
            else:
                it.pop(key, None)
        self._save(); self._publish_cfg()
        return {"ok": True, "w": it.get("w", 1), "h": it.get("h", 1)}

    def set_item_pos(self, deck_id: str, button_id: str, x=None, y=None) -> dict:
        """Freie Rasterposition eines Items setzen (x/y). None/ungültig → zurück zu Auto-Flow. NUR Panel."""
        deck = self._deck(deck_id)
        if not deck:
            return {"ok": False, "reason": "unknown_deck"}
        it = next((i for i in deck["items"] if i["button"] == button_id), None)
        if it is None:
            return {"ok": False, "reason": "not_in_deck"}
        px, py = _clamp_pos(x), _clamp_pos(y)
        if px is not None and py is not None:
            it["x"], it["y"] = px, py
        else:
            it.pop("x", None); it.pop("y", None)
        self._save(); self._publish_cfg()
        return {"ok": True, "x": it.get("x"), "y": it.get("y")}

    def set_deck_positions(self, deck_id: str, positions) -> dict:
        """Bulk aus dem gridstack-Editor: [{button,x,y,w,h}, …] → Position+Größe aller gelisteten Items in
        EINEM Speichervorgang (ein Drag/Resize-Save). Items ohne gültige x/y behalten ihren Zustand."""
        deck = self._deck(deck_id)
        if not deck:
            return {"ok": False, "reason": "unknown_deck"}
        by_id = {i["button"]: i for i in deck["items"]}
        n = 0
        for p in (positions or []):
            it = by_id.get(str((p or {}).get("button") or ""))
            if not it:
                continue
            px, py = _clamp_pos((p or {}).get("x")), _clamp_pos((p or {}).get("y"))
            if px is not None and py is not None:
                it["x"], it["y"] = px, py
            for key, hi in (("w", _SPAN_W_MAX), ("h", _SPAN_H_MAX)):
                if key in (p or {}):
                    nv = _clamp_span(p.get(key), hi)
                    if nv > 1:
                        it[key] = nv
                    else:
                        it.pop(key, None)
            n += 1
        self._save(); self._publish_cfg()
        return {"ok": True, "updated": n}

    def add_item(self, deck_id: str, button_id: str, category: str = "",
                 index: Optional[int] = None) -> dict:
        """Pool-Button auf ein Deck legen (Mitgliedschaft). Idempotent — ein bereits
        vorhandenes Item wird nicht dupliziert."""
        deck = self._deck(deck_id)
        if not deck:
            return {"ok": False, "reason": "unknown_deck"}
        button_id = str(button_id or "")
        if button_id not in self._valid_ids():
            return {"ok": False, "reason": "unknown_button"}
        if any(it["button"] == button_id for it in deck["items"]):
            return {"ok": True, "already": True}
        category = str(category or "").strip()
        if category and category not in deck["categories"]:
            category = ""
        item = {"button": button_id, "category": category, "style": {}, "hidden": False}
        if index is None or index < 0 or index >= len(deck["items"]):
            deck["items"].append(item)
        else:
            deck["items"].insert(index, item)
        self._save(); self._publish_cfg()
        return {"ok": True, "id": button_id}

    def remove_item(self, deck_id: str, button_id: str) -> dict:
        deck = self._deck(deck_id)
        if not deck:
            return {"ok": False, "reason": "unknown_deck"}
        before = len(deck["items"])
        deck["items"] = [it for it in deck["items"] if it["button"] != str(button_id or "")]
        self._save(); self._publish_cfg()
        return {"ok": True, "removed": before - len(deck["items"])}

    def item_to_folder(self, deck_id: str, button_id: str) -> dict:
        """„In Ordner umwandeln": macht aus einem platzierten Button selbsterklärend einen Ordner.
        Es entsteht (1) ein neuer Ordner und (2) an der Stelle des Buttons ein Öffnen-Button mit
        GENAU dessen Aussehen+Statusanzeigen (Position/Kategorie/Größe bleiben). Der Original-Button
        wird als ERSTER Button in den Ordner gelegt. Der Öffnen-Button bekommt die id ``folder_<slug>``
        → er taucht damit gleich als angehakt in der „📁 Ordner"-Kategorie auf (einheitlich)."""
        deck = self._deck(deck_id)
        if not deck:
            return {"ok": False, "reason": "unknown_deck"}
        src_item = next((it for it in deck["items"] if it["button"] == str(button_id)), None)
        if src_item is None:
            return {"ok": False, "reason": "not_in_deck"}
        btn = next((b for b in self._buttons if b.get("id") == str(button_id)), None)
        if btn is None:
            return {"ok": False, "reason": "unknown_button"}
        look = btn.get("default") or {}
        label = btn.get("label") or look.get("title") or str(button_id)
        # 1) Ordner anlegen (Icon/Label vom Button — fühlt sich an wie „der Button selbst").
        did = self.add_deck(label, str(look.get("icon") or "📁"), folder=True)["id"]
        # 2) Öffnen-Button mit GENAU dem Aussehen des Buttons (nur die Aktion wird zu open_deck).
        opener = {"id": "folder_" + _slug(did), "label": label,
                  "action": {"type": "open_deck", "deck": str(did), "mode": "replace"},
                  "monitor": json.loads(json.dumps(btn.get("monitor") or {"type": "none"})),
                  "states": json.loads(json.dumps(btn.get("states") or [])),
                  "default": json.loads(json.dumps(look))}
        for k in ("render", "opts", "refresh_seconds"):
            if k in btn:
                opener[k] = json.loads(json.dumps(btn[k]))
        self._pool_upsert(opener, "📁 Ordner")
        # 3) Original-Button als ersten (= einzigen) Button in den frischen Ordner.
        self._deck(did)["items"] = [{"button": str(button_id), "category": "",
                                     "style": {}, "hidden": False}]
        # 4) Im Quell-Deck den Slot durch den Öffnen-Button ersetzen (Platzierung erhalten).
        new_item = dict(src_item); new_item["button"] = opener["id"]
        deck["items"][deck["items"].index(src_item)] = new_item
        self._save(); self._schedule_recompute(); self._publish_cfg()
        return {"ok": True, "folder": did, "opener": opener["id"]}

    def populate_obs_scenes(self, deck_id: str, scenes: list, *, group: str = "OBS-Szenen",
                            active_color: str = "ok", idle_color: str = "off") -> dict:
        """Erzeugt/aktualisiert pro OBS-Szene einen Szenen-Wechsel-Button im POOL (Funktion:
        Szene wechseln + Aktiv-Highlight via obs_scene-Monitor) UND ein Item im Ziel-Deck
        (Platzierung). Stabile Button-id ``scene_<slug>`` → wiederholtes Befüllen aktualisiert
        statt zu duplizieren. Die User-Platzierung im Deck (Kategorie/Stil) bleibt erhalten."""
        deck = self._deck(deck_id)
        if not deck:
            return {"ok": False, "reason": "unknown_deck"}
        names = [str(s) for s in (scenes or []) if str(s).strip()]
        if not names:
            return {"ok": False, "reason": "no_scenes"}
        if group and group not in deck["categories"]:
            deck["categories"].append(group)
        pool_by_id = {b.get("id"): b for b in self._buttons}
        item_by_id = {it["button"]: it for it in deck["items"]}
        used = set(pool_by_id.keys())
        created = updated = 0
        for name in names:
            bid = "scene_" + _slug(name)
            # Slug-Kollision (zwei Szenen → gleicher Slug) eindeutig machen, aber einen
            # bestehenden Button DERSELBEN Szene wiederverwenden (idempotentes Update).
            if bid in pool_by_id and pool_by_id[bid].get("_scene") != name:
                base = bid; n = 2
                while bid in used:
                    bid = f"{base}_{n}"; n += 1
            fn = _obs_scene_def(bid, name, active_color, idle_color)
            existing_fn = pool_by_id.get(bid)
            if existing_fn is not None:
                fn = _regen_preserve(existing_fn, fn)   # User-Kosmetik behalten, nur Funktion auffrischen
                self._buttons[self._buttons.index(existing_fn)] = fn
            else:
                self._buttons.append(fn); used.add(bid)
            pool_by_id[bid] = fn
            self._removed.discard(bid)
            # Deck-Item (Platzierung) — Szenenname als großer Titel (Label aus). Bereits
            # platziert → Funktion aufgefrischt, User-Platzierung unangetastet.
            if bid in item_by_id:
                updated += 1
            else:
                deck["items"].append({"button": bid, "category": group or "",
                                      "style": {"label": "off"}, "hidden": False})
                item_by_id[bid] = deck["items"][-1]
                created += 1
        self._save(); self._schedule_recompute(); self._publish_cfg()
        return {"ok": True, "deck": deck_id, "created": created, "updated": updated,
                "total": created + updated}

    def populate_wavelink(self, deck_id: str = "") -> dict:
        """Legt aus dem LIVE-Wave-Link-Zustand die Audio-Buttons IM POOL an (Pool-Kategorie „Wave Link"):
        pro Ausgabegerät einen Main-Output-Wähler, pro Mix UND pro Channel einen vertikalen Fader
        (render=fader). Stabile ids (``wl_out_``/``wl_mix_``/``wl_chan_``) → idempotent (User-Kosmetik +
        Kategorie-Verschiebung bleiben via _regen_preserve). KEINE Deck-Anlage — Platzierung per Drag&Drop
        im Decks-Tab. Optionales ``deck_id`` (legacy): platziert zusätzlich aufs angegebene Deck."""
        snap = self._wl.snapshot()
        if not snap.get("app"):
            return {"ok": False, "reason": "wavelink_offline"}
        deck = self._deck(deck_id) if deck_id else None
        mixes = snap.get("mixes", []) or []
        channels = snap.get("channels", []) or []
        outputs = snap.get("outputDevices", []) or []
        POOL_CAT = "Wave Link"
        cats = {"out": "Ausgänge", "mix": "Mixes", "chan": "Channels"}
        if deck:
            for c in cats.values():
                if c not in deck["categories"]:
                    deck["categories"].append(c)
        pool_by_id = {b.get("id"): b for b in self._buttons}
        item_by_id = {it["button"]: it for it in deck["items"]} if deck else {}
        created = updated = 0

        def _upsert(fn: dict) -> None:
            fn["pool_cat"] = POOL_CAT   # Pool-Kategorie; auf Update via _regen_preserve respektiert (User-Verschiebung bleibt)
            ex = pool_by_id.get(fn["id"])
            if ex is not None:
                fn = _regen_preserve(ex, fn)   # User-Kosmetik (Symbol/Label/Farbe/Kategorie) behalten
                self._buttons[self._buttons.index(ex)] = fn
            else:
                self._buttons.append(fn)
            pool_by_id[fn["id"]] = fn
            self._removed.discard(fn["id"])

        def _place(bid: str, category: str, style: dict, h: int = 1) -> None:
            nonlocal created, updated
            if not deck:   # pool-only (Default) → keine Deck-Platzierung
                return
            ex = item_by_id.get(bid)
            if ex is not None:
                if h and h > 1:
                    ex["h"] = h            # Größe auch beim Auffrischen nachziehen
                elif "h" in ex:
                    ex.pop("h", None)
                updated += 1
            else:
                it = {"button": bid, "category": category, "style": style, "hidden": False}
                if h and h > 1:
                    it["h"] = h            # Fader stehen hochkant schöner (2 Reihen) — reine Panel-Größe
                deck["items"].append(it)
                item_by_id[bid] = it
                created += 1

        # Kopplungs-Toggle „Wave Link folgt Windows-Standardgerät" — reiner Flag-Schalter; die Coupling-
        # Schleife in service.start() überwacht genau dieses Flag. Wird beim Sync gleich mit angelegt, damit
        # die Kopplung discoverable ist (kein „magischer" Flag-Name mehr von Hand nötig).
        _upsert(_wl_couple_def())
        _place("wl_couple_toggle", cats["out"], {"label": "off"})

        # Ausgabegeräte → Main-Output-Wähler (normaler Button; grün, wenn aktiver Monitor-Hauptausgang).
        for d in outputs:
            did = str(d.get("id") or "")
            if not did:
                continue
            name = str(d.get("name") or did)
            bid = "wl_out_" + _slug(did)
            _upsert(_wl_out_def(did, name))
            _place(bid, cats["out"], {"label": "off"})

        # Mixes → vertikaler Fader.
        for m in mixes:
            mid = str(m.get("id") or "")
            if not mid:
                continue
            name = str(m.get("name") or mid)
            _upsert(_wl_mix_def(mid, name))
            _place("wl_mix_" + _slug(mid), cats["mix"], {}, h=2)

        # Channels → vertikaler Fader (Master-Level).
        for c in channels:
            cid = str(c.get("id") or "")
            if not cid:
                continue
            name = str(c.get("name") or cid)
            _upsert(_wl_chan_def(cid, name))
            _place("wl_chan_" + _slug(cid), cats["chan"], {}, h=2)

        if POOL_CAT not in self._pool_categories:
            self._pool_categories.append(POOL_CAT)
        self._save(); self._schedule_recompute(); self._publish_cfg()
        return {"ok": True, "deck": deck_id or None, "created": created, "updated": updated,
                "mixes": len(mixes), "channels": len(channels), "outputs": len(outputs)}

    def populate_winaudio_volume(self, deck_id: str = "") -> dict:
        """Legt EINEN Windows-Lautstärke-Fader (render=fader) ins Deck + Pool: Ziehen = Lautstärke,
        Tippen = Mute, Live-VU. Default = Windows-Hauptlautstärke; WELCHES Gerät der Fader regelt, wählt
        man danach in der AKTION (Geräte-Dropdown). Jeder Aufruf legt einen NEUEN Fader mit eindeutiger
        id an (``wa_master``, dann ``wa_vol_2``/``…``) → man kann MEHRERE Fader für verschiedene Geräte
        haben (überschreibt nie einen bestehenden)."""
        deck = self._deck(deck_id) if deck_id else None
        # KEIN available()-Gate: der Audio-Helfer braucht nach Start ~1 s, bis er „verfügbar" meldet —
        # der Fader ist nur eine Definition und zeigt notfalls „n/v", bis der Helfer da ist.
        existing = {b.get("id") for b in self._buttons}
        bid, n = "wa_master", 2
        while bid in existing:
            bid = f"wa_vol_{n}"; n += 1
        POOL_CAT = "Audio"
        fn = _winaudio_master_def(bid)
        fn["pool_cat"] = POOL_CAT
        self._buttons.append(fn)
        self._removed.discard(bid)
        if POOL_CAT not in self._pool_categories:
            self._pool_categories.append(POOL_CAT)
        if deck:
            if POOL_CAT not in deck["categories"]:
                deck["categories"].append(POOL_CAT)
            deck["items"].append({"button": bid, "category": POOL_CAT,
                                  "style": {}, "hidden": False, "h": 2})   # hochkant (reine Panel-Größe)
        self._save(); self._schedule_recompute(); self._publish_cfg()
        return {"ok": True, "deck": deck_id or None, "created": 1, "button": bid}

    def populate_numpad(self) -> dict:
        """Baut ein komplettes **Ziffernblock-Deck** im ECHTEN 17-Tasten-Layout (festes Deck ``numpad``):
        NumLock · / · * · − oben, +/Enter hochkant, 0 breit. Jede Taste = ``hotkey`` mit
        ``send_via='arduino'`` (echte USB-HID-Keypad-Usage → Windows macht je nach NumLock Zahl ODER
        Navigation). Die ANZEIGE der Dual-Tasten (0-9, .) folgt live dem NumLock (``lock_state``): an =
        Ziffern, aus = Navigations-Symbole. Idempotent (User-Kosmetik bleibt via _regen_preserve)."""
        # Steuer-/Rechentasten (Funktion konstant): (id, token, Glyph, x, y, w, h)
        CTRL = [
            ("np_div", "num/", "g:divide", 1, 0, 1, 1), ("np_mul", "num*", "g:x", 2, 0, 1, 1),
            ("np_sub", "num-", "g:minus", 3, 0, 1, 1), ("np_add", "numadd", "g:plus", 3, 1, 1, 2),
            ("np_enter", "numenter", "g:enter", 3, 3, 1, 2),
        ]
        # Dual-Funktionstasten: (id, token, Ziffer, Navigations-Glyph, x, y, w, h)
        DUAL = [
            ("np_7", "num7", "7", "g:line-start", 0, 1, 1, 1), ("np_8", "num8", "8", "g:arrow-up", 1, 1, 1, 1), ("np_9", "num9", "9", "g:chevrons-up", 2, 1, 1, 1),
            ("np_4", "num4", "4", "g:arrow-left", 0, 2, 1, 1), ("np_5", "num5", "5", "g:circle", 1, 2, 1, 1), ("np_6", "num6", "6", "g:arrow-right", 2, 2, 1, 1),
            ("np_1", "num1", "1", "g:line-end", 0, 3, 1, 1), ("np_2", "num2", "2", "g:arrow-down", 1, 3, 1, 1), ("np_3", "num3", "3", "g:chevrons-down", 2, 3, 1, 1),
            ("np_0", "num0", "0", "g:insert", 0, 4, 2, 1), ("np_dot", "num.", ".", "g:delete", 2, 4, 1, 1),
        ]
        CAT = "Ziffernblock"
        did = "numpad"
        deck = self._deck(did)
        if deck is None:
            deck = self._fresh_deck(did, "🔢 Ziffernblock", "🔢", False)
            self._decks.append(deck)
        # kanonisches Template: Layout immer setzen (freie x/y-Platzierung, keine Labels = cleaner Keycap)
        deck["layout"] = {**dict(_LAYOUT_DEFAULT), "free": True, "show_label": False}
        if CAT not in deck["categories"]:
            deck["categories"].append(CAT)
        if CAT not in self._pool_categories:
            self._pool_categories.append(CAT)
        pool_by_id = {b.get("id"): b for b in self._buttons}
        deck["items"] = []            # kanonisches Template → Layout/Funktion bei jedem Bau frisch
        created = updated = 0

        def _add(fn: dict, x: int, y: int, w: int, h: int) -> None:
            # KEIN _regen_preserve: beim Ziffernblock IST die Anzeige (monitor/states/default) die
            # Kern-Funktion (Dual-Modus) → immer frisch, nur ein evtl. selbst gesetztes Symbol behalten.
            nonlocal created, updated
            bid = fn["id"]; fn["pool_cat"] = CAT
            ex = pool_by_id.get(bid)
            if ex is not None:
                self._buttons[self._buttons.index(ex)] = fn; updated += 1
            else:
                self._buttons.append(fn); created += 1
            pool_by_id[bid] = fn; self._removed.discard(bid)
            it = {"button": bid, "category": CAT, "style": {}, "hidden": False, "x": x, "y": y}
            if w > 1:
                it["w"] = w
            if h > 1:
                it["h"] = h
            deck["items"].append(it)

        _add(_numpad_numlock_def("np_numlock"), 0, 0, 1, 1)
        for bid, token, glyph, x, y, w, h in CTRL:
            _add(_numpad_ctrl_def(bid, token, glyph), x, y, w, h)
        for bid, token, digit, nav_icon, x, y, w, h in DUAL:
            nav_color = "off" if bid == "np_5" else "accent2"   # 5 hat im Nav-Modus keine Funktion → gedämpft
            _add(_numpad_dual_def(bid, token, digit, nav_icon, nav_color), x, y, w, h)

        self._save(); self._schedule_recompute(); self._publish_cfg()
        total = 1 + len(CTRL) + len(DUAL)
        return {"ok": True, "deck": did, "created": created, "updated": updated, "buttons": total}

    # ── Presets NUR in den Pool generieren (keine Deck-Platzierung) — für die Pool-Ansicht ──
    def generate_obs_scene_buttons(self, scenes: list) -> dict:
        """Pro OBS-Szene einen Szenen-Wechsel-Button NUR im Pool anlegen/auffrischen (KEINE
        Deck-Platzierung; der User zieht sie danach auf Decks/Ordner). Idempotent (id scene_<slug>)."""
        names = [str(s) for s in (scenes or []) if str(s).strip()]
        if not names:
            return {"ok": False, "reason": "no_scenes"}
        if "OBS-Szenen" not in self._pool_categories:
            self._pool_categories.append("OBS-Szenen")
        pool_by_id = {b.get("id"): b for b in self._buttons}
        used = set(pool_by_id.keys())
        created = updated = 0
        for name in names:
            bid = "scene_" + _slug(name)
            if bid in pool_by_id and pool_by_id[bid].get("_scene") != name:
                base = bid; n = 2
                while bid in used:
                    bid = f"{base}_{n}"; n += 1
            fn = _obs_scene_def(bid, name)
            fn["pool_cat"] = "OBS-Szenen"
            ex = pool_by_id.get(bid)
            if ex is not None:
                fn = _regen_preserve(ex, fn)   # User-Kosmetik behalten, nur Funktion auffrischen
                self._buttons[self._buttons.index(ex)] = fn; updated += 1
            else:
                self._buttons.append(fn); used.add(bid); created += 1
            pool_by_id[bid] = fn; self._removed.discard(bid)
        self._save(); self._schedule_recompute(); self._publish_cfg()
        return {"ok": True, "created": created, "updated": updated, "total": created + updated}

    def build_scene_flow_deck(self, scenes=None, label: str = "🎬 Szenen") -> dict:
        """„Logisches Szenen-Deck": Ordner ``label`` (Default „🎬 Szenen") mit kontext-hervorgehobenen Szenen-
        Buttons (scene_suggest → wahrscheinlich-nächste blau/blinken, aktive grün, Rücksprung rot, Rest ausgegraut).
        ``scenes`` = NUR diese Szenen ins Deck (z.B. Solo- vs. Dual-Auswahl); None = alle aus OBS. Mehrere Decks
        mit verschiedenen Labels möglich. Legt — falls noch KEINER existiert — einen Standard-Ablauf an (Heuristik,
        editierbar). Idempotent (id ``sceneflow_<slug>``), User-Kosmetik bleibt."""
        label = str(label or "🎬 Szenen").strip() or "🎬 Szenen"
        names = [str(s) for s in (scenes if scenes is not None
                                  else (self.obs_scenes() or {}).get("scenes") or []) if str(s).strip()]
        if not names:
            return {"ok": False, "reason": "no_scenes"}
        deck_id = self._named_folder(label, "🎬")
        deck = self._deck(deck_id)
        pool_by_id = {b.get("id"): b for b in self._buttons}
        used = set(pool_by_id.keys())
        item_by_id = {it["button"]: it for it in deck["items"]} if deck else {}
        created = updated = 0
        for name in names:
            bid = "sceneflow_" + _slug(name)
            # Slug-Kollision (zwei Szenen → gleicher Slug) eindeutig machen, bestehenden DERSELBEN Szene wiederverwenden.
            if bid in pool_by_id and pool_by_id[bid].get("_scene") != name:
                base = bid; n = 2
                while bid in used:
                    bid = f"{base}_{n}"; n += 1
            fn = _scene_suggest_def(bid, name)
            ex = pool_by_id.get(bid)
            if ex is not None:
                # Der Generator besitzt die Visuals (3 Zustände/Farben/Symbole/blink) → frisch erzwingen, damit
                # neue Auto-Symbole + Ampel-Farben greifen; nur ein selbst vergebenes Label (≠ Szenenname) bleibt.
                if ex.get("label") and ex.get("label") != name:
                    fn["label"] = ex["label"]
                self._buttons[self._buttons.index(ex)] = fn; updated += 1
            else:
                self._buttons.append(fn); used.add(bid); created += 1
            pool_by_id[bid] = fn; self._removed.discard(bid)
            if deck and bid not in item_by_id:
                deck["items"].append({"button": bid, "category": "", "style": {}, "hidden": False})
        # Ordner erreichbar machen: Öffner-Button im Pool. Er ZEIGT die aktive OBS-Szene (obs_scene-Monitor +
        # Titel {value}) — wie ein normaler Szenen-Button — und öffnet beim Tippen den Ordner. Funktion + Live-
        # Anzeige werden frisch erzwungen (sonst klebt via _regen_preserve ein alter statischer Titel); nur ein
        # selbst vergebenes Label bleibt erhalten.
        if deck:
            opid = "folder_" + _slug(deck["id"])
            op = {"id": opid, "label": deck.get("label") or "Szenen", "pool_cat": "📁 Ordner",
                  "action": {"type": "open_deck", "deck": deck_id, "mode": "radial"},
                  "monitor": {"type": "obs_scene"}, "states": [],
                  "default": {"icon": "🎬", "title": "{value}", "color": "accent"}}
            ex = next((b for b in self._buttons if b.get("id") == opid), None)
            if ex is not None:
                if ex.get("label"):
                    op["label"] = ex["label"]
                self._buttons[self._buttons.index(ex)] = op
            else:
                self._buttons.append(op)
            self._removed.discard(opid)
        # Standard-Ablauf nur seeden, wenn noch KEINER existiert (User-Edits NIE überschreiben).
        seeded = False
        if not (self._scene_flow.get("map")):
            self._scene_flow = _default_scene_flow(names)
            seeded = True
        self._save(); self._schedule_recompute(); self._publish_cfg()
        return {"ok": True, "deck": deck_id, "created": created, "updated": updated,
                "scenes": len(names), "flow_seeded": seeded}

    def generate_displayfusion_buttons(self, only=None) -> dict:
        """Pro DisplayFusion-Profil einen Lade-Button NUR im Pool (KEINE Deck-Platzierung). Idempotent.
        ``only`` (Liste von Profil-Namen) = nur diese bauen; None = alle (Rückwärtskompat)."""
        profs = _df_list_profiles()
        if not profs:
            return {"ok": False, "reason": "no_profiles"}
        only = None if only is None else set(str(x) for x in only)
        if "DisplayFusion" not in self._pool_categories:
            self._pool_categories.append("DisplayFusion")
        pool_by_id = {b.get("id"): b for b in self._buttons}
        used = set(pool_by_id.keys())
        created = updated = 0
        for prof in profs:
            name = prof["name"]
            if only is not None and name not in only:
                continue
            bid = "df_" + _slug(name)
            if bid in pool_by_id and pool_by_id[bid].get("_df_profile") != name:
                base = bid; n = 2
                while bid in used:
                    bid = f"{base}_{n}"; n += 1
            fn = {"id": bid, "label": name, "_df_profile": name, "pool_cat": "DisplayFusion",
                  "action": {"type": "displayfusion", "profile": name},
                  "monitor": {"type": "displayfusion_profile"},
                  "states": [{"when": {"op": "eq", "value": name}, "icon": "🖥", "title": name, "color": "ok"}],
                  "default": {"icon": "🖥", "title": name, "color": "off"}}
            ex = pool_by_id.get(bid)
            if ex is not None:
                fn = _regen_preserve(ex, fn)   # User-Kosmetik behalten, nur Funktion auffrischen
                self._buttons[self._buttons.index(ex)] = fn; updated += 1
            else:
                self._buttons.append(fn); used.add(bid); created += 1
            pool_by_id[bid] = fn; self._removed.discard(bid)
        self._save(); self._schedule_recompute(); self._publish_cfg()
        return {"ok": True, "created": created, "updated": updated, "total": created + updated}

    def generate_hwinfo_buttons(self, render: str = "value") -> dict:
        """Pro in HWiNFO freigegebenem Sensor (Gadget/VSB) einen reinen ANZEIGE-Button NUR im Pool
        ``render`` = ``value`` (Zahl) · ``graph`` (Verlauf) · ``auto`` (Smart: Einheit+Keyword → Render/Farbe/Kategorie/Bereich).
        KEINE Deck-Platzierung. Idempotent (id ``hw_<slug>``) — User-Kosmetik/Render/Kategorie bleiben via
        _regen_preserve. Sensor-Verfügbarkeit wird gemeldet, nie vorausgesetzt (muss auf jedem PC gehen)."""
        data = self._hwinfo.sensors()
        if not data.get("available"):
            return {"ok": False, "reason": "hwinfo_unavailable"}
        sensors = data.get("sensors") or []
        if not sensors:
            return {"ok": False, "reason": "no_sensors"}
        as_graph = (str(render).strip().lower() == "graph")
        smart = (str(render).strip().lower() == "auto")   # Smart-Import: pro Sensor automatisch klassifizieren
        # ⚠ HWiNFO kann (v.a. via Shared Memory) HUNDERTE Sensoren liefern → ein Button JE Sensor wäre
        # Chaos. Ab _HW_AUTO_CAP nur die „primären" (generische Heuristik) ins Auto-Deck; der Rest bleibt
        # im Integrationen-Tab einzeln anhakbar. Kleine (vom User kuratierte) Listen bleiben unverändert.
        available_sensors = len(sensors)
        curated = available_sensors > _HW_AUTO_CAP
        if curated:
            ess = [s for s in sensors if _hwinfo_essential(str(s.get("label") or ""), str(s.get("unit") or ""), str(s.get("group") or s.get("sensor") or ""))]
            sensors = (ess or sensors)[:_HW_AUTO_CAP]
        cats_used: list[str] = []
        if not smart and "HWiNFO" not in self._pool_categories:
            self._pool_categories.append("HWiNFO")
        pool_by_id = {b.get("id"): b for b in self._buttons}
        created = updated = 0
        for s in sensors:
            key = str(s.get("key") or "")
            if not key:
                continue
            name = str(s.get("label") or key)
            unit = str(s.get("unit") or "").strip()
            bid = _hw_bid(s)
            fn = {
                "id": bid, "label": name, "pool_cat": "HWiNFO",
                "action": {"type": "none"},
                "monitor": _hw_monitor(s),
                "states": [],
                "default": {"icon": "📊", "title": "{value}" + (" " + unit if unit else ""), "color": "#222"},
            }
            if smart:
                c = _smart_classify(name, unit, str(s.get("group") or s.get("sensor") or ""))
                fn["render"], fn["pool_cat"] = c["render"], c["cat"]
                fn["default"]["color"] = _hw_dcolor(c, c["render"])
                if c.get("opts"):
                    fn["opts"] = c["opts"]
                if c["cat"] not in cats_used:
                    cats_used.append(c["cat"])
            elif as_graph:
                fn["render"] = "graph"
            ex = pool_by_id.get(bid)
            if ex is not None:
                fn = _regen_preserve(ex, fn); updated += 1
                self._buttons[self._buttons.index(ex)] = fn
            else:
                self._buttons.append(fn); created += 1
            pool_by_id[bid] = fn; self._removed.discard(bid)
        # PresentMon-Perf-Buttons mit dranhängen (HWiNFO ⊃ PresentMon) — Quelle = PresentMon DIREKT (30 Hz,
        # spike-erhaltend), NICHT das HWiNFO-Gadget (wäre 1 Hz geglättet). Immer angelegt; zeigen graceful
        # „kein Spiel / PresentMon fehlt". Frametime-Graph = adaptiver Spike-Look mit 1%-low-Readout.
        for pm in ({"id": "pm_fps", "label": "FPS", "mon": {"type": "fps"}, "icon": "🎯", "title": "{value}"},
                   {"id": "pm_frametime", "label": "Frametime", "mon": {"type": "frametime"}, "icon": "📉", "title": "{value} ms"}):
            fn = {"id": pm["id"], "label": pm["label"], "pool_cat": ("⚡ Performance" if smart else "HWiNFO"), "render": "graph",
                  "action": {"type": "none"}, "monitor": pm["mon"], "states": [],
                  "default": {"icon": pm["icon"], "title": pm["title"], "color": "#222"}}
            ex = pool_by_id.get(pm["id"])
            if ex is not None:
                fn = _regen_preserve(ex, fn); self._buttons[self._buttons.index(ex)] = fn; updated += 1
            else:
                self._buttons.append(fn); created += 1
            pool_by_id[pm["id"]] = fn; self._removed.discard(pm["id"])
        if smart:   # genutzte Familien-Kategorien in sinnvoller Reihenfolge in den Pool aufnehmen
            for cat in ["⚡ Performance"] + _HW_FAM_ORDER:
                if (cat == "⚡ Performance" or cat in cats_used) and cat not in self._pool_categories:
                    self._pool_categories.append(cat)
        self._save(); self._schedule_recompute(); self._publish_cfg()
        return {"ok": True, "created": created, "updated": updated, "total": created + updated,
                "render": render, "curated": curated, "available_sensors": available_sensors}

    # ── HWiNFO-Dashboard-Template (1-Klick): Übersichts-Deck + Kategorie-Ordner, hardware-agnostisch ──
    # Headline-Slots = feste (Familie, Messart)-Reihenfolge fürs Übersichts-Deck → deterministisch, auch bei
    # mehreren GPUs/Laufwerken/ähnlich benannten Sensoren.
    _HW_HEADLINE_SLOTS = [
        ("cpu", "temp"), ("cpu", "load"), ("gpu", "temp"), ("gpu", "load"),
        ("gpu", "fill"), ("ram", "fill"), ("ram", "load"),
        ("cpu", "power"), ("gpu", "power"), ("power", "power"),
        ("fan", "fan"), ("water", "temp"), ("water", "flow"),
    ]

    def _hw_headlines(self, classified, limit: int = 14):
        """Deterministische Auswahl der WICHTIGSTEN Sensoren fürs Übersichts-Deck: pro Slot der „primärste"
        Kandidat (niedriger Primär-Score), bei Gleichstand der in der Original-Reihenfolge frühere. ``classified``
        = Liste von (idx, s, nm, unit, c). Übersprungene gelöschte (``_removed``) tauchen nicht wieder auf."""
        def score(nm: str):
            n = nm.lower()
            bad = 0
            for k, w in (("#", 5), ("thread", 4), ("distance", 4), ("limit", 3), ("average", 2),
                         ("avg", 2), (" min", 3), (" max", 3), ("per ", 2), ("offset", 3)):
                if k in n:
                    bad += w
            if any(k in n for k in ("core ", "kern ", "p-core", "e-core")) and any(ch.isdigit() for ch in n):
                bad += 4
            return (bad, len(nm))
        out, seen = [], set()
        for fam, meas in self._HW_HEADLINE_SLOTS:
            cands = [t for t in classified if t[4]["fam"] == fam and t[4]["measure"] == meas and t[1].get("key")]
            if not cands:
                continue
            best = min(cands, key=lambda t: (score(t[2]), t[0]))   # (Primär-Score, Original-Index) = stabil
            bid = _hw_bid(best[1])
            if bid in seen or bid in self._removed:
                continue
            seen.add(bid)
            out.append(best)
            if len(out) >= limit:
                break
        return out

    def build_hwinfo_dashboard(self, *, color_mode: str = "source", curation: str = "essential",
                               render_mode: str = "graph", override_colors: bool = False,
                               clean: bool = False) -> dict:
        """1-Klick: aus den freigegebenen HWiNFO-Sensoren ein geordnetes, hübsches Dashboard bauen — ein
        „📊 System"-Übersichts-Deck (wichtige Sensoren + Ordner-Öffner) und pro nicht-leerer Kategorie ein
        Ordner-Deck (CPU/GPU/Mainboard/RAM/Strom/Lüfter/Wasser/Radiator/Speicher/Netzwerk).
        Hardware-agnostisch (Lüfter ≠ Wasser; Wasser-/Radiator-Sektion nur bei echten Loop-Sensoren). Idempotent
        + additiv: überschreibt KEINE User-Edits (``_regen_preserve``) und belebt bewusst gelöschte Kacheln NICHT
        wieder (``_removed``). ``color_mode`` = 'source'|'theme', ``curation`` = 'essential'|'all'.
        ``render_mode`` = 'graph' (Stock: die Smart-Klassifizierung MIT min/max-Skala + krit. Zonen bleibt 1:1,
        nur Gauges/Balken werden als Verlaufs-Graph gezeichnet — Wert im Titel) | 'smart' (Original-Mix
        Gauge/Balken/Graph/Stat je Messart). ``override_colors`` = True überschreibt zusätzlich die (sonst per
        ``_regen_preserve`` bewahrte) ``default.color`` bestehender Kacheln mit der frischen Familien-Farbe —
        opt-in „alte Farbwerte überschreiben" (Default False = User-Farben bleiben). ``clean`` = True macht einen
        „Clean-Build": löscht ZUERST die alten HWiNFO-Decks (Übersicht + Kategorie-Ordner) + alle ``hw_*``-Kacheln
        (Pool/Decks) + deren ``_removed``-Sperre, baut dann frisch — fixt das Überbleibsel-Problem nach einem
        „Alle"-Import (additiver Build entfernt sonst nichts). User-Decks/-Buttons bleiben unberührt."""
        data = self._hwinfo.sensors() or {}
        if not data.get("available"):
            return {"ok": False, "reason": "hwinfo_unavailable", "hint": _HWINFO_SETUP_HINT}
        sensors = [s for s in (data.get("sensors") or []) if s.get("key")]
        if not sensors:
            return {"ok": False, "reason": "no_sensors"}
        cm = "theme" if str(color_mode) == "theme" else "source"
        self._look = _sanitize_look({**self._look, "colorMode": cm})   # Farb-Modus merken (persistent im Look)
        everything = (str(curation) == "all")
        rmode = "smart" if str(render_mode) == "smart" else "graph"   # Stock = Smart-Skala, Gauges/Balken aber als Graph
        if clean:   # „Clean-Build": alte HWiNFO-Decks (Übersicht + Kategorie-Ordner) + hw_*-Kacheln weg → frisch bauen
            # Aktuelle UND frühere (umbenannte) Kategorie-Labels — sonst bleiben Alt-Ordner wie „💾 Speicher" stehen.
            _hw_labels = set(_HW_FAM_ORDER) | {"💾 Speicher", "📊 Sensoren", "🔌 Strom"}
            _killed = set()   # Öffner-ids der gelöschten Kategorie-Decks (folder_<slug>) — müssen aus _removed raus
            def _kill_folder(d):
                _killed.add("folder_" + _slug(str(d.get("id") or "")))
                self.delete_deck(d.get("id"))   # delete_deck → _prune_dangling_openers legt den Öffner sonst in _removed
            for d in list(self._decks):
                lbl = str(d.get("label") or "")
                if (lbl in _hw_labels and d.get("folder")) or lbl == "📊 System":
                    _kill_folder(d)   # NUR die auto-generierten HWiNFO-Decks (Ordner + Übersicht)
            # ⚠ NUR verwaiste hw_*-Pool-Buttons entfernen (auf KEINEM verbliebenen Deck mehr) — ein handgebautes
            # User-Deck (z.B. „HWINFO") behält seine Kacheln + deren Buttons. (Früher wurden hw_* aus ALLEN Decks
            # gestrippt → User-Decks zerschossen.)
            _still_used = {str(it.get("button") or "") for d in self._decks for it in d.get("items", [])}
            self._buttons = [b for b in self._buttons
                             if not str(b.get("id") or "").startswith("hw_") or str(b.get("id") or "") in _still_used]
            # Sperre lösen für hw_*-Kacheln UND die Ordner-Öffner → der Build legt Kacheln UND Öffner frisch an.
            self._removed = {r for r in self._removed if not str(r).startswith("hw_") and r not in _killed}
        # Klassifizieren (+ Original-Index für deterministische Tie-Breaks).
        classified = []   # (idx, s, nm, unit, c)
        for idx, s in enumerate(sensors):
            nm = str(s.get("label") or s.get("key"))
            unit = str(s.get("unit") or "").strip()
            classified.append((idx, s, nm, unit, _smart_classify(nm, unit, str(s.get("group") or s.get("sensor") or ""))))
        # Total-Sensoren je Familie (für Belegungs-Balken: 0..Total statt Idle-Ableitung).
        totals = {}
        for idx, s, nm, unit, c in classified:
            if unit.lower() in ("mb", "gb", "gib", "mib", "tb") and any(
                    w in nm.lower() for w in ("total", "gesamt", "installed", "size", "capacity")):
                totals.setdefault(c["fam"], s.get("value"))
        # Buckets je Kategorie.
        buckets = {}
        for t in classified:
            buckets.setdefault(t[4]["cat"], []).append(t)

        def _sensor_fn(s, nm, unit, c):
            # Smart-Klassifizierung (Skala/Bereich/Farbe/Kategorie/krit. Zone) BLEIBT 1:1. Im Stock-Modus 'graph'
            # werden danach nur die Gauge-/Balken-Kacheln auf Graph umgestellt — die min/max-Skala wandert in den Verlauf.
            eff = c["render"]
            opts = dict(c["opts"]) if c.get("opts") else None
            if c["measure"] == "fill" and unit != "%":   # absolute Belegung → Total-/Auto-Bereich (wie smart)
                ar = _auto_range("fill", c["fam"], s.get("value"), totals.get(c["fam"]))
                if ar:
                    eff = "bar"
                    opts = {**ar, "unit": unit, "color": "fam:" + c["fam"]}
            if rmode == "graph" and eff in ("gauge", "bar"):   # „keine Gauges, sondern Graphen" — Skala bleibt erhalten
                eff = "graph"
            fn = {"id": _hw_bid(s), "label": nm, "pool_cat": c["cat"],
                  "action": {"type": "none"}, "monitor": _hw_monitor(s), "states": [],
                  "default": {"icon": "📊", "title": "{value}" + (" " + unit if unit else ""),
                              "color": _hw_dcolor(c, eff)}}
            if eff != "value":
                fn["render"] = eff
            if eff in ("gauge", "bar") and not opts:
                opts = {"min": 0, "max": 100, "unit": unit, "color": "fam:" + c["fam"]}
            if eff in ("graph", "stat"):   # Graph/Stat: Familien-Token in opts → theme-follow (Frontend löst live auf)
                opts = {**(opts or {}), "color": "fam:" + c["fam"]}
            elif eff not in ("gauge", "bar"):
                opts = None
            if opts:
                fn["opts"] = opts
            return fn

        def _placer(deck):
            deck["layout"] = self._sanitize_layout({"free": True, "cols": 6}, deck["layout"])
            occ = set()
            for it in deck["items"]:
                if isinstance(it.get("x"), int) and isinstance(it.get("y"), int):
                    for dx in range(max(1, int(it.get("w") or 1))):
                        for dy in range(max(1, int(it.get("h") or 1))):
                            occ.add((it["x"] + dx, it["y"] + dy))

            def pack(w, h):
                y = 0
                while True:
                    for x in range(6 - w + 1):
                        if all((x + dx, y + dy) not in occ for dx in range(w) for dy in range(h)):
                            for dx in range(w):
                                for dy in range(h):
                                    occ.add((x + dx, y + dy))
                            return x, y
                    y += 1

            def tile(fn, pool_cat, w=1, h=1):
                if fn["id"] in self._removed:   # bewusst gelöscht → NICHT auferwecken
                    return False
                self._pool_upsert(fn, pool_cat)
                # Das Dashboard ist die Wahrheit für die DARSTELLUNG → render/opts frisch erzwingen (sonst behält
                # _regen_preserve alte/stale Generator-Renders → inkonsistenter Mix). Label/Symbol/Farbe bleiben.
                b = next((x for x in self._buttons if x.get("id") == fn["id"]), None)
                if b is not None:
                    if fn.get("render"):
                        b["render"] = fn["render"]
                    else:
                        b.pop("render", None)
                    if fn.get("opts"):
                        merged = dict(fn["opts"])          # Generator-Wahrheit (Skala/Familienfarbe/Render) als Basis …
                        old = b.get("opts") or {}
                        for k in _HW_OPT_COSMETIC:         # … User-Kosmetik (Stil/BG/Graph-Element-Look) über den Rebuild bewahren
                            if k in old:
                                merged[k] = old[k]
                        if override_colors:                # opt-in: handgesetzte Element-Farben weg → zurück auf Familien-Token
                            for k in ("lineColor", "fillColor", "dotColor"):
                                merged.pop(k, None)
                        b["opts"] = merged
                    else:
                        b.pop("opts", None)
                    if override_colors:   # opt-in: alte (bewahrte) Farbe FRISCH erzwingen → Familien-Farbe statt User-Blau
                        fcol = (fn.get("default") or {}).get("color")
                        if fcol is not None:
                            b.setdefault("default", {})["color"] = fcol
                            b.pop("color", None)   # evtl. Legacy-Top-Level-Farbe weg → default.color ist die Wahrheit
                if any(i["button"] == fn["id"] for i in deck["items"]):
                    return True   # schon platziert → nicht verschieben (idempotent)
                x, y = pack(w, h)
                it = {"button": fn["id"], "category": "", "style": {}, "hidden": False, "x": x, "y": y}
                if w > 1:
                    it["w"] = w
                if h > 1:
                    it["h"] = h
                deck["items"].append(it)
                return True
            return tile

        _SIZE = {"gauge": (2, 2), "bar": (2, 1), "graph": (2, 1), "stat": (1, 1)}

        # 1) Kategorie-Ordner (nicht-leere, feste Reihenfolge).
        ordered = [c for c in _HW_FAM_ORDER if c in buckets] + [c for c in buckets if c not in _HW_FAM_ORDER]
        built = []   # (cat, deck_id)
        n_decks = n_tiles = 0
        for cat in ordered:
            items = buckets[cat]
            if not everything:   # Kuration „Empfohlen": NUR die kuratierten — Kategorie ohne Treffer (other/net/strom)
                items = [t for t in items if _hwinfo_essential(t[2], t[3], str(t[1].get("group") or t[1].get("sensor") or ""))]
                # wird unten via „if not items: continue" ganz übersprungen (kein 📊-Sensoren-/Netzwerk-Müll mehr).
            if not items:
                continue
            did = self._named_folder(cat, cat.split(" ", 1)[0])
            deck = self._deck(did)
            if not deck:
                continue
            tile = _placer(deck)
            placed_here = False
            for idx, s, nm, unit, c in items:
                fn = _sensor_fn(s, nm, unit, c)
                w, h = _SIZE.get(fn.get("render"), (1, 1))
                if tile(fn, c["cat"], w, h):
                    n_tiles += 1
                    placed_here = True
            if placed_here or deck["items"]:
                built.append((cat, did))
                n_decks += 1

        # 2) Übersichts-Deck „📊 System": Headlines + Ordner-Öffner je gebaute Kategorie.
        ov_id = self._named_deck("📊 System", "📊", folder=False)
        ov = self._deck(ov_id)
        if ov is not None:
            otile = _placer(ov)
            # Headlines bei „Empfohlen" NUR aus dem kuratierten Pool (sonst zieht die Score-Heuristik Müll wie
            # „Kern-Effizienz"/„Page File Used" rein, weil der kürzere Name bei Score-Gleichstand gewinnt).
            hl_pool = classified if everything else [
                t for t in classified if _hwinfo_essential(t[2], t[3], str(t[1].get("group") or t[1].get("sensor") or ""))]
            for idx, s, nm, unit, c in self._hw_headlines(hl_pool):
                fn = _sensor_fn(s, nm, unit, c)
                w, h = _SIZE.get(fn.get("render"), (1, 1))
                otile(fn, c["cat"], w, h)
            for cat, did in built:
                d = self._deck(did)
                if d:
                    otile(self._folder_opener_def(d), "📁 Ordner", 1, 1)

        self._save(); self._schedule_recompute(); self._publish_cfg()
        return {"ok": True, "overview": ov_id, "decks": n_decks, "tiles": n_tiles,
                "categories": [c for c, _ in built], "color_mode": cm, "source": data.get("source")}

    def generate_obsbot_buttons(self, cameras: int = 2, only_funcs=None) -> dict:
        """OBSBOT-Kamera-Buttons NUR in den Pool: pro Kamera Tracking-Toggle + Zentrieren +
        4 Schwenk-Richtungen (hoch/runter/links/rechts). Alles via rohes UVC — KEIN OBSBOT Center.
        Jeder Button SPIEGELT den Live-Status (Monitor ``obsbot_cam``): Cam nicht lesbar → 🔌 dunkel ·
        Kamera schläft → 💤 gedimmt · bereit → Cam-Farbe. Der Tracking-Button hat über UVC ECHTES
        Readback (byte24) → ``obsbot_track`` zeigt den realen Zustand. Kamera-Labels = echter
        Gerätename, wenn lesbar, sonst „Cam N". Farben = Theme-Akzente (unterscheidbar je Kamera,
        theme-bar). Idempotent (id ``obsbot_c<d>_<key>``). Presets/Wake via UVC nicht kartiert → weggelassen."""
        n = max(1, min(int(cameras or 2), 4))
        COLORS = ["accent", "accent2", "ok", "warn"]   # Cam 1–4 = unterscheidbare Theme-Akzente
        DIM, OFF = "off", "off"                          # schläft / App weg → Inaktiv-Farbe (theme-bar)
        pool_by_id = {b.get("id"): b for b in self._buttons}
        created = updated = 0
        cats_used: list[str] = []
        # Live-Namen je Kamera (opportunistisch): OBSBOT Center meldet pro Slot einen Namen, wenn es
        # antwortet → als Button-Label statt „Cam N" (nur NEUE Buttons; bestehende behalten ihr Label via
        # _regen_preserve). Ohne erreichbares Center bleibt es „Cam N" — kein Fake-Name.
        dev_names: dict[int, str] = {}
        try:
            for di, info in (self._obsbot.status().get("devices") or {}).items():
                nm = str((info or {}).get("name") or "").strip()
                if nm and (info or {}).get("connected"):
                    dev_names[int(di)] = nm
        except Exception:  # noqa: BLE001
            pass
        for d in range(n):
            col = COLORS[d % len(COLORS)]
            cat = f"📷 Kamera {d + 1}"
            camlbl = dev_names.get(d) or f"Cam {d + 1}"
            if cat not in cats_used:
                cats_used.append(cat)
            # Normale Buttons (Status über obsbot_cam): Zentrieren + 4 Schwenk-Richtungen (alle via UVC).
            normal = [
                ("recenter", "🎯", "Zentrieren", {"type": "obsbot", "obsbot_action": "recenter", "device": d}),
                ("up", "⬆", "Hoch", {"type": "obsbot", "obsbot_action": "gimbal_dir", "direction": "up", "device": d}),
                ("down", "⬇", "Runter", {"type": "obsbot", "obsbot_action": "gimbal_dir", "direction": "down", "device": d}),
                ("left", "⬅", "Links", {"type": "obsbot", "obsbot_action": "gimbal_dir", "direction": "left", "device": d}),
                ("right", "➡", "Rechts", {"type": "obsbot", "obsbot_action": "gimbal_dir", "direction": "right", "device": d}),
            ]
            buttons = []
            for key, icon, title, action in normal:
                buttons.append((key, action, {"type": "obsbot_cam", "device": d},
                                [{"when": {"op": "eq", "value": "on"}, "icon": icon, "title": title, "color": col},
                                 {"when": {"op": "eq", "value": "sleep"}, "icon": "💤", "title": title, "color": DIM}],
                                {"icon": "🔌", "title": title, "color": OFF}))
            # Tracking-Toggle: AN=AI-Modus (Porträt-Follow), AUS=Follow-Stop. Anzeige über ECHTES
            # UVC-Readback (obsbot_track, byte24) — zeigt den realen Zustand der Kamera.
            buttons.append(("track", {"type": "obsbot", "obsbot_action": "tracking", "mode": "toggle", "device": d},
                            {"type": "obsbot_track", "device": d},
                            [{"when": {"op": "eq", "value": "trackon"}, "icon": "🎯", "title": "Tracking AN", "color": "ok"},
                             {"when": {"op": "eq", "value": "trackoff"}, "icon": "👁", "title": "Tracking aus", "color": col},
                             {"when": {"op": "eq", "value": "sleep"}, "icon": "💤", "title": "schläft", "color": DIM}],
                            {"icon": "🔌", "title": "App aus", "color": OFF}))
            if only_funcs is not None:   # Funktions-Auswahl (center/track/move) → Buttons filtern
                _fmap = {"recenter": "center", "track": "track",
                         "up": "move", "down": "move", "left": "move", "right": "move"}
                _want = set(str(x) for x in only_funcs)
                buttons = [b for b in buttons if _fmap.get(b[0]) in _want]
            for key, action, monitor, states, default in buttons:
                bid = f"obsbot_c{d}_{key}"
                fn = {"id": bid, "label": camlbl, "pool_cat": cat, "action": action,
                      "monitor": monitor, "states": states, "default": default, "refresh_seconds": 2}
                ex = pool_by_id.get(bid)
                if ex is not None:
                    fn = _regen_preserve(ex, fn); self._buttons[self._buttons.index(ex)] = fn; updated += 1
                else:
                    self._buttons.append(fn); created += 1
                pool_by_id[bid] = fn; self._removed.discard(bid)
        for cat in cats_used:
            if cat not in self._pool_categories:
                self._pool_categories.append(cat)
        self._save(); self._schedule_recompute(); self._publish_cfg()
        return {"ok": True, "created": created, "updated": updated, "total": created + updated, "cameras": n}

    def displayfusion_profiles(self) -> dict:
        """DisplayFusion-Monitor-Profile (+ aktiv-Markierung) + ob DisplayFusion verfügbar ist."""
        return {"available": bool(_df_command_path()), "profiles": _df_list_profiles()}

    # ── OBS (direkter obs-websocket-Client) — für Host-Endpoints + Editor-Auswahllisten ──
    def obs_scenes(self) -> dict:
        """{scenes:[…], current:…} der aktuellen OBS-Szenen (Editor-Dropdown + Szenen-Import)."""
        return self._obs.scenes()

    def obs_scene_items(self) -> dict:
        """{items:[{scene,source}], sources:[…]} — fürs Quellen-Dropdown im Editor."""
        return self._obs.scene_items()

    def obs_status(self, probe: bool = False) -> dict:
        """OBS-Verbindungs-/Konfig-Status. ``probe`` erzwingt einen frischen Verbindungsversuch."""
        return self._obs.status(probe=probe)

    def set_obs_config(self, host: str = None, port: int = None, password: str = None) -> dict:
        """OBS-Zugangsdaten ändern (Host-Settings) → neu verbinden + Status prüfen + Caches leeren."""
        self._obs.configure(host=host, port=port, password=password)
        self._obs_scene_cache = (None, 0.0)
        self._poll_cache.clear()
        return self._obs.status(probe=True)

    # ── HWiNFO-Sensoren (generische Kern-Quelle) — für Host-Endpoint + Editor-Dropdown ──
    def hwinfo_sensors(self) -> dict:
        """HWiNFO-Sensorliste {available, source, sensors:[{key,label,value,unit,sensor}]}."""
        return self._hwinfo.sensors()

    def frametime_status(self) -> dict:
        """PresentMon-FPS/Frametime-Status (available/presenting/reason) — für Kachel-Hinweis + Editor."""
        return self._frametime.status()

    def frametime_series(self, kind: str) -> dict:
        """High-Rate-Verlauf {data:[…]} für ``fps``|``frametime`` (Graph-Kachel pollt das schnell)."""
        return self._frametime.series(kind)

    def _load_frametime_cfg(self) -> None:
        """runtime/frametime.json {deny:[…]} → zusätzliche Deny-Substrings für den Spiel-Scan (§0)."""
        try:
            f = self._runtime / "frametime.json"
            if f.exists():
                cfg = json.loads(f.read_text(encoding="utf-8"))
                _ft_set_deny(cfg.get("deny") or [])
        except Exception:  # noqa: BLE001
            pass

    def frametime_config(self) -> dict:
        """Aktuelle Extra-Deny-Liste (config-erweiterbar, ohne Neubau/remote setzbar)."""
        return {"deny": list(_ft_deny_extra())}

    def frametime_set_deny(self, names) -> dict:
        """Extra-Deny-Substrings für den Spiel-Scan setzen + persistieren (runtime/frametime.json).
        So schließt man ein umbenanntes Capture-/Spiegel-Tool ohne Neubau aus (auch remote per API)."""
        cur = _ft_set_deny(names)
        try:
            self._runtime.mkdir(parents=True, exist_ok=True)
            (self._runtime / "frametime.json").write_text(
                json.dumps({"deny": list(cur)}, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
        return {"deny": list(cur)}

    # ── Wave Link (direkter JSON-RPC-Client) — Host-Endpoints + Editor-Listen + Fader ──
    def wavelink_status(self, probe: bool = False) -> dict:
        """Verbindungs-/App-Status. ``probe`` erzwingt einen frischen Verbindungsversuch."""
        return self._wl.status(probe=probe)

    def wavelink_snapshot(self) -> dict:
        """{app, mixes, channels, outputDevices, mainOutput} — Editor-Auswahllisten + Generator."""
        return self._wl.snapshot()

    def wavelink_meters(self, ids: list | None = None) -> dict:
        """Aktuelle VU-Pegel {meters:{id:0..1}} — das Frontend pollt das schnell für die VU-Kacheln."""
        return self._wl.meters(ids)

    def wavelink_icon(self, target_id: str) -> Optional[bytes]:
        """Wave-Link-Channel-Icons werden nicht mehr übernommen (03.10.2026): Wave Link stürzt beim Rendern
        dieser Icons sporadisch ab, und eigene Symbole am Fader haben ohnehin Vorrang. Immer None → der
        Fader fällt auf sein Symbol zurück (Frontend ``imgErr``-Pfad), ohne Wave Link zu fragen."""
        return None

    def set_wavelink_config(self, host: str = None, port: int = None) -> dict:
        """Wave-Link-Host/Port überschreiben (Auto-Discovery sonst) → neu verbinden + Status."""
        self._wl.configure(host=host, port=port)
        return self._wl.status(probe=True)

    def wavelink_set_level(self, target_type: str, target_id: str, level: float,
                           mix_id: str = "") -> dict:
        """Stufenloser Fader (0..100): Mix- oder Channel-Level setzen."""
        if str(target_type) == "channel":
            return self._wl.set_channel_level(target_id, float(level) / 100.0, mix_id=mix_id)
        return self._wl.set_mix_level(target_id, float(level) / 100.0)

    def wavelink_set_mute(self, target_type: str, target_id: str, muted=None,
                          mix_id: str = "") -> dict:
        """Mix- oder Channel-Mute setzen/toggeln (``muted=None`` = umschalten)."""
        if str(target_type) == "channel":
            return self._wl.set_channel_mute(target_id, muted=muted, mix_id=mix_id)
        return self._wl.set_mix_mute(target_id, muted=muted)

    def wavelink_set_main_output(self, output_device_id: str, output_id: str = "") -> dict:
        """Monitor-Hauptausgang auf ein Gerät setzen."""
        return self._wl.set_main_output(output_device_id, output_id)

    # ── Windows-Standard-Ausgabegerät (Kopplung „WL folgt Standard" + Setzen-Knöpfe) ──
    def winaudio_status(self) -> dict:
        """{available, default} — aktueller Windows-Standard-Render-Endpoint + ob steuerbar."""
        return {"available": self._winaudio.available(), "default": self._winaudio_default_id()}

    def winaudio_devices(self) -> dict:
        """Aktive Windows-Ausgabegeräte ``{available, devices:[{id,name}]}`` fürs Editor-Dropdown
        (winaudio-Action „Standard setzen" + winaudio_default-Monitor). Leer, wenn nicht verfügbar."""
        return {"available": self._winaudio.available(), "devices": self._winaudio_devices() or []}

    def button_preset(self, action: dict) -> dict:
        """Editor-Vorlage für eine Aktion: ``{monitor, states, default}`` (+ optional ``render``) —
        füllt Überwachung + Zustands-Logik + Symbol „preset-mäßig" vor. Eine Wahrheit mit den
        Generatoren (``deckcore/presets.py``)."""
        a = action or {}
        deck_label = None
        if a.get("type") == "open_deck":
            d = self._deck(a.get("deck", ""))
            deck_label = d.get("label") if d else None
        return _button_preset(a, deck_label=deck_label)

    def winaudio_set_default(self, device_id: str, roles=("console", "multimedia")) -> dict:
        """Windows-Standard-Ausgabegerät setzen (Cache danach invalidieren → Statuslicht frisch)."""
        res = self._winaudio.set_default(device_id, roles=tuple(roles))
        self._winaudio_cache = (None, 0.0)
        return res

    # ── Windows-Master-Lautstärke + VU (der „allgemeine Lautstärke-Regler") ──
    def winaudio_volume(self, device_id: str = "") -> dict:
        """{available, level(0..100), muted, peak(0..1)} des Master-Reglers (Default-Render, wenn
        ``device_id`` leer). Die Volume-Fader-Kachel pollt das schnell für VU + Reglerstand."""
        return self._winaudio.volume_snapshot(device_id or None)

    def winaudio_set_volume(self, level, device_id: str = "") -> dict:
        """Master-Lautstärke (0..100) setzen — stufenloser Fader (Default-Render, wenn device_id leer)."""
        return self._winaudio.set_master_volume(level, device_id or None)

    def winaudio_set_mute(self, muted=None, device_id: str = "") -> dict:
        """Master-Mute setzen/umschalten (``muted=None`` = toggle)."""
        return self._winaudio.set_master_mute(muted, device_id or None)

    # ── App-Mixer: Lautstärke/Mute/VU je Programm (ISimpleAudioVolume) ──
    def audio_sessions(self) -> dict:
        """Aktive App-Audio-Sessions ``{available, sessions:[{id,name,proc}]}`` fürs Editor-Dropdown
        (app_audio-Action / app_volume-Monitor) + den App-Mixer-Generator. Leer, wenn nichts spielt."""
        return {"available": self._winaudio.available(), "sessions": self._winaudio.audio_sessions() or []}

    def app_volume(self, proc: str) -> dict:
        """{available, level(0..100), muted, peak(0..1)} eines Programms — die Fader-Kachel pollt das schnell."""
        return self._winaudio.app_snapshot(proc)

    def app_set_volume(self, proc: str, level) -> dict:
        """App-Lautstärke (0..100) setzen — stufenloser Fader."""
        return self._winaudio.app_set_volume(proc, level)

    def app_set_mute(self, proc: str, muted=None) -> dict:
        """App-Mute setzen/umschalten (``muted=None`` = toggle)."""
        return self._winaudio.app_set_mute(proc, muted)

    def winaudio_snapshot(self, devices=None, procs=None) -> dict:
        """EIN gebündelter Live-Snapshot für die Fader/den Mixer: Master + die angefragten Geräte +
        die angefragten Programme in EINER Antwort — ersetzt N Einzel-Polls (``/volume`` +
        ``/app_volume?proc=`` je Kachel) durch genau einen Request je Tick. Nutzt die schon vom
        Helfer gecachten ``snaps`` (jedes Target wird nur „gewatcht" → der Helfer hält + sampelt es);
        die Reads sind nie blockierend und nie COM. Master ist IMMER dabei (Default-Gerät)."""
        wa = self._winaudio
        out = {"available": wa.available(), "master": wa.volume_snapshot(None),
               "devices": {}, "apps": {}}
        for d in (devices or []):
            d = str(d or "").strip()
            if d and d not in out["devices"]:
                out["devices"][d] = wa.volume_snapshot(d)
        for p in (procs or []):
            p = str(p or "").strip()
            if p and p not in out["apps"]:
                out["apps"][p] = wa.app_snapshot(p)
        return out

    # ── Live-Audio-Push (Variante 2): SSE-Topic streamdeck:audio statt 90-ms-HTTP-Poll ──
    def set_audio_subscription(self, token: str, devices=None, procs=None,
                               wavelink: bool = False, all_apps: bool = False) -> dict:
        """Ein Panel meldet seine AKTUELL sichtbaren Audio-Targets (scoped aufs sichtbare Deck) und hält
        sie per Keepalive frisch. Der ``_audio_loop`` pusht daraufhin NUR deren Snapshot über
        ``streamdeck:audio`` — kein 90-ms-HTTP-Poll mehr, der mit dem SSE-Stream um die HTTP/1.1-
        Verbindungsslots konkurriert. ``token`` = pro Panel-Mount eindeutig (mehrere Panels → Union).
        Leere Subscription (nichts Audio sichtbar) → Eintrag entfällt → der Loop idlet (kein Helfer/COM)."""
        token = str(token or "").strip()
        if not token:
            return {"ok": False}
        devs = [str(d) for d in (devices or []) if str(d).strip()]
        prcs = [str(p) for p in (procs or []) if str(p).strip()]
        if not devs and not prcs and not wavelink and not all_apps:
            self._audio_subs.pop(token, None)
        else:
            targets = {"devices": devs, "procs": prcs, "wavelink": bool(wavelink), "all_apps": bool(all_apps)}
            self._audio_subs[token] = (targets, time.monotonic() + _AUDIO_SUB_TTL)
        return {"ok": True}

    def _audio_sub_union(self) -> Optional[dict]:
        """Vereinigte, noch gültige Audio-Targets aller Panels (abgelaufene Abos fliegen raus).
        None = niemand schaut → der Loop pusht nichts (Helfer bleibt idle)."""
        now = time.monotonic()
        for t in [t for t, (_, exp) in self._audio_subs.items() if exp <= now]:
            self._audio_subs.pop(t, None)
        if not self._audio_subs:
            return None
        devices: set = set()
        procs: set = set()
        wavelink = all_apps = False
        for targets, _ in self._audio_subs.values():
            devices.update(targets.get("devices") or [])
            procs.update(targets.get("procs") or [])
            wavelink = wavelink or bool(targets.get("wavelink"))
            all_apps = all_apps or bool(targets.get("all_apps"))
        return {"devices": sorted(devices), "procs": sorted(procs), "wavelink": wavelink, "all_apps": all_apps}

    def _build_audio_push(self, union: dict) -> dict:
        """Live-Snapshot der abonnierten Targets (nicht-blockierende, gecachte Helfer-Reads): Windows-
        Master/-Geräte/-Apps + optional die ganze App-Session-Liste (Mixer-Deck) + optional Wave-Link-
        Meter/-State. Spiegelt 1:1, was die Fader/der Mixer vorher per HTTP gepollt haben."""
        procs = list(union.get("procs") or [])
        sessions = None
        if union.get("all_apps"):
            sessions = self._winaudio.audio_sessions_fast() or []   # NICHT-blockierend (kein 1,2-s-Wait im 15-Hz-Loop)
            procs = procs + [s.get("proc") for s in sessions if s.get("proc")]
        out: dict = {"winaudio": self.winaudio_snapshot(union.get("devices"), procs)}
        if sessions is not None:
            out["sessions"] = sessions
        if union.get("wavelink"):
            out["wavelink"] = {"meters": self.wavelink_meters(), "state": self.wavelink_snapshot()}
        return out

    def file_icon(self, path: str):
        """PNG-Bytes des Icons einer beliebigen Datei (.lnk/.exe …) — für die Desktop-Ordner-Buttons.
        Einmalig extrahiert + gecacht (``_extract_icon_png``). None, wenn kein Icon → Frontend fällt auf
        das Typ-Emoji zurück."""
        p = (path or "").strip()
        return _extract_icon_png(p) if p else None

    def app_icon(self, proc: str):
        """PNG-Bytes des App-Icons (aus der laufenden ``.exe`` des Prozesses) — für die Fader-Kacheln.
        Findet die exe per psutil (gecacht), extrahiert das Icon einmalig. None, wenn nicht gefunden."""
        p = (proc or "").strip().lower()
        if not p:
            return None
        exe = self._app_exe_cache.get(p)
        if not exe:
            try:
                import psutil
                for pr in psutil.process_iter(["name", "exe"]):
                    if (pr.info.get("name") or "").lower() == p and pr.info.get("exe"):
                        exe = pr.info["exe"]
                        self._app_exe_cache[p] = exe
                        break
            except Exception:  # noqa: BLE001
                return None
        return _extract_icon_png(exe) if exe else None

    def populate_displayfusion_profiles(self, deck_id: str, *, group: str = "Monitor-Profile",
                                        active_color: str = "ok", idle_color: str = "off") -> dict:
        """Pro DisplayFusion-Profil einen Lade-Button im POOL (Funktion) + Item im Ziel-Deck.
        Stabile id ``df_<slug>``; das aktive Profil wird live grün (displayfusion_profile-Monitor +
        eq-State). Idempotent; User-Platzierung/Stil bleibt erhalten."""
        deck = self._deck(deck_id)
        if not deck:
            return {"ok": False, "reason": "unknown_deck"}
        profs = _df_list_profiles()
        if not profs:
            return {"ok": False, "reason": "no_profiles"}
        if group and group not in deck["categories"]:
            deck["categories"].append(group)
        pool_by_id = {b.get("id"): b for b in self._buttons}
        item_by_id = {it["button"]: it for it in deck["items"]}
        used = set(pool_by_id.keys())
        created = updated = 0
        for prof in profs:
            name = prof["name"]
            bid = "df_" + _slug(name)
            if bid in pool_by_id and pool_by_id[bid].get("_df_profile") != name:
                base = bid; n = 2
                while bid in used:
                    bid = f"{base}_{n}"; n += 1
            fn = {
                "id": bid, "label": name, "_df_profile": name,
                "action": {"type": "displayfusion", "profile": name},
                "monitor": {"type": "displayfusion_profile"},
                "states": [
                    {"when": {"op": "eq", "value": name}, "icon": "🖥", "title": name, "color": active_color},
                ],
                "default": {"icon": "🖥", "title": name, "color": idle_color},
            }
            existing_fn = pool_by_id.get(bid)
            if existing_fn is not None:
                fn = _regen_preserve(existing_fn, fn)   # User-Kosmetik behalten, nur Funktion auffrischen
                self._buttons[self._buttons.index(existing_fn)] = fn
            else:
                self._buttons.append(fn); used.add(bid)
            pool_by_id[bid] = fn
            self._removed.discard(bid)
            if bid in item_by_id:
                updated += 1
            else:
                deck["items"].append({"button": bid, "category": group or "",
                                      "style": {}, "hidden": False})
                item_by_id[bid] = deck["items"][-1]
                created += 1
        self._save(); self._schedule_recompute(); self._publish_cfg()
        return {"ok": True, "deck": deck_id, "created": created, "updated": updated,
                "total": created + updated}

    # ── Öffentliche API (Endpoints rufen das) ────────────────────────────
    def list_buttons(self) -> list[dict]:
        return [json.loads(json.dumps(b)) for b in self._buttons]

    def _maybe_refresh_desktop(self) -> None:
        """Leichter, watcher-FREIER Auto-Sync des „🖥 Desktop"-Ordners: scannt den Desktop bei
        Bedarf neu, wenn der Ordner existiert — gedrosselt (≤ alle 4 s) + nur Save/Push bei echter
        Änderung. Hängt am Panel-/Editor-Laden (registry()) → neue/entfernte Desktop-Symbole erscheinen
        beim nächsten Öffnen/Reconnect, ohne Hintergrund-Thread. Fehler werden bewusst geschluckt."""
        now = time.monotonic()
        if now - self._desktop_refresh_ts < 4.0:
            return
        self._desktop_refresh_ts = now
        try:
            self.populate_desktop(refresh_only=True)
        except Exception:  # noqa: BLE001
            pass

    def registry(self) -> dict:
        """Volle Registry inkl. Auswahl-Optionen für den Property-Inspector/Tab.
        ``buttons`` = globaler Funktions-Pool; ``decks`` = eigenständige Templates (jedes mit
        eigenem ``layout``/``categories``/``items``). Kein globales Top-Level-Layout mehr."""
        self._maybe_refresh_desktop()
        buttons = self.list_buttons()
        for b in buttons:
            o = self._button_owner(b.get("id"))
            if o:
                b["owner"] = o   # eigene vs. generierte Buttons trennen (nur Output, nicht persistiert)
            g = self._generated_owner(b.get("id"))
            if g:
                b["generated"] = g   # nur im Speicher, vom Erzeuger abgeleitet (Editor: keine Palette)
            for k in ("action", "long_action"):
                a = b.get(k)
                if isinstance(a, dict) and a.get("type") == "plugin_page":
                    a["deck"] = self._plugin_target(a)   # Navigationsziel fuers Panel (nur Ausgabe)
                    if a.get("instance") and not self._plugin_instance(a):
                        a["unavailable"] = "Instanz nicht verfügbar"   # F16: nie die erste stattdessen
                    # Standard der Seite fuer Oeffner ohne eigene Wahl (F01, Codex R5; nur Ausgabe):
                    page = self._deck(a["deck"]) if a["deck"] else None
                    a["page_mode"] = (page or {}).get("page_mode") or self.PLUGIN_PAGE_MODE_DEFAULT
                    a["page_close"] = bool((page or {}).get("page_close", True))
        return {"buttons": buttons, "options": self.options(),
                "tick_seconds": round(self._tick, 2),
                "tick_min": _TICK_MIN, "tick_max": _TICK_MAX,
                "refresh_min": _REFRESH_MIN, "refresh_max": _REFRESH_MAX,
                "pool_categories": list(self._pool_categories),
                "decks": self.decks(), "default_deck": _DEFAULT_DECK,
                # vorgemerkte Plugin-Seiten (ID -> Instanz), auch wenn gerade unerreichbar: Werkzeuge
                # legen fuer diese IDs keinen Ordner an (F04, Codex R13)
                "plugin_pages": dict(sorted(self._plugin_page_ids.items())),
                "look": dict(self._look),
                # F15 (Codex R10): Editor zeigt einen Hinweis, dass Aenderungen nicht gespeichert werden
                "buttons_unreadable": self.BUTTONS_UNREADABLE_MSG if getattr(self, "_buttons_unreadable", False) else ""}

    def get_tick(self) -> float:
        return round(self._tick, 2)

    def set_tick(self, seconds: Any) -> dict:
        """Globale Aktualisierungs-Rate setzen (ein Push für ALLE Buttons). Wirkt
        sofort — der Eval-Loop liest self._tick bei jedem Durchlauf neu."""
        self._tick = _clamp_tick(seconds, self._tick)
        self._save()
        # Sofort neu rechnen+pushen (sichtbare Reaktion); die neue Taktrate selbst
        # greift ab dem nächsten Loop-Durchlauf (spätestens nach dem alten Takt).
        self._schedule_recompute()
        return {"tick_seconds": round(self._tick, 2),
                "tick_min": _TICK_MIN, "tick_max": _TICK_MAX}

    # ── Live-Config-Push (Deck-Templates) an die Tablet-Frontends ────────
    def _publish_cfg(self) -> None:
        """Deck-Templates (jedes mit eigenem Layout/Kategorien/Items) an die Frontends pushen
        → das Touch-Deck lädt daraufhin die Registry neu. Topic-Name historisch
        ``streamdeck:layout`` (bleibt, damit bestehende SSE-Allowlists greifen)."""
        self.bus.publish("streamdeck:layout", {"decks": self.decks()})

    def resolved(self) -> dict:
        """Aktuell aufgelöste Visuals (Snapshot fürs Plugin/Tab)."""
        return {"buttons": {k: dict(v) for k, v in self._resolved.items()}}

    def upsert_button(self, button: dict, place_on_deck: str = "") -> dict:
        """Funktions-Button im POOL anlegen/aktualisieren (Aktion/Überwachung/Zustände/Default).
        Platzierungs-Felder (deck/group/style) gehören NICHT in den Pool und werden verworfen —
        Platzierung passiert über Deck-Items. ``place_on_deck`` (optional): einen FRISCH
        angelegten Button gleich auf dieses Deck legen (Komfort im Deck-Editor)."""
        self._refuse_while_buttons_unreadable()
        bid = (button or {}).get("id")
        if not bid:
            raise ValueError("Button braucht eine 'id'.")
        button = json.loads(json.dumps(button))   # defensive copy
        # Pro-Button-Refresh normalisieren: leer/ungültig → Feld weg (= globaler Takt).
        crs = _clamp_refresh(button.get("refresh_seconds"))
        if crs is None:
            button.pop("refresh_seconds", None)
        else:
            button["refresh_seconds"] = round(crs, 2)
        # Platzierung gehört nicht in die Funktions-Definition.
        for f in ("deck", "group", "style"):
            button.pop(f, None)
        _strip_plugin_targets(button)   # Ziel eines Plugin-Buttons ist abgeleitet (F12, Codex R5)
        # Pool-Kategorie (rein organisatorisch im Editor; KEINE Platzierung) — als getrimmten String halten,
        # neue Kategorie automatisch in die Liste aufnehmen.
        pc = str(button.get("pool_cat") or "").strip()
        if pc:
            button["pool_cat"] = pc
            if pc not in self._pool_categories:
                self._pool_categories.append(pc)
        else:
            button.pop("pool_cat", None)
        # Darstellung (render: graph|gauge|bar|stat|text|clock|fader|readout; 'value'/leer = Standard) + Widget-Settings (opts) absichern.
        if button.get("render") not in ("graph", "gauge", "bar", "stat", "text", "clock", "fader", "readout", "search"):
            button.pop("render", None)
        if "opts" in button:
            o = _sanitize_opts(button.get("opts"))
            button["opts"] = o if o else None
            if not o:
                button.pop("opts", None)
        is_new = not any(b.get("id") == bid for b in self._buttons)
        self._last_eval.pop(bid, None)             # erzwingt sofortige Neuauswertung
        self._removed.discard(str(bid))            # bewusst (wieder) angelegt → nicht mehr „gelöscht"
        for i, b in enumerate(self._buttons):
            if b.get("id") == bid:
                self._buttons[i] = button
                break
        else:
            self._buttons.append(button)
        # Optional: frisch angelegten Button direkt aufs bearbeitete Deck legen.
        if is_new and place_on_deck:
            deck = self._deck(place_on_deck)
            if deck and not any(it["button"] == bid for it in deck["items"]):
                deck["items"].append({"button": bid, "category": "", "style": {}, "hidden": False})
        self._save()
        self._poll_cache.pop(bid, None)
        self._schedule_recompute()
        self._publish_cfg()
        self._reap_plugin_instances()   # umgebunden: Instanz ohne Button endet (Modell 6)
        if self._plugin_instance_failures:
            # F15: sichtbar im Editor (nur Antwort, der gespeicherte Button bleibt unveraendert)
            return {**button, "plugin_instance_errors": list(self._plugin_instance_failures)}
        return button

    def delete_button(self, bid: str) -> dict:
        """Button aus dem POOL löschen — und aus ALLEN Deck-Items entfernen (er kann auf
        mehreren Decks gelegen haben)."""
        self._refuse_while_buttons_unreadable()
        bid = str(bid or "")
        before = len(self._buttons)
        self._buttons = [b for b in self._buttons if b.get("id") != bid]
        removed_items = 0
        for d in self._decks:
            n = len(d["items"])
            d["items"] = [it for it in d["items"] if it["button"] != bid]
            removed_items += n - len(d["items"])
        self._resolved.pop(bid, None)
        self._poll_cache.pop(bid, None)
        # Merken, damit ein gelöschter Default-Button beim Neustart NICHT re-geseedet wird.
        self._remember_removed(bid)
        self._save()
        self._publish()
        self._publish_cfg()
        # Zahl VOR dem Abgleich: die Tasten einer dabei beendeten Instanz zaehlen nicht als geloescht
        out = {"deleted": before - len(self._buttons), "items_removed": removed_items}
        self._reap_plugin_instances()   # letzter Button weg: Instanz endet (Modell 6)
        if self._plugin_instance_failures:
            out["plugin_instance_errors"] = list(self._plugin_instance_failures)   # F15: sichtbar
        return out

    PRESS_VARIANTS = ("short", "long")

    def press(self, bid: str, variant: str = "short", source: str = "", shown: "str | None" = None) -> dict:
        """Aktion eines Buttons ausführen (SYNC — Endpoint wrappt in to_thread).
        Dispatch über die Capability-Registry: ``action.type`` → registrierter Handler.
        ``variant``: ``short`` (Default) = ``action``; ``long`` = ``long_action`` (langer Druck).
        Ein ``long`` ohne gültige ``long_action`` wird ABGELEHNT und fällt nie auf die kurze
        Aktion zurück (veralteter Client oder während des Haltens geänderte Taste).
        Jeder Druck — auch jede Ablehnung — hinterlässt genau eine Log-Zeile (Fixrunde 26.09. F01:
        ein verlorener Langdruck war vorher weder im Log noch im Journal zu sehen)."""
        t0 = time.monotonic()
        try:
            res = self._press(bid, variant, shown)
        except KeyError:
            self._log_press(bid, variant, source, {"success": False, "message": "Unbekannter Button"}, t0)
            raise
        self._log_press(bid, res.get("variant", variant), source, res, t0)
        return res

    def _log_press(self, bid, variant, source, res: dict, t0: float) -> None:
        try:
            msg = str(res.get("message") or "").replace("\n", " ")[:160]
            log.info("deck press bid=%s variant=%s src=%s success=%s ms=%d msg=%s",
                     _clean_bid(bid) or "-", _SRC_SAFE.sub("", str(variant or "short").lower())[:8] or "-",
                     _press_source(source) or "-", bool(res.get("success")),
                     int((time.monotonic() - t0) * 1000), msg or "-")
        except Exception:  # noqa: BLE001 — eine Log-Zeile darf nie einen Druck kippen
            pass

    def client_event(self, raw) -> dict:
        """Meldung des Touch-Panels, warum eine Tasten-Geste nichts (oder etwas Bestimmtes) ausgelöst
        hat. Rohdaten (bytes/str/dict) → Größenlimit → feste Felder → Drossel → EINE Log-Zeile.
        Unbekannte Schlüssel und freie Texte werden verworfen; nichts wird gespeichert."""
        if isinstance(raw, (bytes, bytearray)):
            if len(raw) > _CLIENT_EVENT_MAX_BYTES:
                return {"ok": False, "reason": "zu gross"}
            try:
                raw = json.loads(raw.decode("utf-8") or "{}")
            except (UnicodeDecodeError, ValueError):
                return {"ok": False, "reason": "kein JSON"}
        elif isinstance(raw, str):
            if len(raw.encode("utf-8")) > _CLIENT_EVENT_MAX_BYTES:
                return {"ok": False, "reason": "zu gross"}
            try:
                raw = json.loads(raw or "{}")
            except ValueError:
                return {"ok": False, "reason": "kein JSON"}
        if not isinstance(raw, dict):
            return {"ok": False, "reason": "kein Objekt"}
        ev = str(raw.get("event") or "")
        if ev == "metrics":
            return self._client_metrics(raw)
        if ev not in _CLIENT_EVENTS:
            return {"ok": False, "reason": "unbekanntes Ereignis"}
        reason = str(raw.get("reason") or "")
        fields = {"bid": _clean_bid(raw.get("bid")) or "-",
                  "event": ev,
                  "reason": reason if reason in _CLIENT_REASONS else ("other" if reason else "-")}
        variant = str(raw.get("variant") or "")
        if variant in self.PRESS_VARIANTS:
            fields["variant"] = variant
        ptr = str(raw.get("pointer") or "")
        if ptr in _CLIENT_POINTERS:
            fields["pointer"] = ptr
        for key, lo, hi in (("dx", -10000, 10000), ("dy", -10000, 10000),
                            ("held_ms", 0, 600000), ("slop", 0, 1000), ("threshold_ms", 0, 60000)):
            n = _clean_int(raw.get(key), lo, hi) if key in raw else None
            if n is not None:
                fields[key] = n
        now = time.monotonic()
        with self._client_ev_lock:
            self._client_ev_times = [t for t in self._client_ev_times if now - t < _CLIENT_EVENT_WINDOW_S]
            if len(self._client_ev_times) >= _CLIENT_EVENT_MAX_PER_WINDOW:
                self._client_ev_dropped += 1
                return {"ok": False, "reason": "gedrosselt"}
            self._client_ev_times.append(now)
            dropped, self._client_ev_dropped = self._client_ev_dropped, 0
        if dropped:
            fields["dropped_before"] = dropped
        log.info("deck client_event %s", " ".join(f"{k}={v}" for k, v in fields.items()))
        return {"ok": True}

    def _client_metrics(self, raw: dict) -> dict:
        """Minütliche Client-Messung des Touch-Panels → EINE Logzeile ``deck client_metrics …``.
        Nur die festen Zahlenfelder (mit Bereich), Seiten-Kennung und Leistungsstufe; eigene Drossel."""
        fields = {"cid": _CID_SAFE.sub("", str(raw.get("cid") or "").lower())[:8] or "-"}
        perf = str(raw.get("perf") or "")
        if perf in _CLIENT_PERF_MODES:
            fields["perf"] = perf
        for key, lo, hi in _CLIENT_METRICS_FIELDS:
            n = _clean_int(raw.get(key), lo, hi) if key in raw else None
            if n is not None:
                fields[key] = n
        now = time.monotonic()
        with self._client_ev_lock:
            self._client_metrics_times = [t for t in self._client_metrics_times
                                          if now - t < _CLIENT_METRICS_WINDOW_S]
            if len(self._client_metrics_times) >= _CLIENT_METRICS_MAX_PER_WINDOW:
                return {"ok": False, "reason": "gedrosselt"}
            self._client_metrics_times.append(now)
        log.info("deck client_metrics %s", " ".join(f"{k}={v}" for k, v in fields.items()))
        return {"ok": True}

    def _press(self, bid: str, variant: str = "short", shown: "str | None" = None) -> dict:
        btn = next((b for b in self._buttons if b.get("id") == bid), None)
        if btn is None:
            raise KeyError(f"Unbekannter Button: {bid}")
        variant = str(variant or "short").strip().lower()
        if variant not in self.PRESS_VARIANTS:
            return {"id": bid, "variant": variant, "success": False,
                    "message": f"Unbekannte Druck-Variante: {variant}"}
        if variant == "long":
            if _is_fader(btn):
                return {"id": bid, "variant": variant, "success": False,
                        "message": "Fader haben keinen langen Druck"}
            if not _has_long_action(btn):
                return {"id": bid, "variant": variant, "success": False,
                        "message": "Keine Aktion für langen Druck belegt"}
            action = btn["long_action"]
        else:
            action = btn.get("action") or {}
        # Der angezeigte Wert reist nur fuer DIESEN Druck mit (threadlokal); Aktionen mit ``bind_shown``
        # setzen ihn als ``{shown}`` ein, alle anderen bleiben unberuehrt.
        self._tls.press_shown = shown
        try:
            res = self._run_action(action, btn, bid)
        finally:
            self._tls.press_shown = None
        res["variant"] = variant
        return res

    def _run_action(self, action: dict, btn: dict, bid: str) -> dict:
        """Gemeinsamer Dispatch für kurzen und langen Druck."""
        atype = action.get("type", "none")
        handler = self._action_handlers.get(atype)
        if handler is None:
            return {"id": bid, "success": False, "message": f"Unbekannter/nicht verfügbarer action.type: {atype}"}
        try:
            res = handler(action, btn) or {}
            ok, msg = bool(res.get("success")), res.get("message", "")
        except KeyError as e:
            return {"id": bid, "success": False, "message": f"Aktion unvollständig konfiguriert: {e}"}
        except Exception as e:  # noqa: BLE001
            log.exception("press(%s) Fehler", bid)
            return {"id": bid, "success": False, "message": str(e)}
        # Nach jeder Aktion zeitnah neu auswerten (State ändert sich meist).
        self._schedule_recompute()
        return {"id": bid, "success": ok, "message": msg}

    # ── Aktions-Handler (Capability-Registry; generisch = DeckCore) ───────
    def _act_none(self, action: dict, btn: dict) -> dict:
        return {"success": True, "message": "Anzeige-Button (keine Aktion)"}

    def _act_multi(self, action: dict, btn: dict, _depth: int = 0) -> dict:
        """Multi-Action: mehrere Aktionen auf EINEM Button, der Reihe nach (schnell hintereinander =
        praktisch „gleichzeitig"). GENERISCH — jeder Schritt ist ein normales ``action``-Dict beliebiger
        Art (auch verschachtelt). ``stop_on_error`` (Default False): bei True bricht der erste Fehlschlag
        ab, sonst laufen ALLE und die Rückmeldung sammelt pro Schritt ok/Fehler (Multi-Rückmeldung)."""
        steps = action.get("steps") or []
        if not steps:
            return {"success": True, "message": "Keine Schritte"}
        if _depth > 6:                       # Schutz gegen versehentliche Endlos-Schachtelung
            return {"success": False, "message": "Multi-Action zu tief verschachtelt"}
        stop = bool(action.get("stop_on_error"))
        oks = errs = 0
        parts: list[str] = []
        for i, step in enumerate(steps):
            stype = (step or {}).get("type", "none")
            h = self._action_handlers.get(stype)
            if h is None:
                errs += 1; parts.append(f"{i + 1}:{stype}✗(unbekannt)")
                if stop:
                    break
                continue
            try:
                res = (h(step, btn, _depth + 1) if stype == "multi" else h(step, btn)) or {}
                if res.get("success"):
                    oks += 1; parts.append(f"{i + 1}:{stype}✓")
                else:
                    errs += 1; parts.append(f"{i + 1}:{stype}✗")
                    if stop:
                        break
            except Exception as e:  # noqa: BLE001
                errs += 1; parts.append(f"{i + 1}:{stype}✗({e})")
                if stop:
                    break
        return {"success": errs == 0, "message": f"{oks}/{len(steps)} ok · " + " ".join(parts)}

    def _act_flag_toggle(self, action: dict, btn: dict) -> dict:
        return self._toggle_flag(action["flag"])

    def _act_flag_set(self, action: dict, btn: dict) -> dict:
        # Flag IMMER setzen (kein Toggle) — für „Signal an Daemon"-Buttons, wo ein Daemon
        # das Flag selbst wieder löscht, nachdem er es konsumiert hat.
        return self._set_flag(action["flag"], action.get("value", "on"))

    def _act_http_action(self, action: dict, btn: dict) -> dict:
        return self._http_call(action)

    def _act_launch(self, action: dict, btn: dict) -> dict:
        # Beliebiges Programm/Script starten (eigener Prozess, detached).
        return self._launch_program(action)

    def _act_open_folder(self, action: dict, btn: dict) -> dict:
        # Windows-Explorer auf einen BELIEBIGEN Ordner öffnen (z.B. Desktop). Pfad mit %ENV%/~ wird
        # expandiert; zeigt der Pfad auf eine Datei → im Ordner markiert; `shell:`-Verknüpfungen
        # (z.B. `shell:Desktop` / `shell:Downloads`) gehen direkt an den Explorer.
        import os
        import subprocess
        raw = (action.get("path") or "").strip().strip('"')
        if not raw:
            return {"success": False, "message": "Kein Ordner angegeben"}
        try:
            if raw.lower().startswith("shell:"):
                subprocess.Popen(["explorer", raw], close_fds=True)
                return {"success": True, "message": f"geöffnet: {raw}"}
            path = os.path.expandvars(os.path.expanduser(raw))
            if os.path.isdir(path):
                os.startfile(path)                              # Ordner im Explorer öffnen
            elif os.path.exists(path):
                subprocess.Popen(["explorer", "/select,", path], close_fds=True)  # Datei → markiert
            else:
                return {"success": False, "message": f"Ordner nicht gefunden: {raw}"}
            return {"success": True, "message": f"geöffnet: {path}"}
        except Exception as e:  # noqa: BLE001
            return {"success": False, "message": f"Öffnen fehlgeschlagen: {e}"}

    def _act_displayfusion(self, action: dict, btn: dict) -> dict:
        return self._df_load_profile(action.get("profile", ""))

    def _act_media(self, action: dict, btn: dict) -> dict:
        # Media-Transport ans OS/fokussierte Fenster (Play/Pause, ⏭/⏮, Lauter/Leiser, Mute).
        key = str(action.get("key") or "").strip().lower()
        vk = _MEDIA_VK.get(key)
        if vk is None:
            return {"success": False, "message": f"Unbekannte Media-Taste: {key or '(leer)'}"}
        ok = _send_vk_combo([vk])
        return {"success": ok, "message": f"Media: {key}" if ok else "Media-Taste nur unter Windows"}

    def _act_play_media(self, action: dict, btn: dict) -> dict:
        # Videodatei in einem randlosen, DAUERHAFTEN mpv-Fenster abspielen — gedacht als Fensterquelle
        # (z.B. TikTok Live Studio), das eingebettete Videos beim Szenenwechsel NICHT zurücksetzt.
        # mpv spielt auf Druck IN-PLACE von vorn (IPC) statt das Fenster neu zu öffnen → kein Flackern.
        # config: file (Fallback-Pfad) · optional file_by_scene {OBS-Szene: Pfad} ·
        # slot (Fenster-Identität, Default „media") · loop · fullscreen · mode play|stop|toggle.
        try:
            from . import mediaplayer as _mp
        except Exception as e:  # noqa: BLE001
            return {"success": False, "message": f"Media-Player nicht ladbar: {e}"}
        slot = str(action.get("slot") or "media").strip() or "media"
        mode = str(action.get("mode") or "play").strip().lower()
        if mode == "stop" or (mode == "toggle" and _mp.active(slot)):
            res = _mp.stop(slot=slot)
            return {"success": bool(res.get("ok")), "message": res.get("message", "")}
        mpv_path = (self._mediaplayer_cfg() or {}).get("mpv_path") or None
        eq = {k: action.get(k) for k in ("brightness", "contrast", "gamma", "saturation")
              if action.get(k) not in (None, "")}
        current_scene = (self._mon_obs_scene({}, btn)
                         if isinstance(action.get("file_by_scene"), dict) else None)
        media_file = resolve_media_file(action, current_scene)
        res = _mp.play(media_file, slot=slot,
                       loop=bool(action.get("loop")), fullscreen=bool(action.get("fullscreen")),
                       mpv_path=mpv_path, extra_args=action.get("mpv_args"), eq=eq or None,
                       close_on_end=bool(action.get("close_on_end")))
        return {"success": bool(res.get("ok")), "message": res.get("message", "")}

    # ── Jukebox (Soundbibliothek + Audio-Player, deckcore.jukebox) ─────────────────────────────
    def jukebox(self):
        """Lazy: Bibliothek + Player. Stil-Actions laufen ueber den normalen Aktions-Dispatcher
        (jede Aktionsart, z.B. ``http``) — Deckcore kennt keine Buehne, kein Ziel, keinen Host."""
        if self._jukebox is None:
            from . import jukebox as _jb
            from . import mediaplayer as _mp

            def _resolve(p):
                return _mp.resolve_mpv(p or (self._mediaplayer_cfg() or {}).get("mpv_path") or None)

            self._jukebox = _jb.Jukebox(self._runtime, mpv_resolver=_resolve,
                                        run_actions=self._jukebox_run_actions,
                                        publish=self.bus.publish)
        return self._jukebox

    def _jukebox_run_actions(self, actions: list, ctx: dict) -> dict:
        """Stil-Actions als Multi-Aktion ausfuehren; ``{jukebox.request_id}`` u.ae. in Strings ersetzen."""
        flat = {f"jukebox.{k}": ("" if v is None else str(v)) for k, v in (ctx.get("jukebox") or {}).items()}

        def render(v):
            if isinstance(v, str):
                for k, val in flat.items():
                    v = v.replace("{" + k + "}", val)
                return v
            if isinstance(v, dict):
                return {k: render(x) for k, x in v.items()}
            if isinstance(v, list):
                return [render(x) for x in v]
            return v

        steps = [render(a) for a in actions if isinstance(a, dict)]
        return self._act_multi({"type": "multi", "steps": steps}, {"id": "jukebox"})

    def _jukebox_for(self, ref: dict) -> "tuple[str, Any]":
        """Jukebox einer Aktion/eines Monitors: ``library`` = angelegte Instanz, sonst die erste."""
        key = str((ref or {}).get("library") or "")
        if not key or key == "jukebox":
            return "jukebox", self.jukebox()
        entry = self._libraries.get(key)
        if entry is None or entry.get("action_type") != "jukebox":
            return key, None
        return key, entry["get"]()

    def _act_jukebox(self, action: dict, btn: dict) -> dict:
        if str(action.get("library") or "") not in ("", "jukebox"):
            key, jb = self._jukebox_for(action)
        else:
            key, jb = "jukebox", self.jukebox()
        if jb is None:
            return {"success": False, "message": "Jukebox-Instanz nicht angemeldet"}
        mode = str(action.get("mode") or "toggle").strip().lower()
        track = str(action.get("track") or "").strip()
        style = str(action.get("style") or "").strip()
        if mode == "stop":
            res = jb.stop()
        elif mode == "duck":
            # Push to Duck: Musik weich absenken / wieder hochholen (Toggle); level 0..1
            try:
                level = float(action.get("level") if action.get("level") is not None else 0.25)
            except (TypeError, ValueError):
                level = 0.25
            res = jb.duck_toggle(level)
        elif mode == "pause":
            # Pause umschalten: pausiert ↔ weiter (Stand aus dem Jukebox-Status, kein eigener Merker)
            flag = (jb.status() or {}).get("state") != "paused"
            res = jb.pause(flag)
            if res.get("ok"):
                res["message"] = "Pausiert" if flag else "Weiter"
        elif mode == "random":
            res = jb.play_random(style, pick=str(action.get("pick") or "random"))
        elif mode == "request":
            # Auftrag wie per Sprache (Kategorie -> Auftrittsart -> alle), z. B. „Neuester (alle)"
            res = jb.play_request(str(action.get("text") or ""), pick=str(action.get("pick") or "latest_origin"))
        elif mode == "play":
            res = jb.play(track, style_override=style)
        elif mode == "favorite":
            return self.library_favorite(key, jb, track)
        else:
            res = jb.toggle(track, style_override=style)
        ok = bool(res.get("ok"))
        msg = res.get("reason") or res.get("message") or (f"Spielt: {res.get('title')}" if ok and res.get("title") else "ok")
        return {"success": ok, "message": str(msg)}

    def library_favorite(self, key: str, lib, track_id: str, on: Optional[bool] = None) -> dict:
        """Favoriten-Stern eines Mediathek-Tracks umschalten und die Tasten der Mediathek sofort
        nachziehen (Abschnitt „Favoriten"). Gemeinsam fuer Musik, Videos, TTS — der Host ruft
        das aus seiner Aktion (``mode: favorite``) oder per API."""
        res = lib.favorite(track_id, on)
        if not res.get("ok"):
            return {"success": False, "message": str(res.get("reason") or "Favorit nicht gesetzt")}
        entry = self._libraries.get(key)
        if entry is not None:
            try:
                entry["populate"](str((lib.config() or {}).get("deck_id") or ""))
            except Exception as e:  # noqa: BLE001 — der Stern ist gesetzt, nur die Tasten hinken
                log.warning("Favoriten-Abgleich %s: %s", key, e)
        star = "⭐ Favorit" if res.get("favorite") else "Stern entfernt"
        return {"success": True, "message": f"{star}: {res.get('title')}", "favorite": bool(res.get("favorite"))}

    def _mon_jukebox_state(self, mon: dict, btn: dict) -> Any:
        jb = self._jukebox_for(mon)[1] if str(mon.get("library") or "") not in ("", "jukebox") else self.jukebox()
        if jb is None:
            return None
        return jb.deck_state(str(mon.get("track") or ""), str(mon.get("style") or ""))

    def populate_jukebox(self, deck_id: str = "", *, group: str = "Jukebox", **kw) -> dict:
        """Musik-Jukebox: siehe ``populate_library`` (Prefix ``jb_``, Aktion ``jukebox``)."""
        return self.populate_library(self.jukebox(), deck_id, group=group, **kw)

    @staticmethod
    def library_category(lib, fallback: str = "Jukebox") -> str:
        """Pool-Kategorie (Deck-Palette) einer Mediathek — aus IHRER ``config.json``:
        ``deck_category`` (explizit) sonst ``"<icon> <label>"`` (dieselben Felder, die auch das
        Programm fuer die Lane nutzt), sonst ``fallback``. Kein Kategoriename im Code."""
        try:
            cfg = lib.config() or {}
        except Exception:  # noqa: BLE001
            cfg = {}
        explicit = str(cfg.get("deck_category") or "").strip()
        if explicit:
            return explicit
        label = str(cfg.get("label") or "").strip()
        icon = str(cfg.get("icon") or "").strip()
        if label:
            return (icon + " " + label).strip()
        return str(fallback or "Jukebox")

    # Anzeige je Auswahlart des Kategorie-Wuerfels (Label, Icon). Welche Arten eine Mediathek
    # KANN, entscheidet ihre Aktion (deckcore-Jukebox: random/newest; ein Host darf weitere
    # anbieten, z.B. ``rotate`` = am laengsten nicht gespielt). Neue Art = ein Eintrag hier.
    PICK_PRESENTATION: dict[str, tuple[str, str]] = {
        "newest": ("Neuester", "✦"),
        "random": ("Zufall", "🎲"),
        "latest_origin": ("Jüngster Stream", "🗓"),   # Jukebox.play_random seit 17.09.2026
        "rotate": ("Reihum", "🔁"),
    }

    def populate_library(self, lib, deck_id: str = "", **kw) -> dict:
        """Siehe ``_populate_library_locked`` — unter der Mediathek-Sperre, damit ein laufender
        Umzug (``rename_library_track``) und der Ordnerwaechter sich nie ueberholen."""
        with self._library_mutation_lock:
            if str(kw.get("prefix") or "") in self._retired_prefixes:
                return {"ok": False, "reason": "retired", "removed": 0}   # Instanz beendet
            return self._populate_library_locked(lib, deck_id, **kw)

    def _populate_library_locked(self, lib, deck_id: str = "", *, group: Optional[str] = None,
                         prefix: str = "jb_", action_type: str = "jukebox",
                         monitor_type: str = "jukebox_state", meta_prefix: str = "_jukebox",
                         track_icon: str = "🎵", rescan: bool = True,
                         bind: "Optional[dict]" = None) -> dict:
        """Pool-Buttons aus einer Mediathek ableiten — der Ordner ist die Wahrheit:
        je Track ``<prefix><id>`` (Toggle), je Stil MIT Tracks ``<prefix>random_<stil>``, plus
        ``<prefix>stop``. Tasten verschwundener Tracks/Stile werden entfernt. Auf dem Deck:
        Abschnitt ``group`` (Stop) zuerst, dann je Stil ein Abschnitt (Stil-Label) mit
        Neuester + Tracks nach mtime. Idempotent (``_regen_preserve`` haelt User-Kosmetik).
        ``deck_id`` wird in der Config der Mediathek gemerkt, damit ihr Ordnerwaechter dasselbe
        Deck nachzieht. ``action_type``/``monitor_type`` sind die beim Host registrierten
        Handler der Instanz (Musik: ``jukebox``/``jukebox_state``).
        ``group`` (Pool-Kategorie + Stop-Abschnitt) kommt aus der Mediathek-Config
        (``library_category``); der Parameter ist nur noch der Rueckfall, wenn die Config
        weder ``deck_category`` noch ``label`` traegt. Die Kategorie ist Generator-Wahrheit
        und wird bei jedem Lauf gesetzt (kein Kleben alter Namen ueber ``_regen_preserve``).
        Tracks, die der Nutzer in der Kategorie-Liste abgewaehlt hat (``_removed``), werden
        NICHT erzeugt — verschwundene Tracks dagegen ohne Merken entfernt, damit sie beim
        Wiederauftauchen zurueckkommen.
        ``bind`` (z. B. ``{"library": key}``) steht in jeder Aktion und jedem Monitor der Art, damit
        ihr Handler die richtige Instanz findet (weitere Instanzen, Modell 6)."""
        jb = lib
        B = dict(bind or {})
        group = self.library_category(jb, group or "Jukebox")
        # Tasten, die fuer die ganze Mediathek gelten (Stop, „Alle Titel laden", Wuerfel „alle"),
        # brauchen keine Kategorie: sie liegen im Stamm des Decks in der oberen Leiste (Richard
        # 07.12.2026: „alles was keine Kategorie braeuchte waere auch in keiner"). ``group`` bleibt
        # Name von Palettenordner und Tasten.
        ROOT = ""
        root_ids = {prefix + "stop", prefix + "view_all", prefix + "random_all"}
        # Tasten ableiten ist ein bewusster Abgleich: einmal den Ordner laufen (nimmt auch
        # geaenderte Inhalte bestehender Dateien auf, z. B. ein ersetztes Cover), dann lesen.
        # ``rescan=False`` (Codex R18 F54: Ansichtswechsel per Taste) = nur aus dem vorbereiteten
        # Stand ableiten — „Bibliothek neu einlesen" bleibt der bewusste Abgleich (``populate``).
        scan = getattr(jb, "scan", None)
        if rescan and callable(scan):
            scan()
        if not rescan:
            has = getattr(jb, "has_catalog", None)
            if callable(has) and not has():
                # Ohne vorbereiteten Stand gibt es nichts abzuleiten — und nichts zu entfernen
                # (ein leeres Ergebnis wuerde sonst alle Tasten der Mediathek loeschen).
                return {"ok": False, "reason": "catalog_not_loaded", "removed": 0}
        tracks = jb.library() if rescan else self._library_rows(jb, refresh=False)
        styles = jb.styles()
        # Auswahlart des Kategorie-Wuerfels = Mediathek-Config (``category_pick``); die Taste
        # reicht sie als ``pick`` an die Aktion der Mediathek durch. Die Anzeige kommt aus
        # PICK_PRESENTATION — eine unbekannte Art bleibt lesbar (Name, Wuerfel-Icon) statt
        # still auf „Neuester" zu fallen (Befund 19.09.2026: ``rotate`` erzeugte Neuester-Tasten).
        category_pick = str(jb.config().get("category_pick") or "newest").strip().lower() or "newest"
        pick_label, pick_icon = self.PICK_PRESENTATION.get(
            category_pick, (category_pick.capitalize(), "🎲"))
        other_picks = [v for k, v in self.PICK_PRESENTATION.items() if k != category_pick]
        try:
            recent_n = int(jb.config().get("recent_section") or 0)
        except (TypeError, ValueError):
            recent_n = 0
        # ``newest_by_style`` (Richard 29.10.2026) = Neueste + Favoriten, aber einsortiert in ihre
        # Kategorien; Kategorien ohne Treffer verschwinden samt Wuerfel. Die Taste
        # ``<prefix>view_all`` (Werkzeugleiste, nur bei gefilterter Config-Sicht) laedt auf Klick
        # alle Titel und schaltet beim naechsten Klick zurueck (``_library_view_override``).
        deck_view = self._library_deck_view(jb, prefix)
        config_view = self._library_config_view(jb)
        if deck_view != "all" and recent_n <= 0:
            recent_n = int(self.DECK_VIEW_RECENT_DEFAULT)
        shown_ids = self._library_deck_track_ids(jb, tracks, prefix) if deck_view == "newest_by_style" else None
        if not deck_id:
            deck_id = str(jb.config().get("deck_id") or "")   # gemerktes Deck der Mediathek
        if deck_id and self._deck(deck_id) is None and prefix in self._generated_prefixes:
            deck_id = ""
        if not deck_id and prefix in self._generated_prefixes:
            # Ohne Deck keine Tasten (Richard 06.12.2026: Bett liegt auf keinem Deck): erzeugte
            # Tasten leben nur dort, wo ein Deck sie zeigt.
            removed = [b["id"] for b in list(self._buttons) if str(b.get("id") or "").startswith(prefix)]
            for bid in removed:
                self._pool_remove(bid, remember=False)
            self._mark_derived(prefix)
            if removed:
                self._save(); self._schedule_recompute(); self._publish_cfg()
            return {"ok": True, "buttons": 0, "removed": len(removed), "reason": "no_deck"}
        if deck_id:
            try:
                if str(jb.config().get("deck_id") or "") != str(deck_id):
                    jb.set_config(deck_id=str(deck_id))
            except Exception:  # noqa: BLE001
                pass
        deck = self._deck(deck_id) if deck_id else None
        if not tracks:
            removed = [b["id"] for b in list(self._buttons) if str(b.get("id") or "").startswith(prefix)]
            for bid in removed:
                self._pool_remove(bid, remember=False)
            self._mark_derived(prefix)
            if removed:
                self._save(); self._schedule_recompute(); self._publish_cfg()
            return {"ok": False, "reason": "library_empty_or_missing (config.json library_dir der Mediathek)",
                    "removed": len(removed)}
        pool_by_id = {b.get("id"): b for b in self._buttons}

        def style_label(sid: str) -> str:
            return str((styles.get(sid) or {}).get("label") or sid or "Musik")

        def style_cat(sid: str) -> str:
            """Abschnittsname eines Stils: optionales ``styles.json → <stil>.icon`` vor dem Label
            (Richard 03.11.2026: „vor jede Kategorie noch ein Emote“). Ohne Icon = Label."""
            icon = str((styles.get(sid) or {}).get("icon") or "").strip()
            return f"{icon} {style_label(sid)}" if icon else style_label(sid)

        def upsert(fn: dict, old_generated: "Optional[dict | list]" = None) -> None:
            existing = pool_by_id.get(fn["id"])
            if existing is not None:
                # Upgrade only unchanged generator cosmetics; keep actual user edits.
                # ``old_generated``: one or several earlier generator variants of this button.
                olds = old_generated if isinstance(old_generated, list) else ([old_generated] if old_generated else [])
                if olds:
                    existing = dict(existing)
                    for old in olds:
                        for field, oldv in (old or {}).items():
                            if existing.get(field) == oldv:
                                existing.pop(field, None)
                original = pool_by_id[fn["id"]]
                fn = _regen_preserve(existing, fn)
                self._buttons[self._buttons.index(original)] = fn
            else:
                self._buttons.append(fn)
            fn["pool_cat"] = group   # Kategorie = Generator-Wahrheit (Config), nie geklebt
            pool_by_id[fn["id"]] = fn
            self._removed.discard(fn["id"])

        def states(key: str, title: str, icon: str) -> list:
            return [
                {"when": {"op": "eq", "value": f"preparing:{key}"}, "icon": icon, "title": f"{title}\nVorhang auf", "color": "warn", "blink": True},
                {"when": {"op": "eq", "value": f"starting:{key}"}, "icon": icon, "title": f"{title}\nstartet", "color": "warn", "blink": True},
                {"when": {"op": "eq", "value": f"playing:{key}"}, "icon": icon, "title": f"{title}\nläuft (Stop)", "color": "ok", "blink": True},
                {"when": {"op": "eq", "value": f"paused:{key}"}, "icon": icon, "title": f"{title}\nPause", "color": "warn", "blink": False},
                {"when": {"op": "eq", "value": f"error:{key}"}, "icon": icon, "title": f"{title}\nFehler", "color": "err", "blink": True},
                {"when": {"op": "any"}, "icon": icon, "title": title, "color": "off"},
            ]

        # Stile in Reihenfolge von styles.json, danach unbekannte Ordner-Stile alphabetisch.
        # Leih-Stile (``tracks: "<anderer Stil>"``, z.B. eine Exkursion, die die Musik eines
        # anderen Stils mit eigenem Rezept spielt) bekommen ihren Wuerfel, sobald der geliehene
        # Pool Songs hat — eigene Track-Tasten haben sie nicht, die Songs stehen beim Verleiher
        # (Richard 15.09.2026: „Musical (live, Exkursion)" hatte sonst keinen Weg am Deck).
        present = {t["style"] for t in tracks}
        loans = {sid: str(spec.get("tracks") or "") for sid, spec in styles.items()
                 if isinstance(spec, dict) and spec.get("tracks")}
        order = ([s for s in styles.keys() if s in present or loans.get(s) in present]
                 + sorted(s for s in present if s not in styles))
        if shown_ids is not None:
            # Deck-Sicht nach Kategorien: nur Stile, die einen gezeigten Titel haben (Leih-Stile:
            # der Verleiher). Alle anderen Kategorien fallen samt Wuerfel weg.
            shown_styles = {t["style"] for t in tracks if t["id"] in shown_ids}
            order = [s for s in order if s in shown_styles or loans.get(s) in shown_styles]
        wanted: list[tuple[str, str]] = []   # (button_id, deck-kategorie) in Zielreihenfolge
        upsert({"id": prefix + "stop", "label": f"{group} Stop", "pool_cat": group,
                "action": {"type": action_type, "mode": "stop", **B},
                "monitor": {"type": monitor_type, **B},
                "states": [{"when": {"op": "eq", "value": "idle"}, "icon": "⏹", "title": f"{group}\nstill", "color": "off"},
                           {"when": {"op": "any"}, "icon": "⏹", "title": f"{group}\nSTOP", "color": "accent", "blink": False}],
                "default": {"icon": "⏹", "title": f"{group}\nStop", "color": "off"}})
        wanted.append((prefix + "stop", ROOT))
        lib_key, _entry = self._library_entry(prefix=prefix)
        if config_view != "all":
            # Beschriftung aus der Mediathek-Config (``view_all_label`` / ``view_all_active_label``,
            # ``\n`` = Zeilenumbruch); Default ohne Gruppennamen (Richard 03.11.2026: „Alle Titel
            # laden“). Der Pool-Name behaelt die Mediathek, damit Tasten unterscheidbar bleiben.
            jcfg = jb.config() or {}
            view_title = str(jcfg.get("view_all_label") or "Alle Titel\nladen")
            view_active = str(jcfg.get("view_all_active_label") or "Alle Titel\ngeladen")

            def view_states(idle: str, active: str) -> list:
                return [
                    {"when": {"op": "eq", "value": "all"}, "icon": "📚", "title": active, "color": "accent", "blink": False},
                    {"when": {"op": "any"}, "icon": "📚", "title": idle, "color": "off"},
                ]
            # Fruehere Generatorstaende werden ersetzt, solange der Nutzer sie nicht veraendert hat:
            # der zuletzt GESCHRIEBENE Stand (``<meta>_gen_view``, so greift jede spaetere
            # Config-Aenderung — Codex R2 F11) und die Altbestaende vor dem Merken (Gruppenname).
            view_id = prefix + "view_all"
            gen_key = meta_prefix + "_gen_view"
            view_gen = {"label": f"{group} {' '.join(view_title.split())}",
                        "states": view_states(view_title, view_active),
                        "default": {"icon": "📚", "title": view_title, "color": "off"}}
            old_view = [{"label": label,
                         "states": view_states(idle, active),
                         "default": {"icon": "📚", "title": idle, "color": "off"}}
                        for label, idle, active in (
                            (f"{group} alle laden", f"{group}\nalle laden", f"{group}\nalle geladen"),
                            (f"{group} Alle Titel laden", "Alle Titel\nladen", "Alle Titel\ngeladen"))]
            prev_view = (pool_by_id.get(view_id) or {}).get(gen_key)
            if isinstance(prev_view, dict):
                old_view.append(prev_view)
            upsert({"id": view_id, "pool_cat": group, **view_gen,
                    "action": {"type": "library_view", "library": lib_key, "prefix": prefix, "mode": "toggle"},
                    "monitor": {"type": "library_view", "library": lib_key, "prefix": prefix}}, old_view)
            pool_by_id[view_id][gen_key] = json.loads(json.dumps(view_gen))
            wanted.append((view_id, ROOT))
        # Suche (Richard 29.10.2026): ``config.json → search_slots`` N > 0 = Abschnitt mit Suchfeld,
        # Hinweis, „loeschen" und N festen Trefferplaetzen (stabile Kennungen → aufs Elgato ziehbar).
        # Darstellung und Kennung je Platz liefert der Monitor ``library_find`` aus dem Suchstand;
        # kein Pool-Umbau beim Tippen.
        search_slots = self._library_search_slots(jb)
        search_cat = str((jb.config() or {}).get("search_label") or f"{self.SEARCH_ICON} Suche")
        search_rows: list[tuple[str, str]] = []
        if search_slots > 0:
            ref = {"library": lib_key, "prefix": prefix}
            upsert({"id": prefix + "find_input", "label": f"{group} Suche", "pool_cat": group, "render": "search",
                    "action": {"type": "library_search", **ref, "mode": "set"},
                    "monitor": {"type": "library_find", **ref, "slot": "input"},
                    "default": {"icon": self.SEARCH_ICON, "title": "Suche", "color": "off"}})
            upsert({"id": prefix + "find_hint", "label": f"{group} Suche: Stand", "pool_cat": group,
                    "action": {"type": "none"}, "monitor": {"type": "library_find", **ref, "slot": 0},
                    "default": {"icon": self.SEARCH_ICON, "title": "Suche", "color": "off"}})
            upsert({"id": prefix + "find_clear", "label": f"{group} Suche loeschen", "pool_cat": group,
                    "action": {"type": "library_search", **ref, "mode": "clear"}, "monitor": {"type": "none"},
                    "default": {"icon": "✖", "title": "Suche\nloeschen", "color": "off"}})
            search_rows = [(prefix + "find_input", search_cat), (prefix + "find_hint", search_cat),
                           (prefix + "find_clear", search_cat)]
            for i in range(1, search_slots + 1):
                upsert({"id": prefix + f"find_slot_{i}", "label": f"{group} Treffer {i}", "pool_cat": group,
                        "action": {"type": "library_find", **ref, "slot": i},
                        "monitor": {"type": "library_find", **ref, "slot": i},
                        "default": {"icon": "·", "title": "", "color": "off"}})
                search_rows.append((prefix + f"find_slot_{i}", search_cat))
        # „Neuester (alle)" (Richard 27.09.2026): neuester Song ueber ALLE Kategorien — dasselbe
        # Rezept wie der gesprochene Auftrag ohne Kategorie/Auftrittsart (Aktion ``request``).
        # Opt-in je Mediathek (``config.json → all_button``), weil nicht jede Mediathek-Aktion
        # ``request`` kennt. Auswahlart wie die Kategorie-Wuerfel.
        if (jb.config() or {}).get("all_button") and hasattr(jb, "play_request"):
            all_label = str((jb.config() or {}).get("all_button_label") or f"{pick_label} (alle)")
            upsert({"id": prefix + "random_all", "label": all_label, "pool_cat": group,
                    "action": {"type": action_type, "mode": "request", "text": "", "pick": category_pick, **B},
                    "monitor": {"type": monitor_type, **B},
                    "default": {"icon": pick_icon, "title": all_label.replace(" (", "\n("), "color": "off"}})
            wanted.append((prefix + "random_all", ROOT))
        elif prefix + "random_all" in pool_by_id:
            self._pool_remove(prefix + "random_all", remember=False)
        n = 1 + (1 if config_view != "all" else 0)
        # Neuzugaenge kennzeichnen (17.09.2026, Punkt 12): Tasten nach ``added_at`` (Aufnahme in
        # die Bibliothek = Dateigeburt, nie „produziert") sortiert; juengere als
        # ``new_badge_days`` tragen das Abzeichen im Titel, die Herkunft (``source_date`` =
        # Quellstream aus Metadaten/Titel) steht als eigene Zeile im Ruhetitel. Dateinamen und
        # Track-IDs bleiben unveraendert; das Abzeichen wandert mit der Zeit von selbst weg.
        try:
            badge_days = float(jb.config().get("new_badge_days", 3) or 0)
        except (TypeError, ValueError):
            badge_days = 3.0
        badge_icon = str(jb.config().get("new_badge_icon") or "🆕")
        now_ts = time.time()

        # Favoriten-Stern auch an der HAUPTTASTE (Richard 06.10.2026: „sollten auch in ihrem
        # Grundsatz-Ordner den Stern erhalten") — als Abzeichen im Titel wie der Neu-Stempel.
        fav_icon = str(jb.config().get("favorite_icon") or "⭐")

        def track_titles(tr: dict, with_artist: bool = False) -> tuple[str, str]:
            """(Titel fuer alle Zustaende, Ruhetitel mit Herkunftszeile).

            ``with_artist``: Sammel-Abschnitte (Favoriten/Neueste) stellen den Urheber (Metafeld
            ``artist``, z. B. der Chatter einer TTS-Nachricht) vor den Titel — im eigenen
            Abschnitt steht er schon in der Ueberschrift und faellt weg."""
            added = float(tr.get("added_at") or 0)
            is_new = badge_days > 0 and added > 0 and (now_ts - added) <= badge_days * 86400
            marks = ([badge_icon] if is_new else []) + ([fav_icon] if tr.get("favorite") else [])
            name = _artist_title(tr) if with_artist else tr["title"]
            base = name[:28 - 2 * len(marks)]
            title = " ".join(marks + [base])
            src = str(tr.get("source_date") or "")
            idle = title + (f"\nStream {src[8:10]}.{src[5:7]}." if len(src) >= 10 else "")
            return title, idle

        # Sammel-Abschnitte VOR den Stilen (Richard 06.10.2026, ein Baustein fuer alle Mediatheken):
        # „Favoriten" = Tracks mit Stern (Langdruck auf der Taste oder Cockpit), „Neueste" =
        # die juengsten N (``config.json → recent_section``, 0 = aus). Beides sind ZWEITTASTEN
        # (eigene Kennung ``<prefix>fav_<id>`` / ``<prefix>new_<id>``) auf dieselbe Aktion —
        # der Track bleibt zusaetzlich in seinem Stil-Abschnitt. Kein Stern, keine Taste.
        fav_label = str(jb.config().get("favorites_label") or "⭐ Favoriten")
        # Deck-Sicht (``config.json → deck_view``, Bibliotheksvertrag): ``all`` (Default) = je
        # Track eine Taste in seinem Stil-Abschnitt wie bisher; ``newest_favorites`` = das Deck
        # zeigt nur Stop, Wuerfel je Stil, Favoriten und Neueste — der volle Katalog bleibt fuer
        # Suche, Auftraege und gezielte Wiedergabe. Umschalten ist ein bewusster Config-Schritt.
        recent_label = str(jb.config().get("recent_label") or "🆕 Neueste")
        by_added = sorted(tracks, key=lambda x: (-float(x.get("added_at") or x.get("mtime") or 0), x["rel"]))
        extra_sections: list[tuple[str, str, list]] = []   # (tasten-praefix, kategorie, tracks)
        favs = [t for t in by_added if t.get("favorite") and prefix + t["id"] not in self._removed]
        if favs:
            extra_sections.append(("fav_", fav_label, favs))
        # Stile, die in „Neueste" nichts zu suchen haben (``config.json → recent_exclude_styles``,
        # z. B. Ansagen neben den Nachrichten): bleiben in ihrem Abschnitt, zaehlen hier nicht.
        recent_skip = {str(x) for x in (jb.config().get("recent_exclude_styles") or [])}
        if recent_n > 0:
            recents = [t for t in by_added if prefix + t["id"] not in self._removed
                       and t.get("style") not in recent_skip][:recent_n]
            if recents:
                extra_sections.append(("new_", recent_label, recents))
        # Neueste vor Favoriten (Richard 03.11.2026, gleiche Ordnung in jedem Mediathek-Deck);
        # wirkt auf neue Abschnitte und auf Decks mit ``sections_follow_library``.
        extra_sections.sort(key=lambda sec: 0 if sec[0] == "new_" else 1)
        # Sammel-Abschnitt „passend" (``config.json → match_section``, Host-Matcher siehe
        # ``register_library_matcher``): alle Titel, deren Schluessel zum aktuellen Wert des
        # Hosts passt, neueste zuerst — immer der ERSTE Abschnitt. Passt nichts (oder ist der
        # Wert unbekannt), steht dort eine einzelne Hinweis-Taste ohne Aktion, damit der
        # Abschnitt sichtbar leer bleibt statt zu verschwinden.
        match = self._library_match(jb)
        match_rows: list = []
        if match is not None and match["value"] and match["key"] is not None:
            want_key = match["value"].casefold()
            for t in by_added:
                if prefix + t["id"] in self._removed:
                    continue
                try:
                    k = str(match["key"](t) or "").strip().casefold()
                except Exception:  # noqa: BLE001 - ein Schluessel-Fehler laesst nur diesen Titel aus
                    k = ""
                if k and k == want_key:
                    match_rows.append(t)
            # „Neueste" = juengstes Herkunftsdatum (Stream des Titels), bei gleichem Datum
            # der juengere Neuzugang — gleichzeitig kopierte Videos stehen so trotzdem richtig.
            match_rows.sort(key=lambda t: (str(t.get("source_date") or ""),
                                           float(t.get("added_at") or t.get("mtime") or 0)),
                            reverse=True)
            if match_rows:
                extra_sections.insert(0, ("match_", match["label"], match_rows))
        def upsert_track(bid: str, tr: dict, icon: str, cat: str, extra: dict) -> None:
            """EINE Track-Taste (Haupt- oder Zweittaste) mit derselben Generator-Logik: Titel/
            Abzeichen/Herkunft folgen dem Katalog, vom Nutzer gesetzte Kosmetik bleibt."""
            secondary = bool(extra)   # Zweittaste eines Sammel-Abschnitts → Urheber vor den Titel
            title, idle_title = track_titles(tr, with_artist=secondary)
            name = _artist_title(tr) if secondary else tr["title"]
            previous = pool_by_id.get(bid) or {}
            previous_image = previous.get(meta_prefix + "_cover", "")
            # Der vom Generator ZULETZT gesetzte Titel: aendert er sich (Abzeichen kommt/geht),
            # darf die Auffrischung greifen — vom Nutzer geaenderte Titel bleiben erhalten.
            prev_gen = previous.get(meta_prefix + "_gen_title") or {}
            old_generated: dict = {}
            if prev_gen and (prev_gen.get("title"), prev_gen.get("idle")) != (title, idle_title):
                old_generated = {"states": states(tr["id"], str(prev_gen.get("title") or ""), icon),
                                 # exakt die Form, die der Generator zuletzt schrieb (inkl. Artwork-Feld)
                                 "default": {"icon": icon, "title": str(prev_gen.get("idle") or ""),
                                             "color": "off", "image": previous_image}}
            # Der Tastenname (``label``) folgt dem Mediathek-Titel wie der Tastentext: der
            # zuletzt generierte Name wird ersetzt, ein vom Nutzer vergebener bleibt.
            prev_label = _generated_label(prev_gen, str(previous.get("label") or ""), badge_icon)
            if prev_label and prev_label != name:
                old_generated["label"] = prev_label
            # Altbestand (Tasten vor der Herkunftszeile, 17.09.2026): ein Ruhetext, der
            # erkennbar aus dem DATEINAMEN gebaut ist, stammt vom Generator — er folgt dem
            # Mediathek-Titel wie alle anderen (Musikseite M1, 25.09.2026).
            olds: list = [old_generated] if old_generated else []
            prev_default = previous.get("default")
            if _generated_stem_default(prev_default, Path(str(tr.get("file") or "")).stem,
                                       icon, previous_image, badge_icon) \
                    and prev_default != {"icon": icon, "title": idle_title, "color": "off",
                                         "image": previous_image}:
                olds.append({"default": dict(prev_default)})
            upsert({"id": bid, "label": name, "pool_cat": group, meta_prefix + "_track": tr["id"],
                    **extra,
                    "action": {"type": action_type, "mode": "toggle", "track": tr["id"], **B},
                    # Langdruck = Favoriten-Stern an/aus (Abschnitt „Favoriten" folgt beim naechsten Abgleich)
                    "long_action": {"type": action_type, "mode": "favorite", "track": tr["id"], **B},
                    "monitor": {"type": monitor_type, "track": tr["id"], **B},
                    "states": states(tr["id"], title, icon),
                    "default": {"icon": icon, "title": idle_title, "color": "off"}},
                   olds or None)
            # Artwork belongs to the shared button visual, consumed by every client.
            # Refresh our previous source image only; retain manually chosen imagery.
            button = next(b for b in self._buttons if b["id"] == bid)
            button[meta_prefix + "_gen_title"] = {"title": title, "idle": idle_title, "label": name}
            cover_image = tr.get("cover_url") or ""
            default = button.setdefault("default", {})
            if not default.get("image") or default.get("image") == previous_image:
                default["image"] = cover_image
            button[meta_prefix + "_cover"] = cover_image
            wanted.append((bid, cat))
        extra_cats: list[str] = []
        if search_rows:
            extra_cats.append(search_cat)
            wanted.extend(search_rows)
            n += len(search_rows)
        for sub, cat_label, rows in extra_sections:
            extra_cats.append(cat_label)
            for tr in rows:
                bid = prefix + sub + tr["id"]
                if bid in self._removed:
                    continue   # bewusst geloeschte Zweittaste bleibt weg (Codex R1 F03)
                upsert_track(bid, tr, "⭐" if sub == "fav_" else track_icon, cat_label,
                             {meta_prefix + "_section": sub.rstrip("_")})
                n += 1
        if match is not None and not match_rows:
            hint_id = prefix + "match_none"
            hint_title = match["empty_title"] + (f"\n{match['value']}" if match["value"] else "")
            hint_default = {"icon": "🎯", "title": hint_title, "color": "off"}
            prev_hint = (pool_by_id.get(hint_id) or {}).get(meta_prefix + "_match_gen")
            upsert({"id": hint_id, "label": match["empty_title"], "pool_cat": group,
                    meta_prefix + "_section": "match", meta_prefix + "_match_gen": hint_default,
                    "action": {"type": "none"}, "monitor": {"type": "none"},
                    "default": hint_default},
                   {"default": prev_hint} if prev_hint else None)
            wanted.append((hint_id, match["label"]))
            extra_cats.insert(0, match["label"])
            n += 1
        for sid in order:
            label = style_label(sid)
            cat = style_cat(sid)
            upsert({"id": prefix + "random_" + _slug(sid), "label": f"{pick_label}: {label}", "pool_cat": group, meta_prefix + "_style": sid,
                    "action": {"type": action_type, "mode": "random", "style": sid, "pick": category_pick, **B},
                    "monitor": {"type": monitor_type, "style": sid, **B},
                    "states": states(sid, f"{pick_label}\n{label}", pick_icon),
                    "default": {"icon": pick_icon, "title": f"{pick_label}\n{label}", "color": "off"}},
                   [{"label": f"{old_pick}: {label}", "states": states(sid, f"{old_pick}\n{label}", old_icon),
                     "default": {"icon": old_icon, "title": f"{old_pick}\n{label}", "color": "off"}}
                    for old_pick, old_icon in other_picks])
            wanted.append((prefix + "random_" + _slug(sid), cat))
            n += 1
            if deck_view == "newest_favorites":
                continue   # keine Track-Tasten je Stil: Deck = Neueste + Favoriten (+ Wuerfel)
            style_tracks = [x for x in tracks if x["style"] == sid]
            if shown_ids is not None:
                style_tracks = [x for x in style_tracks if x["id"] in shown_ids]
            # Neuzugang zuerst (Minutenraster der Aufnahme), innerhalb derselben Minute wie
            # bisher nach Dateizeit — so bleibt „Neuester" auch bei gleichzeitig kopierten
            # Dateien nachvollziehbar.
            for tr in sorted(style_tracks,
                             key=lambda x: (-int(float(x.get("added_at") or x.get("mtime") or 0) // 60),
                                            -float(x.get("mtime") or 0), x["rel"])):
                if prefix + tr["id"] in self._removed:
                    continue   # in der Kategorie-Liste abgewaehlt → keine Taste (Ordner bleibt Wahrheit)
                upsert_track(prefix + tr["id"], tr, track_icon, cat, {})
                n += 1
        # Aufraeumen: Tasten, die die Bibliothek nicht mehr hergibt (ohne Merken — kommt der
        # Track zurueck, kommt die Taste zurueck; bewusste Abwahl steht schon in _removed).
        keep = {bid for bid, _ in wanted}
        removed = [b["id"] for b in list(self._buttons)
                   if str(b.get("id") or "").startswith(prefix) and b["id"] not in keep]
        for bid in removed:
            self._pool_remove(bid, remember=False)
        # Deck: Abschnitte + Reihenfolge (fremde Items bleiben vorn, wo sie sind)
        if deck is not None:
            cats = extra_cats + [style_cat(s) for s in order]
            existing_cats = list(deck.get("categories") or [])
            # Bekommt ein Stil ein Icon, ein anderes oder keines mehr, wird sein Abschnitt an Ort
            # und Stelle umbenannt — die Reihenfolge des Decks bleibt, kein leerer Alt-Abschnitt.
            # Bisheriger Name = Abschnitt des Stil-Wuerfels in DIESEM Deck (Codex R2 F08), sonst
            # das blanke Label; einen Abschnitt, in dem fremde Tasten liegen, nie umbenennen.
            dice_style = {prefix + "random_" + _slug(s): s for s in styles}
            prev_cat = {dice_style[str(it.get("button") or "")]: str(it.get("category") or "")
                        for it in deck["items"] if str(it.get("button") or "") in dice_style}
            foreign_cats = {str(it.get("category") or "") for it in deck["items"]
                            if not str(it.get("button") or "").startswith(prefix)}
            renamed: dict[str, str] = {}
            for s in styles:
                new_name = style_cat(s)
                for old_name in dict.fromkeys([prev_cat.get(s) or "", style_label(s)]):
                    if (old_name and old_name != new_name and old_name in existing_cats
                            and new_name not in existing_cats and old_name not in foreign_cats):
                        existing_cats[existing_cats.index(old_name)] = new_name
                        renamed[old_name] = new_name
                        break
            if jb.config().get("sections_follow_library"):
                # Opt-in (Richard 06.10.2026, TTS-Box): die Mediathek bestimmt die Reihenfolge
                # der Abschnitte — Sammel-Abschnitte zuerst, dann die Stile in Katalogordnung;
                # fremde Abschnitte des Decks bleiben dahinter, wo sie sind.
                deck["categories"] = cats + [c for c in existing_cats if c not in cats]
            else:
                # Category order belongs to the deck template. A library refresh only
                # appends new sections; it must not undo the user's arrangement.
                deck["categories"] = existing_cats + [c for c in cats if c not in existing_cats]
            if match is not None:
                # Der Sammel-Abschnitt „passend" steht immer ganz vorn (Richard 21.10.2026:
                # „im Kern immer nur passende Videos, das neueste zuvorderst").
                deck["categories"] = [match["label"]] + [c for c in deck["categories"]
                                                         if c != match["label"]]
            def _ours(it) -> bool:
                return str(it.get("button") or "").startswith(prefix)
            # Abschnitt jedes bisherigen Platzes VOR dem Umsetzen merken (die alten Items werden
            # unten wiederverwendet und bekommen ihren neuen Abschnitt); umbenannte Abschnitte
            # zaehlen unter neuem Namen.
            prior = [(it, _ours(it), renamed.get(str(it.get("category") or ""), str(it.get("category") or "")))
                     for it in deck["items"]]
            old_items = {it["button"]: it for it in deck["items"] if it["button"] in keep}
            jb_items = []
            for bid, cat in wanted:
                it = old_items.get(bid) or {"button": bid, "style": {}, "hidden": False,
                                            **({"w": 2} if bid == prefix + "find_input" else {})}
                it["category"] = cat
                # Placement is local to this deck template. Another deck may place
                # the very same pool button in its grid, toolbar or another category.
                placement = ("toolbar" if bid in root_ids else "category" if bid.startswith(prefix + "random_")
                             else "grid")
                it.setdefault("style", {}).setdefault("placement", placement)
                if placement != "grid":
                    it["style"].setdefault("label", "off")
                jb_items.append(it)
            # Stabil einfuegen (Codex 1c F10, je Abschnitt seit Codex R4 F09): die eigenen Tasten
            # fuellen die PLAETZE, die diese Mediathek im SELBEN Abschnitt schon belegte, in
            # Zielreihenfolge; fremde Tasten bleiben, wo sie sind. Teilen sich zwei Mediatheken
            # einen Abschnitt (z. B. „⭐ Favoriten" auf dem TTS-Deck), springen ihre Tasten so weder
            # bei abwechselnden Abgleichen noch bei mehr/weniger Tasten in einem ANDEREN Abschnitt
            # (z. B. mehr Suchplaetze). Ueberzaehlige Tasten eines Abschnitts kommen direkt hinter
            # die letzte eigene Taste dieses Abschnitts, ohne eigene dort ans Ende (Erstabgleich =
            # wie bisher: fremde zuerst, dann eigene).
            queues: dict[str, list] = {}
            for it in jb_items:
                queues.setdefault(str(it.get("category") or ""), []).append(it)
            # Liegt im Abschnitt noch keine eigene Taste (z. B. letzter TTS-Stern entfernt und wieder
            # gesetzt), kommt der Block vor die erste Taste einer SPAETER angemeldeten Mediathek —
            # dieselbe Folge wie nach einem Neustart, wo die Mediatheken in Anmeldereihenfolge
            # ableiten (Codex R5 F12).
            my_rank = self._library_rank(prefix)
            merged, placed = [], set()
            for it, ours, cat in prior:
                if not ours:
                    merged.append(it)
                elif queues.get(cat):
                    nxt = queues[cat].pop(0)
                    merged.append(nxt)
                    placed.add(id(nxt))
            for it in jb_items:
                if id(it) in placed:
                    continue
                cat = str(it.get("category") or "")
                at = next((i for i in range(len(merged) - 1, -1, -1)
                           if id(merged[i]) in placed and str(merged[i].get("category") or "") == cat), None)
                if at is not None:
                    merged.insert(at + 1, it)
                else:
                    later = None
                    if my_rank is not None:
                        later = next((i for i, m in enumerate(merged)
                                      if str(m.get("category") or "") == cat and not _ours(m)
                                      and self._library_rank(str(m.get("button") or "")) is not None
                                      and self._library_rank(str(m.get("button") or "")) > my_rank), None)
                    if later is None:
                        merged.append(it)
                    else:
                        merged.insert(later, it)
                placed.add(id(it))
            deck["items"] = merged
            # Die fruehere Schein-Ablage nach Mediathek-Namen (``group``) und jeder Abschnitt, in dem
            # bisher Stop/„Alle Titel laden" lagen, fallen weg, sobald nichts mehr darin liegt — auch
            # wenn die Mediathek inzwischen anders heisst (Codex R5 F11: „🎸 Audio-Show" → „🎵 Jukebox").
            # Von Hand dorthin gezogene Tasten halten den Abschnitt (Richard 07.12.).
            former_root = {cat for it, ours, cat in prior if ours and str(it.get("button") or "") in root_ids}
            gone = {c for c in former_root | {group} if c and c not in cats}
            used_now = {str(it.get("category") or "") for it in deck["items"]}
            deck["categories"] = [c for c in deck["categories"] if c not in gone or c in used_now]
            if shown_ids is not None:
                # Kategorien dieser Mediathek ohne Treffer verschwinden vom Deck (Richard
                # 29.10.2026); fremde Abschnitte und die Sammel-Abschnitte bleiben.
                used = {it.get("category") for it in deck["items"]}
                mine_cats = ({style_label(s) for s in styles} | {style_label(s) for s in present}
                             | {style_cat(s) for s in styles} | {style_cat(s) for s in present})
                deck["categories"] = [c for c in deck["categories"] if c not in mine_cats or c in used]
            self._order_collection_sections(deck)
        self._mark_derived(prefix)
        self._save(); self._schedule_recompute(); self._publish_cfg()
        return {"ok": True, "buttons": n, "removed": len(removed), "styles": order, "deck": deck_id or None}

    # Rollen der Sammel-Abschnitte in Deck-Reihenfolge (Richard 03.11.2026: „Neueste zuoberst,
    # dann Favoriten“). Ein Deck darf eine eigene Folge tragen (``deck.section_order``).
    SECTION_ORDER_DEFAULT = ("match", "new", "fav")

    def _section_roles(self, deck: dict) -> list[str]:
        order = deck.get("section_order")
        return [str(r) for r in order] if isinstance(order, list) else list(self.SECTION_ORDER_DEFAULT)

    def _collection_section_roles(self, deck: dict) -> dict[str, str]:
        """Abschnitt -> Rolle (match/new/fav) der Sammel-Abschnitte eines Decks, aus ihren Tasten."""
        roles = self._section_roles(deck)
        by_id = {b.get("id"): b for b in self._buttons}
        role_of: dict[str, str] = {}
        for it in deck.get("items") or []:
            cat = str(it.get("category") or "")
            if not cat or cat in role_of:
                continue
            btn = by_id.get(it.get("button")) or {}
            role = next((str(v) for k, v in btn.items() if k.endswith("_section") and v), "")
            if role in roles:
                role_of[cat] = role
        return role_of

    def _order_collection_sections(self, deck: dict) -> None:
        """Sammel-Abschnitte ALLER Mediatheken eines Decks nach Rolle vorn ordnen — nach jedem
        Abgleich, egal welche Mediathek zuletzt lief (Codex R4 F15: zwei Mediatheken im
        Nipples-Deck). Rolle eines Abschnitts = ``<meta>_section`` seiner Tasten (match/new/fav);
        alle anderen Abschnitte behalten ihre Reihenfolge dahinter."""
        roles = self._section_roles(deck)
        role_of = self._collection_section_roles(deck)
        cats = list(deck.get("categories") or [])
        mine = [c for c in cats if c in role_of]
        if not mine:
            return
        # Der Block steht, wo der erste Sammel-Abschnitt stand (Gruppen-/Werkzeug-Abschnitte davor
        # bleiben davor); innerhalb: Rolle, dann bisherige Reihenfolge.
        at = cats.index(mine[0])
        block = sorted(mine, key=lambda c: (roles.index(role_of[c]), cats.index(c)))
        rest = [c for c in cats if c not in role_of]
        head = [c for c in rest if cats.index(c) < at]
        deck["categories"] = head + block + [c for c in rest if c not in head]

    def replace_generated_page(self, deck_id: str, prefix: str, entries: list, *,
                               pool_cat: str = "", categories: Optional[list] = None) -> dict:
        """Generierte Tasten EINER Seite als zusammenhaengenden Stand austauschen.

        Fuer Hosts, die eine Seite aus Live-Daten statt aus einem Ordner erzeugen. Der Kern
        kennt den Inhalt nicht: ``entries`` = ``[{button, category, placement?}]`` in
        Zielreihenfolge; jede ``button.id`` muss mit ``prefix`` beginnen und darf nur einmal
        vorkommen. Pool-Tasten mit ``prefix``, die nicht mehr vorkommen, verschwinden ohne
        Merken (sie duerfen wiederkommen). Auf ``deck_id`` stehen danach zuerst die fremden
        Items unveraendert, dann die generierten in der gegebenen Reihenfolge. Abschnitte:
        ``categories`` in dieser Reihenfolge, danach noch benutzte fremde Abschnitte.
        Gespeichert und veroeffentlicht wird EINMAL — keine Zwischenstaende."""
        deck = self._deck(deck_id)
        if deck is None:
            return {"ok": False, "reason": "unknown_deck"}
        prefix = str(prefix or "")
        if not prefix:
            return {"ok": False, "reason": "prefix_required"}
        clean: list[tuple[dict, str, str]] = []
        seen: set[str] = set()
        for e in entries or []:
            btn = (e or {}).get("button") or {}
            bid = str(btn.get("id") or "")
            if not bid.startswith(prefix) or bid in seen:
                return {"ok": False, "reason": f"invalid_or_duplicate_id:{bid}"}
            seen.add(bid)
            btn = json.loads(json.dumps(btn))
            for f in ("deck", "group", "style"):
                btn.pop(f, None)
            if pool_cat:
                btn["pool_cat"] = pool_cat
            placement = str((e or {}).get("placement") or "grid")
            clean.append((btn, str((e or {}).get("category") or ""), placement))
        removed = [b["id"] for b in list(self._buttons)
                   if str(b.get("id") or "").startswith(prefix) and b["id"] not in seen]
        for bid in removed:
            self._pool_remove(bid, remember=False)
        by_id = {b.get("id"): i for i, b in enumerate(self._buttons)}
        for btn, _, _ in clean:
            i = by_id.get(btn["id"])
            if i is None:
                self._buttons.append(btn)
            else:
                self._buttons[i] = btn
            self._removed.discard(btn["id"])
            self._resolved.pop(btn["id"], None)
            self._poll_cache.pop(btn["id"], None)
            self._last_eval.pop(btn["id"], None)
        if pool_cat and pool_cat not in self._pool_categories:
            self._pool_categories.append(pool_cat)
        others = [it for it in deck["items"] if not str(it.get("button") or "").startswith(prefix)]
        generated = []
        for btn, cat, placement in clean:
            style = {"placement": placement}
            if placement != "grid":
                style["label"] = "off"
            generated.append({"button": btn["id"], "category": cat, "style": style, "hidden": False})
        deck["items"] = others + generated
        wanted_cats = [str(c) for c in (categories or []) if str(c or "").strip()]
        used_by_others = [it.get("category") for it in others if it.get("category")]
        deck["categories"] = wanted_cats + [c for c in deck.get("categories") or []
                                            if c not in wanted_cats and c in used_by_others]
        self._mark_derived(prefix)
        self._save(); self._schedule_recompute(); self._publish_cfg()
        return {"ok": True, "buttons": len(clean), "removed": len(removed), "deck": deck_id}

    def _library_rank(self, button_id: str) -> Optional[int]:
        """Anmeldeposition der Mediathek, der ``button_id`` gehoert (laengster passender Praefix),
        sonst ``None`` — handgebaute Tasten und fremde Erzeuger haben keinen Rang."""
        best, rank = "", None
        for i, entry in enumerate(self._libraries.values()):
            p = str(entry.get("prefix") or "")
            if p and button_id.startswith(p) and len(p) > len(best):
                best, rank = p, i
        return rank

    def register_library(self, key: str, get_instance, populate, *, prefix: str = "jb_",
                         meta_prefix: str = "_jukebox", action_type: str = "",
                         monitor_type: str = "", fallback_label: str = "",
                         fallback_icon: str = "🎵", description: str = "",
                         picks: "Optional[Sequence[str]]" = None, plugin: str = "",
                         integration: bool = True, bind: "Optional[dict]" = None,
                         plugin_label: str = "", plugin_icon: str = "",
                         field_help: "Optional[dict]" = None) -> None:
        """Mediathek beim Ordnerwaechter anmelden. ``get_instance()`` liefert die Instanz
        (``deckcore.jukebox.Jukebox`` oder kompatibel), ``populate(deck_id)`` leitet die
        Tasten ab (typisch ein ``functools.partial`` auf ``populate_library``); ``prefix``/
        ``meta_prefix`` muessen zu diesem populate passen (Abgleich Pool <-> Ordner). Erneute
        Anmeldung ersetzt; laeuft der Service schon, startet der Waechter sofort.

        Die Anmeldung macht die Mediathek zugleich zum BESITZER ihrer Tasten (``prefix`` →
        Besitzer-Registry; sie liegen damit in ihrer eigenen Pool-Kategorie statt unter
        „Custom Buttons") und — sobald ``action_type`` gegeben ist — zu einer eigenen
        Integration im Kategorien-Tab (Liste der Titel je Stil, abwaehlbar; Label/Emoji aus der
        ``config.json`` der Mediathek, ``fallback_*`` nur ohne Config-Werte).

        ``picks``: Auswahlarten, die der Kategorie-Wuerfel dieser Mediathek kann (Karte bietet
        genau diese an, Codex R4 F05). Ohne Angabe die der deckcore-Jukebox (``jukebox.PICKS``);
        ein Host mit eigener Auswahl (z. B. ``rotate``) nennt seine vollstaendige Liste.

        ``plugin``: Art eines Plugin-Buttons (z. B. ``jukebox``). Die Mediathek ist dann eine
        Instanz dieser Art: ein Button vom Typ ``plugin_page`` oeffnet ihre Seite, ihre
        Einstellungen stehen am Button (``plugin_settings``), und ihre Seite lebt nur im Speicher,
        sobald die Instanz-Config ein ``page`` traegt (Strang deck-plugins-20261207-01).

        ``integration=False``: keine Integration im Kategorien-Tab (angelegte Instanzen teilen die
        Aktion ihrer Art; die Einstellungen stehen am Plugin-Button). ``bind``: Felder, die jede
        Aktion/jeder Monitor der Mediathek traegt, damit der Handler der Art die Instanz findet.

        ``plugin_label``/``plugin_icon``: Anzeigename der Art im Typ-Auswahlfeld, wenn er nicht der
        Name der Mediathek ist (z. B. Art „Nipples" mit den Quellen TTS und Clips). Mehrere
        Mediatheken derselben Art mit derselben ``deck_id`` sind EINE Seite mit mehreren Quellen:
        die zuerst angemeldete besitzt Seite, Design und Abschnittsfolge, die weiteren sind Quellen
        mit eigenen Einstellungen (Modell 1, Codex R1 F02). ``field_help``: Hinweis je Feld der
        Einstellungen (Feld-ID -> Text), z. B. eine Betriebsgrenze der Quelle (Codex R12)."""
        entry = self._libraries.get(key) or {}
        if picks:
            pick_list = tuple(dict.fromkeys(str(p).strip().lower() for p in picks if str(p).strip()))
        else:
            from . import jukebox as _jb
            pick_list = tuple(_jb.PICKS)
        task = entry.get("task")
        self._libraries[key] = {"get": get_instance, "populate": populate, "sig": None, "task": task,
                                "on_change": self.__dict__.get("_library_hooks", {}).get(key),
                                "prefix": str(prefix), "meta_prefix": str(meta_prefix),
                                "action_type": str(action_type or ""), "monitor_type": str(monitor_type or ""),
                                "fallback_label": str(fallback_label or key), "fallback_icon": str(fallback_icon or "🎵"),
                                "description": str(description or ""), "picks": pick_list,
                                "plugin": str(plugin or "").strip(), "bind": dict(bind or {}),
                                "plugin_label": str(plugin_label or "").strip(),
                                "plugin_icon": str(plugin_icon or "").strip(),
                                "field_help": {str(k): str(v) for k, v in (field_help or {}).items() if v}}
        self.register_generated_prefix(str(prefix), key)
        self._pass_scan_gate(self._libraries[key])
        if action_type and integration:
            self._register_library_integration(key)
        if self._libraries[key]["plugin"]:
            self._ensure_plugin_page(key)
        if self._watchers_started and self._loop is not None and (task is None or task.done()):
            # Anmeldung aus einem Worker-Thread (Editor legt eine Instanz an): Task im Loop anlegen.
            if self._in_loop_thread():
                self._start_library_watch(key)
            else:
                self._loop.call_soon_threadsafe(self._start_library_watch, key)

    def _start_library_watch(self, key: str) -> None:
        """Ordnerwaechter einer Mediathek starten (im Loop-Thread)."""
        entry = self._libraries.get(key)
        if entry is None or not self._watchers_started:
            return
        t = entry.get("task")
        if t is None or t.done():
            entry["task"] = asyncio.create_task(self._library_watch_loop(key))

    def _in_loop_thread(self) -> bool:
        try:
            return asyncio.get_running_loop() is self._loop
        except RuntimeError:
            return False

    # ── Weitere Plugin-Instanzen (Strang deck-plugins-20261207-01, Bauabschnitt 2, Modell 6) ─────
    # Ein Plugin-Button kann eine NEUE Instanz seiner Art bekommen (z. B. eine zweite Jukebox auf
    # einem anderen Ordner). Die Instanz hat eine stabile Kennung; daran haengen Laufzeitordner,
    # Seite, Tastenpraefix, Suche, Monitor und Cover-Route. Die Datensaetze stehen in
    # ``runtime/plugin_instances.json``; die Werte der Instanz in ihrer eigenen ``config.json``.
    PLUGIN_INSTANCES_FILE = "plugin_instances.json"

    def register_plugin_kind(self, kind: str, *, build, action_type: str, monitor_type: str,
                             label: str = "", icon: str = "🧩", prefix_base: str = "",
                             inherit: Sequence[str] = ()) -> None:
        """Plugin-Art, von der weitere Instanzen angelegt werden koennen. ``build(rec)`` baut die
        Mediathek einer Instanz aus ihrem Datensatz (``id``, ``subdir``, ``cover_route`` …) und
        liefert sie; anmelden (Seite, Tasten, Waechter) macht der Kern. ``action_type``/
        ``monitor_type`` = die Handler der Art; sie finden die Instanz ueber ``library`` in der
        Aktion. ``inherit``: Config-Felder, die eine neue Instanz von der ersten ihrer Art
        uebernimmt (Technik wie Geraet und Player)."""
        k = str(kind or "").strip()
        if not k:
            return
        self._plugin_kinds[k] = {"build": build, "action_type": str(action_type), "monitor_type": str(monitor_type),
                                 "label": str(label or k), "icon": str(icon or "🧩"),
                                 "prefix_base": str(prefix_base or (k[:2] + "i")),
                                 "inherit": tuple(str(x) for x in inherit)}

    def add_plugin_instance_listener(self, fn) -> None:
        """``fn(event, key, lib)`` mit ``event`` = ``created``/``removed``. Schon laufende Instanzen
        werden sofort als ``created`` gemeldet; die Reihenfolge von Host und Start ist egal."""
        self._plugin_instance_listeners.append(fn)
        for key in list(self._plugin_instances):
            entry = self._libraries.get(key)
            if entry is not None:
                self._emit_plugin_instance("created", key, entry["get"](), only=fn)

    def _emit_plugin_instance(self, event: str, key: str, lib, only=None) -> None:
        for fn in ([only] if only else list(self._plugin_instance_listeners)):
            try:
                fn(event, key, lib)
            except Exception as e:  # noqa: BLE001 - ein Zuhoerer bremst die Instanz nie
                log.warning("Plugin-Instanz-Zuhoerer %s %s: %s", event, key, e)

    def _plugin_instances_path(self) -> Path:
        return self._runtime / self.PLUGIN_INSTANCES_FILE

    def _load_plugin_instance_records(self) -> "Optional[list[dict]]":
        """Datensaetze aus der Datei; None = Datei da, aber unlesbar (dann wird nie geschrieben)."""
        p = self._plugin_instances_path()
        if not p.exists():
            return []
        try:
            raw = json.loads(p.read_text(encoding="utf-8-sig"))
        except Exception as e:  # noqa: BLE001
            log.error("%s unlesbar — weitere Instanzen bleiben aus, Datei unberuehrt: %s", p.name, e)
            return None
        return [dict(r) for r in (raw.get("instances") or [])
                if isinstance(r, dict) and r.get("id") and r.get("plugin")]

    def _save_plugin_instance_records(self) -> bool:
        """Stand im Speicher atomar schreiben. Scheitert es, bleibt ``_plugin_instances_dirty`` stehen:
        der naechste Abgleich schreibt erneut (F15), der Neustart gleicht mit den Oeffnern ab."""
        if getattr(self, "_plugin_instances_unreadable", False):
            return False
        ok = self._write_plugin_instance_records()
        self._plugin_instances_dirty = not ok
        return ok

    def _write_plugin_instance_records(self) -> bool:
        p = self._plugin_instances_path()
        doc = {"instances": [dict(r) for r in self._plugin_instances.values()]}
        try:
            self._runtime.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(p.name + ".tmp")
            tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(p)
            return True
        except Exception as e:  # noqa: BLE001
            log.error("%s nicht geschrieben: %s", p.name, e)
            return False

    def _restore_plugin_instances(self) -> None:
        """Beim Start: jede gespeicherte Instanz bauen und anmelden — vor der Seitenableitung."""
        recs = self._load_plugin_instance_records()
        if recs is None:
            self._plugin_instances_unreadable = True
            return
        # Abgleich mit den gespeicherten Oeffnern (F15, Codex R8): Hat ein Button die Instanz,
        # ist sie gebunden, auch wenn das Binden vorher nicht geschrieben wurde. Ohne Oeffner
        # kommt sie nicht wieder: ein gebundener Datensatz hat seinen letzten Button verloren
        # (Ende nicht geschrieben), ein ungebundener ist ein Entwurf aus einer frueheren Sitzung.
        # Bei unlesbarer Button-Datei bleibt der Abgleich aus (alles kommt wie gespeichert).
        reconcile = not getattr(self, "_buttons_unreadable", False)
        changed = False
        for rec in recs:
            if rec["id"] in self._libraries:
                continue
            if reconcile:
                refs = self._plugin_instance_refs(rec["id"])
                if not refs:
                    log.info("Plugin-Instanz %s ohne Oeffner (%s): nicht wieder angemeldet", rec["id"],
                             "Ende nachgeholt" if rec.get("bound") else "Entwurf verworfen")
                    changed = True
                    continue
                if not rec.get("bound"):
                    rec["bound"] = True
                    changed = True
            self._spawn_plugin_instance(rec)
        if changed and not self._save_plugin_instance_records():
            log.error("Plugin-Instanzen: Abgleich nach dem Start nicht geschrieben (naechster Start gleicht erneut ab)")

    def _spawn_plugin_instance(self, rec: dict, seed: "Optional[dict]" = None,
                               seed_replace: bool = False) -> "tuple[bool, str]":
        """Mediathek einer Instanz bauen, bei ``seed`` ihre erste Config schreiben, dann anmelden.
        Ein Datensatz, dessen Art (noch) fehlt, bleibt gespeichert und wird nicht angemeldet."""
        key = str(rec["id"])
        spec = self._plugin_kinds.get(str(rec.get("plugin") or ""))
        if spec is None:
            self._plugin_instances[key] = dict(rec)
            log.warning("Plugin-Instanz %s: Art %s nicht angemeldet", key, rec.get("plugin"))
            return False, "unknown_kind"
        try:
            lib = spec["build"](dict(rec, cover_route=f"/api/streamdeck/library/{key}/cover"))
        except Exception as e:  # noqa: BLE001
            self._plugin_instances[key] = dict(rec)
            log.warning("Plugin-Instanz %s nicht gebaut: %s", key, e)
            return False, "build_failed"
        if seed is not None and not (self._plugin_replace_config(lib, seed) if seed_replace
                                     else self._plugin_write_config(lib, **seed)):
            return False, "config_not_written"
        self._plugin_instances[key] = dict(rec)
        prefix, meta_prefix = str(rec["prefix"]), str(rec["meta_prefix"])
        self._retired_prefixes.discard(prefix)
        bind = {"library": key}
        populate = functools.partial(self.populate_library, lib, group=str(rec.get("label") or spec["label"]),
                                     prefix=prefix, action_type=spec["action_type"],
                                     monitor_type=spec["monitor_type"], meta_prefix=meta_prefix,
                                     track_icon=spec["icon"], bind=bind)
        self.register_library(key, lambda: lib, populate, prefix=prefix, meta_prefix=meta_prefix,
                              action_type=spec["action_type"], monitor_type=spec["monitor_type"],
                              fallback_label=str(rec.get("label") or spec["label"]),
                              fallback_icon=spec["icon"], plugin=str(rec["plugin"]),
                              integration=False, bind=bind)
        self._emit_plugin_instance("created", key, lib)
        return True, ""

    def create_plugin_instance(self, kind: str, *, label: str = "", library_dir: str = "") -> dict:
        """Neue Instanz einer Plugin-Art anlegen (Editor: „Neue Instanz" am Plugin-Button). Sie
        bekommt eine eigene Seite ohne Abschnitte; ``library_dir`` ist optional (sonst am Button
        waehlen). Bis ein gespeicherter Button sie oeffnet, gilt sie als ungebunden."""
        k = str(kind or "").strip()
        spec = self._plugin_kinds.get(k)
        if spec is None:
            return {"ok": False, "reason": "unknown_kind"}
        if getattr(self, "_plugin_instances_unreadable", False):
            return {"ok": False, "reason": "instances_unreadable"}
        library_dir = str(library_dir or "").strip()
        if library_dir and not Path(library_dir).is_dir():
            return {"ok": False, "reason": "library_dir_missing"}
        while True:
            tag = secrets.token_hex(3)
            key = f"{k}_{tag}"
            if key not in self._libraries and key not in self._plugin_instances:
                break
        n = len(self._plugin_libs(k)) + 1
        label = str(label or "").strip() or f"{spec['label']} {n}"
        rec = {"id": key, "plugin": k, "subdir": key, "prefix": f"{spec['prefix_base']}{tag}_",
               "meta_prefix": f"_{key}", "label": label, "bound": False, "created": int(time.time())}
        did = f"plugin_{key}"
        seed = {"label": label, "icon": spec["icon"], "deck_id": did, "library_dir": library_dir,
                "page": {"label": "", "icon": "", "layout": {}, "categories": [],
                         "mode": self.PLUGIN_PAGE_MODE_DEFAULT, "close_on_action": True}}
        first = next(iter(self._plugin_libs(k)), "")
        if first:
            try:
                pcfg = self._libraries[first]["get"]().config() or {}
            except Exception:  # noqa: BLE001
                pcfg = {}
            seed.update({f: pcfg[f] for f in spec["inherit"] if f in pcfg})
        with self._library_mutation_lock:
            ok, reason = self._spawn_plugin_instance(rec, seed=seed)
            if not ok:
                self._plugin_instances.pop(key, None)
                return {"ok": False, "reason": reason}
            if not self._save_plugin_instance_records():
                self._retire_plugin_instance(key)
                self._plugin_instances.pop(key, None)
                return {"ok": False, "reason": "instances_not_written"}
        entry = self._libraries[key]
        try:
            self._library_populate(entry, did, rescan=True)
        except Exception as e:  # noqa: BLE001 - Instanz steht, nur die Tasten hinken
            log.warning("Neue Instanz %s: erster Abgleich fehlgeschlagen: %s", key, e)
        self._save(); self._schedule_recompute(); self._publish_cfg()
        log.info("Plugin-Instanz angelegt: %s (%s, Ordner %s)", key, k, library_dir or "-")
        return {"ok": True, "key": key, "deck": did, "label": label}

    def _plugin_instance_refs(self, key: str) -> list:
        return [b.get("id") for b in self._buttons for k in ("action", "long_action")
                if isinstance(b.get(k), dict) and b[k].get("type") == "plugin_page"
                and str(b[k].get("instance") or "") == str(key)]

    def _retire_plugin_instance(self, key: str) -> "tuple[Any, int]":
        """Instanz abmelden: Waechter beenden, Player stoppen, Seite und erzeugte Tasten entfernen.
        Laufzeitordner und Medien bleiben auf der Platte. Rueckgabe = (Mediathek, entfernte Tasten)."""
        entry = self._libraries.pop(str(key), None)
        self._connections.pop(str(key), None)
        if entry is None:
            return None, 0
        lib = entry["get"]()
        t = entry.get("task")
        if t is not None and not t.done():
            if self._in_loop_thread() or self._loop is None:
                t.cancel()
            else:
                self._loop.call_soon_threadsafe(t.cancel)
        try:
            # close(): stoppt UND sperrt weitere Starts, auch einen schon angenommenen Druck (F03).
            (getattr(lib, "close", None) or lib.stop)()
        except Exception as e:  # noqa: BLE001
            log.warning("Plugin-Instanz %s: Stopp fehlgeschlagen: %s", key, e)
        prefix = str(entry.get("prefix") or "")
        gone = [b.get("id") for b in self._buttons if prefix and str(b.get("id") or "").startswith(prefix)]
        for bid in gone:
            self._pool_remove(bid, remember=False)
        for did, owner in list(self._plugin_page_ids.items()):
            if owner == str(key):
                self._plugin_page_ids.pop(did, None)
                deck = self._deck(did)
                if deck is not None and deck.get("plugin") == str(key):
                    self._decks.remove(deck)
        if prefix:
            self._retired_prefixes.add(prefix)
            self._generated_prefixes.pop(prefix, None)
            self._owner_prefixes.pop(prefix, None)
            self._derived_prefixes.discard(prefix)
            self._library_search.pop(prefix, None)
            self._library_view_override.pop(prefix, None)
        return lib, len(gone)

    def remove_plugin_instance(self, key: str, *, force: bool = False) -> dict:
        """Angelegte Instanz beenden. Solange ein Button sie oeffnet, nur mit ``force``. Die erste
        Instanz einer Art (vom Host angemeldet) ist keine angelegte und bleibt."""
        key = str(key or "")
        if key not in self._plugin_instances:
            return {"ok": False, "reason": "unknown_instance"}
        refs = self._plugin_instance_refs(key)
        if refs and not force:
            return {"ok": False, "reason": "in_use", "buttons": refs}
        with self._library_mutation_lock:
            lib, n = self._retire_plugin_instance(key)
            self._plugin_instances.pop(key, None)
            written = self._save_plugin_instance_records()
        self._emit_plugin_instance("removed", key, lib)
        self._save(); self._schedule_recompute(); self._publish_cfg()
        log.info("Plugin-Instanz beendet: %s (%d Tasten entfernt)", key, n)
        if not written:
            # F15 (Codex R8): nicht still ok. Die Instanz ist beendet (der Button ist weg, sie soll
            # nicht weiterspielen); nur die Datensatzdatei hinkt. Der naechste Abgleich schreibt
            # erneut, und der Neustart meldet eine Instanz ohne Oeffner ohnehin nicht wieder an.
            log.error("Plugin-Instanz %s beendet, Datensatzdatei aber nicht geschrieben", key)
            return {"ok": True, "key": key, "removed_buttons": n, "written": False,
                    "warning": "instances_not_written"}
        return {"ok": True, "key": key, "removed_buttons": n, "written": True}

    def _reap_plugin_instances(self) -> list:
        """Nach einer Button-Aenderung: Instanzen, die ein Button oeffnet, gelten als gebunden; eine
        gebundene Instanz ohne oeffnenden Button (letzter Button geloescht oder umgebunden) endet."""
        newly, reaped, failed = [], [], []
        for key, rec in list(self._plugin_instances.items()):
            refs = self._plugin_instance_refs(key)
            if refs and not rec.get("bound"):
                rec["bound"] = True          # Wahrheit = gespeicherter Oeffner (Button-Datei)
                newly.append(key)
            elif not refs and rec.get("bound") and key in self._libraries                     and not getattr(self, "_buttons_unreadable", False):
                # Bei unlesbarer Button-Datei (Ersatzstand im Speicher) fehlt der Oeffner nur scheinbar:
                # dann endet nichts (Codex R9 F15).
                reaped.append(key)
        if newly or getattr(self, "_plugin_instances_dirty", False):
            # F15 (Codex R8): Ergebnis auswerten. Scheitert es, meldet die Button-Aenderung den
            # Fehler, und jede weitere versucht es erneut; der Neustart bindet ueber den Oeffner.
            if not self._save_plugin_instance_records():
                log.error("Plugin-Instanzen: Datensatzdatei nicht geschrieben (Bindung %s)", ", ".join(newly) or "-")
                failed.extend({"key": k, "reason": "bind_not_written"} for k in newly)
        for key in reaped:
            res = self.remove_plugin_instance(key)
            if not res.get("ok") or res.get("written") is False:
                failed.append({"key": key, "reason": res.get("warning") or res.get("reason") or "remove_failed"})
        self._plugin_instance_failures = failed
        return reaped

    def _build_jukebox_instance(self, rec: dict):
        """Weitere Instanz der Art ``jukebox``: dieselbe deckcore-Jukebox, eigener Laufzeitordner."""
        from . import jukebox as _jb
        from . import mediaplayer as _mp

        def _resolve(p):
            return _mp.resolve_mpv(p or (self._mediaplayer_cfg() or {}).get("mpv_path") or None)

        return _jb.Jukebox(self._runtime, mpv_resolver=_resolve, run_actions=self._jukebox_run_actions,
                           publish=self.bus.publish, subdir=str(rec["subdir"]),
                           cover_route=str(rec.get("cover_route") or ""))

    def library_cover(self, key: str, track_id: str):
        """Cover-Datei eines Titels einer angemeldeten Mediathek (Route je Instanz), sonst None."""
        entry = self._libraries.get(str(key or ""))
        if entry is None:
            return None
        cover = getattr(entry["get"](), "cover", None)
        return cover(track_id) if callable(cover) else None

    def libraries(self) -> dict[str, dict]:
        """Registrierte Mediatheken ``{key: entry}`` (Registry-Sicht fuer Hosts, read-only)."""
        return dict(self._libraries)

    def set_library_hook(self, key: str, hook) -> bool:
        """Host-Haken ``hook(lib) -> bool`` fuer eine Mediathek: laeuft im Ordnerwaechter bei jeder
        Aenderung VOR dem Tasten-Abgleich (auch beim ersten Takt nach dem Start). ``True`` = der
        Haken hat selbst etwas geaendert; der Abgleich folgt im naechsten Takt."""
        self.__dict__.setdefault("_library_hooks", {})[key] = hook   # auch vor der Anmeldung
        entry = self._libraries.get(key)
        if entry is not None:
            entry["on_change"] = hook
        return entry is not None

    @property
    def _library_mutation_lock(self) -> threading.RLock:
        lock = self.__dict__.get("_lib_mut_lock")
        if lock is None:
            lock = self.__dict__.setdefault("_lib_mut_lock", threading.RLock())
        return lock

    def rename_library_track(self, key: str, old_tid: str, new_tid: str, *, mutate=None) -> dict:
        """Kennung eines Mediathek-Tracks hat sich geaendert (Umzug in einen anderen Ordner):
        die Taste ``<prefix><alt>`` wird zu ``<prefix><neu>`` — Kosmetik, Pool-Platz und JEDE
        Deck-Platzierung bleiben. ``mutate()`` (optional) ist der Umzug selbst; er laeuft unter
        derselben Sperre wie der Ordnerwaechter, damit dieser nie den halben Zustand sieht
        (Taste weg, weil der Track „fehlt"). Liefert das Ergebnis von ``mutate`` bzw. ok."""
        entry = self._libraries.get(key)
        if not entry:
            return {"ok": False, "reason": f"Mediathek unbekannt: {key}"}
        prefix, meta = str(entry.get("prefix") or ""), str(entry.get("meta_prefix") or "")
        with self._library_mutation_lock:
            res = mutate() if mutate else {"ok": True, "old_id": old_tid, "new_id": new_tid}
            if not isinstance(res, dict) or not res.get("ok"):
                return res
            old_tid, new_tid = str(res.get("old_id") or old_tid), str(res.get("new_id") or new_tid)
            moved = self._rename_library_button(prefix, meta, old_tid, new_tid)
            if moved:
                self._save()
            res = dict(res, buttons_renamed=moved)
        return res

    def _rename_library_button(self, prefix: str, meta: str, old_tid: str, new_tid: str) -> int:
        """Taste ``<prefix><alt>`` wird ``<prefix><neu>`` (Id, Track-Marker, Action/Monitor, alle
        Deck-Items, Abwahl). Idempotent: gibt es die neue Taste schon oder die alte nicht, passiert
        nichts. Rueckgabe = umbenannte Tasten. Der Aufrufer speichert."""
        old_bid, new_bid = prefix + old_tid, prefix + new_tid
        if old_tid == new_tid:
            return 0
        if any(b.get("id") == new_bid for b in self._buttons):
            # Schon umbenannt (z. B. vor diesem Fix): nur noch haengengebliebene Verweise auf die
            # alte Kennung nachziehen — sonst leuchtet die Taste beim Abspielen nie (23.10.2026).
            return sum(1 for b in self._buttons
                       if b.get("id") == new_bid and _retarget_track_refs(b, old_tid, new_tid))
        moved = 0
        for b in self._buttons:
            if b.get("id") != old_bid:
                continue
            b["id"] = new_bid
            if meta:
                b[meta + "_track"] = new_tid
            _retarget_track_refs(b, old_tid, new_tid)
            moved += 1
        if not moved:
            return 0
        for deck in self._decks:
            for it in deck.get("items") or []:
                if it.get("button") == old_bid:
                    it["button"] = new_bid
        if old_bid in self._removed:
            self._removed.discard(old_bid)
            self._removed.add(new_bid)
        self._last_eval.pop(old_bid, None)
        return moved

    def _apply_library_aliases(self) -> int:
        """Nach dem Zurueckspielen einer Sicherung: Tasten von Tracks, die inzwischen umgezogen
        sind (Alias-Karte der Mediathek), auf die aktuelle Kennung umhaengen — sonst raeumte der
        naechste Abgleich sie als „Track weg" ab und Platz/Ausblenden/Kosmetik gingen verloren
        (Codex R9 F18)."""
        n = 0
        for entry in list(self._libraries.values()):
            try:
                lib = entry["get"]()
                aliases = lib.aliases() if hasattr(lib, "aliases") else {}
            except Exception:  # noqa: BLE001 - eine Mediathek ohne Aliasse aendert nichts
                continue
            prefix, meta = str(entry.get("prefix") or ""), str(entry.get("meta_prefix") or "")
            for old_tid, new_tid in (aliases or {}).items():
                n += self._rename_library_button(prefix, meta, str(old_tid), str(new_tid))
        return n

    def _repair_library_aliases(self) -> int:
        """Einmal je Start: Tasten umgezogener Tracks (Alias-Karte) auf die aktuelle Kennung
        ziehen, inkl. ihrer Zustandsregeln. Speichert nur bei einer Aenderung."""
        with self._library_mutation_lock:
            n = self._apply_library_aliases()
            if n:
                self._save()
        if n:
            log.info("Mediathek: %d Taste(n) auf umgezogene Track-Kennung nachgezogen", n)
        return n

    def _library_meta(self, key: str) -> dict:
        """Label/Emoji/Kategorie einer Mediathek — live aus ihrer config.json (label/icon), sonst
        die bei der Anmeldung genannten Rueckfaelle."""
        entry = self._libraries.get(key) or self._page_plugins.get(key) or {}
        cfg: dict = {}
        try:
            cfg = entry["get"]().config() or {}
        except Exception:  # noqa: BLE001
            cfg = {}
        label = str(cfg.get("label") or "").strip() or str(entry.get("fallback_label") or key)
        icon = str(cfg.get("icon") or "").strip() or str(entry.get("fallback_icon") or "🎵")
        cat = str(cfg.get("deck_category") or "").strip() or (icon + " " + label).strip()
        return {"label": label, "icon": icon, "category": cat, "deck_id": str(cfg.get("deck_id") or "")}

    # ── Mediathek-Karte (Richard 06.12.2026: „eine Mediathek ist EIN Baustein mit Einstellungen") ──
    # Felder, die der Kern selbst auswertet; jede Mediathek hat sie. ``all_button`` und
    # ``recent_exclude_styles`` bietet die Karte nur an, wenn die Mediathek sie in ihrer
    # ``config.json`` traegt (nicht jede Aktion kennt z. B. den Wuerfel „alle", Codex R2 F05).
    CARD_FIELDS_ALWAYS = ("deck_view", "recent_section", "search_slots", "category_pick")
    CARD_FIELDS_IF_PRESENT = ("all_button", "recent_exclude_styles")
    CARD_RECENT_MAX = 60

    def library_card(self, key: str) -> dict:
        """Karte einer Mediathek: Name, Deck, angebotene Felder mit Werten und Auswahl."""
        entry = self._libraries.get(str(key or ""))
        if entry is None:
            return {"ok": False, "reason": "unknown_library"}
        lib = entry["get"]()
        try:
            cfg = lib.config() or {}
        except Exception:  # noqa: BLE001
            cfg = {}
        fields = list(self.CARD_FIELDS_ALWAYS) + [f for f in self.CARD_FIELDS_IF_PRESENT if f in cfg]
        try:
            recent = max(0, int(cfg.get("recent_section") or 0))
        except (TypeError, ValueError):
            recent = 0
        values = {
            "deck_view": self._library_config_view(lib),
            "recent_section": recent,
            "search_slots": self._library_search_slots(lib),
            "category_pick": str(cfg.get("category_pick") or "newest").strip().lower() or "newest",
        }
        if "all_button" in fields:
            values["all_button"] = bool(cfg.get("all_button"))
        if "recent_exclude_styles" in fields:
            values["recent_exclude_styles"] = [str(s) for s in cfg.get("recent_exclude_styles") or []]
        # Angeboten wird, was die Mediathek bei der Anmeldung als ihre Auswahlarten nennt — stabil,
        # unabhaengig vom gerade eingestellten Wert (Codex R4 F05: „Reihum" war sonst nach einem
        # Wechsel nicht mehr waehlbar). Ein unbekannter Altwert bleibt sichtbar, bis er ersetzt ist.
        picks = list(dict.fromkeys(list(entry.get("picks") or ()) + [values["category_pick"]]))
        try:
            styles = lib.styles() or {}
        except Exception:  # noqa: BLE001
            styles = {}
        prefix = str(entry.get("prefix") or "")
        meta = self._library_meta(key)
        return {"ok": True, "key": str(key), "label": meta["label"], "icon": meta["icon"],
                "deck_id": meta["deck_id"], "prefix": prefix, "fields": fields, "values": values,
                "options": {
                    "deck_view": [{"id": v, "label": self.DECK_VIEW_LABELS.get(v, v)} for v in self.DECK_VIEWS],
                    "category_pick": [{"id": p, "label": self.PICK_PRESENTATION.get(p, (p, ""))[0]} for p in picks],
                    "styles": [{"id": str(sid), "label": str((spec or {}).get("label") or sid)
                                if isinstance(spec, dict) else str(sid)} for sid, spec in styles.items()],
                    "recent_max": self.CARD_RECENT_MAX, "search_max": self.SEARCH_SLOTS_MAX},
                "buttons": sum(1 for b in self._buttons if str(b.get("id") or "").startswith(prefix)) if prefix else 0}

    def set_library_card(self, key: str, values: dict) -> dict:
        """Felder der Karte in die ``config.json`` der Mediathek schreiben (nur angebotene Felder,
        geprueft), danach die Tasten dieser Mediathek aus dem vorbereiteten Stand neu ableiten."""
        card = self.library_card(key)
        if not card.get("ok"):
            return card
        values = values if isinstance(values, dict) else {}
        unknown = [k for k in values if k not in card["fields"]]
        if unknown:
            return {"ok": False, "reason": "unknown_fields:" + ",".join(sorted(unknown))}
        patch: dict[str, Any] = {}
        try:
            for k, v in values.items():
                if k == "deck_view":
                    if str(v) not in self.DECK_VIEWS:
                        raise ValueError(f"deck_view {v!r}")
                    patch[k] = str(v)
                elif k == "recent_section":
                    patch[k] = max(0, min(self.CARD_RECENT_MAX, int(v)))
                elif k == "search_slots":
                    patch[k] = max(0, min(self.SEARCH_SLOTS_MAX, int(v)))
                elif k == "category_pick":
                    if str(v) not in [o["id"] for o in card["options"]["category_pick"]]:
                        raise ValueError(f"category_pick {v!r}")
                    patch[k] = str(v)
                elif k == "all_button":
                    patch[k] = bool(v)
                elif k == "recent_exclude_styles":
                    known = {o["id"] for o in card["options"]["styles"]}
                    patch[k] = [str(s) for s in (v or []) if str(s) in known]
        except (TypeError, ValueError) as e:
            return {"ok": False, "reason": f"invalid_value: {e}"}
        if not patch:
            return card
        entry = self._libraries[str(key)]
        entry["get"]().set_config(**patch)
        res = self._library_populate(entry, card["deck_id"], rescan=False) or {}
        out = self.library_card(key)
        out["populate"] = {k: res.get(k) for k in ("ok", "reason", "buttons", "removed") if k in res}
        return out

    # ── Plugin-Buttons (Strang deck-plugins-20261207-01, Richard 07.12.2026) ─────────────────────
    # Eine Mediathek mit ``plugin``-Art ist eine Instanz: EIN Button (``plugin_page``) oeffnet ihre
    # Seite, ihre Einstellungen stehen am Button. Die Seite lebt nur im Speicher, sobald die
    # Instanz-Config ein ``page`` traegt (Name, Symbol, Layout, Abschnittsfolge, optional Theme);
    # Aenderungen an der Seite (Editor-Layout, Abschnitte) schreibt ``_save`` dorthin zurueck.
    # Ohne ``page`` bleibt die gespeicherte Ordner-Seite (Altstand vor dem Datenschritt) das Ziel.
    PLUGIN_PAGE_KEYS = ("label", "icon", "layout", "categories", "theme", "page_mode", "page_close")
    # Standard-Ansicht einer Plugin-Seite und waehlbare Ansichten (Oeffner ohne eigene Wahl).
    PLUGIN_PAGE_MODE_DEFAULT = "categories"
    PLUGIN_PAGE_MODES = (("categories", "Abschnitte mit Seitenleiste"), ("replace", "Raster"))
    PLUGIN_TECH_FIELDS = (("audio_device", "text", "Audio-Gerät (Name oder Teil davon)"),
                          ("obs_source", "text", "OBS-Quelle (Name)"),
                          ("mpv_path", "file", "mpv-Pfad (leer = automatisch)"),
                          ("include", "list", "Dateimuster (eins je Zeile)"))
    # Felder, deren Aenderung ein bewusster Abgleich ist (Lauf durch den Ordner, Tasten neu).
    PLUGIN_RESCAN_FIELDS = ("library_dir", "include")

    def _plugin_libs(self, kind: str = "") -> list[str]:
        """Instanz-Schluessel mit Plugin-Art (in Anmeldereihenfolge, erst Mediatheken, dann
        Seiten-Plugins ohne Mediathek), optional nur einer Art."""
        return [k for k, e in [*self._libraries.items(), *self._page_plugins.items()]
                if e.get("plugin") and (not kind or e.get("plugin") == kind)]

    def _plugin_entry(self, key: str) -> dict:
        """Anmeldung einer Plugin-Instanz: Mediathek mit Art oder Seiten-Plugin, sonst {}."""
        key = str(key or "")
        e = self._libraries.get(key)
        if e and e.get("plugin"):
            return e
        return self._page_plugins.get(key) or {}

    def register_page_plugin(self, key: str, get_instance, *, plugin: str, fallback_label: str = "",
                             fallback_icon: str = "🧩", plugin_label: str = "", plugin_icon: str = "",
                             settings=None, set_settings=None, page_order: bool = False,
                             description: str = "") -> None:
        """Plugin-Art ohne Mediathek anmelden (z. B. Raid: Seite aus Live-Daten, gefuellt ueber
        ``replace_generated_page``). ``get_instance()`` liefert die Instanz mit ``config()``
        (``deck_id``, ``label``, ``icon``, optional ``page``) und ``set_config(page=...)`` — derselbe
        Vertrag wie die Config einer Mediathek, damit Seite, Datenschritt und Oeffner denselben Weg
        gehen. ``settings()`` -> ``{"fields": [...], "values": {...}}`` (Gruppen source/content/tech),
        ``set_settings(values)`` -> ``{"ok": bool, "reason"?}``: die Einstellungen am Button, die der
        Host selbst prueft und speichert. ``page_order=False``: die Abschnittsfolge erzeugt der Host
        (sie steht nicht in ``page`` und wird am Button nicht angeboten)."""
        key = str(key)
        self._page_plugins[key] = {"get": get_instance, "plugin": str(plugin or "").strip(),
                                   "fallback_label": str(fallback_label or key),
                                   "fallback_icon": str(fallback_icon or "🧩"),
                                   "plugin_label": str(plugin_label or "").strip(),
                                   "plugin_icon": str(plugin_icon or "").strip(),
                                   "settings": settings, "set_settings": set_settings,
                                   "page_order": bool(page_order), "description": str(description or "")}
        if self._page_plugins[key]["plugin"]:
            self._ensure_plugin_page(key)

    def _plugin_page_owner(self, key: str) -> str:
        """Besitzer der Seite einer Instanz: die erste angemeldete Instanz derselben Art mit derselben
        ``deck_id`` (eine Seite, mehrere Quellen). Ohne ``deck_id`` die Instanz selbst, ohne Art ""."""
        key = str(key or "")
        kind = str(self._plugin_entry(key).get("plugin") or "")
        if not kind:
            return ""
        did = self._library_meta(key)["deck_id"]
        if not did:
            return key
        return next((k for k in self._plugin_libs(kind) if self._library_meta(k)["deck_id"] == did), key)

    def _plugin_page_sources(self, key: str) -> list[str]:
        """Weitere Quellen der Seite, die ``key`` besitzt (ohne ``key`` selbst)."""
        key = str(key or "")
        kind = str(self._plugin_entry(key).get("plugin") or "")
        if not kind or self._plugin_page_owner(key) != key:
            return []
        return [k for k in self._plugin_libs(kind) if k != key and self._plugin_page_owner(k) == key]

    def _plugin_page_spec(self, key: str) -> Optional[dict]:
        """Seiten-Deck einer Instanz aus ihrer Config (``deck_id`` + ``page``), sonst None. Eine
        weitere Quelle einer Seite hat keine eigene Seite (die traegt ihr Besitzer)."""
        entry = self._plugin_entry(key)
        if not entry.get("plugin"):
            return None
        if self._plugin_page_owner(str(key)) != str(key):
            return None
        try:
            cfg = entry["get"]().config() or {}
        except Exception:  # noqa: BLE001
            return None
        page, did = cfg.get("page"), str(cfg.get("deck_id") or "").strip()
        if not isinstance(page, dict) or not did:
            return None
        meta = self._library_meta(key)
        raw = {"id": did, "label": str(page.get("label") or "").strip() or (meta["icon"] + " " + meta["label"]).strip(),
               "icon": str(page.get("icon") or "").strip() or meta["icon"], "folder": True,
               "layout": page.get("layout") or {}, "categories": page.get("categories") or [], "items": []}
        if isinstance(page.get("theme"), dict):
            raw["theme"] = page["theme"]
        deck = self._sanitize_deck(raw, set())
        if deck is None:
            return None
        deck["id"] = did
        deck["plugin"] = str(key)
        modes = {m for m, _l in self.PLUGIN_PAGE_MODES}
        deck["page_mode"] = page.get("mode") if page.get("mode") in modes else self.PLUGIN_PAGE_MODE_DEFAULT
        deck["page_close"] = bool(page.get("close_on_action", True))
        return deck

    def _ensure_plugin_page(self, key: str) -> bool:
        """Plugin-Seite einer Instanz im Speicher herstellen. Eine gespeicherte Ordner-Seite gleicher
        ID (Altstand) wird ersetzt, ihre erzeugten Tasten bleiben; eine schon vorhandene Plugin-Seite
        ist die laufende Wahrheit und bleibt unberuehrt. True = etwas geaendert."""
        spec = self._plugin_page_spec(key)
        if spec is None:
            return False
        self._plugin_page_ids[spec["id"]] = str(key)
        cur = self._deck(spec["id"])
        changed = False
        if cur is None or cur.get("plugin") != str(key):
            if cur is not None:
                spec["items"] = list(cur.get("items") or [])
                self._decks[self._decks.index(cur)] = spec
            else:
                self._decks.append(spec)
            changed = True
        # Ordner-Oeffner auf die Plugin-Seite (aus alter Sicherung, Altstand, fremdem Erzeuger)
        # werden Plugin-Buttons: eine Seite, eine Art Oeffner (F11, Codex R5).
        if self._adopt_plugin_openers(key, spec["id"]):
            self._save()    # Oeffner-Wandel ist eine echte Aenderung der Datei (_save beachtet den Aufschub)
            changed = True
        return changed

    def _count_plugin_openers(self, did: str) -> int:
        return sum(1 for b in self._buttons for k in ("action", "long_action")
                   if isinstance(b.get(k), dict) and b[k].get("type") == "open_deck"
                   and str(b[k].get("deck") or "") == did)

    @staticmethod
    def _opener_behaviour(a: dict) -> tuple[str, bool]:
        """Wirksames Verhalten eines Ordner-Oeffners: ohne eigene Wahl Raster und offen nach einer
        Aktion (Radial schloss) — dieselbe Regel fuer den umgewandelten Oeffner und den
        Seitenstandard (F11 Codex R6, F01 Codex R12)."""
        mode = a.get("mode") or "replace"
        close = a["close_on_action"] if isinstance(a.get("close_on_action"), bool) else mode == "radial"
        return mode, close

    def _adopt_plugin_openers(self, key: str, did: str) -> int:
        """``open_deck`` (kurz/lang) auf die Plugin-Seite ``did`` -> ``plugin_page`` derselben Instanz;
        Modus und Schliessen-Verhalten bleiben. Rueckgabe = Anzahl umgewandelter Aktionen."""
        kind = str(self._plugin_entry(key).get("plugin") or "")
        if not kind or not did:
            return 0
        n = 0
        for b in self._buttons:
            for k in ("action", "long_action"):
                a = b.get(k)
                if isinstance(a, dict) and a.get("type") == "open_deck" and str(a.get("deck") or "") == did:
                    # Wirksames Verhalten des alten Oeffners bleibt ausdruecklich (F11, Codex R6): ein
                    # Ordner-Oeffner ohne eigene Wahl war Raster und blieb nach einer Aktion offen
                    # (Radial schloss) — ohne diese Werte wuerde er den Seitenstandard erben.
                    mode, close = self._opener_behaviour(a)
                    b[k] = {"type": "plugin_page", "plugin": kind, "instance": str(key),
                            "mode": mode, "close_on_action": close}
                    n += 1
        return n

    def _restore_plugin_pages(self) -> None:
        for key in self._plugin_libs():
            self._ensure_plugin_page(key)

    def _plugin_page_order(self, key: str) -> bool:
        """Traegt die Seite dieser Instanz ihre Abschnittsfolge selbst? (Mediathek ja; ein Host, der
        die Folge bei jedem Auftrag erzeugt, nein.)"""
        e = self._plugin_entry(key)
        return bool(e.get("page_order", True)) if e else True

    def _plugin_page_values(self, deck: dict) -> dict:
        page = {"label": deck.get("label"), "icon": deck.get("icon"),
                "layout": dict(deck.get("layout") or {}), "categories": list(deck.get("categories") or []),
                "mode": deck.get("page_mode") or self.PLUGIN_PAGE_MODE_DEFAULT,
                "close_on_action": bool(deck.get("page_close", True))}
        if not self._plugin_page_order(str(deck.get("plugin") or "")):
            page.pop("categories")      # erzeugt der Host; sonst schriebe jeder Auftrag die Config neu
        if isinstance(deck.get("theme"), dict):
            page["theme"] = deck["theme"]
        return page

    def _page_snapshot(self, deck: dict) -> dict:
        return json.loads(json.dumps({k: deck[k] for k in self.PLUGIN_PAGE_KEYS if k in deck}))

    def _commit_plugin_page(self, deck: dict, before: dict) -> bool:
        """Eine ausdrueckliche Aenderung einer Plugin-Seite gilt erst, wenn ihre Instanz-Config sie
        traegt; sonst wird die Seite im Speicher auf ``before`` zurueckgesetzt (F13, Codex R5).
        Fuer gewoehnliche Decks immer True."""
        entry = self._plugin_entry(str(deck.get("plugin") or ""))
        if not entry:
            return True
        if self._plugin_write_config(entry["get"](), page=self._plugin_page_values(deck)):
            return True
        for k in self.PLUGIN_PAGE_KEYS:
            deck.pop(k, None)
        deck.update(before)
        return False

    def _apply_plugin_page_values(self, deck: dict, vals: dict) -> None:
        """Seiten-Felder der Plugin-Einstellungen auf das Seiten-Deck anwenden (schon geprueft)."""
        if "page_label" in vals:
            deck["label"] = str(vals["page_label"] or "").strip() or deck["label"]
        if "page_icon" in vals:
            deck["icon"] = str(vals["page_icon"] or "").strip() or deck["icon"]
        if "page_mode" in vals:
            deck["page_mode"] = str(vals["page_mode"])
        if "page_close" in vals:
            deck["page_close"] = bool(vals["page_close"])
        if "page_categories" in vals:
            cur = list(deck.get("categories") or [])
            want = [c for c in dict.fromkeys(str(x) for x in (vals["page_categories"] or [])) if c in cur]
            deck["categories"] = want + [c for c in cur if c not in want]
            # Sammel-Abschnitte folgen ihrer festen Rolle: gleich hier, damit die Antwort die
            # wirksame Folge zeigt (F01, Codex R6).
            self._order_collection_sections(deck)
        if "page_theme" in vals:
            th = _sanitize_deck_theme(vals["page_theme"])
            if th:
                deck["theme"] = th
            else:
                deck.pop("theme", None)
        lay = {k.split(".", 1)[1]: v for k, v in vals.items() if k.startswith("layout.")}
        if lay:
            deck["layout"] = self._sanitize_layout(lay, deck.get("layout") or _LAYOUT_DEFAULT)

    @staticmethod
    def _plugin_write_config(lib, **kw) -> bool:
        """Instanz-Config schreiben und bestaetigen: True nur, wenn die Datei danach die Werte
        traegt. Eine belegte (Windows) oder unlesbare Config meldet False statt Erfolg
        (F13, Codex R5): ``set_config`` wirft dann bzw. kehrt unveraendert zurueck."""
        try:
            lib.set_config(**kw)
            cfg = lib.config() or {}
        except Exception as e:  # noqa: BLE001
            log.warning("Instanz-Config nicht geschrieben (%s): %s", sorted(kw), e)
            return False
        return all(cfg.get(k) == v for k, v in kw.items())

    @classmethod
    def _plugin_replace_config(cls, lib, cfg: dict) -> bool:
        """Instanz-Config als Ganzes setzen und bestaetigen (Ruecksicherung einer angelegten Instanz,
        F05 Codex R18). Eine Mediathek ohne ``replace_config`` bekommt die Werte ergaenzt."""
        replace = getattr(lib, "replace_config", None)
        if not callable(replace):
            return cls._plugin_write_config(lib, **cfg)
        try:
            replace(dict(cfg))
            now = lib.config() or {}
        except Exception as e:  # noqa: BLE001
            log.warning("Instanz-Config nicht ersetzt: %s", e)
            return False
        return now == cfg

    @staticmethod
    def _plugin_read_config(lib) -> "Optional[dict]":
        """Config fuer die Sicherung: ``None``, wenn sie gerade nicht lesbar ist (F24, Codex R18) —
        nie ein leerer Stand, der als Vorgabe gesichert wuerde."""
        strict = getattr(lib, "config_strict", None)
        try:
            cfg = strict() if callable(strict) else lib.config()
        except Exception as e:  # noqa: BLE001
            log.warning("Sicherung: Config nicht lesbar: %s", e)
            return None
        return dict(cfg) if isinstance(cfg, dict) else None

    def _sync_plugin_pages(self) -> None:
        """Plugin-Seiten in ihre Instanz-Config zurueckschreiben (nur bei Aenderung)."""
        for d in self._decks:
            entry = self._plugin_entry(str(d.get("plugin") or ""))
            if not entry:
                continue
            try:
                lib = entry["get"]()
                page = self._plugin_page_values(d)
                if (lib.config() or {}).get("page") != page:
                    lib.set_config(page=page)
            except Exception as e:  # noqa: BLE001 - eine Instanz ohne Config bremst das Speichern nicht
                log.warning("Plugin-Seite %s nicht zurueckgeschrieben: %s", d.get("id"), e)

    def adopt_plugin_page(self, key: str) -> dict:
        """Altstand umwandeln (Datenschritt, Import alter Sicherungen): die gespeicherte Ordner-Seite
        der Instanz wird ihre Plugin-Seite (Werte in die Instanz-Config), und jeder Ordner-Oeffner auf
        diese Seite wird ein Plugin-Button derselben Art und Instanz (Modus und Schliessen-Verhalten
        bleiben). Idempotent; speichert."""
        entry = self._plugin_entry(key)
        kind = str(entry.get("plugin") or "")
        if not kind:
            return {"ok": False, "reason": "not_a_plugin"}
        owner = self._plugin_page_owner(str(key))
        if owner and owner != str(key):
            return self.adopt_plugin_page(owner)     # die Seite einer weiteren Quelle traegt ihr Besitzer
        lib = entry["get"]()
        did = str((lib.config() or {}).get("deck_id") or "")
        deck = self._deck(did) if did else None
        if deck is None:
            return {"ok": False, "reason": "no_page"}
        page_written = False
        openers = 0
        if not deck.get("plugin"):
            # Erst die Seite sicher in der Instanz, dann die Oeffner: ohne bestaetigte Seite bleibt
            # der Altstand unveraendert (F13, Codex R5).
            values = self._legacy_page_values(str(key), deck, did)
            if not self._plugin_write_config(lib, page=values):
                return {"ok": False, "reason": "page_not_written", "deck": did}
            page_written = True
            openers = self._count_plugin_openers(did)
            self._ensure_plugin_page(key)       # wandelt die Oeffner um und speichert
        openers += self._adopt_plugin_openers(key, did)
        self._save(); self._schedule_recompute(); self._publish_cfg()
        return {"ok": True, "page_written": page_written, "openers": openers, "deck": did}

    def convert_legacy_plugins(self) -> dict:
        """Datenschritt (Plan Bauabschnitt 6, Modell 8/10): jede Plugin-Instanz mit gespeicherter
        Ordner-Seite oder Ordner-Oeffner umwandeln — ``adopt_plugin_page``, dieselbe Umwandlung wie der
        Import alter Sicherungen — und die Schalter jeder angemeldeten Instanz, die noch keinen eigenen
        Wert haben, ausdruecklich auf die Vorgabe der Anmeldung setzen (heutiges Verhalten bleibt).
        Angelegte Instanzen tragen ihre Werte schon. Idempotent: ein zweiter Lauf aendert nichts.
        Rueckgabe ``{converted, openers, switches, failed}``."""
        report: dict = {"converted": [], "openers": 0, "switches": {}, "failed": []}
        for key in self._plugin_libs():
            if self._plugin_page_owner(key) != key:
                continue                         # die Seite einer weiteren Quelle traegt ihr Besitzer
            did = self._library_meta(key)["deck_id"]
            deck = self._deck(did) if did else None
            if deck is None or (deck.get("plugin") and not self._count_plugin_openers(did)):
                continue
            res = self.adopt_plugin_page(key)
            if not res.get("ok"):
                report["failed"].append({"key": key, "reason": res.get("reason") or "not_converted"})
                continue
            if res.get("page_written"):
                report["converted"].append(key)
            report["openers"] += int(res.get("openers") or 0)
        for key, reg in list(self._connections.items()):
            entry = self._libraries.get(key)
            if entry is None or key in self._plugin_instances:
                continue
            lib = entry["get"]()
            try:
                raw = (lib.config() or {}).get("connections")
            except Exception:  # noqa: BLE001
                report["failed"].append({"key": key, "reason": "config_unreadable"})
                continue
            raw = dict(raw) if isinstance(raw, dict) else {}
            missing = {s["id"]: s["default"] for s in reg["specs"]
                       if s["kind"] == "switch" and not isinstance(raw.get(s["id"]), bool)}
            if not missing:
                continue
            if self._plugin_write_config(lib, connections={**raw, **missing}):
                report["switches"][key] = missing
            else:
                report["failed"].append({"key": key, "reason": "switches_not_written"})
        return report

    def _legacy_page_values(self, key: str, deck: dict, did: str) -> dict:
        """Seiten-Einstellung aus einer gespeicherten Ordner-Seite (Datenschritt, Import alter
        Sicherungen). Standard der Seite = WIRKSAMES Verhalten des bisherigen Oeffners (Ansicht,
        Schliessen nach Titel) — ein Ordner-Oeffner ohne eigene Wahl blieb offen (F01, Codex R12). Ein
        schon vorbereiteter Plugin-Oeffner derselben Instanz (Apply-Skript vor dem Datenschritt) zaehlt
        mit seinen ausdruecklichen Werten."""
        values = self._plugin_page_values(deck)
        modes = {m for m, _l in self.PLUGIN_PAGE_MODES}
        for b in self._buttons:
            acts = [b[k] for k in ("action", "long_action") if isinstance(b.get(k), dict)]
            legacy = next((a for a in acts if a.get("type") == "open_deck"
                           and str(a.get("deck") or "") == did), None)
            if legacy is not None:
                mode, close = self._opener_behaviour(legacy)
                if mode in modes:
                    values["mode"] = mode
                values["close_on_action"] = close
                break
            prepared = next((a for a in acts if a.get("type") == "plugin_page"
                             and self._plugin_instance(a) == str(key)), None)
            if prepared is not None:
                if prepared.get("mode") in modes:
                    values["mode"] = prepared["mode"]
                if isinstance(prepared.get("close_on_action"), bool):
                    values["close_on_action"] = prepared["close_on_action"]
                break
        return values

    # ── Sicherung der Plugins (Strang deck-plugins-20261207-01, Bauabschnitt 5, Modell 8) ─────────
    # Seiten, Schalter und Ereignisse der Plugins stehen in der Instanz-Config (eine Wahrheit,
    # Modell 3), nicht in der Button-Datei. Export und Auto-Snapshot tragen sie deshalb als eigenen
    # Teil ``plugins``: je Instanz die Felder des Buttons (Schalter ausdruecklich, damit der Import
    # sie genau wiederherstellt), fuer eine angelegte Instanz Datensatz und ganze Config. Ein alter
    # Stand ohne diesen Teil wird beim Import umgewandelt wie im Datenschritt: Ordner-Seite wird
    # Seiten-Einstellung, Ordner-Oeffner wird Plugin-Button, Schalter auf die Vorgabe der Anmeldung.
    PLUGIN_BACKUP_VERSION = 1
    PLUGIN_BACKUP_FIELDS = ("page", "connections", "events")

    def _plugins_backup(self) -> dict:
        configs: dict = {}
        incomplete: list = []
        for key in self._plugin_libs():
            try:
                cfg = self._plugin_read_config(self._plugin_entry(key)["get"]())
            except Exception:  # noqa: BLE001 - eine unlesbare Instanz bremst den Export nicht
                cfg = None
            if cfg is None:
                # F24 (Codex R18): fehlt in der Sicherung statt mit Vorgaben gefuellt; der Import
                # laesst diese Instanz unberuehrt.
                log.warning("Sicherung: Config von %s nicht lesbar — als unvollstaendig vermerkt", key)
                incomplete.append(key)
                continue
            if key in self._plugin_instances:
                out = json.loads(json.dumps(cfg))
            else:
                out = {f: json.loads(json.dumps(cfg[f])) for f in self.PLUGIN_BACKUP_FIELDS if f in cfg}
            reg = self._connections.get(str(key))
            if reg:
                out["connections"] = self.connection_values(key)
                if reg["events"]:
                    out["events"] = out.get("events") if isinstance(out.get("events"), dict) else {}
            configs[key] = out
        if getattr(self, "_plugin_instances_unreadable", False):
            # F24 (Codex R20): Beim Start war die Instanzdatei unlesbar, also fehlen die dort
            # gespeicherten Instanzen in der Anmeldung. Jede, die ein Oeffner noch nennt, steht
            # als unvollstaendig in der Sicherung statt still zu fehlen.
            # Angemeldete Instanzen (auch Seiten-Plugins wie Raid) sind lesbar und bleiben drin (R21).
            for b in self._buttons:
                for k in ("action", "long_action"):
                    a = b.get(k)
                    key = str(a.get("instance") or "") if isinstance(a, dict) and a.get("type") == "plugin_page" else ""
                    if key and not self._plugin_entry(key) and key not in incomplete:
                        log.warning("Sicherung: Instanzdatei unlesbar, %s als unvollstaendig vermerkt", key)
                        incomplete.append(key)
        return {"version": self.PLUGIN_BACKUP_VERSION,
                "instances": [dict(r) for r in self._plugin_instances.values()], "configs": configs,
                "incomplete": incomplete}

    def _backup_values(self, key: str, cfg: dict) -> dict:
        """Werte einer Instanz aus der Sicherung, so wie sie in die Config gehen: eine angelegte
        Instanz bekommt ihre ganze Config, sonst nur die Felder des Buttons. Schalter nur als
        Wahrheitswerte, Ereignisse nur als Aktionslisten ohne Seitenoeffner (F21)."""
        vals = dict(cfg) if key in self._plugin_instances else \
            {f: cfg[f] for f in self.PLUGIN_BACKUP_FIELDS if f in cfg}
        if "connections" in vals:
            raw = vals["connections"] if isinstance(vals["connections"], dict) else {}
            vals["connections"] = {str(k): v for k, v in raw.items() if isinstance(v, bool)}
        if "events" in vals:
            raw = vals["events"] if isinstance(vals["events"], dict) else {}
            hooks = {h for h, _l in self.EVENT_FIELDS}
            vals["events"] = {h: [a for a in acts if isinstance(a, dict) and not self._nav_only_in([a])]
                              for h, acts in raw.items() if h in hooks and isinstance(acts, list)}
        if "page" in vals and not isinstance(vals["page"], dict):
            vals.pop("page")
        return json.loads(json.dumps(vals))

    def _restore_plugins_backup(self, data: dict) -> dict:
        """Plugin-Teil einer Sicherung zurueckspielen (Buttons und Decks sind schon uebernommen,
        gespeichert wird danach). Rueckgabe = Bericht fuer den Editor."""
        plugins = data.get("plugins") if isinstance(data.get("plugins"), dict) else None
        configs = (plugins or {}).get("configs")
        configs = configs if isinstance(configs, dict) else {}
        report: dict = {"backup": plugins is not None, "written": [], "created": [], "converted": [],
                        "defaults": [], "skipped": [], "failed": []}
        # F24 (Codex R19): als unvollstaendig gesicherte Instanzen (Config war unlesbar) bleiben am Ziel
        # unberuehrt — weder neu angelegt noch aus einer Altseite umgewandelt — und stehen im Bericht.
        incomplete = {str(k) for k in ((plugins or {}).get("incomplete") or [])}
        report["failed"].extend({"key": k, "reason": "source_unreadable"} for k in sorted(incomplete))
        # 1) Angelegte Instanzen, die ein Button der Sicherung oeffnet, wiederherstellen (wie beim Start:
        #    ohne Oeffner kommt keine Instanz wieder).
        created: set = set()
        if plugins is not None and getattr(self, "_plugin_instances_unreadable", False):
            # Instanzdatei am Ziel unlesbar: nichts anlegen (sie wird nie ueberschrieben), aber sagen,
            # welche Instanz deshalb fehlt (F13, Codex R19).
            report["failed"].extend(
                {"key": str(r["id"]), "reason": "instances_unreadable"} for r in plugins.get("instances") or []
                if isinstance(r, dict) and r.get("id") and self._plugin_instance_refs(str(r["id"]))
                and str(r["id"]) not in self._libraries)
        if plugins is not None and not getattr(self, "_plugin_instances_unreadable", False):
            for raw in plugins.get("instances") or []:
                if not (isinstance(raw, dict) and raw.get("id") and raw.get("plugin")
                        and raw.get("prefix") and raw.get("meta_prefix")):
                    continue
                key = str(raw["id"])
                if key in self._libraries or key in self._plugin_instances or not self._plugin_instance_refs(key):
                    continue
                if key in incomplete:
                    continue                                 # schon als source_unreadable gemeldet
                rec = dict(json.loads(json.dumps(raw)), bound=True)
                cfg = configs.get(key) if isinstance(configs.get(key), dict) else {}
                self._plugin_instances[key] = rec            # damit _backup_values die ganze Config nimmt
                seed = self._backup_values(key, cfg) or None
                self._plugin_instances.pop(key, None)
                ok, reason = self._spawn_plugin_instance(rec, seed=seed, seed_replace=True)
                if ok:
                    created.add(key)
                    report["created"].append(key)
                else:
                    self._plugin_instances.pop(key, None)
                    report["failed"].append({"key": key, "reason": reason})
            if created and not self._save_plugin_instance_records():
                report["failed"].append({"key": "", "reason": "instances_not_written"})
        # 2) Werte je Instanz (Seite, Schalter, Ereignisse; angelegte Instanz: ganze Config).
        for key, cfg in configs.items():
            key = str(key)
            entry = self._plugin_entry(key)
            if not entry or not isinstance(cfg, dict):
                report["skipped"].append(key)
                continue
            if key in created:
                continue
            vals = self._backup_values(key, cfg)
            if not vals:
                continue
            # Angelegte Instanz: die ganze gesicherte Config ERSETZT die heutige (spaetere Felder fallen
            # weg, F05 Codex R18); sonst nur die Felder des Buttons.
            if (self._plugin_replace_config(entry["get"](), vals) if key in self._plugin_instances
                    else self._plugin_write_config(entry["get"](), **vals)):
                report["written"].append(key)
            else:
                report["failed"].append({"key": key, "reason": "config_not_written"})
        # 3) Altstand: eine Ordner-Seite der Sicherung (ohne Seiten-Wert im Plugin-Teil) wird die
        #    Seiten-Einstellung ihrer Instanz; die Oeffner wandelt _load (_ensure_plugin_page) um.
        for key in self._plugin_libs():
            if self._plugin_page_owner(key) != key or "page" in (configs.get(key) or {}) or key in incomplete:
                continue
            did = self._library_meta(key)["deck_id"]
            deck = next((d for d in self._decks if isinstance(d, dict) and d.get("id") == did
                         and not d.get("plugin")), None) if did else None
            if deck is None:
                continue
            if self._plugin_write_config(self._plugin_entry(key)["get"](),
                                         page=self._legacy_page_values(key, deck, did)):
                report["converted"].append(key)
            else:
                report["failed"].append({"key": key, "reason": "page_not_written"})
        # 4) Altimport ohne Plugin-Teil: Schalter auf die Vorgabe der Anmeldung (wie der Datenschritt),
        #    Ereignisse am Button leer — die gab es damals nicht (F05, Codex R18). Die Kategorie-
        #    Aktionen in styles.json bleiben, sie gehoeren nicht zur Deck-Sicherung.
        if plugins is None:
            for key, reg in list(self._connections.items()):
                entry = self._libraries.get(key)
                if entry is None or key in self._plugin_instances:
                    continue
                vals: dict = {}
                defaults = {s["id"]: s["default"] for s in reg["specs"] if s["kind"] == "switch"}
                if defaults:
                    vals["connections"] = defaults
                if reg["events"]:
                    vals["events"] = {}
                if not vals:
                    continue
                if self._plugin_write_config(entry["get"](), **vals):
                    report["defaults"].append(key)
                else:
                    report["failed"].append({"key": key, "reason": "defaults_not_written"})
        return report

    def plugins(self) -> list[dict]:
        """Plugin-Arten mit Instanzen fuer den Editor: Typ-Auswahl und Seitenziel."""
        out: dict[str, dict] = {}
        for key in self._plugin_libs():
            if self._plugin_page_owner(key) != key:
                continue        # weitere Quelle einer Seite: steht unter ihrem Besitzer
            entry = self._plugin_entry(key)
            meta = self._library_meta(key)
            kind = str(entry["plugin"])
            spec = out.setdefault(kind, {"kind": kind, "label": entry.get("plugin_label") or meta["label"],
                                         "icon": entry.get("plugin_icon") or meta["icon"], "instances": [],
                                         "can_create": kind in self._plugin_kinds})
            did = meta["deck_id"]
            deck = self._deck(did) if did else None
            spec["instances"].append({"id": key, "label": meta["label"], "icon": meta["icon"], "deck": did,
                                      "page": bool(deck and deck.get("plugin") == key),
                                      "reachable": deck is not None,
                                      "page_mode": (deck or {}).get("page_mode") or self.PLUGIN_PAGE_MODE_DEFAULT,
                                      "page_close": bool((deck or {}).get("page_close", True)),
                                      "created": key in self._plugin_instances,
                                      "sources": [{"id": k, "label": self._library_meta(k)["label"],
                                                   "icon": self._library_meta(k)["icon"]}
                                                  for k in self._plugin_page_sources(key)]})
        return list(out.values())

    def _plugin_instance(self, action: dict) -> str:
        """Instanz eines Plugin-Buttons. Nennt der Button eine Instanz, gilt NUR diese ("" wenn sie
        fehlt, z. B. bei unlesbarer Instanzdatei); nur ohne Angabe die erste ihrer Art (F16)."""
        a = action or {}
        kind, inst = str(a.get("plugin") or ""), str(a.get("instance") or "")
        if inst:
            return inst if self._plugin_entry(inst).get("plugin") == kind else ""
        libs = self._plugin_libs(kind)
        return libs[0] if libs else ""

    def _plugin_target(self, action: dict) -> str:
        """Seiten-ID, die ein Plugin-Button oeffnet ("" = keine erreichbare Seite)."""
        key = self._plugin_instance(action)
        if not key:
            return ""
        did = self._library_meta(key)["deck_id"]
        return did if did and self._deck(did) is not None else ""

    def _act_plugin_page(self, action: dict, btn: dict) -> dict:
        # Wie „Ordner": die Navigation macht das Panel (Ziel aus der Registry), serverseitig ein
        # No-op-Erfolg, damit ein Druck von reiner Hardware ehrlich quittiert wird.
        target = self._plugin_target(action)
        if (action or {}).get("instance") and not self._plugin_instance(action):
            return {"success": False, "message": "Instanz nicht verfügbar"}
        if not target:
            return {"success": False, "message": "Plugin ohne erreichbare Seite"}
        return {"success": True, "message": f"Plugin-Seite: {target}"}

    def plugin_settings(self, key: str) -> dict:
        """Einstellungen einer Instanz als Schema (Gruppen, Felder) mit Werten. Die Inhalts-Felder
        sind die der Mediathek-Karte (eine Wahrheit), dazu Quelle, Seite und Technik."""
        key = str(key or "")
        if key in self._page_plugins and key not in self._libraries:
            return self._page_plugin_settings(key)
        entry = self._libraries.get(key) or {}
        if not entry.get("plugin"):
            return {"ok": False, "reason": "not_a_plugin"}
        card = self.library_card(key)
        if not card.get("ok"):
            return card
        lib = entry["get"]()
        try:
            cfg = lib.config() or {}
        except Exception:  # noqa: BLE001
            cfg = {}
        o = card["options"]
        fields: list[dict] = [
            {"id": "library_dir", "group": "source", "type": "folder", "label": "Ordner der Dateien",
             "help": "Der Ordner ist die Wahrheit: Datei rein = Titel da, Datei raus = weg. Unterordner = Kategorien."}]
        content = {
            "deck_view": {"type": "select", "label": "Ansicht", "options": o["deck_view"]},
            "recent_section": {"type": "number", "label": "„Neueste\": Anzahl Titel", "min": 0, "max": o["recent_max"]},
            "search_slots": {"type": "number", "label": "Suche: Trefferplätze (0 = aus)", "min": 0, "max": o["search_max"]},
            "category_pick": {"type": "select", "label": "Würfel je Kategorie", "options": o["category_pick"]},
            "all_button": {"type": "bool", "label": "Würfel „alle Titel\""},
            "recent_exclude_styles": {"type": "multi", "label": "Nicht unter „Neueste\"", "options": o["styles"]},
        }
        fields += [{"id": f, "group": "content", **content[f]} for f in card["fields"] if f in content]
        did = card["deck_id"]
        owner = self._plugin_page_owner(key)
        # Eine weitere Quelle zeigt Quelle, Inhalt und Technik; Seite und Design traegt ihr Besitzer.
        deck = (self._deck(did) if did else None) if owner == key else None
        fields += self._plugin_page_fields(key, deck)
        for f, typ, label in self.PLUGIN_TECH_FIELDS:
            if f in cfg:
                fields.append({"id": f, "group": "tech", "type": typ, "label": label})
        values = {"library_dir": str(cfg.get("library_dir") or ""), **card["values"]}
        for f, typ, _l in self.PLUGIN_TECH_FIELDS:
            if f in cfg:
                values[f] = ([str(x) for x in cfg.get(f) or []] if typ == "list" else str(cfg.get(f) or ""))
        values.update(self._plugin_page_field_values(key, deck))
        conn_fields, conn_values = self._connection_fields(key)
        fields += conn_fields
        values.update(conn_values)
        for f in fields:
            if f["id"] in (entry.get("field_help") or {}):
                f["help"] = entry["field_help"][f["id"]]
        source_of = None
        if owner != key:
            om = self._library_meta(owner)
            source_of = {"id": owner, "label": om["label"], "icon": om["icon"]}
        return {"ok": True, "key": key, "kind": entry["plugin"], "label": card["label"], "icon": card["icon"],
                "deck_id": did, "page": bool(deck and deck.get("plugin") == key), "buttons": card["buttons"],
                "source_of": source_of,
                "sources": [{"id": k, "label": self._library_meta(k)["label"], "icon": self._library_meta(k)["icon"]}
                            for k in self._plugin_page_sources(key)],
                "groups": [dict(g) for g in self.PLUGIN_GROUPS],
                "fields": fields, "values": values}

    def _plugin_page_fields(self, key: str, deck: Optional[dict]) -> list[dict]:
        """Felder der Gruppe „Seite (Design)" einer Instanz (leer ohne erreichbare Seite)."""
        if deck is None:
            return []
        fields = [{"id": "page_label", "group": "page", "type": "text", "label": "Name der Seite"},
                  {"id": "page_icon", "group": "page", "type": "text", "label": "Symbol der Seite"}]
        # Seitenstandard (Ansicht, Schliessen) gibt es erst auf der Plugin-Seite; die gewoehnliche
        # Ordner-Seite vor dem Datenschritt behielte ihn nicht ueber einen Neustart (F01, Codex R6).
        if deck.get("plugin") == key:
            fields += [
                   {"id": "page_mode", "group": "page", "type": "select", "label": "Ansicht beim Öffnen",
                    "options": [{"id": m, "label": l} for m, l in self.PLUGIN_PAGE_MODES]},
                   {"id": "page_close", "group": "page", "type": "bool",
                    "label": "Nach einem Titel zurück zum Deck",
                    "help": "Standard für jeden Button dieser Seite; ein Button kann unter „Nach einer Aktion“ abweichen."}]
        if self._plugin_page_order(key):
            fields.append({"id": "page_categories", "group": "page", "type": "order", "label": "Abschnittsfolge",
                           "fixed": list(self._collection_section_roles(deck)),
                           "help": "Sammel-Abschnitte (Neueste, Favoriten) haben eine feste Folge."})
        fields.append({"id": "page_theme", "group": "page", "type": "theme", "label": "Design (Farben, Kachel-Look)",
                       "help": "Leer = folgt dem Deck, von dem aus die Seite geöffnet wird."})
        for k, (lo, hi) in _LAYOUT_BOUNDS.items():
            fields.append({"id": "layout." + k, "group": "page", "type": "number",
                           "label": self.PLUGIN_LAYOUT_LABELS.get(k, k), "min": lo, "max": hi,
                           "step": 0.05 if k == "font_scale" else 1})
        for k in _LAYOUT_BOOLS:
            if k != "free":
                fields.append({"id": "layout." + k, "group": "page", "type": "bool",
                               "label": self.PLUGIN_LAYOUT_LABELS.get(k, k)})
        fields.append({"id": "layout.label_pos", "group": "page", "type": "select",
                       "label": self.PLUGIN_LAYOUT_LABELS["label_pos"],
                       "options": [{"id": "bottom", "label": "unten"}, {"id": "top", "label": "oben"}]})
        return fields

    def _plugin_page_field_values(self, key: str, deck: Optional[dict]) -> dict:
        if deck is None:
            return {}
        values = {"page_label": deck.get("label") or "", "page_icon": deck.get("icon") or ""}
        if deck.get("plugin") == key:
            values["page_mode"] = deck.get("page_mode") or self.PLUGIN_PAGE_MODE_DEFAULT
            values["page_close"] = bool(deck.get("page_close", True))
        if self._plugin_page_order(key):
            values["page_categories"] = list(deck.get("categories") or [])
        values["page_theme"] = deck.get("theme") or None
        for k, v in (deck.get("layout") or {}).items():
            if k != "free":
                values["layout." + k] = v
        return values

    PLUGIN_GROUPS = ({"id": "source", "label": "Quelle"}, {"id": "content", "label": "Inhalt"},
                     {"id": "page", "label": "Seite (Design)", "help": "Gilt für jeden Button, der diese Seite öffnet."},
                     {"id": "connections", "label": "Anbindungen",
                      "help": "Was diese Instanz im Cockpit auslöst. Schalter wirken ab dem nächsten Auftrag: "
                              "ein wartender Auftrag lässt sich weiter per zweitem Druck zurückziehen, eine laufende "
                              "Wiedergabe behält ihre Reservierung bis zum Ende."},
                     {"id": "events", "label": "Ereignisse",
                      "help": "Deck-Aktionen für jeden Titel. Eine Kategorie mit eigenem Wert (styles.json) gilt "
                              "statt dessen; eine dort leere Liste schaltet das Ereignis für sie aus."},
                     {"id": "tech", "label": "Technik", "collapsed": True})

    # ── Anbindungen (Strang deck-plugins-20261207-01, Bauabschnitt 4, Modell 10) ─────────────────
    # Der Host meldet je Instanz an, was angeschlossen ist: *schaltbar* (Wert in der Instanz-Config
    # ``connections``) oder *immer an* (nur Anzeige). ``requires``: ein Schalter setzt einen anderen
    # voraus — beim Speichern abgelehnt, beim Einlesen durchgesetzt (der vorausgesetzte gilt als an).
    CONNECTION_KINDS = ("switch", "always")
    EVENT_FIELDS = (("on_start", "Bei Start"), ("on_end", "Bei Ende"), ("on_stop", "Bei Stopp"))
    # Seitenoeffner navigieren nur beim lokalen Druck am Tablet; als Ereignis-Aktion blieben sie
    # ohne Wirkung (F21, Codex R15) — auch geschachtelt in einer Multi-Aktion.
    NAV_ONLY_ACTIONS = ("open_deck", "plugin_page")

    def plugin_kind(self, key: str) -> str:
        """Plugin-Art einer Instanz (z. B. ``jukebox`` fuer eine angelegte zweite Jukebox), sonst leer."""
        entry = self._libraries.get(str(key)) or self._page_plugins.get(str(key)) or {}
        return str(entry.get("plugin") or "")

    @classmethod
    def _nav_only_in(cls, actions) -> bool:
        for a in actions or []:
            if not isinstance(a, dict):
                continue
            if str(a.get("type") or "") in cls.NAV_ONLY_ACTIONS or cls._nav_only_in(a.get("steps")):
                return True
        return False

    def register_connections(self, key: str, specs: "Sequence[dict]", *, events: bool = False) -> None:
        """Anbindungen einer Instanz anmelden (ersetzt eine fruehere Anmeldung). Je Eintrag ``id``,
        ``label``, ``help``, ``kind`` (``switch``/``always``), bei Schaltern ``default`` (gilt ohne
        Wert in der Config) und optional ``requires`` (ID eines Schalters). ``events``: die Instanz
        bietet Ereignisse (Start/Ende/Stopp) auf Ebene des Buttons an."""
        out = []
        for s in specs or []:
            sid = str((s or {}).get("id") or "").strip()
            kind = str((s or {}).get("kind") or "switch")
            if not sid or kind not in self.CONNECTION_KINDS:
                continue
            out.append({"id": sid, "label": str(s.get("label") or sid), "help": str(s.get("help") or ""),
                        "kind": kind, "default": bool(s.get("default", False)),
                        "requires": str(s.get("requires") or "").strip()})
        self._connections[str(key)] = {"specs": out, "events": bool(events)}

    def connection_values(self, key: str) -> dict:
        """Wirksame Schalter einer Instanz (ID -> bool): Wert der Config, sonst Vorgabe der Anmeldung;
        ein Schalter, den ein eingeschalteter voraussetzt, gilt als an (Einlesen, Codex R4 F10).
        Ohne Anmeldung leer."""
        reg = self._connections.get(str(key))
        if not reg:
            return {}
        entry = self._libraries.get(str(key))
        try:
            raw = ((entry["get"]().config() or {}).get("connections") if entry else None)
        except Exception:  # noqa: BLE001 - Config ist Daten, nie ein Hindernis
            raw = None
        raw = raw if isinstance(raw, dict) else {}
        vals = {s["id"]: (raw[s["id"]] if isinstance(raw.get(s["id"]), bool) else s["default"])
                for s in reg["specs"] if s["kind"] == "switch"}
        for s in reg["specs"]:
            req = s["requires"]
            if s["kind"] == "switch" and vals.get(s["id"]) and req in vals and not vals[req]:
                log.warning("Anbindung %s/%s setzt %s voraus — gilt als an", key, s["id"], req)
                vals[req] = True
        return vals

    def _connection_fields(self, key: str) -> "tuple[list[dict], dict]":
        reg = self._connections.get(str(key))
        if not reg:
            return [], {}
        labels = {s["id"]: s["label"] for s in reg["specs"]}
        fields, values = [], {}
        eff = self.connection_values(key)
        for s in reg["specs"]:
            fid = "conn." + s["id"]
            help_ = s["help"]
            if s["requires"]:
                help_ = (help_ + " " if help_ else "") + f"Setzt „{labels.get(s['requires'], s['requires'])}“ voraus."
            if s["kind"] == "always":
                fields.append({"id": fid, "group": "connections", "type": "info", "label": s["label"],
                               "help": help_, "text": "immer an"})
                continue
            fields.append({"id": fid, "group": "connections", "type": "bool", "label": s["label"], "help": help_})
            values[fid] = bool(eff.get(s["id"]))
        if reg["events"]:
            entry = self._libraries.get(str(key))
            try:
                ev = ((entry["get"]().config() or {}).get("events") if entry else None)
            except Exception:  # noqa: BLE001
                ev = None
            ev = ev if isinstance(ev, dict) else {}
            for hook, label in self.EVENT_FIELDS:
                fields.append({"id": "events." + hook, "group": "events", "type": "actions", "label": label})
                values["events." + hook] = [a for a in ev.get(hook) or [] if isinstance(a, dict)]
        return fields, values

    def _connection_patch(self, key: str, values: dict, offered: dict) -> "tuple[Optional[dict], str]":
        """(Config-Patch, Fehler) fuer die Felder der Gruppen Anbindungen/Ereignisse."""
        reg = self._connections.get(str(key)) or {"specs": []}
        specs = {s["id"]: s for s in reg["specs"]}
        conn = {k[5:]: v for k, v in values.items() if offered[k]["group"] == "connections"}
        events = {k[7:]: v for k, v in values.items() if offered[k]["group"] == "events"}
        patch: dict = {}
        if conn:
            for cid, v in conn.items():
                if specs[cid]["kind"] != "switch":
                    return None, f"read_only: {specs[cid]['label']}"
                if not isinstance(v, bool):
                    return None, f"invalid_value: {specs[cid]['label']} (an/aus erwartet)"
            merged = dict(self.connection_values(key))
            merged.update(conn)
            for s in specs.values():
                if s["kind"] == "switch" and merged.get(s["id"]) and s["requires"] in merged \
                        and not merged[s["requires"]]:
                    return None, (f"invalid_value: „{s['label']}“ setzt „{specs[s['requires']]['label']}“ voraus")
            patch["connections"] = merged
        if events:
            entry = self._libraries[str(key)]
            try:
                cur = (entry["get"]().config() or {}).get("events")
            except Exception:  # noqa: BLE001
                cur = None
            merged_ev = dict(cur) if isinstance(cur, dict) else {}
            for hook, acts in events.items():
                if not isinstance(acts, list) or not all(isinstance(a, dict) for a in acts):
                    return None, f"invalid_value: {offered['events.' + hook]['label']} (Aktionsliste erwartet)"
                if self._nav_only_in(acts):
                    return None, (f"invalid_value: {offered['events.' + hook]['label']} — ein Seitenöffner "
                                  "wirkt nur am Tablet, nicht als Ereignis")
                merged_ev[hook] = [a for a in acts if str(a.get("type") or "").strip() not in ("", "none")]
            patch["events"] = merged_ev
        return patch, ""

    def _page_plugin_settings(self, key: str) -> dict:
        """Einstellungen eines Seiten-Plugins: die Felder des Hosts plus die Seite (Design)."""
        entry = self._page_plugins[key]
        meta = self._library_meta(key)
        host: dict = {}
        if callable(entry.get("settings")):
            try:
                host = entry["settings"]() or {}
            except Exception as e:  # noqa: BLE001
                return {"ok": False, "reason": f"settings_failed: {e}"}
        fields = [dict(f) for f in host.get("fields") or [] if f.get("group") in ("source", "content", "tech")]
        values = dict(host.get("values") or {})
        did = meta["deck_id"]
        deck = self._deck(did) if did else None
        fields += self._plugin_page_fields(key, deck)
        values.update(self._plugin_page_field_values(key, deck))
        return {"ok": True, "key": key, "kind": entry["plugin"], "label": meta["label"], "icon": meta["icon"],
                "deck_id": did, "page": bool(deck and deck.get("plugin") == key),
                "buttons": len((deck or {}).get("items") or []), "source_of": None, "sources": [],
                "groups": [dict(g) for g in self.PLUGIN_GROUPS], "fields": fields, "values": values}

    PLUGIN_LAYOUT_LABELS = {"cols": "Spalten (0 = automatisch)", "button_size": "Kachelgröße (px)",
                            "gap": "Abstand (px)", "font_scale": "Schriftgröße", "show_label": "Name anzeigen",
                            "show_title": "Titel anzeigen", "frame": "Rahmen",
                            "show_category_titles": "Kategorie-Überschriften", "label_pos": "Name-Position"}

    def set_plugin_settings(self, key: str, values: dict) -> dict:
        """Ein Speichervorgang am Button. Ein dabei faelliger Auto-Snapshot entsteht erst, wenn alle
        Felder geschrieben sind (F23, Codex R19: sonst neues Layout mit altem Schalter)."""
        self._snap_hold += 1
        try:
            return self._set_plugin_settings(key, values)
        finally:
            self._snap_hold -= 1
            if not self._snap_hold and self._snap_held:
                self._snap_held = False
                self._snapshot()

    def _set_plugin_settings(self, key: str, values: dict) -> dict:
        """Einstellungen einer Instanz schreiben: nur angebotene Felder. Inhalt ueber die Karte
        (dieselbe Pruefung), Quelle/Technik in die Instanz-Config, Seite in ihr Deck (das
        ``_save`` in die Config zurueckschreibt). Danach die Tasten neu ableiten."""
        cur = self.plugin_settings(key)
        if not cur.get("ok"):
            return cur
        values = values if isinstance(values, dict) else {}
        offered = {f["id"]: f for f in cur["fields"]}
        unknown = [k for k in values if k not in offered]
        if unknown:
            return {"ok": False, "reason": "unknown_fields:" + ",".join(sorted(unknown))}
        if str(key) in self._page_plugins and str(key) not in self._libraries:
            return self._set_page_plugin_settings(str(key), cur, values, offered)
        entry = self._libraries[str(key)]
        lib = entry["get"]()
        card_vals = {k: v for k, v in values.items() if offered[k]["group"] == "content"}
        cfg_patch = {}
        for k, v in values.items():
            if offered[k]["group"] not in ("source", "tech"):
                continue
            if offered[k]["type"] == "list":
                if not isinstance(v, list):
                    return {"ok": False, "reason": f"invalid_value: {offered[k]['label']} (Liste erwartet)"}
                cfg_patch[k] = [str(x).strip() for x in v if str(x).strip()]
            else:
                cfg_patch[k] = str(v or "").strip()
        page_vals = {k: v for k, v in values.items() if offered[k]["group"] == "page"}
        conn_patch, why = self._connection_patch(key, values, offered)
        if conn_patch is None:
            return {"ok": False, "reason": why}
        if "library_dir" in cfg_patch:
            if not cfg_patch["library_dir"]:
                return {"ok": False, "reason": "invalid_value: Ordner leer"}
            # Ein vertippter Ordner wechselt die Quelle nicht (die Tasten bleiben); ein vorhandener,
            # leerer Ordner ist eine bewusste Wahl und darf eine leere Seite ergeben (F14, Codex R5).
            if not Path(cfg_patch["library_dir"]).is_dir():
                return {"ok": False, "reason": "invalid_value: Ordner nicht gefunden"}
        if card_vals:
            res = self.set_library_card(key, card_vals)
            if not res.get("ok"):
                return res
        if page_vals:
            # Plugin-Seite: Erfolg erst, wenn die Instanz-Config die Seite traegt (F13, Codex R5).
            res = self._apply_page_settings(cur["deck_id"], page_vals)
            if not res.get("ok"):
                return res
        if conn_patch:
            # Anbindungen und Ereignisse: Wirkung ab dem naechsten Auftrag, keine Tasten-Folgen.
            if not self._plugin_write_config(lib, **conn_patch):
                return {"ok": False, "reason": "config_not_written"}
        if cfg_patch:
            if not self._plugin_write_config(lib, **cfg_patch):
                return {"ok": False, "reason": "config_not_written"}
            # Neuer Ordner oder neue Dateimuster = bewusster Abgleich (Lauf durch den Ordner),
            # uebrige Technik ohne Tasten-Folgen.
            if any(f in cfg_patch for f in self.PLUGIN_RESCAN_FIELDS):
                self._library_populate(entry, cur["deck_id"], rescan=True)
                self._save(); self._schedule_recompute(); self._publish_cfg()
        # Schalter/Ereignisse/Technik stehen nur in der Instanz-Config: _save sieht sie nicht, also
        # den gedrosselten Snapshot hier anstossen (F23, Codex R18).
        self._snapshot()
        return self.plugin_settings(key)

    def _apply_page_settings(self, deck_id: str, page_vals: dict) -> dict:
        """Seiten-Felder pruefen und anwenden; Erfolg erst, wenn die Instanz-Config sie traegt."""
        deck = self._deck(deck_id)
        if "page_mode" in page_vals and page_vals["page_mode"] not in {m for m, _l in self.PLUGIN_PAGE_MODES}:
            return {"ok": False, "reason": "invalid_value: Ansicht"}
        if "page_categories" in page_vals and not isinstance(page_vals["page_categories"], list):
            return {"ok": False, "reason": "invalid_value: Abschnittsfolge"}
        before = self._page_snapshot(deck)
        self._apply_plugin_page_values(deck, page_vals)
        if not self._commit_plugin_page(deck, before):
            return {"ok": False, "reason": "page_not_written"}
        self._save(); self._publish_cfg()
        return {"ok": True}

    def _set_page_plugin_settings(self, key: str, cur: dict, values: dict, offered: dict) -> dict:
        """Seiten-Plugin: Host-Felder an den Host (er prueft und speichert), Seite wie bei Mediatheken."""
        entry = self._page_plugins[key]
        host_vals = {k: v for k, v in values.items() if offered[k]["group"] != "page"}
        page_vals = {k: v for k, v in values.items() if offered[k]["group"] == "page"}
        if host_vals:
            if not callable(entry.get("set_settings")):
                return {"ok": False, "reason": "read_only"}
            res = entry["set_settings"](host_vals) or {}
            if not res.get("ok"):
                return {"ok": False, "reason": str(res.get("reason") or "not_saved")}
        if page_vals:
            res = self._apply_page_settings(cur["deck_id"], page_vals)
            if not res.get("ok"):
                return res
        self._snapshot()               # F23: Host-Felder sieht _save nicht
        return self.plugin_settings(key)

    def _register_library_integration(self, key: str) -> None:
        """Die Mediathek als Integration im Kategorien-Tab eintragen (idempotent, Label live aus
        der Config) + neu erscheinende Integration einmalig korrekt seeden (dieselbe Regel wie
        ``_load_integrations``: seed_all-Host → an, sonst an wenn ihre Tasten schon in Gebrauch)."""
        entry = self._libraries.get(key) or {}
        meta = self._library_meta(key)
        self.register_integration({
            "id": key, "emoji": meta["icon"], "label": meta["label"], "library": True,
            "description": entry.get("description") or (
                "Mediathek " + meta["label"] + " — der Ordner ist die Wahrheit: Datei rein = Titel da, "
                "Datei raus = weg. Die Tasten leitet das Deck selbst ab; hier stellst du nur ein, wie."),
            "actions": [entry["action_type"]] if entry.get("action_type") else [],
            "monitors": [entry["monitor_type"]] if entry.get("monitor_type") else [],
        })
        if key not in self._integrations_seen:
            self._integrations_seen.add(key)
            self._integrations_enabled |= self._seed_default_enabled({key})
            self._save_integrations()

    def _library_elements(self, key: str) -> dict:
        """Kategorien-Tab-Liste einer Mediathek: je Stil eine Gruppe, je Titel ein Element
        (bid = ``<prefix><track-id>``, ``present`` = Taste existiert). Stop/Wuerfel sind keine
        Elemente — die erzeugt der Generator immer."""
        entry = self._libraries.get(key) or {}
        lib = entry["get"]()
        tracks = lib.library() or []
        if not tracks:
            lib_dir = str((lib.config() or {}).get("library_dir") or "")
            return {"available": False,
                    "reason": ("Kein Ordner konfiguriert (config.json library_dir)" if not lib_dir
                               else f"Ordner leer oder nicht erreichbar: {lib_dir}")}
        styles = lib.styles() or {}
        present = {t["style"] for t in tracks}
        order = [s for s in styles.keys() if s in present] + sorted(s for s in present if s not in styles)
        groups = []
        for sid in order:
            label = str((styles.get(sid) or {}).get("label") or sid)
            items = [{"id": tr["id"], "label": tr.get("title") or tr["id"]}
                     for tr in sorted((x for x in tracks if x["style"] == sid),
                                      key=lambda x: (-x.get("mtime", 0), x["rel"]))]
            groups.append({"key": "style:" + sid, "label": f"{label} — Titel als Tasten", "items": items})
        meta = self._library_meta(key)
        return {"available": True, "groups": groups,
                "note": ("Pool-Kategorie " + meta["category"] + " · Deck " + (meta["deck_id"] or "—")
                         + " · Ordner ist die Wahrheit; Stop + Wuerfel je Stil entstehen immer.")}

    def _library_generate_selected(self, key: str, groups: dict) -> dict:
        """Auswahl der Kategorien-Liste anwenden: angehakt = Taste (wieder) erlaubt, abgewaehlt =
        Taste weg + in ``_removed`` gemerkt (der Ordnerwaechter legt sie nicht neu an). Danach
        einmal ableiten — genau der Weg, den auch der Waechter geht."""
        entry = self._libraries.get(key) or {}
        prefix = str(entry.get("prefix") or "")
        lib = entry["get"]()
        selected = {prefix + str(i) for ids in (groups or {}).values() for i in (ids or [])}
        all_ids = {prefix + str(t["id"]) for t in (lib.library() or [])}
        removed = 0
        for bid in all_ids:
            if bid in selected:
                self._removed.discard(bid)
            else:
                if self._pool_remove(bid, remember=True):
                    removed += 1
                else:
                    self._remember_removed(bid)   # war schon weg → Abwahl trotzdem merken
        before = {b.get("id") for b in self._buttons}
        res = entry["populate"](self._library_meta(key)["deck_id"]) or {}
        after = {b.get("id") for b in self._buttons}
        created = len([b for b in after - before if b.startswith(prefix)])
        updated = max(0, int(res.get("buttons") or 0) - created)
        self._save(); self._schedule_recompute(); self._publish_cfg()
        return {"ok": bool(res.get("ok", True)), "created": created, "updated": updated, "removed": removed,
                "reason": res.get("reason")}

    def register_library_matcher(self, name: str, matcher) -> None:
        """Host-Matcher fuer den Sammel-Abschnitt ``match_section`` einer Mediathek.

        Die Mediathek-Config nennt ihn (``config.json → match_section.match = "<name>"``).
        ``matcher()`` liefert ``{"value": <aktueller Vergleichswert>, "key": key(track) -> str}``
        oder ``None``, wenn der Wert gerade unbekannt ist. Der Abschnitt zeigt alle Titel, deren
        ``key`` dem Wert entspricht (Gross-/Kleinschreibung egal), neueste zuerst. Der Kern
        kennt die Bedeutung nicht — welcher Wert gilt, bestimmt allein der Host."""
        self._library_matchers[str(name)] = matcher

    def _library_match(self, jb) -> Optional[dict]:
        """Sammel-Abschnitt ``match_section`` dieser Mediathek: ``None`` = nicht konfiguriert;
        sonst ``{label, empty_title, value, key}`` — ``value`` leer, wenn der Matcher fehlt,
        scheitert oder keinen Wert kennt (der Abschnitt zeigt dann nur den Leer-Hinweis)."""
        spec = (jb.config() or {}).get("match_section")
        if not isinstance(spec, dict) or not str(spec.get("match") or "").strip():
            return None
        current = None
        matcher = self._library_matchers.get(str(spec.get("match")).strip())
        if matcher is not None:
            try:
                current = matcher()
            except Exception as e:  # noqa: BLE001 - ein Host-Matcher haelt den Abgleich nie an
                log.warning("library matcher %s: %s", spec.get("match"), e)
        current = current if isinstance(current, dict) else {}
        key = current.get("key")
        return {"label": str(spec.get("label") or "🎯 Passend"),
                "empty_title": str(spec.get("empty_title") or "Nichts passend"),
                "value": str(current.get("value") or "").strip() if callable(key) else "",
                "key": key if callable(key) else None}

    def set_library_scan_gate(self, gate) -> None:
        """Host-Tor fuer den Ordnerwaechter aller Mediatheken: ``gate() -> str | None``. Ein Grund
        (z. B. „Live-Fenster") haelt den vollen Ordnerlauf je Takt an; der Waechter prueft dann nur
        noch den billigen Vorfilter (``tree_signature``: Ordner-Zeitstempel + Metadaten) und laeuft
        den Ordner erst, wenn der sich aendert (Neuzugang, Entfernung, Metadaten). ``None`` = wie
        bisher. Der Kern kennt die Bedeutung des Grundes nicht."""
        self._library_scan_gate = gate
        for entry in self._libraries.values():
            self._pass_scan_gate(entry)

    def _pass_scan_gate(self, entry: dict) -> None:
        """Das Host-Tor auch der Mediathek-Instanz geben (``set_scan_gate``): ohne vorbereiteten
        Stand laeuft im Tor kein automatischer Ordnerlauf beim Lesen (Codex R13 F52)."""
        if self._library_scan_gate is None:
            return
        try:
            lib = entry["get"]()
            setter = getattr(lib, "set_scan_gate", None)
            if callable(setter):
                setter(self._library_scan_gate)
        except Exception as e:  # noqa: BLE001
            log.debug("library scan gate weiterreichen: %s", e)

    def _library_scan_paused(self) -> Optional[str]:
        gate = self._library_scan_gate
        if gate is None:
            return None
        try:
            reason = gate()
        except Exception as e:  # noqa: BLE001 - ein Host-Tor haelt den Waechter nie an
            log.debug("library scan gate: %s", e)
            return None
        return str(reason) if reason else None

    def _library_tree_sig(self, lib) -> Optional[str]:
        """Billiger Vorfilter der Mediathek (+ Sammel-Abschnitt). ``None`` = die Instanz kennt
        keinen (Fremd-Mediathek -> voller Lauf wie bisher) ODER sie hat noch keinen
        vorbereiteten Stand (``tree_signature() is None`` -> im Tor kein Lauf, siehe Waechter)."""
        fn = getattr(lib, "tree_signature", None)
        if not callable(fn):
            return None
        tree = fn()
        if tree is None:
            return None
        return str(tree) + self._library_match_sig(lib)

    def _library_match_sig(self, lib) -> str:
        """Teil des Waechter-Fingerabdrucks: der aktuelle Vergleichswert des Sammel-Abschnitts.
        Wechselt er (z. B. andere Kategorie), zieht der Waechter die Tasten nach — die Titel-
        Seite deckt ``library_signature`` ab."""
        match = self._library_match(lib)
        return "" if match is None else "\nmatch|" + match["value"].casefold()

    async def _library_watch_loop(self, key: str) -> None:
        """Ordnerwaechter: alle paar Sekunden den Bibliotheks-Fingerabdruck pruefen; bei Aenderung
        (Datei rein/raus, library.json, styles.json) die Tasten neu ableiten — aufs gemerkte Deck
        (``config.json -> deck_id`` der Mediathek). Ohne library_dir: Leerlauf."""
        while not self._stop.is_set():
            try:
                await asyncio.sleep(_JUKEBOX_WATCH_SEC)
                entry = self._libraries.get(key)
                if not entry:
                    return
                lib = entry["get"]()
                cfg = lib.config()
                if not str(cfg.get("library_dir") or ""):
                    continue
                paused = self._library_scan_paused()
                if paused:
                    # Tor G: im Live-Fenster kein voller Ordnerlauf je Takt. Der Vorfilter
                    # (Ordner-Zeitstempel) erkennt Neuzugaenge/Entfernungen und Metadaten;
                    # erst eine Aenderung loest den vollen Lauf unten aus.
                    tree = await asyncio.to_thread(self._library_tree_sig, lib)
                    if entry.get("paused_reason") != paused:
                        entry["paused_reason"] = paused
                        log.info("Mediathek %s: Ordnerwaechter nur Vorfilter (%s)", key, paused)
                    if tree is None and callable(getattr(lib, "tree_signature", None)):
                        # Kein vorbereiteter Stand (Speicher/Platte) im geschuetzten Fenster:
                        # kein automatischer Lauf, sichtbar gemeldet; ein bewusster Abgleich
                        # (populate) oder das offene Tor holt den Stand (Codex R13 F52).
                        if not entry.get("not_loaded_logged"):
                            entry["not_loaded_logged"] = True
                            log.warning("Mediathek %s: kein vorbereiteter Stand, im Tor nicht gescannt (%s)",
                                        key, paused)
                        continue
                    entry["not_loaded_logged"] = False
                    if (tree is not None and tree == entry.get("tree_sig")
                            and not entry.get("hook_pending")):
                        continue
                    entry["tree_sig"] = tree
                else:
                    if entry.get("paused_reason"):
                        log.info("Mediathek %s: Ordnerwaechter wieder voll", key)
                    entry["paused_reason"] = None
                sig = await asyncio.to_thread(lib.library_signature)
                sig += await asyncio.to_thread(self._library_match_sig, lib)
                if not paused:
                    # Vorfilter-Stand mitfuehren, damit der Eintritt ins Live-Fenster keinen
                    # eigenen Lauf kostet (der Katalog ist nach library_signature frisch).
                    entry["tree_sig"] = await asyncio.to_thread(self._library_tree_sig, lib)
                hook = entry.get("on_change")
                if sig == entry.get("sig"):
                    if hook is not None and entry.get("hook_pending"):
                        # Ein gescheiterter Haken bleibt offen, auch wenn der Abgleich nach dem
                        # Deckel schon lief (Codex R15 F23): jeder Takt versucht ihn erneut, bis
                        # er durchgeht. Schreibt er, aendert sich die Signatur -> normaler Weg.
                        try:
                            await asyncio.to_thread(hook, lib)
                            entry["hook_pending"] = False
                        except Exception as e:  # noqa: BLE001
                            log.debug("library hook %s (offen): %s", key, e)
                    continue
                if hook is not None and entry.get("hook_writes", 0) < _LIBRARY_HOOK_MAX_WRITES:
                    # Host-Haken VOR dem Abgleich (z. B. Titel fuer Neuzugaenge setzen). Aendert er
                    # Metadaten, aendert sich die Signatur — der naechste Takt gleicht dann ab.
                    # Scheitert er (z. B. library.json kurz gesperrt), bleibt die Signatur offen und
                    # der naechste Takt versucht es erneut (Codex R14 F23). Ein Haken, der nie
                    # „fertig" meldet oder immer scheitert, haelt den Abgleich hoechstens ein paar
                    # Takte auf.
                    try:
                        wrote = await asyncio.to_thread(hook, lib)
                        entry["hook_pending"] = False
                    except Exception as e:  # noqa: BLE001 - ein Haken haelt den Waechter nie an
                        log.warning("library hook %s: %s", key, e)
                        entry["hook_pending"] = True
                        wrote = True
                    if wrote:
                        entry["hook_writes"] = entry.get("hook_writes", 0) + 1
                        continue
                entry["hook_writes"] = 0
                first = entry.get("sig") is None
                entry["sig"] = sig
                if first:
                    await asyncio.to_thread(self._repair_library_aliases)
                if (first and not self._library_needs_sync(lib, entry)
                        and self._library_match(lib) is None):
                    # Start: Tasten passen schon zum Ordner -> nichts schreiben. Ein Sammel-
                    # Abschnitt ``match_section`` haengt am Live-Wert des Hosts und wird beim
                    # Start immer einmal abgeglichen.
                    continue
                res = await asyncio.to_thread(entry["populate"], str(cfg.get("deck_id") or ""))
                log.info("Mediathek %s geaendert -> Tasten nachgezogen: %s", key, res)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.debug("library watch %s: %s", key, e)

    async def _jukebox_watch_loop(self) -> None:
        """Kompatibilitaet: der Waechter der Musik-Jukebox (Key ``jukebox``)."""
        await self._library_watch_loop("jukebox")

    DECK_VIEWS = ("all", "newest_favorites", "newest_by_style")
    DECK_VIEW_RECENT_DEFAULT = 5     # ``newest_favorites`` ohne ``recent_section``: so viele Neueste

    def _library_config_view(self, lib) -> str:
        """``config.json → deck_view`` der Mediathek; Unbekanntes = ``all`` (wie bisher)."""
        try:
            view = str((lib.config() or {}).get("deck_view") or "all").strip().lower()
        except Exception:  # noqa: BLE001
            view = "all"
        return view if view in self.DECK_VIEWS else "all"

    def _library_deck_view(self, lib, prefix: str = "") -> str:
        """Aktive Deck-Sicht: die per Taste umgeschaltete (``library_view``, nur im Speicher),
        sonst die aus der Config."""
        over = self._library_view_override.get(str(prefix or ""))
        if over in self.DECK_VIEWS:
            return over
        return self._library_config_view(lib)

    @staticmethod
    def _library_rows(lib, refresh: bool = True) -> list:
        """``lib.library(refresh=…)`` — Fremd-Mediatheken ohne den Parameter liefern wie bisher."""
        try:
            return lib.library(refresh=refresh) or []
        except TypeError:
            return lib.library() or []

    def _library_populate(self, entry: dict, deck_id: str, *, rescan: bool) -> dict:
        """``populate`` der Mediathek ohne Ordnerlauf (``rescan=False``); ein Host-``populate``,
        das den Parameter nicht kennt, laeuft wie bisher (dann mit Lauf, sichtbar im Log)."""
        try:
            return entry["populate"](deck_id, rescan=rescan) or {}
        except TypeError:
            log.info("populate %s kennt rescan nicht - voller Abgleich", entry.get("prefix"))
            return entry["populate"](deck_id) or {}

    def _library_entry(self, key: str = "", prefix: str = "") -> "tuple[str, Optional[dict]]":
        """Angemeldete Mediathek per Schluessel, sonst per Tasten-Praefix."""
        if key and key in self._libraries:
            return key, self._libraries[key]
        for k, e in self._libraries.items():
            if prefix and str(e.get("prefix") or "") == str(prefix):
                return k, e
        return "", None

    DECK_VIEW_LABELS = {"all": "alle Titel", "newest_favorites": "Neueste + Favoriten",
                        "newest_by_style": "Neueste in Kategorien"}

    def _act_library_view(self, action: dict, btn: dict) -> dict:
        """Deck-Sicht einer Mediathek umschalten (Richard 29.10.2026): ``mode: toggle`` (Default)
        wechselt zwischen „alle Titel" und der Config-Sicht, ``mode: set`` + ``view`` setzt eine
        Sicht, ``mode: reset`` kehrt zur Config zurueck. Jeder Wechsel zieht die Tasten sofort
        nach (bewusster Klick = voller Abgleich erlaubt). Gilt bis zum naechsten Wechsel oder
        Neustart — die Config bleibt die Wahrheit fuer den Normalfall."""
        key, entry = self._library_entry(str(action.get("library") or ""), str(action.get("prefix") or ""))
        if entry is None:
            return {"success": False, "message": "Mediathek nicht angemeldet"}
        prefix = str(entry.get("prefix") or "")
        lib = entry["get"]()
        mode = str(action.get("mode") or "toggle").strip().lower()
        base = self._library_config_view(lib)
        if mode == "reset":
            self._library_view_override.pop(prefix, None)
        elif mode == "set":
            view = str(action.get("view") or "all").strip().lower()
            if view not in self.DECK_VIEWS:
                return {"success": False, "message": f"Unbekannte Deck-Sicht: {view}"}
            self._library_view_override[prefix] = view
        elif self._library_view_override.get(prefix):
            self._library_view_override.pop(prefix, None)
        else:
            self._library_view_override[prefix] = "all" if base != "all" else base
        active = self._library_deck_view(lib, prefix)
        try:
            # Ansichtswechsel = Tasten aus dem vorbereiteten Stand ableiten, kein Ordnerlauf (R18 F54).
            res = self._library_populate(entry, str((lib.config() or {}).get("deck_id") or ""), rescan=False)
        except Exception as e:  # noqa: BLE001 — die Sicht ist umgeschaltet, nur die Tasten hinken
            log.warning("Deck-Sicht %s: Abgleich fehlgeschlagen: %s", key, e)
            return {"success": False, "message": f"Deck-Sicht {active}, Abgleich fehlgeschlagen: {e}"}
        if res.get("reason") == "catalog_not_loaded":
            # Kein vorbereiteter Stand (R20 F54): Sicht zuruecknehmen, Anzeige bleibt wahr.
            self._library_view_override.pop(prefix, None)
            return {"success": False, "message": "Kein vorbereiteter Stand – erst Abgleich (Bibliothek neu einlesen)"}
        return {"success": True, "message": f"Deck-Sicht: {self.DECK_VIEW_LABELS.get(active, active)}", "view": active}

    def _mon_library_view(self, mon: dict, btn: dict) -> Any:
        key, entry = self._library_entry(str(mon.get("library") or ""), str(mon.get("prefix") or ""))
        if entry is None:
            return None
        return self._library_deck_view(entry["get"](), str(entry.get("prefix") or ""))

    # ── Mediathek-Suche (Richard 29.10.2026): feste Trefferplaetze fuer Tablet UND Elgato ─────
    SEARCH_SLOTS_MAX = 48
    SEARCH_ICON = "🔍"

    @staticmethod
    def _library_search_slots(lib) -> int:
        """``config.json → search_slots``: Anzahl fester Trefferplaetze (0/fehlt = Suche aus)."""
        try:
            n = int((lib.config() or {}).get("search_slots") or 0)
        except (TypeError, ValueError):
            n = 0
        return max(0, min(int(DeckCoreService.SEARCH_SLOTS_MAX), n))

    @staticmethod
    def _search_text(t: dict, styles: dict, fields: "tuple[str, ...]" = ()) -> str:
        """Durchsuchter Text eines Titels: Titel, Urheber, Pfad, Stil — plus die Felder aus
        ``config.json → search_fields`` der Mediathek (Zeile oder ``meta``), z. B. der volle
        gesprochene Text einer TTS-Nachricht (Richard 03.11.2026: „nach Woertern suchen, Titel
        alleine sagt bei den Nipples nix“)."""
        style = str(t.get("style") or "")
        label = str((styles.get(style) or {}).get("label") or "") if isinstance(styles, dict) else ""
        meta = t.get("meta") if isinstance(t.get("meta"), dict) else {}
        extra = " ".join(str(t.get(k) or meta.get(k) or "") for k in fields)
        return " ".join(str(t.get(k) or "") for k in ("title", "artist", "rel", "file")).casefold() \
            + " " + style.casefold() + " " + label.casefold() + " " + extra.casefold()

    def library_search(self, key: str = "", prefix: str = "", q: str = "") -> dict:
        """Suchtext einer Mediathek setzen (leer = loeschen). Treffer kommen aus dem vorbereiteten
        Katalog (``library()``, kein Ordnerlauf), alle Woerter muessen vorkommen (Titel, Urheber,
        Stil, Dateiname), neueste zuerst; nur die ersten ``search_slots`` liegen auf Plaetzen.
        Jeder Aufruf erhoeht die Laufnummer ``gen`` — die Plaetze tragen ``gen:track`` als
        Anzeigewert, ein Druck mit anderem Wert wird abgelehnt. Nichts wird gespeichert."""
        key, entry = self._library_entry(key, prefix)
        if entry is None:
            return {"ok": False, "reason": "unknown_library"}
        prefix = str(entry.get("prefix") or "")
        lib = entry["get"]()
        slots = self._library_search_slots(lib)
        q = " ".join(str(q or "").split())
        toks = q.casefold().split()
        # Laufnummer beim EINGANG reservieren (Codex R18 F55): eine aeltere Anfrage, die spaeter
        # fertig wird, darf eine neuere nie ueberschreiben — sie wird verworfen, nicht veroeffentlicht.
        with self._search_lock:
            gen = int(self._search_gen.get(prefix) or 0) + 1
            self._search_gen[prefix] = gen
        hits: list = []
        total = 0
        if toks and slots > 0:
            try:
                styles = lib.styles() or {}
            except Exception:  # noqa: BLE001
                styles = {}
            try:
                raw_fields = (lib.config() or {}).get("search_fields") or []
            except Exception:  # noqa: BLE001
                raw_fields = []
            fields = tuple(str(f) for f in raw_fields if str(f or "").strip()) if isinstance(raw_fields, list) else ()
            # Nur der vorbereitete Stand (R18 F54): kein Vorfilter, kein Lauf beim Tippen.
            rows = [t for t in self._library_rows(lib, refresh=False)
                    if all(tok in self._search_text(t, styles, fields) for tok in toks)]
            rows.sort(key=lambda t: (-float(t.get("added_at") or t.get("mtime") or 0), str(t.get("rel") or "")))
            total = len(rows)
            hits = rows[:slots]
        visuals = [self._search_hit_visual(entry, t, styles if toks and slots > 0 else {}) for t in hits]
        with self._search_lock:
            if gen < int(self._search_gen.get(prefix) or 0):
                return {"ok": True, "library": key, "q": q, "gen": gen, "total": total, "shown": len(hits),
                        "slots": slots, "superseded": True}
            self._library_search[prefix] = {"q": q, "gen": gen, "hits": hits, "visuals": visuals,
                                            "total": total, "slots": slots}
        self._schedule_recompute()
        return {"ok": True, "library": key, "q": q, "gen": gen, "total": total, "shown": len(hits), "slots": slots}

    def library_search_state(self, key: str = "", prefix: str = "") -> dict:
        """Aktueller Suchstand einer Mediathek (read-only, fuer Hosts/Seiten)."""
        key, entry = self._library_entry(key, prefix)
        if entry is None:
            return {"ok": False, "reason": "unknown_library"}
        st = self._library_search.get(str(entry.get("prefix") or "")) or {}
        return {"ok": True, "library": key, "q": str(st.get("q") or ""), "gen": int(st.get("gen") or 0),
                "total": int(st.get("total") or 0), "slots": int(st.get("slots") or 0),
                "hits": [{"id": t.get("id"), "title": t.get("title"), "style": t.get("style")}
                         for t in (st.get("hits") or [])]}

    def _act_library_search(self, action: dict, btn: dict) -> dict:
        """``mode: set`` (Default): der Suchtext ist der mitgeschickte Anzeigewert des Drucks
        (Suchfeld am Web-Deck tippt ueber denselben Druck-Pfad); ``mode: clear`` loescht."""
        mode = str(action.get("mode") or "set").strip().lower()
        text = "" if mode == "clear" else str(getattr(self._tls, "press_shown", None) or "")
        res = self.library_search(str(action.get("library") or ""), str(action.get("prefix") or ""), text)
        if not res.get("ok"):
            return {"success": False, "message": "Mediathek nicht angemeldet"}
        if res.get("superseded"):
            return {"success": True, "message": "Suche ueberholt - neuerer Text gilt"}
        if not res["q"]:
            return {"success": True, "message": "Suche geloescht"}
        return {"success": True, "message": f"Suche „{res['q']}“: {res['total']} Treffer"}

    def _search_hit_visual(self, entry: dict, t: dict, styles: dict) -> dict:
        """Darstellung eines Trefferplatzes, einmal je Suche berechnet (nicht je Takt): ``label`` =
        Titel (gross im Panel), ``meta`` = Herkunft in einer Zeile (Stream-Datum, Spiel, Anlass,
        Stil), ``title`` = kurzer Tastentext fuer das echte Stream Deck (Titel + Stream-Datum)."""
        name = _artist_title(t)
        src = str(t.get("source_date") or "")
        stream = f"Stream {src[8:10]}.{src[5:7]}." if len(src) >= 10 else ""
        m = t.get("meta") or {}
        style = str(t.get("style") or "")
        style_label = str((styles.get(style) or {}).get("label") or style) if isinstance(styles, dict) else style
        meta = " · ".join(p for p in (stream, str(m.get("game") or "").strip(),
                                      str(m.get("occasion") or "").strip(), style_label) if p)
        star = "⭐ " if t.get("favorite") else ""
        return {"label": star + name, "meta": meta,
                "title": star + name[:26] + (f"\n{stream}" if stream else ""),
                "icon": str(entry.get("fallback_icon") or "🎵"),
                "image": str(t.get("cover_url") or ""), "color": "accent"}

    def _search_slot_stamp(self, st: dict, slot: int) -> str:
        hits = st.get("hits") or []
        if 1 <= slot <= len(hits):
            return f"{int(st.get('gen') or 0)}:{hits[slot - 1].get('id')}"
        return ""

    def _mon_library_find(self, mon: dict, btn: dict) -> Any:
        """Darstellung + Kennung eines Trefferplatzes (``slot`` 1..N), des Hinweises (``slot`` 0:
        leer / keine Treffer / Ueberlauf) oder des Suchfelds (``slot`` ``input``: Wert = Suchtext)."""
        key, entry = self._library_entry(str(mon.get("library") or ""), str(mon.get("prefix") or ""))
        if entry is None:
            return None
        st = self._library_search.get(str(entry.get("prefix") or "")) or {}
        q, total, hits = str(st.get("q") or ""), int(st.get("total") or 0), st.get("hits") or []
        slot = mon.get("slot")
        if slot == "input":
            return {"visual": {"title": q, "icon": self.SEARCH_ICON, "color": "accent" if q else "off"}, "value": q}
        try:
            n = int(slot or 0)
        except (TypeError, ValueError):
            n = 0
        if n <= 0:
            slots = int(st.get("slots") or self._library_search_slots(entry["get"]()))
            if not q:
                vis = {"title": "Suche leer\n(tippen)", "icon": self.SEARCH_ICON, "color": "off"}
            elif total == 0:
                vis = {"title": f"keine Treffer\n{q}", "icon": "∅", "color": "warn"}
            elif total > slots:
                vis = {"title": f"{slots} von {total}\ngenauer tippen", "icon": "⋯", "color": "warn"}
            else:
                vis = {"title": f"{total} Treffer\n{q}", "icon": self.SEARCH_ICON, "color": "accent"}
            return {"visual": vis, "value": f"{int(st.get('gen') or 0)}:hint"}
        if n > len(hits):
            return {"visual": {"title": "", "icon": "·", "image": "", "color": "off"}, "value": ""}
        visuals = st.get("visuals") or []
        vis = visuals[n - 1] if n - 1 < len(visuals) else self._search_hit_visual(entry, hits[n - 1], {})
        return {"visual": vis, "value": self._search_slot_stamp(st, n)}

    def _act_library_find(self, action: dict, btn: dict) -> dict:
        """Trefferplatz spielen — nur, wenn der mitgeschickte Anzeigewert (``gen:track``) dem
        aktuellen Treffer des Platzes entspricht. Ohne Wert oder mit altem Wert wird abgelehnt,
        nie auf den aktuellen Stand ausgewichen (Codex Plan-Runde 29.10.2026)."""
        key, entry = self._library_entry(str(action.get("library") or ""), str(action.get("prefix") or ""))
        if entry is None:
            return {"success": False, "message": "Mediathek nicht angemeldet"}
        shown = getattr(self._tls, "press_shown", None)
        if not shown:
            return {"success": False, "message": "Anzeigewert fehlt – Taste neu laden"}
        try:
            n = int(action.get("slot") or 0)
        except (TypeError, ValueError):
            n = 0
        st = self._library_search.get(str(entry.get("prefix") or "")) or {}
        expected = self._search_slot_stamp(st, n)
        if not expected:
            return {"success": False, "message": "Leerer Platz"}
        if str(shown) != expected:
            return {"success": False, "message": "Treffer haben gewechselt – nochmal druecken"}
        atype = str(entry.get("action_type") or "")
        handler = self._action_handlers.get(atype)
        if handler is None:
            return {"success": False, "message": f"Mediathek ohne Wiedergabe-Aktion ({atype or 'keine'})"}
        tid = str(st["hits"][n - 1].get("id") or "")
        res = handler({"type": atype, "mode": "toggle", "track": tid, **(entry.get("bind") or {})}, btn) or {}
        return {"success": bool(res.get("success")), "message": str(res.get("message") or "")}

    def _library_deck_track_ids(self, lib, tracks: list, prefix: str) -> set:
        """Track-Kennungen, die die Deck-Sicht zeigt: ``all`` = alle; ``newest_favorites`` und
        ``newest_by_style`` = Favoriten + die juengsten N (wie ``populate_library``); in
        ``newest_by_style`` behalten Stile aus ``recent_exclude_styles`` alle ihre Titel
        (Festbestand wie Ansagen, kein Strom von Neuem)."""
        view = self._library_deck_view(lib, prefix)
        if view == "all":
            return {t["id"] for t in tracks}
        cfg = lib.config() or {}
        try:
            recent_n = int(cfg.get("recent_section") or 0)
        except (TypeError, ValueError):
            recent_n = 0
        recent_n = recent_n if recent_n > 0 else int(self.DECK_VIEW_RECENT_DEFAULT)
        skip = {str(x) for x in (cfg.get("recent_exclude_styles") or [])}
        by_added = sorted(tracks, key=lambda x: (-float(x.get("added_at") or x.get("mtime") or 0), x["rel"]))
        ids = {t["id"] for t in by_added if t.get("favorite") and prefix + t["id"] not in self._removed}
        recents = [t for t in by_added if prefix + t["id"] not in self._removed
                   and t.get("style") not in skip][:recent_n]
        ids |= {t["id"] for t in recents}
        if view == "newest_by_style":
            ids |= {t["id"] for t in tracks if t.get("style") in skip and prefix + t["id"] not in self._removed}
        return ids

    def _library_needs_sync(self, lib, entry: dict) -> bool:
        """True, wenn Pool und Bibliothek auseinanderliegen (Track ohne Taste / Taste ohne Track /
        Taste in veralteter Pool-Kategorie). Bewusst abgewaehlte Tracks (``_removed``) zaehlen nicht
        als fehlend. In der Deck-Sicht ``newest_favorites`` zaehlen nur deren Tracks."""
        prefix = str(entry.get("prefix") or "jb_")
        meta = str(entry.get("meta_prefix") or "_jukebox")
        try:
            mine = [b for b in self._buttons if str(b.get("id") or "").startswith(prefix)]
            have = {str(b.get(meta + "_track") or "") for b in mine if b.get(meta + "_track")}
            all_tracks = lib.library()
            tracks = {t["id"]: t for t in all_tracks}
            shown = self._library_deck_track_ids(lib, all_tracks, prefix)
            want = {tid for tid in tracks if tid in shown and prefix + tid not in self._removed}
            if have != want or any(meta + "_cover" not in b for b in mine if b.get(meta + "_track")):
                return True
            # Titel oder Cover geaendert, waehrend niemand zusah (z. B. vor dem ersten Takt nach
            # einem Neustart gesetzt): die Taste traegt noch den alten generierten Stand.
            for b in mine:
                tr = tracks.get(str(b.get(meta + "_track") or ""))
                if tr is None:
                    continue
                gen = b.get(meta + "_gen_title") or {}
                if "label" in gen and gen["label"] != tr.get("title"):
                    return True
                if str(b.get(meta + "_cover") or "") != str(tr.get("cover_url") or ""):
                    return True
            cat = self.library_category(lib, str(entry.get("fallback_label") or ""))
            return any(b.get("pool_cat") != cat for b in mine)
        except Exception:  # noqa: BLE001
            return False

    def _jukebox_needs_sync(self, jb) -> bool:
        return self._library_needs_sync(jb, {"prefix": "jb_", "meta_prefix": "_jukebox"})

    def mediaplayer_adjust(self, slot: str, eq: dict) -> dict:
        """Bild-Equalizer LIVE am laufenden mpv-Slot setzen (IPC) — fürs Echtzeit-Tunen im Editor."""
        try:
            from . import mediaplayer as _mp
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "message": str(e)}
        return _mp.adjust(slot or "media", eq or {})

    # ── Media-Player (mpv) Config (runtime/media_player.json) + Status ─────────────────────────
    def _mediaplayer_cfg(self) -> dict:
        if getattr(self, "_mp_cfg", None) is None:
            f = self._runtime / "media_player.json"
            try:
                self._mp_cfg = json.loads(f.read_text("utf-8")) if f.exists() else {}
            except Exception:  # noqa: BLE001
                self._mp_cfg = {}
        return self._mp_cfg

    def mediaplayer_set_config(self, *, mpv_path: Optional[str] = None) -> dict:
        cfg = self._mediaplayer_cfg()
        if mpv_path is not None:
            cfg["mpv_path"] = str(mpv_path).strip()
        self._mp_cfg = cfg
        try:
            (self._runtime / "media_player.json").write_text(
                json.dumps(cfg, indent=2, ensure_ascii=False), "utf-8")
        except Exception as e:  # noqa: BLE001
            log.warning("media_player.json nicht speicherbar: %s", e)
        return dict(cfg)

    def mediaplayer_status(self) -> dict:
        cfg = self._mediaplayer_cfg() or {}
        try:
            from . import mediaplayer as _mp
            st = _mp.status(cfg.get("mpv_path") or None)
        except Exception as e:  # noqa: BLE001
            return {"available": False, "error": str(e), "mpv_path": cfg.get("mpv_path") or ""}
        st["configured_path"] = cfg.get("mpv_path") or ""
        return st

    _MEDIA_EXTS = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".gif", ".ts", ".flv", ".wmv", ".mpg", ".mpeg"}

    def mediaplayer_browse(self, dir_path: str = "") -> dict:
        """Verzeichnis listen (Unterordner + Videodateien) für den In-App-Datei-Browser des
        play_media-Editors — robuster Ersatz für den unzuverlässigen OS-Dialog. Lokal-only
        (127.0.0.1) → Dateisystem-Browsing ist im Operator-Kontext ok. ``dir_path`` leer →
        Startordner (Home). Liefert {dir, parent, folders[], files[], drives[]}."""
        import os
        raw = str(dir_path or "").strip().strip('"')
        try:
            p = Path(raw).expanduser() if raw else Path.home()
            if not p.exists():
                p = p.parent if p.parent.exists() else Path.home()
            if p.is_file():               # versehentlich eine Datei → ihr Ordner
                p = p.parent
        except Exception:  # noqa: BLE001
            p = Path.home()
        folders: list = []
        files: list = []
        try:
            for entry in sorted(p.iterdir(), key=lambda e: e.name.lower()):
                try:
                    if entry.name.startswith(".") or entry.name.startswith("$"):
                        continue
                    if entry.is_dir():
                        folders.append({"name": entry.name, "path": str(entry)})
                    elif entry.suffix.lower() in self._MEDIA_EXTS:
                        files.append({"name": entry.name, "path": str(entry)})
                except (OSError, PermissionError):
                    continue
        except (OSError, PermissionError):
            pass
        drives: list = []
        if os.name == "nt":
            import string
            for d in string.ascii_uppercase:
                dp = f"{d}:\\"
                if os.path.exists(dp):
                    drives.append(dp)
        parent = str(p.parent) if str(p.parent) != str(p) else ""
        return {"dir": str(p), "parent": parent, "folders": folders, "files": files, "drives": drives}

    def _act_hotkey(self, action: dict, btn: dict) -> dict:
        # Makro/Tastenkürzel SYSTEM-WEIT senden (wie ein Stream Deck) — löst globale Hotkeys auch
        # im Hintergrund aus (TikTok Live Studio, OBS …). Zwei Formen:
        #   • Einzel-Kombo:  {"keys": "ctrl+shift+1"}
        #   • Makro (mehrere Schritte nacheinander):
        #       {"steps": [{"keys": "ctrl+1"}, {"keys": "ctrl+2", "delay": 250}]}
        #     ``delay`` = Pause NACH dem Schritt in ms (0..5000, Default 40). Press läuft in
        #     to_thread → die Sleeps blockieren keine andere Verarbeitung.
        # ``send_via`` (optional, gilt fürs ganze Makro): "driver" = Interception-Hardware-Treiber
        #   (für Apps, die OS-injizierte Tasten verwerfen, z.B. TikTok Live Studio); sonst SendInput.
        send_via = str(action.get("send_via") or "").strip().lower()
        tag = "🛡 " if send_via == "driver" else ""
        steps = action.get("steps")
        if isinstance(steps, list) and steps:
            import time
            done = total = 0
            parts: list[str] = []
            real = [s for s in steps if str((s or {}).get("keys") or "").strip()]
            for i, step in enumerate(real):
                spec = str((step or {}).get("keys") or "").strip()
                total += 1
                vks = _parse_hotkey(spec)
                ok = self._send_combo(vks, send_via=send_via) if vks else False
                if ok:
                    done += 1
                parts.append(spec if ok else f"{spec}✗")
                if i < len(real) - 1:                      # nach dem letzten Schritt nicht warten
                    try:
                        d = int((step or {}).get("delay", 40))
                    except (TypeError, ValueError):
                        d = 40
                    d = max(0, min(5000, d))
                    if d:
                        time.sleep(d / 1000.0)
            if total == 0:
                return {"success": False, "message": "Makro ohne gültige Schritte"}
            msg = f"{tag}Makro: {' -> '.join(parts)}"
            if done < total and send_via == "driver":
                msg += "  (Hardware-Treiber nicht bereit? Im Makro-Editor kalibrieren)"
            return {"success": done == total, "message": msg}
        # Einzel-Kombo (Back-compat)
        spec = str(action.get("keys") or action.get("combo") or "").strip()
        vks = _parse_hotkey(spec)
        if not vks:
            return {"success": False, "message": f"Hotkey nicht erkannt: {spec or '(leer)'}"}
        ok = self._send_combo(vks, send_via=send_via)
        if ok:
            return {"success": True, "message": f"{tag}Hotkey: {spec}"}
        if send_via == "driver":
            return {"success": False, "message": "Hardware-Treiber nicht bereit (Interception?) — im Makro-Editor prüfen/kalibrieren"}
        return {"success": False, "message": "Hotkey nur unter Windows"}

    # ── Sende-Weg-Dispatch (SendInput · Interception-Treiber · Arduino-HID-Chip) ──────────────
    def _send_combo(self, vks: list, *, send_via: str = "", hold_ms: int = 18) -> bool:
        """Eine VK-Kombo senden. Drei gleichwertige Wege über ``send_via``: ``"driver"`` → Interception
        (echte Hardware-Scancodes im Kernel); ``"arduino"`` → externer USB-HID-Chip (echtes Keyboard-
        Gerät, layout-treu via Token); sonst Standard ``_send_vk_combo`` (SendInput). Bei explizit
        gewähltem Hardware-Weg KEIN stiller SendInput-Fallback (sonst „Erfolg" gemeldet, obwohl die
        Ziel-App nichts bekommt) → False, wenn der Weg nicht bereit ist."""
        via = str(send_via).strip().lower()
        if via == "arduino":
            toks = _vks_to_tokens(vks)
            if toks is None:
                return False
            akb = self._get_arduino()
            if akb is None:
                return False
            return bool(akb.send_chord(toks))
        if via == "driver":
            scans = _vks_to_scans(vks)
            if scans is None:
                return False
            itc = self._get_interception()
            if itc is None:
                return False
            hwid = (self._interception_cfg() or {}).get("keyboard_hwid") or None
            return bool(itc.send_scancodes(scans, hold_ms=hold_ms, prefer_hwid=hwid))
        return _send_vk_combo(vks, hold_ms=hold_ms)

    # ── Interception-Treiber: Config (runtime/interception.json) + Status/Kalibrierung ─────────
    def _interception_cfg(self) -> dict:
        if self._itc_cfg is None:
            f = self._runtime / "interception.json"
            try:
                self._itc_cfg = json.loads(f.read_text("utf-8")) if f.exists() else {}
            except Exception:  # noqa: BLE001
                self._itc_cfg = {}
        return self._itc_cfg

    def _save_interception_cfg(self) -> None:
        f = self._runtime / "interception.json"
        try:
            f.write_text(json.dumps(self._itc_cfg or {}, indent=2, ensure_ascii=False), "utf-8")
        except Exception as e:  # noqa: BLE001
            log.warning("interception.json nicht speicherbar: %s", e)

    def _get_interception(self):
        """Lazy-Singleton des Interception-Wrappers (Modul ist optional)."""
        try:
            from . import interception as _itc_mod
        except Exception:  # noqa: BLE001
            return None
        dll_path = (self._interception_cfg() or {}).get("dll_path") or None
        if self._interception is None:
            self._interception = _itc_mod.Interception(dll_path=dll_path)
        else:
            self._interception.configure(dll_path)
        return self._interception

    def interception_set_config(self, *, dll_path: Optional[str] = None,
                                keyboard_hwid: Optional[str] = None) -> dict:
        """DLL-Pfad und/oder kalibrierte Tastatur-Hardware-ID setzen (nur übergebene Felder)."""
        cfg = self._interception_cfg()
        if dll_path is not None:
            cfg["dll_path"] = str(dll_path).strip()
        if keyboard_hwid is not None:
            cfg["keyboard_hwid"] = str(keyboard_hwid).strip()
        self._itc_cfg = cfg
        self._save_interception_cfg()
        if self._interception is not None:
            self._interception.configure(cfg.get("dll_path") or None)
        self._itc_probe.invalidate()
        self._itc_state_cache = (None, 0.0)
        return dict(cfg)

    def interception_calibrate(self, timeout_ms: int = 8000) -> dict:
        """Wartet auf einen echten Tastendruck, merkt sich die Hardware-ID der Tastatur und gibt sie
        zurück. Blockiert bis ``timeout_ms`` → vom Host in einen Thread auslagern."""
        itc = self._get_interception()
        if itc is None:
            return {"ok": False, "error": "Interception-Modul nicht ladbar"}
        res = itc.learn_keyboard(timeout_ms=int(timeout_ms or 8000))
        self._itc_probe.invalidate()
        if not res:
            return {"ok": False, "error": itc.last_error or "kein Tastendruck erkannt (Timeout)"}
        dev, hwid = res
        self.interception_set_config(keyboard_hwid=hwid or "")
        return {"ok": True, "device": dev, "keyboard_hwid": hwid or ""}

    ITC_STATUS_WAIT_S = 1.5   # so lange wartet eine Status-Anfrage höchstens auf die Treiber-Probe

    def _interception_probe(self) -> dict:
        """Läuft im Probe-Arbeiter (``self._itc_probe``) — darf blockieren, die Anfrage tut es nicht."""
        itc = self._get_interception()
        if itc is None:
            return {"available": False, "keyboards": [], "error": "Modul nicht ladbar", "resolved_dll": ""}
        res = itc.probe()
        res["resolved_dll"] = itc.resolved_path
        return res

    def interception_status(self, wait: Optional[float] = None) -> dict:
        """Treiber-/Kalibrier-Status für den Makro-Editor. Blockiert NIE länger als ``wait``
        (Default ``ITC_STATUS_WAIT_S``): die Treiber-Probe läuft in einem eigenen Arbeiter. Ist noch
        kein Ergebnis da (oder hängt die Probe), kommt ``pending: True`` mit ``available: False``
        und einem erklärenden ``error`` — die Ansicht zeigt dann „unbekannt"."""
        cfg = self._interception_cfg() or {}
        snap = self._itc_probe.get(self.ITC_STATUS_WAIT_S if wait is None else float(wait))
        res = snap.get("value")
        out = {"dll_path": cfg.get("dll_path") or "", "keyboard_hwid": cfg.get("keyboard_hwid") or ""}
        if res is None:
            run = snap.get("running_s") or 0.0
            err = snap.get("error") or (f"Status unbekannt — Treiber-Abfrage läuft seit {run:.0f} s"
                                        if run else "Status unbekannt")
            out.update({"available": False, "pending": not snap.get("error"), "resolved_dll": "",
                        "keyboards": [], "error": err, "running_s": run})
            return out
        avail = bool(res.get("available"))
        out.update({
            "available": avail,
            "pending": False,
            "resolved_dll": res.get("resolved_dll") or "",
            "keyboards": [{"device": d, "hwid": h} for d, h in (res.get("keyboards") or [])],
            "error": "" if avail else (res.get("error") or ""),
            "age_s": snap.get("age_s"),
            "running_s": snap.get("running_s") or 0.0,
        })
        return out

    def _act_obs(self, action: dict, btn: dict) -> dict:
        # OBS direkt (obs-websocket) — Szene wechseln / Quelle ein-aus / Stream / Aufnahme.
        sub = str(action.get("obs_action") or "scene")
        if sub == "scene":
            return self._obs.set_scene(action.get("scene", ""))
        if sub == "source_toggle":
            return self._obs.set_source_visible(action.get("source", ""),
                                                action.get("mode", "toggle"),
                                                action.get("scene", ""))
        if sub == "stream":
            return self._obs.stream(action.get("mode", "toggle"))
        if sub == "record":
            return self._obs.record(action.get("mode", "toggle"))
        return {"success": False, "message": f"Unbekannte obs_action: {sub}"}

    def _act_obsbot(self, action: dict, btn: dict) -> dict:
        # OBSBOT-Kamera direkt via rohes UVC (KEINE OBSBOT-Software) — Schwenken/Zoom/Zentrieren/Tracking.
        # ⚠ OBSBOT Center darf NICHT laufen (greift sonst dieselbe Kamera) und die Cam muss in OBS o.ä. als
        #   Quelle aktiv sein. Presets/Framing/Mirror/Record sind via UVC (noch) nicht kartiert (melden ehrlich).
        sub = str(action.get("obsbot_action") or "recenter")
        dev = action.get("device") or action.get("cam") or None
        def _on() -> bool:
            v = action.get("mode", action.get("value", 1))
            return v if isinstance(v, bool) else str(v).strip().lower() in ("1", "on", "true", "an", "ja", "yes")
        ob = self._obsbot
        if sub == "recenter":     return ob.recenter(dev)
        if sub == "reconnect":    return ob.reconnect()   # hängenden Kamera-Zugriff abmelden (gerätelos)
        if sub == "wake":         return ob.wake(dev)
        if sub == "sleep":        return ob.sleep(dev)
        if sub == "zoom":         return ob.set_zoom(action.get("value", action.get("zoom", 0)), dev)
        if sub == "view":         return ob.set_view(action.get("value", action.get("mode", 0)), dev)
        if sub == "mirror":       return ob.set_mirror(_on(), dev)
        if sub == "gimbal":       return ob.gimbal_move(action.get("pan", 0), action.get("pitch", 0), action.get("speed", 1), dev)
        if sub == "gimbal_get":   return ob.gimbal_get(dev)   # Position LESEN (fuer "Position merken")
        if sub == "gimbal_dir":   return ob.gimbal_dir(action.get("direction", "up"), action.get("speed", 50), dev)
        if sub in ("tracking", "ai_lock"):
            how = str(action.get("mode", "")).strip().lower()
            if how == "toggle":   return ob.tracking_toggle(dev)
            if how == "pause":    return ob.tracking_pause(dev)    # aus + Zustand merken
            if how == "resume":   return ob.tracking_resume(dev)   # nur an, wenn vorher an
            return ob.tracking(_on(), dev)
        if sub == "ai_mode":      return ob.ai_mode(action.get("value", action.get("mode", 0)), dev)
        if sub == "framing":      return ob.framing(action.get("value", action.get("mode", 0)), dev)
        if sub == "track_speed":  return ob.tracking_speed(action.get("value", action.get("mode", 1)), dev)
        if sub == "preset":       return ob.preset(action.get("index", action.get("value", 0)), dev)
        if sub == "record":       return ob.record(_on(), dev)
        if sub == "snapshot":     return ob.snapshot(dev)
        if sub == "select":       return ob.select_device(action.get("index", action.get("value", 0)))
        if sub == "raw":          return ob.send(str(action.get("address") or ""), *(action.get("args") or []))
        return {"success": False, "message": f"Unbekannte obsbot_action: {sub}"}

    def obsbot_status(self, probe: bool = False) -> dict:
        """Best-effort-Status der OBSBOT-UVC-Anbindung (für die UI: ist eine Cam lesbar? letzter Send?)."""
        return self._obsbot.status()

    def obsbot_reconnect(self) -> dict:
        """Festgefahrenen OBSBOT-Kamera-Zugriff abmelden und einen frischen COM-Worker starten.

        Gegenstück zu ``state=wedged``: Ein in COM verkeilter Thread ist aus Python nicht
        abbrechbar, deshalb heilt das Backend NICHT von selbst — der Nutzer löst es bewusst aus
        (Editor-Knopf oder Deck-Button ``obsbot_action=reconnect``)."""
        return self._obsbot.reconnect()

    def set_obsbot_config(self, host: str | None = None, port: int | None = None) -> dict:
        """OSC-Ziel umstellen (z.B. Host = IP des Kamera-PCs, wenn die Hülle woanders läuft)."""
        return self._obsbot.set_config(host, port)

    def _mon_obsbot_cam(self, mon: dict, btn: dict):
        """OBSBOT-Kamera-Status: 'off' (Cam nicht gefunden / UVC nicht verfügbar) · 'sleep' · 'on' (bereit)."""
        return self._obsbot.cam_status(mon.get("device"))

    def _mon_obsbot_track(self, mon: dict, btn: dict):
        """Tracking-Status INKL. Erreichbarkeit (für den Toggle-Button): 'off' · 'sleep' · 'trackon' · 'trackoff'."""
        st = self._obsbot.cam_status(mon.get("device"))
        if st != "on":
            return st
        return "trackon" if self._obsbot.tracking_state(mon.get("device")) else "trackoff"

    def _mon_interception_status(self, mon: dict, btn: dict):
        """Hardware-Treiber-Status für die Button-Anzeige: 'ready' (Treiber da + kalibrierte Tastatur
        präsent / oder keine Kalibrierung nötig) · 'fallback' (Treiber da, aber kalibrierte Tastatur
        fehlt → erstes erkanntes Gerät) · 'unavailable' (Treiber nicht bereit) · 'unknown' (Treiber-
        Probe noch ohne Ergebnis — sie läuft im eigenen Arbeiter, der Tick wartet nicht)."""
        return self.interception_button_state()

    def interception_button_state(self) -> str:
        """Gecachte (~5s) Ampel für den Treiber-Status-Monitor — teilt EINEN Treiber-Probe über
        alle Buttons/Ticks (sonst pro Tick je Button ein Context-Auf-/Abbau)."""
        now = time.monotonic()
        state, ts = self._itc_state_cache
        if state is not None and now - ts < 5.0:
            return state
        st = self.interception_status(wait=0) or {}   # Monitor-Tick wartet nie auf den Treiber
        if st.get("pending"):
            return "unknown"                                     # noch kein Probe-Ergebnis → neutral, nicht cachen
        if not st.get("available"):
            state = "unavailable"
        else:
            hwid = (st.get("keyboard_hwid") or "").strip()
            if not hwid:
                state = "ready"                                  # keine Kalibrierung → erste Tastatur (ok)
            else:
                key = hwid.split("&REV")[0]
                present = any((k.get("hwid") or "").split("&REV")[0] == key for k in (st.get("keyboards") or []))
                state = "ready" if present else "fallback"
        self._itc_state_cache = (state, now)
        return state

    # ── Arduino-HID-Bridge: Config (runtime/arduino.json) + Status/Kalibrierung ─────────────────
    def _arduino_cfg(self) -> dict:
        if self._akb_cfg is None:
            f = self._runtime / "arduino.json"
            try:
                self._akb_cfg = json.loads(f.read_text("utf-8")) if f.exists() else {}
            except Exception:  # noqa: BLE001
                self._akb_cfg = {}
        return self._akb_cfg

    def _save_arduino_cfg(self) -> None:
        f = self._runtime / "arduino.json"
        try:
            f.write_text(json.dumps(self._akb_cfg or {}, indent=2, ensure_ascii=False), "utf-8")
        except Exception as e:  # noqa: BLE001
            log.warning("arduino.json nicht speicherbar: %s", e)

    def _get_arduino(self):
        """Lazy-Singleton der Arduino-HID-Bridge (Modul ist optional; pyserial lazy)."""
        try:
            from . import arduino_kb as _akb_mod  # noqa: PLC0415
        except Exception:  # noqa: BLE001
            return None
        port = (self._arduino_cfg() or {}).get("port") or None
        if self._arduino is None:
            self._arduino = _akb_mod.ArduinoKeyboard(port=port)
        else:
            self._arduino.configure(port)
        return self._arduino

    def arduino_set_config(self, *, port: Optional[str] = None) -> dict:
        """Bevorzugten seriellen Port setzen (leer = wieder Auto-Discovery über die ID-Signatur)."""
        cfg = self._arduino_cfg()
        if port is not None:
            cfg["port"] = str(port).strip()
        self._akb_cfg = cfg
        self._save_arduino_cfg()
        if self._arduino is not None:
            self._arduino.configure(cfg.get("port") or None)
        self._akb_state_cache = (None, 0.0)
        return dict(cfg)

    def arduino_calibrate(self) -> dict:
        """Board neu suchen (Port kann gewechselt haben) und den gefundenen Port zurückgeben."""
        akb = self._get_arduino()
        if akb is None:
            return {"ok": False, "error": "Arduino-Modul/pyserial nicht ladbar"}
        port = akb.rescan()
        self._akb_state_cache = (None, 0.0)
        if not port:
            return {"ok": False, "error": akb.last_error or "kein Board gefunden"}
        return {"ok": True, "port": port}

    def arduino_status(self) -> dict:
        """Bridge-Status für den Makro-Editor (verfügbar? welcher Port? alle seriellen Ports)."""
        cfg = self._arduino_cfg() or {}
        akb = self._get_arduino()
        if akb is None:
            return {"available": False, "error": "Modul/pyserial nicht ladbar",
                    "port": cfg.get("port") or "", "resolved_port": "", "ports": []}
        avail = akb.available()
        return {
            "available": bool(avail),
            "port": cfg.get("port") or "",
            "resolved_port": akb.resolved_port,
            "ports": akb.list_serial_ports(),
            "error": "" if avail else (akb.last_error or ""),
        }

    def _mon_arduino_status(self, mon: dict, btn: dict):
        """Bridge-Status für die Button-Anzeige: 'ready' (Board erreichbar) · 'unavailable'."""
        return self.arduino_button_state()

    def arduino_button_state(self) -> str:
        """Gecachte (~5s) Ampel für den Bridge-Status-Monitor — teilt EINE Board-Probe über alle
        Buttons/Ticks (sonst pro Tick je Button ein Port-Auf-/Abbau)."""
        now = time.monotonic()
        state, ts = self._akb_state_cache
        if state is not None and now - ts < 5.0:
            return state
        akb = self._get_arduino()
        state = "ready" if (akb is not None and akb.available()) else "unavailable"
        self._akb_state_cache = (state, now)
        return state

    def _mon_lock_state(self, mon: dict, btn: dict):
        """Umschalt-Status einer Lock-Taste (``key`` ∈ numlock/capslock/scrolllock, Default numlock) via
        Windows ``GetKeyState`` → 'on' | 'off'. Treibt den animierten Ziffernblock (NumLock an = Zahlen,
        aus = Navigation). Nicht-Windows → 'off'."""
        vks = {"numlock": 0x90, "capslock": 0x14, "scrolllock": 0x91}
        vk = vks.get(str(mon.get("key") or "numlock").strip().lower(), 0x90)
        try:
            import ctypes
            return "on" if (ctypes.windll.user32.GetKeyState(vk) & 1) else "off"
        except Exception:  # noqa: BLE001
            return "off"

    def _act_open_deck(self, action: dict, btn: dict) -> dict:
        # „Ordner": öffnet beim Tippen ein anderes Deck als Unterseite/Radial-Menü. Die NAVIGATION
        # passiert im Touch-Panel (es liest action.deck/mode direkt aus der Registry) — serverseitig
        # nur ein No-op-Erfolg (auf reiner Elgato-Hardware ohne Panel gibt es nichts zu navigieren).
        target = str(action.get("deck") or "")
        if not target:
            return {"success": False, "message": "Kein Ziel-Deck gewählt"}
        return {"success": True, "message": f"Ordner: {target}"}

    def _act_wavelink(self, action: dict, btn: dict) -> dict:
        # Wave Link direkt: Monitor-Hauptausgang setzen / Mix|Channel muten / Level setzen|nudgen.
        # DISKRETE Tasten-Aktion (auch vom echten Stream Deck). Der STUFENLOSE Fader zieht über den
        # /api/wavelink/level-Endpoint, NICHT über diesen Press-Pfad.
        sub = str(action.get("wl_action") or "main_output")
        if sub == "main_output":
            return self._wl.set_main_output(action.get("output_device_id", ""),
                                            action.get("output_id", ""))
        if sub == "mix_mute":
            return self._wl.set_mix_mute(action.get("mix_id", ""))
        if sub == "channel_mute":
            return self._wl.set_channel_mute(action.get("channel_id", ""),
                                             mix_id=action.get("mix_id", ""))
        if sub == "mix_level":
            return self._wl_press_level("mix", action)
        if sub == "channel_level":
            return self._wl_press_level("channel", action)
        return {"success": False, "message": f"Unbekannte wl_action: {sub}"}

    def _wl_press_level(self, kind: str, action: dict) -> dict:
        """Diskreter Level-Druck: ``level`` (0..100) absolut setzen ODER ``delta`` relativ
        nudgen (aktuellen Wert lesen + addieren). Für Tasten ohne Schieberegler (Hardware)."""
        delta = action.get("delta")
        if kind == "mix":
            cid, mix_id = action.get("mix_id", ""), ""
            cur = self._wl.mix_level(cid)
        else:
            cid, mix_id = action.get("channel_id", ""), action.get("mix_id", "")
            cur = self._wl.channel_level(cid, mix_id)
        if delta is not None:
            lvl = ((cur if cur is not None else 0) + float(delta)) / 100.0
        else:
            lvl = float(action.get("level", 0)) / 100.0
        if kind == "mix":
            return self._wl.set_mix_level(cid, lvl)
        return self._wl.set_channel_level(cid, lvl, mix_id=mix_id)

    def _act_winaudio(self, action: dict, btn: dict) -> dict:
        # Windows-Audio: Standard-Ausgabegerät setzen ODER Master-Lautstärke/Mute (Volume-Fader).
        # device_name (robust gegen wechselnde IDs beim Neu-Einstecken) bevorzugt; sonst feste
        # device_id; sonst leer = Standard-Render-Gerät (der „allgemeine" Windows-Lautstärke-Regler).
        sub = str(action.get("wa_action") or "set_default")
        name = action.get("device_name")
        device_id = self._winaudio_resolve(name) if name else str(action.get("device_id", "") or "")
        if sub == "set_default":
            if name and not device_id:
                return {"success": False, "message": f"{name}: gerade nicht verfügbar"}
            roles = tuple(action.get("roles") or ("console", "multimedia"))
            res = self._winaudio.set_default(device_id, roles=roles)
            self._winaudio_cache = (None, 0.0)   # Statuslicht sofort neu lesen
            return res
        if sub == "set_volume":
            # DISKRETER Druck (auch Hardware): absolut ``level`` ODER relativ ``delta`` nudgen.
            # Der STUFENLOSE Fader zieht über /api/winaudio/volume, NICHT über diesen Press-Pfad.
            delta = action.get("delta")
            if delta is not None:
                cur = self._winaudio.master_volume(device_id)
                return self._winaudio.set_master_volume((cur or 0) + float(delta), device_id)
            return self._winaudio.set_master_volume(float(action.get("level", 0)), device_id)
        if sub == "toggle_mute":
            return self._winaudio.set_master_mute(None, device_id)
        return {"success": False, "message": f"Unbekannte wa_action: {sub}"}

    def _act_app_audio(self, action: dict, btn: dict) -> dict:
        # App-Mixer: Lautstärke/Mute EINES Programms (alle seine Audio-Sessions). Das Programm steht an
        # der AKTION (app_proc, z.B. „spotify.exe"). Der STUFENLOSE Fader zieht über /api/winaudio/
        # app_volume — der diskrete Druck (auch Hardware) läuft hier: absolut ``level``/relativ ``delta``,
        # sonst (default) Mute toggeln.
        proc = str(action.get("app_proc") or "")
        if not proc:
            return {"success": False, "message": "Kein Programm gewählt"}
        sub = str(action.get("aa_action") or "toggle_mute")
        if sub == "set_volume":
            delta = action.get("delta")
            if delta is not None:
                cur = self._winaudio.app_snapshot(proc).get("level")
                return self._winaudio.app_set_volume(proc, (cur or 0) + float(delta))
            return self._winaudio.app_set_volume(proc, float(action.get("level", 0)))
        return self._winaudio.app_set_mute(proc, None)   # toggle_mute (default)

    # (host-spezifische Aktions-Handler leben in der Hülle und werden
    #  über _register_extra_handlers() registriert.)

    def options(self) -> dict:
        """Auswahllisten für den Editor/Property-Inspector. ``action_types``/``monitor_types`` = die
        TATSÄCHLICH registrierten Capabilities (Registry) in stabiler Anzeige-Reihenfolge; nicht
        registrierte fehlen automatisch. Hüllen ergänzen via ``_extra_options()`` eigene Listen."""
        flags = []
        try:
            flags = sorted(p.name for p in self._flags_dir.glob("*.flag"))
        except Exception:  # noqa: BLE001
            pass
        _ACTION_ORDER = ["multi", "process_action", "launch", "open_folder", "open_deck", "displayfusion", "media",
                         "play_media", "jukebox", "library_view", "library_search", "library_find", "hotkey", "flag_toggle", "flag_set", "http", "manual_event", "alert", "obs",
                         "obsbot", "wavelink", "winaudio", "app_audio", "events_action", "none"]
        _MONITOR_ORDER = ["aggregate", "process_alive", "flag", "manual_count", "bot_mode", "bot_state",
                          "file_field", "sse_field", "poll", "level_http", "jukebox_state", "library_view", "library_find", "hwinfo", "fps", "frametime", "weather",
                          "wavelink_meter", "wavelink_level", "wavelink_mute", "wavelink_main_output",
                          "winaudio_default", "winaudio_volume", "app_volume", "obs_source_visible", "obs_scene",
                          "scene_suggest", "obsbot_cam", "obsbot_track", "interception_status", "arduino_status", "lock_state", "displayfusion_profile", "none"]
        def _ordered(reg, order):
            return [t for t in order if t in reg] + [t for t in reg if t not in order]
        # Integrations-Gating (P2): ein Cap-Typ erscheint im Editor nur, wenn er KEINER Integration
        # gehört (Basis/ungelistet → immer sichtbar) ODER seine Integration aktiv ist. ⚠ Betrifft NUR
        # die Auswahllisten — die Handler bleiben registriert, bestehende Buttons mit „versteckten"
        # Typen laufen unverändert weiter.
        _owners = _integrations.cap_owners(self.integrations())
        _enabled = self._integrations_enabled
        def _gated(types):
            return [t for t in types if _owners.get(t) is None or _owners.get(t) in _enabled]
        out = {
            "refresh_min": _REFRESH_MIN, "refresh_max": _REFRESH_MAX,
            "action_types": _gated(_ordered(self._action_handlers, _ACTION_ORDER)),
            "monitor_types": _gated(_ordered(self._monitor_handlers, _MONITOR_ORDER)),
            "displayfusion_available": bool(_df_command_path()),
            # OBS-Verbindung verwaltet der Kern SELBST (eigener obs-websocket-Client + /api/obs/config)
            # → der OBS-Tab zeigt das Konfig-Formular. Eine größere Host-App (Cockpit) verwaltet OBS
            # extern und setzt das via _extra_options() auf False → Formular ausgeblendet.
            "obs_self_managed": True,
            "match_ops": ["any", "truthy", "falsy", "eq", "ne", "gt", "lt", "gte", "lte", "contains"],
            "known_flags": flags,
            # Deck-Liste fürs „Ordner"-Dropdown (open_deck) — leicht (id/label/icon + folder-Flag).
            "decks": [{"id": d["id"], "label": d.get("label", d["id"]), "icon": d.get("icon", "🎛"),
                       "folder": bool(d.get("folder"))} for d in self._decks if not d.get("plugin")],
            # Plugin-Arten mit ihren Instanzen (Editor: Funktion -> Typ, darunter die Einstellungen).
            "plugins": self.plugins(),
        }
        out.update(self._extra_options() or {})
        return out

    def _extra_options(self) -> dict:
        """Hook: hüllen-spezifische Auswahllisten (Prozesse, Alert-/Manual-Typen, sse-Topics,
        file_suggestions). Kern = leer."""
        return {}

    # ── Aktions-Helfer ───────────────────────────────────────────────────
    def _toggle_flag(self, flag_name: str) -> dict:
        flag = self._flags_dir / flag_name
        try:
            if flag.exists():
                flag.unlink()
                return {"success": True, "message": f"{flag_name} → aus"}
            flag.parent.mkdir(parents=True, exist_ok=True)
            flag.write_text("on", encoding="utf-8")
            return {"success": True, "message": f"{flag_name} → an"}
        except Exception as e:  # noqa: BLE001
            return {"success": False, "message": f"Flag-Toggle Fehler: {e}"}

    def _set_flag(self, flag_name: str, value: str = "on") -> dict:
        flag = self._flags_dir / flag_name
        try:
            flag.parent.mkdir(parents=True, exist_ok=True)
            flag.write_text(value, encoding="utf-8")
            return {"success": True, "message": f"{flag_name} gesetzt"}
        except Exception as e:  # noqa: BLE001
            return {"success": False, "message": f"Flag-Set Fehler: {e}"}

    def _http_call(self, action: dict) -> dict:
        method = (action.get("method") or "GET").upper()
        url = action.get("url")
        if not url:
            return {"success": False, "message": "http-Aktion ohne url"}
        body = action.get("body")
        if action.get("bind_shown"):
            # Klick an die ANGEZEIGTE Kennung gebunden (Wunschsong 2026-10-17): ohne mitgesendeten
            # Anzeigewert wird nichts ausgeloest — nie auf den aktuellen Zustand ausweichen.
            shown = getattr(self._tls, "press_shown", None)
            if not shown:
                return {"success": False, "message": "Anzeigewert fehlt – Taste neu laden"}
            url = str(url).replace("{shown}", urllib.parse.quote(str(shown), safe=""))
            body = _render_shown(body, str(shown))
        data = None
        headers = {}
        if body is not None and method in ("POST", "PUT", "PATCH"):
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            timeout = float(action.get("timeout") or _HTTP_TIMEOUT)   # je Action, z.B. synchrone Buehne
        except (TypeError, ValueError):
            timeout = _HTTP_TIMEOUT
        try:
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            with urllib.request.urlopen(req, timeout=max(0.5, timeout)) as resp:
                return {"success": 200 <= resp.status < 300,
                        "message": f"HTTP {resp.status} {url}"}
        except Exception as e:  # noqa: BLE001
            return {"success": False, "message": f"HTTP-Fehler: {e}"}

    def _launch_program(self, action: dict) -> dict:
        """Beliebiges Programm/Script starten — eigener, DETACHED Prozess, OHNE Shell.
        .py → über den aktuellen Interpreter; .exe/.bat/.cmd → direkt; .lnk/sonst → über die
        Shell-Zuordnung (os.startfile). Lokales Streamer-Tool: bewusst keine Pfad-Allowlist."""
        import os
        import shlex
        import subprocess
        import sys
        path = (action.get("path") or "").strip().strip('"')
        if not path:
            return {"success": False, "message": "Kein Pfad gewählt"}
        p = Path(path)
        if not p.exists():
            return {"success": False, "message": f"Pfad nicht gefunden: {path}"}
        args = action.get("args") or ""
        try:
            arg_list = shlex.split(args, posix=False) if args else []
        except ValueError:
            arg_list = args.split()
        cwd = action.get("cwd") or str(p.parent)
        detached = 0x00000008 | 0x00000200   # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        try:
            ext = p.suffix.lower()
            if ext == ".py":
                subprocess.Popen([sys.executable or "python", str(p), *arg_list],
                                 cwd=cwd, creationflags=detached, close_fds=True)
            elif ext in (".exe", ".bat", ".cmd", ".com"):
                subprocess.Popen([str(p), *arg_list], cwd=cwd, creationflags=detached, close_fds=True)
            else:
                os.startfile(str(p))   # .lnk u.a. über Shell-Zuordnung
            return {"success": True, "message": f"gestartet: {p.name}"}
        except Exception as e:  # noqa: BLE001
            return {"success": False, "message": f"Start fehlgeschlagen: {e}"}

    def _df_load_profile(self, profile: str) -> dict:
        """DisplayFusion-Monitor-Profil per Name laden (DisplayFusionCommand.exe)."""
        import subprocess
        profile = (profile or "").strip()
        if not profile:
            return {"success": False, "message": "Kein DisplayFusion-Profil gewählt"}
        exe = _df_command_path()
        if not exe:
            return {"success": False, "message": "DisplayFusionCommand.exe nicht gefunden"}
        try:
            subprocess.run([exe, "-monitorloadprofile", profile], timeout=20,
                           creationflags=0x08000000)   # CREATE_NO_WINDOW
            self._df_active_cache = (None, 0.0)   # Aktiv-Highlight gleich neu auswerten
            return {"success": True, "message": f"DisplayFusion-Profil geladen: {profile}"}
        except Exception as e:  # noqa: BLE001
            return {"success": False, "message": f"DisplayFusion-Fehler: {e}"}

    def _df_active_profile(self) -> Optional[str]:
        """Aktives (zuletzt geladenes) DisplayFusion-Profil — gemeinsamer Cache wie obs_scene."""
        now = time.monotonic()
        val, ts = self._df_active_cache
        if ts and (now - ts) < _DF_ACTIVE_TTL:
            return val
        profs = _df_list_profiles()
        active = next((p["name"] for p in profs if p.get("active")), None)
        self._df_active_cache = (active, now)
        return active

    # ── Monitor-Evaluation ───────────────────────────────────────────────
    def _eval_monitor(self, btn: dict) -> Any:
        """Monitor eines Buttons auswerten — Dispatch über die Capability-Registry
        (``monitor.type`` → registrierter Handler). Unbekannter/nicht verfügbarer Typ → None."""
        mon = btn.get("monitor") or {}
        mtype = mon.get("type", "none")
        handler = self._monitor_handlers.get(mtype)
        if handler is None:
            return None
        try:
            return handler(mon, btn)
        except Exception as e:  # noqa: BLE001
            log.debug("Monitor-Eval %s fehlgeschlagen: %s", btn.get("id"), e)
            return None

    # ── Monitor-Handler (Capability-Registry; generisch = DeckCore) ───────
    def _mon_none(self, mon: dict, btn: dict) -> Any:
        return None

    def _mon_aggregate(self, mon: dict, btn: dict, _depth: int = 0) -> Any:
        """Aggregierter Status: kombiniert MEHRERE Sub-Monitore zu EINEM Wert (generisch, jede Monitor-Art).
        ``monitors`` = Liste normaler ``monitor``-Dicts. ``match`` = Bedingung (op/value) je Sub-Monitor →
        bool (Default ``truthy``). ``mode`` reduziert die Trefferzahl:
          • ``all``  (Default) → True nur wenn ALLE matchen (UND)         → states: truthy/falsy
          • ``any``            → True wenn MINDESTENS EINER matcht (ODER)
          • ``count``          → Anzahl der Treffer (Zahl)                 → states: gt/lt/eq
          • ``tally``          → 'all' | 'some' | 'none' (3-Wege)          → states: eq all/some/none
        Beispiel (User): mode=all, match={eq,'trackon'}, monitors=[obsbot_track dev0, dev1] → True NUR wenn
        beide Kameras tracken. Rekursiv (ein Sub-Monitor darf selbst ``aggregate`` sein)."""
        subs = mon.get("monitors") or []
        if not subs:
            return None
        if _depth > 6:
            return None
        cond = mon.get("match") or {"op": "truthy"}
        hits = 0
        for sm in subs:
            stype = (sm or {}).get("type", "none")
            h = self._monitor_handlers.get(stype)
            val = None
            if h is not None:
                try:
                    val = h(sm, btn, _depth + 1) if stype == "aggregate" else h(sm, btn)
                except Exception:  # noqa: BLE001
                    val = None
            if _match(val, cond):
                hits += 1
        total = len(subs)
        mode = mon.get("mode", "all")
        if mode == "any":
            return hits > 0
        if mode == "count":
            return hits
        if mode == "tally":
            return "all" if hits == total else ("some" if hits > 0 else "none")
        return hits == total   # 'all' (Default): UND über alle Sub-Monitore

    def _mon_flag(self, mon: dict, btn: dict) -> Any:
        return (self._flags_dir / mon["flag"]).exists()

    def _mon_file_field(self, mon: dict, btn: dict) -> Any:
        path = self._files_base / mon["file"]
        if not path.exists():
            return None
        obj = json.loads(path.read_text(encoding="utf-8-sig"))
        return _dig(obj, mon.get("path", ""))

    def _mon_sse_field(self, mon: dict, btn: dict) -> Any:
        payload = self._sse_cache.get(mon.get("topic"))
        return _dig(payload, mon.get("path", "")) if payload is not None else None

    def _mon_poll(self, mon: dict, btn: dict) -> Any:
        return self._poll_value(btn["id"], mon)

    def _mon_level_http(self, mon: dict, btn: dict) -> Any:
        # Pegel per HTTP: Zustand {available,value(0..100),raw,target,label,editable} aus ``get_url``.
        return self._level_http_state(btn["id"], mon)

    def _level_http_state(self, bid: str, mon: dict, fresh: bool = False) -> dict:
        """Wie ``_poll_value`` (Pro-Button-Cache, ``interval`` Default 1 s, Cache-only beim Druck), nur
        mit dem ganzen Fader-Zustand. Fehler/kein Wert → nicht verfügbar, wirft nie."""
        interval = float(mon.get("interval", 1))
        cached = self._poll_cache.get(bid)
        now = time.monotonic()
        if not fresh and cached is not None and (now - cached[1]) < interval:
            return cached[0]
        if not fresh and getattr(self._tls, "cache_only", False):
            return cached[0] if cached is not None else dict(_LEVEL_UNAVAILABLE)
        state = dict(_LEVEL_UNAVAILABLE)
        url = mon.get("get_url")
        if url and not self._refused_skip(url):
            try:
                req = urllib.request.Request(url, method="GET")
                with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as resp:
                    state = _level_state(json.loads(resp.read().decode("utf-8")), mon)
                self._note_http_outcome(url)
            except Exception as e:  # noqa: BLE001
                log.debug("level_http(%s) Fehler: %s", bid, e)
                self._note_http_outcome(url, e)
        # {label} im Titel (z. B. physisches Deck) aus derselben Abfrage.
        if state.get("label"):
            self._poll_labels[bid] = state["label"]
        else:
            self._poll_labels.pop(bid, None)
        self._poll_cache[bid] = (state, now)
        return state

    def level_http_set(self, bid: str, value: Any, target: Any = "") -> dict:
        """Fader-Stellung eines level_http-Buttons schreiben (Proxy, serverseitig → kein CORS beim Host).
        ``value`` = Fader-Prozent 0..100 → linear auf [min,max]; POST ``{set_field: Wert, target_field:
        target}`` an ``monitor.set_url``. Antwort des Hosts unverändert zurück (+ ``fader_value``, falls
        die Antwort einen Wert unter ``value_path`` trägt); der Monitor-Cache der Taste wird sofort
        frisch gelesen. Fehlkonfiguration → klare Fehlermeldung, KEIN Request."""
        btn = next((b for b in self._buttons if b.get("id") == bid), None)
        if btn is None:
            return {"ok": False, "reason": "unknown_button", "message": f"Unbekannter Button: {bid}"}
        mon = btn.get("monitor") or {}
        if mon.get("type") != "level_http":
            return {"ok": False, "reason": "not_level_http", "message": "Button hat keinen level_http-Monitor"}
        url = str(mon.get("set_url") or "").strip()
        if not url:
            return {"ok": False, "reason": "no_set_url", "message": "level_http ohne set_url"}
        pct = _level_num(value)
        if pct is None:
            return {"ok": False, "reason": "bad_value", "message": "value muss eine Zahl 0..100 sein"}
        lo, hi = _level_bounds(mon)
        mapped = _pct_to_level(pct, lo, hi, integer=mon.get("set_integer", True) is not False)
        body = {str(mon.get("set_field") or "value"): mapped}
        tfield = mon.get("target_field", "target")
        if tfield:
            body[str(tfield)] = "" if target is None else str(target)
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as resp:
                raw = resp.read()
                try:
                    out = json.loads(raw.decode("utf-8")) if raw else {}
                except ValueError:
                    out = {}
        except urllib.error.HTTPError as e:
            # Host lehnt ab (z. B. 409 target_changed): seine JSON-Antwort zählt, ok fehlt → false.
            try:
                out = json.loads(e.read().decode("utf-8"))
            except Exception:  # noqa: BLE001
                out = {}
            if not isinstance(out, dict):
                out = {"response": out}
            out.setdefault("ok", False)
            out.setdefault("reason", f"http_{e.code}")
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "reason": "request_failed", "message": f"HTTP-Fehler: {e}"}
        if not isinstance(out, dict):
            out = {"response": out}
        fv = _level_to_pct(_dig(out, mon.get("value_path") or "value"), lo, hi)
        if fv is not None:
            out["fader_value"] = fv
        # Ziel und Anzeigezeile derselben Antwort ueber die Pfade der Taste (kein fester Feldname):
        # das Panel verwendet die bestaetigte Anzeige nur, solange sie zum aktuellen Ziel gehoert.
        if mon.get("target_path") and out.get("ok") is not False:
            out["fader_target"] = str(_dig(out, mon["target_path"]) or "")
        if mon.get("label_path") and out.get("ok") is not False:
            lbl = _dig(out, mon["label_path"])
            out["fader_label"] = "" if lbl is None else str(lbl)
        # Sofort frisch lesen + diese Taste neu auflösen (der nächste Push zeigt die Host-Wahrheit).
        self._level_http_state(bid, mon, fresh=True)
        self._last_eval.pop(bid, None)
        self._schedule_recompute()
        return out

    def _mon_displayfusion_profile(self, mon: dict, btn: dict) -> Any:
        # Aktives (zuletzt geladenes) DisplayFusion-Profil — für Profil-Buttons.
        return self._df_active_profile()

    def _mon_obs_scene(self, mon: dict, btn: dict) -> Any:
        # Aktive OBS-Szene (für Szenen-Buttons) — EIN geteilter Cache (_OBS_SCENE_TTL) für ALLE
        # Szenen-Buttons statt pro-Button-Abfrage (kein OBS-Sturm).
        now = time.monotonic()
        val, ts = self._obs_scene_cache
        if ts and (now - ts) < _OBS_SCENE_TTL:
            return val
        # Cache-only (Press-Recompute): nicht synchron am OBS-Websocket hängen — Cache-Wert nehmen.
        if getattr(self._tls, "cache_only", False):
            return val
        val = self._obs.current_scene()
        self._obs_scene_cache = (val, now)
        return val

    def _scene_suggest_state(self, target: str, cur) -> str:
        """Zustand EINER Szene-Kachel im „logischen" Deck: ``current`` (ist aktiv → grün) · ``return`` (die
        Rücksprung-Szene, wenn aus einer Pausen-Szene → rot) · ``suggested`` (laut Ablauf-Graph wahrscheinlich-
        nächste → blau) · ``idle`` (sonst → ausgegraut). Pflegt nebenbei den Szenen-Verlauf (für den Rücksprung)."""
        cur = str(cur or "").strip()
        # Verlauf nur bei echtem Wechsel anhängen (alle Szenen-Kacheln lesen pro Tick denselben Wert → dedupe).
        if cur and (not self._scene_hist or self._scene_hist[-1] != cur):
            self._scene_hist.append(cur)
            if len(self._scene_hist) > 12:
                self._scene_hist = self._scene_hist[-12:]
        t = str(target or "").strip().lower()
        c = cur.lower()
        if not c or not t:
            return "idle"
        if t == c:
            return "current"
        flow = self._scene_flow or {}
        rets = {str(s).strip().lower() for s in (flow.get("return") or [])}
        # Rücksprung: aktive Szene ist eine Pausen-/Rücksprung-Szene → die letzte Nicht-Pausen-Szene davor
        # (aus dem Verlauf) ist die wahrscheinliche Rückkehr. Trifft das DIESE Kachel → return (rot).
        if c in rets:
            for prev in reversed(self._scene_hist[:-1]):
                ps = str(prev).strip().lower()
                if ps not in rets:
                    if t == ps:
                        return "return"
                    break   # jüngste Nicht-Pausen-Szene gefunden, ist es nicht → unten der Graph entscheidet
        # Vorwärts-Vorschläge aus dem Ablauf-Graph (case-insensitiv; gilt auch für Pausen-Szenen, falls definiert).
        for frm, tos in (flow.get("map") or {}).items():
            if str(frm).strip().lower() == c:
                if any(t == str(x).strip().lower() for x in (tos or [])):
                    return "suggested"
                break
        return "idle"

    def _mon_scene_suggest(self, mon: dict, btn: dict) -> Any:
        # „Logischer" Szenen-Hinweis: aktive Szene über den (host-überschreibbaren) obs_scene-Monitor lesen
        # → current/suggested/idle. Cockpit liefert die Szene aus seinem obs_control-Snapshot (Override).
        target = mon.get("scene") or btn.get("_scene") or ""
        cur = self._mon_obs_scene(mon, btn)
        return self._scene_suggest_state(target, cur)

    def _mon_obs_source_visible(self, mon: dict, btn: dict) -> Any:
        # Sichtbarkeit einer OBS-Quelle als Statuslicht (true=sichtbar). Pro-Button-Cache wie
        # poll-Monitore (Default 3s), damit nicht jeder Tick OBS abfragt.
        bid = btn.get("id", "")
        interval = float(mon.get("interval", 3))
        now = time.monotonic()
        cached = self._poll_cache.get(bid)
        if cached is not None and (now - cached[1]) < interval:
            return cached[0]
        val = self._obs.source_visible(mon.get("source", ""), mon.get("scene", ""))
        self._poll_cache[bid] = (val, now)
        return val

    def _mon_hwinfo(self, mon: dict, btn: dict) -> Any:
        # HWiNFO-Sensorwert (per Key; ``group`` = robuster Fallback, falls sich die Sensor-Reihenfolge
        # verschiebt). Der Reader cached ALLE Sensoren ~1s → pro Button billig; der Wert landet via {value}
        # im Titel, States können nach Schwellwert einfärben (gt/lt).
        return self._hwinfo.value(mon.get("sensor", ""), mon.get("group"))

    def _mon_weather(self, mon: dict, btn: dict) -> Any:
        # Wetter am (Auto-/manuellen) Standort als „⛅ 18°"-String (gecacht ~20 min, graceful → None).
        return self._weather.display()

    def weather_status(self, probe: bool = False) -> dict:
        """Aktuelles Wetter + Standort für die UI (gecacht ~20 min)."""
        return self._weather.status(probe=probe)

    def set_weather_config(self, *, lat=None, lon=None, place: str = "", city: str = "", auto: bool = False) -> dict:
        """Standort setzen: ``auto`` (IP), ``city`` (Geocoding) oder ``lat``/``lon`` direkt."""
        return self._weather.configure(lat=lat, lon=lon, place=place, city=city, auto=auto)

    def _mon_fps(self, mon: dict, btn: dict) -> Any:
        # FPS des Vordergrund-Spiels (PresentMon). Für Graph-Kacheln liest das Frontend zusätzlich
        # /api/frametime/series (High-Rate); hier nur der aktuelle Wert (Titel/Schwellwert).
        return self._frametime.value("fps")

    def _mon_frametime(self, mon: dict, btn: dict) -> Any:
        # Frametime in ms (PresentMon, Spike-erfassend). Wie fps — Graph via series-Endpoint.
        return self._frametime.value("frametime")

    def _mon_wavelink_meter(self, mon: dict, btn: dict) -> Any:
        # Live-VU-Pegel (0..100) eines Mix/Channel. Für die Fader-Kachel pollt das Frontend
        # zusätzlich /api/wavelink/meters (High-Rate); hier der Wert pro Tick (Titel/Schwellwert).
        v = self._wl.meter(mon.get("target", ""))
        return None if v is None else round(v * 100)

    def _mon_wavelink_level(self, mon: dict, btn: dict) -> Any:
        # Aktueller Regler-Stand (0..100) eines Mix/Channel — Knopf-Stellung + {value}-Titel.
        if str(mon.get("target_type") or "mix") == "channel":
            return self._wl.channel_level(mon.get("id", ""), mon.get("mix_id", ""))
        return self._wl.mix_level(mon.get("id", ""))

    def _mon_wavelink_mute(self, mon: dict, btn: dict) -> Any:
        # Mute-Status (true=stumm) eines Mix/Channel — fürs Statuslicht/Icon.
        if str(mon.get("target_type") or "mix") == "channel":
            return self._wl.channel_muted(mon.get("id", ""), mon.get("mix_id", ""))
        return self._wl.mix_muted(mon.get("id", ""))

    def _mon_wavelink_main_output(self, mon: dict, btn: dict) -> Any:
        # Dual-Modus: GERÄT gewählt → True/False (ist es der aktive Haupt-Ausgang? = Statuslicht); KEIN Gerät
        # gewählt → der NAME des aktiven Haupt-Ausgangs (für reine Anzeige-Buttons mit Titel „{value}").
        did = mon.get("output_device_id", "")
        return self._wl.is_main_output(did) if did else self._wl.main_output_name()

    def _winaudio_default_id(self, role: str = "multimedia") -> Any:
        """Aktuelles Windows-Standard-Ausgabegerät — EIN geteilter ~1s-Cache für alle winaudio_default-
        Buttons UND den Coupling-Loop (kein COM-Call pro Button pro Tick)."""
        now = time.monotonic()
        val, ts = self._winaudio_cache
        if ts and (now - ts) < 1.0:
            return val
        val = self._winaudio.default_render_id(role)
        self._winaudio_cache = (val, now)
        return val

    def _winaudio_devices(self):
        """Aktive Render-Geräte (~2s-Cache) — für die Namens-Auflösung (GetAllDevices ist nicht ganz billig)."""
        now = time.monotonic()
        val, ts = self._winaudio_devs_cache
        if ts and (now - ts) < 2.0:
            return val
        val = self._winaudio.render_devices()
        self._winaudio_devs_cache = (val, now)
        return val

    def _winaudio_resolve(self, name_substring: str):
        """Aktuelle ID des aktiven Ausgabegeräts, dessen Name den Teilstring enthält (geteilter Cache)."""
        sub = (name_substring or "").lower()
        if not sub:
            return None
        for d in self._winaudio_devices():
            if sub in (d.get("name") or "").lower():
                return d.get("id")
        return None

    def _mon_winaudio_default(self, mon: dict, btn: dict) -> Any:
        # True, wenn dieses Gerät das aktuelle Windows-Standard-Ausgabegerät ist (grünes Statuslicht).
        # device_name (robust gegen wechselnde IDs) bevorzugt; sonst feste device_id.
        name = mon.get("device_name")
        if name:
            target = self._winaudio_resolve(name)
            if not target:
                return False                       # Gerät grad nicht aktiv → nicht „Standard"
        else:
            target = str(mon.get("device_id", "") or "")
            if not target:
                return None
        cur = self._winaudio_default_id(mon.get("role", "multimedia"))
        return None if cur is None else (cur == target)

    def _mon_winaudio_volume(self, mon: dict, btn: dict) -> Any:
        # Aktueller Reglerstand (0..100) — Knopf-Stellung + {value}-Titel. Das Live-VU + der schnelle
        # Reglerstand laufen zusätzlich über /api/winaudio/volume (Volume-Fader-Kachel). Das GERÄT steht
        # an der AKTION (device_id/device_name) — leer = Windows-Hauptlautstärke; Monitor-Felder = Fallback.
        a = btn.get("action") or {}
        dev = str(a.get("device_id") or mon.get("device_id") or "")
        name = a.get("device_name") or mon.get("device_name")
        if not dev and name:
            dev = self._winaudio_resolve(name) or ""
            if not dev:
                return None                        # benanntes Gerät gerade nicht aktiv
        return self._winaudio.master_volume(dev)

    def _mon_app_volume(self, mon: dict, btn: dict) -> Any:
        # Aktueller App-Reglerstand (0..100) — Knopf-Stellung + {value}-Titel. Das PROGRAMM steht an der
        # AKTION (app_proc); Monitor-Feld = Fallback. Live-VU + schneller Stand: /api/winaudio/app_volume.
        a = btn.get("action") or {}
        proc = str(a.get("app_proc") or mon.get("app_proc") or "")
        if not proc:
            return None
        return self._winaudio.app_snapshot(proc).get("level")

    # (host-spezifische Monitor-Handler leben in der Hülle und werden
    #  über _register_extra_handlers() registriert.)

    def _poll_value(self, bid: str, mon: dict) -> Any:
        interval = float(mon.get("interval", 10))
        cached = self._poll_cache.get(bid)
        now = time.monotonic()
        if cached is not None and (now - cached[1]) < interval:
            return cached[0]
        # Cache-only-Modus (forcierte Recompute nach Press): NIE hier synchron self-HTTP fetchen —
        # letzten Wert zurückgeben (oder None, falls noch kalt); der Eval-Loop holt frisch nach.
        if getattr(self._tls, "cache_only", False):
            return cached[0] if cached is not None else None
        value = None
        url = str(mon.get("url") or "")
        if url and self._refused_skip(url):
            # Dienst lehnte eben ab: wie ein Fehler behandeln, ohne erneut 2 s zu warten (F54).
            self._poll_labels.pop(bid, None)
            self._poll_cache[bid] = (value, now)
            return value
        try:
            req = urllib.request.Request(mon["url"], method="GET")
            with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as resp:
                obj = json.loads(resp.read().decode("utf-8"))
                value = _dig(obj, mon.get("path", ""))
                if mon.get("label_path"):
                    # Zweite Anzeigezeile {label} aus derselben Antwort (z. B. Kennung als Wert, Name als Titel).
                    self._poll_labels[bid] = _dig(obj, mon["label_path"])
            self._note_http_outcome(url)
        except Exception as e:  # noqa: BLE001
            log.debug("poll(%s) Fehler: %s", bid, e)
            self._note_http_outcome(url, e)
            self._poll_labels.pop(bid, None)
        self._poll_cache[bid] = (value, now)
        return value

    def _refused_skip(self, url: str) -> bool:
        """True, solange das Ziel der URL zuletzt die Verbindung abgelehnt hat (Pause laeuft)."""
        until = self.__dict__.setdefault("_refused_until", {}).get(_http_endpoint(url))
        return until is not None and time.monotonic() < until

    def _note_http_outcome(self, url: str, exc: Optional[BaseException] = None) -> None:
        """Ablehnung startet die Pause fuer das Ziel; jede andere Antwort (auch ein Fehler nach
        dem Verbindungsaufbau) beendet sie."""
        if not url:
            return
        refused = self.__dict__.setdefault("_refused_until", {})
        key = _http_endpoint(url)
        if exc is not None and _is_refused(exc):
            refused[key] = time.monotonic() + _REFUSED_BACKOFF_SEC
        else:
            refused.pop(key, None)

    def _resolve(self, btn: dict, value: Any) -> dict:
        # {value} im Titel → aktueller Monitor-Wert (z.B. Manual-Event-Zähler); {label} → zweite Anzeigezeile
        # aus ``monitor.label_path`` derselben Abfrage.
        label = self._poll_labels.get(btn.get("id")) if "_poll_labels" in self.__dict__ else None
        # level_http: der Zustand ist ein Dict — {value} im Titel meint die Fader-Prozent.
        shown_val = value
        if isinstance(value, dict) and (btn.get("monitor") or {}).get("type") == "level_http":
            shown_val = value.get("value")

        def tpl(s):
            if isinstance(s, str) and "{value}" in s:
                s = s.replace("{value}", str(shown_val if shown_val is not None else ""))
            if isinstance(s, str) and "{label}" in s:
                s = s.replace("{label}", str(label if label is not None else ""))
            return s
        # Leere/Sentinel-Farbe → SEMANTISCHER Fallback (Theme-Schlüsselwort), nicht festes Grau:
        #  • erfüllter Zustand (aktiver Look) → Akzent
        #  • Default eines Status-Buttons (= Ruhe/Idle, weil keine Bedingung griff) → Inaktivitätsfarbe `off`
        #  • Default eines Buttons OHNE Zustände (neutrale Aktion) → Akzent
        # So braucht KEIN Button ein hartes „off"/Grau zu speichern; ein Dreh am Theme-`--off` färbt alle
        # Idle-Zustände um, und „∅ folgt Theme" meint beim Status-Default automatisch die Inaktivitätsfarbe.
        def _col(c, fb):
            return c if (c and c != "#222") else fb
        default = btn.get("default") or {}
        has_states = bool(btn.get("states"))
        # Langer Druck: Clients (Panel, Elgato) brauchen je Taste, OB und AB WANN gehalten wird.
        lp = {}
        if _has_long_action(btn):
            own = _clamp_long_press_ms(btn.get("long_press_ms"))
            lp = {"has_long": True, "long_press_ms": own if own is not None
                  else int(self._look.get("longPressMs") or _LOOK_DEFAULT["longPressMs"]),
                  # Bewegungstoleranz beim Halten (Touch-Panel); global im Look, kein fester Wert im Client.
                  "long_press_slop_px": int(self._look.get("longPressSlopPx") or _LOOK_DEFAULT["longPressSlopPx"])}
        if isinstance(value, dict) and isinstance(value.get("visual"), dict):
            # Monitor-gelieferte Darstellung (Trefferplaetze der Mediathek-Suche): Titel/Bild/Farbe
            # kommen aus dem Monitor, ``value`` ist die Kennung, die der Client beim Druck
            # mitschickt (bind an den angezeigten Stand). Zustaende des Buttons gelten hier nicht.
            vis = value["visual"]
            return {
                **lp,
                "label": str(vis.get("label") or btn.get("label", btn.get("id"))),
                **({"meta": str(vis["meta"])} if vis.get("meta") else {}),
                "title": str(vis.get("title", default.get("title", "")) or ""),
                "icon": str(vis.get("icon", default.get("icon", "")) or ""),
                "image": str(vis.get("image", default.get("image", "")) or ""),
                "color": _col(vis.get("color"), "off"),
                "value": value.get("value"),
                **({"blink": True} if vis.get("blink") else {}),
            }
        for st in btn.get("states") or []:
            if _match(value, st.get("when") or {}):
                return {
                    **lp,
                    "label": btn.get("label", btn.get("id")),
                    "title": tpl(st.get("title", "")),
                    "icon": st.get("icon", ""),
                    # An absent state image inherits the standard image. An explicit
                    # empty string still suppresses it for that state on every client.
                    "image": st.get("image", default.get("image", "")),
                    "color": _col(st.get("color"), "accent"),
                    "value": value,   # Rohwert (für Graph-/Gauge-Kacheln, die eine Verlaufskurve brauchen)
                    **({"blink": True} if st.get("blink") else {}),   # Zustand pulsieren lassen (z.B. scene_suggest)
                }
        return {
            **lp,
            "label": btn.get("label", btn.get("id")),
            "title": tpl(default.get("title", "")),
            "icon": default.get("icon", ""),
            "image": default.get("image", ""),
            "color": _col(default.get("color"), "off" if has_states else "accent"),
            "value": value,   # Rohwert (für Graph-/Gauge-Kacheln, die eine Verlaufskurve brauchen)
            **({"blink": True} if default.get("blink") else {}),
        }

    def _eff_interval(self, btn: dict) -> float:
        """Effektive Refresh-Periode eines Buttons: eigener Override oder globaler Takt."""
        rs = _clamp_refresh(btn.get("refresh_seconds"))
        return rs if rs is not None else self._tick

    def _loop_granularity(self) -> float:
        """Wie oft der Eval-Loop aufwacht — fein genug für das kürzeste Button-Intervall."""
        ivs = [self._eff_interval(b) for b in self._buttons if b.get("id")]
        return max(_TICK_MIN, min([self._tick] + ivs))

    def _recompute(self, force: bool = False) -> dict[str, dict]:
        """Fällige Buttons neu auswerten; nicht-fällige behalten ihren letzten Look.
        ``force`` = alles sofort neu (nach Tastendruck/Edit). Baut ein frisches Dict
        und tauscht es atomar (thread-safe ggü. parallelem Endpoint-Aufruf)."""
        now = time.monotonic()
        # Laufnummer je Recompute: Monitore, die einen teuren Stand teilen (z. B. die Prozess-
        # liste des Hosts), holen ihn je Takt einmal statt je Taste.
        self._recompute_seq = int(self.__dict__.get("_recompute_seq", 0)) + 1
        prev = self._resolved
        out: dict[str, dict] = {}
        last = dict(self._last_eval)
        # F10: Dauer je Monitor-Art (Anzahl, ms) — Grundlage fuer die gezielte Korrektur.
        types: dict[str, list] = {}
        evaluated = 0
        for btn in self._buttons:
            bid = btn.get("id")
            if not bid:
                continue
            due = force or bid not in prev or (now - last.get(bid, 0.0)) >= self._eff_interval(btn)
            if due:
                t0 = time.perf_counter()
                out[bid] = self._resolve(btn, self._eval_monitor(btn))
                spent = (time.perf_counter() - t0) * 1000
                mtype = str((btn.get("monitor") or {}).get("type") or "none")
                slot = types.setdefault(mtype, [0, 0.0])
                slot[0] += 1
                slot[1] += spent
                evaluated += 1
                last[bid] = now
            else:
                out[bid] = prev[bid]
        self._last_eval = last
        self._last_recompute_stats = {"buttons": evaluated, "types": types,
                                      "ms": round((time.monotonic() - now) * 1000, 1)}
        return out

    @staticmethod
    def _recompute_summary(stats: dict, top: int = 6) -> str:
        """Kurzform fuer das Log: die teuersten Monitor-Arten als typ:anzahl/ms."""
        ranked = sorted((stats.get("types") or {}).items(), key=lambda kv: kv[1][1], reverse=True)
        return ",".join(f"{name}:{count}/{ms:.0f}" for name, (count, ms) in ranked[:top]) or "-"

    def _log_recompute(self, kind: str, stats: dict, publish_ms: float) -> None:
        ms = float(stats.get("ms") or 0.0)
        if kind == "tick" and ms < _RECOMPUTE_LOG_MS:
            return
        try:
            log.info("deck recompute kind=%s ms=%d publish_ms=%d buttons=%d top=%s",
                     kind, int(ms), int(publish_ms), int(stats.get("buttons") or 0),
                     self._recompute_summary(stats))
        except Exception:  # noqa: BLE001 - Diagnose darf nie stoeren
            pass

    def _publish(self) -> None:
        if self.bus is not None:
            self.bus.publish("streamdeck:buttons", {"buttons": self._resolved})

    def _schedule_recompute(self) -> None:
        """ALLES neu aufloesen + pushen (nach press/upsert), ohne auf den Tick zu warten.

        Stream 30.09. (F10): Lief das synchron im Press-Thread, wartete die Druckantwort
        auf die Auswertung aller Tasten (im Stream 3-6 s). Laeuft der Eval-Loop, wird der
        Lauf jetzt bei ihm ANGEFORDERT und die Antwort kommt direkt nach der Aktion; schnelle
        Folge-Druecke fallen in einen Lauf zusammen, und es gibt weiterhin genau einen
        Schreiber von ``_resolved``. Ohne laufenden Loop (Tests, vor start()) synchron wie bisher.
        """
        loop = self._loop
        wake = self._recompute_wake
        if loop is not None and wake is not None and not self._stop.is_set():
            self._recompute_requested.set()
            try:
                loop.call_soon_threadsafe(wake.set)
                return
            except RuntimeError:          # Loop schon zu -> synchron wie bisher
                pass
        self._recompute_now()

    def _recompute_pass(self, forced: bool) -> tuple:
        """Ein Lauf im Worker-Thread. Angeforderte Laeufe: alles, aber nur Cache-Werte
        (kein blockierendes IO, wie bisher beim Druck); Takt: faellige Tasten mit Live-IO."""
        try:
            self._tls.cache_only = bool(forced)
            out = self._recompute(force=bool(forced))
            return out, dict(self._last_recompute_stats)
        finally:
            self._tls.cache_only = False

    def _recompute_now(self) -> None:
        # Sofort ALLES neu aufloesen + pushen — force, damit auch Buttons mit langem Override gleich
        # umspringen. cache_only: der In-Process-Wert der gedrueckten Kachel (z.B. manual_count)
        # frischt sofort auf, aber KEIN Monitor darf hier synchron blockierendes IO machen.
        try:
            self._tls.cache_only = True
            self._resolved = self._recompute(force=True)
            stats = dict(self._last_recompute_stats)
            t0 = time.perf_counter()
            self._publish()
            self._log_recompute("sync", stats, (time.perf_counter() - t0) * 1000)
        except Exception as e:  # noqa: BLE001
            log.debug("schedule_recompute Fehler: %s", e)
        finally:
            self._tls.cache_only = False

    # ── Lifecycle ────────────────────────────────────────────────────────
    def prepare_generated(self, *, rescan: bool = False) -> dict:
        """Bereitschaftsschritt: alle erzeugten Tasten aus dem vorbereiteten Stand ableiten, bevor
        der erste Stand ausgeliefert wird. Laeuft nach dem Laden, wenn alle Hosts ihre Mediatheken
        und Seiten angemeldet haben (``start``, Import). Mediatheken in Anmeldereihenfolge
        (``rescan=False``: kein Ordnerlauf, unabhaengig vom Scan-Tor) — teilen sich zwei ein Deck,
        stehen die Tasten der zuerst angemeldeten in geteilten Abschnitten vorn, wie beim
        Erstabgleich. Danach die angemeldeten Seiten (``register_generated_page``). Gespeichert
        wird einmal am Ende. Ein Erzeuger ohne vorbereiteten Katalog behaelt seinen gespeicherten
        Stand; sein Ordnerwaechter holt die Ableitung nach. ``rescan=True`` (Import einer Sicherung =
        bewusster Abgleich) liest die Ordner dabei frisch ein."""
        t0 = time.monotonic()
        out: dict[str, str] = {}
        self._snap_ready = True        # alle Hosts haben angemeldet: Snapshots sind vollstaendig (F23)
        self._save_deferred = True
        try:
            for key, entry in list(self._libraries.items()):
                try:
                    cfg = entry["get"]().config() or {}
                    res = self._library_populate(entry, str(cfg.get("deck_id") or ""), rescan=rescan) or {}
                    out[key] = str(res.get("reason") or ("ok" if res.get("ok") else "fehlgeschlagen"))
                except Exception as e:  # noqa: BLE001 - eine Mediathek haelt die anderen nie auf
                    out[key] = f"Fehler: {e}"
                    log.warning("Bereitschaft Mediathek %s: %s", key, e)
            for key, page in list(self._generated_pages.items()):
                try:
                    res = page["build"]() or {}
                    out[key] = str(res.get("reason") or ("ok" if res.get("ok") else "fehlgeschlagen"))
                except Exception as e:  # noqa: BLE001
                    out[key] = f"Fehler: {e}"
                    log.warning("Bereitschaft Seite %s: %s", key, e)
        finally:
            self._save_deferred = False
            if self._save_pending:
                self._save_pending = False
                self._save()
        if self._snap_pending:
            self._snap_pending = False
            self._snapshot()           # der beim Laden vorgemerkte Snapshot, jetzt mit Plugin-Teil
        log.info("Erzeugte Tasten bereit in %.0f ms (%d Tasten gesamt): %s",
                 (time.monotonic() - t0) * 1000.0, len(self._buttons), out)
        self._schedule_recompute()
        self._publish_cfg()
        return out

    def register_builtin_plugins(self) -> None:
        """Eingebaute Plugin-Art Jukebox anmelden und die angelegten Instanzen wiederherstellen —
        nach den Hosts, vor der Seitenableitung. ``start()`` ruft es auf; ein Werkzeug ohne laufenden
        Dienst (Datenschritt, Strang deck-plugins-20261207-01) baut damit denselben Stand. Idempotent."""
        if "jukebox" not in self._libraries:
            self.register_library("jukebox", self.jukebox, self.populate_jukebox,
                                  action_type="jukebox", monitor_type="jukebox_state",
                                  fallback_label="Jukebox", fallback_icon="🎵", plugin="jukebox")
        if "jukebox" not in self._plugin_kinds:
            # Weitere Jukebox-Instanzen (Modell 6): dieselbe Maschine, eigener Ordner. Technik
            # (Geraet, Player, Pegel) und die Suche uebernimmt eine neue Instanz von der ersten.
            self.register_plugin_kind("jukebox", build=self._build_jukebox_instance,
                                      action_type="jukebox", monitor_type="jukebox_state",
                                      label="Jukebox", icon="🎵", prefix_base="jbi",
                                      inherit=("audio_device", "mpv_path", "volume", "search_slots"))
        # Angelegte Instanzen vor der Seitenableitung, damit ihre Seiten im ersten Stand stehen.
        self._restore_plugin_instances()

    async def start(self) -> None:
        self._stop.clear()
        self._loop = asyncio.get_running_loop()
        self._recompute_wake = asyncio.Event()
        self._first_eval = asyncio.Event()
        self.register_builtin_plugins()
        # Erst die erzeugten Tasten ableiten, dann Auswertung und Auslieferung starten: der erste
        # Stand, den ein Tablet bekommt, ist vollstaendig (Codex R2 F01).
        await asyncio.to_thread(self.prepare_generated)
        self._eval_task = asyncio.create_task(self._eval_loop())
        self._sse_task = asyncio.create_task(self._sse_loop())
        self._coupling_task = asyncio.create_task(self._coupling_loop())
        self._audio_task = asyncio.create_task(self._audio_loop())
        # Codex R4 F01: ``prepare_generated`` fordert die Auswertung nur an; den Anzeige-Cache
        # schreibt weiter allein der Eval-Loop. ``start()`` kehrt erst zurueck, wenn sein erster
        # Lauf (nur Cache-Werte, kein blockierendes IO) fertig ist — der erste Stand, den eine
        # Seite holt, traegt also schon die Anzeigen. Danach erst die Ordnerwaechter, damit kein
        # Abgleich in den Bereitschaftsschritt faellt.
        try:
            await asyncio.wait_for(self._first_eval.wait(), timeout=_FIRST_EVAL_WAIT_SEC)
        except asyncio.TimeoutError:
            log.warning("Erste Auswertung nach %.0f s noch nicht fertig — Start laeuft weiter",
                        _FIRST_EVAL_WAIT_SEC)
        self._watchers_started = True
        for key, entry in self._libraries.items():
            if entry.get("task") is None or entry["task"].done():
                entry["task"] = asyncio.create_task(self._library_watch_loop(key))
        log.info("StreamDeckService gestartet (%d Buttons, Rate %.2fs)",
                 len(self._buttons), self._tick)

    async def stop(self) -> None:
        self._stop.set()
        self._watchers_started = False
        if self._recompute_wake is not None:
            self._recompute_wake.set()
        try:
            self._obs.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._frametime.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._wl.close()
        except Exception:  # noqa: BLE001
            pass
        for t in (self._eval_task, self._sse_task, self._coupling_task, self._audio_task,
                  *[e.get("task") for e in self._libraries.values()]):
            if t:
                t.cancel()
                try:
                    await t
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass

    async def _coupling_loop(self) -> None:
        """Kopplung „Wave Link folgt Windows-Standardgerät": solange das Flag
        ``wavelink_follow_default.flag`` existiert, WL-Main auf das Windows-Standard-Ausgabegerät
        ziehen. Opt-in — ohne Flag ein reiner No-op (kein COM-/Wave-Link-Zugriff)."""
        while not self._stop.is_set():
            try:
                await asyncio.sleep(1.5)
                await asyncio.to_thread(self._coupling_tick)
            except asyncio.CancelledError:
                break
            except Exception:  # noqa: BLE001
                pass

    def _coupling_tick(self) -> None:
        try:
            if not (self._flags_dir / "wavelink_follow_default.flag").exists():
                return                       # Kopplung aus → nichts tun
            if not self._winaudio.available():
                return
            win_id = self._winaudio_default_id("multimedia")
            if not win_id:
                return
            cur = (self._wl.main_output() or {}).get("outputDeviceId")
            if not cur:
                return                       # Wave Link nicht verbunden / kein Main
            target = self._coupling_target(win_id)
            if not target:
                self._coupling_note(("unknown", win_id),
                                    "Kopplung: Windows-Standard %s ist in Wave Link nicht als Ausgang "
                                    "bekannt — Wave-Link-Main bleibt %s", win_id, cur)
                return
            if cur == target:
                self._coupling_state = None
                return
            # Stream 17.12.2026: Wave Link nahm den Befehl an, blieb aber beim alten Gerät, und der
            # naechste Tick setzte wieder (12.081 Logzeilen am Tag). Derselbe Befehl fuer dieselbe
            # Lage geht deshalb hoechstens alle _COUPLING_RETRY_SEC erneut raus.
            now = time.monotonic()
            last = self._coupling_state
            if last and last[0] == (target, cur) and (now - last[1]) < _COUPLING_RETRY_SEC:
                return
            self._coupling_state = ((target, cur), now)
            self._wl.set_main_output(target, target)
            if last and last[0] == (target, cur):
                self._coupling_note(("stuck", target, cur),
                                    "Kopplung: Wave Link uebernimmt %s nicht, Main bleibt %s — "
                                    "neuer Versuch alle %.0f s", target, cur, _COUPLING_RETRY_SEC)
            else:
                log.info("Kopplung: Wave-Link-Main -> Windows-Standard %s", target)
        except Exception as e:  # noqa: BLE001
            log.debug("coupling tick fehlgeschlagen: %s", e)

    def _coupling_target(self, win_id: str) -> Optional[str]:
        """Der Wave-Link-Ausgang zum Windows-Standardgeraet. Erst die Kennung selbst; kennt Wave Link
        sie nicht (Windows legt ein Geraet nach Neustart/Umstecken neu an, Wave Link behaelt die alte
        Kennung — Stream 17.12.2026, Creative Pebble), dann genau ein Ausgang mit demselben
        Windows-Namen. Sonst ``None``: kein Befehl an Wave Link."""
        outs = [d for d in (self._wl.outputs() or []) if isinstance(d, dict)]
        if any(d.get("id") == win_id for d in outs):
            return win_id
        name = next((str(d.get("name") or "") for d in (self._winaudio_devices() or [])
                     if isinstance(d, dict) and d.get("id") == win_id), "")
        key = " ".join(name.split()).casefold()
        if not key:
            return None
        hits = [str(d.get("id")) for d in outs
                if d.get("id") and " ".join(str(d.get("name") or "").split()).casefold() == key]
        return hits[0] if len(hits) == 1 else None

    def _coupling_note(self, key: tuple, msg: str, *args: Any) -> None:
        """Eine Lage der Kopplung einmal melden statt in jedem Tick."""
        if self._coupling_noted == key:
            return
        self._coupling_noted = key
        log.warning(msg, *args)

    async def _audio_loop(self) -> None:
        """~15 Hz: pusht den Live-Snapshot der abonnierten Audio-Targets über ``streamdeck:audio``
        (Variante 2 — ersetzt den 90-ms-HTTP-Poll der Fader/des Mixers; die Daten reiten auf der schon
        offenen SSE-Verbindung statt um die HTTP/1.1-Slots zu konkurrieren). Idle, solange KEIN Panel
        Audio-Targets abonniert (kein Helfer/COM-Zugriff). Change-Diff: bei Stille kein Push. Off-loop in
        einem Thread, weil die Snapshot-Reads zwar gecacht, aber synchron sind."""
        while not self._stop.is_set():
            try:
                await asyncio.sleep(_AUDIO_PUSH_SEC)
                if self.bus is None:
                    continue
                union = self._audio_sub_union()
                if not union:
                    self._audio_last = None   # niemand schaut → Reset, damit der erste Frame nach Re-Abo sicher pusht
                    continue
                frame = await asyncio.to_thread(self._build_audio_push, union)
                if frame != self._audio_last:
                    self._audio_last = frame
                    self.bus.publish("streamdeck:audio", frame)
            except asyncio.CancelledError:
                break
            except Exception as e:  # noqa: BLE001
                log.debug("audio_loop Fehler: %s", e)

    async def _eval_loop(self) -> None:
        while not self._stop.is_set():
            try:
                # WICHTIG: _recompute macht blockierendes IO (poll-HTTP, File-Reads,
                # tasklist via processes.status). Das MUSS off-loop laufen — sonst
                # blockiert der poll-Self-Call (die Host-App ruft sich selbst) den Event-
                # Loop → Deadlock/Timeout → Monitor liefert None.
                # F10: ein angeforderter Lauf (Druck/Edit) und der Takt teilen sich DIESEN
                # einen Pfad — die Anforderung wird VOR dem Lauf quittiert, ein Druck waehrend
                # des Laufs fordert also einen weiteren an (kein verlorener Zustand).
                forced = self._recompute_requested.is_set()
                if forced:
                    self._recompute_requested.clear()
                new, stats = await asyncio.to_thread(self._recompute_pass, forced)
                publish_ms = 0.0
                if forced or new != self._resolved:
                    self._resolved = new
                    t0 = time.perf_counter()
                    self._publish()
                    publish_ms = (time.perf_counter() - t0) * 1000
                self._log_recompute("press" if forced else "tick", stats, publish_ms)
            except Exception as e:  # noqa: BLE001
                log.debug("eval_loop Fehler: %s", e)
            if self._first_eval is not None and not self._first_eval.is_set():
                self._first_eval.set()       # auch nach einem Fehler: der Start wartet nie ewig
            if self._recompute_requested.is_set() or self._stop.is_set():
                continue
            wake = self._recompute_wake
            if wake is not None:
                # Codex R2: Ein Druck waehrend eines Laufs hat sein Wake schon gesetzt, die
                # Anforderung ist aber oben bereits als Lauf erledigt — das verbrauchte Signal
                # darf keinen sofortigen Zusatzlauf mit Live-Abfragen ausloesen. Eine NEUE
                # Anforderung setzt das Signal danach erneut (call_soon_threadsafe laeuft erst
                # nach diesem synchronen Abschnitt im Loop).
                wake.clear()
            try:
                if wake is not None:
                    await asyncio.wait_for(wake.wait(), timeout=self._loop_granularity())
                else:
                    await asyncio.wait_for(self._stop.wait(), timeout=self._loop_granularity())
            except asyncio.TimeoutError:
                pass

    async def _sse_loop(self) -> None:
        """Cached die letzten Payloads der Topics, die sse_field-Monitore brauchen."""
        while not self._stop.is_set():
            topics = sorted({
                (b.get("monitor") or {}).get("topic")
                for b in self._buttons
                if (b.get("monitor") or {}).get("type") == "sse_field"
                and (b.get("monitor") or {}).get("topic")
            })
            if not topics or self.bus is None:
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=3.0)
                except asyncio.TimeoutError:
                    pass
                continue
            queues = [(t, self.bus.subscribe(t)) for t in topics]

            async def _one(tq):
                t, q = tq
                return t, await q.get()

            try:
                # Konsumiere bis sich die Topic-Menge ändert oder gestoppt wird.
                current = set(topics)
                while not self._stop.is_set():
                    tasks = [asyncio.create_task(_one(tq)) for tq in queues]
                    done, pending = await asyncio.wait(
                        tasks, timeout=3.0, return_when=asyncio.FIRST_COMPLETED)
                    for d in done:
                        try:
                            topic, payload = d.result()
                            self._sse_cache[topic] = payload
                        except Exception:  # noqa: BLE001
                            pass
                    for p in pending:
                        p.cancel()
                    # Topic-Menge geändert? → neu subscriben
                    live = {
                        (b.get("monitor") or {}).get("topic")
                        for b in self._buttons
                        if (b.get("monitor") or {}).get("type") == "sse_field"
                        and (b.get("monitor") or {}).get("topic")
                    }
                    if live != current:
                        break
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.debug("sse_loop Fehler: %s", e)
                await asyncio.sleep(2.0)
