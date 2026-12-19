"""Безопасный Telegram HTML renderer отчёта (Phase 7.1, `PROJECT_LOGIC §12`).

Чистая функция `render_report(CandidateReport) -> str` (`PROJECT_RULES §3`):
не знает про сеть, Bot API, SQLite. Единственная ответственность — превратить
уже собранные данные (`matching/report.py::build_candidate_report`) в
короткий, безопасный текст с `parse_mode=HTML`.

Три инварианта, за которые отвечает этот модуль:

1. **Экранирование.** Единственная точка — `_esc` (`html.escape`, requirement
   3): весь кандидатский и конфигурационный текст обязан пройти через неё
   ДО попадания в шаблон. Нет ни одного места, где строка вставляется в
   f-string без `_esc`, кроме уже сконструированных тегов и фиксированных
   русских подписей (не из входных данных).
2. **`href` только для валидированной Telegram-ссылки** (requirement 4):
   `_validate_source_href` разбирает URL через `urlsplit` и сверяет
   `scheme`/`netloc` — не доверяет одному префиксу строки. Невалидный URL
   показывается как обычный текст, не как ссылка.
3. **Лимит 4096 без повреждения тегов/Unicode/entities** (requirement 5):
   секции — атомарные, уже полностью отрендеренные и экранированные строки;
   бюджет проверяется ЦЕЛИКОМ по секциям (`_select_within_budget`), никогда
   через срез внутри строки. Длина считается в UTF-16 code units
   (`_utf16_len`) — то, чем Telegram реально мерит лимит (не Unicode code
   points: символы вне BMP считаются за 2). Обязательные секции (шапка с
   вакансией и relevance, кандидат с контактом, чек-лист лучшего совпадения
   — «ключевая причина решения», ссылка на источник) никогда не
   отбрасываются; отдельные текстовые поля дополнительно ограничены по длине
   (`_cap_text`) на случай аномально длинного значения — иначе сам факт
   «эта секция обязательна» не защищал бы от превышения лимита одним полем.

**Внутренние пороги, секреты и служебные ошибки сюда не попадают**
(requirement 6): Talent Pool, coverage и свободный текст `matched`/
`unknown` в отчёт не выводятся вовсе — рекрутёру показаны только relevance и
состояния осей.
"""

import html
from urllib.parse import urlsplit

from candidate_parser.domain.analysis import VacancyAxes
from candidate_parser.domain.enums import AxisState, MessageLanguage
from candidate_parser.domain.report import CandidateReport, VacancyMatchView

# Официальный лимит Telegram на текст сообщения (`sendMessage`, requirement 5).
TELEGRAM_MESSAGE_LIMIT = 4096

# Сколько значений одного списка (роли/навыки/языки/индустрии/исключающие
# условия) показывать до «…и ещё N» — краткость отчёта, не бизнес-порог.
MAX_INLINE_ITEMS = 5

# Максимальная длина одного свободного текстового поля — страхует
# обязательные секции от одного аномально длинного значения.
MAX_FIELD_LENGTH = 300

_LANGUAGE_LABELS: dict[MessageLanguage, str] = {
    MessageLanguage.EN: "английский",
    MessageLanguage.RU: "русский",
    MessageLanguage.UK: "украинский",
    MessageLanguage.MIXED: "смешанный",
    MessageLanguage.OTHER: "другой",
}

# Порядок и подписи осей в чек-листе (`PROJECT_LOGIC §11.2`).
_AXIS_LABELS: tuple[tuple[str, str], ...] = (
    ("role", "Роль"),
    ("experience", "Опыт"),
    ("industry", "Индустрия"),
    ("must_have", "Ключевые требования"),
    ("location", "Локация"),
    ("language", "Язык"),
)

_AXIS_MARKS: tuple[tuple[AxisState, str], ...] = (
    (AxisState.MATCH, "✅"),
    (AxisState.CONFLICT, "❌"),
    (AxisState.UNKNOWN, "❔"),
)


def _esc(text: str) -> str:
    """Единственная точка экранирования HTML (requirement 3)."""
    return html.escape(text, quote=True)


def _utf16_len(text: str) -> int:
    """UTF-16 code units — то, чем Telegram реально мерит лимит 4096, а не
    Unicode code points (символы вне BMP кодируются как суррогатная пара)."""
    return len(text.encode("utf-16-le")) // 2


def _cap_text(value: str, max_chars: int = MAX_FIELD_LENGTH) -> str:
    """Обрезает СЫРОЙ текст по количеству code points (безопасно для
    Unicode — Python индексирует `str` по code point, не по code unit/байту,
    surrogate pair разбить нельзя) ДО экранирования: экранирование добавляет
    символы (`&` → `&amp;`), обрезка ПОСЛЕ него рисковала бы разрезать
    entity пополам (requirement 5)."""
    if len(value) <= max_chars:
        return value
    return value[: max_chars - 1].rstrip() + "…"


def _inline_list(items: list[str]) -> str:
    """Не более `MAX_INLINE_ITEMS` значений через запятую, уже экранированных,
    с индикатором скрытого остатка."""
    shown = [_esc(_cap_text(item)) for item in items[:MAX_INLINE_ITEMS]]
    hidden = len(items) - len(shown)
    if hidden > 0:
        shown.append(f"…и ещё {hidden}")
    return ", ".join(shown)


def _years(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} год"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} года"
    return f"{n} лет"


def _validate_source_href(url: str | None) -> str | None:
    """`href` разрешён только для `https://t.me/...` (requirement 4).

    Не полагается на префикс строки — `urlsplit` + явная сверка `scheme`/
    `netloc`: `SourceMessage.url` сегодня строится доверенным кодом
    (`telethon_client.py::_build_url`), но поле в контракте не несёт паттерна,
    и рендерер как граница не обязан доверять входу вслепую.
    """
    if url is None:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme != "https" or parts.netloc.lower() != "t.me":
        return None
    return url


