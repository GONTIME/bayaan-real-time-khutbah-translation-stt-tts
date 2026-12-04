"""Telegram caption mirror (ADR-0016; §107, §134, §149, §186).

Mirrors every finalized caption line - the SAME post-gate event the room
WebSocket receives - to a Telegram bot chat or channel as "source language +
text of translated languages".

Delivery is best-effort and never blocks the live path (§107):
``enqueue_caption`` appends to a priority dual queue (primary mirror queue is
isolated from per-subscriber DMs so a large subscriber list can never evict
mirror captions), and an event-driven asyncio worker (0 idle wakeups) drains
mirror jobs first via a pooled ``httpx.AsyncClient``.

The bot token is a secret: it is never logged, and every error string is
scrubbed of it before it leaves this module.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass

import httpx

from bayaan_server.config import Settings
from bayaan_server.domain.languages import LANGUAGE_CATALOG
from bayaan_server.logging_setup import get_logger
from bayaan_server.metrics import MetricsRegistry
from bayaan_server.providers._http import LoopScopedHttpClient

logger = get_logger(__name__)

# Telegram's hard limit for one message. A caption line is far shorter, but a
# batch or a long translation must never be silently truncated.
MAX_MESSAGE_CHARS = 4096

# Bounded retry budget (§54 spirit): the worker drains a live mirror, so a wait
# is always capped rather than taken from Telegram verbatim.
_MAX_RETRY_SLEEP_SECONDS = 5.0
_RETRY_BACKOFF_SECONDS = 0.5

_LANGUAGE_LABELS = {entry.code: entry.endonym for entry in LANGUAGE_CATALOG}

# Escape sets for the opt-in parse modes. Plain text (the default) needs none:
# Arabic carrying <, & or * can never break a message without a parse_mode.
_HTML_ESCAPES = {"&": "&amp;", "<": "&lt;", ">": "&gt;"}
_MARKDOWN_V2_SPECIALS = "\\_*[]()~`>#+-=|{}.!"


class TelegramDeliveryError(RuntimeError):
    """A send that failed after the bounded retries (never carries the token)."""


class _RateLimited(TelegramDeliveryError):
    """HTTP 429 with the ``retry_after`` Telegram asked for (seconds)."""

    def __init__(self, retry_after: float) -> None:
        super().__init__(f"rate limited (retry_after={retry_after})")
        self.retry_after = retry_after


@dataclass
class _Job:
    """One queued message. ``text`` is already formatted (and escaped).

    ``chat_id`` empty means the configured mirror chat/channel; a subscriber
    message carries its own chat id (ADR-0020).
    """

    text: str
    chat_id: str = ""


class _TelegramDualQueue:
    """Priority dual-queue separating primary mirror captions from subscriber DMs.

    Exposes a deque-compatible interface (``__len__``, ``__bool__``, ``__iter__``,
    ``popleft``, ``clear``, ``maxlen``) so callers and tests iterate/drain seamlessly
    while guaranteeing that subscriber fan-out can never evict mirror captions and
    mirror captions always drain ahead of subscriber DMs.
    """

    def __init__(self, mirror_maxsize: int, subscriber_maxsize: int) -> None:
        self.maxlen = mirror_maxsize
        self._mirror: deque[_Job] = deque(maxlen=mirror_maxsize)
        self._subscribers: deque[_Job] = deque(maxlen=max(1, subscriber_maxsize))

    def enqueue_mirror(self, job: _Job) -> bool:
        """Append a mirror job; returns True if an older mirror job was evicted."""
        dropped = len(self._mirror) == self._mirror.maxlen
        self._mirror.append(job)
        return dropped

    def enqueue_subscriber(self, job: _Job) -> bool:
        """Append a subscriber DM job; returns True if an older DM job was evicted."""
        dropped = len(self._subscribers) == self._subscribers.maxlen
        self._subscribers.append(job)
        return dropped

    def popleft(self) -> _Job:
        if self._mirror:
            return self._mirror.popleft()
        return self._subscribers.popleft()

    def clear(self) -> None:
        self._mirror.clear()
        self._subscribers.clear()

    def __len__(self) -> int:
        return len(self._mirror) + len(self._subscribers)

    def __bool__(self) -> bool:
        return bool(self._mirror or self._subscribers)

    def __iter__(self):
        yield from self._mirror
        yield from self._subscribers


def _escape(text: str, parse_mode: str) -> str:
    """Escape a message body for the configured parse mode (no-op by default)."""
    mode = (parse_mode or "").strip().lower()
    if mode == "html":
        for raw, entity in _HTML_ESCAPES.items():
            text = text.replace(raw, entity)
        return text
    if mode == "markdownv2":
        for char in _MARKDOWN_V2_SPECIALS:
            text = text.replace(char, f"\\{char}")
        return text
    return text


def _chunks(text: str, limit: int = MAX_MESSAGE_CHARS) -> list[str]:
    """Split at line boundaries so a long line set still delivers (§149 bounds)."""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


class TelegramNotifier:
    """Bounded, non-blocking caption mirror for a bot chat or channel.

    Inert unless ``telegram.enabled`` AND both ``bot_token`` and ``chat_id`` are
    set - the same "off by default, explicit opt-in" posture as TTS (§201).
    """

    def __init__(self, settings: Settings, metrics: MetricsRegistry) -> None:
        self._cfg = settings.telegram
        self._languages = settings.languages
        self._metrics = metrics
        sub_cap = max(self._cfg.queue_maxsize * 4, self._cfg.subscribers_max)
        self._queue = _TelegramDualQueue(self._cfg.queue_maxsize, sub_cap)
        self._http = LoopScopedHttpClient()
        self._wake: asyncio.Event | None = None
        self._wake_loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self._closed = False
        self._last_sent_monotonic_ms: float | None = None
        self._subscribers: list[tuple[str, tuple[str, ...], bool]] = []

    def _get_wake(self) -> asyncio.Event:
        loop = asyncio.get_running_loop()
        if self._wake is None or self._wake_loop is not loop:
            self._wake = asyncio.Event()
            self._wake_loop = loop
        return self._wake

    def _signal_wake(self) -> None:
        ev = self._wake
        loop = self._wake_loop
        if ev is None or loop is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            ev.set()
        else:
            loop.call_soon_threadsafe(ev.set)

    # -- configuration surface ------------------------------------------------
    @property
    def enabled(self) -> bool:
        """True only when explicitly configured (§184: no silent assumptions)."""
        return bool(self._cfg.enabled and self._cfg.bot_token and self._cfg.chat_id)

    @property
    def queue_depth(self) -> int:
        return len(self._queue)

    # -- subscribers (ADR-0020) ----------------------------------------------
    def set_subscribers(
        self, entries: list[tuple[str, list[str] | tuple[str, ...], bool]]
    ) -> None:
        """Replace the in-memory subscriber list."""
        self._subscribers = [
            (str(chat_id), tuple(languages or ()), bool(include_source))
            for chat_id, languages, include_source in entries
        ][: self._cfg.subscribers_max]

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    @property
    def configured(self) -> dict:
        """Token-free description for diagnostics (never leaks the secret)."""
        return {
            "enabled": self._cfg.enabled,
            "active": self.enabled,
            "chat_id_set": bool(self._cfg.chat_id),
            "send_captions": self._cfg.send_captions,
            "queue_maxsize": self._cfg.queue_maxsize,
            "queue_depth": len(self._queue),
            "include_source": self._cfg.include_source,
            "include_room_code": self._cfg.include_room_code,
            "skip_unavailable": self._cfg.skip_unavailable,
            "parse_mode": self._cfg.parse_mode,
            "subscriptions_enabled": self._cfg.subscriptions_enabled,
            "subscribers": len(self._subscribers),
            "subscribers_max": self._cfg.subscribers_max,
        }

    # -- message formatting ---------------------------------------------------
    def format_caption(
        self,
        event: dict,
        room_code: str | None = None,
        languages: tuple[str, ...] | list[str] | None = None,
        include_source: bool | None = None,
        title: str | None = None,
    ) -> str:
        """Render one caption event as a mirror message (§0 rule 8: honest)."""
        lines: list[str] = []
        if self._cfg.include_room_code and room_code:
            who = f"{title} · room {room_code}" if title else f"room {room_code}"
            lines.append(f"Bayaan · {who} · line #{event.get('sequence', 0)}")

        wants_source = (
            self._cfg.include_source if include_source is None else include_source
        )
        if wants_source:
            source = str(event.get("arabic") or "").strip()
            if source:
                lines.append(
                    f"{self._label(self._languages.source_language)}: {source}"
                )

        targets = event.get("targets") or {}
        if languages is None:
            ordered = [
                lang for lang in self._languages.target_languages if lang in targets
            ]
            ordered += [lang for lang in targets if lang not in ordered]
        else:
            ordered = [lang for lang in languages if lang in targets]
        for lang in ordered:
            entry = targets.get(lang) or {}
            if self._cfg.skip_unavailable and entry.get("state") == "unavailable":
                continue
            text = str(entry.get("text") or "").strip()
            if not text:
                continue
            lines.append(f"{self._label(lang)}: {text}")

        return _escape("\n".join(lines), self._cfg.parse_mode)

    @staticmethod
    def _label(language: str) -> str:
        """``ar (العربية)`` - the ISO code first, endonym in parentheses."""
        label = _LANGUAGE_LABELS.get(language)
        return f"{language} ({label})" if label else language

    # -- enqueue (never blocks the live path, §107) ---------------------------
    def enqueue_caption(
        self, event: dict, room_code: str | None = None, title: str | None = None
    ) -> bool:
        """Queue one caption line for the mirror and for its subscribers."""
        if not self.enabled or not self._cfg.send_captions or self._closed:
            return False
        queued = False
        text = self.format_caption(event, room_code, title=title)
        if text.strip():
            queued = self._enqueue(text)
        mirror_chat = (self._cfg.chat_id or "").strip()
        seen: set[str] = set()
        for chat_id, languages, include_source in self._subscribers:
            chat_id = str(chat_id).strip()
            if not chat_id or chat_id in seen:
                continue
            seen.add(chat_id)
            if chat_id == mirror_chat:
                continue
            body = self.format_caption(
                event,
                room_code,
                languages=languages,
                include_source=include_source,
                title=title,
            )
            if body.strip():
                queued = self._enqueue(body, chat_id=chat_id) or queued
        return queued

    def enqueue_text(self, text: str) -> bool:
        """Queue a raw message (diagnostics/test send). Never raises."""
        if not self.enabled or self._closed:
            return False
        body = _escape(str(text or ""), self._cfg.parse_mode).strip()
        if not body:
            return False
        return self._enqueue(body)

    def announce_session_started(self, room_code: str, title: str | None = None) -> bool:
        """GAP-T1 / ADD-9: Announce session start to the Telegram mirror."""
        msg = f"[BAYAAN] Live Translation Started - Room {room_code}"
        if title:
            msg = msg + chr(10) + f"Topic: {title}"
        return self.enqueue_text(msg)

    def announce_session_ended(self, room_code: str, title: str | None = None) -> bool:
        """GAP-T1 / ADD-9: Announce session completion to the Telegram mirror."""
        msg = f"[BAYAAN] Live Translation Ended - Room {room_code}"
        if title:
            msg = msg + chr(10) + f"Topic: {title}"
        return self.enqueue_text(msg)

    def _enqueue(self, text: str, chat_id: str = "") -> bool:
        job = _Job(text=text, chat_id=chat_id)
        if chat_id:
            dropped = self._queue.enqueue_subscriber(job)
        else:
            dropped = self._queue.enqueue_mirror(job)
        if dropped:
            self._metrics.incr("bayaan_telegram_dropped_total")
        self._metrics.set_gauge("bayaan_telegram_queue_depth", len(self._queue))
        self._signal_wake()
        return True

    # -- delivery -------------------------------------------------------------
    def _scrub(self, message: str) -> str:
        """The bot token must never travel in an error string (§58 secrets)."""
        token = self._cfg.bot_token
        return message.replace(token, "***") if token else message

    def _endpoint(self) -> str:
        base = self._cfg.api_base_url.rstrip("/")
        return f"{base}/bot{self._cfg.bot_token}/sendMessage"

    async def _post(self, text: str, chat_id: str = "") -> None:
        """One async POST via the loop-scoped pooled httpx client."""
        payload: dict = {
            "chat_id": chat_id or self._cfg.chat_id,
            "text": text,
            "disable_notification": self._cfg.disable_notification,
        }
        if self._cfg.parse_mode:
            payload["parse_mode"] = self._cfg.parse_mode
        client = self._http.get()
        try:
            response = await client.post(
                self._endpoint(),
                json=payload,
                headers={"content-type": "application/json"},
                timeout=self._cfg.timeout_seconds,
            )
        except (httpx.HTTPError, OSError) as exc:
            raise TelegramDeliveryError(
                self._scrub(f"request failed: {exc}")
            ) from exc

        parsed: dict = {}
        try:
            raw_parsed = response.json()
            if isinstance(raw_parsed, dict):
                parsed = raw_parsed
        except ValueError:
            parsed = {}

        if response.status_code >= 400:
            if response.status_code == 429:
                params = parsed.get("parameters") or {}
                try:
                    retry_after = float(params.get("retry_after", 1))
                except (TypeError, ValueError):
                    retry_after = 1.0
                raise _RateLimited(retry_after)
            detail = str(parsed.get("description") or response.reason_phrase or "")
            raise TelegramDeliveryError(
                self._scrub(f"HTTP {response.status_code}: {detail}")
            )

        if not parsed.get("ok"):
            description = parsed.get("description") if isinstance(parsed, dict) else None
            raise TelegramDeliveryError(
                self._scrub(
                    f"telegram rejected the message: {description or 'malformed response'}"
                )
            )

    async def _deliver(self, text: str, chat_id: str = "") -> None:
        """Send with bounded retries; raises TelegramDeliveryError when spent."""
        attempt = 0
        while True:
            attempt += 1
            try:
                await self._post(text, chat_id)
                return
            except _RateLimited as exc:
                if attempt >= self._cfg.max_attempts:
                    raise
                await asyncio.sleep(min(exc.retry_after, _MAX_RETRY_SLEEP_SECONDS))
            except TelegramDeliveryError:
                if attempt >= self._cfg.max_attempts:
                    raise
                await asyncio.sleep(_RETRY_BACKOFF_SECONDS * attempt)

    async def _send_job(self, job: _Job) -> None:
        """Deliver one queued message; failures are counted, never raised."""
        start = time.perf_counter()
        try:
            for chunk in _chunks(job.text):
                await self._deliver(chunk, job.chat_id)
        except TelegramDeliveryError as exc:
            self._metrics.incr("bayaan_telegram_failed_total")
            logger.warning(
                "telegram mirror send failed",
                extra={
                    "event": "telegram_send_failed",
                    "data": {"error": str(exc)[:300]},
                },
            )
            return
        self._metrics.incr("bayaan_telegram_sent_total")
        self._metrics.observe(
            "bayaan_telegram_latency_ms", (time.perf_counter() - start) * 1000.0
        )

    async def _throttle(self) -> None:
        """Space sends by ``min_interval_ms`` (0 = every line, no wait)."""
        interval = self._cfg.min_interval_ms
        if interval <= 0 or self._last_sent_monotonic_ms is None:
            return
        elapsed = time.monotonic() * 1000.0 - self._last_sent_monotonic_ms
        if elapsed < interval:
            await asyncio.sleep((interval - elapsed) / 1000.0)

    async def _worker(self) -> None:
        """Drain the queue in priority order until cancelled (0 idle wakeups)."""
        wake = self._get_wake()
        while not self._closed:
            if not self._queue:
                wake.clear()
                if not self._queue:
                    if self._closed:
                        break
                    await wake.wait()
                    continue
            job = self._queue.popleft()
            self._metrics.set_gauge("bayaan_telegram_queue_depth", len(self._queue))
            await self._throttle()
            try:
                await self._send_job(job)
            except Exception:  # noqa: BLE001 - one bad job must not kill the mirror
                self._metrics.incr("bayaan_telegram_failed_total")
                logger.exception(
                    "telegram worker error",
                    extra={"event": "telegram_worker_error", "data": {}},
                )
            self._last_sent_monotonic_ms = time.monotonic() * 1000.0

    # -- lifecycle (§194 lifespan-managed, like the TTS worker) ---------------
    def start(self) -> None:
        """Start the worker. No-op unless configured (§201 off-by-default)."""
        if self._task is None and self.enabled and not self._closed:
            self._task = asyncio.create_task(self._worker())

    async def stop(self) -> None:
        self._closed = True
        self._signal_wake()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        await self._http.aclose()
        self._queue.clear()
        self._metrics.set_gauge("bayaan_telegram_queue_depth", 0)

    async def send_now(self, text: str) -> None:
        """Deliver one message immediately (diagnostics); raises on failure."""
        if not self.enabled:
            raise TelegramDeliveryError(
                "telegram mirror is not configured (enabled/bot_token/chat_id)"
            )
        body = _escape(str(text or ""), self._cfg.parse_mode).strip()
        if not body:
            raise TelegramDeliveryError("nothing to send")
        await self._deliver(body[:MAX_MESSAGE_CHARS])
