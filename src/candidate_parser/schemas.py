"""Генерация JSON Schema из канонических Pydantic-моделей.

Источник истины — модели в `domain/`. Файлы в `schemas/` порождаются отсюда и
редактироваться вручную НЕ должны: drift-тест (`tests/unit/test_schemas.py`) следит,
что повторная генерация не меняет закоммиченные файлы.

Генерация детерминирована: фиксированный реестр `SCHEMA_MODELS` → стабильные имена
файлов; `sort_keys=True` → стабильный порядок ключей; единый отступ и завершающий
перевод строки. Один и тот же код на одних и тех же моделях даёт байт-в-байт
одинаковый вывод — независимо от порядка полей на диске или в памяти.

Схемы структурны: только имена полей, типы, ограничения и значения по умолчанию из
моделей. Секретов, реальных chat_id и персональных данных в них нет — модели их не
содержат (значения chat_id required и без default; PII не хранится, см. `domain/`).
"""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel

from candidate_parser.domain.analysis import AnalysisRequest, AnalysisResponse
from candidate_parser.domain.delivery import SendReportRequest, SendReportResponse
from candidate_parser.domain.models import (
    AuthorMetadata,
    SourceConfig,
    SourceMessage,
    VacancyConfig,
)
from candidate_parser.domain.report import CandidateReport
from candidate_parser.domain.results import ScoringResult, TalentPoolDecision

# Диалект, который порождает Pydantic v2. Фиксируем явно, чтобы вывод не зависел от
# того, проставляет ли `$schema` конкретная версия Pydantic.
JSON_SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"

# Явный реестр «имя файла → модель». Явное лучше магии: фиксируем ровно тот набор
# контрактов, который считаем публичным, а порядок остаётся стабильным.
SCHEMA_MODELS: tuple[tuple[str, type[BaseModel]], ...] = (
    ("source_config.schema.json", SourceConfig),
    ("vacancy_config.schema.json", VacancyConfig),
    ("source_message.schema.json", SourceMessage),
    ("author_metadata.schema.json", AuthorMetadata),
    ("analysis_request.schema.json", AnalysisRequest),
    ("analysis_response.schema.json", AnalysisResponse),
    ("send_report_request.schema.json", SendReportRequest),
    ("send_report_response.schema.json", SendReportResponse),
    ("scoring_result.schema.json", ScoringResult),
    ("talent_pool_decision.schema.json", TalentPoolDecision),
    ("candidate_report.schema.json", CandidateReport),
)

# `schemas/` в корне репозитория (src/candidate_parser/schemas.py → parents[2]).
SCHEMAS_DIR = Path(__file__).resolve().parents[2] / "schemas"


def _render(model: type[BaseModel]) -> str:
    """Детерминированный JSON одной модели: отсортированные ключи + перевод строки."""
    schema = model.model_json_schema()
    schema["$schema"] = JSON_SCHEMA_DIALECT
    return json.dumps(schema, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def build_schemas() -> dict[str, str]:
    """Возвращает `{имя файла: содержимое}` для всех контрактных схем.

    Чистая функция без I/O: её результат используют и запись на диск, и drift-тест.
    """
    return {filename: _render(model) for filename, model in SCHEMA_MODELS}


def write_schemas(target: Path = SCHEMAS_DIR) -> list[Path]:
    """Пишет схемы в `target` (каталог создаётся при необходимости). Возвращает пути."""
    target.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for filename, content in build_schemas().items():
        path = target / filename
        path.write_text(content, encoding="utf-8")
        written.append(path)
    return written


def find_drift(target: Path = SCHEMAS_DIR) -> list[str]:
    """Возвращает имена файлов, которые отсутствуют или расходятся с генерацией."""
    drifted: list[str] = []
    for filename, content in build_schemas().items():
        path = target / filename
        if not path.exists() or path.read_text(encoding="utf-8") != content:
            drifted.append(filename)
    return drifted
