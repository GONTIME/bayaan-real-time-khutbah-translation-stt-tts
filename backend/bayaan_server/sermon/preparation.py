"""Sermon preparation service (BAYAAN_MASTER_SPEC.md §75, §119, §155).

Flow: upload -> parse -> segment -> classify -> version (content hash)
-> draft translations per target language. Status: DRAFT -> REVIEW ->
APPROVED -> PUBLISHED (§119); publish snapshots the content hash (§41
immutable published translations).
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib

from bayaan_server.config import Settings
from bayaan_server.db.repository import (
    GlossaryRepository,
    PublishedImmutableError,
    ScriptureRepository,
    SermonRepository,
)
from bayaan_server.domain.enums import ContentType, SermonStatus
from bayaan_server.domain.sermon import SermonSegment, SermonVersion, TranslationDraft
from bayaan_server.pipeline.classifier import RuleContentDetector
from bayaan_server.pipeline.normalizer import ArabicNormalizerV1
from bayaan_server.providers.interfaces import TranslationProvider
from bayaan_server.sermon.glossary import glossary_version
from bayaan_server.sermon.parsers import parse_document
from bayaan_server.sermon.scripture import ScriptureMatcher
from bayaan_server.sermon.segmenter import segment_text


def content_hash(normalized_segments: list[str]) -> str:
    """§155: sha256 over the canonical normalized segment form."""
    digest = hashlib.sha256()
    for segment in normalized_segments:
        digest.update(b"\x00")
        digest.update(segment.encode("utf-8"))
    return digest.hexdigest()


@dataclasses.dataclass(frozen=True)
class DraftGenerationResult:
    """Outcome of one ``generate_drafts`` pass (§75).

    ``created`` counts new drafts written this pass; ``skipped`` counts
    segment/language pairs that already had a draft and were left untouched
    (§169/§41: a human correction or approval is never silently overwritten).
    ``total`` is the full matrix size for the version.
    """

    created: int
    skipped: int

    @property
    def total(self) -> int:
        return self.created + self.skipped


class PreparationService:
    def __init__(
        self,
        settings: Settings,
        sermons: SermonRepository,
        glossary: GlossaryRepository,
        translation: TranslationProvider,
        scripture: ScriptureRepository | None = None,
    ) -> None:
        self._settings = settings
        self._sermons = sermons
        self._glossary = glossary
        self._translation = translation
        self._scripture = scripture
        self._normalizer = ArabicNormalizerV1()
        self._detector = RuleContentDetector()

    async def ingest(
        self, title: str, filename: str, data: bytes,
        imam_ref: str | None = None,
    ) -> SermonVersion:
        """Upload a document and prepare version 1 (DRAFT) with segments."""
        limits = self._settings.sermon
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if ext not in limits.allowed_extensions:
            from bayaan_server.sermon.parsers import UnsupportedDocumentError

            raise UnsupportedDocumentError(
                f"{filename}: unsupported extension (allowed: "
                f"{limits.allowed_extensions})"
            )
        if len(data) > limits.max_upload_bytes:
            from bayaan_server.sermon.parsers import UnsupportedDocumentError

            raise UnsupportedDocumentError(
                f"{filename}: {len(data)} bytes exceeds "
                f"{limits.max_upload_bytes} byte limit"
            )
        text = parse_document(data, filename)
        texts = segment_text(text, limits)
        sermon = await self._sermons.create_sermon(
            title, source_file_name=filename, imam_ref=imam_ref
        )
        normalized = [self._normalizer.normalize(t) for t in texts]
        version = await self._sermons.create_version(
            sermon.id, content_hash(normalized), status=SermonStatus.DRAFT,
        )
        segments = [
            SermonSegment(
                sermon_version_id=version.id,
                segment_order=i,
                arabic=raw,
                normalized_arabic=norm,
                content_type=ContentType.GENERAL,  # refined below via detector
                source_ref=f"{filename}#para{i}",
            )
            for i, (raw, norm) in enumerate(zip(texts, normalized, strict=False))
        ]
        for seg, raw, norm in zip(segments, texts, normalized, strict=False):
            seg.content_type = self._detector.detect(raw)
            seg.normalized_arabic = norm
        await self._sermons.add_segments(version.id, segments)
        return version


    async def generate_drafts(
        self, version_id: object
    ) -> DraftGenerationResult:
        """Translate every segment to each target language (§75 drafts).

        Idempotent: a segment/language pair that already has a draft is left
        untouched (§169/§41 - a human correction or approval is never silently
        overwritten by a re-run), so re-clicking "Generate drafts" only fills
        the gaps and reports how many were created vs already present.

        Provenance (§69) travels on every draft: provider, model,
        prompt version, glossary g{N}, retrieval version.
        """
        import uuid as _uuid

        vid = (
            version_id
            if isinstance(version_id, _uuid.UUID)
            else _uuid.UUID(str(version_id))
        )
        version = await self._sermons.get_version(vid)
        if version is None:
            raise ValueError("sermon version not found")
        if version.status is SermonStatus.PUBLISHED:
            # §41: a published version is frozen - never regenerate its drafts,
            # even as a no-op. Surfaced as 409 by the route.
            raise PublishedImmutableError("published versions are immutable")
        revision = await self._glossary.current_revision()
        segments = await self._sermons.list_segments(vid)
        drafts_by_seg = await self._sermons.list_drafts_for_version(vid)
        languages = self._settings.languages.target_languages
        matcher: ScriptureMatcher | None = None
        if self._scripture is not None:
            quran_refs = await self._scripture.list_approved("QURAN")
            if quran_refs:
                matcher = ScriptureMatcher(self._settings.scripture, quran_refs)

        gv = glossary_version(revision)
        skipped = 0
        # Build all drafts before writing anything so SQLite holds ZERO write
        # lock during MT calls and a 503 rolls back atomically (no partial writes).
        immediate_drafts: list[TranslationDraft] = []
        mt_jobs: list[tuple[SermonSegment, str]] = []

        for segment in segments:
            existing = {d.language for d in drafts_by_seg.get(segment.id, ())}
            # §206: never machine-translate Quran (bracketed OR unmarked store match).
            quran_match = None
            is_quran_segment = segment.content_type == ContentType.QURAN
            if matcher is not None:
                detected = matcher.detect(segment.normalized_arabic)
                if detected.verified and detected.reference is not None:
                    quran_match = detected
                    is_quran_segment = True
                elif detected.partial and detected.reference is not None:
                    is_quran_segment = True
                else:
                    partial = matcher.detect_partial(segment.normalized_arabic)
                    if partial.reference is not None:
                        is_quran_segment = True

            for language in languages:
                if language in existing:
                    # §169/§41: never overwrite an existing draft on re-run.
                    skipped += 1
                    continue
                if segment.content_type == ContentType.UNKNOWN:
                    immediate_drafts.append(
                        TranslationDraft(
                            segment_id=segment.id,
                            language=language,
                            text=segment.arabic,
                            provider=self._settings.providers.translation,
                            model="",
                            prompt_version="not-translated",
                            glossary_version=gv,
                            retrieval_version="none",
                        )
                    )
                elif is_quran_segment:
                    # §206: pull approved store translation when verified; never call LLM MT
                    # on Quran segments. Unverified Quran remains a non-MT passthrough so
                    # review_panel surfaces BLOCK: scripture_unverified for governance.
                    approved_text = (
                        quran_match.approved_translation(language)
                        if quran_match is not None
                        else None
                    )
                    if (
                        approved_text
                        and quran_match is not None
                        and quran_match.reference is not None
                    ):
                        immediate_drafts.append(
                            TranslationDraft(
                                segment_id=segment.id,
                                language=language,
                                text=approved_text,
                                provider="scripture_store",
                                model="",
                                prompt_version="approved-scripture",
                                glossary_version=gv,
                                retrieval_version=quran_match.reference.key,
                            )
                        )
                    else:
                        immediate_drafts.append(
                            TranslationDraft(
                                segment_id=segment.id,
                                language=language,
                                text=segment.arabic,
                                provider="scripture_store",
                                model="",
                                prompt_version="scripture-unverified",
                                glossary_version=gv,
                                retrieval_version="none",
                            )
                        )
                else:
                    mt_jobs.append((segment, language))

        mt_drafts: list[TranslationDraft] = []
        if mt_jobs:
            provider_name = (self._settings.providers.translation or "").lower()
            if (
                "cloud" in provider_name
                or "openrouter" in provider_name
                or "openai" in provider_name
            ):
                width = 6
            elif "ollama" in provider_name or "libre" in provider_name:
                width = 2
            else:
                width = 4
            sem = asyncio.Semaphore(width)

            async def _translate_one(seg: SermonSegment, lang: str) -> TranslationDraft:
                async with sem:
                    result = await self._translation.translate(seg.arabic, "ar", lang)
                return TranslationDraft(
                    segment_id=seg.id,
                    language=lang,
                    text=result.text,
                    provider=result.provider,
                    model=result.model,
                    prompt_version=result.prompt_version,
                    glossary_version=gv,
                    retrieval_version=result.retrieval_version,
                )

            tasks = [asyncio.create_task(_translate_one(s, lang)) for s, lang in mt_jobs]
            try:
                mt_drafts = list(await asyncio.gather(*tasks))
            except BaseException:
                for t in tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise

        all_new = immediate_drafts + mt_drafts
        if all_new:
            await self._sermons.save_drafts_bulk(vid, all_new)
        return DraftGenerationResult(created=len(all_new), skipped=skipped)
