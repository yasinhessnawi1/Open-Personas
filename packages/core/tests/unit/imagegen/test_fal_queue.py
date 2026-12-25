"""R9-337: fal image calls go through our own queue client, one submit per attempt.

``fal_client.subscribe_async`` retried every queue call up to ten times inside the
library (408, 409, 429, ingress 502/503/504 and transport errors), for the submit
as well as the polls, and had no switch to turn that off. A second submit is a
second paid generation that the image chain and the meter never saw (D-20-10: the
chain owns retries, one attempt per chain step).

:class:`FalImageBackend` now drives fal's queue API itself:

* the submit (``POST https://queue.fal.run/<model>``) is sent once per attempt,
  and any failure of it is one failed attempt for the chain;
* the status poll and the result fetch are idempotent, so a transient failure of
  either is polled again, but only inside the attempt's one total deadline;
* when the attempt gives up (deadline, cancellation, an unreadable status) it asks
  fal to cancel the request, and a failing cancel never hides the original error.

Every test answers from an in-process ``httpx.MockTransport``; the clock and the
sleep are fakes, so no test waits and nothing leaves the process. The API key is a
plain sentinel that does not look like a credential.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable

import httpx
import pytest
from loguru import logger as _loguru_logger
from persona.imagegen import (
    ContentRejectedError,
    ImageBackendConfig,
    ImageGenUnavailableError,
    ImageProviderError,
)
from persona.imagegen.fal_image import FalImageBackend
from pydantic import SecretStr

_KEY = "fal-sentinel-for-tests"
_MODEL = "fal-ai/flux-pro/v1.1"
_REQUEST_ID = "req-0001"
_QUEUE = "https://queue.fal.run"
_SUBMIT_URL = f"{_QUEUE}/{_MODEL}"
# fal's request URLs drop the model's sub path (``v1.1``), as the fal client builds them.
_REQUEST_URL = f"{_QUEUE}/fal-ai/flux-pro/requests/{_REQUEST_ID}"
_STATUS_URL = f"{_REQUEST_URL}/status"
_CANCEL_URL = f"{_REQUEST_URL}/cancel"
_CDN_URL = "https://fal.media/files/x/abc123.png"
_PNG = b"\x89PNG\r\n\x1a\nfake-image-bytes-for-tests"

Reply = Callable[[httpx.Request], httpx.Response]


def _json(status: int, body: object, headers: dict[str, str] | None = None) -> Reply:
    def reply(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=body, headers=headers, request=request)

    return reply


def _text(status: int, body: str, headers: dict[str, str] | None = None) -> Reply:
    def reply(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text=body, headers=headers, request=request)

    return reply


def _transport_error(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection reset by peer", request=request)


_ACCEPTED = _json(
    200,
    {
        "request_id": _REQUEST_ID,
        "response_url": _REQUEST_URL,
        "status_url": _STATUS_URL,
        "cancel_url": _CANCEL_URL,
    },
)
_IN_QUEUE = _json(202, {"status": "IN_QUEUE", "queue_position": 0})
_IN_PROGRESS = _json(202, {"status": "IN_PROGRESS", "logs": None})
_COMPLETED = _json(200, {"status": "COMPLETED", "logs": None, "metrics": {}})
_RESULT = _json(
    200,
    {
        "images": [{"url": _CDN_URL, "width": 1024, "height": 1024, "content_type": "image/png"}],
        "prompt": "a red bicycle",
        "has_nsfw_concepts": [False],
    },
)
_CANCELLED = _json(202, {"status": "CANCELLATION_REQUESTED"})
# An nginx ingress error: what the fal client retried on, the submit included.
_INGRESS_503 = _text(503, "<html><center>nginx</center></html>")


class _FakeFal:
    """fal's queue API and CDN in process. Each script's last reply repeats."""

    def __init__(
        self,
        *,
        submit: list[Reply] | None = None,
        status: list[Reply] | None = None,
        result: list[Reply] | None = None,
        cancel: list[Reply] | None = None,
    ) -> None:
        self._scripts: dict[str, list[Reply]] = {
            "submit": submit or [_ACCEPTED],
            "status": status or [_COMPLETED],
            "result": result or [_RESULT],
            "cancel": cancel or [_CANCELLED],
        }
        self._served: dict[str, int] = dict.fromkeys(self._scripts, 0)
        self.requests: list[httpx.Request] = []

    def calls(self, kind: str) -> int:
        return sum(1 for request in self.requests if self._kind(request) == kind)

    @staticmethod
    def _kind(request: httpx.Request) -> str:
        url = str(request.url)
        if request.method == "POST" and url == _SUBMIT_URL:
            return "submit"
        if request.method == "PUT" and url == _CANCEL_URL:
            return "cancel"
        if request.method == "GET" and url.startswith(f"{_STATUS_URL}?"):
            return "status"
        if request.method == "GET" and url == _REQUEST_URL:
            return "result"
        if request.method == "GET" and url == _CDN_URL:
            return "cdn"
        return "unexpected"

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        kind = self._kind(request)
        if kind == "cdn":
            return httpx.Response(200, content=_PNG, request=request)
        if kind == "unexpected":
            return httpx.Response(404, json={"detail": "not found"}, request=request)
        script = self._scripts[kind]
        reply = script[min(self._served[kind], len(script) - 1)]
        self._served[kind] += 1
        return reply(request)


class _FakeTime:
    """A clock that only moves when the backend sleeps."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _backend(
    fal: _FakeFal,
    time: _FakeTime,
    *,
    timeout_s: float = 120.0,
    base_url: str | None = None,
) -> FalImageBackend:
    config = ImageBackendConfig(
        provider="fal",
        model=_MODEL,
        api_key=SecretStr(_KEY),
        request_timeout_s=timeout_s,
        base_url=base_url,
    )
    return FalImageBackend(
        config,
        transport=httpx.MockTransport(fal.handler),
        clock=time.clock,
        sleep=time.sleep,
    )


