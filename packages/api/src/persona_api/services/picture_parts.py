"""Leave out of a picture file everything that is not needed to draw it (R9-455).

A photo carries where and when it was taken, and any picture can carry comments, text or the
tail of an older version behind its end. The parts of the file are walked against a short list
of parts that draw; the rest is dropped without decoding, so nothing is lost from the picture
and a moving one keeps moving. A part nobody thought of is dropped as well.

This is about what a camera or a program writes along. Something hidden on purpose inside the
drawing data itself is not looked for.
"""

from __future__ import annotations

import re
import struct

__all__ = ["only_the_picture"]

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_END = b"\0\0\0\0IEND\xaeB`\x82"
_PNG_PARTS = frozenset(b"PLTE IDAT IEND tRNS iCCP sBIT bKGD hIST fdAT".split())
#: The parts that always have the same length. A longer one holds something else as well.
_PNG_FIXED_PARTS = {
    b"IHDR": 13,
    b"cHRM": 32,
    b"gAMA": 4,
    b"sRGB": 1,
    b"cICP": 4,
    b"mDCV": 24,
    b"cLLI": 8,
    b"pHYs": 9,
    b"acTL": 8,
    b"fcTL": 26,
}
_WEBP_PARTS = frozenset({b"VP8 ", b"VP8L", b"VP8X", b"ALPH", b"ANIM", b"ANMF", b"ICCP"})
_WEBP_FRAME_PARTS = frozenset({b"VP8 ", b"VP8L", b"ALPH"})
#: The two bits of a WebP header that announce EXIF and XMP.
_WEBP_SAYS_METADATA = 0x08 | 0x04
#: How often a GIF repeats: the start of the part, before the count and the closing zero.
_GIF_REPEATS = (b"\x21\xff\x0bNETSCAPE2.0\x03\x01", b"\x21\xff\x0bANIMEXTS1.0\x03\x01")
_GIF_PROFILE = b"\x21\xff\x0bICCRGBG1012"
#: The next marker inside JPEG scan data: not a stuffed byte, a restart or a fill byte.
_JPEG_MARKER = re.compile(rb"\xff[^\x00\xd0-\xd7\xff]")
#: Tables, frame headers, scans and the restart interval.
_JPEG_PARTS = frozenset({*range(0xC0, 0xD0), 0xDA, 0xDB, 0xDC, 0xDD}) - {0xC8}


def only_the_picture(data: bytes, media_type: str) -> bytes:
    """The file with only the parts that draw it, or ``data`` itself when there are no others.

    Raises:
        ValueError: The parts cannot be told apart, for example in a file that was cut off.
    """
    walk = {
        "image/png": _png,
        "image/jpeg": _jpeg,
        "image/webp": _webp,
        "image/gif": _gif,
    }[media_type]
    try:
        kept = b"".join(walk(data))
    except (IndexError, struct.error) as exc:
        msg = "the picture file ends inside one of its parts"
        raise ValueError(msg) from exc
    return data if kept == data else kept


def _png(data: bytes) -> list[bytes]:
    kept = [_PNG_SIGNATURE]
    at = len(_PNG_SIGNATURE)
    while True:
        if at == len(data):  # Only the end is missing: programs draw this, so it stays whole.
            return [*kept, _PNG_END]
        (length,) = struct.unpack_from(">I", data, at)
        name = data[at + 4 : at + 8]
        end = at + 12 + length
        if end > len(data):
            raise IndexError
        if name == b"IHDR" and length != _PNG_FIXED_PARTS[name]:
            msg = "the first part of the PNG has the wrong length"
            raise ValueError(msg)
        if name in _PNG_PARTS or _PNG_FIXED_PARTS.get(name) == length:
            kept.append(data[at:end])
        if name == b"IEND":
            return kept
        at = end


def _jpeg(data: bytes) -> list[bytes]:
    kept = [data[:2]]
    at = 2
    while True:
        if data[at] != 0xFF:
            msg = "a JPEG part does not start with a marker"
            raise ValueError(msg)
        while data[at + 1] == 0xFF:  # fill bytes
            at += 1
        marker = data[at + 1]
        if marker == 0xD9:
            kept.append(data[at : at + 2])
            return kept
        (length,) = struct.unpack_from(">H", data, at + 2)
        end = at + 2 + length
        body = data[at + 4 : end]
        if marker == 0xDA:
            found = _JPEG_MARKER.search(data, end)
            if found is None:
                raise IndexError
            end = found.start()
        if marker in _JPEG_PARTS or (marker == 0xE2 and body.startswith(b"ICC_PROFILE\0")):
            kept.append(data[at:end])
        elif marker == 0xE0 and body.startswith(b"JFIF\0") and len(body) >= 14:
            # Without the small preview picture. The header itself decides how colours are read.
            kept.append(b"\xff\xe0\x00\x10" + body[:12] + b"\0\0")
        elif marker == 0xEE and body.startswith(b"Adobe") and len(body) >= 12:
            kept.append(b"\xff\xee\x00\x0e" + body[:12])
        at = end


def _webp(data: bytes) -> list[bytes]:
    (size,) = struct.unpack_from("<I", data, 4)
    if 8 + size > len(data):
        raise IndexError
    parts = _webp_parts(data[12 : 8 + size], _WEBP_PARTS)
    return [b"RIFF", struct.pack("<I", 4 + sum(map(len, parts))), b"WEBP", *parts]


def _webp_parts(data: bytes, allowed: frozenset[bytes]) -> list[bytes]:
    kept: list[bytes] = []
    at = 0
    while at < len(data):
        name = data[at : at + 4]
        (length,) = struct.unpack_from("<I", data, at + 4)
        body = data[at + 8 : at + 8 + length]
        if len(body) < length:
            raise IndexError
        at += 8 + length + length % 2
        if name not in allowed:
            continue
        if name == b"VP8X":
            body = bytes([body[0] & ~_WEBP_SAYS_METADATA]) + body[1:]
        elif name == b"ANMF":
            body = body[:16] + b"".join(_webp_parts(body[16:], _WEBP_FRAME_PARTS))
        kept.append(name + struct.pack("<I", len(body)) + body + b"\0" * (len(body) % 2))
    return kept


def _gif(data: bytes) -> list[bytes]:
    at = 13 + _gif_colours(data[10])
    kept = [data[:at]]
    while True:
        # Programs also draw a GIF without its last byte, or with a stray zero between two parts.
        start, kind = at, data[at] if at < len(data) else 0x3B
        if kind == 0:
            at += 1
        elif kind == 0x3B:
            kept.append(b"\x3b")
            return kept
        elif kind == 0x2C:
            at = _gif_blocks_end(data, at + 10 + _gif_colours(data[at + 9]) + 1)
            kept.append(data[start:at])
        elif kind == 0x21:
            at = _gif_blocks_end(data, at + 2)
            if data.startswith(_GIF_REPEATS, start):
                kept.append(data[start : start + 18] + b"\0")
            elif data.startswith(_GIF_PROFILE, start):
                kept.append(data[start:at])
            elif data.startswith(b"\x21\xf9\x04", start):
                # How long a frame stays and what is see-through.
                kept.append(data[start : start + 7] + b"\0")
        else:
            msg = "unknown part in a GIF"
            raise ValueError(msg)


def _gif_colours(flags: int) -> int:
    """How many bytes the colour table takes that ``flags`` announces."""
    return 3 << ((flags & 7) + 1) if flags & 0x80 else 0


def _gif_blocks_end(data: bytes, at: int) -> int:
    while data[at]:
        at += 1 + data[at]
    return at + 1
