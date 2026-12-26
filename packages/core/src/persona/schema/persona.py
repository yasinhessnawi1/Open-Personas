"""Persona schema — the v1.0 YAML model.

Mirrors architecture §4.2 and spec 01 §4. Every model is frozen + extra=forbid
so a typo in a persona YAML is caught at load time, not three layers deep
during a chat turn (fail-fast principle, ENGINEERING_STANDARDS.md §1.2).
"""

from __future__ import annotations

from datetime import datetime  # noqa: TC003 — Pydantic needs runtime access
from pathlib import Path  # noqa: TC003 — Pydantic needs runtime access
from typing import Annotated, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    ValidationError,
    field_validator,
    model_serializer,
    model_validator,
)
from yaml import YAMLError

from persona.errors import PersonaError, PersonaNotFoundError, SchemaVersionMismatchError

__all__ = [
    "SUPPORTED_SCHEMA_VERSIONS",
    "CatalogueVoice",
    "EmbeddingConfig",
    "EpisodicEntry",
    "HologramDesign",
    "HologramPart",
    "IntelligentRoutingConfig",
    "ModelScoringWeights",
    "Persona",
    "PersonaIdentity",
    "PersonaHologram",
    "PersonaPresentation",
    "RoutingBudgetConfig",
    "RoutingConfig",
    "SelfFact",
    "VoiceSpec",
    "WorldviewClaim",
]

SUPPORTED_SCHEMA_VERSIONS: frozenset[str] = frozenset({"1.0"})


