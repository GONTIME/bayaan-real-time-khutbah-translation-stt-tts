"""Scripture governance API (BAYAAN_MASTER_SPEC.md §42, §78, §206).

Quran/Hadith are never machine-translated live (§206): they are retrieved from
an approved store. This router lets the operator seed a reference and approve
it (§180-style governance). Only APPROVED verses are reachable by the live
router (§78); an unapproved verse is invisible live (§0 rule 8).
"""

from __future__ import annotations

from pathlib import Path
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from bayaan_server.auth.admin_auth import verify_admin
from bayaan_server.db.repository import (
    AuditLogRepository,
    GlossaryRepository,
    ScriptureRepository,
)
from bayaan_server.domain.enums import AuditAction
from bayaan_server.pipeline.normalizer import ArabicNormalizerV1
from bayaan_server.sermon.scripture import strip_quran_decoration

router = APIRouter(prefix="/api/v1/scripture", tags=["scripture"])

_REPO_ROOT = Path(__file__).resolve().parents[4]


class ScriptureUpsertRequest(BaseModel):
    kind: str  # "QURAN" | "HADITH"
    key: str   # stable source id, e.g. "2:255"
    arabic: str
    translations: dict[str, str] = {}
    surah: str = ""
    ayah: str = ""
    edition: str = ""
    license: str = ""


class ScriptureResponse(BaseModel):
    id: str
    kind: str
    key: str
    surah: str
    ayah: str
    arabic: str = ""
    normalized_arabic: str
    translations: dict[str, str]
    edition: str
    license: str
    approved: bool


class ScriptureStatsResponse(BaseModel):
    database: str
    quran_total: int
    quran_approved: int
    hadith_total: int
    hadith_approved: int
    glossary_total: int
    glossary_approved: int
    tanzil_sql_available: bool


def _normalize(arabic: str) -> str:
    # §65 decoration is stripped on BOTH sides of §76 matching so a
    # bracket-marked line still verifies against a verbatim stored verse.
    return strip_quran_decoration(ArabicNormalizerV1().normalize(arabic))


def _to_response(reference) -> ScriptureResponse:
    return ScriptureResponse(
        id=reference.id,
        kind=reference.kind,
        key=reference.key,
        surah=reference.surah,
        ayah=reference.ayah,
        arabic=getattr(reference, "arabic", "") or "",
        normalized_arabic=reference.normalized_arabic,
        translations=reference.translations or {},
        edition=reference.edition,
        license=reference.license,
        approved=reference.approved,
    )


def _validate_kind(kind: str) -> str:
    upper = kind.upper()
    if upper not in ("QURAN", "HADITH"):
        raise HTTPException(status_code=422, detail="kind must be QURAN or HADITH")
    return upper


@router.get("/stats", response_model=ScriptureStatsResponse)
async def get_stats(
    request: Request,
    _=Depends(verify_admin),
) -> ScriptureStatsResponse:
    """Return live database counts for the Scripture & Glossary governance tab."""
    state = request.app.state.service
    async with state.session_factory() as db:
        s_counts = await ScriptureRepository(db).counts()
        g_total, g_approved = await GlossaryRepository(db).counts()
    q_total, q_approved = s_counts.get("QURAN", (0, 0))
    h_total, h_approved = s_counts.get("HADITH", (0, 0))
    return ScriptureStatsResponse(
        database="ok",
        quran_total=q_total,
        quran_approved=q_approved,
        hadith_total=h_total,
        hadith_approved=h_approved,
        glossary_total=g_total,
        glossary_approved=g_approved,
        tanzil_sql_available=(_REPO_ROOT / "quran-simple.sql").is_file(),
    )


@router.post("/seed-tanzil")
async def seed_tanzil(
    request: Request,
    _=Depends(verify_admin),
) -> dict[str, int]:
    """Seed & approve Tanzil Quran SQL dumps into the configured database."""
    if not (_REPO_ROOT / "quran-simple.sql").is_file():
        raise HTTPException(
            status_code=404,
            detail="quran-simple.sql not found in repository root",
        )
    from tools.load_quran_tanzil import load as load_tanzil

    state = request.app.state.service
    return await load_tanzil(
        database_url=state.settings.database.url,
        root=_REPO_ROOT,
        approve=True,
        batch_size=500,
    )


@router.post("", response_model=ScriptureResponse, status_code=201)
async def upsert(payload: ScriptureUpsertRequest, request: Request, _=Depends(verify_admin)):
    """Seed or update a scripture reference (unapproved by default)."""
    state = request.app.state.service
    kind = _validate_kind(payload.kind)
    surah = payload.surah
    ayah = payload.ayah
    if kind == "QURAN" and not surah and not ayah and ":" in payload.key:
        parts = payload.key.split(":", 1)
        if parts[0].strip().isdigit() and parts[1].strip().isdigit():
            surah, ayah = parts[0].strip(), parts[1].strip()
    async with state.session_factory() as db:
        verse = await ScriptureRepository(db).upsert(
            kind=kind,
            key=payload.key.strip(),
            arabic=payload.arabic.strip(),
            normalized_arabic=_normalize(payload.arabic),
            translations=payload.translations,
            surah=surah,
            ayah=ayah,
            edition=payload.edition,
            license=payload.license,
            approved=False,
        )
        await AuditLogRepository(db).record(
            AuditAction.GLOSSARY_UPDATED,  # §98 nearest governance event
            metadata={"scripture": kind, "key": payload.key},
        )
        await db.commit()
    return _to_response(verse)


@router.get("", response_model=list[ScriptureResponse])
async def list_all(
    request: Request,
    kind: Optional[str] = None,
    q: Optional[str] = None,
    limit: Optional[int] = None,
    offset: int = 0,
    _=Depends(verify_admin),
):
    state = request.app.state.service
    async with state.session_factory() as db:
        verses = await ScriptureRepository(db).list_all(
            kind=_validate_kind(kind) if kind else None,
            q=q,
            limit=limit,
            offset=offset,
        )
    return [_to_response(v) for v in verses]


@router.post("/{verse_id}/approve", response_model=ScriptureResponse)
async def approve(verse_id: uuid.UUID, request: Request, _=Depends(verify_admin)):
    """§180-style governance: approval makes the verse reachable live (§78)."""
    state = request.app.state.service
    async with state.session_factory() as db:
        try:
            verse = await ScriptureRepository(db).approve(verse_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        await AuditLogRepository(db).record(
            AuditAction.SERMON_APPROVED,  # §98 governance approval trail
            target_id=verse_id,
            metadata={"scripture_key": verse.key},
        )
        await db.commit()
    return _to_response(verse)
