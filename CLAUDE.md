## Rules

- Write no comments: well-named functions, constants and types say what the code does, and the why goes in the commit message. Only tool directives (`# noqa: <rule>`), shebangs and existing SPDX headers stay.
- Read environment variables through `Settings` in `settings/__init__.py`.
- Keep branching flat: a lookup table for value-to-value mappings, an early return over nesting, one helper for a block that repeats.
- Branch from a fresh `origin/dev` (`git fetch origin` first). History is linear: rebuild a branch on its new base and `git push --force-with-lease`, never a merge commit.

@.agent/rules/sonoplay.md

## Where things live

Code is under `src/sonoplay/` only (a package elsewhere is not linted, type-checked or shipped); `.claude/worktrees/` holds other sessions' checkouts, so search `src/` and `tests/`, never the repository root.

- **Plexamp command → speaker**: `web/routes/player.py` (Plex player HTTP API) → `plex/adapters.py` `PlexDlnaAdapter` (queue, transport, state reconciliation) → `dlna/dlna_device.py` `DlnaDevice.action` → `DlnaDeviceService.control` (SOAP, retries, error counting).
- **Speaker state → Plexamp**: UPnP NOTIFY on `web/routes/dlna.py` and polling in `plex/dlna_state.py` `DlnaState.check` → `PlexDlnaAdapter.update_state` → timelines pushed by `plex/subscribe.py` `SubscribeManager`.
- **Multi-room groups**: `dlna/virtual/` (`devices.py` fans one command out to member speakers; `store.py` persists groups).
- **Renderer-specific workarounds**: behaviour flags per manufacturer/model in `dlna/quirks.py`; malformed SOAP fixes in `sanitize_soap_response` (`dlna/dlna_device.py`). Add a new workaround there, named after the device and symptom.
- **Settings and persisted JSON**: `settings/__init__.py` (env via `Settings`) and `settings/datastore.py` (pydantic-validated storage).

## Gate

The gate is the steps of `.github/workflows/ci.yml`; run them with `uv run --frozen` before calling work done.
