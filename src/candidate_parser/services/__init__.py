"""Оркестрация: порядок шагов между слоями. Только здесь (`PROJECT_RULES §3`).

`ingestion.py` — единый ingestion-процесс: live listener и catch-up оба ведут к
одному и тому же коду хранения (`IngestionPipeline.ingest`), поэтому allowlist,
нормализация (уже сделаны `telegram/`, тут не дублируются) и правила storage
(запись + продвижение курсора через один `UnitOfWork`) для обоих путей одинаковы.

`prefilter_downstream.py` (Phase 4) — первый настоящий `DownstreamHandler`:
превращает решение чистой функции `filtering.evaluate_prefilter` в статус
`processed_messages` (`prefilter_rejected`/`pending_analysis`) и аудит
(`prefilter_decision`/`prefilter_signals`). Само решение остаётся в
`filtering/` (чистая функция), запись — в `ingestion.py::attempt_downstream`.

`analysis_downstream.py`/`analysis_worker.py` (Phase 5, второй шаг) — offline
analysis-воркер для строк `pending_analysis`: `analysis_downstream.py`
классифицирует исход `integrations.N8nAnalysisClient.analyze` в
`AnalysisOutcome`, `analysis_worker.py::AnalysisPipeline` —
claim/attempt/resolve над СВОИМ, независимым от ingestion конвейером
состояний (`pending_analysis -> analyzing -> analysis_completed/
analysis_failed/pending_analysis`, `migrations/008_analysis_claim_status.sql`).
Не путать с `ingestion.py::IngestionPipeline` — разные статусы, разные
колонки attempts/error_code, разные тесты.

`report_delivery.py` (Phase 7.2 + Phase 7.3, ADR-0008) — `ReportDeliveryService`:
решение → COMMIT дедупа/cooldown (`storage.repositories.SentReportRepository.
claim`) → отправка (`TelegramReportSender` Protocol, fake только) → запись
`telegram_message_id` (`mark_sent`). Гейтящая часть решения (`candidate_confidence`
+ eligibility) — чистая функция `matching.report_decision`, не этот файл.
Ручное восстановление зависших `pending`-строк (Phase 7.3, требование «только
после проверки оператором») — `scripts/report_recovery.py`, не сервисный слой:
это разовая административная операция, а не оркестрация конвейера.
"""
