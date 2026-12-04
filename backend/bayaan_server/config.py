"""Application configuration.

BAYAAN_MASTER_SPEC.md rules implemented here:
- §185 No Magic Values: every threshold lives in typed settings, never inline.
- §184 No Silent Assumptions: every external dependency (DB, providers,
  audio device) is an explicit, validated setting - never a hardcoded guess.
- §0 rule 4: provider selection is configuration, not business logic.
"""

from __future__ import annotations

import enum

import logging
from functools import lru_cache
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

# D-0 (Phase 0): the directory that owns the default SQLite file. This module is
# ``backend/bayaan_server/config.py``, so ``parents[1]`` is ``backend/``.
_BACKEND_DIR = Path(__file__).resolve().parents[1]


def _anchor_sqlite_url(url: str) -> str:
    """Anchor a *relative* SQLite file path to the backend directory.

    ``sqlite+aiosqlite:///./bayaan_dev.db`` and friends become absolute paths
    under ``backend/`` so the same database opens from any working directory.
    Absolute paths (``/...``, ``C:/...``), ``:memory:`` and non-SQLite URLs are
    returned unchanged. See ``DatabaseSettings._anchor_relative_sqlite_path``.
    """
    scheme, sep, rest = url.partition(":///")
    if not sep or not scheme.startswith("sqlite") or not rest:
        return url
    if rest.startswith("/") or rest.startswith(":memory:"):
        return url  # absolute POSIX path or in-memory database
    if ":" in rest.split("/", 1)[0]:
        return url  # Windows drive path (e.g. C:/data/bayaan.db) is absolute
    resolved = (_BACKEND_DIR / rest).resolve()
    return f"{scheme}:///{resolved.as_posix()}"


