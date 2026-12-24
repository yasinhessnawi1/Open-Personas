"""Reading a stored persona document fast.

A made hologram is up to 40 parts of numbers, and PyYAML's Python parser takes about 30 ms
for one, on the event loop, for every persona in a list. libyaml's parser takes about 4 ms
and builds the same values.
"""

from __future__ import annotations

from typing import Any

import yaml

__all__ = ["read_yaml"]

_FAST_LOADER = getattr(yaml, "CSafeLoader", None)


def read_yaml(text: str) -> Any:  # noqa: ANN401 - whatever the document holds
    """``yaml.safe_load``, through libyaml when it is there.

    A document libyaml refuses is read again with ``safe_load``, so what can be read, and
    the ``yaml.YAMLError`` raised for what cannot, stay exactly as they were.
    """
    if _FAST_LOADER is not None:
        try:
            return yaml.load(text, Loader=_FAST_LOADER)  # noqa: S506 - a safe loader
        except yaml.YAMLError:
            pass
    return yaml.safe_load(text)