class CatalogueVoice(BaseModel):
    """A persona's voice, selected from a TTS provider's catalogue (Spec V3).

    The v1 member of the voice-resolution indirection
    (D-V3-X-cloning-seam-shape): a persona's ``voice`` resolves at synthesis
    time (in ``persona-voice``) to a provider voice. ``kind`` is the
    discriminator a v0.2 cloned-voice member extends the :data:`VoiceSpec`
    union by — the ``voice`` field annotation never changes, only the alias,
    so cloning slots in additively without re-architecting. ``consent`` is
    reserved (always ``None`` in v1); the cloning-consent record lands here
    in v0.2. Cloning itself is OUT of v1 (biometric-adjacent serious-harm
    surface requiring its own consent + safety design).

    Attributes:
        kind: Discriminator. Always ``"catalogue"`` in v1 (the default, so a
            YAML mapping may omit it).
        provider: The TTS provider whose catalogue this voice belongs to
            (e.g. ``"cartesia"``). Lowercase; validated against the
            configured backend at resolution time.
        voice_id: The provider-scoped voice handle (a catalogue voice id).
        consent: Reserved cloning-consent hook; always ``None`` at v1.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["catalogue"] = "catalogue"
    provider: str = Field(min_length=1)
    voice_id: str = Field(min_length=1)
    consent: None = None


# v1: a single-member alias. v0.2 promotes this to a discriminated union —
# ``Annotated[CatalogueVoice | ClonedVoice, Field(discriminator="kind")]`` —
# WITHOUT changing the ``PersonaIdentity.voice`` annotation (that is the whole
# point of the seam). Until then a plain alias avoids Pydantic's
# single-member-union edge case.
VoiceSpec = CatalogueVoice


#: Upper bound on ``PersonaPresentation.appearance``. It is a descriptor, not a
#: second background: it flows verbatim into an image prompt (and through the
#: Spec 15 hard-line filter on the way), so a bound in the field's real unit
#: keeps a pasted paragraph from crowding out the role anchor.
_APPEARANCE_MAX_LENGTH = 200


class PersonaPresentation(BaseModel):
    """How this persona shows up, written down once instead of guessed twice (R9-155).

    A persona used to have its look and its voice decided independently, by two
    subsystems reading two different inputs, so the portrait could contradict
    the voice and both could contradict the background paragraph the user just
    read. Personas that are not people fared worst: a human portrait for a ship's
    computer is not a safe default, it is simply wrong. This is the single
    authored answer both of them read.

    **Authored, not inferred.** The value is written at authoring time alongside
    the rest of the persona, where a person can see it and correct it. Nothing
    downstream derives presentation from a ``name``, ever: that was the
    stereotyping risk D-29-1 named, and it still holds. What D-29-1 got wrong
    was the remedy. Leaving the image prompt demographic-silent did not avoid a
    demographic choice, it handed the choice to the image model's priors, where
    nobody could see it and nothing could correct it.

    Be honest about what this does and does not buy: the authoring model reads a
    description that contains a name, so a name can still colour the value it
    writes. The gain is that the judgement happens ONCE, in the open, in a field
    that can be edited, rather than twice, invisibly, in two model's priors that
    cannot see each other.

    Attributes:
        form: Whether this persona is a person or not. ``"synthetic"`` covers
            ships' computers, robots, disembodied assistants and anything else
            a portrait of a human face would misrepresent. A synthetic persona
            is never given a generated portrait at all; it is drawn as its own
            generated mark instead.
        presents: The persona's gender presentation, and the only field the
            voice picker reads. ``"unspecified"`` is a real answer and the right
            one whenever the persona's own text does not say: the picker then
            chooses on character alone, exactly as it did before this field
            existed. The vocabulary deliberately matches the normalised voice
            catalogue tags (``persona_voice.tts.types.VoiceGender``) so the
            picker can filter candidates by set membership with no mapping layer
            between the two.
        appearance: Optional prose describing WHO is in the portrait, in the
            persona's own terms, for a ``"human"`` form. Its sibling
            ``PersonaIdentity.visual_style`` describes HOW the portrait is
            rendered: subject versus medium, never both describing the subject.
            Omit it and the crafted prompt stays exactly as silent on appearance
            as it is today. Forbidden on a ``"synthetic"`` form, which has no
            portrait for it to describe.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    form: Literal["human", "synthetic"]
    presents: Literal["feminine", "masculine", "neutral", "unspecified"] = "unspecified"
    appearance: str | None = Field(default=None, max_length=_APPEARANCE_MAX_LENGTH)

    @field_validator("form", "presents", mode="before")
    @classmethod
    def _normalise_enum(cls, value: object) -> object:
        """Accept ``"Human"`` and ``" MASCULINE "`` as the values they plainly are.

        Case and surrounding whitespace carry no meaning here, and the producer
        is a language model: a hard failure on ``"Human"`` costs a repair round
        trip to fix nothing. Anything that is not one of the declared values
        still fails, so the closed set is unchanged.
        """
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("appearance", mode="after")
    @classmethod
    def _appearance_is_not_blank(cls, value: str | None) -> str | None:
        """Reject a blank ``appearance``; ``None`` is how you say nothing.

        ``max_length`` alone admits ``"   "``, which would merge whitespace into
        an image prompt and read as a declared appearance that declares nothing.
        The same whitespace-only hole the avatar crafter's role fallback exists
        to cover.
        """
        if value is not None and not value.strip():
            msg = "appearance must not be blank; omit it instead"
            raise ValueError(msg)
        return value

    @model_validator(mode="after")
    def _appearance_is_human_only(self) -> PersonaPresentation:
        """Forbid ``appearance`` on a synthetic persona.

        A synthetic persona is never given a generated portrait, so appearance
        prose on one is data nothing can ever read. The message is written to be
        actionable because the authoring repair retry feeds it back to the model
        verbatim.
        """
        if self.form == "synthetic" and self.appearance is not None:
            msg = (
                "appearance describes who is in a portrait, and a synthetic persona "
                "has no portrait: remove appearance, or set form: human"
            )
            raise ValueError(msg)
        return self


# The limits of a made hologram. The web reads the same record with the same limits
# (``packages/web/src/lib/hologram/design.ts``): change both or neither.
_Place = Annotated[float, Field(strict=True, ge=-1.5, le=1.5, allow_inf_nan=False)]
_Length = Annotated[float, Field(strict=True, ge=0.005, le=3.0, allow_inf_nan=False)]
_Degrees = Annotated[float, Field(strict=True, ge=-360.0, le=360.0, allow_inf_nan=False)]
_Radius = Annotated[float, Field(strict=True, ge=0.0, le=1.5, allow_inf_nan=False)]