class ConfidenceWeights(BaseSettings):
    """Weights for composite confidence (§167).

    overall_confidence = weighted_function(
        asr_confidence,
        alignment_confidence,
        translation_confidence,
        validation_score,
    )
    """

    asr: float = Field(default=0.25, ge=0.0, le=1.0)
    alignment: float = Field(default=0.25, ge=0.0, le=1.0)
    translation: float = Field(default=0.35, ge=0.0, le=1.0)
    validation: float = Field(default=0.15, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _weights_sum_to_one(self) -> "ConfidenceWeights":
        # §167: weights must define a proper weighted average.
        total = self.asr + self.alignment + self.translation + self.validation
        if abs(total - 1.0) > 1e-6:
            raise ValueError(
                f"Confidence weights must sum to 1.0 (got {total:.6f})"
            )
        return self


class VerificationProfile(str, enum.Enum):
    """The enumerated content-verification profiles (A-03, ADR-0022).

    A profile is the *only* way the required-active-signals number can change, and it
    carries the number with it: ``SafetySettings._profile_owns_the_number`` derives the
    number from the profile, so an environment variable cannot set it on its own.

    ``FULL`` — the D-5 default: three of the four enabled signals, coverage measured
    against *every* enabled signal (the pre-A-03 behaviour, unchanged).

    ``GENERAL_SPEECH_WITHOUT_MT_SCORE`` — general speech on a deployment whose translation
    adapter declares **no** confidence (the OpenAI-compatible ASR/MT APIs never do). Two
    signals are required, and coverage is measured against the required set, because "the
    aligner and the MT engine do not exist for this deployment" must not be scored as
    verification the operator failed to supply. It expires the day an adapter reports a
    real translation confidence (ADR-0022).
    """

    FULL = "full_verification"
    GENERAL_SPEECH_WITHOUT_MT_SCORE = "general_speech_without_mt_score"


#: profile -> (required_active_signals, coverage_measured_over_the_required_set).
#: Enumerated here, next to the settings, so the pair cannot drift apart.
PROFILE_POLICY: dict[VerificationProfile, tuple[int, bool]] = {
    VerificationProfile.FULL: (3, False),
    VerificationProfile.GENERAL_SPEECH_WITHOUT_MT_SCORE: (2, True),
}


class SafetySettings(BaseSettings):
    """Safety thresholds (§166-§168).

    Safety blockers are never overridden by an overall average (§167):
    any per-signal breach below forces BLOCK regardless of overall score.

    Signals whose engines do not exist yet (alignment -> Phase 4 §193,
    validators -> Phase 4) are disabled via flags instead of being faked
    with silent zero scores; disabled signals are excluded from the
    composite and from threshold enforcement.
    """

    asr_min_confidence: float = Field(default=0.60, ge=0.0, le=1.0)
    alignment_min_confidence: float = Field(default=0.70, ge=0.0, le=1.0)
    translation_min_confidence: float = Field(default=0.70, ge=0.0, le=1.0)
    tts_min_confidence: float = Field(default=0.90, ge=0.0, le=1.0)
    # Composite threshold (§167): below it the output becomes FALLBACK,
    # never an automatic broadcast (§0 rule 5).
    overall_min_confidence: float = Field(default=0.75, ge=0.0, le=1.0)
    weights: ConfidenceWeights = Field(default_factory=ConfidenceWeights)

    alignment_enabled: bool = True  # §77 aligner engine lands in Phase 4 (§193)
    validation_enabled: bool = True  # §79 validator chain lands in Phase 4 (§193)

    # D-5 (Phase 0): coverage-aware verification. ``min_active_signals`` is the
    # number of enabled signals a machine-translated line must carry before it
    # can ALLOW (0 disables the requirement); it is clamped to the number of
    # signals the deployment actually enables, so a room with validation off
    # requires two, not three. ``coverage_factor_floor`` scales the composite
    # from that floor (one active signal) up to 1.0 (all enabled signals), so
    # absence is no longer cheaper than a mediocre present signal.
    min_active_signals: int = Field(default=3, ge=0, le=4)
    coverage_factor_floor: float = Field(default=0.85, ge=0.0, le=1.0)

    #: A-03 / ADR-0022: the enumerated content-verification profile. It is the ONLY way
    #: the required-signal count changes, and it carries the number with it — the
    #: validator below derives ``min_active_signals`` from the profile, so a lone
    #: ``BAYAAN_SAFETY__MIN_ACTIVE_SIGNALS=2`` cannot lower the requirement.
    verification_profile: VerificationProfile = Field(
        default=VerificationProfile.FULL,
        description=(
            "The enumerated content-verification profile (ADR-0022). It carries the "
            "required-active-signals count: full_verification requires 3, "
            "general_speech_without_mt_score requires 2 for a score-less provider. "
            "Select the profile, not the number."
        ),
    )

    tts_enabled: bool = False  # §201 text-first; TTS locked by default (§174)
    fallback_show_arabic: bool = True  # §92: fallback instead of guessing

    @model_validator(mode="after")
    def _profile_owns_the_number(self) -> "SafetySettings":
        """A-03: bind the number to the profile, atomically.

        The pair must move together: the profile decides how many signals a line needs
        and whether coverage is measured over the required set (see
        ``domain.safety.PROFILE_POLICY``). An environment value that disagrees with the
        selected profile is **refused** rather than silently honoured, because silently
        honouring it would let ``BAYAAN_SAFETY__MIN_ACTIVE_SIGNALS=2`` lower a safety
        requirement without an auditable decision (ADR-0022 is the audit).
        """
        policy = PROFILE_POLICY[self.verification_profile]
        derived = policy[0]
        # ``model_fields_set`` is what the *sources* provided (env, dotenv, kwargs); a
        # field that is absent was not chosen by anyone. That distinction is the whole
        # atomicity rule:
        #   * profile chosen, number not chosen  -> the profile CARRIES the number;
        #   * number chosen, profile not chosen  -> refused (a lone env var cannot lower
        #     a safety requirement);
        #   * both chosen, consistent            -> accepted;
        #   * both chosen, inconsistent          -> refused.
        number_was_chosen = "min_active_signals" in self.model_fields_set
        if not number_was_chosen:
            object.__setattr__(self, "min_active_signals", derived)
        elif self.min_active_signals == 0 and self.verification_profile is (
            VerificationProfile.FULL
        ):
            # A-03b (F-A03-03): 0 stays the documented off switch — but ONLY under the
            # full profile, where it is a deliberate, visible decision to disable D-5 on a
            # deployment that already requires full verification. Under a NAMED profile it
            # is refused below, because the profile exists precisely to *replace* the
            # requirement with a smaller one; allowing 0 there would let the same lone
            # environment variable delete the rule that the profile was audited for.
            pass
        elif self.min_active_signals == 0:
            raise ValueError(
                "min_active_signals=0 is refused under a named verification profile: "
                f"profile {self.verification_profile.value!r} exists to set the "
                "requirement, not to remove it, and 0 would disable the D-5 coverage rule "
                "with no auditable decision. Use the full profile if the deployment "
                "genuinely runs with D-5 disabled (ADR-0022 §7.1)."
            )
        elif self.min_active_signals != derived:
            raise ValueError(
                "verification_profile and min_active_signals must move together: "
                f"profile {self.verification_profile.value!r} requires "
                f"min_active_signals={derived}, got {self.min_active_signals}. "
                "Select the profile by name (BAYAAN_SAFETY__VERIFICATION_PROFILE=...) "
                "and let it carry the number; setting the number on its own is refused "
                "(ADR-0022)."
            )
        return self


class TtsSettings(BaseSettings):
    """TTS output settings (§88, §194 Phase 5, §201 text-first).

    TTS is locked OFF by default (§201): the first release is
    ``ASR -> safe translation -> live captions``. When enabled, every spoken
    segment must still pass the §80 gate - a low-confidence or unsafe
    translation never becomes audio (§0 rule 5).

    The queue is bounded (§149: never infinite) and drops audio that has gone
    stale (§80 ``MAX_TTS_STALENESS``): speaking an old line after the imam has
    moved on is worse than silence, so a stale job is discarded, not played.

    The master on/off switch is ``SafetySettings.tts_enabled`` (single switch,
    used by preflight); this block holds the operational tuning only.
    """

    max_staleness_ms: int = Field(default=8000, ge=0)  # §88 / §80
    queue_maxsize: int = Field(default=32, ge=1)  # §149 bounded queue
    sample_rate: int = Field(default=24000, ge=8000, le=96000)
    # Cap synthesized length so one utterance cannot monopolize playback
    # (§185: no magic value - configurable, heuristic lives in the mock).
    max_audio_seconds: float = Field(default=12.0, gt=0.0)
    # §80/§166: real MT providers (ollama / ollama_cloud / libre) emit NO
    # confidence score (§0 rule 8: never fabricate one), which the §80 gate
    # otherwise treats as not-speakable. This flag is the explicit operator
    # opt-in: when False, a MISSING provider confidence no longer blocks TTS
    # (the other §80 rules - safety ALLOW, validation ALLOW, sacred-text
    # reference, freshness, non-empty text - still apply; and a NUMERIC
    # confidence below tts_min_confidence is ALWAYS refused regardless).
    # Default True keeps the strict behaviour for providers that cannot score.
    require_translation_confidence: bool = Field(default=True)


class FailoverSettings(BaseSettings):
    """Resilience tuning (§54 circuit breaker, §87 failover, §111 watchdog).

    Every budget/threshold is explicit configuration (§185) - the failover
    layer never hardcodes a timeout or a retry count. §54: a provider's
    circuit opens after ``failure_threshold`` consecutive failures, stays OPEN
    for ``cooldown_ms``, probes HALF_OPEN, and re-opens on a failed probe -
    retries are bounded, never indefinite.
    """

    request_timeout_ms: int = Field(default=10_000, ge=100)   # primary call budget (§87 task.timeout)
    fallback_timeout_ms: int = Field(default=4_000, ge=100)   # §87 short_timeout for fallbacks
    # §63/§87: LLM translation (Ollama) needs a larger budget than ASR/TTS -
    # cold model load alone is ~10-15s. Per-capability budgets keep ASR/TTS
    # tight while letting the translation chain use its own timeouts (§185).
    #
    # R6: these two were DEAD configuration until R6 — declared, documented, and
    # read by nothing (the runner used ``request_timeout_ms`` for every
    # capability). They are now the translation chain's ceiling in
    # ``FailoverRunner._capability_caps_ms``, and they are a *ceiling only*: the
    # per-line remaining budget (``providers.failover.CALL_BUDGET_MS``) always
    # caps them, so a 65 s cap can never outlive a 6 s line deadline.
    translation_request_timeout_ms: int = Field(default=65_000, ge=100)
    translation_fallback_timeout_ms: int = Field(default=30_000, ge=100)
    failure_threshold: int = Field(default=3, ge=1)           # consecutive failures before OPEN
    cooldown_ms: int = Field(default=30_000, ge=100)          # OPEN -> HALF_OPEN wait
    heartbeat_timeout_ms: int = Field(default=15_000, ge=1_000)  # §111 staleness threshold
    watchdog_interval_ms: int = Field(default=5_000, ge=100)  # §111 polling cadence


class AlertsSettings(BaseSettings):
    """Alert delivery (§195 Alerts; §179 operational separation of concerns).

    Alerts report degraded provider state to the operator; they never gate
    captions. Channel is a structured log + metrics now; ``webhook_url`` is the
    documented placeholder for a real endpoint (ADR-0007) - empty means no
    outbound delivery, the operator still sees alerts in the log feed.
    """

    enabled: bool = True
    min_severity: Literal["info", "warning", "error"] = "warning"
    webhook_url: str = ""


class TelegramSettings(BaseSettings):
    """Telegram caption mirror (ADR-0016; §107 non-blocking, §134 public text).

    When enabled, every finalized caption - the SAME post-gate event the room
    WebSocket receives - is mirrored to a Telegram bot chat or channel as
    "source language + text of translated languages". Off by default (§184 no
    silent assumptions): an empty ``bot_token`` or ``chat_id`` keeps the
    notifier inert even when ``enabled`` is true.

    The mirror is a reporting channel, never a second publication path. It is
    fed AFTER the §78 router, §79 validator and §95/§167 safety gate, so it can
    never show text the room suppressed (§0 rule 5); a blocked target travels
    as the public fallback message, never as an operator-facing reason.
    """

    enabled: bool = False
    bot_token: str = ""          # @BotFather token; a secret - env only
    # Bot chat, "@channelusername" or "-100..." channel/supergroup id. All three
    # use the identical sendMessage path, so a bot DM and a channel both work.
    chat_id: str = ""
    send_captions: bool = True   # mirror live caption lines (the ADR-0016 scope)
    # §149 bounded resources: the queue never grows without limit. When full the
    # OLDEST line is dropped - a live mirror must keep the newest line.
    queue_maxsize: int = Field(default=32, ge=1)
    # Minimum spacing between two sends; 0 = every line. Guards Telegram's
    # per-chat rate limits on a fast-speaking imam.
    min_interval_ms: int = Field(default=0, ge=0)
    timeout_seconds: float = Field(default=10.0, gt=0.0, le=120.0)
    max_attempts: int = Field(default=3, ge=1, le=10)  # bounded retries (§54 spirit)
    # §0 rule 8: silent by default, so a mirror never rings a channel at 3am.
    disable_notification: bool = True
    include_source: bool = True      # the spoken Arabic line
    include_room_code: bool = True   # header line (one lookup per session)
    # False mirrors the public fallback text too (honest: same text as the room).
    skip_unavailable: bool = False
    api_base_url: str = "https://api.telegram.org"  # overridable for tests
    # Empty = plain text: Arabic carrying <, & or * can never break rendering.
    # "HTML"/"MarkdownV2" are opt-in; the notifier escapes the text to match.
    parse_mode: str = ""
    # ADR-0020: per-worshipper caption subscriptions. The channel mirror above
    # posts ONE message for everyone; a subscription is per chat, so a
    # worshipper chooses the languages they want (and whether to see the spoken
    # Arabic) and the bot DMs them only that. Off by default (§184/§201).
    subscriptions_enabled: bool = False
    # §149 bounded resources: the number of active subscriptions the mirror will
    # fan out to. Reaching the cap is reported, never silently ignored.
    subscribers_max: int = Field(default=500, ge=1, le=100000)
    # Long-poll wait for getUpdates (seconds) and how often the subscriber list
    # is re-read from the store.
    poll_timeout_seconds: int = Field(default=25, ge=1, le=60)
    subscriber_refresh_seconds: float = Field(default=30.0, ge=0.0)


class ValidationSettings(BaseSettings):
    """§79/§66-§68/§101/§23 validation thresholds (Phase 4, §185 no magic values).

    The validator chain flags a translation and classifies each issue; a
    CRITICAL warning always BLOCKs (§167). Risk is bucketed so a
    non-critical-but-risky output becomes DISPLAY_ONLY (§79) rather than
    silently broadcast.
    """

    # Per-check toggles (§79 check list). All on by default in Phase 4.
    check_numbers: bool = True        # §66  CRITICAL on number change
    check_negation: bool = True       # §67  CRITICAL on polarity flip
    check_entities: bool = True       # §68  NUMBER entities enforced
    check_glossary: bool = True       # §22  approved-term presence
    check_additions: bool = True      # §22.3 no invented commentary
    check_scripture: bool = True      # §78  sacred-text reference policy

    # §22.3 additions: flag when target words exceed source * this ratio.
    max_length_ratio: float = Field(default=2.5, gt=1.0)
    # §23 risk buckets. >= high -> DISPLAY_ONLY; medium/low -> WARNING.
    high_risk_threshold: float = Field(default=0.5, ge=0.0, le=1.0)
    medium_risk_threshold: float = Field(default=0.2, ge=0.0, le=1.0)
    # §86: Hadith may fall back to a general (non-attributed) translation, so
    # a missing hadith reference is a WARNING unless this strict policy is on.
    hadith_requires_reference: bool = False


class AlignmentSettings(BaseSettings):
    """§77 sermon_aligner thresholds (Phase 4, §193).

    Live ASR text is scored against a local window of prepared segments. The
    weighted score mixes lexical overlap, character-level fuzzy similarity,
    temporal position and continuity; semantic similarity is absent until an
    embedding model lands (excluded, never faked - §0 rule 8, §166).
    """

    enabled: bool = True
    window_size: int = Field(default=5, ge=1)          # local window radius
    confirm_threshold: float = Field(default=0.72, ge=0.0, le=1.0)
    candidate_threshold: float = Field(default=0.45, ge=0.0, le=1.0)
    # Weights for the composite alignment score (renormalized to sum to 1.0).
    lexical_weight: float = Field(default=0.45, ge=0.0, le=1.0)
    fuzzy_weight: float = Field(default=0.35, ge=0.0, le=1.0)
    temporal_weight: float = Field(default=0.10, ge=0.0, le=1.0)
    continuity_weight: float = Field(default=0.10, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _thresholds_ordered(self) -> "AlignmentSettings":
        # §77: a candidate must be strictly below a confirm threshold, else the
        # WAIT band is empty and every candidate is immediately confirmed.
        if self.candidate_threshold >= self.confirm_threshold:
            raise ValueError(
                "candidate_threshold must be below confirm_threshold "
                f"({self.candidate_threshold} >= {self.confirm_threshold})"
            )
        return self


class ScriptureSettings(BaseSettings):
    """§76/§42.3 scripture verification thresholds (Phase 4).

    Exact normalized text is VERIFIED; a strict fuzzy match is VERIFIED_NEAR;
    a weaker match is MANUAL_REVIEW_REQUIRED; nothing is UNKNOWN. Only
    VERIFIED / VERIFIED_NEAR carry an approved reference (§0 rule 8: never
    claim a citation we cannot verify).
    """

    near_match_threshold: float = Field(default=0.85, ge=0.0, le=1.0)
    review_threshold: float = Field(default=0.55, ge=0.0, le=1.0)
    # §78/§86: QURAN with no approved reference is BLOCKED; HADITH falls back
    # to a general (non-attributed) translation when no reference is found.
    quran_block_without_reference: bool = True
    hadith_fallback_general: bool = True
    # §206 containment. The §65 rule detector only recognises Quran that carries
    # ornate brackets - which speech and ASR never produce - so an unmarked
    # recitation would otherwise reach general machine translation. These
    # settings make the store authoritative for *every* line:
    partial_match_enabled: bool = True
    # A fragment must be substantial before it counts as scripture: short common
    # phrases ("الحمد لله") occur inside many ayat, and blocking ordinary speech
    # as unverified Quran would be worse than useless.
    partial_min_words: int = Field(default=5, ge=1)
    partial_min_chars: int = Field(default=20, ge=1)
    # §0 rule 8, opt-in only: when a FRAGMENT matches, show the containing ayah's
    # approved translation labelled with its reference. Off by default - the imam
    # did not recite the whole ayah, so showing all of it adds words he did not say.
    partial_show_containing_reference: bool = False
    # Bounded work (§149/§185): the fuzzy tier only compares references that
    # share a 3-word span with the live text.
    fuzzy_candidate_limit: int = Field(default=40, ge=1, le=500)
    # Approved references are cached for this long before the store is re-read
    # (seconds; 0 = re-read every line). Approval changes appear within the window.
    index_ttl_seconds: float = Field(default=30.0, ge=0.0)


class AuthSettings(BaseSettings):
    """Operator authentication settings (§116, ADR-0004)."""

    model_config = SettingsConfigDict(
        env_prefix="BAYAAN_AUTH__",
        extra="ignore",
    )

    username: str = "admin"
    password: str = "admin"
    operator_token_secret: str = "dev-insecure-operator-secret-change-me"
    token_ttl_hours: int = Field(default=24, ge=1)

    @property
    def operator_secret_is_dev_default(self) -> bool:
        return self.operator_token_secret == "dev-insecure-operator-secret-change-me"


class AsrQualitySettings(BaseSettings):
    """Provider-agnostic ASR output quality guards (Phase 1).

    Every ASR provider hallucinates on non-speech and every provider can return
    a degenerate repetition loop; these guards are applied to the transcript
    regardless of which provider produced it. They reject *output*, never
    fabricate it: a rejected transcript becomes the §134 public fallback.
    """

    enabled: bool = True
    #: A derived/provider confidence below this is a refusal, not a caption.
    min_confidence: float = Field(default=0.25, ge=0.0, le=1.0)
    #: Whole-transcript boilerplate the Whisper family emits on non-speech.
    extra_hallucination_phrases: list[str] = Field(default_factory=list)
    #: Repetition loop guard: n-gram size, minimum words to consider, and the
    #: duplicate ratio above which the decode is treated as degenerate.
    repetition_ngram: int = Field(default=3, ge=2, le=8)
    repetition_min_words: int = Field(default=12, ge=4, le=200)
    repetition_max_ratio: float = Field(default=0.6, ge=0.1, le=1.0)
    #: Long audio with almost no text is not a trustworthy caption.
    tiny_output_ms: int = Field(default=6000, ge=0, le=120_000)
    tiny_output_max_words: int = Field(default=1, ge=0, le=10)


class LiveTranscriptSettings(BaseSettings):
    """Semantic discourse segmentation for live khutbah ingest."""

    enabled: bool = True
    min_words_per_segment: int = Field(default=6, ge=1, le=50)
    max_words_per_segment: int = Field(default=22, ge=5, le=100)
    max_chars_per_segment: int = Field(default=140, ge=20, le=500)
    # §190 latency: how many target languages may be routed/translated in
    # parallel. 0 = provider-aware auto (6 for cloud providers such as
    # openrouter/ollama_cloud, 2 for local ollama/libre, 1 for mock/tests).
    # Explicit 1 forces sequential translation; explicit 2..12 requests that
    # fan-out width (subject to provider_concurrency_cap).
    translation_concurrency: int = Field(default=0, ge=0, le=12)
    # D-4 (Phase 0): how long one line may spend being translated before the
    # languages that have not arrived are published as the §134 public fallback.
    # Without a deadline a slow provider held a line for its full timeout (20 s
    # in the pilot config, up to 65 s by default), and the ingest queue shed the
    # lines behind it. 0 disables the deadline.
    line_deadline_ms: int = Field(default=6000, ge=0, le=120_000)
    # D-4: the ceiling the provider-aware clamp applies to
    # ``translation_concurrency`` - a global "12" is wrong for both a local
    # single-GPU Ollama (serialized, so parallel calls inflate each other) and a
    # cloud endpoint that rate-limits. 0 disables the clamp.
    provider_concurrency_cap: int = Field(default=0, ge=0, le=12)
    # §110/§88: how long a stopped ingest stream may spend draining utterances
    # that are already queued, so Stop/END stays responsive instead of waiting
    # for a full queue of translations. Anything cut here is stale speech.
    stop_drain_timeout_ms: int = Field(default=8000, ge=500, le=60_000)


class SecuritySettings(BaseSettings):
    """§116 session security: random visitor tokens, expiration, no identity."""

    visitor_token_secret: str = "dev-insecure-secret-change-me"
    # BUG-TOKEN-010: a visitor token is bound to ONE room and should not outlive
    # a khutbah plus a comfortable margin. 12 h made a shared QR screenshot a
    # 12-hour key to every room in the mosque; 3 h covers any single service.
    visitor_token_ttl_minutes: int = Field(default=180, ge=1)
    # §184: production must configure a real secret - preflight fails loudly.
    @property
    def visitor_secret_is_dev_default(self) -> bool:
        return self.visitor_token_secret == "dev-insecure-secret-change-me"


class NetworkSettings(BaseSettings):
    """Who may tell us the real client address (BUG-RL-002).

    Worshippers reach the app through a reverse proxy (the Vite dev server in
    development, nginx/Traefik in production). Without this list every phone
    shares the proxy's socket address, so a single per-IP bucket governed the
    whole congregation and the 31st phone of the minute was refused.

    ``X-Forwarded-For`` is honoured ONLY when the socket peer is listed here, so
    a remote client can never spoof its identity by sending the header itself.
    """

    trusted_proxies: list[str] = Field(
        default_factory=lambda: ["127.0.0.1", "::1"]
    )


class MediaProxySettings(BaseSettings):
    """ADR-0015 media-proxy policy (BUG-SSRF-001).

    The proxy exists so hls.js can read a CCTV/HLS feed that sends no CORS
    headers. It must never be a general-purpose fetcher: a request is served
    only when its host is a video feed configured on a non-terminal session
    (or explicitly listed here) AND the caller presents an operator or visitor
    credential. Anything else is refused before a socket is opened.
    """

    enabled: bool = True
    # Extra hosts allowed without a session pointing at them yet (e.g. a feed
    # an operator wants to test). Hostnames only, no scheme/port.
    allowed_hosts: list[str] = Field(default_factory=list)
    # §149: per-request byte cap. Referenced at call time so tests can lower it.
    max_stream_bytes: int = Field(default=512 * 1024 * 1024, ge=1024)
    # Redirects are followed manually so EVERY hop is re-validated against the
    # allowlist; an upstream redirect must not be able to escape it.
    max_redirects: int = Field(default=3, ge=0, le=5)


class RateLimitSettings(BaseSettings):
    """§115: separate limits per category - never one global limit.

    BUG-RL-002: limits are per client address, and a whole congregation can join
    inside one minute (and guest Wi-Fi may NAT everybody to one address). The
    defaults are therefore sized for a full room, not for one browser; the
    categories stay independent so video traffic can never consume the
    connection budget (BUG-MEDIA-007).
    """

    enabled: bool = True
    discovery_per_minute: int = Field(default=120, ge=1)
    ws_per_minute: int = Field(default=240, ge=1)
    admin_per_minute: int = Field(default=120, ge=1)
    # HLS segments + MJPEG frames for every viewer (one segment ≈ 1-2 s).
    media_per_minute: int = Field(default=600, ge=1)


class RealtimeSettings(BaseSettings):
    """WebSocket broadcast behaviour (§55, §107, §188)."""

    history_size: int = Field(default=20, ge=0, le=200)
    # §107: bounded time to wait for ONE client's send before treating it as a
    # slow consumer and disconnecting it. Sends run concurrently, so one slow
    # phone can never stall the pipeline or the other worshippers.
    send_timeout_ms: int = Field(default=1000, ge=100, le=10_000)
    # §188: how long caption history survives an EMPTY room, so a phone that
    # drops/reloads mid-khutbah still receives recent captions on reconnect.
    # Cleared explicitly when the session ends (release_room).
    history_ttl_ms: int = Field(
        default=15 * 60 * 1000, ge=1000, le=24 * 60 * 60 * 1000
    )
    # §110/§197 hygiene: a LIVE session whose room has had NO client connected
    # for this long is an abandoned broadcast (the operator console keeps a room
    # socket open, so an empty room means nobody is operating it). It is closed
    # as FAILED and its room is deactivated, instead of blocking the next
    # khutbah with a phantom "active" session. 0 disables the idle sweep.
    session_idle_timeout_ms: int = Field(
        default=30 * 60 * 1000, ge=0, le=24 * 60 * 60 * 1000
    )
    # How often the hygiene sweep runs (startup sweep is separate and always on).
    session_sweep_interval_ms: int = Field(
        default=60_000, ge=5_000, le=600_000
    )


class RoomSettings(BaseSettings):
    code_length: int = Field(default=8, ge=4, le=32)


class TlsSettings(BaseSettings):
    """HTTPS for the LAN deployment (BUG-MIC-001, ADR-0026).

    Browsers expose ``navigator.mediaDevices.getUserMedia`` — the only way the
    cockpit can capture a microphone — **only in a secure context**: ``https://``
    or ``localhost``. A mosque PC reached from a phone at
    ``http://192.168.1.17:8000`` therefore has no microphone at all, and the
    operator sees the browser's "site is not secure" refusal before Bayaan is
    even involved. Serving the app over TLS from its LAN IP is what turns the
    feature on; the certificate is trusted once per device
    (docs/HTTPS_AND_MICROPHONE.md).

    ``enabled=False`` reproduces the historical plain-HTTP behaviour exactly, so
    a deployment that terminates TLS in front of Bayaan (nginx, Traefik, a
    tunnel) is unchanged and must leave this off.
    """

    enabled: bool = False
    # PEM paths. Relative paths resolve against the backend directory (where
    # .env lives), so "certs/bayaan-lan.crt" works from any working directory.
    cert_file: str = ""
    key_file: str = ""
    https_port: int = Field(default=8443, ge=1, le=65535)
    # The plain-HTTP port the operator, the QR codes and the docs already use.
    # When TLS is on it stops serving the app and only redirects to HTTPS, so an
    # old bookmark or a QR printed yesterday still lands on the live page
    # instead of a TLS handshake error.
    http_redirect_port: int = Field(default=8000, ge=1, le=65535)

    def _resolve(self, value: str) -> Path:
        path = Path(value).expanduser()
        if not path.is_absolute():
            # backend/bayaan_server/config.py -> parents[1] is <repo>/backend
            path = Path(__file__).resolve().parents[1] / path
        return path

    def cert_path(self) -> Path:
        return self._resolve(self.cert_file)

    def key_path(self) -> Path:
        return self._resolve(self.key_file)

    @model_validator(mode="after")
    def _a_listener_needs_both_halves_of_the_pair(self) -> "TlsSettings":
        if not self.enabled:
            return self
        missing = [
            name
            for name, value in (
                ("BAYAAN_TLS__CERT_FILE", self.cert_file),
                ("BAYAAN_TLS__KEY_FILE", self.key_file),
            )
            if not value.strip()
        ]
        if missing:
            raise ValueError(
                "TLS is enabled but " + " and ".join(missing) + " is empty. "
                "Run  python -m tools.make_dev_cert  (from backend/) and point "
                "these at the generated files, or set BAYAAN_TLS__ENABLED=false."
            )
        for name, path in (
            ("BAYAAN_TLS__CERT_FILE", self.cert_path()),
            ("BAYAAN_TLS__KEY_FILE", self.key_path()),
        ):
            if not path.is_file():
                # Silence would be worse than a startup error: the backend would
                # fall back to plain HTTP (or fail deep inside uvicorn) and the
                # microphone would be blocked again with no explanation.
                raise ValueError(
                    f"{name} points at {str(path)!r}, which does not exist. "
                    "Run  python -m tools.make_dev_cert  (from backend/) and "
                    "retry, or set BAYAAN_TLS__ENABLED=false."
                )
        return self


class LanguageSettings(BaseSettings):
    """Language configuration (§63, ADR-0017).

    ``target_languages`` is chosen from the curated catalog in
    ``domain.languages`` - the admin picks from that list, and anything outside
    it is rejected here at startup with the valid codes spelled out, instead of
    failing later as a mysterious runtime error (§184: no silent assumptions).
    """

    source_language: str = "ar"
    target_languages: list[str] = Field(default_factory=lambda: ["it", "en"])

    @model_validator(mode="after")
    def _targets_come_from_the_catalog(self) -> "LanguageSettings":
        from bayaan_server.domain.languages import (
            LANGUAGE_CODES,
            SOURCE_LANGUAGE,
            TARGET_LANGUAGE_CODES,
            target_codes_csv,
        )

        # De-duplicate while preserving the configured order: the order is the
        # order worshippers see on the room page and in the Telegram mirror.
        deduped = list(dict.fromkeys(self.target_languages))
        unknown = [code for code in deduped if code not in TARGET_LANGUAGE_CODES]
        if unknown:
            raise ValueError(
                f"unsupported target language(s): {', '.join(unknown)}. "
                f"Supported targets: {target_codes_csv()}"
            )
        if SOURCE_LANGUAGE in deduped:
            raise ValueError(
                f"'{SOURCE_LANGUAGE}' is the source language and cannot be a target "
                f"(§63). Supported targets: {target_codes_csv()}"
            )
        if self.source_language not in LANGUAGE_CODES:
            raise ValueError(
                f"unsupported source language '{self.source_language}'. "
                f"Supported languages: {', '.join(sorted(LANGUAGE_CODES))}"
            )
        if not deduped:
            raise ValueError(
                "target_languages must not be empty - at least one target is "
                f"required (§63). Supported targets: {target_codes_csv()}"
            )
        self.target_languages = deduped
        return self


class AudioSettings(BaseSettings):
    """Audio capture configuration (§184: configured device, verified at
    preflight - never "assume microphone is device 0").

    PC audio input (ADR-0014). The master spec constrains input to the digital
    mixer, but real deployments often run the server on a PC that *is* the
    audio source. Two explicit, config-gated paths feed the SAME
    ``LiveIngestService`` pipeline (never a second, weaker path - §0 rule 5):

      - ``server_device``: the server captures the configured input device via
        ``DeviceAudioSource`` (``sounddevice``) and streams frames into the
        pipeline. Requires the ``audio`` extra and runs the capture on the PC
        hosting the server.
      - ``browser``: the operator's browser captures the PC microphone with
        ``getUserMedia`` and streams 16 kHz mono int16 PCM frames over the
        operator ingest WebSocket. Works even when the server is remote.

    ``capture_enabled`` is the master switch: with it OFF (the default) neither
    path activates and behaviour is unchanged from the mixer/WAV-upload spec.
    """

    input_device: str = "default"
    sample_rate: int = Field(default=16000, ge=8000, le=96000)
    channels: int = Field(default=1, ge=1, le=2)

    # ADR-0014: PC audio input. Master switch, default OFF (spec is mixer-only).
    capture_enabled: bool = False
    # Which PC input path is active when capture is enabled (§184: explicit).
    capture_mode: Literal["server_device", "browser"] = "server_device"
    # Allow the operator browser to open the ingest WebSocket when the server
    # is configured for ``browser`` mode. Kept separate so a deployment can lock
    # the ingest channel independently of the server-side capture path.
    ingest_ws_enabled: bool = True


class VadSettings(BaseSettings):
    """Voice Activity Detection tuning. All values explicit and configurable (§185)."""

    engine: Literal["energy", "silero"] = "energy"
    rms_speech_threshold: float = Field(default=500.0, gt=0.0)
    adaptive_noise_floor: bool = False
    silence_ms_to_close: int = Field(default=700, ge=100)
    min_utterance_ms: int = Field(default=400, ge=100)
    # D-1 (Phase 0): 30 s was the single largest perceived-latency defect - an
    # imam who speaks without a 700 ms pause waited ~32-36 s for a caption.
    # 10 s bounds it while staying longer than a normal khutbah sentence.
    max_utterance_ms: int = Field(default=10_000, ge=1000)
    # D-1: when the cap is reached, prefer to cut at the most recent low-energy
    # frame within this window instead of exactly at the cap, so the cut lands
    # between words rather than inside one.
    snap_window_ms: int = Field(default=2000, ge=0, le=10_000)
    # D-1: audio repeated at the start of the next chunk after a capped cut, so
    # the boundary word is complete for ASR in both chunks. The pipeline removes
    # the duplicated words from the second transcript (pipeline/reassembler.py).
    overlap_ms: int = Field(default=300, ge=0, le=2000)
    pre_speech_pad_ms: int = Field(default=120, ge=0)
    post_speech_pad_ms: int = Field(default=0, ge=0, le=1000)
    silero_threshold: float = Field(default=0.45, ge=0.05, le=0.95)
    silero_speech_pad_ms: int = Field(default=240, ge=0, le=1000)


class SermonSettings(BaseSettings):
    """Sermon preparation limits (§185: no magic values; §160 sizing rules).

    Segments must be small enough for latency yet big enough to keep
    meaning: one-or-two-word segments are merged away, two-page
    segments are split.
    """

    max_upload_bytes: int = Field(default=10 * 1024 * 1024, ge=1024)
    allowed_extensions: list[str] = Field(
        default_factory=lambda: ["txt", "md", "docx", "pdf"]
    )
    min_segment_chars: int = Field(default=30, ge=5)
    max_segment_chars: int = Field(default=500, ge=100)
    storage_root: str = "storage"


class DatabaseSettings(BaseSettings):
    """§117: PostgreSQL is the production store.

    SQLite is allowed only for local dev/test because Docker/Postgres is not
    available in this environment (documented deviation, docs/adr/0001).
    """

    url: str = "sqlite+aiosqlite:///./bayaan_dev.db"
    echo_sql: bool = False
    # SQLite only: WAL keeps room reads working while a live translation holds
    # the single writer, and the busy timeout makes a concurrent request wait
    # instead of failing with "database is locked".
    sqlite_wal: bool = True
    sqlite_busy_timeout_ms: int = Field(default=15000, ge=1000, le=120000)

    @model_validator(mode="after")
    def _anchor_relative_sqlite_path(self) -> "DatabaseSettings":
        """D-0 (Phase 0): resolve a relative SQLite path against the backend
        directory, not the process working directory.

        The default ``sqlite+aiosqlite:///./bayaan_dev.db`` is relative. It used
        to resolve against the CWD, so launching the backend from the repository
        root silently opened the empty root copy of the database instead of
        ``backend/bayaan_dev.db`` - and with no approved scripture loaded, every
        Quran line failed verification. Anchoring here makes the same file open
        from any working directory. Absolute paths, ``:memory:`` and non-SQLite
        URLs are returned unchanged.
        """
        self.url = _anchor_sqlite_url(self.url)
        return self


class ProviderSettings(BaseSettings):
    """Provider selection (§63: provider-neutral; §188: fallback chain).

    Each capability has a primary and an optional fallback name; the failover
    runner (§87) serves the primary and moves to the fallback when its circuit
    opens (§54). ``''`` / ``disabled`` select no provider. Only mock providers
    exist; mock confidences are configurable so the full safety path can be
    exercised in dev/test. Real adapters are added per later phases.

    ``mock-failing`` is the §195 failure-injection provider: it always raises a
    simulated outage, so failover, degraded mode and the acceptance ("simulated
    provider failure does not break original service") are exercisable
    end-to-end without touching any adapter.
    """

    asr: Literal["mock", "mock-failing", "whisper", "whisper_local", "openrouter"] = "mock"
    translation: Literal[
        "mock", "mock-failing", "libre", "ollama", "ollama_cloud", "openrouter"
    ] = "mock"
    tts: Literal["mock", "disabled", "piper", "edge_tts", "kokoro"] = "mock"
    asr_fallback: Literal["", "mock", "mock-failing", "whisper", "whisper_local", "openrouter"] = ""
    translation_fallback: Literal[
        "", "mock", "mock-failing", "libre", "ollama", "ollama_cloud", "openrouter"
    ] = ""
    tts_fallback: Literal["", "mock", "piper", "edge_tts", "kokoro"] = ""
    tts_secondary_fallback: Literal["", "mock", "piper", "edge_tts", "kokoro"] = ""
    mock_asr_confidence: float = Field(default=0.90, ge=0.0, le=1.0)
    mock_translation_confidence: float = Field(default=0.90, ge=0.0, le=1.0)
    # §184 real-khutbah safeguard: a mock ASR/translation provider in production
    # puts fabricated or hardcoded text in front of worshippers. Preflight FAILs
    # on it unless an operator explicitly opts into a demo deployment.
    allow_mock_in_production: bool = False
    # §195 test/ops hook: the always-failing mock variant.
    mock_asr_fail_always: bool = False
    mock_translation_fail_always: bool = False
    # Test/dev hook: when non-empty the mock ASR returns this fixed text
    # instead of the unavailable marker, so the prepared-sermon retrieval
    # path (§78) can be exercised end-to-end without a real ASR backend.
    # Configuration, not business logic (§0 rule 4); empty in production.
    mock_asr_text: str = ""
    # Whisper ASR adapter (OpenAI / Groq / local OpenAI-compatible transcription endpoint)
    whisper_endpoint: str = "https://api.openai.com/v1/audio/transcriptions"
    whisper_api_key: str = ""
    whisper_model: str = "whisper-1"
    whisper_timeout_seconds: float = Field(default=30.0, gt=0.0, le=120.0)
    # Optional decode prompt override; empty uses the built-in Arabic khutbah
    # prompt (see providers/whisper.py).
    whisper_prompt: str = ""

    # Local faster-whisper adapter (Phase 1, D-6): offline, no audio leaves the
    # mosque, and it returns decode statistics so the pipeline can derive a real
    # confidence. `large-v3-turbo` is the recommended starting point (809M,
    # ~1.5 GB at int8, ~6x faster than large-v3 with a ~1% WER cost). On a
    # CPU-only operator PC use `medium` or `small` with compute_type=int8.
    whisper_local_model: str = "large-v3-turbo"
    whisper_local_device: Literal["cpu", "cuda", "auto"] = "auto"
    whisper_local_compute_type: Literal[
        "default", "int8", "int8_float16", "float16", "float32"
    ] = "default"
    whisper_local_beam_size: int = Field(default=5, ge=1, le=10)
    whisper_local_cpu_threads: int = Field(default=4, ge=1, le=64)
    # Silero VAD inside faster-whisper: never call the model on non-speech.
    whisper_local_vad_filter: bool = True
    whisper_local_prompt: str = ""
    whisper_local_timeout_seconds: float = Field(default=60.0, gt=0.0, le=300.0)

    # §63/§186: LibreTranslate adapter connection (real MT). Self-hostable so
    # it runs offline inside a mosque with no AI-vendor lock-in; swap the
    # endpoint for any LibreTranslate-compatible server. See backend/.env.example
    # and docker-compose.yml. Thresholds/tuning are config, not magic (§185).
    libre_endpoint: str = "http://localhost:5000"
    libre_timeout_seconds: float = Field(default=15.0, gt=0.0, le=120.0)
    libre_api_key: str = ""  # optional, for a key-protected instance
    libre_prompt_version: str = "libre-v1"
    # §63/§186: local-LLM (Ollama) adapter - the higher-quality free/offline MT
    # option for the general (non-sacred) path. Self-hostable and offline (no
    # key, no vendor lock-in, khutbah text never leaves the mosque, §58). Any
    # Ollama-compatible server works; pick an Arabic-strong model (aya:8b /
    # qwen2.5:7b). Quran is still retrieved from the SQL store (§206), never MT.
    # Thresholds/tuning are config, not magic (§185).
    ollama_endpoint: str = "http://localhost:11434"
    ollama_model: str = "aya:8b"
    ollama_timeout_seconds: float = Field(default=60.0, gt=0.0, le=300.0)
    ollama_temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    ollama_prompt_version: str = "ollama-v2"
    # §204 tuning (measured on the pilot box, see tools/bench_ollama_configs.py).
    # keep_alive=-1 pins the model in RAM permanently. This is the single
    # biggest latency win available: Ollama's default unloads a model after
    # ~5 minutes, so the first utterance after any idle gap pays a full reload
    # (~15s for aya:8b) - far worse than the ~4s of inference. Pinning it turns
    # every subsequent call into a ~4s call. Costs one model's RAM while the
    # server runs, which is the right trade for a machine whose whole job is
    # translating one khutbah.
    ollama_keep_alive: str = "-1"
    # Shorter context than Ollama's 8192 default: a khutbah segment is a few
    # sentences, and the KV cache it saves is real RAM on a 16GB laptop.
    ollama_num_ctx: int = Field(default=2048, ge=256, le=32768)
    # 0 = let Ollama pick (it auto-detects physical cores).
    ollama_num_thread: int = Field(default=0, ge=0, le=256)
    ollama_num_batch: int = Field(default=512, ge=1, le=4096)
    # §63/§186 + ADR-0011: Ollama *Cloud* adapter - frontier-quality MT for the
    # general (non-sacred) path when a mosque opts in. Unlike the local adapter
    # this is key-authenticated and khutbah text leaves the box to Ollama's
    # cloud ("processed, not used for training"), which is a documented §58
    # deviation the operator chooses (ADR-0011); it is never the silent default.
    # Model selection is config, not code: the API expects the exact tag name
    # (e.g. "gemma4:31b"); adding another model/vendor later is a value here +
    # a factory entry, with no change to the TranslationProvider port.
    ollama_cloud_endpoint: str = "https://ollama.com"
    ollama_cloud_model: str = "gemma4:31b"
    # Set via env BAYAAN_PROVIDERS__OLLAMA_CLOUD_API_KEY (never committed, §64).
    ollama_cloud_api_key: str = ""
    ollama_cloud_timeout_seconds: float = Field(default=45.0, gt=0.0, le=300.0)
    ollama_cloud_prompt_version: str = "ollama-cloud-v2"
    # Gemma 4 best-practice sampling (docs.ollama.com). Higher temperature than
    # the local MT default is intentional for this frontier model; all tunable.
    ollama_cloud_temperature: float = Field(default=1.0, ge=0.0, le=2.0)
    ollama_cloud_top_p: float = Field(default=0.95, ge=0.0, le=1.0)
    ollama_cloud_top_k: int = Field(default=64, ge=0, le=256)
    # §71: thinking off so the model returns the translation alone (no reasoning
    # preamble). Flip to true only for diagnostics — it violates translate-only.
    ollama_cloud_thinking: bool = False

    # Feature 2 (OpenRouter): a second cloud translation vendor behind the same port,
    # so the operator chooses vendor AND model by configuration (no code change).
    # Endpoint is the OpenAI-compatible base; the adapter appends /chat/completions.
    openrouter_endpoint: str = "https://openrouter.ai/api/v1"
    #: Default model. Chosen for Arabic->12-language quality per dollar: a strong
    #: multilingual model that follows the §71 "translation only" constraint closely,
    #: at a price where twelve targets per line is still cents per khutbah
    #: (docs/TRANSLATION_PROVIDERS.md has the arithmetic). Exchangeable by config.
    openrouter_model: str = "openai/gpt-4o-mini"
    # Set via env BAYAAN_PROVIDERS__OPENROUTER_API_KEY (never committed, §64).
    openrouter_api_key: str = ""
    openrouter_timeout_seconds: float = Field(default=45.0, gt=0.0, le=300.0)
    openrouter_prompt_version: str = "openrouter-v1"
    openrouter_temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    openrouter_top_p: float = Field(default=0.95, ge=0.0, le=1.0)
    openrouter_asr_endpoint: str = "https://openrouter.ai/api/v1/audio/transcriptions"
    openrouter_asr_api_key: str = ""
    openrouter_asr_model: str = "openai/gpt-4o-mini-transcribe"
    openrouter_asr_prompt: str = ""
    openrouter_asr_timeout_seconds: float = Field(default=30.0, gt=0.0, le=300.0)

    # §194/§63 + ADR-0013: Piper / Sherpa-ONNX local TTS adapter. Runs open
    # Piper-format voices fully offline on CPU (no GPU, no vendor, no internet)
    # — the right default for varied / low-end mosque hardware. The binary is a
    # `piper` (or sherpa-onnx CLI) that accepts `--model <voice.onnx>
    # --output_raw`; voices live in `piper_voice_dir` as `<voice>.onnx` (+ the
    # optional `<voice>.onnx.json` declaring the sample rate). One voice per
    # target language; add a new language here + in PiperTTSProvider.
    piper_exec: str = "piper"
    piper_voice_dir: str = ""
    piper_voice_ar: str = "ar_JO-kareem-medium"
    piper_voice_it: str = "it_IT-paola-medium"
    piper_voice_en: str = "en_US-lessac-medium"
    piper_noise_scale: float | None = Field(default=None, ge=0.0, le=2.0)
    piper_noise_w: float | None = Field(default=None, ge=0.0, le=2.0)
    piper_length_scale: float | None = Field(default=None, ge=0.5, le=2.0)
    piper_it_noise_scale: float = Field(default=0.55, ge=0.0, le=2.0)
    piper_it_noise_w: float = Field(default=0.65, ge=0.0, le=2.0)

    # Edge Neural TTS (online studio voices for all 12 target languages)
    edge_tts_voice_it: str = "it-IT-ElsaNeural"
    edge_tts_voice_en: str = "en-US-AriaNeural"
    edge_tts_voice_ar: str = "ar-SA-HamedNeural"
    edge_tts_rate: str = "+0%"
    edge_tts_timeout_seconds: float = Field(default=15.0, gt=0.0, le=60.0)

    # Kokoro-82M ONNX local neural TTS (offline Italian/English/Spanish/French)
    kokoro_model_dir: str = ""
    kokoro_model_file: str = "kokoro-v1.0.int8.onnx"
    kokoro_voices_file: str = "voices-v1.0.bin"
    kokoro_voice_it: str = "if_sara"
    kokoro_voice_en: str = "af_heart"
    kokoro_speed: float = Field(default=1.0, ge=0.5, le=2.0)
    kokoro_timeout_seconds: float = Field(default=30.0, gt=0.0, le=120.0)


class CameraSettings(BaseSettings):
    """PC camera relay tuning (ADR-0015; §185 no magic values).

    The operator's browser captures its webcam and relays JPEG frames over an
    operator-authenticated WebSocket; the server keeps only the latest frame
    per session and distributes it as an MJPEG/WebSocket stream to the projector
    and (optionally) worshipper phones. Everything is explicit configuration - the
    frontend negotiates toward these values via getUserMedia constraints and
    the canvas encode settings (§184).
    """

    # Master switch. When off, the camera WebSocket closes 4432 and the MJPEG
    # route returns 404 (the "Start PC Camera" button is hidden by the API).
    capture_enabled: bool = True
    # Target capture frame. The browser asks for exactly these values; the
    # canvas is created at this size so JPEG output never exceeds it.
    width: int = Field(default=640, ge=160, le=1920)
    height: int = Field(default=360, ge=120, le=1080)
    frames_per_second: int = Field(default=15, ge=1, le=30)
    jpeg_quality: float = Field(default=0.6, ge=0.1, le=1.0)
    max_frame_bytes: int = Field(default=512 * 1024, ge=8 * 1024)
    # Concurrent viewers per session (§149: bounded fan-out).
    max_viewers_per_session: int = Field(default=50, ge=1)
    # Consecutive invalid (non-JPEG) frames before the WS is closed 4431.
    max_invalid_frames: int = Field(default=3, ge=1)
    # Defensive fallback wake timeout for MJPEG viewers (§185 explicit, no hot
    # loop). Frames wake viewers via an event the moment they land; this only
    # bounds recovery if a wake were ever missed.
    viewer_poll_interval_seconds: float = Field(default=0.25, gt=0.0, le=2.0)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="BAYAAN_",
        env_nested_delimiter="__",
        extra="ignore",
    )

    app_name: str = "Bayaan Server"
    environment: Literal["development", "staging", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    languages: LanguageSettings = Field(default_factory=LanguageSettings)
    audio: AudioSettings = Field(default_factory=AudioSettings)
    camera: CameraSettings = Field(default_factory=CameraSettings)
    vad: VadSettings = Field(default_factory=VadSettings)
    database: DatabaseSettings = Field(default_factory=DatabaseSettings)
    providers: ProviderSettings = Field(default_factory=ProviderSettings)
    safety: SafetySettings = Field(default_factory=SafetySettings)
    validation: ValidationSettings = Field(default_factory=ValidationSettings)
    tts: TtsSettings = Field(default_factory=TtsSettings)
    failover: FailoverSettings = Field(default_factory=FailoverSettings)
    alerts: AlertsSettings = Field(default_factory=AlertsSettings)
    telegram: TelegramSettings = Field(default_factory=TelegramSettings)
    alignment: AlignmentSettings = Field(default_factory=AlignmentSettings)
    scripture: ScriptureSettings = Field(default_factory=ScriptureSettings)
    security: SecuritySettings = Field(default_factory=SecuritySettings)
    auth: AuthSettings = Field(default_factory=AuthSettings)
    network: NetworkSettings = Field(default_factory=NetworkSettings)
    media_proxy: MediaProxySettings = Field(default_factory=MediaProxySettings)
    live_transcript: LiveTranscriptSettings = Field(default_factory=LiveTranscriptSettings)
    asr_quality: AsrQualitySettings = Field(default_factory=AsrQualitySettings)
    rate_limit: RateLimitSettings = Field(default_factory=RateLimitSettings)
    realtime: RealtimeSettings = Field(default_factory=RealtimeSettings)
    room: RoomSettings = Field(default_factory=RoomSettings)
    sermon: SermonSettings = Field(default_factory=SermonSettings)
    tls: TlsSettings = Field(default_factory=TlsSettings)

    # Session limits (§149 concurrency rules: bounded resources, never infinite)
    max_active_sessions: int = Field(default=4, ge=1)

    @model_validator(mode="after")
    def _warn_when_the_budget_will_cancel_the_local_recognizer(self) -> "Settings":
        """R3d: compare the **effective** local-decode budget, not the raw one.

        R3b's first version compared ``failover.request_timeout_ms`` against
        ``whisper_local_timeout_seconds`` and warned whenever the budget was the
        smaller number. R3c then gave ``providers/whisper_local.py`` a declared
        ``min_timeout_ms`` (its own decode timeout, 60 000 ms by default), and the
        failover runner takes ``max(budget, floor)`` — so that comparison warned
        about a cancellation that no longer happens, on a **correctly configured**
        route. A warning that cries wolf on a healthy deployment teaches the
        operator to ignore the one that matters.

        The two branches, both reachable and both tested:

        * **budget < floor** — the declared floor protects the call; the effective
          budget is ``floor`` and nothing is cancelled. No warning (a DEBUG line
          records the raise so the behaviour is not silent).
        * **floor < budget** — the adapter's *own* ``asyncio.wait_for`` is shorter
          than the budget the failover would grant it (``whisper_local.py:242-244``
          cancels at ``whisper_local_timeout_seconds``), so a slow decode is cut
          off **inside the adapter** with an empty error. That is a genuine
          misconfiguration and it still warns, stating the **effective** budget
          and the adapter's own timeout.

        No threshold, floor or default changes here: the floor is the adapter's
        (``whisper_local_timeout_seconds * 1000``) and R6's line-budget precedence
        is untouched.
        """
        if self.providers.asr != "whisper_local":
            return self
        floor_ms = int(self.providers.whisper_local_timeout_seconds * 1000)
        configured_ms = int(self.failover.request_timeout_ms)
        effective_ms = max(configured_ms, floor_ms)

        if configured_ms < floor_ms:
            # Healthy: the adapter's declared floor raises the call budget.
            logger.debug(
                "whisper_local: failover budget %d ms raised to the adapter's "
                "declared floor (%d ms) -> effective %d ms; a slow-but-working "
                "decode is not cancelled by the budget.",
                configured_ms,
                floor_ms,
                effective_ms,
                extra={
                    "event": "asr_local_budget_raised_by_floor",
                    "data": {
                        "failover_request_timeout_ms": configured_ms,
                        "adapter_min_timeout_ms": floor_ms,
                        "effective_timeout_ms": effective_ms,
                    },
                },
            )
        elif floor_ms < configured_ms:
            # Genuine misconfiguration: the adapter cancels before the budget.
            logger.warning(
                "whisper_local: the adapter's own decode timeout (%d ms) is below "
                "the failover budget (%d ms; effective budget %d ms), so a "
                "slow-but-working local decode is cancelled INSIDE the adapter at "
                "%d ms with an empty error. Raise "
                "BAYAAN_PROVIDERS__WHISPER_LOCAL__TIMEOUT_SECONDS to at least %d "
                "or lower BAYAAN_FAILOVER__REQUEST_TIMEOUT_MS.",
                floor_ms,
                configured_ms,
                effective_ms,
                floor_ms,
                configured_ms,
                extra={
                    "event": "asr_local_adapter_timeout_too_short",
                    "data": {
                        "failover_request_timeout_ms": configured_ms,
                        "adapter_min_timeout_ms": floor_ms,
                        "effective_timeout_ms": effective_ms,
                        "model": self.providers.whisper_local_model,
                        "device": self.providers.whisper_local_device,
                    },
                },
            )
        return self

    # §197/§191: the public base URL worshippers actually reach the app at. When
    # set, the QR code and the operator "join" link are built from THIS value
    # instead of the incoming request's Host header. That is what makes the app
    # reachable from phones on the same Wi-Fi: behind the dev proxy the Host is
    # always 127.0.0.1, so a phone scanning the QR would otherwise be sent to an
    # address it cannot resolve. Set e.g. BAYAAN_PUBLIC_BASE_URL=http://192.168.1.20:5173
    # (empty = fall back to the request base URL, the previous behaviour).
    # ADR-0026: with BAYAAN_TLS__ENABLED=true this MUST be the https origin
    # (e.g. https://192.168.1.17:8443) - a QR code that hands the phone an http
    # URL lands it on the redirect, and a redirect cannot make a page secure for
    # a microphone prompt it never sees.
    public_base_url: str = ""


# The backend .env lives next to this module's package root (backend/.env).
# Loaded ONLY here, in get_settings(), never in a bare Settings(...) - so the
# test suite (which builds Settings directly) stays hermetic and cannot be
# perturbed by a developer's local .env (validated: direct Settings() ignores it).
_ENV_FILE = Path(__file__).resolve().parents[1] / ".env"


@lru_cache
def get_settings() -> Settings:
    if _ENV_FILE.is_file():
        # override=False: a real environment variable (BAYAAN_PROVIDERS__*, set
        # by the shell or CI) always wins over the .env file (standard dotenv).
        load_dotenv(_ENV_FILE, override=False)
    return Settings()