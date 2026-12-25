"""fal.ai queue API through our own httpx client (R9-337, D-20-10).

``fal_client.subscribe_async`` retried every queue call up to ten times inside the
library (408, 409, 429, nginx ingress 502/503/504 and transport errors), for the
submit as well as the polls, with no switch to turn it off. A second submit is a
second paid generation that the image chain and the meter never saw. This module
calls the same queue endpoints the fal client 1.x calls, with the same headers
and payload, but owns the retry rules:

* **Submit** (``POST {queue}/{model}``) is sent exactly once. Any failure of it
  propagates (an ``httpx`` error or a domain error) and is one failed attempt for
  the chain, which alone decides on another.
* **Status poll** (``GET {queue}/{app}/requests/{id}/status?logs=false``) and
  **result fetch** (``GET {queue}/{app}/requests/{id}``) are idempotent and are
  not generation attempts. A transient failure of either is tried again after
  :data:`POLL_INTERVAL_S`, but only inside the attempt's one total deadline
  (the configured ``request_timeout_s``, the ``client_timeout`` fal used before).
* **Cancel** (``PUT {queue}/{app}/requests/{id}/cancel``) is sent, best effort,
  when the attempt gives up after the submit was queued and before fal said it
  was done: the deadline, a cancellation of the caller, an unreadable status. A
  failing cancel is logged and never hides the original error.

The request URLs are built from the request id (as the fal client's
``AsyncClient.status(application, request_id)`` builds them), not taken from the
submit reply, so the key is only ever sent to the configured queue origin.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

import httpx

from persona.imagegen.errors import ImageProviderError
from persona.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from pydantic import SecretStr

__all__ = [
    "CANCEL_TIMEOUT_S",
    "POLL_INTERVAL_S",
    "FalQueueClient",
]

_LOG = get_logger("imagegen.fal_queue")

#: Wait between two status polls, and before a blipped poll or result fetch is
#: tried again. Never longer than what is left of the attempt's deadline.
POLL_INTERVAL_S: Final[float] = 0.5
#: Bound on the best-effort cancel call. It runs after the deadline, so it has
#: its own small budget.
CANCEL_TIMEOUT_S: Final[float] = 5.0

# fal's server side start timeout header; the fal client sent it from
# ``client_timeout`` and refuses values of 1 second or less.
_REQUEST_TIMEOUT_HEADER: Final[str] = "X-Fal-Request-Timeout"
_MIN_REQUEST_TIMEOUT_HEADER_S: Final[float] = 1.0
# A 504 carrying this header is fal enforcing the start timeout we asked for.
_REQUEST_TIMEOUT_TYPE_HEADER: Final[str] = "x-fal-request-timeout-type"
_FAL_REQUEST_ID_HEADER: Final[str] = "x-fal-request-id"
# The statuses the fal client retried a queue call on (its RETRY_CODES), and
# the ingress statuses it retried when the reply did not come from fal itself.
_BLIP_STATUSES: Final[frozenset[int]] = frozenset({408, 409, 429})
_INGRESS_STATUSES: Final[frozenset[int]] = frozenset({502, 503, 504})
# fal app namespaces whose ids carry one more segment (the fal client's
# APP_NAMESPACES).
_APP_NAMESPACES: Final[frozenset[str]] = frozenset({"workflows", "comfy"})
_REQUEST_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_PENDING_STATUSES: Final[frozenset[str]] = frozenset({"IN_QUEUE", "IN_PROGRESS"})
_COMPLETED: Final[str] = "COMPLETED"
_USER_AGENT: Final[str] = "persona-imagegen (python)"


def _is_blip(exc: httpx.HTTPError) -> bool:
    """Whether a failed poll or result fetch may be tried again (same rules as fal_client).

    Transport errors and timeouts, 408, 409 and 429, and a 502/503/504 that did not
    come from fal itself (no ``x-fal-request-id``) and is not the start timeout we
    asked for.
    """
    if isinstance(exc, httpx.TransportError):
        return True
    if not isinstance(exc, httpx.HTTPStatusError):
        return False
    response = exc.response
    if response.status_code in _BLIP_STATUSES:
        return True
    return (
        response.status_code in _INGRESS_STATUSES
        and _FAL_REQUEST_ID_HEADER not in response.headers
        and _REQUEST_TIMEOUT_TYPE_HEADER not in response.headers
    )


@dataclass(frozen=True)
class _RequestUrls:
    status: str
    result: str
    cancel: str


@dataclass(frozen=True)
class FalQueueClient:
    """One fal queue round trip per :meth:`run`: one submit, polls, one result.

    Attributes:
        base_url: The queue origin (``https://queue.fal.run/`` unless overridden).
        model: The fal endpoint id, e.g. ``fal-ai/flux-pro/v1.1``.
        api_key: The fal key, sent as ``Authorization: Key ...`` to ``base_url``
            only. Never logged, never in a message.
        provider: Provider label for error context.
        transport: Optional ``httpx`` transport (tests pass a mock one).
        clock: Monotonic clock in seconds.
        sleep: Async sleep.
    """

    base_url: str
    model: str
    api_key: SecretStr = field(repr=False)
    provider: str = "fal"
    transport: httpx.AsyncBaseTransport | None = field(default=None, repr=False)
    clock: Callable[[], float] = field(default=time.monotonic, repr=False)
    sleep: Callable[[float], Awaitable[None]] = field(default=asyncio.sleep, repr=False)

    async def run(self, arguments: dict[str, Any], *, timeout_s: float) -> object:
        """Submit ``arguments`` once, wait for fal, return the result JSON.

        Raises:
            httpx.HTTPError: The submit failed, or a poll or the result fetch
                failed in a way that is not a blip. The caller maps it.
            ImageProviderError: ``reason="timeout"`` when the deadline passed,
                ``reason="transient"`` for a reply this client cannot read, and
                ``reason="unsupported_model"`` for a model id with no app part.
        """
        app = self._app_path()
        deadline = self.clock() + timeout_s
        async with self._client() as client:
            request_id = await self._submit(client, arguments, timeout_s, deadline)
            urls = self._urls(app, request_id)
            try:
                await self._wait_until_completed(client, urls, deadline)
            except BaseException:
                # The work may still be running at fal: ask for it to stop, then
                # raise what ended the attempt (a cancel failure never hides it).
                await self._cancel_quietly(client, urls, request_id)
                raise
            return await self._fetch_result(client, urls, deadline)

    # ------------------------------------------------------------------
    # Steps
    # ------------------------------------------------------------------

    async def _submit(
        self,
        client: httpx.AsyncClient,
        arguments: dict[str, Any],
        timeout_s: float,
        deadline: float,
    ) -> str:
        headers: dict[str, str] = {}
        if timeout_s > _MIN_REQUEST_TIMEOUT_HEADER_S:
            headers[_REQUEST_TIMEOUT_HEADER] = str(float(timeout_s))
        response = await self._send(
            client, "POST", self._base() + self.model, deadline, json=arguments, headers=headers
        )
        body = self._json(response)
        request_id = body.get("request_id") if isinstance(body, dict) else None
        if not isinstance(request_id, str) or not _REQUEST_ID_RE.fullmatch(request_id):
            raise self._error("fal queue reply has no usable request id", "transient")
        _LOG.debug("fal request queued", model=self.model, request_id=request_id)
        return request_id

    async def _wait_until_completed(
        self, client: httpx.AsyncClient, urls: _RequestUrls, deadline: float
    ) -> None:
        while True:
            response = await self._get_idempotent(
                client, urls.status, deadline, params={"logs": False}
            )
            body = self._json(response)
            status = body.get("status") if isinstance(body, dict) else None
            if status == _COMPLETED:
                return
            if status not in _PENDING_STATUSES:
                raise self._error("fal queue status is unreadable", "transient")
            await self._pause(deadline)

    async def _fetch_result(
        self, client: httpx.AsyncClient, urls: _RequestUrls, deadline: float
    ) -> object:
        response = await self._get_idempotent(client, urls.result, deadline)
        return self._json(response)

    async def _cancel_quietly(
        self, client: httpx.AsyncClient, urls: _RequestUrls, request_id: str
    ) -> None:
        try:
            async with asyncio.timeout(CANCEL_TIMEOUT_S):
                response = await client.request("PUT", urls.cancel, timeout=CANCEL_TIMEOUT_S)
            response.raise_for_status()
        except Exception as exc:  # noqa: BLE001 (best effort: never hide the original error)
            _LOG.warning(
                "fal cancel failed; the request may run on",
                model=self.model,
                request_id=request_id,
                error_class=type(exc).__name__,
            )
            return
        _LOG.info("fal request cancelled", model=self.model, request_id=request_id)

    # ------------------------------------------------------------------
    # HTTP helpers
    # ------------------------------------------------------------------

    async def _get_idempotent(
        self,
        client: httpx.AsyncClient,
        url: str,
        deadline: float,
        *,
        params: dict[str, bool] | None = None,
    ) -> httpx.Response:
        """GET ``url``, trying again after a blip until the deadline."""
        while True:
            try:
                return await self._send(client, "GET", url, deadline, params=params)
            except httpx.HTTPError as exc:
                if not _is_blip(exc):
                    raise
                status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else 0
                _LOG.debug(
                    "fal poll blip; polling again",
                    model=self.model,
                    error_class=type(exc).__name__,
                    status=status,
                )
            await self._pause(deadline)

    async def _send(
        self,
        client: httpx.AsyncClient,
        method: str,
        url: str,
        deadline: float,
        *,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        params: dict[str, bool] | None = None,
    ) -> httpx.Response:
        """One HTTP call, bounded by what is left of the deadline; raises on 4xx/5xx."""
        remaining = self._remaining(deadline)
        try:
            async with asyncio.timeout(remaining):
                response = await client.request(
                    method,
                    url,
                    json=json,
                    headers=headers,
                    params=params,
                    timeout=remaining,
                )
        except TimeoutError as exc:
            raise self._deadline_error() from exc
        response.raise_for_status()
        return response

    async def _pause(self, deadline: float) -> None:
        remaining = self._remaining(deadline)
        await self.sleep(min(POLL_INTERVAL_S, remaining))

    def _remaining(self, deadline: float) -> float:
        remaining = deadline - self.clock()
        if remaining <= 0.0:
            raise self._deadline_error()
        return remaining

    # ------------------------------------------------------------------
    # Small pieces
    # ------------------------------------------------------------------

    def _client(self) -> httpx.AsyncClient:
        headers = {
            "Authorization": f"Key {self.api_key.get_secret_value()}",
            "User-Agent": _USER_AGENT,
        }
        if self.transport is None:
            return httpx.AsyncClient(headers=headers)
        return httpx.AsyncClient(headers=headers, transport=self.transport)

    def _base(self) -> str:
        return self.base_url if self.base_url.endswith("/") else self.base_url + "/"

    def _app_path(self) -> str:
        """``owner/alias`` (or ``namespace/owner/alias``) of the model, as fal routes requests."""
        parts = [part for part in self.model.split("/") if part]
        width = 3 if parts and parts[0] in _APP_NAMESPACES else 2
        if len(parts) < width:
            raise self._error("fal model id has no owner/app part", "unsupported_model")
        return "/".join(parts[:width])

    def _urls(self, app: str, request_id: str) -> _RequestUrls:
        root = f"{self._base()}{app}/requests/{request_id}"
        return _RequestUrls(status=f"{root}/status", result=root, cancel=f"{root}/cancel")

    def _json(self, response: httpx.Response) -> object:
        try:
            return response.json()
        except ValueError as exc:
            raise self._error("fal queue reply is not JSON", "transient") from exc

    def _deadline_error(self) -> ImageProviderError:
        return self._error("fal request timed out", "timeout")

    def _error(self, message: str, reason: str) -> ImageProviderError:
        return ImageProviderError(
            message,
            context={"provider": self.provider, "model": self.model, "reason": reason},
        )