class _HologramRecord(BaseModel):
    """Base of the hologram records: strict, frozen, and dumped without what was not set."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # No return annotation on purpose: with one, pydantic would describe every record as a
    # plain object in the API's schema and the web would lose its types.
    @model_serializer(mode="wrap")
    def _only_what_was_set(self, handler: SerializerFunctionWrapHandler):  # type: ignore[no-untyped-def]  # noqa: ANN202
        """Leave out unset and empty fields, so a stored design stays small."""
        return {
            key: value
            for key, value in handler(self).items()
            if key in self.model_fields_set and value is not None
        }


class HologramPart(_HologramRecord):
    """One simple solid of a made hologram (Spec HG0).

    Attributes:
        shape: What it is. ``lathe`` turns ``profile`` around the upright axis; ``tube``
            runs along ``path``.
        at: Its centre, or for ``lathe`` and ``tube`` where their own zero goes.
        size: Full width, height and depth. Needed except for ``lathe`` and ``tube``.
        turn: Degrees around x, y and z.
        profile: ``lathe`` only: radius and height, from bottom to top.
        path: ``tube`` only: the points it runs through.
        thick: ``tube`` only: its radius.
        glow: How bright it is.
        mirror: Also drawn on the other side, left to right.
        around: How many times it is repeated around the middle.
        move: How it moves, if it does. ``talk`` moves with the persona's voice.
    """

    shape: Literal["ball", "box", "cylinder", "cone", "ring", "lathe", "tube"]
    at: tuple[_Place, _Place, _Place] = (0.0, 0.0, 0.0)
    size: tuple[_Length, _Length, _Length] | None = None
    turn: tuple[_Degrees, _Degrees, _Degrees] | None = None
    profile: tuple[tuple[_Radius, _Place], ...] | None = Field(
        default=None, min_length=2, max_length=16
    )
    path: tuple[tuple[_Place, _Place, _Place], ...] | None = Field(
        default=None, min_length=2, max_length=12
    )
    thick: float | None = Field(default=None, strict=True, ge=0.004, le=0.4, allow_inf_nan=False)
    glow: float = Field(default=1.0, strict=True, ge=0.3, le=2.6, allow_inf_nan=False)
    mirror: bool = Field(default=False, strict=True)
    around: int = Field(default=1, strict=True, ge=1, le=16)
    move: Literal["spin", "sway", "bob", "flap", "pulse", "talk"] | None = None

    @model_validator(mode="after")
    def _fields_fit_the_shape(self) -> HologramPart:
        """Require what the shape is drawn from, and refuse what it cannot use."""
        if self.shape == "lathe" and self.profile is None:
            msg = "a lathe needs a profile"
            raise ValueError(msg)
        if self.shape == "tube" and self.path is None:
            msg = "a tube needs a path"
            raise ValueError(msg)
        if self.shape not in ("lathe", "tube") and self.size is None:
            msg = f"a {self.shape} needs a size"
            raise ValueError(msg)
        if self.shape != "lathe" and self.profile is not None:
            msg = "only a lathe has a profile"
            raise ValueError(msg)
        if self.shape != "tube" and (self.path is not None or self.thick is not None):
            msg = "only a tube has a path and thick"
            raise ValueError(msg)
        return self


class HologramDesign(_HologramRecord):
    """A figure made for one persona, written down as simple parts (Spec HG0).

    Attributes:
        name: What it is, in a few words: ``"an old lighthouse"``.
        parts: The solids it is built from.
    """

    name: str = Field(min_length=1, max_length=60)
    parts: tuple[HologramPart, ...] = Field(min_length=3, max_length=40)

    @field_validator("name", mode="after")
    @classmethod
    def _name_is_not_blank(cls, value: str) -> str:
        """Refuse a name of spaces only."""
        if not value.strip():
            msg = "name must not be blank"
            raise ValueError(msg)
        return value


_FaceNumber = Annotated[float, Field(strict=True, ge=-3.0, le=3.0, allow_inf_nan=False)]


class HologramLook(_HologramRecord):
    """What a ``human`` figure looks like (Spec HG0).

    Someone picks it; it is never worked out from a name, a gender or an origin, and there is
    no way to make one from a photo. The lists only ever grow: stored personas name them.

    Attributes:
        face: 32 numbers that move the points of an average head; 0 is the average.
        hair: The hair style.
        top: What the figure wears.
        shoulders: How broad the shoulders are; 1 is the average.
    """

    face: tuple[_FaceNumber, ...] = Field(min_length=32, max_length=32)
    hair: Literal["bald", "buzz", "short", "swept", "bob", "long", "curls", "bun"]
    top: Literal["round", "roll", "shirt", "hoodie"]
    shoulders: float = Field(default=1.0, strict=True, ge=0.8, le=1.25, allow_inf_nan=False)


class PersonaHologram(_HologramRecord):
    """Which 3D figure stands for this persona (Spec HG0).

    A figure is one from the library we made; ``human``: a person with the
    :class:`HologramLook` someone picked; or ``made``: a :class:`HologramDesign` of simple
    solids a language model wrote from the persona's identity. None can carry a picture, a
    link or a description for a generator, so no real person can be copied through it.
    Like :class:`PersonaPresentation` it is never derived from a name.

    Attributes:
        figure: The library figure's id, ``human`` or ``made``. A figure is only ever added here,
            never renamed or removed: stored personas name it.
        design: The made figure. Needed when ``figure`` is ``made``, refused otherwise.
        look: The human figure. Needed when ``figure`` is ``human``, refused otherwise.
    """

    figure: Literal["person", "robot", "oak", "star", "human", "made"]
    design: HologramDesign | None = None
    look: HologramLook | None = None

    @model_validator(mode="after")
    def _only_a_made_figure_has_a_design(self) -> PersonaHologram:
        """Keep ``figure`` and ``design`` saying the same thing."""
        if self.figure == "made" and self.design is None:
            msg = "a made figure needs a design"
            raise ValueError(msg)
        if self.figure != "made" and self.design is not None:
            msg = "only a made figure has a design"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _only_a_human_has_a_look(self) -> PersonaHologram:
        """Keep ``figure`` and ``look`` saying the same thing."""
        if self.figure == "human" and self.look is None:
            msg = "a human figure needs a look"
            raise ValueError(msg)
        if self.figure != "human" and self.look is not None:
            msg = "only a human figure has a look"
            raise ValueError(msg)
        return self


class PersonaIdentity(BaseModel):
    """Who the persona is. Immutable at runtime; edit the YAML to change.

    Attributes:
        name: Display name (e.g., ``"Astrid"``).
        role: One-line role description.
        background: Multi-line background paragraph. Goes into the system
            prompt verbatim.
        language_default: ISO 639-1 code (``"en"``, ``"nb"``, ...).
        constraints: Hard constraints the persona must honour. Each entry
            is one constraint sentence.
        visual_style: Optional persona-level aesthetic descriptor consumed
            by the Spec 15 image-generation merge (D-15-4). Additive per
            D-01-12 / D-13-X-now — existing personas without the field are
            byte-for-byte unaffected. Merges at generation time, NOT at
            prompt-build time; the runtime prompt builder does not read it.
        voice: Optional per-persona voice — the audible analogue of
            ``visual_style`` (Spec V3, the F1 visual-identity sibling).
            A :class:`CatalogueVoice` resolved at synthesis time by
            ``persona-voice``; additive per D-01-12 — existing personas
            without it are byte-for-byte unaffected (criterion 4). May be
            authored in YAML as a mapping (``{provider: cartesia,
            voice_id: ...}``) or the shorthand string ``"cartesia:<id>"``,
            normalised at load. The runtime prompt builder does not read it.
        voice_by_provider: Optional per-provider voice memory (Spec V14-T5b,
            review finding I1's fix): maps a TTS provider name (e.g.
            ``"cartesia"``, ``"elevenlabs"``) to the ``voice_id`` this persona
            last used under that provider. Populated additively whenever
            ``voice`` is set — auto-pick, the provider-flip auto-remap, or a
            manual re-pick in the editor — so a later flip BACK to a provider
            this persona was already voiced under restores the exact same
            voice instead of a shared default or a fresh pick (lossless,
            bidirectional migration). Additive per D-01-12 — existing
            personas without it are byte-for-byte unaffected; ``None`` and
            ``{}`` are both "no memory yet". The runtime prompt builder does
            not read it.
        presentation: Optional :class:`PersonaPresentation` (R9-155): the one
            authored answer to "how does this persona show up", read by BOTH
            the avatar prompt crafter and the voice picker so the two can no
            longer contradict each other. Additive per D-01-12, and ``None``
            is a third state meaning "not stated", NOT a default of human:
            every persona authored before this field existed keeps exactly the
            behaviour it has today, because a default here would be the very
            guess this field exists to remove. The runtime prompt builder does
            not read it.
        hologram: Optional :class:`PersonaHologram` (Spec HG0): the 3D figure the
            client draws. Additive per D-01-12; ``None`` means nobody has chosen, and
            the client then picks a neutral one. The runtime prompt builder does not
            read it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    role: str = Field(min_length=1)
    background: str = Field(min_length=1)
    language_default: str = "en"
    constraints: list[str] = Field(default_factory=list)
    visual_style: str | None = None
    voice: VoiceSpec | None = None
    voice_by_provider: dict[str, str] | None = None
    presentation: PersonaPresentation | None = None
    hologram: PersonaHologram | None = None

    @field_validator("voice", mode="before")
    @classmethod
    def _normalise_voice(cls, value: object) -> object:
        """Accept the ``"provider:voice_id"`` shorthand for ``voice``.

        Parses the string form at the boundary into a
        :class:`CatalogueVoice` mapping (the ``kind`` defaults to
        ``"catalogue"``); mappings and instances pass through unchanged.
        Never passes a raw string inward (D-V3-X-voice-schema-shape).
        """
        if isinstance(value, str):
            provider, sep, voice_id = value.partition(":")
            if not sep or not provider.strip() or not voice_id.strip():
                raise ValueError(f"voice string must be 'provider:voice_id', got {value!r}")
            return {"provider": provider.strip(), "voice_id": voice_id.strip()}
        return value


