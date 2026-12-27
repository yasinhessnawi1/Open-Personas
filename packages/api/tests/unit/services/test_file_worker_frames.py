"""The file contract's worker replies fit T0's frame (Spec FV0 T1, D-FV0-31's wire).

The document worker sends at most ``MAX_FRAME_BYTES`` per message. A read is bounded by
``MAX_READ_JSON_BYTES`` and a render by ``MAX_RENDER_BYTES``, so the largest legal inspect
and render replies must fit with room to spare. An edit reply carries a parse result, bounded
exactly as a parse reply is (T0 pins that one).
"""

from __future__ import annotations

import io

from persona.files import jobs, limits, reads, windows
from persona_api.document_worker.protocol import MAX_FRAME_BYTES, read_frame, write_frame

JOB = "0123456789abcdef0123456789abcdef"


def _largest_text_read() -> reads.TextRead:
    """A text read as close under the read bound as whole lines allow, every byte escaped."""
    line = "\x01" * limits.MAX_VALUE_CHARS  # each character is six bytes of JSON
    lines: list[reads.NumberedLine] = []
    while True:
        candidate = [*lines, reads.NumberedLine(number=len(lines) + 1, text=line)]
        size = sum(len(x.model_dump_json()) for x in candidate)
        if size > limits.MAX_READ_JSON_BYTES - 4096:
            break
        lines = candidate
    return reads.TextRead(
        encoding="utf-8",
        line_ending="lf",
        total_lines=len(lines),
        window=windows.LineWindow(),
        lines=tuple(lines),
    )


def test_the_largest_inspect_reply_fits_the_frame() -> None:
    read = _largest_text_read()
    assert len(read.model_dump_json()) > limits.MAX_READ_JSON_BYTES * 0.95
    reply = jobs.InspectReply(job_id=JOB, read=read)
    stream = io.BytesIO()
    write_frame(stream, reply.model_dump(mode="json"))
    assert len(stream.getvalue()) < MAX_FRAME_BYTES
    stream.seek(0)
    back = jobs.InspectReply.model_validate(read_frame(stream))
    assert back == reply


def test_the_largest_render_reply_fits_the_frame() -> None:
    rendered = reads.RenderedText(kind="txt", text="\x01" * limits.MAX_RENDER_BYTES)
    reply = jobs.RenderReply(job_id=JOB, rendered=rendered)
    stream = io.BytesIO()
    write_frame(stream, reply.model_dump(mode="json"))
    assert len(stream.getvalue()) < MAX_FRAME_BYTES


def test_the_read_bound_leaves_the_frame_room() -> None:
    assert limits.MAX_READ_JSON_BYTES * 8 < MAX_FRAME_BYTES
