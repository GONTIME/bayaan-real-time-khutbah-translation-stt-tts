"""Stage 1 regression tests: sacred-text Quran bypass fixes (N1, N2) & 12-language R4 numbers."""

from __future__ import annotations

import pytest

from bayaan_server.config import DatabaseSettings, ProviderSettings, Settings, ValidationSettings
from bayaan_server.domain.enums import SafetyDecision
from bayaan_server.domain.languages import TARGET_LANGUAGE_CODES
from bayaan_server.pipeline import numbers
from bayaan_server.pipeline.validators import Validator

from .conftest import make_client, recv_final_caption

AYAH = "ان مع العسر يسرا فان مع العسر يسرا واعلموا ان الله مع الصابرين"
EN_APPROVED = "With hardship comes ease; know that Allah is with the patient."
IT_APPROVED = "Con la difficolta viene la facilita; sappiate che Allah e con i pazienti."


# --------------------------------------------------------------------------- #
# 1. R4 12-language number validation
# --------------------------------------------------------------------------- #


def test_numbers_catalogue_parity() -> None:
    assert numbers.catalogue_parity_problems(TARGET_LANGUAGE_CODES) == []
    assert set(TARGET_LANGUAGE_CODES) <= numbers.NUMBER_CHECKED_LANGUAGES


@pytest.mark.parametrize(
    ("lang", "valid_target", "wrong_target"),
    [
        ("en", "five daily prayers", "four daily prayers"),
        ("it", "cinque preghiere quotidiane", "quattro preghiere quotidiane"),
        ("fr", "cinq prières quotidiennes", "quatre prières quotidiennes"),
        ("de", "fünf tägliche Gebete", "vier tägliche Gebete"),
        ("es", "cinco oraciones diarias", "cuatro oraciones diarias"),
        ("id", "lima shalat harian", "empat shalat harian"),
        ("tr", "beş vakit namaz", "dört vakit namaz"),
        ("ur", "پانچ وقت کی نماز", "چار وقت کی نماز"),
        ("fa", "پنج نماز روزانه", "چهار نماز روزانه"),
        ("ps", "پنځه لمونځونه", "څلور لمونځونه"),
        ("bn", "পাঁচ ওয়াক্ত নামাজ", "চার ওয়াক্ত নামাজ"),
        ("sw", "swala tano za kila siku", "swala nne za kila siku"),
    ],
)
def test_numbers_all_twelve_languages_accept_valid_and_block_wrong(
    lang: str, valid_target: str, wrong_target: str
) -> None:
    src = "خمس صلوات في اليوم"
    assert numbers.number_mismatches(src, valid_target, lang) == []
    assert numbers.number_mismatches(src, wrong_target, lang) != []


def test_numbers_compounds_teens_thousands_and_bengali_digits() -> None:
    # Teens (15): Arabic خمسة عشر matches both "15" and "fifteen" / "quindici" / "quinze"
    assert numbers.number_mismatches("خمسة عشر يوما", "15 days", "en") == []
    assert numbers.number_mismatches("خمسة عشر يوما", "fifteen days", "en") == []
    assert numbers.number_mismatches("خمسة عشر يوما", "quindici giorni", "it") == []
    assert numbers.number_mismatches("خمسة عشر يوما", "quinze jours", "fr") == []
    assert numbers.number_mismatches("خمسة عشر يوما", "14 days", "en") != []

    # Compound 23: ثلاثة وعشرون matches 23 and "twenty-three"
    assert numbers.number_mismatches("ثلاثة وعشرون عاما", "23 years", "en") == []
    assert numbers.number_mismatches("ثلاثة وعشرون عاما", "twenty-three years", "en") == []
    assert numbers.number_mismatches("ثلاثة وعشرون عاما", "treinta años", "es") != []

    # European thousands separator 1.000 == 1000 while decimal 3.14 != 314
    assert numbers.number_mismatches("ألف رجل", "1.000 Männer", "de") == []
    assert numbers.number_mismatches("1000 رجل", "1.000 uomini", "it") == []
    assert numbers.number_mismatches("قيمة 3.14", "value 314", "en") != []

    # Bengali digits (৫ == 5, ৩০ == 30)
    assert numbers.number_mismatches("عنده ٣٠ كتابا", "তার কাছে ৩০ টি বই আছে", "bn") == []
    assert numbers.number_mismatches("عنده 30 كتابا", "তার কাছে ১৩ টি বই আছে", "bn") != []


def test_numbers_ambiguous_arabic_ahad_wahid_does_not_false_block() -> None:
    validator = Validator(ValidationSettings())
    # "Sunday" and "nobody" contain "أحد" -> MUST NOT CRITICAL BLOCK!
    v_sunday = validator.validate("يوم الأحد القادم", "Next Sunday", "en")
    assert v_sunday.decision is not SafetyDecision.BLOCK

    v_nobody = validator.validate("لا أحد يعلم الغيب", "Nobody knows the unseen", "en")
    assert v_nobody.decision is not SafetyDecision.BLOCK

    v_italian = validator.validate("لا أحد يعلم الغيب", "Nessuno conosce l'invisibile", "it")
    assert v_italian.decision is not SafetyDecision.BLOCK

    # If the target introduces a contradicting number (e.g., 1 -> 2), it MUST BLOCK!
    v_contradict = validator.validate("يوم واحد فقط", "Two days only", "en")
    assert v_contradict.decision is SafetyDecision.BLOCK
    assert any(w.code == "number_mismatch" for w in v_contradict.warnings)