class TestTheQueueRoundTrip:
    @pytest.mark.asyncio
    async def test_submit_poll_and_fetch_return_the_image(self) -> None:
        fal = _FakeFal(status=[_IN_QUEUE, _IN_PROGRESS, _COMPLETED])
        time = _FakeTime()

        result = await _backend(fal, time).generate("a red bicycle")

        assert result.provider == "fal"
        assert result.model == _MODEL
        assert result.images[0].image_bytes == _PNG
        assert result.images[0].revised_prompt == "a red bicycle"
        assert [fal._kind(r) for r in fal.requests] == [
            "submit",
            "status",
            "status",
            "status",
            "result",
            "cdn",
        ]

    @pytest.mark.asyncio
    async def test_the_submit_carries_the_request_mapping_and_the_key(self) -> None:
        fal = _FakeFal()

        await _backend(fal, _FakeTime(), timeout_s=90.0).generate("a red bicycle", options=None)

        submit = fal.requests[0]
        assert submit.headers["authorization"] == f"Key {_KEY}"
        assert submit.headers["content-type"] == "application/json"
        # The server side start timeout the fal client set from client_timeout.
        assert submit.headers["x-fal-request-timeout"] == "90.0"
        assert json.loads(submit.content) == {
            "prompt": "a red bicycle",
            "image_size": {"width": 1024, "height": 1024},
            "num_images": 1,
            "safety_tolerance": "2",
        }

    @pytest.mark.asyncio
    async def test_polls_ask_for_no_logs_and_carry_the_key(self) -> None:
        fal = _FakeFal()

        await _backend(fal, _FakeTime()).generate("a red bicycle")

        (status,) = [r for r in fal.requests if fal._kind(r) == "status"]
        assert status.url.params["logs"] == "false"
        assert status.headers["authorization"] == f"Key {_KEY}"

    @pytest.mark.asyncio
    async def test_the_key_is_not_sent_to_the_cdn(self) -> None:
        fal = _FakeFal()

        await _backend(fal, _FakeTime()).generate("a red bicycle")

        (cdn,) = [r for r in fal.requests if fal._kind(r) == "cdn"]
        assert "authorization" not in cdn.headers

    @pytest.mark.asyncio
    async def test_a_base_url_override_moves_the_queue(self) -> None:
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(f"{request.method} {request.url}")
            return httpx.Response(500, request=request)

        backend = FalImageBackend(
            ImageBackendConfig(
                provider="fal",
                model=_MODEL,
                api_key=SecretStr(_KEY),
                base_url="https://queue.example.invalid/",
            ),
            transport=httpx.MockTransport(handler),
            clock=_FakeTime().clock,
            sleep=_FakeTime().sleep,
        )

        with pytest.raises(ImageProviderError):
            await backend.generate("a red bicycle")

        assert seen == [f"POST https://queue.example.invalid/{_MODEL}"]

    @pytest.mark.asyncio
    async def test_polls_wait_a_bounded_interval_between_them(self) -> None:
        fal = _FakeFal(status=[_IN_QUEUE] * 5 + [_COMPLETED])
        time = _FakeTime()

        await _backend(fal, time).generate("a red bicycle")

        assert len(time.sleeps) == 5
        assert all(0.0 < s <= 1.0 for s in time.sleeps)


