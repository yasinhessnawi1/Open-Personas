"""One owner's uploads wait for each other, in turn and within bounds (R9-401 with FV0).

The web app sends documents one after another and pictures side by side, but two tabs or
another client can send several of anything at once.
"""

from __future__ import annotations

import asyncio

import pytest
from persona_api.document_worker.admission import (
    DocumentAdmission,
    DocumentParseCooldownError,
    DocumentUploadInProgressError,
    DocumentUploadsArrivingError,
)


@pytest.mark.asyncio
async def test_uploads_get_the_slot_first_come_first_served() -> None:
    admission = DocumentAdmission()
    order: list[int] = []

    async def _upload(number: int) -> None:
        lease = await admission.upload_in_turn("u1")
        order.append(number)
        await asyncio.sleep(0.01)
        lease.release()

    await asyncio.gather(*(_upload(n) for n in range(5)))
    assert order == [0, 1, 2, 3, 4]
    assert not admission.upload_in_flight("u1")
    assert admission._lines == {}


@pytest.mark.asyncio
async def test_the_wait_ends_with_a_refusal_and_leaves_the_line() -> None:
    admission = DocumentAdmission(turn_wait_seconds=0.1)
    first = await admission.upload_in_turn("u1")
    with pytest.raises(DocumentUploadInProgressError):
        await admission.upload_in_turn("u1")
    assert admission._lines == {}
    assert (await admission.upload_in_turn("u2")).owner_id == "u2"  # nobody else waits
    first.release()
    assert not (await admission.upload_in_turn("u1")).released


@pytest.mark.asyncio
async def test_a_cancelled_wait_does_not_hold_up_the_next() -> None:
    admission = DocumentAdmission()
    first = await admission.upload_in_turn("u1")
    gone = asyncio.create_task(admission.upload_in_turn("u1"))
    behind = asyncio.create_task(admission.upload_in_turn("u1"))
    await asyncio.sleep(0.01)
    gone.cancel()
    first.release()
    async with asyncio.timeout(5):
        lease = await behind
    assert lease.waited_seconds > 0
    assert gone.cancelled()


@pytest.mark.asyncio
async def test_only_so_many_uploads_of_one_owner_wait() -> None:
    admission = DocumentAdmission(max_waiting_per_owner=2, turn_wait_seconds=5)
    first = await admission.upload_in_turn("u1")
    waiting = [asyncio.create_task(admission.upload_in_turn("u1")) for _ in range(2)]
    await asyncio.sleep(0.01)
    with pytest.raises(DocumentUploadInProgressError) as caught:
        await admission.upload_in_turn("u1")
    assert caught.value.context["reason"] == "too_many_waiting"
    first.release()
    for task in waiting:
        (await task).release()


@pytest.mark.asyncio
async def test_a_file_that_hit_a_limit_does_not_refuse_the_ones_behind_it() -> None:
    admission = DocumentAdmission()
    first = await admission.upload_in_turn("u1")
    behind = asyncio.create_task(admission.upload_in_turn("u1"))
    await asyncio.sleep(0.01)
    admission.charge("u1", 60.0, hit_limit=True)
    first.release()
    (await behind).release()


@pytest.mark.asyncio
async def test_a_second_file_that_hit_a_limit_ends_the_wait_of_the_ones_behind_it() -> None:
    admission = DocumentAdmission()
    admission.charge("u1", 1.0, hit_limit=True)
    first = await admission.upload_in_turn("u1")
    behind = asyncio.create_task(admission.upload_in_turn("u1"))
    await asyncio.sleep(0.01)
    admission.charge("u1", 60.0, hit_limit=True)
    first.release()
    with pytest.raises(DocumentParseCooldownError):
        await behind


@pytest.mark.asyncio
async def test_a_body_waits_for_a_place_and_is_refused_past_the_wait() -> None:
    admission = DocumentAdmission(max_bodies_per_owner=1, turn_wait_seconds=0.1)
    first = await admission.body_in_turn("u1")
    with pytest.raises(DocumentUploadsArrivingError):
        await admission.body_in_turn("u1")
    waiting = asyncio.create_task(admission.body_in_turn("u1"))
    await asyncio.sleep(0.01)
    first.release()
    (await waiting).release()
    assert admission.bodies_arriving("u1") == 0
