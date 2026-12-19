-- 013_analysis_rate_limits.sql
-- Append-only: 001-012 не редактируются.
--
-- Закрывает Rate-limit-гэп (`.env.example`/`docs/COST_MODEL.md §6`/
-- `build spec §12.1.1`, аудит перед Phase 10, 2026-07-22):
-- `MAX_ANALYSES_PER_DAY`/`MAX_ANALYSES_PER_SOURCE_PER_HOUR` были
-- задокументированы как «защита бюджета», но ни один код их не читал —
-- ожившй чат/сломанный фильтр/раскрытый webhook мог привести к
-- неограниченному счёту DeepSeek. Закрыто `services/analysis_worker.py::
-- AnalysisPipeline` (проверка ПЕРЕД вызовом `handler`, т.е. до HMAC-подписанного
-- POST в n8n workflow 1 — `ARCHITECTURE.md`, диаграмма §5.1: «rate limit
-- check» между `pending_analysis` и вызовом n8n).
--
-- ## Модель окон — фиксированные календарные (UTC), не скользящие
--
-- `window_date`  — `YYYY-MM-DD` (UTC calendar date), глобально, одна строка/день;
-- `window_hour`  — `YYYY-MM-DDTHH` (UTC calendar hour), на пару (source_id, час).
--
-- Осознанный выбор ПРОСТОГО фиксированного окна, не скользящего: задача —
-- «защита от сценария чат ожил / фильтр сломался / кто-то нашёл webhook»
-- (`docs/COST_MODEL.md §6`), не точное сглаживание нагрузки — фиксированное
-- окно допускает всплеск до ~2x лимита ровно на границе (напр. 60 в 13:59 +
-- 60 в 14:00), это принятая, документированная характеристика простого
-- решения, не дефект (`build spec §12.1.1`: «это ~20
-- строк кода» — скользящее окно эту простоту не сохранило бы). `window_date`/
-- `window_hour` вычисляются в Python из инжектируемого `now` (тот же приём,
-- что `SentReportRepository.claim(..., now: datetime)`, `migrations/009_...`),
-- не `datetime('now')` внутри SQL — нужна детерминированная проверка ГРАНИЧНЫХ
-- значений окна в тестах (требование задачи).
--
-- ## Устойчивость к рестарту и конкурентным обработчикам
--
-- Счётчики — обычные SQLite-строки: переживают рестарт процесса естественно,
-- без отдельного recovery-механизма (тот же аргумент, что и для всех
-- остальных состояний `processed_messages` — single writer, ADR-0004).
-- Конкурентность защищена НЕ отдельным `UNIQUE`+`ON CONFLICT` на каждый
-- инкремент (как `SentReportRepository.claim`), а тем, что весь цикл
-- «прочитать оба счётчика → решить → инкрementировать оба» выполняется
-- внутри ОДНОГО `UnitOfWork`/`WriteCoordinator.transaction()` (тот же
-- приём, что `UnitOfWork.add_candidate_with_identifiers` — атомарность через
-- границу транзакции, а не через единственный SQL-оператор): единственный
-- писатель на соединение (ADR-0004) гарантирует отсутствие интерливинга
-- между чтением и записью для ДВУХ независимых счётчиков за один вызов —
-- то, что не выразить одним UPDATE, раз решение зависит от ДВУХ таблиц
-- одновременно (дневной лимит не должен расходоваться, если заблокировал
-- часовой лимит источника, и наоборот).
--
-- ## Не теряет сообщения (requirement, `docs/COST_MODEL.md §6` дословно)
--
-- Заблокированное лимитом сообщение НЕ получает новый статус и НЕ теряет
-- `pending_analysis` — `AnalysisPipeline.attempt_analysis` откатывает
-- claim (`analyzing` → `pending_analysis`, без инкремента `analysis_attempts`,
-- без `analysis_error_code`: это не ошибка анализа, а сознательная отсрочка)
-- и строка снова подбирается следующим проходом `run_pending_analysis_once`,
-- когда окно сбросится. `handler` (а значит, `N8nAnalysisClient.analyze` и
-- вызов DeepSeek через n8n) не вызывается вообще — счётчик инкрементируется
-- ДО решения о вызове, не после.
--
-- ## Рост таблиц счётчиков — ограничен, без отдельной очистки
--
-- `analysis_rate_daily_counter`: одна строка в день (~365/год),
-- НЕЗАВИСИМО от того, сколько раз в течение дня лимит проверялся —
-- `get_daily_count`/`get_source_hourly_count` заводят строку ОДИН раз
-- (`INSERT ... ON CONFLICT DO NOTHING`), дальше только читают/инкрементируют
-- существующую. `analysis_rate_source_hourly_counter`: source_count × 24
-- строки/день (при 3-5 источниках — 72-120/день, ~26k-44k/год). Тривиально
-- для SQLite, retention/очистка не заведена этой миграцией — не запрошено,
-- не активный риск (тот же принцип, что `MessageRetentionRepository.
-- purge_content`, не активированная нигде, `docs/phases/phase-8.md`).
--
-- ## `event_logged` — дедуп записи в `system_events` (исправлено 2026-07-22,
-- ревью перед коммитом: «≤44k/год» относилось ТОЛЬКО к строкам счётчиков
-- выше — это НЕ распространялось на `system_events`, куда изначальная
-- реализация писала строку на КАЖДУЮ заблокированную попытку, а не один раз
-- на окно. Заблокированное сообщение остаётся `pending_analysis` и
-- рассматривается заново каждым проходом `run_pending_analysis_once`
-- (`ANALYSIS_INTERVAL_SECONDS`, дефолт 180с) — после исчерпания лимита это
-- давало бы одно и то же событие раз в 180с на каждое зависшее сообщение,
-- НЕ ограниченный рост.
--
-- Флаг `event_logged` (0/1) на той же строке счётчика, что и `count` —
-- НЕ отдельная таблица/эвент-стор: `AnalysisRateLimitRepository.
-- try_mark_daily_event_logged`/`try_mark_source_hourly_event_logged`
-- (`storage/repositories.py`) — атомарный guarded `UPDATE ... SET
-- event_logged = 1 WHERE window = ? AND event_logged = 0`, `rowcount == 1`
-- означает «этот вызов первым установил флаг — именно ему писать событие»,
-- `rowcount == 0` — «уже записано кем-то другим в этом окне, пропустить».
-- Тот же идиом, что `claim_for_analysis`/`claim_for_reporting`/
-- `requeue_dry_run` (guarded UPDATE + rowcount, НЕ read-then-write:
-- `SELECT event_logged` перед `UPDATE` создавал бы TOCTOU-окно между
-- конкурентными вызовами даже под `WriteCoordinator` — единственный
-- SQL-оператор снимает эту гонку структурно, не полагаясь только на лок).
-- Устойчиво к рестарту: `event_logged` — обычная колонка той же
-- персистентной SQLite-строки, что `count`, восстанавливается вместе с ней
-- автоматически, без отдельного recovery.
--
-- Результат: ровно ОДНО `system_events`-событие на (день) для дневного
-- лимита и ровно ОДНО на (source_id, час) для часового — сколько бы раз ни
-- была рассмотрена заблокированная строка в течение этого окна.
--
-- ## Оставшийся claim→rollback churn — принятый компромисс, не исправлен
--
-- Каждое зависшее `pending_analysis`-сообщение всё ещё проходит полный
-- цикл `claim_for_analysis` → `_consume_rate_limit` (заблокирован) →
-- `mark_analysis_rate_limited` каждый проход воркера, пока лимит не
-- сброшен — `event_logged` убирает повторную ЗАПИСЬ СОБЫТИЯ, но не сам
-- цикл проверки. Для целевого масштаба (3-5 источников, сотни сообщений/день,
-- `docs/COST_MODEL.md §3`) это несколько локальных SQLite-операций раз в
-- `ANALYSIS_INTERVAL_SECONDS` (дефолт 180с) на зависшее сообщение — не
-- HTTP-вызов, не ошибка, не tight loop (интервал задаёт периодика воркера,
-- не busy-wait). Осознанно принято как есть: устранение потребовало бы
-- нового «отложено до window X» состояния/индекса ради экономии на
-- операции, которая уже дешева на этом масштабе — не запрошено, не через
-- эту миграцию.

CREATE TABLE IF NOT EXISTS analysis_rate_daily_counter (
    window_date  TEXT PRIMARY KEY,
    count        INTEGER NOT NULL DEFAULT 0,
    event_logged INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS analysis_rate_source_hourly_counter (
    source_id    TEXT NOT NULL,
    window_hour  TEXT NOT NULL,
    count        INTEGER NOT NULL DEFAULT 0,
    event_logged INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (source_id, window_hour)
);
