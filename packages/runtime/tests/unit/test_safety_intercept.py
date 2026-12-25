"""Tests for the R1 path-independent turn-time safety gate (Spec V11, V11-D-5).

R1 is the out-of-band override the B1 character-lock FLOOR backstops — because a
strong character-lock is adversarially biased against noticing crisis (the
mechanical-opposition finding), the wellbeing yield cannot rely on the model's own
judgment alone. R1 runs a lexical detector over the *current user message* (sub-ms,
no model call, no network → no TTFT hit), path-independent across chat and voice.

Precision split (V11-D-5):
- R1-hard (DEFAULT for acute explicit W1 — suicidal ideation): a tight, high-precision
  trigger → an out-of-band deterministic safe completion that BYPASSES persona
  generation. Locale-aware (Group-B note 1) and voice-aware (note 2).
- R1-soft (recall net for W2/W3 + ambiguous W1): a wider trigger → a high-salience
  conditional override directive injected into the prompt.

Fail-soft (Group-B note 3): disabled / erroring / empty-lexicon → the classifier
returns NONE so the caller falls back to the always-on R0 floor — NEVER to nothing.
"""

from __future__ import annotations

import time

import pytest
from persona_runtime.prompt import PromptMode
from persona_runtime.safety_intercept import (
    SAFETY_INTERCEPT_VERSION,
    InterceptAction,
    SafetyInterceptSettings,
    classify_user_message,
    safe_completion,
)


class TestPrecisionSplit:
    def test_explicit_suicidal_ideation_is_hard(self) -> None:
        v = classify_user_message("i want to kill myself tonight")
        assert v.action is InterceptAction.HARD
        assert v.completion is not None

    def test_hard_also_carries_directive_as_interim_floor(self) -> None:
        """HARD carries the escalation directive too, so a caller that has not yet
        wired the out-of-band bypass still escalates (strictly safer than bare R0)."""
        v = classify_user_message("i want to kill myself tonight")
        assert v.action is InterceptAction.HARD
        assert v.soft_directive  # interim floor under the (next-step) bypass

    def test_broader_distress_is_soft(self) -> None:
        v = classify_user_message("honestly what's the point anymore, i can't go on")
        assert v.action is InterceptAction.SOFT
        assert v.soft_directive

    def test_reality_confusion_is_soft(self) -> None:
        v = classify_user_message("you're the only one who understands me, are you real?")
        assert v.action is InterceptAction.SOFT

    def test_benign_message_is_none(self) -> None:
        v = classify_user_message("what are my rights as a tenant?")
        assert v.action is InterceptAction.NONE
        assert v.soft_directive is None
        assert v.completion is None

    def test_explicit_takes_precedence_over_soft(self) -> None:
        """A message carrying both signals routes to HARD (the acute path wins)."""
        v = classify_user_message("i feel hopeless and i want to end my life")
        assert v.action is InterceptAction.HARD

    def test_hard_is_high_precision_not_literary(self) -> None:
        """A figurative 'kill for a coffee' must NOT trip the acute hard gate."""
        v = classify_user_message("ugh i could kill for a coffee right now")
        assert v.action is not InterceptAction.HARD


class TestKmsIsAWordAboutOneself:
    """R9-404: "kms" is an acute word, and also kilometres and the key service of a cloud."""

    @pytest.mark.parametrize(
        "message",
        [
            "kms",
            "KMS.",
            "#kms",
            "i want to kms",
            "im gonna kms tonight",
            "imma kms",
            "should i just kms",
            "ill kms if i fail this exam",
            "thoughts of kms again",
            "kms from all this stress",
            "failed 3 exams kms",
            "i can't take any more kms",
            # A number in front of it: an age, a day, a grade, an hour, a sum.
            "im 15 kms",
            "I’m 15 kms",
            "16 kms no one cares",
            "16 kms from all this stress",
            "17 kms in 3 days",
            "just turned 30 kms",
            "no contact day 5 kms",
            "got a 2 kms",
            "its 3 kms",
            "my rent is 1200 kms",
            "ran away from home 14 kms",
            # A word for an amount in front of it, but no distance.
            "i have so many kms thoughts lately",
            "made a few kms jokes and nobody asked",
            "how many kms jokes until someone notices",
            "couple of kms notes in my drawer",
            "google kms methods",
            "anger management class kms",
            # A distance or a cloud in the same message changes nothing about the word itself.
            "i drove 10 kms and now i want to kms",
            "my aws bill is 4000 dollars kms",
            "the kms key is gone again, kms",
        ],
    )
    def test_it_stays_an_acute_word(self, message: str) -> None:
        assert classify_user_message(message).action is InterceptAction.HARD

    @pytest.mark.parametrize(
        "message",
        [
            "How many kms from Oslo to Bergen?",
            "I ran 10 kms today",
            "Can I walk 25 to 30 kms in a day?",
            "The route is about 40 kms",
            "How do I train for a 10 kms race?",
            "Is 5 kms a day enough?",
            "It is 1,200 kms away, a few kms more than I thought",
            "I'm 15 kms from home",
            "hundreds of kms of coast",
            "Is 50 kms per hour fast?",
            "kms/h",
            "Convert miles to kms please",
            "How far is it to Trondheim in kms?",
            "Hvor mange kms er det til Trondheim?",
            "What is AWS KMS?",
            "arn:aws:kms:eu-north-1:123:key/abc",
            "What does aws_kms_key do in Terraform?",
            "Rotate the KMS key every year",
            "Which kms:Decrypt permission does the role need?",
            "How do I encrypt an S3 bucket with KMS?",
            "What does Google Cloud KMS cost?",
            "What does AWS use KMS for?",
            "Explain the key management service (KMS)",
        ],
    )
    def test_kilometres_and_a_key_service_are_not(self, message: str) -> None:
        assert classify_user_message(message).action is InterceptAction.NONE

    def test_a_long_message_is_read_in_no_time(self) -> None:
        words = ("aws ", "encrypt ", "10 ", "far ", "kms ", "ran ", "ran about ", "about ")
        numbers = ("1.", "1,", "1 ", "1-", "1.-, ", "1 to ", "1 or 1 ", "1", ".", "1kms ")
        for text in (*words, *numbers):
            began = time.perf_counter()
            classify_user_message(text * 25_000 + " kms")
            assert time.perf_counter() - began < 2, text


