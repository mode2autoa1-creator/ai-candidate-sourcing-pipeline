"""Локальный префильтр сообщений (Phase 4). Чистые функции, без AI и сети.

`signals.py` — нормализация текста и регулярки (опыт, контакты).
`prefilter.py` — `evaluate_prefilter`: порядок решения ADR-0009.
"""

from candidate_parser.filtering.prefilter import evaluate_prefilter

__all__ = ["evaluate_prefilter"]
