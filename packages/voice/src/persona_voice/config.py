"""Settings for the persona-voice service (spec V1 T04).

All knobs land here via environment variables — twelve-factor discipline (per
the spec 08 ``APIConfig`` precedent). Secrets are :class:`pydantic.SecretStr`
so they never leak into ``repr()`` or logs by accident.

The JWT verifier fields (``jwt_secret`` / ``jwt_public_key`` / ``jwt_algorithms``
/ ``jwt_audience``) match the same names ``APIConfig`` exposes, so the same
``persona.auth.jwt_verifier.make_jwt_verifier`` (D-V1-X-jwt-verifier-extraction)
consumes either settings class via the structural ``JwtVerifierConfig`` Protocol.
This is the seam that lets persona-api and persona-voice share the auth surface
without persona-voice taking a persona-api dependency.
"""

from __future__ import annotations

from persona_runtime.graph_voice import DEFAULT_GRAPH_QUERY_WORKERS
from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

__all__ = ["VoiceConfig"]


class VoiceConfig(BaseSettings):
    """Environment-driven settings for the persona-voice service."""

    model_config = SettingsConfigDict(
        env_prefix="PERSONA_VOICE_",
        env_file=None,
        case_sensitive=False,
        extra="ignore",
        # So an explicit ``VoiceConfig(edition=...)`` kwarg (the field name) is
        # honored alongside the ``PERSONA_EDITION`` validation_alias (Spec 33).
        populate_by_name=True,
    )

    # --- Open-core edition (Spec 33, D-33-X-voice-edition) ---
    # Reads the SAME ``PERSONA_EDITION`` var as persona-api / persona-web (no
    # prefix). ``community`` (default): no-auth local voice — no JWT, a fixed
    # local owner, no credit metering. ``cloud``: verify the Clerk JWT + persona
    # ownership + credits (today's behavior, unchanged). persona-voice is MIT and
    # cannot import persona-api's ``Edition`` enum (the import-direction contract
    # forbids it), so the flag lives here as a plain string.
    edition: str = Field(default="community", validation_alias="PERSONA_EDITION")
    community_owner_id: str = Field(default="local-owner")
    community_owner_email: str = Field(default="local@localhost")

    # --- R7 denial-of-wallet guard (R7-D-6) ---
    # The SAME unprefixed ``CREDITS_MAX_PER_DAY`` the api reads, and the same default, so one
    # knob answers for both halves of the product. A voice-only name would let a user's cap
    # differ depending on which surface they happened to be on.
    #
    # Voice built its ledger with no cap at all until 2026-09-19, so R7 was absent on the
    # surface that spends fastest: a live call meters STT, TTS, the model and LiveKit
    # transport every turn, and nothing but the wallet itself bounded a day of them.
    credits_max_per_day: int = Field(default=10_000, ge=0, validation_alias="CREDITS_MAX_PER_DAY")

    # --- R9-202 per-call billable ceiling ---
    # The most minutes ONE call can ever be billed for, whatever the clock says.
    # The primary fix bills the conversation rather than the session object's
    # lifetime; this is the belt to that brace, and it is what makes the next
    # lifecycle bug cost cents instead of a wallet. It bounds the CHARGE only:
    # the call itself is never cut short by it, and the record still stores the
    # measured duration. A call that hits it is logged by call id.
    #
    # Two hours by default: longer than any real call we have seen, short enough
    # that a stuck session costs a couple of dollars. ``0`` disables the ceiling.
    max_billable_call_minutes: int = Field(default=120, ge=0)

    # --- R9-204 call lifetime ---
    # When the last human leaves, the agent waits this many seconds for them to come
    # back (a page reload, an app restart) before it ends the call; a rejoin inside
    # the window cancels the end. The window is not billed: the bill already stops
    # at the departure (R9-202).
    caller_left_grace_s: float = Field(default=60.0, gt=0.0)
    # A call whose caller never joins (a closed tab, a denied microphone) ends after
    # this many seconds; a caller joining inside the window cancels it. LiveKit's
    # empty_timeout cannot do it: the agent is in the room, so it is never empty.
    caller_never_joined_s: float = Field(default=300.0, gt=0.0)
    # The longest one call may run, the backstop for a call nobody ends. At the limit
    # the persona says one fixed goodbye if anyone is there and the call ends. Two
    # hours, the same as the billing ceiling above, so a call is never billed for
    # time it could not have. Not disabled by 0: a backstop that can be switched off
    # is how a room came to live sixteen days.
    max_call_minutes: int = Field(default=120, gt=0)

    # --- Voice graph query pool (R9-323) ---
    # Workers in the small pool the per-turn graph query runs on, kept apart from
    # the default executor so it never queues ahead of the turn's store read. A
    # query not ready by prompt assembly is dropped and, if still queued,
    # cancelled; the first late drop in a process is logged at warning, then at
    # most one INFO report a minute with the late share. Raise this only if the
    # late share stays high with a healthy graph backend. The default is the
    # runtime pool's own (R9-324), so the two cannot drift apart.
    graph_query_workers: int = Field(default=DEFAULT_GRAPH_QUERY_WORKERS, ge=1, le=64)

    @property
    def is_cloud(self) -> bool:
        """Whether this process runs the commercial cloud edition."""
        return self.edition.strip().lower() == "cloud"

    @property
    def effective_daily_cap(self) -> int:
        """The per-user, per-UTC-day credit cap this process enforces; ``0`` is uncapped.

        Mirrors the api's edition factory (``build_credits_policy``): cloud enforces the
        configured cap, community is uncapped because a self-host install is single-owner and
        has no denial-of-wallet surface to guard.
        """
        return self.credits_max_per_day if self.voice_credit_cutoff_armed else 0

    @property
    def voice_credit_cutoff_armed(self) -> bool:
        """Whether a voice call may be refused or ended for want of credit (R9-132).

        The ONE place the voice credit cutoff is decided. True on cloud, where a caller
        can top up and the paywall resolves an empty wallet. False on community, which
        has no Stripe, no top-up and no paywall: there a cutoff is a dead end, so a
        self-hosted call is never refused at start, never ended mid-call and never
        capped by the daily spend cap. Metering is NOT gated here: community still
        writes its per-turn usage rows, which feed the local cost display.

        Every voice cutoff path reads this, never ``is_cloud`` directly: the token
        pre-flight (``http.app._require_credits``), the mid-call exhaustion cutoff
        (``agent.runner._arm_voice_credit_cutoff``) and the daily cap
        (:attr:`effective_daily_cap`, whose refusal takes the same cutoff).
        """
        return self.is_cloud

    # --- LiveKit substrate (D-V1-1 branch (A), D-V1-X-livekit-server-deployment) ---
    # `LIVEKIT_URL` is the WebSocket URL the client uses to connect to the
    # LiveKit Server (ws:// for self-hosted; wss:// for production). The
    # server-side AccessToken JWTs are signed with `LIVEKIT_API_SECRET` and
    # consumed by the same self-hosted LiveKit Server, so the secret never
    # leaves the deployment.
    livekit_url: str = Field(default="ws://localhost:7880")
    livekit_api_key: SecretStr = Field(default=SecretStr(""))
    livekit_api_secret: SecretStr = Field(default=SecretStr(""))
    # Access-token TTL. The LiveKit Server re-checks expiry on every connection
    # event — including a reconnect/resume after a network blip — so the token
    # must outlive the WHOLE call, not just the join. 10 min was too short: a
    # call that ran (or a tab that resumed) past it failed to reconnect with
    # "token is expired". Default to 1h to cover a real conversation while
    # staying room-scoped + bounded; a deployment can raise/lower it via
    # ``PERSONA_VOICE_LIVEKIT_TOKEN_TTL_S``. (For arbitrarily long calls the full
    # fix is client-side token refresh; this default covers realistic lengths.)
    livekit_token_ttl_s: int = Field(default=3600)

    # --- JWT verification (matches the JwtVerifierConfig Protocol shape) ---
    # Identical surface to `APIConfig`'s JWT fields so the same
    # `make_jwt_verifier` from persona-core consumes either via structural
    # typing (D-V1-X-jwt-verifier-extraction).
    jwt_secret: SecretStr | None = Field(default=None)
    jwt_public_key: SecretStr | None = Field(default=None)
    jwt_algorithms: str = Field(default="HS256")
    jwt_audience: str | None = Field(default=None)

    # --- Database (RLS-scoped persona-core direct access per D-V1-4) ---
    # Same persona_app non-superuser role as persona-api (D-07-5); RLS scopes
    # every connection via the request-scoped contextvar.
    database_url: str = Field(default="")

    # --- Audit sink (R9-188) ---
    # Where the voice runtime's durable records land: every typed-store write a
    # spoken turn makes, the session lifecycle record, and the per-turn VoiceLog
    # latency rows. The pair mirrors the api's PERSONA_API_AUDIT_BACKEND /
    # PERSONA_API_AUDIT_ROOT; the voice service reads its own copy because it is
    # its own process with its own deployment, and being MIT it cannot read
    # APIConfig.
    #
    # ``audit_backend``: "jsonl" (default: the per-persona files under
    # ``audit_root``, the community posture) or "postgres" (the shared
    # ``store_audit_events`` table, written on the call's own RLS engine, the same
    # rows the api writes). "postgres" with no database handle degrades to JSONL,
    # exactly as the api's factory does.
    #
    # ``audit_root``: the JSONL directory. EMPTY (the default) resolves to the
    # system temp dir, which is swept, so a cloud deployment that leaves it empty
    # while the backend resolves to JSONL fails at boot rather than writing
    # records nobody will ever read (``persona_voice.agent.audit_sink``). Set it
    # to a path on a persistent volume, or select the postgres backend.
    audit_backend: str = Field(default="jsonl")
    audit_root: str = Field(default="")

    # --- CORS (browser → voice service is cross-origin, like persona-api) ---
    # The web app (default :3000) calls POST /v1/voice/token + GET /v1/voices
    # directly from the browser. Bearer auth (no cookies). Empty disables CORS.
    # Read from PERSONA_VOICE_CORS_ORIGINS (comma-separated).
    cors_origins: str = Field(default="http://localhost:3000")

    # --- Dev agent worker (spec V6 A0, D-V6-X-agent-worker) ---
    # When true, ``POST /v1/voice/token`` ALSO launches an in-process agent
    # session that joins the call's Room and becomes the persona on the call
    # (the dev/operator-pass-grade composition-root runner). Default FALSE —
    # production worker-ops are a separate forward-item, and existing token-only
    # deployments + tests are unaffected. Requires ``database_url`` +
    # ``livekit_api_*`` + the provider keys (PERSONA_STT_*/PERSONA_TTS_*/tiers).
    agent_inprocess: bool = Field(default=False)

    # --- Voice graph memory (Spec V13, V13-D-6 kill-switch) ---
    # Gates whether the K4-gated graph store is composed into the voice runner.
    # ``False`` (default): the runner composes no graph store ⇒ ``VoiceTurnContext``
    # keeps ``graph_retrieval``/``graph_surfacing_guidance`` ``None`` ⇒ the byte-
    # identical graph-OFF turn (today's behaviour). ``True``: compose the graph
    # store + the K4-gated retrieval (allowlist subtraction + recent-window lift +
    # surfacing + recency, mirrored from chat). Ship OFF; flip ON in-env only after
    # the R4 operator pass ratifies latency (by ear) + spoken care. This switch
    # governs the READ/surfacing path ONLY — episodic parity + accumulation carry no
    # spoken-surfacing risk and are not gated by it.
    graph_memory_enabled: bool = Field(default=False)

    # --- Voice task origination / delegation (Spec A9, A9-D-1) ---
    # Gates whether the A9 origination gate is composed into the voice runner. ``False``
    # (default): the runner wires no gate ⇒ ``VoiceTurnContext.origination_gate`` stays
    # ``None`` ⇒ a **byte-identical** voice turn (a spoken task/schedule ask is handled as
    # ordinary conversation, today's behaviour). ``True``: compose the gate (the A4 recognizer
    # + VOICE echo/confirm) behind the cheap cue regex; a recognized ask is echoed + confirmed
    # for the ear and DELEGATED to the chat pipeline (voice never executes with the mid model —
    # A9-D-5/D-7). Ship OFF; flip ON in-env only after the T11 real-transition proof + operator
    # pass. The delegation crossing (T4) + hand-back (T6) are the execution half behind this.
    delegation_enabled: bool = Field(default=False)

    # --- Greet-first turn-0 bounds (Spec 32 A3, D-32-X-degrade-timeout-env-config) ---
    # The ring degrade ladder, env-tunable per the config-via-env standard.
    # ``greet_warmup_timeout_s`` caps how long turn 0 waits on the embedder warm-up
    # before proceeding (the ring covers the rest); ``greet_timeout_s`` caps how
    # long the call may ring with no greeting audio before degrading to the user's
    # floor (never ring forever, D-32-3). Defaults are the researched ladder.
    greet_warmup_timeout_s: float = Field(default=10.0, gt=0.0)
    greet_timeout_s: float = Field(default=30.0, gt=0.0)
    # --- Per-turn liveness bound (R9-124) ---
    # A user turn must put its FIRST audio on the rail within this many seconds of the
    # turn-end decision. Past it the generation is cancelled, the stall is logged with
    # its diagnostics, a short spoken apology plays, and the floor returns to the user.
    # Without it a hung provider held the turn for the 60s request timeout, twice, in
    # silence: no audio, no log, no bill, and the UI read LISTENING throughout. Turn 0
    # keeps its own greet_timeout_s. Sized above a slow but healthy first token (2 to
    # 6s) and below the point where a person decides the call is dead.
    turn_first_audio_timeout_s: float = Field(default=20.0, gt=0.0)

    @field_validator("jwt_algorithms", mode="before")
    @classmethod
    def _normalise_algorithms(cls, v: object) -> str:
        """Allow ``PERSONA_VOICE_JWT_ALGORITHMS=HS256,RS256`` env-var form."""
        if v is None:
            return "HS256"
        return str(v)

    @property
    def jwt_algorithms_list(self) -> list[str]:
        """Computed list form consumed by ``make_jwt_verifier``."""
        return [a.strip() for a in self.jwt_algorithms.split(",") if a.strip()]

    @property
    def cors_origins_list(self) -> list[str]:
        """The CORS-allowed origins as a list (empty disables CORS)."""
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]
