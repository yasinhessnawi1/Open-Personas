"""The community edition never refuses or ends a voice call for credits (R9-132).

Community has no Stripe, no top-up and no paywall, so a credit cutoff there is a
dead end: a self-hosted user drew down the seeded buffer and then had calls ended
mid-conversation with no way to fix it. The owner decided (2026-12-13) that the
community edition never arms the voice cutoff. Metering stays, because the local
cost display reads the usage rows.

One seam decides it, :attr:`VoiceConfig.voice_credit_cutoff_armed`, and every voice
cutoff path reads it:

* the start of a call: the ``POST /v1/voice/token`` credit pre-flight;
* mid-call exhaustion: the meter's ``on_exhausted``, armed by
  ``runner._arm_voice_credit_cutoff``;
* the per-UTC-day spend cap, whose refusal takes the same mid-call cutoff.

Each path has a community test (the call starts, runs, and is still metered) and a
cloud test (refused or ended exactly as before). The "seam decides" tests patch the
seam alone, with the edition held on cloud, to prove the path asks the seam rather
than its own ``is_cloud`` check.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from persona.auth.jwt_verifier import AuthenticatedUser
from persona.billing import BillingConfig
from persona.errors import AuthenticationError, CreditsExhaustedError, DailySpendCapExceededError
from persona_voice.agent.runner import _arm_voice_credit_cutoff
from persona_voice.billing import VoiceExhaustionCutoff, VoiceTurnBillingMeter
from persona_voice.config import VoiceConfig
from persona_voice.http.app import build_app
from pydantic import SecretStr

if TYPE_CHECKING:
    from collections.abc import Callable

_LK_SECRET = "very-very-long-test-secret-for-hs256-signing"


def _config(edition: str) -> VoiceConfig:
    return VoiceConfig(
        edition=edition,
        livekit_url="ws://localhost:7880",
        livekit_api_key=SecretStr("lk_key_test"),
        livekit_api_secret=SecretStr(_LK_SECRET),
        jwt_secret=SecretStr("s3cret"),
        jwt_algorithms="HS256",
    )


# ------------------------------------------------------------------------- the seam


class TestTheSeam:
    def test_cloud_arms_the_cutoff(self) -> None:
        assert _config("cloud").voice_credit_cutoff_armed is True

    def test_community_never_arms_the_cutoff(self) -> None:
        assert _config("community").voice_credit_cutoff_armed is False

    def test_the_seam_follows_the_edition_normalisation(self) -> None:
        """Same spelling rules as ``is_cloud``, so the two can never disagree."""
        assert _config(" Cloud ").voice_credit_cutoff_armed is True
        assert _config("").voice_credit_cutoff_armed is False

    def test_the_daily_cap_follows_the_seam(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The cap's refusal ends the call, so it is a cutoff path and asks the seam."""
        monkeypatch.setenv("CREDITS_MAX_PER_DAY", "7500")
        cfg = _config("cloud")
        assert cfg.effective_daily_cap == 7500
        monkeypatch.setattr(VoiceConfig, "voice_credit_cutoff_armed", property(lambda _s: False))
        assert cfg.effective_daily_cap == 0


# ------------------------------------------------------------ path 1: start of call


def _token_client(cfg: VoiceConfig, *, balance: int) -> tuple[TestClient, list[str]]:
    """The token app with an override standing in for the credits table.

    ``asked`` records whether the credit gate was consulted at all.
    """
    app = build_app(cfg)

    async def _verify(token: str) -> AuthenticatedUser:
        if token == "good":
            return AuthenticatedUser(id="user_test", email="a@x.test")
        raise AuthenticationError("bad token")

    app.state.verify_token = _verify
    app.state.owns_persona = lambda **_kw: True
    asked: list[str] = []

    def _require_credits(*, user_id: str) -> None:
        asked.append(user_id)
        if balance <= 0:
            raise CreditsExhaustedError("out of credits", context={"balance": str(balance)})

    app.state.require_credits = _require_credits
    return TestClient(app), asked


