"""Скоринг, quality score, Talent Pool gate и отчёт (Phase 6-7.2). Чистые
функции, без I/O.

`scoring.py` — `relevance`/`coverage` по вакансии, hard conflict/disqualifier,
порог уведомления без cooldown (ADR-0005/0006, Phase 6.1).
`quality.py` — Profile Quality Score по таблице `PROJECT_LOGIC §9.4`
(ADR-0006/0007).
`gate.py` — решение Talent Pool (ADR-0007).
`report.py` — `CandidateReport` из уже посчитанных результатов (Phase 7.1).
`report_decision.py` — гейт `candidate_confidence`/eligibility ПЕРЕД
`build_candidate_report` (Phase 7.2, `§8 шаг 11` без cooldown).
`formatter.py` — безопасный Telegram HTML рендерер отчёта (Phase 7.1).
"""

from candidate_parser.matching.formatter import (
    MAX_INLINE_ITEMS,
    TELEGRAM_MESSAGE_LIMIT,
    render_report,
)
from candidate_parser.matching.gate import (
    MIN_CANDIDATE_CONFIDENCE,
    MIN_PROFILE_QUALITY_SCORE,
    evaluate_talent_pool,
)
from candidate_parser.matching.quality import compute_profile_quality_score, has_confirmed_field
from candidate_parser.matching.report import build_candidate_report
from candidate_parser.matching.report_decision import (
    LOW_CANDIDATE_CONFIDENCE,
    MIN_CANDIDATE_CONFIDENCE_FOR_REPORT,
    NO_ELIGIBLE_VACANCY,
    NOT_A_CANDIDATE,
    SendDecision,
    build_eligible_candidate_report,
)
from candidate_parser.matching.scoring import (
    AXIS_WEIGHTS,
    NotificationEligibility,
    evaluate_notification_eligibility,
    has_hard_conflict,
    has_triggered_disqualifier,
    score_assessment,
    score_response,
)

__all__ = [
    "AXIS_WEIGHTS",
    "LOW_CANDIDATE_CONFIDENCE",
    "MAX_INLINE_ITEMS",
    "MIN_CANDIDATE_CONFIDENCE",
    "MIN_CANDIDATE_CONFIDENCE_FOR_REPORT",
    "MIN_PROFILE_QUALITY_SCORE",
    "NOT_A_CANDIDATE",
    "NO_ELIGIBLE_VACANCY",
    "TELEGRAM_MESSAGE_LIMIT",
    "NotificationEligibility",
    "SendDecision",
    "build_candidate_report",
    "build_eligible_candidate_report",
    "compute_profile_quality_score",
    "evaluate_notification_eligibility",
    "evaluate_talent_pool",
    "has_confirmed_field",
    "has_hard_conflict",
    "has_triggered_disqualifier",
    "render_report",
    "score_assessment",
    "score_response",
]
