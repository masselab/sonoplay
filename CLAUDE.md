## Rules

- Write no comments: well-named functions, constants and types say what the code does, and the why goes in the commit message. Only tool directives (`# noqa: <rule>`), shebangs and existing SPDX headers stay.
- Read environment variables through `Settings` in `settings/__init__.py`.
- Parse at the boundary: input from HTTP, renderers, Plex, disk and env is parsed once into a type from `core/ids.py` or a frozen model next to its reader; core code takes those types and never re-checks them: no `isinstance`, no `""` sentinel (`x or ""`, `x if x else ""`, `.get(key, "")`, `== ""`), no raw XML helper and no raw `str` id on a route. `tests/unit/test_parse_at_boundaries.py` enforces this with allowlists of the boundary functions.
  Outgoing data is a frozen model serialized at the edge (no TypedDict, no dict filtered on None); a default is resolved once in `Settings` or the model, never with `settings.x or ...` or `... if settings.x ... else ...` at a use site, a Settings field left at `None` is read only in the function listed as its resolution point, and `None` means a real absence.
- Write annotations as code, never as a quoted string: `Self` for the enclosing class, `from __future__ import annotations` for a forward reference or an import cycle under `TYPE_CHECKING`. `tests/unit/test_no_quoted_annotations.py` enforces this.
- Keep branching flat: a lookup table for value-to-value mappings, an early return over nesting, one helper for a block that repeats.
- Branch from a fresh `origin/dev` (`git fetch origin` first). History is linear: rebuild a branch on its new base and `git push --force-with-lease`, never a merge commit.

@.agent/rules/sonoplay.md

## Where things live

Code is under `src/sonoplay/` only (a package elsewhere is not linted, type-checked or shipped); `.claude/worktrees/` holds other sessions' checkouts, so search `src/` and `tests/`, never the repository root.

- **Plexamp command → speaker**: `web/routes/player.py` (Plex player HTTP API) → `plex/adapters.py` `PlexDlnaAdapter` (queue, transport, state reconciliation) → `dlna/dlna_device.py` `DlnaDevice.action` → `DlnaDeviceService.control` (SOAP, retries, error counting).
- **Speaker state → Plexamp**: UPnP NOTIFY on `web/routes/dlna.py` and polling in `plex/dlna_state.py` `DlnaState.check` → `PlexDlnaAdapter.update_state` → timelines pushed by `plex/subscribe.py` `SubscribeManager`.
- **Multi-room groups**: `dlna/virtual/` (`devices.py` fans one command out to member speakers; `store.py` persists groups).
- **Renderer-specific workarounds**: behaviour flags per manufacturer/model in `dlna/quirks.py`; malformed SOAP fixes in `sanitize_soap_response` (`dlna/dlna_device.py`). Add a new workaround there, named after the device and symptom.
- **Settings and persisted JSON**: `settings/__init__.py` (env via `Settings`), `settings/datastore.py` (`data.json` models) and `dlna/virtual/store.py` (`virtual_devices.json` models).
- **Parse boundaries**: ids and their parse functions in `core/ids.py`; UPnP device and service documents in `dlna/upnp_documents.py`; SOAP replies and NOTIFY events in `dlna/renderer_replies.py` (raw XML helpers in `dlna/xml.py` are imported only by these and `plex/pin_login.py`); Plex server query in `plex/server.py` and Plex JSON in `plex/models.py`; renderer state changes in `plex/state_change.py`; HTTP ids as typed FastAPI dependencies in `web/validation.py`.

## Gate

The gate is the steps of `.github/workflows/ci.yml`; run them with `uv run --frozen` before calling work done.
