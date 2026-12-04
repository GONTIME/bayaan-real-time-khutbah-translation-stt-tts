"""Number safety detector (BAYAAN_MASTER_SPEC.md §66, §101).

§66: detect Arabic/Western/Indic/Bengali numerals, number words, years, dates,
percentages and quantities across all twelve supported target languages.

R4-grade three-tier honesty (closing F-R4-04):
1. **Explicit digits & unambiguous cardinal words** -> ``number_mismatch`` (CRITICAL -> BLOCK)
   when a source numeric value is missing or altered in the target.
2. **Ambiguous Arabic words** (``احد``, ``احدى``, ``واحد``, ``واحدة`` — which also mean
   "Sunday", "nobody", "a / single / once", "Al-Ahad") -> ``number_source_ambiguous``
   (MEDIUM, 0.2 risk) when absent with NO contradicting target number, escalating to
   CRITICAL ``number_mismatch`` if the target introduces a different number.
3. **Uncovered target language** -> ``number_language_unsupported`` (MEDIUM, 0.2 risk),
   never a fabricated CRITICAL; startup ``assert_catalogue_parity`` keeps all twelve
   catalogued targets covered.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable

from bayaan_server.domain.languages import TARGET_LANGUAGE_CODES

# Arabic-Indic (٠-٩), Extended Arabic-Indic / Persian / Urdu (۰-۹), and Bengali (০-৯).
_DIGIT_FOLD_TABLE = str.maketrans(
    "٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹০১২৩৪৫৬৭৮৯",
    "012345678901234567890123456789",
)

# Grouped thousands like 1,000 / 1.000 / 1,000,000 (preserves decimals like 3.14).
_GROUPED_THOUSANDS = re.compile(r"(?<![0-9.])([0-9]{1,3}(?:[.,][0-9]{3})+)(?![0-9.])")
_NUMBER_TOKEN = re.compile(r"[0-9]+(?:\.[0-9]+)?")
# Unicode-safe word tokenizer that preserves combining marks (Bengali vowel signs
# া/ি/ু/ঁ, Arabic/Persian/Urdu/Pashto diacritics) instead of splitting on \W.
_WORD_TOKEN = re.compile(
    r"[^\s0-9٠-٩۰-۹০-৯.,;:!?\"'()\[\]{}<>«»“”‘’/\\\-–—_।،؛؟\ufd3e\ufd3f]+"
)

CODE_MISMATCH = "number_mismatch"
CODE_LANGUAGE_UNSUPPORTED = "number_language_unsupported"
CODE_SOURCE_AMBIGUOUS = "number_source_ambiguous"

# --------------------------------------------------------------------------- #
# Source side: Arabic number words (normalized: alef/hamza/taa marbuta folded)
# --------------------------------------------------------------------------- #

_AR_UNITS: dict[str, int] = {
    "واحد": 1, "واحدة": 1, "احد": 1, "احدى": 1,
    "اثنان": 2, "اثنين": 2, "اثنتان": 2, "اثنتين": 2,
    "ثلاثة": 3, "ثلاث": 3, "ثلاثه": 3,
    "اربعة": 4, "اربع": 4, "اربعه": 4,
    "خمسة": 5, "خمس": 5, "خمسه": 5,
    "ستة": 6, "ست": 6, "سته": 6,
    "سبعة": 7, "سبع": 7, "سبعه": 7,
    "ثمانية": 8, "ثماني": 8, "ثمان": 8, "ثمانيه": 8,
    "تسعة": 9, "تسع": 9, "تسعه": 9,
}

_AR_TENS: dict[str, int] = {
    "عشرة": 10, "عشر": 10, "عشره": 10,
    "عشرون": 20, "عشرين": 20,
    "ثلاثون": 30, "ثلاثين": 30,
    "اربعون": 40, "اربعين": 40,
    "خمسون": 50, "خمسين": 50,
    "ستون": 60, "ستين": 60,
    "سبعون": 70, "سبعين": 70,
    "ثمانون": 80, "ثمانين": 80,
    "تسعون": 90, "تسعين": 90,
}

_AR_SCALES: dict[str, int] = {
    "مئة": 100, "مائة": 100, "مية": 100, "مئه": 100, "مائه": 100,
    "مئتان": 200, "مئتين": 200, "مائتان": 200, "مائتين": 200,
    "ثلاثمئة": 300, "ثلاثمائة": 300,
    "اربعمئة": 400, "اربعمائة": 400,
    "خمسمئة": 500, "خمسمائة": 500,
    "ستمئة": 600, "ستمائة": 600,
    "سبعمئة": 700, "سبعمائة": 700,
    "ثمانمئة": 800, "ثمانمائة": 800,
    "تسعمئة": 900, "تسعمائة": 900,
    "الف": 1000, "الفا": 1000, "الاف": 1000,
    "الفان": 2000, "الفين": 2000,
    "مليون": 1_000_000, "مليونا": 1_000_000, "مليونان": 2_000_000,
    "مليونين": 2_000_000,
}

# Standalone words that frequently have non-numeric idiomatic translations:
# يوم الأحد (Sunday), لا أحد (nobody), الله الأحد (Al-Ahad), مرة واحدة (once/a single time).
_AR_AMBIGUOUS_STANDALONE: frozenset[str] = frozenset({"احد", "احدى", "واحد", "واحدة"})

# Backwards-compatible flat view
_NUMBER_WORDS_AR: dict[str, int] = {**_AR_UNITS, **_AR_TENS, **_AR_SCALES}


def _normalize_ar_token(token: str) -> str:
    return (
        token.replace("أ", "ا")
        .replace("إ", "ا")
        .replace("آ", "ا")
        .replace("ى", "ي")
    )


def _strip_ar_conjunction(token: str) -> str:
    """Strip leading 'و' (and) when attached to an Arabic number word (e.g., وعشرون -> عشرون)."""
    if len(token) > 2 and token.startswith("و"):
        rest = token[1:]
        if rest in _AR_TENS or rest in _AR_UNITS or rest in _AR_SCALES:
            return rest
    return token


def _extract_ar_words(text: str) -> tuple[Counter[str], Counter[str]]:
    """Extract (unambiguous_words, ambiguous_words) from Arabic text, parsing compounds."""
    raw_tokens = [_normalize_ar_token(t) for t in _WORD_TOKEN.findall(text or "")]
    unambiguous: Counter[str] = Counter()
    ambiguous: Counter[str] = Counter()
    i = 0
    n = len(raw_tokens)
    while i < n:
        tok = _strip_ar_conjunction(raw_tokens[i])
        nxt = _strip_ar_conjunction(raw_tokens[i + 1]) if i + 1 < n else ""

        # Teens: احد عشر (11) .. تسعة عشر (19)
        if tok in _AR_UNITS and nxt in ("عشر", "عشرة", "عشره"):
            unambiguous[str(10 + _AR_UNITS[tok])] += 1
            i += 2
            continue

        # Compound 21..99: ثلاثة وعشرون (3 + 20 = 23)
        if tok in _AR_UNITS and nxt in _AR_TENS and _AR_TENS[nxt] >= 20:
            unambiguous[str(_AR_UNITS[tok] + _AR_TENS[nxt])] += 1
            i += 2
            continue

        # Multiplied scale: ثلاث مئة (300), خمسة الاف (5000), ثلاثة ملايين
        if tok in _AR_UNITS and nxt in ("مئة", "مائة", "مية", "مئه", "مائه"):
            unambiguous[str(_AR_UNITS[tok] * 100)] += 1
            i += 2
            continue
        if tok in _AR_UNITS and nxt in ("الف", "الفا", "الاف"):
            unambiguous[str(_AR_UNITS[tok] * 1000)] += 1
            i += 2
            continue

        if tok in _AR_AMBIGUOUS_STANDALONE:
            ambiguous[str(_AR_UNITS[tok])] += 1
        elif tok in _AR_UNITS:
            unambiguous[str(_AR_UNITS[tok])] += 1
        elif tok in _AR_TENS:
            unambiguous[str(_AR_TENS[tok])] += 1
        elif tok in _AR_SCALES:
            unambiguous[str(_AR_SCALES[tok])] += 1
        i += 1

    return unambiguous, ambiguous


# --------------------------------------------------------------------------- #
# Target side: number words for all 12 configured target languages
# --------------------------------------------------------------------------- #

_NUMBER_WORDS_EN: dict[str, int] = {
    "one": 1, "single": 1, "once": 1, "two": 2, "twice": 2, "three": 3,
    "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
    "seventy": 70, "eighty": 80, "ninety": 90,
    "hundred": 100, "thousand": 1000, "million": 1_000_000,
}

_NUMBER_WORDS_IT: dict[str, int] = {
    "uno": 1, "una": 1, "un": 1, "due": 2, "tre": 3, "quattro": 4, "cinque": 5,
    "sei": 6, "sette": 7, "otto": 8, "nove": 9, "dieci": 10,
    "undici": 11, "dodici": 12, "tredici": 13, "quattordici": 14, "quindici": 15,
    "sedici": 16, "diciassette": 17, "diciotto": 18, "diciannove": 19,
    "venti": 20, "trenta": 30, "quaranta": 40, "cinquanta": 50, "sessanta": 60,
    "settanta": 70, "ottanta": 80, "novanta": 90,
    "cento": 100, "duecento": 200, "trecento": 300, "quattrocento": 400,
    "cinquecento": 500, "seicento": 600, "settecento": 700, "ottocento": 800,
    "novecento": 900, "mille": 1000, "mila": 1000, "duemila": 2000,
    "milione": 1_000_000, "milioni": 1_000_000,
}

_NUMBER_WORDS_FR: dict[str, int] = {
    "un": 1, "une": 1, "deux": 2, "trois": 3, "quatre": 4, "cinq": 5,
    "six": 6, "sept": 7, "huit": 8, "neuf": 9, "dix": 10,
    "onze": 11, "douze": 12, "treize": 13, "quatorze": 14, "quinze": 15,
    "seize": 16, "vingt": 20, "trente": 30, "quarante": 40, "cinquante": 50,
    "soixante": 60, "cent": 100, "cents": 100, "mille": 1000,
    "million": 1_000_000, "millions": 1_000_000,
}

_NUMBER_WORDS_DE: dict[str, int] = {
    "eins": 1, "ein": 1, "eine": 1, "einen": 1, "einem": 1, "einer": 1,
    "zwei": 2, "drei": 3, "vier": 4, "fünf": 5, "fuenf": 5, "sechs": 6,
    "sieben": 7, "acht": 8, "neun": 9, "zehn": 10,
    "elf": 11, "zwölf": 12, "zwoelf": 12, "dreizehn": 13, "vierzehn": 14,
    "fünfzehn": 15, "sechzehn": 16, "siebzehn": 17, "achtzehn": 18, "neunzehn": 19,
    "zwanzig": 20, "dreißig": 30, "dreissig": 30, "vierzig": 40, "fünfzig": 50,
    "sechzig": 60, "siebzig": 70, "achtzig": 80, "neunzig": 90,
    "hundert": 100, "einhundert": 100, "zweihundert": 200, "dreihundert": 300,
    "tausend": 1000, "eintausend": 1000, "zweitausend": 2000,
    "million": 1_000_000, "millionen": 1_000_000,
}

_NUMBER_WORDS_ES: dict[str, int] = {
    "uno": 1, "una": 1, "un": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5,
    "seis": 6, "siete": 7, "ocho": 8, "nueve": 9, "diez": 10,
    "once": 11, "doce": 12, "trece": 13, "catorce": 14, "quince": 15,
    "dieciséis": 16, "dieciseis": 16, "diecisiete": 17, "dieciocho": 18,
    "diecinueve": 19, "veinte": 20, "veintiuno": 21, "veintidós": 22,
    "veintidos": 22, "veintitrés": 23, "veintitres": 23, "veinticuatro": 24,
    "veinticinco": 25, "treinta": 30, "cuarenta": 40, "cincuenta": 50,
    "sesenta": 60, "setenta": 70, "ochenta": 80, "noventa": 90,
    "cien": 100, "ciento": 100, "doscientos": 200, "trescientos": 300,
    "quinientos": 500, "mil": 1000, "millón": 1_000_000, "millon": 1_000_000,
    "millones": 1_000_000,
}

_NUMBER_WORDS_ID: dict[str, int] = {
    "satu": 1, "sebuah": 1, "dua": 2, "tiga": 3, "empat": 4, "lima": 5,
    "enam": 6, "tujuh": 7, "delapan": 8, "sembilan": 9, "sepuluh": 10,
    "sebelas": 11, "puluh": 10, "belas": 10,
    "seratus": 100, "ratus": 100, "seribu": 1000, "ribu": 1000,
    "sejuta": 1_000_000, "juta": 1_000_000,
}

_NUMBER_WORDS_TR: dict[str, int] = {
    "bir": 1, "iki": 2, "üç": 3, "uc": 3, "dört": 4, "dort": 4, "beş": 5, "bes": 5,
    "altı": 6, "alti": 6, "yedi": 7, "sekiz": 8, "dokuz": 9, "on": 10,
    "yirmi": 20, "otuz": 30, "kırk": 40, "kirk": 40, "elli": 50,
    "altmış": 60, "altmis": 60, "yetmiş": 70, "yetmis": 70,
    "seksen": 80, "doksan": 90, "yüz": 100, "yuz": 100, "bin": 1000,
    "milyon": 1_000_000,
}

_NUMBER_WORDS_UR: dict[str, int] = {
    "ایک": 1, "دو": 2, "تین": 3, "چار": 4, "پانچ": 5, "چھ": 6, "سات": 7,
    "آٹھ": 8, "نو": 9, "دس": 10, "گیارہ": 11, "بارہ": 12, "تیرہ": 13,
    "چودہ": 14, "پندرہ": 15, "سولہ": 16, "سترہ": 17, "اٹھارہ": 18, "انیس": 19,
    "بیس": 20, "تیس": 30, "چالیس": 40, "پچاس": 50, "ساٹھ": 60, "ستر": 70,
    "اسی": 80, "نوے": 90, "سو": 100, "ہزار": 1000, "لاکھ": 100_000,
    "ملین": 1_000_000, "دس لاکھ": 1_000_000,
}

_NUMBER_WORDS_FA: dict[str, int] = {
    "یک": 1, "دو": 2, "سه": 3, "چهار": 4, "پنج": 5, "شش": 6, "هفت": 7,
    "هشت": 8, "نه": 9, "ده": 10, "یازده": 11, "دوازده": 12, "سیزده": 13,
    "چهارده": 14, "پانزده": 15, "شانزده": 16, "هفده": 17, "هجده": 18, "نوزده": 19,
    "بیست": 20, "سی": 30, "چهل": 40, "پنجاه": 50, "شصت": 60, "هفتاد": 70,
    "هشتاد": 80, "نود": 90, "صد": 100, "یکصد": 100, "دویست": 200, "سیصد": 300,
    "پانصد": 500, "هزار": 1000, "میلیون": 1_000_000,
}

_NUMBER_WORDS_PS: dict[str, int] = {
    "یو": 1, "يوه": 1, "یوه": 1, "دوه": 2, "درې": 3, "دري": 3, "څلور": 4,
    "پنځه": 5, "شپږ": 6, "اووه": 7, "اته": 8, "نهه": 9, "لس": 10,
    "یوولس": 11, "دولس": 12, "دیارلس": 13, "څوارلس": 14, "پنځلس": 15,
    "شپاړس": 16, "اوولس": 17, "اتلس": 18, "نولس": 19,
    "شل": 20, "دېرش": 30, "څلوېښت": 40, "پنځوس": 50, "شپېته": 60,
    "اویا": 70, "اتیا": 80, "نوي": 90, "سل": 100, "زر": 1000, "زره": 1000,
    "میلیون": 1_000_000, "ملیون": 1_000_000,
}

_NUMBER_WORDS_BN: dict[str, int] = {
    "এক": 1, "একটি": 1, "দুই": 2, "দুটি": 2, "তিন": 3, "তিনটি": 3,
    "চার": 4, "চারটি": 4, "পাঁচ": 5, "পাঁচটি": 5, "ছয়": 6, "ছয়": 6,
    "সাত": 7, "আট": 8, "নয়": 9, "নয়": 9, "দশ": 10,
    "এগারো": 11, "বারো": 12, "তেরো": 13, "চৌদ্দ": 14, "পনেরো": 15,
    "ষোলো": 16, "সতেরো": 17, "আঠারো": 18, "উনিশ": 19,
    "বিশ": 20, "কুড়ি": 20, "ত্রিশ": 30, "চল্লিশ": 40, "পঞ্চাশ": 50,
    "ষাট": 60, "সত্তর": 70, "আশি": 80, "নব্বই": 90,
    "শত": 100, "একশ": 100, "একশত": 100, "হাজার": 1000,
    "লক্ষ": 100_000, "লাখ": 100_000, "মিলিয়ন": 1_000_000,
}

_NUMBER_WORDS_SW: dict[str, int] = {
    "moja": 1, "mmoja": 1, "mbili": 2, "wawili": 2, "tatu": 3, "watatu": 3,
    "nne": 4, "wanne": 4, "tano": 5, "watano": 5, "sita": 6, "saba": 7,
    "nane": 8, "tisa": 9, "kumi": 10, "ishirini": 20, "thelathini": 30,
    "arobaini": 40, "hamsini": 50, "sitini": 60, "sabini": 70, "themanini": 80,
    "tisini": 90, "mia": 100, "elfu": 1000, "milioni": 1_000_000,
}

NUMBER_WORDS_BY_LANG: dict[str, dict[str, int]] = {
    "en": _NUMBER_WORDS_EN,
    "it": _NUMBER_WORDS_IT,
    "fr": _NUMBER_WORDS_FR,
    "de": _NUMBER_WORDS_DE,
    "es": _NUMBER_WORDS_ES,
    "id": _NUMBER_WORDS_ID,
    "tr": _NUMBER_WORDS_TR,
    "ur": _NUMBER_WORDS_UR,
    "fa": _NUMBER_WORDS_FA,
    "ps": _NUMBER_WORDS_PS,
    "bn": _NUMBER_WORDS_BN,
    "sw": _NUMBER_WORDS_SW,
}

#: All languages with number-word coverage (ar + all 12 supported targets).
NUMBER_CHECKED_LANGUAGES: frozenset[str] = frozenset({"ar", *NUMBER_WORDS_BY_LANG})


def catalogue_parity_problems(configured: Iterable[str]) -> list[str]:
    """Return catalogue/table mismatches for ``configured`` (empty = parity)."""
    wanted = {str(code).strip().lower() for code in configured if str(code).strip()}
    tables = set(NUMBER_WORDS_BY_LANG)
    problems: list[str] = []
    for code in sorted(wanted - tables):
        problems.append(f"target '{code}' has no number-word table")
    for code in sorted(tables - wanted):
        problems.append(f"number-word table '{code}' is not a supported target")
    return problems


def assert_catalogue_parity(configured: Iterable[str] | None = None) -> None:
    """Raise ``RuntimeError`` unless every configured target has a number-word table."""
    problems = catalogue_parity_problems(
        TARGET_LANGUAGE_CODES if configured is None else configured
    )
    if problems:
        raise RuntimeError(
            "number-word catalogue/table parity broken (§66): " + "; ".join(problems)
        )


assert_catalogue_parity(TARGET_LANGUAGE_CODES)


def _digit_values(text: str) -> Counter[str]:
    folded = (text or "").translate(_DIGIT_FOLD_TABLE)
    # Normalize grouped thousands (e.g. 1,000 or 1.000 -> 1000) without touching decimals like 3.14.
    folded = _GROUPED_THOUSANDS.sub(
        lambda m: m.group(1).replace(",", "").replace(".", ""), folded
    )
    values: Counter[str] = Counter()
    for match in _NUMBER_TOKEN.finditer(folded):
        values[match.group(0)] += 1
    return values


def _target_word_values(text: str, words: dict[str, int], lang: str) -> Counter[str]:
    """Extract simple + compound number words for a target language."""
    tokens = _WORD_TOKEN.findall((text or "").lower())
    values: Counter[str] = Counter()
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        val = words.get(tok)
        if val is None:
            i += 1
            continue
        nxt_val = words.get(tokens[i + 1]) if i + 1 < n else None
        # Handle connector word between tens and units (e.g., es "treinta y tres", sw "kumi na tano", fr "vingt et un")
        if (
            i + 2 < n
            and tokens[i + 1] in ("y", "et", "na", "و", "dan")
            and words.get(tokens[i + 2]) is not None
        ):
            third_val = words[tokens[i + 2]]
            if 10 <= val < 100 and 1 <= third_val < 10:
                values[str(val + third_val)] += 1
                i += 3
                continue
        # Handle adjacent tens + unit (e.g., en "twenty three", fr "dix sept", tr "yirmi üç", id "dua puluh")
        if nxt_val is not None:
            if lang == "id" and 1 <= val < 10 and nxt_val == 10 and tokens[i + 1] == "belas":
                values[str(10 + val)] += 1
                i += 2
                continue
            if lang == "id" and 1 <= val < 10 and nxt_val == 10 and tokens[i + 1] == "puluh":
                tens_v = val * 10
                if i + 2 < n and words.get(tokens[i + 2], 0) in range(1, 10):
                    values[str(tens_v + words[tokens[i + 2]])] += 1
                    i += 3
                else:
                    values[str(tens_v)] += 1
                    i += 2
                continue
            if 1 <= val < 10 and nxt_val in (100, 1000, 1_000_000):
                values[str(val * nxt_val)] += 1
                i += 2
                continue
            if 10 <= val < 100 and 1 <= nxt_val < 10:
                values[str(val + nxt_val)] += 1
                i += 2
                continue
        values[str(val)] += 1
        i += 1
    return values


def _target_lang_key(language: str) -> str:
    return (language or "").strip().lower().split("-")[0][:2]


def extract_source_numbers(text: str) -> Counter[str]:
    """Numeric values present in an Arabic source: digits + unambiguous number words."""
    digits = _digit_values(text)
    unambiguous, _ = _extract_ar_words(text)
    return digits + unambiguous


def extract_target_numbers(text: str, language: str) -> Counter[str]:
    """Numeric values present in a target-language translation."""
    values = _digit_values(text)
    lang = _target_lang_key(language)
    words = NUMBER_WORDS_BY_LANG.get(lang)
    if words is not None:
        values = values + _target_word_values(text, words, lang)
    return values


def number_warnings(
    source: str, target: str, language: str
) -> list[tuple[str, str]]:
    """Three-tier number check returning ``(code, message)`` pairs (§66/§101)."""
    lang = _target_lang_key(language)
    has_word_table = lang in NUMBER_WORDS_BY_LANG

    src_digits = _digit_values(source)
    src_words, src_ambiguous = _extract_ar_words(source)
    tgt = extract_target_numbers(target, language)

    warnings: list[tuple[str, str]] = []

    # 1. Explicit digits in source are ALWAYS strictly verified (CRITICAL -> BLOCK).
    missing_digits = src_digits - tgt
    for n in sorted(missing_digits.elements()):
        warnings.append(
            (CODE_MISMATCH, f"number '{n}' from source is missing in translation")
        )

    # 2. Unambiguous Arabic number words: CRITICAL when target has word table;
    #    MEDIUM coverage-gap when target language has no word table.
    remaining_tgt = tgt - src_digits
    missing_words = src_words - remaining_tgt
    if missing_words:
        if has_word_table:
            for n in sorted(missing_words.elements()):
                warnings.append(
                    (
                        CODE_MISMATCH,
                        f"number '{n}' from source is missing in translation",
                    )
                )
        else:
            warnings.append(
                (
                    CODE_LANGUAGE_UNSUPPORTED,
                    f"no number-word table for language '{language}'; source number words "
                    "could not be verified",
                )
            )

    # 3. Ambiguous Arabic standalone words (احد/احدى/واحد/واحدة):
    #    Only escalate to CRITICAL if target introduced an UNEXPLAINED different number;
    #    otherwise emit a non-blocking MEDIUM warning (or stay clean if matched).
    remaining_tgt_after_words = remaining_tgt - src_words
    missing_ambiguous = src_ambiguous - remaining_tgt_after_words
    if missing_ambiguous:
        extra_tgt_numbers = remaining_tgt_after_words - src_ambiguous
        if extra_tgt_numbers:
            for n in sorted(missing_ambiguous.elements()):
                warnings.append(
                    (
                        CODE_MISMATCH,
                        f"number '{n}' from source is missing in translation",
                    )
                )
        elif has_word_table:
            warnings.append(
                (
                    CODE_SOURCE_AMBIGUOUS,
                    "source contains an ambiguous Arabic number word (أحد/واحد) "
                    "without a numeric equivalent in translation",
                )
            )

    return warnings


def number_mismatches(source: str, target: str, language: str) -> list[str]:
    """§66/§101 critical mismatches only (backwards-compatible helper)."""
    return [
        msg
        for code, msg in number_warnings(source, target, language)
        if code == CODE_MISMATCH
    ]