def _start_call(client: TestClient) -> int:
    resp = client.post(
        "/v1/voice/token",
        headers={"Authorization": "Bearer good"},
        json={"persona_id": "p_astrid", "conversation_id": "c_42"},
    )
    return resp.status_code


class TestStartOfCall:
    @pytest.mark.parametrize("balance", [0, -250])
    def test_community_starts_a_call_with_an_empty_or_negative_balance(self, balance: int) -> None:
        cfg = _config("community")
        assert cfg.voice_credit_cutoff_armed is False
        client, asked = _token_client(cfg, balance=balance)
        assert _start_call(client) == 200
        assert asked == [], "community consulted the credit gate"

    @pytest.mark.parametrize("balance", [0, -250])
    def test_cloud_still_refuses_a_call_with_no_credit(self, balance: int) -> None:
        client, asked = _token_client(_config("cloud"), balance=balance)
        assert _start_call(client) == 402
        assert asked == ["user_test"]

    def test_cloud_with_credit_starts_as_before(self) -> None:
        client, _ = _token_client(_config("cloud"), balance=100)
        assert _start_call(client) == 200

    def test_the_start_gate_asks_the_seam(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Edition held on cloud, seam disarmed: the empty wallet no longer refuses."""
        monkeypatch.setattr(VoiceConfig, "voice_credit_cutoff_armed", property(lambda _s: False))
        client, asked = _token_client(_config("cloud"), balance=0)
        assert _start_call(client) == 200
        assert asked == []


# -------------------------------------------------- paths 2 and 3: mid-call cutoffs


class _FakeEngine:
    def dispose(self) -> None:
        return None


class _WalletLedger:
    """A LedgerPort over one balance that may already be zero or negative.

    Every capture is recorded, so ``calls`` is the usage rows the turn wrote.
    """

    def __init__(self, *, balance: int) -> None:
        self.balance = balance
        self.calls: list[dict[str, object]] = []

    def capture_up_to_idempotent(self, **kw: object) -> tuple[int, int]:
        self.calls.append(kw)
        amount = kw["amount"]
        assert isinstance(amount, int)
        captured = min(amount, max(0, self.balance))
        self.balance -= captured
        return captured, self.balance

    def capture_up_to(self, **kw: object) -> tuple[int, int]:  # pragma: no cover
        return self.capture_up_to_idempotent(**kw)

    def deduct(self, **_kw: object) -> int:  # pragma: no cover
        return 0

    def deduct_idempotent(self, **_kw: object) -> int:  # pragma: no cover
        return 0


class _CapRefusingLedger(_WalletLedger):
    """R7's daily cap: the charge is refused before the balance is touched."""

    def capture_up_to_idempotent(self, **kw: object) -> tuple[int, int]:
        self.calls.append(kw)
        raise DailySpendCapExceededError("daily cap reached", context={"user_id": "owner-1"})


def _meter(ledger: object) -> tuple[VoiceTurnBillingMeter, list[float]]:
    box = [0.0]
    meter = VoiceTurnBillingMeter(
        ledger=ledger,  # type: ignore[arg-type]
        billing_config=BillingConfig(),
        engine_factory=_FakeEngine,  # type: ignore[arg-type]
        user_id="owner-1",
        call_id="call1",
        stt_provider="gladia",
        stt_model="solaria-1",
        tts_provider="elevenlabs",
        tts_model="eleven_flash_v2_5",
        streamed_seconds_reader=lambda: box[0],
        floor=1,
    )
    return meter, box


def _run_turns(meter: VoiceTurnBillingMeter, box: list[float], turns: int) -> None:
    async def _go() -> None:
        for seq in range(1, turns + 1):
            box[0] = 60.0 * seq
            meter.note_tts_chars(1000)
            await meter.bill_turn(seq)

    asyncio.run(_go())


def _cutoff_factory() -> tuple[Callable[[], VoiceExhaustionCutoff], list[str], list[str]]:
    """A real cutoff with the LiveKit boundary mocked; records builds and room deletes."""
    built: list[str] = []
    deleted: list[str] = []

    async def _delete_room() -> None:
        deleted.append("room")

    def _make() -> VoiceExhaustionCutoff:
        built.append("cutoff")
        return VoiceExhaustionCutoff(delete_room=_delete_room, grace_s=0.01)

    return _make, built, deleted


class TestMidCallExhaustion:
    @pytest.mark.parametrize("balance", [0, -250])
    def test_community_runs_on_and_still_meters(self, balance: int) -> None:
        make, built, deleted = _cutoff_factory()
        ledger = _WalletLedger(balance=balance)
        meter, box = _meter(ledger)

        armed = _arm_voice_credit_cutoff(meter, config=_config("community"), make_cutoff=make)
        _run_turns(meter, box, turns=3)

        assert armed is False
        assert built == [], "community built a credit cutoff"
        assert deleted == [], "community ended the call for credits"
        # Metering stays: every turn wrote its usage row with its own key.
        assert [c["billing_key"] for c in ledger.calls] == [
            "voice:call1:1",
            "voice:call1:2",
            "voice:call1:3",
        ]
        assert all(isinstance(c["amount"], int) and c["amount"] > 0 for c in ledger.calls)

    def test_community_runs_on_after_draining_a_small_wallet(self) -> None:
        """The reported shape: the buffer runs out partway through the call."""
        make, _, deleted = _cutoff_factory()
        ledger = _WalletLedger(balance=5)
        meter, box = _meter(ledger)

        _arm_voice_credit_cutoff(meter, config=_config("community"), make_cutoff=make)
        _run_turns(meter, box, turns=3)

        assert ledger.balance == 0
        assert deleted == []
        assert len(ledger.calls) == 3

    @pytest.mark.parametrize("balance", [0, -250, 5])
    def test_cloud_still_ends_the_call_once(self, balance: int) -> None:
        make, built, deleted = _cutoff_factory()
        ledger = _WalletLedger(balance=balance)
        meter, box = _meter(ledger)

        armed = _arm_voice_credit_cutoff(meter, config=_config("cloud"), make_cutoff=make)
        _run_turns(meter, box, turns=3)

        assert armed is True
        assert built == ["cutoff"]
        assert deleted == ["room"], "cloud no longer ends an exhausted call"
        assert len(ledger.calls) == 3

    def test_cloud_with_credit_is_not_cut_off(self) -> None:
        make, _, deleted = _cutoff_factory()
        ledger = _WalletLedger(balance=100_000)
        meter, box = _meter(ledger)

        _arm_voice_credit_cutoff(meter, config=_config("cloud"), make_cutoff=make)
        _run_turns(meter, box, turns=3)

        assert deleted == []

    def test_the_mid_call_cutoff_asks_the_seam(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(VoiceConfig, "voice_credit_cutoff_armed", property(lambda _s: False))
        make, built, deleted = _cutoff_factory()
        meter, box = _meter(_WalletLedger(balance=0))

        _arm_voice_credit_cutoff(meter, config=_config("cloud"), make_cutoff=make)
        _run_turns(meter, box, turns=2)

        assert built == []
        assert deleted == []


class TestDailyCap:
    def test_community_is_never_capped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CREDITS_MAX_PER_DAY", "7500")
        assert _config("community").effective_daily_cap == 0

    def test_community_unarmed_meter_survives_a_cap_refusal(self) -> None:
        """Belt and braces: even a refusing ledger cannot end a community call."""
        make, _, deleted = _cutoff_factory()
        ledger = _CapRefusingLedger(balance=0)
        meter, box = _meter(ledger)

        _arm_voice_credit_cutoff(meter, config=_config("community"), make_cutoff=make)
        _run_turns(meter, box, turns=2)

        assert deleted == []
        assert len(ledger.calls) == 2

    def test_cloud_cap_refusal_still_ends_the_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CREDITS_MAX_PER_DAY", "7500")
        cfg = _config("cloud")
        assert cfg.effective_daily_cap == 7500
        make, _, deleted = _cutoff_factory()
        meter, box = _meter(_CapRefusingLedger(balance=100))

        _arm_voice_credit_cutoff(meter, config=cfg, make_cutoff=make)
        _run_turns(meter, box, turns=2)

        assert deleted == ["room"]
