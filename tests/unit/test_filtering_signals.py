"""Тесты нормализации и регулярок префильтра (Phase 4, requirement 7).

Порядок: нормализация текста (unicode/невидимые символы), сопоставление фраз
(границы слова, отсутствие ложных подстрок), регулярки опыта/контактов,
защита от непредсказуемой сложности (ReDoS) на аномальном вводе.
"""

import time

from candidate_parser.filtering import signals as sig

# --- normalize_text -----------------------------------------------------------


def test_normalize_casefolds_cyrillic_and_latin() -> None:
    assert sig.normalize_text("ОТКРЫТ К ПРЕДЛОЖЕНИЯМ") == "открыт к предложениям"
    assert sig.normalize_text("OPEN TO WORK") == "open to work"


def test_normalize_strips_invisible_characters() -> None:
    zwsp = chr(0x200B)
    zwnj = chr(0x200C)
    bom = chr(0xFEFF)
    raw = f"от{zwsp}крыт{zwnj} к предложениям{bom}"
    assert sig.normalize_text(raw) == "открыт к предложениям"


def test_normalize_collapses_whitespace_and_strips_ends() -> None:
    assert sig.normalize_text("  ищу    работу  \n\t") == "ищу работу"


def test_normalize_nfkc_folds_fullwidth_latin() -> None:
    # Полноширинные латинские буквы (U+FF21...) — типичный способ обойти
    # простое сравнение подстроки. NFKC схлопывает их к обычным ASCII.
    fullwidth_open = "Ｏｐｅｎ"  # "Open" полноширинными буквами
    assert sig.normalize_text(fullwidth_open) == "open"


def test_normalize_does_not_mutate_source_message_text() -> None:
    # normalize_text — чистая функция над копией; сам вызов не должен ничего
    # менять в исходной строке (строки в Python неизменяемы, но фиксируем как
    # инвариант поведения на будущее).
    original = "Ищу Работу"
    sig.normalize_text(original)
    assert original == "Ищу Работу"


# --- compile_phrase_pattern / find_all -----------------------------------------


def test_phrase_pattern_matches_whole_word_only() -> None:
    pattern = sig.compile_phrase_pattern(["мой"])
    assert sig.find_all(pattern, sig.normalize_text("Мой проект")) == ["мой"]
    # "мой" — подстрока "домой", но не отдельное слово: ложного совпадения быть не должно.
    assert sig.find_all(pattern, sig.normalize_text("Иду домой")) == []


def test_phrase_pattern_short_token_does_not_match_inside_longer_word() -> None:
    pattern = sig.compile_phrase_pattern(["go"])
    assert sig.find_all(pattern, sig.normalize_text("Пишу на Go")) == ["go"]
    assert sig.find_all(pattern, sig.normalize_text("I am going home")) == []
    assert sig.find_all(pattern, sig.normalize_text("Golang developer")) == []


def test_phrase_pattern_matches_multiword_phrase() -> None:
    pattern = sig.compile_phrase_pattern(["open to work"])
    assert sig.find_all(pattern, sig.normalize_text("Open to work now")) == ["open to work"]
    assert sig.find_all(pattern, sig.normalize_text("wide open to work-related")) == [
        "open to work"
    ]


def test_phrase_pattern_empty_list_returns_none_and_matches_nothing() -> None:
    assert sig.compile_phrase_pattern([]) is None
    assert sig.find_all(None, "anything") == []


def test_find_all_deduplicates_repeated_matches() -> None:
    pattern = sig.compile_phrase_pattern(["ищу"])
    assert sig.find_all(pattern, sig.normalize_text("ищу ищу работу")) == ["ищу"]


# --- EXPERIENCE_PATTERN ---------------------------------------------------------


def test_experience_pattern_matches_en_ru_uk() -> None:
    assert sig.EXPERIENCE_PATTERN.search(sig.normalize_text("7 years")) is not None
    assert sig.EXPERIENCE_PATTERN.search(sig.normalize_text("4 yrs")) is not None
    assert sig.EXPERIENCE_PATTERN.search(sig.normalize_text("3+ years")) is not None
    assert sig.EXPERIENCE_PATTERN.search(sig.normalize_text("5 лет")) is not None
    assert sig.EXPERIENCE_PATTERN.search(sig.normalize_text("3 года")) is not None
    assert sig.EXPERIENCE_PATTERN.search(sig.normalize_text("1 год")) is not None
    assert sig.EXPERIENCE_PATTERN.search(sig.normalize_text("5 років")) is not None
    assert sig.EXPERIENCE_PATTERN.search(sig.normalize_text("1 рік")) is not None


def test_experience_pattern_does_not_match_unrelated_numbers() -> None:
    assert sig.EXPERIENCE_PATTERN.search(sig.normalize_text("closed the quarter at 120%")) is None
    assert sig.EXPERIENCE_PATTERN.search(sig.normalize_text("2026 год начался")) is None


# --- CONTACT_PATTERN -------------------------------------------------------------


def test_contact_pattern_matches_email() -> None:
    assert sig.CONTACT_PATTERN.search(sig.normalize_text("hr@company.com")) is not None


def test_contact_pattern_matches_bare_domain_url() -> None:
    assert sig.CONTACT_PATTERN.search(sig.normalize_text("linkedin.com/in/someone")) is not None
    assert sig.CONTACT_PATTERN.search(sig.normalize_text("Portfolio: behance.net/xxx")) is not None


def test_contact_pattern_matches_telegram_handle() -> None:
    assert sig.CONTACT_PATTERN.search(sig.normalize_text("ping @some_handle")) is not None


def test_contact_pattern_no_match_on_plain_text() -> None:
    assert sig.CONTACT_PATTERN.search(sig.normalize_text("Отличного года всем!")) is None


# --- Защита от непредсказуемой сложности (ReDoS) --------------------------------


def test_phrase_matching_stays_linear_on_adversarial_input() -> None:
    """Длинный ввод без единого совпадения не должен давать заметный backtracking.

    Регресс-страж: если кто-то заменит `\\b(?:escaped|alternation)\\b` на
    паттерн с вложенными квантификаторами, этот тест начнёт заметно тормозить
    или зависать раньше, чем упадёт по времени с ошибкой assert.
    """
    phrases = ["open to work", "looking for a job", "ищу работу", "шукаю роботу"] * 20
    pattern = sig.compile_phrase_pattern(phrases)
    adversarial = "a" * 50_000 + "!"

    started = time.monotonic()
    result = sig.find_all(pattern, adversarial)
    elapsed = time.monotonic() - started

    assert result == []
    assert elapsed < 1.0


def test_experience_and_contact_patterns_stay_linear_on_adversarial_input() -> None:
    adversarial = ("1" * 40 + " ") * 500 + "@" * 500
    started = time.monotonic()
    sig.EXPERIENCE_PATTERN.search(adversarial)
    sig.CONTACT_PATTERN.search(adversarial)
    elapsed = time.monotonic() - started
    assert elapsed < 1.0
