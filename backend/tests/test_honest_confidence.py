"""R5 — honest ASR confidence, and the measurement that shows what it costs.

Two things live here, because they answer the same question from both sides:

* the **behavioural contract** (AC-R5-1, -2, -5, -6, -7, -8, -10): no ingest path
  fabricates a confidence, the browser/text path runs the same guards as the
  audio path, the absence is named in the audit trail and counted, and no
  threshold moved to soften the consequence;
* the **measurement harness** (AC-R5-6): the before/after refusal rate on a fixed
  input set and on a replay of the pilot store's real score profile, printed as
  numbers so the report cannot be written from adjectives.

Before R5 both operator-text routes pushed a hardcoded ``asr_confidence = 0.99``
into the safety composite, so a guest-khateeb line with no alignment and no real
MT score scored **ALLOW 0.8152** on a signal nobody measured. After R5 it carries
``None`` with ``asr_ran=True`` — excluded from the composite, counted for
coverage — and the refusal it causes says so.

Not covered here, and deliberately so: the *persisted* provenance column
(``asr_scored``), the migration and the API's ``float | None`` are AC-R5-3/4/9 and
sit outside this task's file scope (db/orm.py, db/engine.py,
api/routes/sessions.py). They remain open; see the item report.
"""

from __future__ import annotations

import asyncio
import inspect
import io
import json
import sqlite3
import uuid
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bayaan_server.api.routes.sessions import _segment_response
from bayaan_server.db.engine import init_db
from bayaan_server.db.repository import LiveSegmentRepository
from bayaan_server.domain.models import LiveSegment

from bayaan_server.config import (
    AsrQualitySettings,
    DatabaseSettings,
    ProviderSettings,
    SafetySettings,
    Settings,
    ValidationSettings,
)
from bayaan_server.domain.models import ConfidenceBreakdown
from bayaan_server.domain.safety import evaluate_safety
from bayaan_server.pipeline.asr_quality import (
    ASR_PROVENANCE_DERIVED,
    ASR_PROVENANCE_PROVIDER,
    ASR_PROVENANCE_UNKNOWN,
    assess_text,
    scored_from_provenance,
)
from bayaan_server.pipeline.live_pipeline import LiveIngestService
from bayaan_server.pipeline.validators import Validator

from .conftest import make_client


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _settings(tmp_path: Path, **overrides) -> Settings:
    return Settings(
        database=DatabaseSettings(
            url=f"sqlite+aiosqlite:///{tmp_path}/{uuid.uuid4()}.db"
        ),
        providers=ProviderSettings(mock_asr_text="مرحبا بكم في مسجدنا"),
        **overrides,
    )


def _goto_live(client) -> dict:
    room = client.post("/api/v1/rooms", json={}).json()
    session = client.post(
        "/api/v1/sessions",
        json={"room_id": room["id"], "active_languages": ["it", "en"]},
    ).json()
    client.post(f"/api/v1/sessions/{session['id']}/status", json={"status": "READY"})
    client.post(f"/api/v1/sessions/{session['id']}/status", json={"status": "LIVE"})
    return session


def _honest(validation: float, translation: float | None = None) -> ConfidenceBreakdown:
    """Exactly what a text-path line hands the gate after R5."""
    return ConfidenceBreakdown(
        asr_confidence=None,
        asr_ran=True,
        translation_confidence=translation,
        alignment_confidence=None,
        validation_score=validation,
    )


def _fabricated(validation: float) -> ConfidenceBreakdown:
    """What the same line used to hand the gate (the 0.99 default)."""
    return ConfidenceBreakdown(
        asr_confidence=0.99,
        asr_ran=True,
        translation_confidence=None,
        alignment_confidence=None,
        validation_score=validation,
    )


def _audit_blocks(db_file: Path) -> list[dict]:
    con = sqlite3.connect(db_file)
    rows = con.execute(
        "select action, metadata_json from audit_log where action='SAFETY_BLOCK'"
    ).fetchall()
    con.close()
    return [{"action": a, "meta": json.loads(m)} for a, m in rows]


# ---------------------------------------------------------------------------
# AC-R5-1 / AC-R5-2 / AC-R5-5 — no fabricated default; provenance explicit
# ---------------------------------------------------------------------------


