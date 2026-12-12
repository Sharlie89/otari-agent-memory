"""The HTTP client a provider sends through."""

from typing import Any

import httpx

from any_memory import __version__
from any_memory._errors import ProviderError

USER_AGENT = f"any-memory/{__version__}"
"""Sent with every request, so a provider can tell the library's traffic apart and tie it to a release."""

# What a client sends when its host set no ``User-Agent``; the library replaces it.
_HTTPX_USER_AGENT = f"python-httpx/{httpx.__version__}"


class ProviderHttp:
    """Send a provider's requests through the host's client, or through one of its own.

    A host's client is used as it is: each request carries the provider's
    timeout, and the client is never closed or reconfigured. No request follows
    a redirect, whatever the client is set to: httpx drops ``Authorization`` on
    a redirect to another host but keeps every other header.
    """

    def __init__(self, provider: str, client: httpx.AsyncClient | None, timeout: float) -> None:
        self._provider = provider
        self._client = client
        self._own_client: httpx.AsyncClient | None = None
        self._timeout = timeout

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """Send one request.

        An answer that is neither a success nor an error, a redirect in
        practice, raises a ``ProviderError`` tagged ``http_error``. A 4xx or
        5xx is returned, for the provider to tag from the error body. A
        transport failure becomes a ``ProviderError`` without the exception's
        text, which can carry the URL.
        """
        client = self._client
        if client is None:
            if self._own_client is None:
                self._own_client = httpx.AsyncClient(timeout=self._timeout)
            client = self._own_client
        try:
            headers = httpx.Headers(kwargs.pop("headers", None))
            if client.headers.get("User-Agent") in (None, _HTTPX_USER_AGENT):
                headers["User-Agent"] = USER_AGENT
            response = await client.request(
                method, url, headers=headers, timeout=self._timeout, follow_redirects=False, **kwargs
            )
        except httpx.TimeoutException:
            tag = "timeout"
        except (httpx.HTTPError, httpx.InvalidURL):
            tag = "network"
        except UnicodeEncodeError:
            tag = "invalid_header"
        else:
            if not response.is_success and response.status_code < httpx.codes.BAD_REQUEST:
                raise ProviderError(self._provider, response.status_code, "http_error")
            return response
        raise ProviderError(self._provider, None, tag)

    async def aclose(self) -> None:
        """Close the client this object opened, if it opened one."""
        if self._own_client is not None:
            await self._own_client.aclose()
            self._own_client = None
