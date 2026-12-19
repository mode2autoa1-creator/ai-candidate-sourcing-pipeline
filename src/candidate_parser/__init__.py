"""Telegram candidate parser.

Находит в разрешённых Telegram-чатах людей, которые ищут работу, сопоставляет их
с активными вакансиями и отправляет рекрутеру только вероятно полезные совпадения.

Архитектура и бизнес-правила: ARCHITECTURE.md и PROJECT_LOGIC.md в корне репозитория.
"""

__version__ = "0.1.0"

# Версии контрактов. Меняются вместе с regression-тестами и CHANGELOG (AGENTS.md §8).
SCORING_VERSION = "scoring-v1"
# gate-v1: TalentPoolDecision.gate_version — аудит будущих изменений политики
# Talent Pool (пороги/обязательные условия ADR-0007) независимо от scoring_version,
# который версионирует только формулу relevance/coverage (Phase 6.1).
GATE_VERSION = "gate-v1"
# v2 (Phase 6.1): модель обязана возвращать `triggered_disqualifiers` для каждой
# вакансии (ID + evidence вместо неявного вывода из conflict-осей).
PROMPT_VERSION = "candidate-analysis-v2"
# 1.1: AnalysisRequest.vacancies — VacancyPromptView вместо VacancyConfig
# (Phase 5, requirement 2): пороги/cooldown вакансии больше не попадают в
# запрос к модели.
# 1.2 (Phase 6.1): VacancyPromptView.disqualifiers — теперь список
# `{id, text}` (детерминированные `dq_1`/`dq_2`/…) вместо голых строк;
# VacancyAssessment получил обязательное поле `triggered_disqualifiers`
# (список `{disqualifier_id, evidence}`, пустой список при отсутствии
# срабатываний — не опускается). PROJECT_RULES §4: изменение контракта =
# новая версия.
SCHEMA_VERSION = "1.2"