def test_text_path_supplies_no_asr_confidence() -> None:
    for fn in (LiveIngestService.ingest_text, LiveIngestService._ingest_text_locked):
        params = inspect.signature(fn).parameters
        assert params["asr_confidence"].default is None, fn.__name__
    source = inspect.getsource(
        __import__(
            "bayaan_server.pipeline.live_pipeline", fromlist=["LiveIngestService"]
        )
    )
    assert "asr_confidence: float = 0.99" not in source


def test_text_path_marks_asr_ran() -> None:
    """`None` without `asr_ran=True` would refuse the line for *coverage* — a
    different, wrong reason (AC-R5-5)."""
    settings = SafetySettings()
    # The coverage rule only runs when a translation confidence exists (the
    # pilot's real MT reports None), so activate it deliberately.
    ran = evaluate_safety(_honest(0.90, translation=0.90), settings)
    not_ran = evaluate_safety(
        ConfidenceBreakdown(
            asr_confidence=None,
            asr_ran=False,
            translation_confidence=0.90,
            alignment_confidence=None,
            validation_score=0.90,
        ),
        settings,
    )
    assert not any("insufficient verification" in r for r in ran.reasons)
    assert any("insufficient verification" in r for r in not_ran.reasons)


def test_provenance_maps_to_scored_or_unscored() -> None:
    assert scored_from_provenance(ASR_PROVENANCE_DERIVED) is True
    assert scored_from_provenance(ASR_PROVENANCE_PROVIDER) is True
    assert scored_from_provenance(ASR_PROVENANCE_UNKNOWN) is False
    assert scored_from_provenance("not-a-provenance") is None  # legacy, unknown


# ---------------------------------------------------------------------------
# AC-R5-6 / AC-R5-8 — the decision the item exists to change
# ---------------------------------------------------------------------------


def test_operator_text_line_is_not_rescued_by_a_fabricated_score() -> None:
    settings = SafetySettings()
    fabricated = evaluate_safety(_fabricated(0.70), settings)
    honest = evaluate_safety(_honest(0.70), settings)
    assert fabricated.decision.value == "ALLOW"
    assert round(fabricated.overall_confidence, 4) == 0.8152
    assert honest.decision.value == "FALLBACK"
    assert round(honest.overall_confidence, 4) == 0.6475


def test_guest_line_without_a_score_is_fallback() -> None:
    """And nobody may 'fix' that by moving a threshold (AC-R5-8)."""
    settings = SafetySettings()
    assert settings.overall_min_confidence == 0.75
    assert settings.min_active_signals == 3
    assert settings.coverage_factor_floor == 0.85
    decision = evaluate_safety(_honest(0.70), settings)
    assert decision.decision.value == "FALLBACK"
    assert any("overall_confidence below" in r for r in decision.reasons)
    # A clean line is still allowed: the fix refuses warned lines, not all lines.
    assert evaluate_safety(_honest(0.90), settings).decision.value == "ALLOW"


# ---------------------------------------------------------------------------
# AC-R5-7 — the compensating measure: a reason, a counter, unchanged text
# ---------------------------------------------------------------------------


def test_refusal_reason_names_the_absent_signal(tmp_path: Path) -> None:
    db_file = tmp_path / "e2e.db"
    settings = Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{db_file}"),
        providers=ProviderSettings(mock_asr_text="مرحبا بكم في مسجدنا"),
        # Test-local override that forces the *gate* (not the validator) to
        # refuse, so the absent-score branch is exercised. No production
        # threshold is touched anywhere.
        safety=SafetySettings(overall_min_confidence=0.99),
    )
    with make_client(settings) as client:
        session = _goto_live(client)
        resp = client.post(
            f"/api/v1/sessions/{session['id']}/transcript",
            json={
                "arabic": "الحمد لله رب العالمين",
                "client_utterance_id": str(uuid.uuid4()),
            },
        )
        assert resp.status_code == 200, resp.text
        blocks = _audit_blocks(db_file)
    assert blocks, "the forced refusal must write an audit row"
    reasons = " ".join(b["meta"].get("reason", "") for b in blocks)
    assert "asr_score_unavailable" in reasons
    assert all(b["meta"].get("asr_provenance") == ASR_PROVENANCE_UNKNOWN for b in blocks)