class SelfFact(BaseModel):
    """A fact the persona holds about itself.

    Confidence is bounded to ``[0, 1]``. The store enforces the persona_self
    write threshold (D-01-5) against this value.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    fact: str = Field(min_length=1)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)


class WorldviewClaim(BaseModel):
    """A claim the persona holds about the world.

    The store enforces that persona_self writes always set ``epistemic`` —
    the default of ``"belief"`` covers author-time writes via the YAML.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    claim: str = Field(min_length=1)
    domain: str = ""
    epistemic: Literal["fact", "belief", "hypothesis", "contested"] = "belief"
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)
    valid_time: str = "always"


class EpisodicEntry(BaseModel):
    """A pre-loaded episodic memory (rare — episodic is usually runtime-written)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    content: str = Field(min_length=1)
    created_at: datetime
    importance: float = Field(default=0.5, ge=0.0, le=1.0)

    @field_validator("created_at", mode="after")
    @classmethod
    def _created_at_must_be_tz_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            msg = "naive datetime not allowed on EpisodicEntry.created_at"
            raise ValueError(msg)
        return value


class ModelScoringWeights(BaseModel):
    """Per-axis weights for the Spec 23 model-within-tier scorer (D-23-1).

    Weights need NOT sum to 1 — the scorer's weighted sum is relative, so any
    non-negative vector is valid (an all-zero vector defers entirely to the
    deterministic tie-break). Defaults mirror Spec 18's ``text_default`` profile
    (D-23-1): quality-led, cost second, latency light. Capability-fit is NOT a
    weight here — it is a hard pre-gate in the scorer
    (D-23-X-capability-filter-layering).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    cost: float = Field(default=0.40, ge=0.0)
    quality: float = Field(default=0.50, ge=0.0)
    latency: float = Field(default=0.10, ge=0.0)


