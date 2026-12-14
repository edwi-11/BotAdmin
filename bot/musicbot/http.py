"""Cliente HTTP compartido (httpx se importa de forma perezosa)."""
from __future__ import annotations


class Http:
    def __init__(self, user_agent: str, timeout: float = 12.0):
        self._ua = user_agent
        self._timeout = timeout
        self._client = None

    @property
    def client(self):
        if self._client is None:
            import httpx  # import perezoso: permite probar los módulos puros sin httpx

            self._client = httpx.AsyncClient(
                timeout=self._timeout,
                headers={"User-Agent": self._ua},
                follow_redirects=True,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
