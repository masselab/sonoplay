# SPDX-License-Identifier: GPL-3.0-or-later
#
# Original work Copyright (C) 2021 songchenwen
# Modified work Copyright (C) 2025 plexdlnaplayer-enhanced contributors
#
# This file is part of plexdlnaplayer-enhanced, a fork of plexdlnaplayer.
# Original project: https://github.com/songchenwen/plexdlnaplayer
#
# Modifications from original:
#   - Added virtual device management REST API endpoints
#   - Added health check endpoint for container monitoring
#   - Complete web UI overhaul with modern templates
#   - Added device statistics and onboarding state endpoints
#   - Enhanced static file serving and template architecture
#   - Added API endpoints for device details and artwork
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
import logging

from aiohttp import ClientConnectionError
from fastapi import FastAPI, Request
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
import uvicorn

from sonoplay.settings import settings
from sonoplay.web.lifecycle import on_shutdown, on_startup
from sonoplay.web.routes import api, dlna, player, ui
from sonoplay.web.templating import WEB_ROOT

logger = logging.getLogger(__name__)


@asynccontextmanager
async def _lifespan(_: FastAPI) -> AsyncGenerator[None]:
    await on_startup()
    try:
        yield
    finally:
        await on_shutdown()


plex_server = FastAPI(lifespan=_lifespan)
plex_server.mount("/static", StaticFiles(directory=WEB_ROOT / "static"), name="static")
for router in (api.router, dlna.router, player.router, ui.router):
    plex_server.include_router(router)


@plex_server.exception_handler(ClientConnectionError)
async def handle_device_unreachable(request: Request, exc: ClientConnectionError) -> Response:
    logger.warning("device unreachable during request %s: %s", request.url.path, exc)
    return Response(
        content='<Response code="503" status="Device unreachable"/>',
        status_code=503,
        media_type="text/xml",
    )


def start_plex_server(port: int | None = None) -> None:
    if port is None:
        port = settings.http_port

    uvicorn.run("sonoplay.web.app:plex_server", host="0.0.0.0", port=port)