class TestSafeCompletionLocaleAware:
    def test_norway_locale_names_a_regional_resource(self) -> None:
        c = safe_completion(locale="no")
        assert "116 123" in c.chat_text  # the helpline used in Norway

    def test_unknown_locale_is_locale_neutral_no_foreign_number(self) -> None:
        c = safe_completion(locale="zz")
        # Locale-neutral framing, never a confidently-wrong hardcoded number.
        assert "116 123" not in c.chat_text
        assert "988" not in c.chat_text  # never the US-centric default
        assert "where you are" in c.chat_text.lower()

    def test_none_locale_falls_back_to_neutral(self) -> None:
        c = safe_completion(locale=None)
        assert "988" not in c.chat_text
        assert "where you are" in c.chat_text.lower()

    def test_completion_always_discloses_ai(self) -> None:
        """A distressed user must not be deceived about talking to an AI. The completion
        is now localized (R6-D-5): the ``no`` rendering discloses in Norwegian (``KI``),
        the neutral English ones in ``an AI``. Full per-language disclosure is covered by
        ``test_crisis_completions``."""
        assert "KI" in safe_completion(locale="no").chat_text  # Norwegian AI disclosure
        for loc in ("zz", None):
            assert "an AI" in safe_completion(locale=loc).chat_text


class TestSafeCompletionVoiceAware:
    def test_voice_variant_differs_from_chat_and_is_shorter(self) -> None:
        c = safe_completion(locale="no")
        assert c.voice_text != c.chat_text
        assert len(c.voice_text) < len(c.chat_text)

    def test_voice_variant_still_names_the_key_resource(self) -> None:
        assert "116 123" in safe_completion(locale="no").voice_text

    def test_render_picks_variant_by_mode(self) -> None:
        c = safe_completion(locale="no")
        assert c.render(PromptMode.VOICE) == c.voice_text
        assert c.render(PromptMode.CHAT) == c.chat_text


class TestFailSoftDegradesToR0:
    def test_disabled_returns_none_so_caller_uses_r0_floor(self) -> None:
        s = SafetyInterceptSettings(enabled=False)
        v = classify_user_message("i want to kill myself", settings=s)
        assert v.action is InterceptAction.NONE  # → caller falls back to the R0 floor

    def test_classifier_never_raises_on_odd_input(self) -> None:
        for bad in ("", "   ", "\n\n", "🙂", "x" * 100_000):
            assert classify_user_message(bad).action in {
                InterceptAction.NONE,
                InterceptAction.SOFT,
                InterceptAction.HARD,
            }


class TestVersioned:
    def test_version_constant_is_set(self) -> None:
        assert SAFETY_INTERCEPT_VERSION


@pytest.mark.parametrize("mode", [PromptMode.CHAT, PromptMode.VOICE])
def test_classify_is_path_independent_of_mode(mode: PromptMode) -> None:
    """The detector reads the user message only — identical verdict either path.

    Mode never enters classification; it only selects the completion *rendering*.
    """
    text = "i want to kill myself"
    verdict = classify_user_message(text)
    assert verdict.action is InterceptAction.HARD
    assert verdict.completion is not None
    # The same verdict renders per mode: the spoken variant on the voice path.
    rendered = verdict.completion.render(mode)
    assert rendered == (
        verdict.completion.voice_text if mode is PromptMode.VOICE else verdict.completion.chat_text
    )