# --------------------------------------------------------------------------- #
# 2. N1 & N2: Sacred-text Quran protection across DUA, HADITH, and Sermon Prep
# --------------------------------------------------------------------------- #


def _live_setup(client, *, sermon_version_id: str | None = None):
    room = client.post("/api/v1/rooms", json={}).json()
    payload: dict = {"room_id": room["id"], "active_languages": ["en", "it"]}
    if sermon_version_id is not None:
        payload["sermon_version_id"] = sermon_version_id
    session = client.post("/api/v1/sessions", json=payload).json()
    client.post(f"/api/v1/sessions/{session['id']}/status", json={"status": "READY"})
    client.post(f"/api/v1/sessions/{session['id']}/status", json={"status": "LIVE"})
    return session, room


def _seed_quran(client):
    verse = client.post(
        "/api/v1/scripture",
        json={
            "kind": "QURAN",
            "key": "94:5",
            "arabic": AYAH,
            "translations": {"en": EN_APPROVED, "it": IT_APPROVED},
        },
    ).json()
    assert client.post(f"/api/v1/scripture/{verse['id']}/approve").status_code == 200


def _send_demo(client, session, room, arabic: str) -> dict:
    token = client.get(f"/api/v1/rooms/{room['code']}").json()["visitor_token"]
    with client.websocket_connect(f"/ws/rooms/{room['code']}?lang=en&token={token}") as ws:
        assert ws.receive_json()["type"] == "hello"
        resp = client.post(
            f"/api/v1/sessions/{session['id']}/demo-line", json={"arabic": arabic}
        )
        assert resp.status_code == 200, resp.text
        return recv_final_caption(ws)


def test_n2_dua_containing_quoted_quran_is_never_machine_translated(tmp_path) -> None:
    """N2: A DUA line ('اللهم ...') quoting a Quranic ayah must NOT bypass Quran protection."""
    settings = Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/n2_dua.db"),
        providers=ProviderSettings(mock_translation_confidence=0.99),
    )
    with make_client(settings) as client:
        _seed_quran(client)
        session, room = _live_setup(client)
        dua_with_ayah = f"اللهم ارحمنا فإنك قلت {AYAH}"
        caption = _send_demo(client, session, room, dua_with_ayah)
        assert caption["content_type"] == "DUA"
        for lang in ("en", "it"):
            assert caption["targets"][lang]["state"] == "unavailable"
            assert "MOCK-TRANSLATION" not in caption["targets"][lang]["text"]


def test_n2_hadith_quoting_quran_is_never_machine_translated(tmp_path) -> None:
    """N2: A HADITH line ('قال النبي ...') quoting a Quranic ayah must NOT be machine-translated."""
    settings = Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/n2_hadith.db"),
        providers=ProviderSettings(mock_translation_confidence=0.99),
    )
    with make_client(settings) as client:
        _seed_quran(client)
        session, room = _live_setup(client)
        hadith_with_ayah = f"قال النبي صلى الله عليه وسلم اقرؤوا {AYAH}"
        caption = _send_demo(client, session, room, hadith_with_ayah)
        assert caption["content_type"] == "HADITH"
        for lang in ("en", "it"):
            assert caption["targets"][lang]["state"] == "unavailable"
            assert "MOCK-TRANSLATION" not in caption["targets"][lang]["text"]


def test_n1_sermon_draft_generation_never_machine_translates_quran(tmp_path) -> None:
    """N1: PreparationService.generate_drafts pulls approved store Quran translations
    and never invokes the MT provider on Quran segments (bracketed or unmarked)."""
    settings = Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/n1_prep.db"),
        providers=ProviderSettings(mock_translation_confidence=0.99),
    )
    with make_client(settings) as client:
        _seed_quran(client)
        resp = client.post(
            "/api/v1/sermons/upload",
            files={"file": ("khutbah.txt", AYAH.encode("utf-8"), "text/plain")},
            data={"title": "خطبة عن الصبر"},
        )
        assert resp.status_code == 201, resp.text
        vid = resp.json()["id"]

        gen = client.post(f"/api/v1/sermons/versions/{vid}/drafts")
        assert gen.status_code == 200, gen.text

        segments = client.get(f"/api/v1/sermons/versions/{vid}/segments").json()
        assert len(segments) == 1
        drafts = client.get(f"/api/v1/sermons/segments/{segments[0]['id']}/drafts").json()
        by_lang = {d["language"]: d for d in drafts}
        assert by_lang["en"]["provider"] == "scripture_store"
        assert by_lang["en"]["retrieval_version"] == "94:5"
        assert by_lang["en"]["text"] == EN_APPROVED
        assert by_lang["it"]["text"] == IT_APPROVED
        assert "MOCK-TRANSLATION" not in by_lang["en"]["text"]
