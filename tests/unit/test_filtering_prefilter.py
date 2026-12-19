"""Тесты `evaluate_prefilter`: порядок решения ADR-0009 / `PROJECT_LOGIC §8` шаг 4.

Конфигурация берётся из настоящего `config/filters.example.yaml` через
`load_filters` — так тесты одновременно проверяют и логику, и то, что пример
конфига валиден и достаточен (расхождение между кодом и примером всплывёт
здесь же, а не в проде).
"""

from pathlib import Path

import pytest

from candidate_parser.config import load_filters
from candidate_parser.domain.enums import PrefilterDecision
from candidate_parser.filtering import evaluate_prefilter

REPO = Path(__file__).resolve().parents[2]
CONFIG = load_filters(REPO / "config" / "filters.example.yaml")


def _decision(text: str) -> PrefilterDecision:
    return evaluate_prefilter(text, CONFIG).decision


# --- Пример из example.yaml валиден и достаточен -------------------------------


def test_example_config_loads() -> None:
    assert CONFIG.strong_job_seeking.en
    assert CONFIG.strong_job_seeking.ru
    assert CONFIG.strong_job_seeking.uk
    assert CONFIG.thresholds.min_weak_signals_with_first_person == 2


# --- 1. Явная вакансия отклонена (hiring subject, нет сильного сигнала) --------


def test_vacancy_en_is_rejected() -> None:
    text = "We are hiring a Senior Java Developer. Send your CV to hr@company.com"
    assert _decision(text) == PrefilterDecision.REJECT


def test_vacancy_ru_is_rejected() -> None:
    text = "Открыта вакансия: Product Manager, Лиссабон, от 3 лет опыта. Резюме присылайте в личку."
    assert _decision(text) == PrefilterDecision.REJECT


def test_vacancy_uk_is_rejected() -> None:
    text = (
        "Відкрита вакансія: Product Manager, Кіпр, від 3 років досвіду. "
        "Резюме надсилайте в особисті."
    )
    assert _decision(text) == PrefilterDecision.REJECT


# --- 2. Явный кандидат проходит (сильный сигнал, нет субъекта найма) -----------


def test_strong_candidate_en_passes() -> None:
    text = "Open to work. Senior Backend Developer, 7 years, Python, FastAPI, AWS."
    result = evaluate_prefilter(text, CONFIG)
    assert result.decision == PrefilterDecision.STRONG_ANALYZE
    assert any(s.startswith("strong_job_seeking:en:") for s in result.signals)


def test_strong_candidate_ru_passes() -> None:
    text = "Ищу работу. Product Manager, 5 лет опыта, финтех, Лиссабон."
    assert _decision(text) == PrefilterDecision.STRONG_ANALYZE


def test_strong_candidate_uk_passes() -> None:
    text = (
        "Шукаю роботу. Product Manager, 5 років досвіду, Лімасол, "
        "розглядаю гібрид та віддалену роботу."
    )
    result = evaluate_prefilter(text, CONFIG)
    assert result.decision in (PrefilterDecision.STRONG_ANALYZE, PrefilterDecision.ANALYZE)
    assert any(s.startswith("strong_job_seeking:uk:") for s in result.signals)


# --- 3. Короткий неоднозначный профиль проходит (первое лицо + слабые сигналы) --


def test_short_ambiguous_profile_with_first_person_and_context_passes() -> None:
    # Нет фразы из strong_job_seeking, но есть первое лицо + 2 доп. сигнала
    # (роль + технология) — должно уйти в analyze, а не reject.
    text = "Я Python-разработчик, работал с Django и SQL."
    assert _decision(text) == PrefilterDecision.ANALYZE


def test_brevity_alone_does_not_cause_rejection() -> None:
    # Один и тот же сильный сигнал — короткое и длинное сообщение решаются одинаково:
    # длина сама по себе не должна быть причиной reject (requirement 3).
    short_text = "Open to work."
    padded_text = "Open to work. " + ("Just finishing up some other things. " * 20)
    assert _decision(short_text) != PrefilterDecision.REJECT
    assert _decision(padded_text) != PrefilterDecision.REJECT


# --- 4. Обычное обсуждение отклонено --------------------------------------------


def test_ordinary_discussion_is_rejected() -> None:
    assert _decision("Кто-нибудь знает хорошего стоматолога в Лиссабоне?") == (
        PrefilterDecision.REJECT
    )