def test_fallback_counter_increments(tmp_path: Path) -> None:
    settings = Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/metrics.db"),
        providers=ProviderSettings(mock_asr_text="مرحبا بكم في مسجدنا"),
        safety=SafetySettings(overall_min_confidence=0.99),
    )
    with make_client(settings) as client:
        session = _goto_live(client)
        client.post(
            f"/api/v1/sessions/{session['id']}/transcript",
            json={
                "arabic": "الحمد لله رب العالمين",
                "client_utterance_id": str(uuid.uuid4()),
            },
        )
        metrics = client.get("/metrics").text
    assert "bayaan_captions_fallback_no_asr_score_total" in metrics


def test_worshipper_text_is_still_the_localized_fallback(tmp_path: Path) -> None:
    db_file = tmp_path / "fallback.db"
    settings = Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{db_file}"),
        providers=ProviderSettings(mock_asr_text="مرحبا بكم في مسجدنا"),
        safety=SafetySettings(overall_min_confidence=0.99),
    )
    with make_client(settings) as client:
        session = _goto_live(client)
        client.post(
            f"/api/v1/sessions/{session['id']}/transcript",
            json={
                "arabic": "الحمد لله رب العالمين",
                "client_utterance_id": str(uuid.uuid4()),
            },
        )
        con = sqlite3.connect(db_file)
        targets = con.execute(
            "select lang, text, state, route from caption_targets"
        ).fetchall()
        con.close()
    assert targets
    for lang, text, state, _route in targets:
        assert state == "unavailable"
        assert "asr" not in text.lower()
        if lang == "it":
            assert text == "Traduzione non disponibile"
        if lang == "en":
            assert text == "Translation unavailable"


# ---------------------------------------------------------------------------
# D-01 — the text path now runs the same quality guards as the audio path
# ---------------------------------------------------------------------------


def test_text_path_quality_guards() -> None:
    quality = AsrQualitySettings()
    arabic = assess_text("الحمد لله رب العالمين", settings=quality)
    assert arabic.usable is True
    assert arabic.provenance == ASR_PROVENANCE_UNKNOWN
    drifted = assess_text(
        "The quality of. The translation itself is how it picks up.", settings=quality
    )
    assert drifted.usable is False
    assert drifted.reason == "not_arabic"
    assert assess_text("[MOCK-ASR-UNAVAILABLE]", settings=quality).usable is True


def test_arabic_marks_and_digits_alone_are_not_a_khutbah_line() -> None:
    """Repair F5: the Arabic *block* is not the Arabic *letters*.

    Two cases the old ``[\u0600-\u06FF]`` class got wrong:

    * **harakat + Arabic-Indic digits** (``\u064B\u064C\u06F1\u06F2``) are block
      characters with no letter — the old class called this Arabic; the new one
      refuses it. (Note: ``\u0670`` superscript alef *is* inside the mandated
      ``\u066E-\u06D3`` range, so it counts as a letter — the range is part of
      the contract, and the test pins that too.)
    * a letter from the **extended range** (``\u06D2`` yeh barree) is Arabic, so
      the guard does not reject Urdu/Persian text that uses it.
    """
    quality = AsrQualitySettings()
    marks_and_digits = assess_text("\u064B\u064C\u06F1\u06F2", settings=quality)
    assert marks_and_digits.usable is False
    assert marks_and_digits.reason == "not_arabic"
    extended = assess_text("\u06D2 \u06D2", settings=quality)
    assert extended.usable is True, "U+06D2 (yeh barree) is a letter"
    superscript = assess_text("\u0670 \u0670", settings=quality)
    assert superscript.usable is True, "U+0670 is inside the contract's 066E-06D3 range"


def test_latin_only_operator_line_is_not_captioned(tmp_path: Path) -> None:
    """End-to-end: the browser path's stored English-drift lines are refused now."""
    db_file = tmp_path / "drift.db"
    settings = Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{db_file}"),
        providers=ProviderSettings(mock_asr_text="مرحبا بكم في مسجدنا"),
    )
    with make_client(settings) as client:
        session = _goto_live(client)
        resp = client.post(
            f"/api/v1/sessions/{session['id']}/transcript",
            json={
                "arabic": "Cupcake ridiculous",
                "client_utterance_id": str(uuid.uuid4()),
            },
        )
        # No caption is produced: the line is rejected as not-Arabic, the room
        # gets the §134 fallback, and nothing is stored as a segment.
        assert resp.status_code == 422
        con = sqlite3.connect(db_file)
        degraded = con.execute(
            "select metadata_json from audit_log where action='DEGRADED'"
        ).fetchall()
        segments = con.execute("select count(*) from live_segments").fetchone()[0]
        con.close()
    assert segments == 0, "an unreadable line must not become a stored segment"
    assert any("not_arabic" in m[0] for m in degraded), degraded


