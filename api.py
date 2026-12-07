"""
Shared FastAPI route layer for DeckCore.

A host application (e.g. RigzDeck) calls ``build_streamdeck_router(...)`` and mounts the
returned ``APIRouter`` — so every host exposes the SAME deck API (registry / resolved / stream /
press / buttons / decks + per-deck CRUD / displayfusion / icon helpers) without re-implementing
the HTTP glue. The actual logic lives in ``DeckCoreService``.

Host-specific bits are injected as hooks (so the core stays host-agnostic):
  • ``get_service(request) -> DeckCoreService`` — resolve the service for a request.
  • ``sse_response(request, topics, initial) -> Response`` — the host's SSE mechanism for
    ``GET /api/streamdeck/stream`` (e.g. sse-starlette EventSourceResponse). Optional; if omitted
    the /stream route is not mounted (the host can mount its own / clients fall back to /resolved).
  • ``static_dir: Path`` — where ``upload_icon`` / ``pick_file`` write icons (served at
    ``/static/sd_icons/user/…``). Optional; those two routes are skipped if not given.
  • ``obs_scenes() -> list[str]`` — current OBS scene names for ``populate_obs_scenes``. Optional;
    that route returns 503 if not provided.

fastapi is an optional dependency of deckcore (only needed when using this module).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from pathlib import Path
from typing import Callable, Optional

from fastapi import APIRouter, Body, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response

from .service import _CLIENT_EVENT_MAX_BYTES


async def read_limited_body(request: Request, limit: int) -> bytes:
    """Körper höchstens ``limit`` Bytes lesen; mehr → ``limit + 1`` Bytes (der Aufrufer lehnt ab).
    Liest nie einen beliebig großen Körper in den Speicher."""
    try:
        if int(request.headers.get("content-length") or 0) > limit:
            return b"x" * (limit + 1)
    except ValueError:
        pass
    buf = bytearray()
    async for chunk in request.stream():
        buf.extend(chunk)
        if len(buf) > limit:
            return bytes(buf[: limit + 1])
    return bytes(buf)


async def read_client_event_body(request: Request) -> bytes:
    """Körper für ``POST /api/streamdeck/client_event`` (gemeinsam für alle Hüllen)."""
    return await read_limited_body(request, _CLIENT_EVENT_MAX_BYTES)


_PRESS_BODY_MAX = 1024
_SHOWN_MAX = 200


async def press_context_from_request(request: Request) -> tuple:
    """Herkunft und ANGEZEIGTER Wert eines Drucks aus dem JSON-Körper (``{"src": "panel", "shown": …}``).

    ``shown`` ist der Monitor-Wert, den der Client beim Druck auf dieser Taste zeigt (Wunschsong
    2026-10-17, Codex R11 F19: ein Klick gehoert zur angezeigten Kennung, nicht zum aktuellen Zustand).
    Fehlt er, ist er ``None``; nur Aktionen mit ``bind_shown`` brauchen ihn. Fehlender, leerer oder
    kaputter Körper → ``("", None)``; ein Druck wird dadurch nie abgelehnt."""
    try:
        raw = await read_limited_body(request, _PRESS_BODY_MAX)
        if not raw or len(raw) > _PRESS_BODY_MAX:
            return "", None
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            return "", None
        shown = data.get("shown")
        shown = str(shown)[:_SHOWN_MAX] if isinstance(shown, (str, int, float)) and not isinstance(shown, bool) else None
        return str(data.get("src") or ""), shown
    except Exception:  # noqa: BLE001 — Herkunft ist nur Diagnose, nie ein Grund zum Ablehnen
        return "", None


async def press_source_from_request(request: Request) -> str:
    """Nur die Herkunft (bestehende Aufrufer). Siehe ``press_context_from_request``."""
    return (await press_context_from_request(request))[0]


def build_streamdeck_router(
    get_service: Callable[[Request], object],
    *,
    sse_response: Optional[Callable] = None,
    static_dir: Optional[Path] = None,
    obs_scenes: Optional[Callable[[], list]] = None,
) -> APIRouter:
    """Build the shared DeckCore HTTP routes. Mount with ``app.include_router(router)``."""
    r = APIRouter(tags=["streamdeck"])

    # ── Live / Snapshot ───────────────────────────────────────────────────
    if sse_response is not None:
        @r.get("/api/streamdeck/stream")
        async def streamdeck_stream(request: Request):
            """SSE-Stream der aufgelösten Button-Visuals (fürs Plugin/Panel)."""
            svc = get_service(request)
            return sse_response(request, ["streamdeck:buttons"],
                                [("streamdeck:buttons", svc.resolved())])

    @r.get("/api/streamdeck/registry")
    def streamdeck_registry(request: Request) -> JSONResponse:
        """Volle Button-Definitionen (Pool) + Decks + Auswahl-Optionen für den Editor."""
        return JSONResponse(get_service(request).registry())

    @r.get("/api/streamdeck/resolved")
    def streamdeck_resolved(request: Request) -> JSONResponse:
        """Aktuell aufgelöste Visuals als Snapshot (Plugin-Fallback ohne SSE)."""
        return JSONResponse(get_service(request).resolved())

    @r.get("/api/integrations")
    def integrations_list(request: Request) -> JSONResponse:
        """Alle Integrationen + ``enabled``-Flag (Basis immer an). Speist den Integrationen-Tab."""
        return JSONResponse({"integrations": get_service(request).integrations_public()})

    @r.get("/api/integrations/status")
    def integrations_status(request: Request) -> JSONResponse:
        """Live-Voraussetzungs-Status je Integration (``{id:{state,detail}}``). ``?probe=1`` erzwingt
        einen frischen Verbindungsversuch (OBS/Wave Link/OBSBOT)."""
        probe = request.query_params.get("probe") in ("1", "true", "yes")
        return JSONResponse({"statuses": get_service(request).integrations_status(probe=probe)})

    @r.get("/api/integrations/{iid}/elements")
    def integration_elements(iid: str, request: Request) -> JSONResponse:
        """Live ausgelesene, generierbare Elemente einer Integration (Gruppen/Items/Toggles/Optionen)
        fürs Checkbox-Panel im Tab."""
        return JSONResponse(get_service(request).integration_elements(iid))

    @r.post("/api/integrations/{iid}/generate")
    def integration_generate(iid: str, request: Request, body: dict = Body(...)) -> JSONResponse:
        """Baut NUR die ausgewählten Elemente in den Pool. body = {groups:{key:[ids]}, toggles, options}."""
        return JSONResponse(get_service(request).integration_generate_selected(iid, body or {}))

    @r.get("/api/streamdeck/quickstart")
    def streamdeck_quickstart_scan(request: Request) -> JSONResponse:
        """Schnellstart Schritt 1: erkannte, generierbare Integrationen (ein Scan statt N Calls)."""
        return JSONResponse(get_service(request).quickstart_scan())

    @r.post("/api/streamdeck/quickstart")
    def streamdeck_quickstart_apply(request: Request, body: dict = Body(...)) -> JSONResponse:
        """Schnellstart Schritt 2: Starter-Buttons + -Deck für die gewählten Integrationen anlegen.
        body = {ids:[integration_id, …]}."""
        return JSONResponse(get_service(request).quickstart_apply((body or {}).get("ids") or []))

    @r.post("/api/streamdeck/hwinfo/dashboard")
    def streamdeck_hwinfo_dashboard(request: Request, body: dict = Body(...)) -> JSONResponse:
        """1-Klick HWiNFO-Dashboard: Übersichts-Deck + Kategorie-Ordner aus den freigegebenen Sensoren.
        body = {color_mode:'source'|'theme', curation:'essential'|'all', render_mode:'graph'|'smart',
        override_colors:bool, clean:bool}."""
        b = body or {}
        return JSONResponse(get_service(request).build_hwinfo_dashboard(
            color_mode=str(b.get("color_mode") or "source"), curation=str(b.get("curation") or "essential"),
            render_mode=str(b.get("render_mode") or "graph"), override_colors=bool(b.get("override_colors")),
            clean=bool(b.get("clean"))))

    @r.post("/api/integrations/{iid}")
    def integrations_set(iid: str, request: Request, body: dict = Body(...)) -> JSONResponse:
        """Integration an-/abschalten (Basis nicht abschaltbar). Reines Editor-Gating —
        bestehende Buttons + Handler laufen unverändert weiter."""
        svc = get_service(request)
        ok = svc.set_integration_enabled(iid, bool((body or {}).get("enabled")))
        if not ok:
            raise HTTPException(status_code=400,
                                detail=f"Integration '{iid}' unbekannt oder nicht abschaltbar")
        return JSONResponse({"integrations": svc.integrations_public()})

    @r.post("/api/streamdeck/settings")
    def streamdeck_settings(request: Request, body: dict = Body(...)) -> JSONResponse:
        """Globale Aktualisierungs-Rate setzen (ein Push für ALLE Buttons)."""
        if "tick_seconds" not in (body or {}):
            raise HTTPException(status_code=400, detail="tick_seconds fehlt")
        return JSONResponse(get_service(request).set_tick(body["tick_seconds"]))

    @r.post("/api/streamdeck/press/{bid}")
    async def streamdeck_press(bid: str, request: Request, variant: str = "short") -> JSONResponse:
        """Aktion eines Buttons ausführen (Tastendruck). ``?variant=long`` = langer Druck
        (``long_action``); nur ``short``/``long`` sind gültig. Optionaler JSON-Körper ``{"src": …}``
        kennzeichnet die Herkunft in der Log-Zeile (z. B. ``panel``)."""
        svc = get_service(request)
        source, shown = await press_context_from_request(request)
        try:
            res = await asyncio.to_thread(svc.press, bid, variant, source, shown)
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        return JSONResponse(res)

    @r.post("/api/streamdeck/level_http/{bid}")
    async def streamdeck_level_http(bid: str, request: Request, body: dict = Body(default={})) -> JSONResponse:
        """Fader-Stellung eines ``level_http``-Buttons schreiben: ``{value: 0..100, target: "…"}``.
        Der Dienst rechnet auf [min,max] um und POSTet an die ``set_url`` aus den Button-Daten;
        Antwort = die JSON-Antwort des Ziels (+ ``fader_value``). Fehlkonfiguration → 404/400, kein Request."""
        svc = get_service(request)
        b = body if isinstance(body, dict) else {}
        res = await asyncio.to_thread(svc.level_http_set, bid, b.get("value"), b.get("target", ""))
        reason = res.get("reason") if isinstance(res, dict) else None
        status = 404 if reason == "unknown_button" else 400 if reason in ("not_level_http", "no_set_url", "bad_value") else 200
        return JSONResponse(res, status_code=status)

    @r.post("/api/streamdeck/client_event")
    async def streamdeck_client_event(request: Request) -> JSONResponse:
        """Gedrosselte Telemetrie des Touch-Panels: warum eine Tasten-Geste nichts ausgelöst hat
        (Abbruch/Verwerfen). Größenlimit, feste Felder, nur eine Log-Zeile — nichts wird gespeichert."""
        return JSONResponse(get_service(request).client_event(await read_client_event_body(request)))

    # ── Pool: Button anlegen/ändern/löschen ───────────────────────────────
    @r.post("/api/streamdeck/buttons")
    def streamdeck_upsert(request: Request, body: dict = Body(...)) -> JSONResponse:
        """Funktions-Button im Pool anlegen oder ändern."""
        try:
            btn = get_service(request).upsert_button(body or {})
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return JSONResponse(btn)

    @r.delete("/api/streamdeck/buttons/{bid}")
    def streamdeck_delete(bid: str, request: Request) -> JSONResponse:
        try:
            return JSONResponse(get_service(request).delete_button(bid))
        except ValueError as e:   # z. B. Button-Datei beim Start unlesbar (nichts wird gespeichert)
            raise HTTPException(status_code=409, detail=str(e))

    # OBSBOT-OSC-Status (Live-Diagnose im Editor: ready · osc_blocked · osc_silent · plugin_only · no_app).
    @r.get("/api/obsbot/status")
    def obsbot_status(request: Request) -> JSONResponse:
        return JSONResponse(get_service(request).obsbot_status())

    # Festgefahrenen Kamera-Zugriff abmelden + frischen COM-Worker starten (Gegenstück zu state=wedged).
    @r.post("/api/obsbot/reconnect")
    def obsbot_reconnect(request: Request) -> JSONResponse:
        return JSONResponse(get_service(request).obsbot_reconnect())

    # ── Interception-Hardware-Treiber (Makro-Editor „Senden über → 🛡 Hardware-Treiber") ──────
    @r.get("/api/interception/status")
    def interception_status(request: Request) -> JSONResponse:
        """Treiber-/Kalibrier-Status: {available, dll_path, resolved_dll, keyboard_hwid, keyboards, error}."""
        return JSONResponse(get_service(request).interception_status())

    @r.post("/api/interception/config")
    def interception_config(request: Request, body: dict = Body(default={})) -> JSONResponse:
        """DLL-Pfad / kalibrierte Tastatur-HardwareID setzen (nur übergebene Felder). {dll_path?, keyboard_hwid?}"""
        b = body or {}
        return JSONResponse(get_service(request).interception_set_config(
            dll_path=b.get("dll_path"), keyboard_hwid=b.get("keyboard_hwid")))

    @r.post("/api/interception/calibrate")
    async def interception_calibrate(request: Request, body: dict = Body(default={})) -> JSONResponse:
        """Tastatur kalibrieren: wartet auf EINEN echten Tastendruck und merkt sich die HardwareID.
        Blockiert bis Timeout → in einen Thread ausgelagert. {timeout_ms?} → {ok, device?, keyboard_hwid?, error?}."""
        svc = get_service(request)
        try:
            ms = int((body or {}).get("timeout_ms") or 8000)
        except (TypeError, ValueError):
            ms = 8000
        ms = max(1000, min(20000, ms))
        res = await asyncio.to_thread(svc.interception_calibrate, ms)
        return JSONResponse(res)

    # ── Arduino-HID-Bridge (Makro-Editor „Senden über → 🎮 Arduino-HID") ──────────────────────
    @r.get("/api/arduino/status")
    def arduino_status(request: Request) -> JSONResponse:
        """Bridge-Status: {available, port, resolved_port, ports:[{port,desc,hwid,arduino}], error}."""
        return JSONResponse(get_service(request).arduino_status())

    @r.post("/api/arduino/config")
    def arduino_config(request: Request, body: dict = Body(default={})) -> JSONResponse:
        """Bevorzugten seriellen Port setzen (leer = Auto-Discovery über die ID-Signatur). {port?}"""
        return JSONResponse(get_service(request).arduino_set_config(port=(body or {}).get("port")))

    @r.post("/api/arduino/calibrate")
    async def arduino_calibrate(request: Request, body: dict = Body(default={})) -> JSONResponse:
        """Board neu suchen (Port kann gewechselt haben) → {ok, port?, error?}. In Thread ausgelagert."""
        svc = get_service(request)
        res = await asyncio.to_thread(svc.arduino_calibrate)
        return JSONResponse(res)

    # ── Media-Player (mpv) — play_media-Aktion „Video im Fenster (Fensterquelle)" ──────────────
    # ── Mediathek-Suche (Richard 29.10.2026): Suchstand je Mediathek, Treffer auf festen Plaetzen ──
    @r.get("/api/streamdeck/library/{key}/search")
    def streamdeck_library_search_state(key: str, request: Request) -> JSONResponse:
        """Suchstand einer Mediathek: {q, gen, total, slots, hits}."""
        return JSONResponse(get_service(request).library_search_state(key))

    @r.post("/api/streamdeck/library/{key}/search")
    async def streamdeck_library_search(key: str, request: Request, body: dict = Body(default={})) -> JSONResponse:
        """Suchtext setzen (``{"q": "..."}``, leer = loeschen) — derselbe Weg wie das Suchfeld am Deck."""
        svc = get_service(request)
        res = await asyncio.to_thread(svc.library_search, key, "", str((body or {}).get("q") or ""))
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=str(res.get("reason") or "unknown_library"))
        return JSONResponse(res)

    # ── Mediathek-Karte (Richard 06.12.2026): Einstellungen je Mediathek statt Tastenwand ──
    @r.get("/api/streamdeck/library/{key}/config")
    def streamdeck_library_card(key: str, request: Request) -> JSONResponse:
        """Karte einer Mediathek: {key, label, icon, deck_id, fields, values, options, buttons}."""
        res = get_service(request).library_card(key)
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=str(res.get("reason") or "unknown_library"))
        return JSONResponse(res)

    @r.post("/api/streamdeck/library/{key}/config")
    async def streamdeck_library_card_set(key: str, request: Request, body: dict = Body(default={})) -> JSONResponse:
        """Felder der Karte speichern (nur angebotene); danach Tasten dieser Mediathek neu ableiten.
        Zweiter Host: ``cockpit/main.py`` (jede deckcore-Route in BEIDE Hosts)."""
        res = await asyncio.to_thread(get_service(request).set_library_card, key, body or {})
        if not res.get("ok"):
            code = 404 if res.get("reason") == "unknown_library" else 400
            raise HTTPException(status_code=code, detail=str(res.get("reason") or "invalid"))
        return JSONResponse(res)

    # ── Plugin-Buttons (Strang deck-plugins-20261207-01): Einstellungen je Instanz als Schema ──
    @r.get("/api/streamdeck/plugin/{key}")
    def streamdeck_plugin_settings(key: str, request: Request) -> JSONResponse:
        """Einstellungen einer Plugin-Instanz: {key, kind, deck_id, groups, fields, values}."""
        res = get_service(request).plugin_settings(key)
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=str(res.get("reason") or "unknown_plugin"))
        return JSONResponse(res)

    @r.post("/api/streamdeck/plugin/{key}")
    async def streamdeck_plugin_settings_set(key: str, request: Request, body: dict = Body(default={})) -> JSONResponse:
        """Einstellungen einer Plugin-Instanz speichern (nur angebotene Felder).
        Zweiter Host: ``cockpit/main.py`` (jede deckcore-Route in BEIDE Hosts)."""
        res = await asyncio.to_thread(get_service(request).set_plugin_settings, key, body or {})
        if not res.get("ok"):
            code = 404 if res.get("reason") in ("not_a_plugin", "unknown_library") else 400
            raise HTTPException(status_code=code, detail=str(res.get("reason") or "invalid"))
        return JSONResponse(res)

    @r.post("/api/streamdeck/plugin_instances")
    async def streamdeck_plugin_instance_create(request: Request, body: dict = Body(default={})) -> JSONResponse:
        """Neue Instanz einer Plugin-Art: {plugin, label?, library_dir?} -> {ok, key, deck, label}.
        Zweiter Host: ``cockpit/main.py``."""
        b = body or {}
        res = await asyncio.to_thread(get_service(request).create_plugin_instance, str(b.get("plugin") or ""),
                                      label=str(b.get("label") or ""), library_dir=str(b.get("library_dir") or ""))
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("reason") or "invalid"))
        return JSONResponse(res)

    @r.delete("/api/streamdeck/plugin_instances/{key}")
    async def streamdeck_plugin_instance_remove(key: str, request: Request) -> JSONResponse:
        """Angelegte Instanz beenden (nur ohne oeffnenden Button). Zweiter Host: ``cockpit/main.py``."""
        res = await asyncio.to_thread(get_service(request).remove_plugin_instance, key)
        if not res.get("ok"):
            code = 404 if res.get("reason") == "unknown_instance" else 409
            raise HTTPException(status_code=code, detail=str(res.get("reason") or "invalid"))
        return JSONResponse(res)

    @r.get("/api/streamdeck/library/{key}/cover/{track_id}")
    def streamdeck_library_cover(key: str, track_id: str, request: Request) -> FileResponse:
        """Cover eines Titels je Mediathek-Instanz. Zweiter Host: ``cockpit/main.py``."""
        path = get_service(request).library_cover(key, track_id)
        if path is None:
            raise HTTPException(status_code=404, detail="Kein Cover vorhanden")
        return FileResponse(path, headers={"Cache-Control": "private, max-age=300"})

    # ── Jukebox (Soundbibliothek + Audio-Player) ───────────────────────────────────────────
    @r.get("/api/jukebox/status")
    def jukebox_status(request: Request) -> JSONResponse:
        """Wahrheitszustand vom Player: {state, request_id, track, title, style, position, duration, reason}."""
        return JSONResponse(get_service(request).jukebox().status())

    @r.get("/api/jukebox/library")
    def jukebox_library(request: Request) -> JSONResponse:
        """Bibliothek (Ordner-Scan + library.json) und Stile (styles.json) + Config."""
        jb = get_service(request).jukebox()
        return JSONResponse({"tracks": jb.library(), "styles": jb.styles(), "config": jb.config()})

    @r.get("/api/jukebox/cover/{track_id}")
    def jukebox_cover(track_id: str, request: Request) -> FileResponse:
        path = get_service(request).jukebox().cover(track_id)
        if path is None:
            raise HTTPException(status_code=404, detail="Kein Cover vorhanden")
        return FileResponse(path, headers={"Cache-Control": "private, max-age=300"})

    @r.post("/api/jukebox/play")
    def jukebox_play(request: Request, body: dict = Body(default={})) -> JSONResponse:
        """{track, style?, request_id?} → Song starten (laufender Auftrag wird sauber ersetzt)."""
        b = body or {}
        return JSONResponse(get_service(request).jukebox().play(
            str(b.get("track") or ""), style_override=str(b.get("style") or ""),
            request_id=str(b.get("request_id") or "")))

    @r.post("/api/jukebox/stop")
    def jukebox_stop(request: Request) -> JSONResponse:
        return JSONResponse(get_service(request).jukebox().stop())

    @r.post("/api/jukebox/duck")
    def jukebox_duck(request: Request, body: dict = Body(default={})) -> JSONResponse:
        """{level: 0..1 | null} -> laufende Musik absenken/hochholen; {toggle: true} -> umschalten."""
        b = body or {}
        jb = get_service(request).jukebox()
        if b.get("toggle"):
            return JSONResponse(jb.duck_toggle(float(b.get("level") if b.get("level") is not None else 0.25)))
        level = b.get("level")
        return JSONResponse(jb.duck(None if level is None else float(level)))

    @r.post("/api/jukebox/random")
    def jukebox_random(request: Request, body: dict = Body(default={})) -> JSONResponse:
        b = body or {}
        return JSONResponse(get_service(request).jukebox().play_random(
            str(b.get("style") or ""), pick=str(b.get("pick") or "random")))

    @r.post("/api/jukebox/request")
    def jukebox_request(request: Request, body: dict = Body(default={})) -> JSONResponse:
        """{text, pick?} -> Kategorie aus dem gesprochenen Auftrag (Katalog-Woerter), neuester Song."""
        b = body or {}
        return JSONResponse(get_service(request).jukebox().play_request(
            str(b.get("text") or ""), pick=str(b.get("pick") or "latest_origin")))

    @r.post("/api/jukebox/config")
    def jukebox_config(request: Request, body: dict = Body(default={})) -> JSONResponse:
        """{library_dir?, audio_device?, mpv_path?, volume?}"""
        b = body or {}
        return JSONResponse(get_service(request).jukebox().set_config(
            library_dir=b.get("library_dir"), audio_device=b.get("audio_device"),
            mpv_path=b.get("mpv_path"), volume=b.get("volume"), category_pick=b.get("category_pick")))

    @r.post("/api/jukebox/track_style")
    def jukebox_track_style(request: Request, body: dict = Body(default={})) -> JSONResponse:
        """{track, style, title?, max_seconds?} → library.json"""
        b = body or {}
        return JSONResponse(get_service(request).jukebox().set_track_style(
            str(b.get("track") or ""), str(b.get("style") or ""), title=b.get("title"),
            max_seconds=b.get("max_seconds")))

    @r.post("/api/jukebox/populate")
    def jukebox_populate(request: Request, body: dict = Body(default={})) -> JSONResponse:
        """Pool-Buttons (je Track Toggle, je Stil Neuester, Stop) anlegen/auffrischen; {deck_id?}"""
        return JSONResponse(get_service(request).populate_jukebox(str((body or {}).get("deck_id") or "")))

    @r.get("/api/mediaplayer/status")
    def mediaplayer_status(request: Request) -> JSONResponse:
        """{available, mpv_path, active_slots, configured_path} — mpv gefunden? welche Fenster laufen?"""
        return JSONResponse(get_service(request).mediaplayer_status())

    @r.post("/api/mediaplayer/config")
    def mediaplayer_config(request: Request, body: dict = Body(default={})) -> JSONResponse:
        """mpv-Pfad setzen (falls nicht automatisch gefunden). {mpv_path?}"""
        return JSONResponse(get_service(request).mediaplayer_set_config(mpv_path=(body or {}).get("mpv_path")))

    @r.get("/api/mediaplayer/browse")
    def mediaplayer_browse(request: Request) -> JSONResponse:
        """In-App-Datei-Browser (Ordner + Videodateien) für den play_media-Editor — robuster
        Ersatz fürs OS-Dialog. ``?dir=`` (leer = Home). {dir, parent, folders[], files[], drives[]}."""
        return JSONResponse(get_service(request).mediaplayer_browse(request.query_params.get("dir") or ""))

    @r.post("/api/mediaplayer/adjust")
    def mediaplayer_adjust(request: Request, body: dict = Body(default={})) -> JSONResponse:
        """Bild-Equalizer LIVE am laufenden mpv setzen (HDR-Capture tunen ohne Neustart).
        {slot, brightness?, contrast?, gamma?, saturation?} je -100..100."""
        b = body or {}
        eq = {k: b[k] for k in ("brightness", "contrast", "gamma", "saturation") if k in b}
        return JSONResponse(get_service(request).mediaplayer_adjust(b.get("slot") or "media", eq))

    @r.post("/api/streamdeck/pick_media")
    async def streamdeck_pick_media() -> JSONResponse:
        """Nativer Datei-Dialog (Windows) für eine Videodatei (play_media). {path, name} (cancelled=true)."""
        ps = r'''
Add-Type -AssemblyName System.Windows.Forms
$f = New-Object System.Windows.Forms.OpenFileDialog
$f.Title = 'Videodatei waehlen'
$f.Filter = 'Videos|*.mp4;*.mkv;*.mov;*.webm;*.avi;*.m4v;*.gif|Alle Dateien|*.*'
if ($f.ShowDialog() -ne [System.Windows.Forms.DialogResult]::OK) { '{}'; exit }
(@{ path = $f.FileName } | ConvertTo-Json -Compress)
'''
        import subprocess

        def _run() -> str:
            try:
                pr = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", ps],
                                    capture_output=True, text=True, timeout=180,
                                    creationflags=0x08000000)
                return (pr.stdout or "").strip()
            except Exception:  # noqa: BLE001
                return ""
        out = await asyncio.to_thread(_run)
        try:
            data = json.loads(out) if out else {}
        except Exception:  # noqa: BLE001
            data = {}
        path = (data.get("path") or "").strip()
        if not path:
            return JSONResponse({"ok": False, "cancelled": True})
        return JSONResponse({"ok": True, "path": path, "name": Path(path).name})

    # ── Decks: Liste + literale Routen (VOR den /{deck_id}-Routen) ─────────
    @r.post("/api/streamdeck/decks")
    def streamdeck_decks(request: Request, body: dict = Body(...)) -> JSONResponse:
        """Deck-Liste (Existenz + Reihenfolge + Label/Icon) setzen."""
        return JSONResponse(get_service(request).set_decks((body or {}).get("decks") or []))

    @r.post("/api/streamdeck/deck/add")
    def streamdeck_deck_add(request: Request, body: dict = Body(...)) -> JSONResponse:
        """Neues Deck. ``copy_from`` (optional) = Deck duplizieren. ``folder`` (optional) =
        als Ordner anlegen (nicht in der Panel-Tableiste, nur per open_deck erreichbar)."""
        b = body or {}
        return JSONResponse(get_service(request).add_deck(
            b.get("label", ""), b.get("icon", "🎛"), b.get("copy_from", ""), b.get("folder"),
            make_opener=bool(b.get("make_opener"))))   # frischer Ordner sofort „aktiv"/angehakt (Öffner anlegen)

    @r.post("/api/streamdeck/deck/delete")
    def streamdeck_deck_delete(request: Request, body: dict = Body(...)) -> JSONResponse:
        return JSONResponse(get_service(request).delete_deck((body or {}).get("id", "")))

    @r.post("/api/streamdeck/deck/{deck_id}/folder")
    def streamdeck_deck_folder(deck_id: str, request: Request, body: dict = Body(...)) -> JSONResponse:
        """Deck ↔ Ordner umschalten (Ordner = nicht in der Panel-Tableiste)."""
        return JSONResponse(get_service(request).set_deck_folder(deck_id, bool((body or {}).get("folder"))))

    @r.post("/api/streamdeck/deck/{deck_id}/theme")
    def streamdeck_deck_theme(deck_id: str, request: Request, body: dict = Body(...)) -> JSONResponse:
        """Deck-Theme-Override setzen/entfernen ({name, vars} oder leer = folgt dem globalen Theme)."""
        return JSONResponse(get_service(request).set_deck_theme(deck_id, (body or {}).get("theme")))

    @r.post("/api/streamdeck/look")
    def streamdeck_look(request: Request, body: dict = Body(...)) -> JSONResponse:
        """Globalen Deck-Look setzen (Kachel-Stil-Default / Druck-Bestaetigung / Ordner-Rahmen)."""
        return JSONResponse(get_service(request).set_look(body or {}))

    @r.get("/api/streamdeck/scene_flow")
    def streamdeck_scene_flow_get(request: Request) -> JSONResponse:
        """„Logischer" Szenen-Ablauf (map + Rücksprung-Szenen) + verfügbare OBS-Szenen (für den Editor)."""
        svc = get_service(request)
        scenes: list = []
        if obs_scenes is not None:
            try:
                scenes = obs_scenes() or []
            except Exception:  # noqa: BLE001
                scenes = []
        return JSONResponse({"scene_flow": svc.scene_flow(), "scenes": [str(s) for s in scenes]})

    @r.post("/api/streamdeck/scene_flow")
    def streamdeck_scene_flow_set(request: Request, body: dict = Body(...)) -> JSONResponse:
        """Szenen-Ablauf-Graph KOMPLETT setzen ({map, return} bzw. {scene_flow:{…}})."""
        b = body or {}
        return JSONResponse(get_service(request).set_scene_flow(b.get("scene_flow") or b))

    @r.post("/api/streamdeck/scene_flow/build")
    def streamdeck_scene_flow_build(request: Request, body: dict = Body(...)) -> JSONResponse:
        """„Logisches Szenen-Deck" bauen (Ordner + smart-Buttons + Default-Ablauf). Szenen via obs_scenes-Hook."""
        svc = get_service(request)
        scenes = (body or {}).get("scenes")
        if not scenes:
            if obs_scenes is None:
                raise HTTPException(status_code=503, detail="Keine OBS-Quelle konfiguriert.")
            try:
                scenes = obs_scenes() or []
            except Exception as e:  # noqa: BLE001
                raise HTTPException(status_code=503, detail=f"OBS nicht erreichbar: {e}")
        if not scenes:
            raise HTTPException(status_code=503, detail="Keine OBS-Szenen gefunden (ist OBS verbunden?).")
        res = svc.build_scene_flow_deck(scenes, label=(body or {}).get("label") or "🎬 Szenen")
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("reason", "build fehlgeschlagen"))
        return JSONResponse(res)

    @r.post("/api/streamdeck/deck/populate_obs_scenes")
    def streamdeck_deck_populate_scenes(request: Request, body: dict = Body(...)) -> JSONResponse:
        """Pro OBS-Szene einen Szenen-Wechsel-Button im Ziel-Deck (idempotent). Szenenquelle =
        injizierter ``obs_scenes``-Hook (Core bleibt OBS-entkoppelt)."""
        svc = get_service(request)
        b = body or {}
        if obs_scenes is None:
            raise HTTPException(status_code=503, detail="Keine OBS-Quelle konfiguriert.")
        try:
            scenes = obs_scenes() or []
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=503, detail=f"OBS nicht erreichbar: {e}")
        if not scenes:
            raise HTTPException(status_code=503, detail="Keine OBS-Szenen gefunden (ist OBS verbunden?).")
        deck_id = (b.get("deck_id") or "").strip()
        if not deck_id:
            label = (b.get("deck_label") or "Szenen").strip() or "Szenen"
            existing = next((d for d in svc.decks() if d["label"].lower() == label.lower()), None)
            deck_id = existing["id"] if existing else svc.add_deck(label, b.get("deck_icon") or "🎬")["id"]
        res = svc.populate_obs_scenes(deck_id, scenes)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("reason", "populate fehlgeschlagen"))
        return JSONResponse(res)

    # ── Pro Deck: Layout / Kategorien / Reihenfolge / Items ───────────────
    @r.post("/api/streamdeck/deck/{deck_id}/layout")
    def streamdeck_deck_layout(deck_id: str, request: Request, body: dict = Body(...)) -> JSONResponse:
        return JSONResponse(get_service(request).set_deck_layout(deck_id, body or {}))

    @r.post("/api/streamdeck/deck/{deck_id}/categories")
    def streamdeck_deck_categories(deck_id: str, request: Request, body: dict = Body(...)) -> JSONResponse:
        return JSONResponse(get_service(request).set_deck_categories(deck_id, (body or {}).get("categories") or []))

    @r.post("/api/streamdeck/deck/{deck_id}/category/rename")
    def streamdeck_deck_cat_rename(deck_id: str, request: Request, body: dict = Body(...)) -> JSONResponse:
        b = body or {}
        return JSONResponse(get_service(request).rename_deck_category(deck_id, b.get("old", ""), b.get("new", "")))

    @r.post("/api/streamdeck/deck/{deck_id}/category/delete")
    def streamdeck_deck_cat_delete(deck_id: str, request: Request, body: dict = Body(...)) -> JSONResponse:
        return JSONResponse(get_service(request).delete_deck_category(deck_id, (body or {}).get("name", "")))

    # ── Pool-Kategorien (klappbare Gruppen des Button-Pools im Editor) ──────────────────────
    @r.post("/api/streamdeck/pool_categories")
    def streamdeck_pool_categories(request: Request, body: dict = Body(...)) -> JSONResponse:
        return JSONResponse(get_service(request).set_pool_categories((body or {}).get("categories") or []))

    @r.post("/api/streamdeck/pool_category/add")
    def streamdeck_pool_cat_add(request: Request, body: dict = Body(...)) -> JSONResponse:
        return JSONResponse(get_service(request).add_pool_category((body or {}).get("name", "")))

    @r.post("/api/streamdeck/pool_category/rename")
    def streamdeck_pool_cat_rename(request: Request, body: dict = Body(...)) -> JSONResponse:
        b = body or {}
        return JSONResponse(get_service(request).rename_pool_category(b.get("old", ""), b.get("new", "")))

    @r.post("/api/streamdeck/pool_category/delete")
    def streamdeck_pool_cat_delete(request: Request, body: dict = Body(...)) -> JSONResponse:
        return JSONResponse(get_service(request).delete_pool_category((body or {}).get("name", "")))

    @r.post("/api/streamdeck/buttons/{bid}/pool_category")
    def streamdeck_button_pool_cat(bid: str, request: Request, body: dict = Body(...)) -> JSONResponse:
        return JSONResponse(get_service(request).set_button_pool_category(bid, (body or {}).get("category", "")))

    @r.post("/api/streamdeck/deck/{deck_id}/reorder")
    def streamdeck_deck_reorder(deck_id: str, request: Request, body: dict = Body(...)) -> JSONResponse:
        return JSONResponse(get_service(request).reorder_deck(deck_id, (body or {}).get("ids") or []))

    @r.post("/api/streamdeck/deck/{deck_id}/item")
    def streamdeck_deck_item_add(deck_id: str, request: Request, body: dict = Body(...)) -> JSONResponse:
        b = body or {}
        return JSONResponse(get_service(request).add_item(
            deck_id, b.get("button", ""), b.get("category", ""), b.get("index")))

    @r.delete("/api/streamdeck/deck/{deck_id}/item/{button_id}")
    def streamdeck_deck_item_remove(deck_id: str, button_id: str, request: Request) -> JSONResponse:
        return JSONResponse(get_service(request).remove_item(deck_id, button_id))

    @r.post("/api/streamdeck/deck/{deck_id}/item/{button_id}")
    def streamdeck_deck_item_patch(deck_id: str, button_id: str, request: Request, body: dict = Body(...)) -> JSONResponse:
        """Item EINES Decks ändern: beliebige Kombination aus category / style / hidden / Größe (w/h) / Position (x/y)."""
        svc = get_service(request)
        b = body or {}
        res = {"ok": True}
        if "category" in b:
            res = svc.assign_item_category(deck_id, button_id, b.get("category", ""))
        if "style" in b:
            res = svc.set_item_style(deck_id, button_id, b.get("style") or {})
        if "hidden" in b:
            res = svc.set_item_hidden(deck_id, button_id, bool(b.get("hidden")))
        if "w" in b or "h" in b:
            res = svc.set_item_size(deck_id, button_id, b.get("w"), b.get("h"))
        if "x" in b or "y" in b:
            res = svc.set_item_pos(deck_id, button_id, b.get("x"), b.get("y"))
        return JSONResponse(res)

    @r.post("/api/streamdeck/deck/{deck_id}/positions")
    def streamdeck_deck_positions(deck_id: str, request: Request, body: dict = Body(...)) -> JSONResponse:
        """Bulk-Positionen aus dem gridstack-Editor (ein Save): {positions:[{button,x,y,w,h}, …]}."""
        return JSONResponse(get_service(request).set_deck_positions(deck_id, (body or {}).get("positions") or []))

    # ── DisplayFusion ─────────────────────────────────────────────────────
    @r.get("/api/displayfusion/profiles")
    def displayfusion_profiles(request: Request) -> JSONResponse:
        return JSONResponse(get_service(request).displayfusion_profiles())

    @r.get("/api/hwinfo/sensors")
    def hwinfo_sensors(request: Request) -> JSONResponse:
        """HWiNFO-Sensorliste fürs Editor-Dropdown (leer, wenn HWiNFO/Quelle nicht verfügbar)."""
        return JSONResponse(get_service(request).hwinfo_sensors())

    @r.get("/api/weather/status")
    def weather_status(request: Request) -> JSONResponse:
        """Aktuelles Wetter + Standort (gecacht; Open-Meteo + IP-Auto-Standort, key-frei)."""
        return JSONResponse(get_service(request).weather_status())

    @r.post("/api/weather/config")
    def weather_config(request: Request, body: dict = Body(...)) -> JSONResponse:
        """Standort setzen. body = {auto:true} | {city:"…"} | {lat:..,lon:..,place:"…"}."""
        b = body or {}
        return JSONResponse(get_service(request).set_weather_config(
            lat=b.get("lat"), lon=b.get("lon"), place=b.get("place", ""),
            city=b.get("city", ""), auto=bool(b.get("auto"))))

    @r.get("/api/frametime/status")
    def frametime_status(request: Request) -> JSONResponse:
        """PresentMon-FPS/Frametime-Status (available/presenting/reason) — startet den Sampler lazy."""
        return JSONResponse(get_service(request).frametime_status())

    @r.get("/api/frametime/series")
    def frametime_series(request: Request) -> JSONResponse:
        """High-Rate-Verlauf für die Graph-Kachel. ``?kind=fps|frametime``."""
        kind = "frametime" if request.query_params.get("kind") == "frametime" else "fps"
        return JSONResponse(get_service(request).frametime_series(kind))

    @r.get("/api/frametime/config")
    def frametime_config(request: Request) -> JSONResponse:
        """Aktuelle Extra-Deny-Liste des Spiel-Scans (config-erweiterbar statt hartcodiert)."""
        return JSONResponse(get_service(request).frametime_config())

    @r.post("/api/frametime/config")
    def frametime_set_config(request: Request, body: dict = Body(...)) -> JSONResponse:
        """Extra-Deny-Substrings setzen + persistieren. body = {deny:[…]} — auch remote (Mirror-Rename fixen)."""
        return JSONResponse(get_service(request).frametime_set_deny(body.get("deny") or []))

    @r.post("/api/streamdeck/deck/{deck_id}/populate_displayfusion")
    def streamdeck_deck_populate_df(deck_id: str, request: Request) -> JSONResponse:
        res = get_service(request).populate_displayfusion_profiles(deck_id)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("reason", "keine Profile / unbekanntes Deck"))
        return JSONResponse(res)

    @r.post("/api/streamdeck/wavelink/build")
    def streamdeck_wavelink_build(request: Request, body: dict = Body(default={})) -> JSONResponse:
        """Legt die Wave-Link-Buttons (Geräte/Mixes/Channels) aus dem Live-Zustand IM POOL an
        (Pool-Kategorie „Wave Link") — KEINE Deck-Anlage. Platzierung per Drag&Drop im Decks-Tab."""
        res = get_service(request).populate_wavelink()
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("reason", "fehlgeschlagen"))
        return JSONResponse(res)

    @r.post("/api/streamdeck/winaudio/build")
    def streamdeck_winaudio_build(request: Request, body: dict = Body(default={})) -> JSONResponse:
        """Legt einen „Windows-Lautstärke-Regler" (Master-Fader + VU) IM POOL an (Pool-Kategorie
        „Audio") — KEINE Deck-Anlage. Platzierung per Drag&Drop im Decks-Tab."""
        res = get_service(request).populate_winaudio_volume()
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("reason", "fehlgeschlagen"))
        return JSONResponse(res)

    @r.post("/api/streamdeck/numpad/build")
    def streamdeck_numpad_build(request: Request, body: dict = Body(default={})) -> JSONResponse:
        """Baut ein komplettes Ziffernblock-Deck (jede Taste = hotkey über den Arduino-HID-Chip)."""
        res = get_service(request).populate_numpad()
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("reason", "fehlgeschlagen"))
        return JSONResponse(res)

    # ── Interaktives Audio-Mixer-Deck (Deck-Typ auto='audio_mixer', rendert live) ─────────
    @r.get("/api/streamdeck/audio_mixer")
    def streamdeck_audio_mixer_status(request: Request) -> JSONResponse:
        """{enabled, hidden:[procname,…]} des interaktiven Audio-Mixer-Decks."""
        return JSONResponse(get_service(request).audio_mixer_status())

    @r.post("/api/streamdeck/audio_mixer")
    def streamdeck_audio_mixer(request: Request, body: dict = Body(default={})) -> JSONResponse:
        """Interaktives Audio-Mixer-Deck an/aus. {enabled:true|false} → legt das Deck an / entfernt es."""
        return JSONResponse(get_service(request).set_audio_mixer(bool((body or {}).get("enabled"))))

    @r.post("/api/streamdeck/audio_mixer/hide")
    def streamdeck_audio_mixer_hide(request: Request, body: dict = Body(...)) -> JSONResponse:
        """Programm im Mixer dauerhaft aus-/einblenden (Ausblend-Liste). {proc, hidden:true|false}"""
        b = body or {}
        if not b.get("proc"):
            raise HTTPException(status_code=400, detail="proc erforderlich")
        return JSONResponse(get_service(request).set_audio_mixer_hidden(b.get("proc", ""), bool(b.get("hidden", True))))

    @r.post("/api/streamdeck/audio_mixer/size")
    def streamdeck_audio_mixer_size(request: Request, body: dict = Body(default={})) -> JSONResponse:
        """Mixer-Darstellung: Fader-Spannweite (Felder 1..4) + nur-Symbol. {w?, h?, icon_only?}"""
        b = body or {}
        return JSONResponse(get_service(request).set_audio_mixer_size(b.get("w"), b.get("h"), b.get("icon_only")))

    # ── Presets NUR in den Pool generieren (keine Deck-Platzierung) — für die Button-Pool-Ansicht ──
    @r.post("/api/streamdeck/generate/displayfusion")
    def streamdeck_generate_df(request: Request) -> JSONResponse:
        res = get_service(request).generate_displayfusion_buttons()
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("reason", "keine Profile"))
        return JSONResponse(res)

    @r.post("/api/streamdeck/generate/hwinfo")
    def streamdeck_generate_hwinfo(request: Request, body: dict = Body(default={})) -> JSONResponse:
        """Pro freigegebenem HWiNFO-Sensor einen Anzeige-Button im Pool (Kategorie „HWiNFO").
        body.render = 'value' | 'graph'."""
        res = get_service(request).generate_hwinfo_buttons((body or {}).get("render", "value"))
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("reason", "keine Sensoren"))
        return JSONResponse(res)

    @r.post("/api/streamdeck/generate/obsbot")
    def streamdeck_generate_obsbot(request: Request, body: dict = Body(default={})) -> JSONResponse:
        """Pro OBSBOT-Kamera ein Button-Set im Pool (Tracking + Zentrieren + Schwenken hoch/runter/links/rechts)."""
        res = get_service(request).generate_obsbot_buttons(int((body or {}).get("cameras", 2) or 2))
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("reason", "fehlgeschlagen"))
        return JSONResponse(res)

    @r.post("/api/streamdeck/generate/obs_scenes")
    def streamdeck_generate_obs(request: Request) -> JSONResponse:
        if obs_scenes is None:
            raise HTTPException(status_code=503, detail="Keine OBS-Quelle konfiguriert.")
        try:
            scenes = obs_scenes() or []
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=503, detail=f"OBS nicht erreichbar: {e}")
        if not scenes:
            raise HTTPException(status_code=503, detail="Keine OBS-Szenen gefunden (ist OBS verbunden?).")
        res = get_service(request).generate_obs_scene_buttons(scenes)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("reason", "fehlgeschlagen"))
        return JSONResponse(res)

    # ── Wave Link (Audio-Mischpult, direkter JSON-RPC-Client) ─────────────
    @r.get("/api/wavelink/status")
    def wavelink_status(request: Request) -> JSONResponse:
        """Wave-Link-Verbindungs-/App-Status. ``?probe=1`` erzwingt einen Verbindungsversuch."""
        probe = request.query_params.get("probe") in ("1", "true", "yes")
        return JSONResponse(get_service(request).wavelink_status(probe=probe))

    @r.get("/api/wavelink/state")
    def wavelink_state(request: Request) -> JSONResponse:
        """{app, mixes, channels, outputDevices, mainOutput} — Editor-Auswahllisten + Generator."""
        return JSONResponse(get_service(request).wavelink_snapshot())

    @r.get("/api/wavelink/meters")
    def wavelink_meters(request: Request) -> JSONResponse:
        """Aktuelle VU-Pegel {meters:{id:0..1}} — das Panel pollt das schnell. ``?ids=a,b`` filtert."""
        ids_q = request.query_params.get("ids") or ""
        ids = [s for s in ids_q.split(",") if s] or None
        return JSONResponse(get_service(request).wavelink_meters(ids))

    @r.get("/api/wavelink/icon")
    def wavelink_icon(request: Request) -> Response:
        """Früher das 1:1-Wave-Link-Channel-Icon; seit 03.10.2026 abgeschaltet (Wave-Link-Absturz beim
        Icon-Rendern) → immer 404, der Fader fällt auf sein Symbol zurück. Route bleibt für alte Bundles."""
        png = get_service(request).wavelink_icon(request.query_params.get("id") or "")
        if not png:
            return Response(status_code=404)
        return Response(content=png, media_type="image/png", headers={"Cache-Control": "max-age=3600"})

    @r.post("/api/wavelink/config")
    def wavelink_config(request: Request, body: dict = Body(...)) -> JSONResponse:
        """Wave-Link-Host/Port überschreiben (sonst Auto-Discovery) → neu verbinden + Status."""
        b = body or {}
        return JSONResponse(get_service(request).set_wavelink_config(host=b.get("host"), port=b.get("port")))

    @r.post("/api/wavelink/level")
    def wavelink_level(request: Request, body: dict = Body(...)) -> JSONResponse:
        """Stufenloser Fader: Mix-/Channel-Level (0..100) setzen.
        {target_type:'mix'|'channel', id, level, mix_id?}"""
        b = body or {}
        if "id" not in b or "level" not in b:
            raise HTTPException(status_code=400, detail="id und level erforderlich")
        return JSONResponse(get_service(request).wavelink_set_level(
            b.get("target_type", "mix"), b.get("id", ""), b.get("level", 0), b.get("mix_id", "")))

    @r.post("/api/wavelink/mute")
    def wavelink_mute(request: Request, body: dict = Body(...)) -> JSONResponse:
        """Mix-/Channel-Mute setzen/toggeln. {target_type, id, muted?, mix_id?}"""
        b = body or {}
        if "id" not in b:
            raise HTTPException(status_code=400, detail="id erforderlich")
        return JSONResponse(get_service(request).wavelink_set_mute(
            b.get("target_type", "mix"), b.get("id", ""), b.get("muted"), b.get("mix_id", "")))

    @r.post("/api/wavelink/main_output")
    def wavelink_main_output(request: Request, body: dict = Body(...)) -> JSONResponse:
        """Monitor-Hauptausgang auf ein Gerät setzen. {output_device_id, output_id?}"""
        b = body or {}
        if not b.get("output_device_id"):
            raise HTTPException(status_code=400, detail="output_device_id erforderlich")
        return JSONResponse(get_service(request).wavelink_set_main_output(
            b.get("output_device_id", ""), b.get("output_id", "")))

    # ── Windows-Standard-Ausgabegerät (winaudio) — Editor-Dropdown ────────
    @r.get("/api/winaudio/devices")
    def winaudio_devices(request: Request) -> JSONResponse:
        """Aktive Windows-Ausgabegeräte {available, devices:[{id,name}]} fürs Editor-Dropdown
        (winaudio-Action „Windows-Standard setzen" + winaudio_default-Monitor)."""
        return JSONResponse(get_service(request).winaudio_devices())

    # ── Windows-Master-Lautstärke + VU (Volume-Fader-Kachel) ──────────────
    @r.get("/api/winaudio/volume")
    def winaudio_volume(request: Request) -> JSONResponse:
        """{available, level(0..100), muted, peak(0..1)} des Master-Reglers — das Panel pollt das
        schnell fürs Live-VU + den Reglerstand. ``?device=<id>`` = bestimmtes Gerät (sonst Standard)."""
        dev = request.query_params.get("device") or ""
        return JSONResponse(get_service(request).winaudio_volume(dev))

    @r.post("/api/winaudio/volume")
    def winaudio_set_volume(request: Request, body: dict = Body(...)) -> JSONResponse:
        """Stufenloser Master-Fader: Lautstärke (0..100) setzen. {level, device_id?}"""
        b = body or {}
        if "level" not in b:
            raise HTTPException(status_code=400, detail="level erforderlich")
        return JSONResponse(get_service(request).winaudio_set_volume(b.get("level"), b.get("device_id", "")))

    @r.post("/api/winaudio/mute")
    def winaudio_set_mute(request: Request, body: dict = Body(default={})) -> JSONResponse:
        """Master-Mute setzen/umschalten. {muted?, device_id?} (muted weglassen = toggle)."""
        b = body or {}
        return JSONResponse(get_service(request).winaudio_set_mute(b.get("muted"), b.get("device_id", "")))

    # ── App-Mixer: Lautstärke/Mute/VU je Programm (ISimpleAudioVolume) ─────
    @r.get("/api/winaudio/sessions")
    def winaudio_sessions(request: Request) -> JSONResponse:
        """Aktive App-Audio-Sessions {available, sessions:[{id,name,proc}]} fürs Editor-Dropdown
        (app_audio-Action / app_volume-Monitor) + App-Mixer-Generator."""
        return JSONResponse(get_service(request).audio_sessions())

    @r.get("/api/winaudio/app_volume")
    def winaudio_app_volume(request: Request) -> JSONResponse:
        """{available, level(0..100), muted, peak(0..1)} eines Programms — die Fader-Kachel pollt das
        schnell fürs Live-VU + den Reglerstand. ``?proc=<procname>`` (z.B. spotify.exe)."""
        return JSONResponse(get_service(request).app_volume(request.query_params.get("proc") or ""))

    @r.get("/api/winaudio/snapshot")
    def winaudio_snapshot(request: Request) -> JSONResponse:
        """EIN gebündelter Live-Snapshot: Master + ``?device=<id>`` (mehrfach) + ``?proc=<name>``
        (mehrfach) in EINER Antwort → {available, master, devices:{id:…}, apps:{proc:…}}. Ersetzt die
        N Einzel-Polls der Live-Fader/des Mixers durch genau einen Request je Tick (entlastet das
        HTTP/1.1-6-Verbindungs-Limit am Tablet)."""
        qp = request.query_params
        devs = [x for x in qp.getlist("device") if x]
        procs = [x for x in qp.getlist("proc") if x]
        return JSONResponse(get_service(request).winaudio_snapshot(devs, procs))

    @r.post("/api/streamdeck/audio_sub")
    def streamdeck_audio_sub(request: Request, body: dict = Body(...)) -> JSONResponse:
        """Ein Panel meldet seine sichtbaren Audio-Targets → der Server pusht NUR deren Live-Snapshot über
        das SSE-Topic ``streamdeck:audio`` (statt 90-ms-HTTP-Poll). Body: {token, devices?, procs?,
        wavelink?, all_apps?}. Keepalive: das Panel re-postet periodisch; leere Targets = abmelden."""
        b = body or {}
        return JSONResponse(get_service(request).set_audio_subscription(
            b.get("token", ""), b.get("devices"), b.get("procs"),
            bool(b.get("wavelink")), bool(b.get("all_apps"))))

    @r.post("/api/winaudio/app_volume")
    def winaudio_app_set_volume(request: Request, body: dict = Body(...)) -> JSONResponse:
        """Stufenloser App-Fader: Lautstärke (0..100) eines Programms setzen. {proc, level}"""
        b = body or {}
        if "level" not in b or not b.get("proc"):
            raise HTTPException(status_code=400, detail="proc und level erforderlich")
        return JSONResponse(get_service(request).app_set_volume(b.get("proc", ""), b.get("level")))

    @r.post("/api/winaudio/app_mute")
    def winaudio_app_set_mute(request: Request, body: dict = Body(default={})) -> JSONResponse:
        """App-Mute setzen/umschalten. {proc, muted?} (muted weglassen = toggle)."""
        b = body or {}
        if not b.get("proc"):
            raise HTTPException(status_code=400, detail="proc erforderlich")
        return JSONResponse(get_service(request).app_set_mute(b.get("proc", ""), b.get("muted")))

    @r.get("/api/winaudio/app_icon")
    def winaudio_app_icon(request: Request) -> Response:
        """App-Icon (PNG) eines Programms aus dessen laufender .exe — für die Fader-Kacheln. ``?proc=``.
        404, wenn kein Icon (Frontend fällt dann auf Emoji/Titel zurück)."""
        png = get_service(request).app_icon(request.query_params.get("proc") or "")
        if not png:
            raise HTTPException(status_code=404, detail="kein Icon")
        return Response(content=png, media_type="image/png", headers={"Cache-Control": "max-age=3600"})

    @r.get("/api/streamdeck/file_icon")
    def streamdeck_file_icon(request: Request) -> Response:
        """Echtes Icon (PNG) einer Datei (.lnk/.exe …) — für die Desktop-Ordner-Buttons. ``?path=``.
        404, wenn kein Icon (Frontend fällt auf das Typ-Emoji zurück)."""
        png = get_service(request).file_icon(request.query_params.get("path") or "")
        if not png:
            raise HTTPException(status_code=404, detail="kein Icon")
        return Response(content=png, media_type="image/png", headers={"Cache-Control": "max-age=86400"})

    @r.post("/api/streamdeck/preset")
    def streamdeck_preset(request: Request, body: dict = Body(...)) -> JSONResponse:
        """Editor-Vorlage für eine Aktion: {monitor, states, default} (+ render?) — füllt Symbol +
        Logik vor. Body {action:{…}}."""
        return JSONResponse(get_service(request).button_preset((body or {}).get("action") or {}))

    @r.post("/api/streamdeck/pick_folder")
    async def streamdeck_pick_folder() -> JSONResponse:
        """Nativer Ordner-Dialog (Windows) für die open_folder-Aktion. {path, name} (cancelled=true)."""
        ps = r'''
Add-Type -AssemblyName System.Windows.Forms
$f = New-Object System.Windows.Forms.FolderBrowserDialog
$f.Description = 'Ordner waehlen'
if ($f.ShowDialog() -ne [System.Windows.Forms.DialogResult]::OK) { '{}'; exit }
(@{ path = $f.SelectedPath } | ConvertTo-Json -Compress)
'''
        import subprocess

        def _run() -> str:
            try:
                pr = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", ps],
                                    capture_output=True, text=True, timeout=180,
                                    creationflags=0x08000000)
                return (pr.stdout or "").strip()
            except Exception:  # noqa: BLE001
                return ""
        out = await asyncio.to_thread(_run)
        try:
            data = json.loads(out) if out else {}
        except Exception:  # noqa: BLE001
            data = {}
        path = (data.get("path") or "").strip()
        if not path:
            return JSONResponse({"ok": False, "cancelled": True})
        return JSONResponse({"ok": True, "path": path, "name": Path(path).name})

    # ── Backup / Umzug: portable Export-Datei (Config + Icons) + Import + Auto-Snapshots ──
    def _icd():
        return (Path(static_dir) / "sd_icons" / "user") if static_dir is not None else None

    @r.get("/api/streamdeck/export")
    def streamdeck_export(request: Request) -> Response:
        """Portable Backup-Datei (ZIP: Config + Custom-Icons) als Download — für Umzug/Sicherung."""
        import time as _t
        data = get_service(request).export_zip(_icd())
        fname = "rigzdeck-backup-" + _t.strftime("%Y%m%d-%H%M%S") + ".zip"
        return Response(content=data, media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{fname}"'})

    @r.post("/api/streamdeck/import")
    async def streamdeck_import(request: Request, file: UploadFile = File(...)) -> JSONResponse:
        """Backup-Datei (ZIP) zurückspielen: Decks + Buttons + Icons (vorher Auto-Snapshot)."""
        raw = await file.read()
        try:
            return JSONResponse(get_service(request).import_zip(raw, _icd()))
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"Import fehlgeschlagen: {e}")

    @r.get("/api/streamdeck/backups")
    def streamdeck_backups(request: Request) -> JSONResponse:
        return JSONResponse({"backups": get_service(request).list_backups()})

    @r.post("/api/streamdeck/backups/restore")
    def streamdeck_backups_restore(request: Request, body: dict = Body(...)) -> JSONResponse:
        try:
            return JSONResponse(get_service(request).restore_backup((body or {}).get("name", "")))
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))

    # ── Icon-Helfer (nur wenn static_dir gesetzt) ─────────────────────────
    if static_dir is not None:
        icon_dir = Path(static_dir) / "sd_icons" / "user"

        @r.post("/api/streamdeck/upload_icon")
        async def streamdeck_upload_icon(file: UploadFile = File(...)) -> dict:
            """Eigenes Button-Bild hochladen → static/sd_icons/user/ (URL per Inhalts-Hash)."""
            raw = await file.read()
            if not raw:
                raise HTTPException(status_code=400, detail="Leere Datei")
            if len(raw) > 4_000_000:
                raise HTTPException(status_code=413, detail="Bild zu groß (max 4 MB)")
            fname = file.filename or "icon.png"
            ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else "png"
            if ext not in ("png", "jpg", "jpeg", "gif", "webp"):
                raise HTTPException(status_code=415, detail="Nur PNG/JPG/GIF/WEBP")
            stem = re.sub(r"[^a-z0-9_-]+", "-", fname.rsplit(".", 1)[0].lower()).strip("-") or "icon"
            h = hashlib.sha1(raw).hexdigest()[:8]
            icon_dir.mkdir(parents=True, exist_ok=True)
            name = f"{stem}-{h}.{ext}"
            (icon_dir / name).write_bytes(raw)
            return {"ok": True, "url": f"/static/sd_icons/user/{name}", "name": name}

        @r.post("/api/streamdeck/pick_file")
        async def streamdeck_pick_file() -> JSONResponse:
            """Nativer Datei-Dialog (Windows) zum Wählen einer .exe/.py/.lnk… für die launch-Aktion;
            extrahiert zugleich das Icon als PNG. {path, name, icon_url} (cancelled=true bei Abbruch)."""
            ps = r'''
Add-Type -AssemblyName System.Windows.Forms,System.Drawing
$f = New-Object System.Windows.Forms.OpenFileDialog
$f.Title = 'Programm oder Script waehlen'
$f.Filter = 'Programme und Scripts|*.exe;*.bat;*.cmd;*.lnk;*.py;*.ps1;*.com|Alle Dateien|*.*'
if ($f.ShowDialog() -ne [System.Windows.Forms.DialogResult]::OK) { '{}'; exit }
$path = $f.FileName
$icon = ''
try {
  $tmp = Join-Path $env:TEMP ('sdicon_' + [guid]::NewGuid().ToString('N') + '.png')
  $ic = [System.Drawing.Icon]::ExtractAssociatedIcon($path)
  $ic.ToBitmap().Save($tmp, [System.Drawing.Imaging.ImageFormat]::Png)
  $icon = $tmp
} catch {}
(@{ path = $path; icon = $icon } | ConvertTo-Json -Compress)
'''
            import subprocess

            def _run() -> str:
                try:
                    pr = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", ps],
                                        capture_output=True, text=True, timeout=180,
                                        creationflags=0x08000000)
                    return (pr.stdout or "").strip()
                except Exception:  # noqa: BLE001
                    return ""
            out = await asyncio.to_thread(_run)
            try:
                data = json.loads(out) if out else {}
            except Exception:  # noqa: BLE001
                data = {}
            path = (data.get("path") or "").strip()
            if not path:
                return JSONResponse({"ok": False, "cancelled": True})
            icon_url = ""
            tmp_icon = (data.get("icon") or "").strip()
            try:
                if tmp_icon and Path(tmp_icon).exists():
                    raw = Path(tmp_icon).read_bytes()
                    if raw:
                        h = hashlib.sha1(raw).hexdigest()[:12]
                        icon_dir.mkdir(parents=True, exist_ok=True)
                        dest = icon_dir / f"exe-{h}.png"
                        if not dest.exists():
                            dest.write_bytes(raw)
                        icon_url = f"/static/sd_icons/user/{dest.name}"
                    try:
                        Path(tmp_icon).unlink()
                    except Exception:  # noqa: BLE001
                        pass
            except Exception:  # noqa: BLE001
                pass
            return JSONResponse({"ok": True, "path": path, "name": Path(path).stem, "icon_url": icon_url})

    return r