class TestOneSubmitPerAttempt:
    """Every submit failure is one failed attempt: the chain decides on any retry."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("reply", "reason"),
        [
            (_json(408, {"detail": "request timeout"}), "timeout"),
            (_json(409, {"detail": "conflict"}), "transient"),
            (_json(429, {"detail": "slow down"}, {"retry-after": "1"}), "rate_limit"),
            (_text(502, "<html>nginx</html>"), "transient"),
            (_INGRESS_503, "transient"),
            (_text(504, "<html>nginx</html>"), "timeout"),
            (_text(524, "<html>gateway</html>"), "timeout"),
            (_transport_error, "transient"),
        ],
        ids=["408", "409", "429", "502", "503", "504", "524", "transport"],
    )
    async def test_a_failed_submit_is_sent_once_and_fails_the_attempt(
        self, reply: Reply, reason: str
    ) -> None:
        fal = _FakeFal(submit=[reply, _ACCEPTED])
        time = _FakeTime()

        with pytest.raises(ImageProviderError) as exc_info:
            await _backend(fal, time).generate("a red bicycle")

        assert exc_info.value.context["reason"] == reason
        assert fal.calls("submit") == 1
        assert len(fal.requests) == 1  # no poll, no cancel: nothing was queued
        assert time.sleeps == []

    @pytest.mark.asyncio
    async def test_a_submit_timeout_is_a_timeout_attempt(self) -> None:
        def timed_out(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("read timed out", request=request)

        fal = _FakeFal(submit=[timed_out, _ACCEPTED])

        with pytest.raises(ImageProviderError) as exc_info:
            await _backend(fal, _FakeTime()).generate("a red bicycle")

        assert exc_info.value.context["reason"] == "timeout"
        assert fal.calls("submit") == 1

    @pytest.mark.asyncio
    async def test_a_rejected_key_on_submit_is_unavailable_and_not_resent(self) -> None:
        fal = _FakeFal(submit=[_json(401, {"detail": "bad key"})])

        with pytest.raises(ImageGenUnavailableError):
            await _backend(fal, _FakeTime()).generate("a red bicycle")

        assert fal.calls("submit") == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "body",
        [
            {"status_url": _STATUS_URL},
            {"request_id": ""},
            {"request_id": "../../other"},
            ["not", "a", "dict"],
        ],
        ids=["missing", "empty", "path", "not-a-dict"],
    )
    async def test_a_submit_reply_without_a_usable_request_id_fails_once(
        self, body: object
    ) -> None:
        fal = _FakeFal(submit=[_json(200, body)])

        with pytest.raises(ImageProviderError) as exc_info:
            await _backend(fal, _FakeTime()).generate("a red bicycle")

        assert exc_info.value.context["reason"] == "transient"
        assert [fal._kind(r) for r in fal.requests] == ["submit"]


class TestPollBlips:
    """A poll is not a generation: a blip is polled again inside the deadline."""

    @pytest.mark.asyncio
    async def test_status_blips_are_survived_inside_the_deadline(self) -> None:
        fal = _FakeFal(
            status=[
                _INGRESS_503,
                _transport_error,
                _json(429, {"detail": "slow down"}),
                _json(408, {"detail": "timeout"}),
                _IN_PROGRESS,
                _COMPLETED,
            ]
        )
        time = _FakeTime()

        result = await _backend(fal, time).generate("a red bicycle")

        assert result.images[0].image_bytes == _PNG
        assert fal.calls("submit") == 1
        assert fal.calls("status") == 6
        assert fal.calls("cancel") == 0

    @pytest.mark.asyncio
    async def test_a_result_fetch_blip_is_survived(self) -> None:
        fal = _FakeFal(result=[_transport_error, _INGRESS_503, _RESULT])

        result = await _backend(fal, _FakeTime()).generate("a red bicycle")

        assert result.images[0].image_bytes == _PNG
        assert fal.calls("submit") == 1
        assert fal.calls("result") == 3

    @pytest.mark.asyncio
    async def test_a_status_error_from_fal_itself_is_not_a_blip(self) -> None:
        # A 503 that carries fal's request id is fal's answer, not the ingress.
        fal = _FakeFal(status=[_json(503, {"detail": "down"}, {"x-fal-request-id": "r"})])

        with pytest.raises(ImageProviderError) as exc_info:
            await _backend(fal, _FakeTime()).generate("a red bicycle")

        assert exc_info.value.context["reason"] == "transient"
        assert fal.calls("status") == 1
        assert fal.calls("cancel") == 1

    @pytest.mark.asyncio
    async def test_a_failed_generation_maps_through_the_result_fetch(self) -> None:
        # fal answers COMPLETED, then the result itself is the app's 422.
        fal = _FakeFal(result=[_json(422, {"detail": "content policy"})])

        with pytest.raises(ContentRejectedError):
            await _backend(fal, _FakeTime()).generate("a red bicycle")

        assert fal.calls("submit") == 1
        assert fal.calls("result") == 1
        assert fal.calls("cancel") == 0


class TestGivingUp:
    @pytest.mark.asyncio
    async def test_the_deadline_ends_the_attempt_and_cancels_the_request(self) -> None:
        fal = _FakeFal(status=[_IN_PROGRESS])
        time = _FakeTime()
        started = time.now

        with pytest.raises(ImageProviderError) as exc_info:
            await _backend(fal, time, timeout_s=10.0).generate("a red bicycle")

        assert exc_info.value.context["reason"] == "timeout"
        assert time.now - started <= 10.0
        assert fal.calls("submit") == 1
        assert fal.calls("cancel") == 1
        assert fal._kind(fal.requests[-1]) == "cancel"
        assert fal.requests[-1].headers["authorization"] == f"Key {_KEY}"

    @pytest.mark.asyncio
    async def test_blips_until_the_deadline_end_the_attempt_and_cancel(self) -> None:
        fal = _FakeFal(status=[_INGRESS_503])
        time = _FakeTime()

        with pytest.raises(ImageProviderError) as exc_info:
            await _backend(fal, time, timeout_s=5.0).generate("a red bicycle")

        assert exc_info.value.context["reason"] == "timeout"
        assert fal.calls("submit") == 1
        assert fal.calls("cancel") == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "cancel_reply",
        [_json(500, {"detail": "cancel failed"}), _transport_error],
        ids=["500", "transport"],
    )
    async def test_a_failing_cancel_never_hides_the_deadline(self, cancel_reply: Reply) -> None:
        fal = _FakeFal(status=[_IN_PROGRESS], cancel=[cancel_reply])

        with pytest.raises(ImageProviderError) as exc_info:
            await _backend(fal, _FakeTime(), timeout_s=5.0).generate("a red bicycle")

        assert exc_info.value.context["reason"] == "timeout"
        assert fal.calls("cancel") == 1

    @pytest.mark.asyncio
    async def test_a_cancelled_attempt_cancels_the_request(self) -> None:
        fal = _FakeFal(status=[_IN_PROGRESS])
        time = _FakeTime()

        async def cancelled_sleep(_seconds: float) -> None:
            raise asyncio.CancelledError

        backend = _backend(fal, time)
        backend._sleep = cancelled_sleep  # noqa: SLF001

        with pytest.raises(asyncio.CancelledError):
            await backend.generate("a red bicycle")

        assert fal.calls("submit") == 1
        assert fal.calls("cancel") == 1

    @pytest.mark.asyncio
    async def test_an_unreadable_status_cancels_and_fails_the_attempt(self) -> None:
        fal = _FakeFal(status=[_json(200, {"status": "SOMETHING_NEW"})])

        with pytest.raises(ImageProviderError) as exc_info:
            await _backend(fal, _FakeTime()).generate("a red bicycle")

        assert exc_info.value.context["reason"] == "transient"
        assert fal.calls("status") == 1
        assert fal.calls("cancel") == 1

    @pytest.mark.asyncio
    async def test_a_non_dict_result_is_transient(self) -> None:
        fal = _FakeFal(result=[_json(200, ["not-a-dict"])])

        with pytest.raises(ImageProviderError) as exc_info:
            await _backend(fal, _FakeTime()).generate("a red bicycle")

        assert exc_info.value.context["reason"] == "transient"


class TestTheKeyStaysSecret:
    @staticmethod
    def _texts(exc: BaseException) -> list[str]:
        texts: list[str] = []
        current: BaseException | None = exc
        while current is not None:
            texts.extend([str(current), repr(current)])
            context = getattr(current, "context", None)
            if isinstance(context, dict):
                texts.extend(str(v) for v in context.values())
            current = current.__cause__ or current.__context__
        return texts

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "fal_factory",
        [
            lambda: _FakeFal(submit=[_json(401, {"detail": "bad key"})]),
            lambda: _FakeFal(submit=[_transport_error]),
            lambda: _FakeFal(status=[_INGRESS_503], cancel=[_transport_error]),
            lambda: _FakeFal(result=[_json(500, {"detail": "boom"}, {"x-fal-request-id": "r"})]),
        ],
        ids=["auth", "submit-transport", "deadline-cancel-fails", "result-500"],
    )
    async def test_the_key_is_in_no_log_and_no_exception(
        self, fal_factory: Callable[[], _FakeFal]
    ) -> None:
        captured: list[str] = []
        sink_id = _loguru_logger.add(
            lambda message: captured.append(f"{message}{message.record['extra']}"),
            level="DEBUG",
        )
        try:
            with pytest.raises(Exception) as exc_info:  # noqa: PT011 (any failure)
                await _backend(fal_factory(), _FakeTime(), timeout_s=5.0).generate("a cat")
        finally:
            _loguru_logger.remove(sink_id)

        assert captured, "the failure path logs nothing; the check would be vacuous"
        assert not [line for line in captured if _KEY in line]
        assert not [text for text in self._texts(exc_info.value) if _KEY in text]

    def test_the_key_is_not_in_the_backend_repr(self) -> None:
        backend = _backend(_FakeFal(), _FakeTime())
        assert _KEY not in repr(backend)
        assert _KEY not in repr(vars(backend))
