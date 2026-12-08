# deckcore

**Generic Stream-Deck engine** — a config-driven button registry with a pluggable
capability system, a "decks" view-template model, and Preact UI modules (editor + touch
panel). deckcore is a *library*, not a standalone app: a host application embeds
`DeckCoreService`, injects its own capabilities/paths, seeds its own buttons, and serves
the UI.

It powers **RigzDeck** — a lightweight standalone stream-deck app (turn any tablet into a
deck) — and can be embedded in any host application: register your own capabilities, seed
your own buttons, serve the UI.

## What's inside

- **`service.py`** — `DeckCoreService`:
  - eval engine (resolve-by-id) + async eval loop, publishes resolved button visuals on an
    event bus (topic `streamdeck:buttons`);
  - **capability registry** — `register_action(type, fn)` / `register_monitor(type, fn)`;
  - **deck-v2 data model** — a shared button *pool* (function only) + independent deck
    *templates* (each with its own layout / categories / ordered items); one button may live
    on many decks;
  - **generic capabilities** — actions `launch` · `http` · `flag_toggle/set` · `displayfusion`
    · `media` · `hotkey`; monitors `flag` · `file_field` · `poll` · `sse_field` ·
    `displayfusion_profile` · `level_http`;
  - **`level_http` fader** — a `render: "fader"` button whose level is read from `monitor.get_url`
    (`value_path`/`target_path`/`label_path`/`editable_path`, raw `min..max` mapped linearly to
    0..100) and written through `POST /api/streamdeck/level_http/{button_id}` `{value, target}`,
    which the service forwards server-side as `{<set_field>: raw, <target_field>: target}` to
    `monitor.set_url`. Tapping runs the button's own `action` with `shown` = the displayed target
    (`bind_shown`); an optional `meter: {type: "wavelink", id}` adds a VU. All URLs come from the
    button data.
- **`web/`** — Preact UI modules: `StreamDeck.jsx` (editor), `TouchDeck.jsx` (touch panel),
  `deckstyle.js`, `deck.css`, plus minimal same-origin `api.js` / `sse.js` helpers.

## Pluggable by design

The core ships only host-agnostic capabilities. A host registers extra ones via
`register_action()` / `register_monitor()` and seeds its own default buttons through the
`default_buttons=` constructor argument — so the same engine powers very different decks
**without any `if host == "..."` branching**.

```python
from deckcore.service import DeckCoreService

svc = DeckCoreService(bus, runtime_dir=..., default_buttons=[...])
svc.register_action("my_thing", lambda action, btn: {"success": True, "message": "ok"})
```

## Folder templates

The normal `open_deck` action supports three presentation modes: `replace` (grid
subpage), `radial`, and `categories` (category sidebar with paged keys). Select the
mode in the existing action editor. All modes reference the same deck template and
shared button pool; no content-specific page or plugin action is required.

For category mode, `item.style.placement` places a key in the `grid`, beside its
`category`, or in the `toolbar`. This is local to the deck item and editable in the
existing inspector. Category mode uses equal-sized cells and the deck's size/gap/font
settings; free coordinates and multi-cell spans remain available in grid mode.
The usual key renderer handles widgets, status and per-item style in both views.

The Elgato plugin continues to consume resolved visuals and press stable button IDs;
it does not mirror web folder navigation. A state's omitted `image` inherits the
button's `default.image`; an explicit empty image suppresses it.

## Media libraries: one building block, keys live in memory

A media library (`register_library`) is one building block with settings; its folder is the
truth. The keys it derives (one per title, a die per style, stop, search slots) and the keys of
a generated page (`register_generated_page`, e.g. a live candidate list) live **in memory only**:
after loading, `prepare_generated()` derives them before the first state is served, and
`streamdeck_buttons.json` keeps only the deck shell (sections) plus hand-made keys. Registry
entries carry `generated: <owner>`; the editor leaves them out of the palette and shows a
library card instead (`GET/POST /api/streamdeck/library/{key}/config`). A library without a
deck creates no keys. Button IDs stay stable, so the Elgato plugin is unaffected.

Library-wide keys (stop, "load all titles", the optional "all" die) need no category: they sit at
the deck root (`category: ""`) in the top bar; categories are the library's styles plus its
collection sections. A section that only held those keys disappears once empty, also after the library was
renamed. In a shared section, a library whose keys return takes its registration-order place. In the editor a generated key is not edited one by one — its inspector
shows the library card, because per-key settings would not survive a restart (the free layout locks generated
tiles and does not save their positions; bulk auto-icons skip them). A library names
the picks its category die supports via `register_library(..., picks=...)` (default:
`deckcore.jukebox.PICKS`), and the card offers exactly those. `start()` returns once the first
evaluation has filled the visual cache; folder watchers start after that.

## Plugin buttons: special pages are instances

A media library registered with `plugin=<kind>` (`register_library`) or a page without a library
(`register_page_plugin`, e.g. a live candidate list) is an **instance** of that plugin kind. A key with
action `plugin_page` (`{"plugin", "instance", "mode", "close_on_action"}`) opens its page; the target is
derived from the instance, never stored. The page lives in memory only: its values (label, icon, layout,
theme, section order, default view) are part of the instance config under `page`, so the instance is
the single truth and `streamdeck_buttons.json` holds no plugin page.

- **Settings at the key:** `plugin_settings(key)` / `set_plugin_settings(key, values)` render and save
  the instance schema (source, content, page design, connections, events) in one save.
- **Connections:** a host declares per instance which wiring exists (`register_connections`, switches with
  `default` and optional `requires`, plus always-on entries); `connection_values(key)` gives the effective
  switches. Optional key-level events (start/end/stop) run actions per title.
- **More instances:** `register_plugin_kind` lets the editor create further instances (own runtime folder,
  own keys); they are kept in `plugin_instances.json` and come back only while a key still opens them.
- **Backup:** export and auto snapshots carry a `plugins` part (instances, page/connection/event values,
  and keys marked `incomplete` when a config was unreadable). Importing an old backup without that part
  converts it like the data step below.
- **Legacy data:** `adopt_plugin_page(key)` turns a stored folder page into the instance page and folder
  openers into plugin keys with the same behaviour; `convert_legacy_plugins()` does this for every
  instance and writes the registration defaults of switches without an own value (idempotent). A tool
  without a running service builds the same state with `register_builtin_plugins()`.

Button IDs stay stable, so the Elgato plugin is unaffected.

## Status

v0.1.0 — early but functional.

## License

MIT — see [LICENSE](LICENSE).