class IntelligentRoutingConfig(BaseModel):
    """Opt-in metadata-driven model selection within a tier (Spec 23 §2.2; D-23-10).

    Additive + opt-in (D-23-9 / D-23-10): personas without a ``routing.intelligent``
    block load with ``enabled=False`` and route exactly as v0.1 (criterion 11).
    When ``enabled``, the :class:`IntelligentRouter` scores the chosen tier's
    candidate models and picks the best; on a metadata miss it degrades to the
    rule-based slot-0 selection when ``fallback_to_rule_based_on_miss`` (criterion
    9).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: bool = False
    weights: ModelScoringWeights = Field(default_factory=ModelScoringWeights)
    fallback_to_rule_based_on_miss: bool = True


class RoutingBudgetConfig(BaseModel):
    """Optional per-persona spend caps (Spec 23 §2.4; D-23-7).

    Each cap is ``None`` by default (opt-in). The per-turn cap is HARD
    (:class:`~persona.backends.errors.BudgetExceededError` when no model fits);
    the per-session and per-day caps are SOFT (re-weight scoring toward cost as
    spend approaches them). The running session/day tally is owned by the runtime
    turn loop, not the schema.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_cents_per_turn: float | None = Field(default=None, ge=0.0)
    max_cents_per_session: float | None = Field(default=None, ge=0.0)
    max_cents_per_day: float | None = Field(default=None, ge=0.0)