# ---------------------------------------------------------------------------
# The measurement harness (AC-R5-6) — numbers, before and after
# ---------------------------------------------------------------------------

#: The pilot store's real asr_confidence distribution (r2-15 §1 row 12), with the
#: provenance R5's model assigns to each population:
#:
#: * ``0.99`` (368) — the fabricated text-path constant: **unknown** provenance,
#:   i.e. score-less after R5, so the line moves.
#: * ``0.95`` (89)     — the mock provider's *declared* score: **provider_declared**,
#:   still a score after R5, so the line does **not** move. (R5 repair F1: the
#:   first version of this harness modelled all 476 rows as score-less and
#:   reported "all 476 change" — a defensible worst case, but not the replay.)
#: * ``0.0`` (19)      — the absent sentinel: **unknown**, so it moves from a
#:   floor BLOCK to an honest FALLBACK.
STORED_PROFILE = (
    ("text path, fabricated 0.99", 0.99, 368, "unknown"),
    ("mock provider, 0.95", 0.95, 89, "provider_declared"),
    ("absent sentinel, 0.0", 0.0, 19, "unknown"),
)

#: A fixed, deterministic set of validator outcomes for a general khutbah line:
#: 1.0 clean, 0.70 one MEDIUM warning, 0.50 one HIGH warning.
VALIDATION_OUTCOMES = (
    ("clean line", 1.0, 6),
    ("one MEDIUM warning", 0.70, 4),
    ("one HIGH warning", 0.50, 2),
)


def _decide(asr: float | None, validation: float, settings: SafetySettings) -> str:
    return evaluate_safety(
        ConfidenceBreakdown(
            asr_confidence=asr,
            asr_ran=True,
            translation_confidence=None,
            alignment_confidence=None,
            validation_score=validation,
        ),
        settings,
    ).decision.value


def test_stored_profile_before_and_after() -> None:
    """The replay, per stored row's *provenance* — not a worst-case bound.

    R5 repair F1: the earlier version modelled all 476 rows as score-less and
    asserted 476 changes. Under R5's own provenance model only the 368 fabricated
    text-path rows and the 19 sentinel rows (387) change; the 89 mock rows keep a
    provider-declared score and are unchanged. ``476`` remains a legitimate
    *worst-case bound* (if every stored row had been score-less), and the report
    states both numbers.
    """
    settings = SafetySettings()
    changed = 0
    unchanged = 0
    lines = []
    for label, value, count, provenance in STORED_PROFILE:
        before = _decide(value, 0.70, settings)
        after = (
            _decide(value, 0.70, settings)
            if provenance != "unknown"
            else _decide(None, 0.70, settings)
        )
        if before != after:
            changed += count
        else:
            unchanged += count
        lines.append(
            f"{label:26s} prov={provenance:17s} before={before:9s} "
            f"after={after:9s} rows={count}"
        )
    with redirect_stdout(io.StringIO()):
        print("\n".join(lines))
    print("\n".join(lines))
    assert changed == 387, "368 fabricated + 19 sentinel; the 89 mock rows keep a score"
    assert unchanged == 89
    assert changed + unchanged == 476