def test_past_tense_story_without_job_search_intent_is_rejected() -> None:
    # Первое лицо есть ("I worked"), но контекста меньше порога — это рассказ
    # о прошлом проекте, а не активный поиск работы.
    text = "I worked with sales teams while building a CRM. It was an interesting project."
    assert _decision(text) == PrefilterDecision.REJECT


# --- 5. Контрпримеры ADR-0009: негатив — не veto --------------------------------


@pytest.mark.regression
@pytest.mark.parametrize(
    "text",
    [
        "Ищу работу junior QA. Недавно закончил обучение, готов к тестовым заданиям.",
        "Прошёл курсы по аналитике данных, ищу первую работу. SQL, Python, Tableau.",
        "Open to work — looking for a vacancy as Sales Manager in Lisbon, 4 years B2B.",
        "Ищу новую позицию. Раньше работала в рекрутинговом агентстве, теперь хочу в "
        "продуктовую компанию. HR generalist, 6 лет.",
        "Я преподаю английский и ищу работу тьютором. Обучение взрослых, 5 лет опыта, Лиссабон.",
    ],
)
def test_adr_0009_counterexamples_are_not_rejected(text: str) -> None:
    """`vacancy`/`обучение`/`курсы`/`агентство` не отклоняют настоящего кандидата.

    Слово-триггер убивал 24% кандидатов (ADR-0009) — вето по слову запрещено:
    негативный сигнал определяется субъектом действия, а не присутствием слова.
    """
    assert _decision(text) != PrefilterDecision.REJECT


# --- 6. Агентства и реклама ------------------------------------------------------


def test_agency_en_is_rejected() -> None:
    text = "We have several developers available for outsourcing. Python, Java, React."
    assert _decision(text) == PrefilterDecision.REJECT


def test_agency_ru_is_rejected() -> None:
    text = "Наше агентство предлагает услуги по подбору персонала в Португалии. Работаем с EdTech."
    assert _decision(text) == PrefilterDecision.REJECT


def test_advertising_ru_is_rejected() -> None:
    text = "Курсы по Python с нуля до Middle за 6 месяцев! Помощь с трудоустройством. Скидка 30%."
    assert _decision(text) == PrefilterDecision.REJECT


def test_advertising_en_is_rejected() -> None:
    text = "Paid promotion: boost your Telegram channel. 10k subscribers guaranteed."
    assert _decision(text) == PrefilterDecision.REJECT


# --- 7. Смешанный (mixed) язык ---------------------------------------------------


def test_mixed_ru_en_candidate_passes() -> None:
    text = "Ищу работу. Senior Java разработчик, 8 лет, Spring, Kafka, готов к релокации."
    result = evaluate_prefilter(text, CONFIG)
    assert result.decision == PrefilterDecision.STRONG_ANALYZE
    signal_langs = {s.split(":")[1] for s in result.signals if s.count(":") >= 2}
    assert "ru" in signal_langs


def test_mixed_uk_en_candidate_passes() -> None:
    text = "Відкритий до пропозицій. Senior QA Automation, Playwright, TypeScript, remote only."
    assert _decision(text) != PrefilterDecision.REJECT


# --- 8. Явный сигнал + субъект найма → analyze (решает модель) ------------------


def test_strong_signal_with_hiring_subject_goes_to_analyze_not_reject() -> None:
    # Искусственный случай ветки 4 порядка решения: оба сигнала присутствуют —
    # фильтр не решает сам, отдаёт модели.
    text = "Open to work, but also we are hiring a QA engineer for our team."
    assert _decision(text) == PrefilterDecision.ANALYZE


# --- 9. Короткие/нестандартные/attachment-only сообщения ------------------------


def test_empty_text_is_rejected_without_inventing_signals() -> None:
    # Сообщение из одного вложения: has_attachment в чистую функцию не передаётся
    # (`filtering/prefilter.py` — у неё нет оснований додумывать содержимое
    # вложения), ноль сигналов по тексту → reject, никаких выдуманных фактов.
    result = evaluate_prefilter("", CONFIG)
    assert result.decision == PrefilterDecision.REJECT
    assert result.signals == []


def test_whitespace_only_text_is_rejected() -> None:
    assert _decision("   \n\t  ") == PrefilterDecision.REJECT


def test_attachment_caption_with_strong_signal_passes_despite_brevity() -> None:
    assert _decision("CV attached.") == PrefilterDecision.STRONG_ANALYZE


def test_single_greeting_word_is_rejected() -> None:
    assert _decision("Привет всем!") == PrefilterDecision.REJECT
