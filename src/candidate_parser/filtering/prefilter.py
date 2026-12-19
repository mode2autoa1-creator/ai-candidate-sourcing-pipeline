"""Локальный префильтр сообщений: `evaluate_prefilter` (Phase 4).

Чистая функция `(текст, config) → PrefilterResult` (`PROJECT_RULES §3`). Не знает
про AI, n8n, сеть и storage — только текст и конфигурацию.

Реализует порядок решения ADR-0009 / `PROJECT_LOGIC §8` шаг 4 дословно:

1. есть маркер рекламы и нет сильного сигнала поиска работы → `reject`;
2. есть субъект найма и нет сильного сигнала поиска работы → `reject`;
3. есть сильный сигнал и нет субъекта найма → `strong_analyze`;
4. есть и сильный сигнал, и субъект найма → `analyze` (решает модель, не фильтр);
5. есть первое лицо и минимум `min_weak_signals_with_first_person` доп. сигналов
   → `analyze`;
6. иначе → `reject`.

**Негативный сигнал — это субъект действия, а не слово** (ADR-0009): отдельные
слова `vacancy`/`обучение`/`курсы`/`агентство`/`резюме` НЕ входят в списки
`hiring_subject`/`advertising` именно потому, что встречаются у настоящих
кандидатов — вето по слову теряло 24% кандидатов на калибровочном корпусе.
Языковые коды сигналов — технические (`uk`/`ru`/`en`, `LanguageCode`), не
результат детекции языка модели: сообщение сопоставляется сразу со всеми тремя
списками, отдельная классификация языка для решения не нужна — это и даёт
поддержку смешанного (mixed) текста без явного языкового роутинга.
"""

from candidate_parser.domain.analysis import PrefilterResult
from candidate_parser.domain.enums import PrefilterDecision
from candidate_parser.domain.filters import FiltersConfig, PhraseSignals, WeakSignalWords
from candidate_parser.filtering import signals as sig


def _match_phrases(category: str, phrases: PhraseSignals, text: str) -> list[str]:
    """Сопоставляет одну категорию фраз по всем трём языкам, тегируя находки.

    Формат тега — `<категория>:<язык>:<фраза>`: даёт explainability (requirement
    6) без отдельного поля в контракте `PrefilterResult` (у него уже есть
    единый `signals: list[str]`, дублировать контракт не нужно).
    """
    found: list[str] = []
    for lang, words in (("en", phrases.en), ("ru", phrases.ru), ("uk", phrases.uk)):
        pattern = sig.compile_phrase_pattern(words)
        found.extend(f"{category}:{lang}:{phrase}" for phrase in sig.find_all(pattern, text))
    return found


def _match_weak_signals(weak: WeakSignalWords, text: str) -> list[str]:
    """Дополнительные (слабые) сигналы: роль, технологии, локация, формат работы."""
    found: list[str] = []
    found += _match_phrases("weak_role", weak.role_words, text)
    found += _match_phrases("weak_location", weak.location_words, text)
    found += _match_phrases("weak_work_mode", weak.work_mode_words, text)
    tech_pattern = sig.compile_phrase_pattern(weak.tech_words)
    found += [f"weak_tech:{phrase}" for phrase in sig.find_all(tech_pattern, text)]
    return found


def evaluate_prefilter(text: str, config: FiltersConfig) -> PrefilterResult:
    """Решает `reject`/`analyze`/`strong_analyze` без обращения к модели.

    Пустой или короткий текст (в т.ч. сообщение из одного вложения —
    `SourceMessage.has_attachment`, здесь не участвует: у чистой функции нет
    оснований додумывать содержимое вложения) даёт ноль сигналов и естественно
    попадает в `reject` через тот же порядок решения — без придуманного
    отдельного правила для этого случая (requirement 5: без выдуманных фактов).
    """
    normalized = sig.normalize_text(text)[: config.thresholds.max_text_length]

    strong = _match_phrases("strong_job_seeking", config.strong_job_seeking, normalized)
    first_person = _match_phrases("first_person", config.first_person, normalized)
    hiring = _match_phrases("hiring_subject", config.hiring_subject, normalized)
    advertising = _match_phrases("advertising", config.advertising, normalized)
    weak = _match_weak_signals(config.weak_signals, normalized)

    has_experience = sig.EXPERIENCE_PATTERN.search(normalized) is not None
    has_contact = sig.CONTACT_PATTERN.search(normalized) is not None
    weak_count = len(weak) + has_experience + has_contact

    has_strong = bool(strong)
    has_hiring = bool(hiring)
    has_advertising = bool(advertising)
    has_first_person = bool(first_person)

    if has_advertising and not has_strong:
        decision = PrefilterDecision.REJECT
    elif has_hiring and not has_strong:
        decision = PrefilterDecision.REJECT
    elif has_strong and not has_hiring:
        decision = PrefilterDecision.STRONG_ANALYZE
    elif has_strong and has_hiring:
        decision = PrefilterDecision.ANALYZE
    elif has_first_person and weak_count >= config.thresholds.min_weak_signals_with_first_person:
        decision = PrefilterDecision.ANALYZE
    else:
        decision = PrefilterDecision.REJECT

    signals = [
        *strong,
        *first_person,
        *hiring,
        *advertising,
        *weak,
        *(["weak:experience_years"] if has_experience else []),
        *(["weak:contact"] if has_contact else []),
    ]
    return PrefilterResult(decision=decision, signals=signals)
