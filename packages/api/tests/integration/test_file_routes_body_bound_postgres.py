"""Review B, B-M3: an edit or rollback body is read only after the caller is known.

The hosted app on Postgres, over real HTTP. Memory is the request's peak, measured
in-process with tracemalloc, one request at a time:

- no ``Authorization``: 401 before a byte of a 16 MiB body is read;
- a caller over the rate limit: 429 before the body is read;
- a declared length over :data:`MAX_EDIT_BODY_BYTES`: 413 before the body is read;
- a body under the cap holding more than :data:`MAX_EDIT_JSON_VALUES` values: 413
  before it is parsed;
- a body the contract refuses (422) never echoes the body back.
"""

# ruff: noqa: F811 - the hosted app fixture is imported by name.
from __future__ import annotations

import gc
import tracemalloc
import uuid
from typing import Any

import pytest
from persona_api.middleware.rate_limit import InMemoryRateLimitStore, RateLimiter
from persona_api.routes.files import (
    MAX_EDIT_BODY_BYTES,
    MAX_EDIT_JSON_VALUES,
    MAX_LISTED_ERRORS,
)
from test_file_routes_postgres import _A, _auth, _World, world  # noqa: F401

pytestmark = pytest.mark.integration

_MIB = 1024 * 1024
_JSON = {"content-type": "application/json"}


def _send(world: _World, route: str, body: bytes, headers: dict[str, str]) -> tuple[Any, float]:
    url = f"/v1/personas/{world.pid}/files/{uuid.uuid4()}/{route}"
    gc.collect()
    tracemalloc.start()
    try:
        r = world.client.post(url, content=body, headers={**_JSON, **headers})
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return r, peak / _MIB


def _empty_objects(size: int) -> bytes:
    """An edit body of ``size`` bytes or just under: a list of empty objects, the
    costliest shape per byte to parse."""
    head, tail = b'{"kind":"txt","base_version":1,"operations":[', b"]}"
    n = (size - len(head) - len(tail) + 1) // 3
    return head + b",".join([b"{}"] * n) + tail


@pytest.mark.parametrize("route", ["edits", "rollback"])
def test_no_authorization_is_refused_before_a_byte_of_the_body(world: _World, route: str) -> None:
    r, peak = _send(world, route, _empty_objects(16 * _MIB), {})
    print(f"\n[B-M3] no Authorization, 16 MiB {route} body -> {r.status_code}, peak {peak:.1f} MiB")
    assert r.status_code == 401, r.text
    assert peak < 1


def test_a_caller_over_the_rate_limit_is_refused_before_the_body(world: _World) -> None:
    world.client.app.state.rate_limiter = RateLimiter(  # type: ignore[attr-defined]
        InMemoryRateLimitStore(), default_limit=2, per_endpoint={}
    )
    for _ in range(2):
        assert _send(world, "edits", b"{}", _auth(_A))[0].status_code == 422
    r, peak = _send(world, "edits", _empty_objects(MAX_EDIT_BODY_BYTES), _auth(_A))
    print(f"\n[B-M3] over the rate limit, 8 MiB body -> {r.status_code}, peak {peak:.1f} MiB")
    assert r.status_code == 429, r.text
    assert peak < 1


def test_a_declared_length_over_the_cap_is_refused_unread(world: _World) -> None:
    r, peak = _send(world, "edits", _empty_objects(16 * _MIB), _auth(_A))
    print(f"\n[B-M3] authenticated, 16 MiB body -> {r.status_code}, peak {peak:.1f} MiB")
    assert r.status_code == 413, r.text
    assert r.json()["detail"]["error"] == "edit_too_large"
    assert peak < 1


def test_too_many_values_under_the_cap_are_refused_before_parsing(world: _World) -> None:
    body = _empty_objects(MAX_EDIT_BODY_BYTES)
    assert len(body) <= MAX_EDIT_BODY_BYTES
    r, peak = _send(world, "edits", body, _auth(_A))
    print(f"\n[B-M3] authenticated, 8 MiB of {{}} -> {r.status_code}, peak {peak:.1f} MiB")
    assert r.status_code == 413, r.text
    assert r.json()["detail"]["error"] == "edit_too_large"
    assert r.json()["detail"]["context"]["max_values"] == str(MAX_EDIT_JSON_VALUES)
    assert peak < 2 * len(body) / _MIB


def test_a_refused_body_is_not_echoed_back(world: _World) -> None:
    head = b'{"kind":"txt","base_version":1,"operations":[{"op":"append_text","text":'
    filler = b'"' + b"x" * (MAX_EDIT_BODY_BYTES - len(head) - 64) + b'"'
    body = head + filler + b'}],"unknown":1}'
    r, peak = _send(world, "edits", body, _auth(_A))
    print(f"\n[B-M3] authenticated, one 8 MiB string -> {r.status_code}, peak {peak:.1f} MiB")
    assert r.status_code == 422, r.text[:300]
    assert len(r.content) < 4096
    assert peak < 5 * len(body) / _MIB