def test_fixed_input_set_net_refusal_rate() -> None:
    settings = SafetySettings()
    total = refused_before = refused_after = 0
    for _label, validation, count in VALIDATION_OUTCOMES:
        for _ in range(count):
            total += 1
            if _decide(0.99, validation, settings) != "ALLOW":
                refused_before += 1
            if _decide(None, validation, settings) != "ALLOW":
                refused_after += 1
    lines = [
        f"fixed set: {total} lines | refused before R5: {refused_before} "
        f"({100 * refused_before / total:.0f} %) | after R5: {refused_after} "
        f"({100 * refused_after / total:.0f} %)"
    ]
    # R4 counterfactual, re-derived after R4 landed (repair F4). The original
    # figure ("ur = BLOCK" for a *correct* Urdu rendering) is stale: R4 added the
    # lexicons, so the question is now whether the validator separates a genuine
    # negation from a missing one. It does, in both languages:
    validator = Validator(ValidationSettings())
    source = "لا إله إلا الله وحده لا شريك له"
    pairs = {
        "ur+marker": ("ur", "اللہ کے سوا کوئی معبود نہیں، وہ اکیلا ہے، اس کا کوئی شریک نہیں"),
        "ur-no-marker": ("ur", "اللہ ایک ہے، وہ اکیلا ہے، اس کا کوئی ساتھی ہے"),
        "en+marker": ("en", "There is no god but Allah alone, without partner"),
        "en-no-marker": ("en", "Allah is one, he is alone, he has a partner"),
    }
    verdicts = {}
    for label, (lang, target) in pairs.items():
        verdict = validator.validate(source, target, lang)
        verdicts[label] = (verdict.decision.value, [w.code for w in verdict.warnings])
    lines.append("negation (post-R4): " + " | ".join(
        f"{k}={v[0]}" for k, v in verdicts.items()
    ))
    with redirect_stdout(io.StringIO()):
        print("\n".join(lines))
    print("\n".join(lines))
    assert refused_before < refused_after
    # 12 lines: 6 clean, 4 MEDIUM, 2 HIGH. Before: the fabricated 0.99 rescued
    # the MEDIUM lines and the HIGH ones still failed (0.7458 < 0.75) -> 2.
    # After: every warned line fails, clean lines pass -> 6.
    assert (refused_before, refused_after) == (2, 6)
    # A genuine negation must not block; a missing one must (both languages).
    assert verdicts["ur+marker"][0] == "ALLOW", verdicts["ur+marker"]
    assert verdicts["ur-no-marker"][0] == "BLOCK", verdicts["ur-no-marker"]
    assert "negation_flip" in verdicts["ur-no-marker"][1]
    assert verdicts["en+marker"][0] == "ALLOW"
    assert verdicts["en-no-marker"][0] == "BLOCK"


# ---------------------------------------------------------------------------
# R5b — the persisted and served halves (AC-R5-3, AC-R5-4, AC-R5-9)
# ---------------------------------------------------------------------------


def _run(coro):
    return asyncio.run(coro)


def test_persisted_segment_distinguishes_absent_from_zero(tmp_path: Path) -> None:
    """The row must state that 0.0 is a sentinel, not a measurement."""

    async def scenario():
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/r5b.db")
        await init_db(engine)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as db:
            repo = LiveSegmentRepository(db)
            absent = LiveSegment(
                session_id=uuid.uuid4(),
                sequence=0,
                raw_arabic="الحمد لله",
                normalized_arabic="الحمد لله",
                asr_confidence=0.0,   # the documented sentinel handed over by the pipeline
                alignment_confidence=0.0,
            )
            measured = LiveSegment(
                session_id=absent.session_id,
                sequence=1,
                raw_arabic="الحمد لله رب العالمين",
                normalized_arabic="الحمد لله رب العالمين",
                asr_confidence=0.42,
                alignment_confidence=0.0,
            )
            explicit_false = LiveSegment(
                session_id=absent.session_id,
                sequence=2,
                raw_arabic="نص",
                normalized_arabic="نص",
                asr_confidence=0.42,
                asr_scored=False,     # an explicit domain value always wins
                alignment_confidence=0.0,
            )
            for seg in (absent, measured, explicit_false):
                await repo.create(seg)
            await db.commit()
            rows = await repo.list_for_session(absent.session_id)
        await engine.dispose()
        return {r.sequence: r for r in rows}

    by_seq = _run(scenario())
    assert by_seq[0].asr_scored is False, "0.0 from the writer is the sentinel"
    assert by_seq[0].asr_confidence == 0.0
    assert by_seq[1].asr_scored is True
    assert by_seq[1].asr_confidence == 0.42
    assert by_seq[2].asr_scored is False, "an explicit provenance must not be overridden"


def test_api_exposes_absent_score_as_null() -> None:
    base = dict(
        id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        sequence=0,
        raw_arabic="نص",
        normalized_arabic="نص",
        content_type=SimpleNamespace(value="GENERAL"),
        source_segment_id=None,
        client_utterance_id=None,
        alignment_confidence=0.0,
    )
    absent = _segment_response(SimpleNamespace(asr_scored=False, asr_confidence=0.0, **base))
    legacy = _segment_response(SimpleNamespace(asr_scored=None, asr_confidence=0.99, **base))
    scored = _segment_response(SimpleNamespace(asr_scored=True, asr_confidence=0.42, **base))
    assert absent.asr_confidence is None, "an unscored line must not be served as 0.0"
    assert legacy.asr_confidence is None, "legacy provenance is unknown, not measured"
    assert scored.asr_confidence == 0.42
    assert SegmentResponse_field_is_optional()