def _render_header(match: VacancyMatchView) -> str:
    return (
        f"🟢 Возможное совпадение: {_esc(_cap_text(match.vacancy_title))} — "
        f"{round(match.scoring.relevance)}%"
    )


def _render_contact_line(report: CandidateReport) -> str:
    if report.telegram_username is not None:
        return f"Telegram: @{_esc(_cap_text(report.telegram_username, 64))}"
    if report.telegram_user_id is not None:
        return f"Telegram ID: {report.telegram_user_id}"
    return "Контакт: не указан"


def _render_candidate_block(report: CandidateReport) -> str:
    name = report.candidate_name
    location = report.location
    return "\n".join(
        [
            "Кандидат:",
            _esc(_cap_text(name)) if name is not None else "Имя не указано",
            _render_contact_line(report),
            f"Источник: {_esc(_cap_text(report.source_name))}",
            f"Локация: {_esc(_cap_text(location))}"
            if location is not None
            else "Локация: не указана",
            f"Язык публикации: {_LANGUAGE_LABELS[report.language]}",
        ]
    )


def _render_profile_block(report: CandidateReport) -> str:
    """Пустая строка, если показать нечего — секция целиком опускается."""
    lines: list[str] = []
    if report.roles:
        lines.append(f"Роль: {_inline_list(report.roles)}")
    if report.experience_years is not None:
        lines.append(f"Опыт: {_years(report.experience_years)}")
    if report.industries:
        lines.append(f"Индустрия: {_inline_list(report.industries)}")
    if report.languages:
        lines.append(f"Языки: {_inline_list(report.languages)}")
    if report.skills:
        lines.append(f"Навыки: {_inline_list(report.skills)}")
    if not lines:
        return ""
    return "Профиль:\n" + "\n".join(lines)


def _render_checklist(axes: VacancyAxes) -> str:
    """Оси, сгруппированные по состоянию: подтверждено → противоречит → не указано."""
    lines: list[str] = []
    for state, mark in _AXIS_MARKS:
        items = [
            f"{mark} {label}" for field, label in _AXIS_LABELS if getattr(axes, field) == state
        ]
        if items:
            lines.append(" · ".join(items))
    return "Лучшее совпадение:\n" + "\n".join(lines)


def _render_disqualifiers(match: VacancyMatchView) -> str:
    return "\n".join(
        f"🚫 {_esc(_cap_text(dq.text))}: «{_esc(_cap_text(dq.evidence))}»"
        for dq in match.triggered_disqualifiers[:MAX_INLINE_ITEMS]
    )


def _render_additional_line(report: CandidateReport) -> str:
    match = report.additional_match
    if match is None:
        return ""
    return (
        f"Также подходит: {_esc(_cap_text(match.vacancy_title))} — "
        f"{round(match.scoring.relevance)}%"
    )


def _render_source_link(report: CandidateReport) -> str:
    href = _validate_source_href(report.source_url)
    if href is not None:
        escaped = _esc(href)
        return f'Оригинал: <a href="{escaped}">{escaped}</a>'
    if report.source_url is not None:
        return f"Оригинал: {_esc(_cap_text(report.source_url))}"
    return "Оригинал: недоступен"


def _select_within_budget(mandatory_text: str, optional: list[tuple[str, str]]) -> set[str]:
    """Жадно добавляет опциональные секции в порядке приоритета, пока влезают.

    Как только очередная секция не влезла — она и все последующие (более
    низкий приоритет) отбрасываются целиком (requirement 5: детерминированное
    сокращение ВТОРОСТЕПЕННЫХ СЕКЦИЙ, не срез внутри одной строки).
    """
    included: set[str] = set()
    running = mandatory_text
    for key, text in optional:
        candidate = f"{running}\n\n{text}"
        if _utf16_len(candidate) <= TELEGRAM_MESSAGE_LIMIT:
            included.add(key)
            running = candidate
        else:
            break
    return included


def render_report(report: CandidateReport) -> str:
    """Рендерит `CandidateReport` в готовый к отправке Telegram HTML-текст.

    Порядок ПОКАЗА фиксирован (шапка → кандидат → профиль → чек-лист лучшего
    совпадения → исключающие условия → «также подходит» → ссылка) и отделён
    от приоритета ВКЛЮЧЕНИЯ при нехватке места (исключающие условия →
    профиль → «также подходит»).
    """
    best = report.best_match
    header = _render_header(best)
    candidate_block = _render_candidate_block(report)
    checklist = _render_checklist(best.axes)
    source_link = _render_source_link(report)

    optional = [
        (key, text)
        for key, text in (
            ("disqualifiers", _render_disqualifiers(best)),
            ("profile", _render_profile_block(report)),
            ("additional", _render_additional_line(report)),
        )
        if text
    ]
    # Бюджет считается с разделителем "\n\n" для каждой секции, а в тексте
    # часть из них присоединяется через "\n" — итог никогда не длиннее оценки.
    mandatory_text = "\n\n".join([header, candidate_block, checklist, source_link])
    included = _select_within_budget(mandatory_text, optional)
    sections = dict(optional)

    match_block = [checklist]
    match_block.extend(sections[key] for key in ("disqualifiers", "additional") if key in included)

    parts = [header, candidate_block]
    if "profile" in included:
        parts.append(sections["profile"])
    parts.append("\n".join(match_block))
    parts.append(source_link)
    return "\n\n".join(parts)
