import aiohttp

_session: aiohttp.ClientSession | None = None


def open_http_session(timeout: aiohttp.ClientTimeout) -> None:
    global _session
    _session = aiohttp.ClientSession(timeout=timeout)


def http_session() -> aiohttp.ClientSession:
    if _session is None:
        raise RuntimeError("HTTP session not opened; open_http_session() runs at app startup")
    return _session


async def close_http_session() -> None:
    global _session
    if _session is not None:
        await _session.close()
        _session = None
