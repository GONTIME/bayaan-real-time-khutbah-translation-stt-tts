"""Telegram caption subscriptions (ADR-0020).

Covers the pure picker helpers and the per-subscriber fan-out, so a worshipper's
language choice is proven to reach only their own chat - and to come from the
same post-gate caption event the room receives (§0 rule 5).
"""

from __future__ import annotations

import asyncio
import json

from bayaan_server.config import Settings
from bayaan_server.db.engine import create_engine, create_session_factory, init_db
from bayaan_server.metrics import MetricsRegistry
from bayaan_server.notify.telegram import TelegramNotifier
from bayaan_server.notify.telegram_bot import (
    TelegramSubscriptions,
    default_languages,
    render_keyboard,
    toggle_language,
)


def _event(sequence: int = 7) -> dict:
    return {
        "type": "caption",
        "sequence": sequence,
        "arabic": "ان مع العسر يسرا",
        "targets": {
            "it": {"text": "con la difficolta viene la facilita", "state": "ok"},
            "en": {"text": "with hardship comes ease", "state": "ok"},
            "ur": {"text": "بے شک مشکل کے ساتھ آسانی ہے", "state": "ok"},
        },
    }


def _settings(**telegram) -> Settings:
    settings = Settings()
    for key, value in telegram.items():
        setattr(settings.telegram, key, value)
    settings.languages.target_languages = ["it", "en", "ur"]
    return settings


# --- picker helpers -----------------------------------------------------------


def test_toggle_language_adds_and_removes_preserving_order() -> None:
    assert toggle_language(["it"], "ur") == ["it", "ur"]
    assert toggle_language(["it", "ur"], "it") == ["ur"]
    assert toggle_language([], "en") == ["en"]


def test_default_selection_is_small_and_configurable() -> None:
    assert default_languages(["it", "en", "ur"]) == ["it", "en"]
    assert default_languages(["ur"]) == ["ur"]
    assert default_languages([]) == []


def test_keyboard_marks_selected_languages_and_the_source() -> None:
    keyboard = render_keyboard(["it", "en"], ["en"], True)
    rows = keyboard["inline_keyboard"]
    labels = [row[0]["text"] for row in rows]
    assert labels[0].startswith("✅")  # original Arabic is on
    assert labels[1].startswith("▫️")  # it is off
    assert labels[2].startswith("✅")  # en is on
    assert rows[-1][0]["callback_data"] == "done"
    # Endonyms, not bare codes (§0 rule 8 / ADR-0017).
    assert "English" in labels[2] or "en" in labels[2]


# --- per-subscriber fan-out ---------------------------------------------------


def _notifier_with(settings: Settings, delivered: list[tuple[str, str]]) -> TelegramNotifier:
    notifier = TelegramNotifier(settings, MetricsRegistry())

    async def fake_deliver(text: str, chat_id: str = "") -> None:
        delivered.append((chat_id or settings.telegram.chat_id, text))

    notifier._deliver = fake_deliver  # type: ignore[assignment]
    return notifier


async def _drain(notifier: TelegramNotifier) -> None:
    """Deliver every queued job once.

    The real worker loop runs until cancelled (it is lifespan-managed), so a
    test drains the queue explicitly instead of waiting for it to finish.
    """
    while notifier._queue:
        job = notifier._queue.popleft()
        await notifier._send_job(job)


def test_subscriber_receives_only_their_languages() -> None:
    settings = _settings(
        enabled=True, bot_token="tok", chat_id="-100", subscriptions_enabled=True
    )
    delivered: list[tuple[str, str]] = []
    notifier = _notifier_with(settings, delivered)
    notifier.set_subscribers([("555", ["ur"], False)])

    assert notifier.enqueue_caption(_event(), "ABC12345") is True
    asyncio.run(_drain(notifier))

    channel = [text for chat, text in delivered if chat == "-100"]
    subscriber = [text for chat, text in delivered if chat == "555"]
    assert len(channel) == 1 and len(subscriber) == 1
    # The channel gets everything the room got...
    assert "with hardship comes ease" in channel[0]
    # ...the subscriber gets ONLY their language, and not the Arabic source.
    assert "بے شک مشکل کے ساتھ آسانی ہے" in subscriber[0]
    assert "with hardship comes ease" not in subscriber[0]
    assert "ان مع العسر يسرا" not in subscriber[0]


def test_subscriber_can_ask_for_the_original_arabic_too() -> None:
    settings = _settings(
        enabled=True, bot_token="tok", chat_id="-100", subscriptions_enabled=True
    )
    delivered: list[tuple[str, str]] = []
    notifier = _notifier_with(settings, delivered)
    notifier.set_subscribers([("777", ["en"], True)])

    notifier.enqueue_caption(_event(), "ABC12345")
    asyncio.run(_drain(notifier))

    text = [body for chat, body in delivered if chat == "777"][0]
    assert "ان مع العسر يسرا" in text
    assert "with hardship comes ease" in text
    assert "con la difficolta" not in text


