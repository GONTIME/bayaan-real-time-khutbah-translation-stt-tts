"""Telegram caption subscriptions (ADR-0020; §107, §134, §149, §186).

The channel mirror (ADR-0016) posts ONE message for everyone. A *subscription*
is per chat: a worshipper opens the bot, picks the languages they want (and
whether to see the spoken Arabic), and receives only that. Everything shown
comes from the SAME post-gate event the room and the channel get (§0 rule 5),
so a subscription can never show text the room suppressed; a blocked target
travels as the public §134 text, never as an operator reason (§98/§168).

Why the bot polls instead of using a webhook: a webhook needs a public HTTPS
endpoint, and the mosque PC is a LAN box (§186 keeps network I/O explicit and
inbound-free). Long polling needs no port forwarding and no certificate. A bot
token may be polled by exactly one consumer, so this service owns it while it
runs - the operator must not run a second poller on the same bot.

Bounded and non-blocking (§107/§149): polling and every send run in an executor;
caption delivery reuses the notifier's bounded queue, retries and throttle, so a
slow Telegram can never stall captions.
"""

from __future__ import annotations

import asyncio
import json

import httpx

from bayaan_server.config import Settings
from bayaan_server.domain.languages import language_label
from bayaan_server.logging_setup import get_logger
from bayaan_server.metrics import MetricsRegistry
from bayaan_server.notify.telegram import TelegramDeliveryError, TelegramNotifier
from bayaan_server.providers._http import LoopScopedHttpClient

logger = get_logger(__name__)

# Callback data for the inline keyboard (§0 rule 8: machine-parseable).
_CB_LANGUAGE = "lang:"
_CB_SOURCE = "src"
_CB_DONE = "done"

#: How many target languages a new subscriber starts with (plus the Arabic
#: source). Deliberately small: the whole point is that a worshipper trims it.
_DEFAULT_TARGETS = 2


def toggle_language(current: list[str], code: str) -> list[str]:
    """Toggle one language in a selection, preserving order (pure, testable)."""
    if code in current:
        return [entry for entry in current if entry != code]
    return [*current, code]


def default_languages(configured_targets: list[str]) -> list[str]:
    """A new subscriber's starting selection: the first configured targets."""
    return list(configured_targets[:_DEFAULT_TARGETS])


def render_keyboard(
    configured_targets: list[str], languages: list[str], include_source: bool
) -> dict:
    """The multi-select language picker (one button per configured language).

    Button labels use the curated ENDONYMS the room page and the channel mirror
    use (ADR-0017), so a worshipper sees the same names everywhere. Selection
    state is a ✅/▫️ prefix, and the result is plain JSON the Bot API accepts as
    ``reply_markup``.
    """
    rows: list[list[dict]] = [
        [
            {
                "text": f"{'✅' if include_source else '▫️'} "
                f"{language_label('ar')} (original)",
                "callback_data": _CB_SOURCE,
            }
        ]
    ]
    for code in configured_targets:
        rows.append(
            [
                {
                    "text": f"{'✅' if code in languages else '▫️'} "
                    f"{language_label(code)}",
                    "callback_data": f"{_CB_LANGUAGE}{code}",
                }
            ]
        )
    rows.append([{"text": "Done ✓", "callback_data": _CB_DONE}])
    return {"inline_keyboard": rows}