def test_a_declared_length_over_the_cap_reads_no_byte_at_all(world: _World) -> None:
    """A server hands a body over in chunks: the declared length is refused before the
    first chunk is asked for, not after 8 MiB of them were counted."""
    asked: list[int] = []
    sent: list[Any] = []

    async def _call() -> None:
        async def receive() -> dict[str, Any]:
            asked.append(1)
            return {"type": "http.request", "body": b"{" * 65536, "more_body": True}

        async def send(message: Any) -> None:  # noqa: ANN401 (an ASGI message)
            sent.append(message)

        path = f"/v1/personas/{world.pid}/files/{uuid.uuid4()}/edits"
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "root_path": "",
            "query_string": b"",
            "headers": [
                (b"host", b"testserver"),
                (b"content-type", b"application/json"),
                (b"content-length", str(16 * _MIB).encode()),
                *[(k.lower().encode(), v.encode()) for k, v in _auth(_A).items()],
            ],
            "client": ("testclient", 50000),
            "server": ("testserver", 80),
            "state": world.client.app_state.copy(),
            "extensions": {},
        }
        await world.client.app(scope, receive, send)  # type: ignore[arg-type]

    assert world.client.portal is not None
    world.client.portal.call(_call)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    assert (status, asked) == (413, [])


# ----- Review B second pass, C-1: validation stays small however the body is shaped ------

_N = MAX_EDIT_JSON_VALUES - 20
_TXT = b'{"kind":"txt","base_version":1,"operations":['


def _keys(n: int) -> bytes:
    return b",".join(b'"k%d":0' % i for i in range(n))


_SHAPES: dict[str, bytes] = {
    "operations of zeros": _TXT + b",".join([b"0"] * _N) + b"]}",
    "operations of empty objects": _TXT + b",".join([b"{}"] * (_N // 2)) + b"]}",
    "unknown top-level keys": _TXT + b'{"op":"append_text","text":"a"}],' + _keys(_N // 2) + b"}",
    "one operation with unknown keys": _TXT
    + b'{"op":"append_text","text":"a",'
    + _keys(_N // 2)
    + b"}]}",
    "lines of numbers": _TXT
    + b'{"op":"insert_lines","before_line":1,"lines":['
    + b",".join([b"0"] * _N)
    + b"]}]}",
    "lines of empty objects": _TXT
    + b'{"op":"insert_lines","before_line":1,"lines":['
    + b",".join([b"{}"] * _N)
    + b"]}]}",
    "cells of empty objects": b'{"kind":"xlsx","base_version":1,"operations":['
    + b'{"op":"set_cells","sheet":"S","cells":['
    + b",".join([b"{}"] * (_N // 2))
    + b"]}]}",
    "a cell with unknown keys": b'{"kind":"xlsx","base_version":1,"operations":['
    + b'{"op":"set_cells","sheet":"S","cells":[{"ref":"A1",'
    + _keys(_N // 2)
    + b"}]}]}",
    "40,000 valid operations": _TXT
    + b",".join([b'{"op":"append_text","text":"a"}'] * 40_000)
    + b"]}",
    "lines near the byte cap, the last one bad": _TXT
    + b'{"op":"insert_lines","before_line":1,"lines":['
    + b",".join([b'"' + b"x" * 62 + b'"'] * 120_000)
    + b',"a\\nb"]}]}',
}


_OVER_THE_OPERATION_CAP = (
    "operations of zeros",
    "operations of empty objects",
    "40,000 valid operations",
)


@pytest.mark.parametrize("shape", list(_SHAPES))
def test_a_body_under_both_caps_is_refused_with_few_errors_and_little_memory(
    world: _World, shape: str
) -> None:
    body = _SHAPES[shape]
    assert len(body) <= MAX_EDIT_BODY_BYTES
    r, peak = _send(world, "edits", body, _auth(_A))
    errors = r.json()["detail"]
    print(
        f"\n[C-1] {shape}: body {len(body) / _MIB:.2f} MiB -> {r.status_code}, "
        f"{len(errors)} errors listed, response {len(r.content)} bytes, peak {peak:.1f} MiB"
    )
    assert r.status_code == 422, r.text[:300]
    assert len(errors) <= MAX_LISTED_ERRORS + 1
    assert all("input" not in e for e in errors)
    assert len(r.content) < 8192
    assert peak < 40
    if shape in _OVER_THE_OPERATION_CAP:
        # Refused by the count before any model validates an operation.
        assert errors == [
            {
                "type": "too_long",
                "loc": ["body", "operations"],
                "msg": "One edit holds at most 200 operations.",
                "ctx": errors[0]["ctx"],
            }
        ]


def test_more_errors_than_listed_are_counted_never_echoed(world: _World) -> None:
    """Fourteen unknown keys in one operation (sixteen keys in all) are within the shape
    check and are fourteen validation errors: ten are listed, without their input, then
    the count."""
    secret = b"the body's own words"
    unknown = b",".join(b'"k%d":"' % i + secret + b'"' for i in range(14))
    body = _TXT + b'{"op":"append_text","text":"a",' + unknown + b"}]}"
    r, _ = _send(world, "edits", body, _auth(_A))
    assert r.status_code == 422, r.text
    errors = r.json()["detail"]
    assert len(errors) == MAX_LISTED_ERRORS + 1
    assert errors[-1]["type"] == "more_errors"
    assert errors[-1]["ctx"]["errors"] >= 14  # noqa: PLR2004
    assert secret not in r.content
