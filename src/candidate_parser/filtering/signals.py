"""Нормализация текста и регулярки для локального префильтра (Phase 4).

Регулярки опыта/контактов живут здесь, а не в `config/filters.yaml`
(`docs/phases/phase-4.md`: «YAML — не место для regex, их нужно тестировать»).

## Защита от непредсказуемой сложности и потери Unicode (requirement 7)

- `normalize_text` использует `casefold()`, а не `.lower()` — корректное
  регистронезависимое сравнение для не-ASCII (`.lower()` не сворачивает часть
  Unicode-регистровых пар); `unicodedata.normalize("NFKC", …)` схлопывает
  Unicode-варианты одного символа (например, полноширинные латинские буквы),
  которыми можно попытаться обойти сопоставление подстроки. Невидимые
  форматирующие символы (zero-width space и аналоги) вырезаются ДО
  сопоставления — иначе фраза с внедрённым невидимым символом внутри не
  совпадёт ни с одним сигналом;
- фразы из конфига компилируются в ОДНУ regex-альтернацию экранированных
  (`re.escape`) литералов с границами `\\b` — без вложенных квантификаторов
  над одним и тем же классом символов, поэтому совпадение линейно по длине
  текста независимо от числа и длины фраз (никакого catastrophic backtracking);
- `EXPERIENCE_PATTERN`/`CONTACT_PATTERN` — тот же принцип: квантификаторы
  ограничены сверху явными числами (`{1,63}` и т.п.), а не безграничным `+`/`*`
  над пересекающимися классами;
- вызывающий код (`prefilter.py`) обязан обрезать текст до
  `FilterThresholds.max_text_length` ДО вызова любого сопоставления — это
  верхняя граница на объём работы регулярок независимо от длины исходного
  сообщения.
"""

import re
import unicodedata
from collections.abc import Iterable

# Невидимые/форматирующие символы, которыми можно обойти сопоставление подстроки:
# zero-width space, non-joiner, joiner, word joiner, BOM/zero-width no-break space.
# Заданы кодпоинтами через chr(), а не литеральными глифами в исходнике — иначе
# невидимые символы в самом файле было бы невозможно ни увидеть, ни проверить diff'ом.
_INVISIBLE_CODEPOINTS = (0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF)
_INVISIBLE_CHARS = re.compile("[" + "".join(chr(code) for code in _INVISIBLE_CODEPOINTS) + "]")
_WHITESPACE = re.compile(r"\s+")


def normalize_text(text: str) -> str:
    """Приводит текст к форме, безопасной и стабильной для сопоставления сигналов.

    Работает с КОПИЕЙ текста для целей фильтра — исходный `SourceMessage.text`
    эта функция не трогает и никак не подменяет (`PROJECT_LOGIC §8 шаг 3`,
    требование 6: evidence обязан оставаться дословным).
    """
    without_invisible = _INVISIBLE_CHARS.sub("", text)
    collapsed = _WHITESPACE.sub(" ", without_invisible)
    return unicodedata.normalize("NFKC", collapsed).casefold().strip()


def compile_phrase_pattern(phrases: Iterable[str]) -> re.Pattern[str] | None:
    """Компилирует список фраз в одну regex-альтернацию с границами слова.

    Каждая фраза нормализуется тем же способом, что и целевой текст (иначе
    границы регистра/пробелов разойдутся), затем экранируется — альтернация не
    содержит вложенных квантификаторов, поэтому совпадение линейно по длине
    текста вне зависимости от количества фраз. `None`, если фраз нет: пустая
    альтернация `(?:)` совпала бы с чем угодно, что нам не нужно.
    """
    normalized = [normalize_text(phrase) for phrase in phrases]
    normalized = [phrase for phrase in normalized if phrase]
    if not normalized:
        return None
    body = "|".join(re.escape(phrase) for phrase in normalized)
    return re.compile(rf"\b(?:{body})\b")


def find_all(pattern: re.Pattern[str] | None, text: str) -> list[str]:
    """Все найденные в тексте фразы паттерна, без дублей, в порядке появления."""
    if pattern is None:
        return []
    seen: dict[str, None] = {}
    for match in pattern.finditer(text):
        seen.setdefault(match.group(0), None)
    return list(seen)


# --- Регулярка опыта: EN/RU/UK, ограниченные квантификаторы -----------------
# `\d{1,2}` — опыт человека не выражается в вакансии/сообщении трёхзначным
# числом лет, граница одновременно не даёт квантификатору расти безгранично.
# Ведущий `\b` обязателен: без него `\d{1,2}` совпадает с хвостом более длинного
# числа (например, «26 год» внутри года «2026 год»), а не только с отдельным
# числом лет.
_EXPERIENCE_EN = r"\b\d{1,2}\+?\s?(?:years?|yrs?)\b"
_EXPERIENCE_RU = r"\b\d{1,2}\+?\s?(?:лет|года?)\b"
_EXPERIENCE_UK = r"\b\d{1,2}\+?\s?(?:років|роки?|рік)\b"
EXPERIENCE_PATTERN = re.compile(
    rf"(?:{_EXPERIENCE_EN})|(?:{_EXPERIENCE_RU})|(?:{_EXPERIENCE_UK})"
)

# --- Регулярка контактов: email / URL без схемы / telegram-handle -----------
# Все квантификаторы ограничены сверху — нет неограниченного `+`/`*` над
# пересекающимися классами символов (защита от ReDoS).
_EMAIL = r"[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,5}"
_URL = (
    r"(?:https?://)?(?:www\.)?[a-z0-9-]{1,63}(?:\.[a-z0-9-]{1,63}){0,4}"
    r"\.(?:com|net|org|io|dev|me|co|app)(?:/\S{0,200})?"
)
_TELEGRAM_HANDLE = r"@[a-z0-9_]{4,32}\b"
CONTACT_PATTERN = re.compile(rf"(?:{_EMAIL})|(?:{_URL})|(?:{_TELEGRAM_HANDLE})")
