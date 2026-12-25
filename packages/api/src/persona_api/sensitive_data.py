"""The wordings of the sensitive-data question the server accepts (D-OWNER-12-10-b ruling 8).

Every answer is stored with the id of the explanation the user was shown, so the record says
exactly what was consented to. The web sends that id (``SENSITIVE_DATA_CONSENT_VERSION`` in
``packages/web/src/lib/sensitive-data-consent.ts``); the api accepts only an id listed here and
answers any other with a 422, so a record can never name a wording that does not exist.

Changing the wording: add its new id here and change the web's constant to it (a unit test
checks that the web's id is listed). Keep the older ids while a tab opened before the deploy
may still send them: the record then names the text that tab really showed.
"""

from __future__ import annotations

__all__ = ["CURRENT_SENSITIVE_DATA_VERSION", "KNOWN_SENSITIVE_DATA_VERSIONS"]

#: The wording the web shows today.
CURRENT_SENSITIVE_DATA_VERSION = "sensitive-data-2026-12-10"

#: Every wording an answer may name.
KNOWN_SENSITIVE_DATA_VERSIONS: frozenset[str] = frozenset({CURRENT_SENSITIVE_DATA_VERSION})
