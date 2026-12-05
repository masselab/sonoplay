import aiohttp


class HttpClient:
    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None

    @property
    def session(self) -> aiohttp.ClientSession:
        if self._session is None:
            raise RuntimeError("HTTP session not started. Call start() first.")
        return self._session

    async def start(self, timeout_total: float = 10.0, timeout_connect: float = 5.0) -> None:
        if self._session is not None:
            return

        timeout = aiohttp.ClientTimeout(
            total=timeout_total,
            connect=timeout_connect
        )
        self._session = aiohttp.ClientSession(timeout=timeout)

    async def stop(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None


http_client = HttpClient()