class RoutingConfig(BaseModel):
    """Per-persona overrides for the runtime router (spec 05 + Spec 23).

    Spec 23 adds the additive optional ``intelligent`` and ``budget`` blocks
    (D-23-9: NO ``schema_version`` bump — the D-01-12 / ``visual_style`` /
    ``autonomy`` additive-optional precedent). Personas authored before Spec 23
    omit both and load byte-identically (criterion 11).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    tier_for_generation: Literal["frontier", "mid", "small", "auto"] = "auto"
    tier_for_tools: Literal["frontier", "mid", "small", "auto"] = "small"
    intelligent: IntelligentRoutingConfig = Field(default_factory=IntelligentRoutingConfig)
    budget: RoutingBudgetConfig = Field(default_factory=RoutingBudgetConfig)
    #: Spec M1 — the user's chosen OpenRouter model id for THIS persona ("one model +
    #: auto-tier fallback"). ``None`` (the default, and the pre-M1 shape) ⇒ the tier
    #: system routes exactly as before; set ⇒ the loop prefers it when capable and
    #: falls back to the tier chain on error (additive-optional, the D-23-9 precedent —
    #: NO schema_version bump).
    preferred_model: str | None = Field(default=None, min_length=1)

    @field_validator("preferred_model")
    @classmethod
    def _preferred_model_not_blank(cls, v: str | None) -> str | None:
        if v is not None and not v.strip():
            msg = "preferred_model must be a non-empty model id or None"
            raise ValueError(msg)
        return v


class EmbeddingConfig(BaseModel):
    """Embedder identity baked into the persona schema.

    Recording the embedder in the persona means a mismatch between the
    embedder used at index time and at query time is impossible by accident.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    model: str = "bge-small-en-v1.5"
    dim: int = Field(default=384, gt=0)


