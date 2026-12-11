"""The paid data policy's default agrees with the api's own edition (D-OWNER-12-10-b item 15).

persona-core is MIT and cannot import :class:`persona_api.config.Edition`, so
:func:`persona.backends.openrouter_data_policy.paid_data_policy_enabled` reads
``PERSONA_EDITION`` itself. This pins that the two agree for every edition the api knows:
the policy defaults on exactly when :class:`~persona_api.config.APIConfig` resolves the
cloud edition from the same environment.
"""

from __future__ import annotations

import pytest
from persona.backends.openrouter_data_policy import PAID_DATA_POLICY_ENV, paid_data_policy_enabled
from persona_api.config import APIConfig, Edition


@pytest.mark.parametrize("edition", list(Edition))
def test_the_default_is_on_exactly_in_the_api_cloud_edition(
    monkeypatch: pytest.MonkeyPatch, edition: Edition
) -> None:
    monkeypatch.setenv("PERSONA_EDITION", edition.value)
    monkeypatch.delenv(PAID_DATA_POLICY_ENV, raising=False)
    resolved = APIConfig().edition
    assert resolved is edition
    assert paid_data_policy_enabled() is (resolved is Edition.cloud)


def test_an_unset_edition_is_community_in_both(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PERSONA_EDITION", raising=False)
    monkeypatch.delenv(PAID_DATA_POLICY_ENV, raising=False)
    assert APIConfig().edition is Edition.community
    assert paid_data_policy_enabled() is False