class TelegramSubscriptions:
    """Long-poll subscription service for the caption mirror (ADR-0020)."""

    def __init__(
        self,
        settings: Settings,
        metrics: MetricsRegistry,
        session_factory,
        notifier: TelegramNotifier,
    ) -> None:
        self._cfg = settings.telegram
        self._settings = settings
        self._metrics = metrics
        self._session_factory = session_factory
        self._notifier = notifier
        self._http = LoopScopedHttpClient()
        self._task: asyncio.Task | None = None
        self._closed = False
        self._offset = 0
        self._last_refresh = 0.0

    # -- configuration surface -------------------------------------------------
    @property
    def enabled(self) -> bool:
        """Needs the mirror's bot plus the explicit opt-in (§184/§201)."""
        return bool(
            self._cfg.enabled
            and self._cfg.subscriptions_enabled
            and self._cfg.bot_token
            and self._cfg.chat_id
        )

    @property
    def configured(self) -> dict:
        """Token-free description for diagnostics (never leaks the secret)."""
        return {
            "enabled": self._cfg.subscriptions_enabled,
            "active": self.enabled,
            "subscribers": self._notifier.subscriber_count,
            "subscribers_max": self._cfg.subscribers_max,
        }

    def _targets(self) -> list[str]:
        """The languages this deployment can serve (the configured targets)."""
        return list(self._settings.languages.target_languages)

    @staticmethod
    def _state_of(row) -> tuple[list[str], bool]:
        """(languages, include_source) from a stored subscription row."""
        try:
            languages = json.loads(row.languages_json or "[]")
        except ValueError:
            languages = []
        return list(languages), bool(row.include_source)

    # -- lifecycle (§194 lifespan-managed, like the TTS worker) ---------------
    def start(self) -> None:
        if self._task is None and self.enabled and not self._closed:
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._closed = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        await self._http.aclose()

    # -- poll loop -------------------------------------------------------------
    async def _run(self) -> None:
        """Refresh subscribers, then handle updates until cancelled."""
        while not self._closed:
            try:
                await self.refresh_subscribers()
                updates = await self._api(
                    "getUpdates",
                    {
                        "offset": self._offset,
                        "timeout": self._cfg.poll_timeout_seconds,
                    },
                    timeout=float(self._cfg.poll_timeout_seconds) + 10.0,
                )
                for update in updates or []:
                    self._offset = int(update.get("update_id", self._offset)) + 1
                    try:
                        await self._handle_update(update)
                    except Exception:  # noqa: BLE001 - one bad update must not stop the bot
                        self._metrics.incr("bayaan_telegram_subscription_errors_total")
                        logger.exception(
                            "telegram subscription update failed",
                            extra={"event": "telegram_sub_update_error", "data": {}},
                        )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - network hiccups are expected
                self._metrics.incr("bayaan_telegram_subscription_errors_total")
                await asyncio.sleep(5.0)

    async def refresh_subscribers(self, force: bool = False) -> int:
        """Re-read active subscriptions and hand them to the notifier.

        Refreshed on a TTL (``subscriber_refresh_seconds``) so a new worshipper
        starts receiving captions without a restart, while the caption path
        itself stays database-free (§186). ``force=True`` after a change, so a
        tap is effective on the very next caption.
        """
        loop = asyncio.get_running_loop()
        now = loop.time()
        ttl = self._cfg.subscriber_refresh_seconds
        if not force and ttl > 0 and self._last_refresh and (
            now - self._last_refresh
        ) < ttl:
            return self._notifier.subscriber_count
        from bayaan_server.db.repository import TelegramSubscriberRepository

        entries: list[tuple[str, list[str], bool]] = []
        async with self._session_factory() as db:
            rows = await TelegramSubscriberRepository(db).list_active()
        for row in rows:
            languages, include_source = self._state_of(row)
            entries.append((row.chat_id, languages, include_source))
        if len(entries) > self._cfg.subscribers_max:
            # §149: bounded fan-out. Say so rather than silently dropping.
            logger.warning(
                "telegram subscribers exceed the configured cap",
                extra={
                    "event": "telegram_subscribers_capped",
                    "data": {"count": len(entries), "cap": self._cfg.subscribers_max},
                },
            )
        self._notifier.set_subscribers(entries)
        self._metrics.set_gauge(
            "bayaan_telegram_subscribers", self._notifier.subscriber_count
        )
        self._last_refresh = now
        return self._notifier.subscriber_count

    # -- update handling -------------------------------------------------------
    async def _handle_update(self, update: dict) -> None:
        """Handle one Bot API update: a command or a language-picker tap."""
        callback = update.get("callback_query")
        if isinstance(callback, dict):
            await self._handle_callback(callback)
            return
        message = update.get("message") or update.get("edited_message")
        if not isinstance(message, dict):
            return
        chat_id = str((message.get("chat") or {}).get("id") or "")
        if not chat_id:
            return
        text = str(message.get("text") or "").strip()
        command = text.split()[0].lower() if text else ""
        if command in ("/start", "/languages", "/language"):
            await self._subscribe(chat_id)
        elif command == "/stop":
            await self._unsubscribe(chat_id)
        elif command == "/help":
            await self._send(
                chat_id,
                "BAYAAN caption subscriptions.\n"
                "/languages - choose the languages you want\n"
                "/stop - stop receiving captions",
            )
        elif text:
            # Any other message shows the picker, so a worshipper cannot get
            # stuck wondering what to type (§184: no silent assumptions).
            await self._subscribe(chat_id)

    async def _subscribe(self, chat_id: str) -> None:
        """Create (or re-activate) a subscription and show the picker."""
        from bayaan_server.db.repository import TelegramSubscriberRepository

        targets = self._targets()
        async with self._session_factory() as db:
            repo = TelegramSubscriberRepository(db)
            row = await repo.get(chat_id)
            if row is None:
                row = await repo.upsert(
                    chat_id=chat_id,
                    languages=default_languages(targets),
                    include_source=True,
                    active=True,
                )
            elif not row.active:
                languages, include_source = self._state_of(row)
                row = await repo.upsert(
                    chat_id=chat_id,
                    languages=languages,
                    include_source=include_source,
                    active=True,
                )
            await db.commit()
        await self.refresh_subscribers(force=True)
        languages, include_source = self._state_of(row)
        await self._send(
            chat_id,
            "BAYAAN live khutbah captions.\n"
            "Tap a language to switch it on/off, then Done.\n"
            "✅ = you will receive it. ▫️ = you will not.",
            keyboard=render_keyboard(targets, languages, include_source),
        )

    async def _unsubscribe(self, chat_id: str) -> None:
        """``/stop``: opt out without losing the chosen languages."""
        from bayaan_server.db.repository import TelegramSubscriberRepository

        async with self._session_factory() as db:
            repo = TelegramSubscriberRepository(db)
            known = await repo.set_active(chat_id, False)
            await db.commit()
        await self.refresh_subscribers(force=True)
        await self._send(
            chat_id,
            "Stopped. Send /languages any time to start again."
            if known
            else "You were not subscribed.",
        )

    async def _handle_callback(self, callback: dict) -> None:
        """One language-picker tap: toggle, persist, re-render the keyboard."""
        from bayaan_server.db.repository import TelegramSubscriberRepository

        message = callback.get("message") or {}
        chat_id = str((message.get("chat") or {}).get("id") or "")
        callback_id = str(callback.get("id") or "")
        data = str(callback.get("data") or "")
        if not chat_id:
            return
        targets = self._targets()

        async with self._session_factory() as db:
            repo = TelegramSubscriberRepository(db)
            row = await repo.get(chat_id)
            if row is None:
                # A tap on a stale keyboard: treat it as a fresh /start.
                await self._api("answerCallbackQuery", {"callback_query_id": callback_id})
                await self._subscribe(chat_id)
                return
            languages, include_source = self._state_of(row)
            if data == _CB_DONE:
                await self._api(
                    "answerCallbackQuery",
                    {"callback_query_id": callback_id, "text": "Saved"},
                )
                await self.refresh_subscribers(force=True)
                chosen = ", ".join(
                    [language_label("ar")] if include_source else []
                ) + ("".join(
                    [f", {language_label(code)}" for code in languages]
                ) if languages else "")
                await self._send(
                    chat_id,
                    f"Saved. You will receive: {chosen.lstrip(', ') or 'nothing yet'}",
                )
                return
            if data == _CB_SOURCE:
                include_source = not include_source
            elif data.startswith(_CB_LANGUAGE):
                code = data[len(_CB_LANGUAGE):]
                if code in targets:
                    languages = toggle_language(languages, code)
            await repo.upsert(
                chat_id=chat_id,
                languages=languages,
                include_source=include_source,
                active=True,
            )
            await db.commit()

        await self.refresh_subscribers(force=True)
        await self._api("answerCallbackQuery", {"callback_query_id": callback_id})
        message_id = message.get("message_id")
        if message_id is not None:
            await self._api(
                "editMessageReplyMarkup",
                {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "reply_markup": render_keyboard(
                        targets, languages, include_source
                    ),
                },
            )

    # -- Bot API ---------------------------------------------------------------
    def _endpoint(self, method: str) -> str:
        base = self._cfg.api_base_url.rstrip("/")
        return f"{base}/bot{self._cfg.bot_token}/{method}"

    def _scrub(self, message: str) -> str:
        """The bot token must never travel in an error string (§58 secrets)."""
        token = self._cfg.bot_token
        return message.replace(token, "***") if token else message

    async def _api(self, method: str, payload: dict, timeout: float | None = None):
        """Run one async Bot API call via the pooled httpx client (cancels promptly on stop)."""
        client = self._http.get()
        try:
            response = await client.post(
                self._endpoint(method),
                json=payload,
                headers={"content-type": "application/json"},
                timeout=timeout or self._cfg.timeout_seconds,
            )
            if response.status_code >= 400:
                raise TelegramDeliveryError(
                    self._scrub(
                        f"{method} failed: HTTP {response.status_code}: {response.reason_phrase}"
                    )
                )
            body = response.json()
        except TelegramDeliveryError:
            raise
        except (httpx.HTTPError, OSError, ValueError) as exc:
            raise TelegramDeliveryError(
                self._scrub(f"{method} failed: {exc}")
            ) from exc
        if not isinstance(body, dict) or not body.get("ok"):
            description = body.get("description") if isinstance(body, dict) else None
            raise TelegramDeliveryError(
                self._scrub(f"{method} rejected: {description or 'malformed response'}")
            )
        return body.get("result")

    async def _send(self, chat_id: str, text: str, keyboard: dict | None = None) -> None:
        """Send one control message (best-effort: never raises into the loop)."""
        payload: dict = {
            "chat_id": chat_id,
            "text": text,
            "disable_notification": self._cfg.disable_notification,
        }
        if keyboard is not None:
            payload["reply_markup"] = keyboard
        try:
            await self._api("sendMessage", payload)
            self._metrics.incr("bayaan_telegram_subscription_messages_total")
        except TelegramDeliveryError as exc:
            self._metrics.incr("bayaan_telegram_subscription_errors_total")
            logger.warning(
                "telegram subscription message failed",
                extra={
                    "event": "telegram_sub_send_failed",
                    "data": {"error": str(exc)[:300]},
                },
            )