class Persona(BaseModel):
    """A v1.0 persona document.

    See spec 01 §4.1. Constructed in two paths:
    - From a YAML file via :meth:`from_yaml` (the common case).
    - Directly via ``Persona(...)`` in tests.

    Attributes:
        persona_id: Stable identifier. Derived from the YAML filename's stem
            via :meth:`from_yaml` when absent from the document.
        schema_version: Must match a value in
            :data:`SUPPORTED_SCHEMA_VERSIONS`; older/newer versions raise
            :class:`SchemaVersionMismatchError` at load time.
        owner_id: Set at runtime by the hosted API; absent in author-time YAMLs.
        visibility: ``private`` for v0.1; ``unlisted``/``public`` are
            reserved for the post-September registry.
        identity: Required.
        self_facts: List of author-time self-facts. May be empty.
        worldview: List of author-time worldview claims. May be empty.
        episodic: Pre-loaded episodic memories. Empty in the common case
            because episodic grows at runtime.
        tools: Allow-list of tool names (spec 03 enforces).
        skills: List of declared skill pack names (spec 04 binds).
        routing: Per-persona router overrides.
        embedding: Embedder identity.
        autonomy: Author-time default for the proactive-autonomy preference
            (spec 21 §2, D-21-1). One of ``"cautious"`` (default — asks
            frequently, confirms more), ``"balanced"``, or ``"decisive"``
            (asks rarely, proceeds on assumptions). Additive per the D-01-12 /
            ``visual_style`` precedent: personas authored before spec 21 omit
            the field and load as ``"cautious"`` byte-for-byte unaffected.
            This is the *author-time default only* — the runtime-effective
            value is resolved at load time by overlaying any ``persona_self``
            self_facts head version under ``logical_id="autonomy"`` (D-21-8 /
            D-21-11). Autonomy is NOT identity: it is mutable at runtime via
            the versioned-append-only learner, unlike :class:`PersonaIdentity`.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    persona_id: str | None = None
    schema_version: str = "1.0"
    owner_id: str | None = None
    visibility: Literal["private", "unlisted", "public"] = "private"

    identity: PersonaIdentity
    self_facts: list[SelfFact] = Field(default_factory=list)
    worldview: list[WorldviewClaim] = Field(default_factory=list)
    episodic: list[EpisodicEntry] = Field(default_factory=list)

    tools: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    routing: RoutingConfig = Field(default_factory=RoutingConfig)
    embedding: EmbeddingConfig = Field(default_factory=EmbeddingConfig)
    autonomy: Literal["cautious", "balanced", "decisive"] = "cautious"

    @field_validator("schema_version", mode="after")
    @classmethod
    def _schema_version_supported(cls, value: str) -> str:
        if value not in SUPPORTED_SCHEMA_VERSIONS:
            supported = ", ".join(sorted(SUPPORTED_SCHEMA_VERSIONS))
            msg = (
                f"unsupported schema_version {value!r}; this build supports "
                f"{{{supported}}}. See migrations in docs/specs/ for upgrade paths."
            )
            raise ValueError(msg)
        return value

    @classmethod
    def from_yaml(cls, path: Path) -> Persona:
        """Load and validate a v1.0 persona YAML.

        ``persona_id`` is derived from ``path.stem`` when the YAML omits it.
        If the YAML declares its own ``persona_id``, the YAML wins (explicit
        beats implicit).

        Args:
            path: Path to a YAML file on disk.

        Returns:
            A validated, frozen :class:`Persona` instance.

        Raises:
            PersonaNotFoundError: ``path`` does not exist or is not a file.
            PersonaError: The file is not valid YAML.
            SchemaVersionMismatchError: ``schema_version`` is unsupported.
            pydantic.ValidationError: The YAML's shape does not match the
                schema. Bubbles up unchanged — Pydantic's error formatting
                is excellent and gives the user the path-into-the-document.
        """
        if not path.exists():
            raise PersonaNotFoundError(
                "persona YAML not found",
                context={"path": str(path)},
            )
        if not path.is_file():
            raise PersonaNotFoundError(
                "expected a file, not a directory",
                context={"path": str(path)},
            )
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except YAMLError as exc:
            raise PersonaError(
                "invalid YAML",
                context={"path": str(path), "reason": str(exc)[:120]},
            ) from exc
        if not isinstance(raw, dict):
            raise PersonaError(
                "persona YAML must be a mapping at the top level",
                context={"path": str(path), "actual_type": type(raw).__name__},
            )
        # Auto-derive persona_id from filename when absent. We do this *before*
        # construction because the model is frozen.
        if "persona_id" not in raw or raw["persona_id"] is None:
            raw["persona_id"] = path.stem
        try:
            return cls.model_validate(raw)
        except ValidationError as exc:
            # Special-case the schema_version mismatch so callers get a
            # specific domain exception instead of a generic ValidationError.
            for err in exc.errors():
                if err["loc"] == ("schema_version",) and "unsupported" in str(err.get("msg", "")):
                    raise SchemaVersionMismatchError(
                        str(err["msg"]),
                        context={"path": str(path)},
                    ) from exc
            raise
