import aiohttp


class G:
    def __init__(self) -> None:
        self._http: aiohttp.ClientSession | None = None

    @property
    def http(self) -> aiohttp.ClientSession:
        if self._http is None:
            raise RuntimeError("HTTP session not initialized")
        return self._http

    @http.setter
    def http(self, session: aiohttp.ClientSession | None) -> None:
        self._http = session

    async def close_http(self) -> None:
        if self._http is not None:
            await self._http.close()
            self._http = None


g = G()