def SegmentResponse_field_is_optional() -> bool:
    from bayaan_server.api.routes.sessions import SegmentResponse

    annotation = SegmentResponse.model_fields["asr_confidence"].annotation
    return "None" in str(annotation)


def test_legacy_rows_are_not_claimed_as_scored(tmp_path: Path) -> None:
    """init_db must add the column without inventing provenance for old rows."""
    db_path = tmp_path / "legacy.db"
    con = sqlite3.connect(db_path)
    con.execute(
        "CREATE TABLE live_segments ("
        " id CHAR(32) NOT NULL PRIMARY KEY, session_id CHAR(32) NOT NULL,"
        " sequence INTEGER NOT NULL, raw_arabic VARCHAR NOT NULL,"
        " normalized_arabic VARCHAR NOT NULL, content_type VARCHAR(32) NOT NULL,"
        " source_segment_id CHAR(32), asr_confidence FLOAT NOT NULL,"
        " alignment_confidence FLOAT NOT NULL, created_at DATETIME)"
    )
    con.execute(
        "INSERT INTO live_segments VALUES (?,?,0,?,?,?,NULL,?,?,?)",
        (uuid.uuid4().hex, uuid.uuid4().hex, "نص", "نص", "GENERAL", 0.99, 0.0,
         "2026-10-25 10:00:00"),
    )
    con.commit()
    con.close()

    async def migrate():
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
        await init_db(engine)
        await engine.dispose()

    _run(migrate())
    con = sqlite3.connect(db_path)
    scored, confidence = con.execute(
        "select asr_scored, asr_confidence from live_segments"
    ).fetchone()
    con.close()
    assert scored is None, "a legacy row must keep NULL provenance, not a guess"
    assert confidence == 0.99, "the historical value is preserved, never rewritten"


def test_migration_is_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "twice.db"

    async def scenario():
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
        await init_db(engine)
        await init_db(engine)  # second run must be a no-op, not an error
        async with engine.connect() as conn:
            cols = (await conn.exec_driver_sql("PRAGMA table_info(live_segments)")).fetchall()
        await engine.dispose()
        return cols

    cols = _run(scenario())
    names = {row[1]: row for row in cols}
    assert "asr_scored" in names, "the additive column must exist after init_db"
    assert names["asr_scored"][3] == 0, "the new column is nullable"
    assert names["asr_confidence"][3] == 1, "the existing NOT NULL column is untouched"


def test_asr_scored_derivation_is_sound() -> None:
    """0.0 cannot be a derived score: exp(avg_logprob) is clamped above zero."""
    from bayaan_server.pipeline.asr_quality import estimate_confidence

    floor = estimate_confidence(-5.0, None, None)
    assert floor is not None and floor > 0.0, (
        "a derived score is exp(max(-5.0, logprob)) > 0, so 0.0 can only be the sentinel"
    )


def test_no_threshold_moved() -> None:
    """R5 must not 'restore the rate' by moving a number (AC-R5-8)."""
    settings = SafetySettings()
    assert settings.overall_min_confidence == 0.75
    assert settings.min_active_signals == 3
    assert settings.coverage_factor_floor == 0.85
    assert settings.asr_min_confidence == 0.60

def test_segments_endpoint_serves_null_for_an_unscored_line(tmp_path: Path) -> None:
    """End-to-end proof of AC-R5-4 through the real route (not just the mapper)."""
    db_file = tmp_path / "api.db"
    settings = Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{db_file}"),
        providers=ProviderSettings(mock_asr_text="مرحبا بكم في مسجدنا"),
    )
    with make_client(settings) as client:
        session = _goto_live(client)
        posted = client.post(
            f"/api/v1/sessions/{session['id']}/transcript",
            json={
                "arabic": "الحمد لله رب العالمين",
                "client_utterance_id": str(uuid.uuid4()),
            },
        )
        assert posted.status_code == 200, posted.text
        listed = client.get(f"/api/v1/sessions/{session['id']}/segments").json()
    assert len(listed) == 1
    assert listed[0]["asr_confidence"] is None, (
        "the operator text path runs no recogniser; serving 0.0 would be a lie"
    )
    # And the raw row still carries the documented sentinel beside its provenance.
    con = sqlite3.connect(db_file)
    row = con.execute("select asr_confidence, asr_scored from live_segments").fetchone()
    con.close()
    assert row == (0.0, 0), row