def test_subscriber_fan_out_is_capped() -> None:
    settings = _settings(
        enabled=True, bot_token="tok", chat_id="-100",
        subscriptions_enabled=True, subscribers_max=2,
    )
    notifier = TelegramNotifier(settings, MetricsRegistry())
    notifier.set_subscribers([("1", ["en"], True), ("2", ["en"], True), ("3", ["en"], True)])
    assert notifier.subscriber_count == 2


def test_start_command_shows_language_picker(tmp_path) -> None:
    """Regression: /start persists opt-in and returns the real language keyboard."""
    settings = _settings(
        enabled=True, bot_token="tok", chat_id="-100", subscriptions_enabled=True
    )
    settings.database.url = f"sqlite+aiosqlite:///{tmp_path / 'telegram.db'}"
    sent: list[dict] = []

    async def exercise() -> None:
        engine = create_engine(settings)
        try:
            await init_db(engine)
            notifier = TelegramNotifier(settings, MetricsRegistry())
            service = TelegramSubscriptions(
                settings,
                MetricsRegistry(),
                session_factory=create_session_factory(engine),
                notifier=notifier,
            )

            async def fake_send(chat_id: str, text: str, keyboard=None) -> None:
                sent.append({"chat_id": chat_id, "text": text, "keyboard": keyboard})

            service._send = fake_send  # type: ignore[method-assign]
            await service._handle_update({
                "message": {"chat": {"id": 12345}, "text": "/start"},
            })

            assert service.enabled is True
            assert notifier.subscriber_count == 1
        finally:
            await engine.dispose()

    asyncio.run(exercise())

    assert len(sent) == 1
    assert sent[0]["chat_id"] == "12345"
    rows = sent[0]["keyboard"]["inline_keyboard"]
    callbacks = [row[0]["callback_data"] for row in rows]
    assert callbacks == ["src", "lang:it", "lang:en", "lang:ur", "done"]
    labels = [row[0]["text"] for row in rows]
    assert any("English" in label for label in labels)
    assert any("اردو" in label for label in labels)


def test_subscriptions_are_off_until_explicitly_enabled() -> None:
    settings = _settings(enabled=True, bot_token="tok", chat_id="-100")
    service = TelegramSubscriptions(
        settings, MetricsRegistry(), session_factory=None, notifier=TelegramNotifier(settings, MetricsRegistry())
    )
    assert service.enabled is False
    assert service.configured["active"] is False


def test_subscription_state_round_trips_through_json() -> None:
    class _Row:
        languages_json = json.dumps(["ur", "en"])
        include_source = False

    assert TelegramSubscriptions._state_of(_Row()) == (["ur", "en"], False)

def test_a_subscriber_that_is_the_mirror_chat_receives_one_message() -> None:
    """BUG-TG-DUP: the reported duplicate delivery.

    The bot registers every chat that sends /start, and the configured mirror
    chat is one of those chats. Sending the mirror line AND the subscriber line
    put two copies of every caption in the same telegram chat.
    """
    settings = _settings(
        enabled=True, bot_token="tok", chat_id="-100", subscriptions_enabled=True
    )
    delivered: list[tuple[str, str]] = []
    notifier = _notifier_with(settings, delivered)
    notifier.set_subscribers([("-100", ["it", "en"], True)])

    assert notifier.enqueue_caption(_event(), "ABC12345") is True
    asyncio.run(_drain(notifier))

    assert len(delivered) == 1, f"expected one message, got {len(delivered)}"
    assert delivered[0][0] == "-100"


def test_duplicate_subscriber_rows_collapse_to_one_message() -> None:
    settings = _settings(
        enabled=True, bot_token="tok", chat_id="-100", subscriptions_enabled=True
    )
    delivered: list[tuple[str, str]] = []
    notifier = _notifier_with(settings, delivered)
    notifier.set_subscribers([("555", ["it"], False), ("555", ["it"], False)])

    assert notifier.enqueue_caption(_event(), "ABC12345") is True
    asyncio.run(_drain(notifier))

    assert [chat for chat, _ in delivered] == ["-100", "555"]


def test_a_different_subscriber_still_gets_their_own_message() -> None:
    """The dedupe must not collapse DIFFERENT chats into one."""
    settings = _settings(
        enabled=True, bot_token="tok", chat_id="-100", subscriptions_enabled=True
    )
    delivered: list[tuple[str, str]] = []
    notifier = _notifier_with(settings, delivered)
    notifier.set_subscribers([("-100", ["it"], True), ("555", ["it"], False), ("777", ["en"], False)])

    notifier.enqueue_caption(_event(), "ABC12345")
    asyncio.run(_drain(notifier))

    assert sorted(chat for chat, _ in delivered) == ["-100", "555", "777"]
