"""Composition root: собирает уже существующие, независимо протестированные
слои в один работающий процесс (`Dockerfile: ENTRYPOINT candidate_parser.main`,
который тонко оборачивает эту функцию).

Ничего здесь не решает бизнес-логику заново — только конструирует объекты и
задаёт порядок запуска/остановки. Все компоненты, которые здесь связываются,
уже реализованы и покрыты тестами отдельно (Phase 1–7): `config.py`
(fail-fast YAML), `storage.migrations`/`storage.repositories` (SQLite +
`WriteCoordinator`, ADR-0004), `telegram.telethon_client` (Phase 3),
`services.prefilter_downstream`/`services.ingestion` (Phase 3/4),
`integrations.n8n_client`/`services.analysis_downstream`/
`services.analysis_worker` (Phase 5).

## Candidate Index и Report Worker — подключены (третий проход интеграции)

`services/candidate_index_worker.py::run_candidate_index_worker` заводится
здесь третьим независимым конвейером на том же `aiosqlite.Connection`/
`WriteCoordinator`, что `IngestionPipeline`/`AnalysisPipeline`: подбирает
`analysis_completed`-строки с `candidate_confidence >= 0.60` и `message_class
== "candidate"` (`PROJECT_LOGIC §9.3`), вызывает `CandidateIndexService.upsert`
и записывает `candidate_id` обратно в ту же строку, уводя её на новый успех-
статус `candidate_indexed` (`migrations/011_...` — до него успех оставался на
`analysis_completed`, владелец пересмотрел это архитектурное решение для
разведения конвейеров). `CandidateIdentityConflictError` переводит строку в
терминальный `identity_conflict` — ручной разбор, не автоматическое разрешение.

`services/report_worker.py::run_report_worker` заводится ЧЕТВЁРТЫМ, отдельным
конвейером: читает ТОЛЬКО `candidate_indexed`, восстанавливает `AnalysisResponse`,
вызывает `ReportDeliveryService(coordinator, report_sender).deliver(...,
candidate_id=stored.candidate_id)` (Phase 7.2-7.4, ничего не реализовано
заново) и переводит строку в один из четырёх терминальных исходов
(`report_not_eligible`/`report_suppressed`/`report_pending`/`report_sent`).
`identity_conflict`-строки сюда никогда не попадают (у них нет `candidate_id`,
не `candidate_indexed`) — вопрос, открытый предыдущим проходом («что делать со
строкой identity_conflict со стороны отчётов»), закрылся сам по себе тем, что
Report Worker их структурно не видит.

## Что подменяется фейками в тестах (requirement 6)

`bootstrap()` принимает `telegram_client`/`n8n_transport` как необязательные
параметры внедрения зависимостей: без них строятся реальные
`TelethonSourceClient`/`HttpxN8nTransport`. Ни один тест этого модуля не
оставляет их пустыми — интеграционные тесты (`tests/integration/
test_bootstrap.py`) подставляют фейки, реальный Telegram-логин, реальный n8n
и реальный DeepSeek здесь никогда не вызываются.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import aiosqlite

from candidate_parser.config import load_filters, load_sources, load_vacancies
from candidate_parser.domain.errors import ConfigError
from candidate_parser.health import DEFAULT_HEARTBEAT_INTERVAL_SECONDS, DEFAULT_HEARTBEAT_PATH
from candidate_parser.integrations.n8n_client import N8nAnalysisClient
from candidate_parser.integrations.n8n_report_client import N8nReportSender
from candidate_parser.integrations.transport import HttpxN8nTransport, N8nTransport
from candidate_parser.logging_config import configure_logging
from candidate_parser.services.analysis_downstream import make_analysis_downstream
from candidate_parser.services.analysis_worker import AnalysisWorkerHandle, run_analysis_worker
from candidate_parser.services.candidate_index import CandidateIndexService
from candidate_parser.services.candidate_index_worker import (
    CandidateIndexWorkerHandle,
    run_candidate_index_worker,
)
from candidate_parser.services.heartbeat import HeartbeatWorkerHandle, run_heartbeat_worker
from candidate_parser.services.ingestion import (
    DEFAULT_LISTENER_READY_TIMEOUT_SECONDS,
    IngestionHandle,
    run_ingestion,
)
from candidate_parser.services.prefilter_downstream import make_prefilter_downstream
from candidate_parser.services.report_delivery import ReportDeliveryService, TelegramReportSender
from candidate_parser.services.report_worker import ReportWorkerHandle, run_report_worker
from candidate_parser.storage import migrations
from candidate_parser.storage.repositories import WriteCoordinator
from candidate_parser.storage.repositories import connect as connect_async
from candidate_parser.telegram.allowlist import SourceAllowlist
from candidate_parser.telegram.client import TelegramSourceClient
from candidate_parser.telegram.telethon_client import create_telethon_client

_LOGGER = logging.getLogger(__name__)

# Секреты, которых в окружении parser'а быть не должно НИКОГДА (requirement 5,
# project invariants инвариант 7, `.env.example`: «здесь нет и не должно быть»). Их
# присутствие — ошибка конфигурации сама по себе, а не то, что можно тихо
# проигнорировать: значение не читается и не логируется, проверяется только
# сам факт, что переменная задана и непуста.
_FORBIDDEN_ENV_VARS: tuple[str, ...] = (
    "TELEGRAM_BOT_TOKEN",
    "DEEPSEEK_API_KEY",
    "REPORT_CHAT_ID",
)

_LOG_LEVELS: dict[str, int] = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}


@dataclass(frozen=True, slots=True)
class AppConfig:
    """Разобранная и провалидированная конфигурация процесса (fail-fast, requirement 2).

    `__repr__` намеренно редактирует все чувствительные поля — `AppConfig` не
    должен появляться в логах целиком (requirement 5), но если это когда-нибудь
    случится (например, необработанное исключение с `repr()` контекста), секреты
    и учётные идентификаторы всё равно не попадут в вывод.
    """

    telegram_api_id: int
    telegram_api_hash: str
    telethon_session_path: str
    n8n_analysis_url: str
    n8n_report_url: str
    n8n_hmac_secret: bytes
    n8n_timeout_seconds: float
    database_path: str
    config_dir: Path
    catchup_interval_seconds: float
    analysis_interval_seconds: float
    candidate_index_interval_seconds: float
    report_interval_seconds: float
    heartbeat_path: str
    heartbeat_interval_seconds: float
    log_level: int
    dry_run: bool
    max_analyses_per_day: int
    max_analyses_per_source_per_hour: int

    def __repr__(self) -> str:
        return (
            "AppConfig(telegram_api_id=***, telegram_api_hash=***, "
            "telethon_session_path=***, "
            f"n8n_analysis_url={self.n8n_analysis_url!r}, "
            f"n8n_report_url={self.n8n_report_url!r}, "
            "n8n_hmac_secret=***, "
            f"n8n_timeout_seconds={self.n8n_timeout_seconds!r}, "
            "database_path=***, "
            f"config_dir={str(self.config_dir)!r}, "
            f"catchup_interval_seconds={self.catchup_interval_seconds!r}, "
            f"analysis_interval_seconds={self.analysis_interval_seconds!r}, "
            f"candidate_index_interval_seconds={self.candidate_index_interval_seconds!r}, "
            f"report_interval_seconds={self.report_interval_seconds!r}, "
            # heartbeat_path — путь, не секрет (тот же уровень чувствительности,
            # что config_dir/n8n_*_url), остаётся читаемым для диагностики.
            f"heartbeat_path={self.heartbeat_path!r}, "
            f"heartbeat_interval_seconds={self.heartbeat_interval_seconds!r}, "
            f"log_level={self.log_level!r}, "
            # dry_run — не секрет, оператору важно видеть его в диагностике
            # (тот же уровень чувствительности, что log_level/heartbeat_path).
            f"dry_run={self.dry_run!r}, "
            f"max_analyses_per_day={self.max_analyses_per_day!r}, "
            f"max_analyses_per_source_per_hour={self.max_analyses_per_source_per_hour!r})"
        )


def _require(env: Mapping[str, str], key: str) -> str:
    value = env.get(key, "").strip()
    if not value:
        raise ConfigError(f"{key}: обязательная переменная окружения не задана")
    return value


def _optional_float(env: Mapping[str, str], key: str, default: float) -> float:
    raw = env.get(key)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        raise ConfigError(f"{key}: ожидалось число") from None


_TRUE_VALUES = frozenset({"true", "1", "yes"})
_FALSE_VALUES = frozenset({"false", "0", "no"})


def _optional_bool(env: Mapping[str, str], key: str, default: bool) -> bool:
    """Fail-fast разбор булевого флага (Defect B fix, `DRY_RUN`).

    Отсутствие переменной → `default` (для `DRY_RUN` это `True`, requirement
    задачи «fail-safe»: неопределённость трактуется как «не отправлять», не
    как «отправлять» — обратный дефолт тихо превратил бы забытую переменную
    окружения в реальную отправку). Присутствие с нераспознанным значением —
    `ConfigError`, не тихое приведение к `bool(str)` (у которого `"false"` тоже
    truthy — классическая ловушка, которую этот парсер специально избегает).
    """
    raw = env.get(key)
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    raise ConfigError(f"{key}: ожидалось true/false (или 1/0, yes/no)")


def _require_positive(key: str, value: float) -> float:
    if value <= 0:
        raise ConfigError(f"{key}: должно быть положительным числом")
    return value


def _optional_int(env: Mapping[str, str], key: str, default: int) -> int:
    raw = env.get(key)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        raise ConfigError(f"{key}: ожидалось целое число") from None


def _require_positive_int(key: str, value: int) -> int:
    """Тот же дух, что `_require_positive`, но для целых лимитов
    (`MAX_ANALYSES_*`, requirement задачи «конфигурационная валидация»):
    ноль/отрицательное значение — ошибка конфигурации, не «лимит отключён».
    Единственный способ отключить rate-limit — явный `None` в коде
    (`AnalysisPipeline`/`run_analysis_worker`), не переменная окружения —
    опечатка в `.env` (`0`, пустая строка после `_optional_int`-дефолта не
    даёт 0) не должна тихо снимать защиту бюджета.
    """
    if value <= 0:
        raise ConfigError(f"{key}: должно быть положительным целым числом")
    return value


def load_app_config(env: Mapping[str, str], *, config_dir: Path | None = None) -> AppConfig:
    """Fail-fast разбор окружения (requirement 2). Ни одно значение не логируется.

    Останавливает запуск ДО любого I/O (миграций, сети, файлов сессии), если:
    обязательная переменная отсутствует/пустая; числовое поле не парсится или
    не положительно; `LOG_LEVEL` — не одно из стандартных имён; либо в
    окружении обнаружена одна из `_FORBIDDEN_ENV_VARS` (requirement 5) —
    бот-токен и ключ DeepSeek не должны появляться в конфигурации parser'а
    вообще, их присутствие означает ошибку эксплуатации (перепутанный .env),
    которую нельзя тихо проигнорировать.
    """
    present_forbidden = sorted(key for key in _FORBIDDEN_ENV_VARS if env.get(key, "").strip())
    if present_forbidden:
        raise ConfigError(
            "в окружении parser'а обнаружены переменные, которых там быть не "
            f"должно ({', '.join(present_forbidden)}): эти секреты живут "
            "только в n8n credentials (project invariants, ADR-0003/ADR-0011)"
        )

    api_id_raw = _require(env, "TELEGRAM_API_ID")
    try:
        api_id = int(api_id_raw)
    except ValueError:
        raise ConfigError("TELEGRAM_API_ID: ожидалось целое число") from None

    n8n_base_url = _require(env, "N8N_BASE_URL").rstrip("/")
    analysis_path = _require(env, "N8N_ANALYSIS_WEBHOOK_PATH")
    report_path = _require(env, "N8N_REPORT_WEBHOOK_PATH")
    hmac_secret_str = _require(env, "PARSER_N8N_HMAC_SECRET")

    catchup_interval = _require_positive(
        "CATCHUP_INTERVAL_SECONDS", _optional_float(env, "CATCHUP_INTERVAL_SECONDS", 180.0)
    )
    # Нет отдельного значения по умолчанию, отличного от catchup-интервала, но
    # это явный, поименованный выбор (не магическая константа): отдельная
    # переменная (`.env.example`) позволяет развести кадансы позже, если
    # DeepSeek-задержка/лимиты потребуют другого темпа опроса, не трогая
    # ingestion.
    analysis_interval = _require_positive(
        "ANALYSIS_INTERVAL_SECONDS",
        _optional_float(env, "ANALYSIS_INTERVAL_SECONDS", catchup_interval),
    )
    # Тот же явный, поименованный выбор дефолта, что у analysis_interval выше
    # (не отдельная магическая константа): Candidate Index — чисто локальная
    # SQLite-операция без внешнего лимита/задержки, поэтому по умолчанию
    # разумно опрашивать с тем же кадансом, что и анализ, а не изобретать
    # третий профиль задержки без причины.
    candidate_index_interval = _require_positive(
        "CANDIDATE_INDEX_INTERVAL_SECONDS",
        _optional_float(env, "CANDIDATE_INDEX_INTERVAL_SECONDS", analysis_interval),
    )
    # Тот же явный, поименованный выбор дефолта, что у candidate_index_interval
    # выше: Report Worker тоже читает `processed_messages` (плюс один сетевой
    # вызов n8n на реально отправляемый отчёт, не на каждую просмотренную
    # строку) — разумно опрашивать с тем же кадансом, что и Candidate Index,
    # а не изобретать четвёртый профиль задержки без причины.
    report_interval = _require_positive(
        "REPORT_INTERVAL_SECONDS",
        _optional_float(env, "REPORT_INTERVAL_SECONDS", candidate_index_interval),
    )
    # Heartbeat — не секрет, дефолты живут в `health.py` (единственный
    # источник правды и для writer'а здесь, и для checker'а там): если
    # рассинхронизировать дефолты между двумя модулями, healthcheck молча
    # проверял бы не тот файл/интервал, что реально пишет воркер.
    heartbeat_path = (env.get("HEARTBEAT_PATH") or "").strip() or DEFAULT_HEARTBEAT_PATH
    heartbeat_interval = _require_positive(
        "HEARTBEAT_INTERVAL_SECONDS",
        _optional_float(env, "HEARTBEAT_INTERVAL_SECONDS", DEFAULT_HEARTBEAT_INTERVAL_SECONDS),
    )
    n8n_timeout = _require_positive(
        "N8N_TIMEOUT_SECONDS", _optional_float(env, "N8N_TIMEOUT_SECONDS", 60.0)
    )

    log_level_name = (env.get("LOG_LEVEL") or "INFO").strip().upper()
    if log_level_name not in _LOG_LEVELS:
        raise ConfigError(
            f"LOG_LEVEL: неизвестный уровень {log_level_name!r} "
            f"(допустимо: {', '.join(sorted(_LOG_LEVELS))})"
        )

    # Defect B fix (2026-07-21): дефолт True — отсутствие переменной трактуется
    # как «не отправлять», не наоборот (см. докстринг `_optional_bool`).
    dry_run = _optional_bool(env, "DRY_RUN", True)

    # Rate-limit fix (2026-07-22, аудит перед Phase 10, `migrations/013_...`,
    # `docs/COST_MODEL.md §6`): дефолт дневного лимита снижен 500 -> 200
    # (2026-08-13, осознанное решение владельца после инцидента с backlog —
    # `CHANGELOG.md`, «Новый источник больше не тянет всю историю чата»).
    # `_require_positive_int` — fail-fast, не тихий 0/отрицательное.
    max_analyses_per_day = _require_positive_int(
        "MAX_ANALYSES_PER_DAY", _optional_int(env, "MAX_ANALYSES_PER_DAY", 200)
    )
    max_analyses_per_source_per_hour = _require_positive_int(
        "MAX_ANALYSES_PER_SOURCE_PER_HOUR",
        _optional_int(env, "MAX_ANALYSES_PER_SOURCE_PER_HOUR", 60),
    )

    return AppConfig(
        telegram_api_id=api_id,
        telegram_api_hash=_require(env, "TELEGRAM_API_HASH"),
        telethon_session_path=_require(env, "TELETHON_SESSION_PATH"),
        n8n_analysis_url=f"{n8n_base_url}{analysis_path}",
        n8n_report_url=f"{n8n_base_url}{report_path}",
        n8n_hmac_secret=hmac_secret_str.encode("utf-8"),
        n8n_timeout_seconds=n8n_timeout,
        database_path=_require(env, "DATABASE_PATH"),
        config_dir=config_dir if config_dir is not None else Path("config"),
        catchup_interval_seconds=catchup_interval,
        analysis_interval_seconds=analysis_interval,
        candidate_index_interval_seconds=candidate_index_interval,
        report_interval_seconds=report_interval,
        heartbeat_path=heartbeat_path,
        heartbeat_interval_seconds=heartbeat_interval,
        log_level=_LOG_LEVELS[log_level_name],
        dry_run=dry_run,
        max_analyses_per_day=max_analyses_per_day,
        max_analyses_per_source_per_hour=max_analyses_per_source_per_hour,
    )


@dataclass(slots=True)
class Application:
    """Запущенное приложение: держит ресурсы, нужные для controlled shutdown (requirement 4)."""

    conn: aiosqlite.Connection
    coordinator: WriteCoordinator
    ingestion: IngestionHandle
    analysis: AnalysisWorkerHandle
    candidate_index: CandidateIndexWorkerHandle
    report: ReportWorkerHandle
    heartbeat: HeartbeatWorkerHandle
    report_sender: TelegramReportSender

    async def shutdown(self) -> None:
        """Отменяет периодические задачи, закрывает Telegram/SQLite.

        Порядок: report-воркер (самый "поздний" в цепочке зависимости
        данных — читает то, что произвёл candidate-index), затем
        candidate-index-воркер, затем analysis-воркер, затем ingestion, затем
        соединение — все периодические задачи должны полностью остановиться
        (их `shutdown()` дожидается завершения задачи) ДО закрытия `conn`,
        иначе отменённая, но ещё не завершившаяся задача могла бы обратиться
        к уже закрытому соединению. `httpx` закрывать не нужно:
        `HttpxN8nTransport` не держит долгоживущего клиента — по одному
        `httpx.AsyncClient` на вызов (`integrations/transport.py`,
        обоснование в докстринге класса). Telethon закрывается изнутри
        `self.ingestion.shutdown()` (`services.ingestion.consume_live`
        вызывает `client.stop()` в `finally` при отмене live-задачи) —
        отдельного вызова не требуется.

        `heartbeat` останавливается ПОСЛЕДНИМ, после всех остальных: он не
        зависит от `conn`/остальных воркеров (`services/heartbeat.py` — чистый
        файловый I/O), и пока процесс ещё жив и корректно завершает graceful
        shutdown, он и должен оставаться «здоровым» с точки зрения
        healthcheck — не имеет смысла сигналить «unhealthy» раньше времени
        только потому, что другие компоненты уже остановлены.
        """
        await self.report.shutdown()
        await self.candidate_index.shutdown()
        await self.analysis.shutdown()
        await self.ingestion.shutdown()
        await self.conn.close()
        await self.heartbeat.shutdown()


async def bootstrap(
    config: AppConfig,
    *,
    telegram_client: TelegramSourceClient | None = None,
    n8n_transport: N8nTransport | None = None,
    listener_ready_timeout_seconds: float = DEFAULT_LISTENER_READY_TIMEOUT_SECONDS,
) -> Application:
    """Собирает и запускает приложение (requirements 1–4).

    Порядок (requirement 4 — startup recovery → запуск задач):

    0. `configure_logging(level=config.log_level)` — ДО создания любого из
       Telethon/httpx/aiosqlite клиентов (`logging_config.py`, docstring
       `configure_logging`: третьи стороны на `DEBUG` утекают PII через СВОИ
       логгеры — `aiosqlite` логирует `repr()` вызова вместе со связанными
       параметрами, `httpcore` — сырые байты запроса/ответа целиком).
       Вызывается здесь, а не только в `main.py`, потому что это ЕДИНСТВЕННОЕ
       место, которое реально конструирует эти клиенты — откладывать клэмп до
       внешней обёртки означало бы, что любой другой вызывающий код
       (например, тест, вызывающий `bootstrap()` напрямую) тихо терял бы эту
       защиту (requirement 5).
    1. Конфигурация (`config` уже разобран `load_app_config`) и YAML
       (`sources`/`vacancies`/`filters`) — fail-fast, до открытия БД/сети.
    2. Миграции (`storage.migrations.migrate`, синхронно, свой connect/close) —
       до открытия постоянного async-соединения.
    3. Один `aiosqlite.Connection` + один `WriteCoordinator` вокруг него
       (requirement 2 — единственная точка сериализации записи для ОБОИХ
       конвейеров, ADR-0004).
    3.5. `run_heartbeat_worker(...)` (Phase 8) — пятый, полностью независимый
       от остальных таск: пишет heartbeat-файл для `candidate_parser.health`
       (Docker `HEALTHCHECK`, см. `services/heartbeat.py`). Запускается ДО
       ingestion/analysis/index/report намеренно — не зависит ни от одного из
       них, и чем раньше появляется первый heartbeat, тем раньше healthcheck
       способен отличить «ещё стартует» от «зависло».
    4. `run_ingestion(...)` — внутри уже делает `recover_interrupted()` до
       live-слушателя (Phase 3).
    5. `run_analysis_worker(...)` — внутри уже делает `recover_interrupted()`
       до первого периодического прохода (симметрично шагу 4).
       `max_analyses_per_day`/`max_analyses_per_source_per_hour` из
       `AppConfig` (rate-limit fix, 2026-07-22, `migrations/013_...`,
       `docs/COST_MODEL.md §6`) — защита бюджета DeepSeek, проверяется ПЕРЕД
       каждым вызовом `handler`, не здесь.
    6. `run_candidate_index_worker(...)` — третий независимый конвейер поверх
       `analysis_completed` (см. докстринг модуля), тот же
       `recover_interrupted()`-перед-периодикой приём.
    7. `run_report_worker(...)` — четвёртый независимый конвейер поверх
       `candidate_indexed` (см. докстринг модуля), тот же приём.
       `ReportDeliveryService(..., dry_run=config.dry_run)` (Defect B fix,
       2026-07-21) — `config.dry_run` по умолчанию `True`, если `DRY_RUN` не
       задан в окружении; реальная отправка требует явного `DRY_RUN=false`.

    Если шаг 3.5, 4, 5, 6 или 7 падает после успешных предыдущих шагов
    (частичный startup failure, requirement 7) — уже запущенные воркеры/
    ingestion корректно останавливаются и соединение закрывается, прежде чем
    исключение уйдёт вызывающему коду: неудачный старт не оставляет фоновых
    задач или открытого файла БД.

    `telegram_client`/`n8n_transport` — точки внедрения фейков для тестов
    (requirement 6); без них строятся реальные `TelethonSourceClient`
    (`create_telethon_client`, никакого интерактивного login) и
    `HttpxN8nTransport`.
    """
    configure_logging(level=config.log_level)

    sources = load_sources(config.config_dir / "sources.yaml")
    vacancies = load_vacancies(config.config_dir / "vacancies")
    filters_config = load_filters(config.config_dir / "filters.yaml")

    applied = migrations.migrate(config.database_path)
    if applied:
        _LOGGER.info("applied database migrations", extra={"count": len(applied)})

    conn = await connect_async(config.database_path)
    coordinator = WriteCoordinator(conn)

    try:
        heartbeat_handle = await run_heartbeat_worker(
            path=config.heartbeat_path,
            interval_seconds=config.heartbeat_interval_seconds,
        )
    except Exception:
        await conn.close()
        raise

    if telegram_client is None:
        allowlist = SourceAllowlist(sources)
        telegram_client = create_telethon_client(
            api_id=config.telegram_api_id,
            api_hash=config.telegram_api_hash,
            session_path=config.telethon_session_path,
            allowlist=allowlist,
        )

    transport: N8nTransport = n8n_transport if n8n_transport is not None else HttpxN8nTransport()

    analysis_client = N8nAnalysisClient(
        transport=transport,
        analysis_url=config.n8n_analysis_url,
        hmac_secret=config.n8n_hmac_secret,
        timeout_seconds=config.n8n_timeout_seconds,
    )
    report_sender = N8nReportSender(
        transport=transport,
        report_url=config.n8n_report_url,
        hmac_secret=config.n8n_hmac_secret,
        timeout_seconds=config.n8n_timeout_seconds,
    )

    prefilter_downstream = make_prefilter_downstream(filters_config)
    analysis_handler = make_analysis_downstream(
        analysis_client, sources=sources, vacancies=vacancies
    )

    try:
        ingestion_handle = await run_ingestion(
            client=telegram_client,
            conn=conn,
            sources=sources,
            downstream=prefilter_downstream,
            catchup_interval_seconds=config.catchup_interval_seconds,
            coordinator=coordinator,
            ready_timeout_seconds=listener_ready_timeout_seconds,
        )
    except Exception:
        await heartbeat_handle.shutdown()
        await conn.close()
        raise

    try:
        analysis_handle = await run_analysis_worker(
            coordinator=coordinator,
            handler=analysis_handler,
            conn=conn,
            interval_seconds=config.analysis_interval_seconds,
            max_analyses_per_day=config.max_analyses_per_day,
            max_analyses_per_source_per_hour=config.max_analyses_per_source_per_hour,
        )
    except Exception:
        await ingestion_handle.shutdown()
        await heartbeat_handle.shutdown()
        await conn.close()
        raise

    try:
        candidate_index_handle = await run_candidate_index_worker(
            coordinator=coordinator,
            candidate_index=CandidateIndexService(coordinator),
            conn=conn,
            interval_seconds=config.candidate_index_interval_seconds,
        )
    except Exception:
        await analysis_handle.shutdown()
        await ingestion_handle.shutdown()
        await heartbeat_handle.shutdown()
        await conn.close()
        raise

    try:
        report_handle = await run_report_worker(
            coordinator=coordinator,
            delivery=ReportDeliveryService(coordinator, report_sender, dry_run=config.dry_run),
            sources=sources,
            vacancies=vacancies,
            conn=conn,
            interval_seconds=config.report_interval_seconds,
        )
    except Exception:
        await candidate_index_handle.shutdown()
        await analysis_handle.shutdown()
        await ingestion_handle.shutdown()
        await heartbeat_handle.shutdown()
        await conn.close()
        raise

    return Application(
        conn=conn,
        coordinator=coordinator,
        ingestion=ingestion_handle,
        analysis=analysis_handle,
        candidate_index=candidate_index_handle,
        report=report_handle,
        heartbeat=heartbeat_handle,
        report_sender=report_sender,
    )
