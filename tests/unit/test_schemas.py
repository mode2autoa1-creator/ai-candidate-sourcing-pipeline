"""Тесты JSON Schema (Phase 1, завершение).

Проверяем:
- отсутствие drift: перегенерация не меняет закоммиченные файлы (требование 5);
- детерминизм генератора и корректный формат (sort_keys + завершающий перевод строки);
- примеры конфигов валидны против своих Pydantic-моделей (требование 6);
- схемы не содержат секретов, реальных chat_id и персональных данных (требование 7).
"""

import json

import pytest
import yaml
from pydantic import ValidationError

from candidate_parser.config import load_sources
from candidate_parser.domain.models import VacancyConfig
from candidate_parser.schemas import SCHEMA_MODELS, SCHEMAS_DIR, build_schemas, find_drift

REPO_ROOT = SCHEMAS_DIR.parent
CONFIG_DIR = REPO_ROOT / "config"

_SCHEMA_NAMES = [name for name, _ in SCHEMA_MODELS]


# --- Drift: перегенерация не меняет закоммиченные файлы (требование 5) -------


@pytest.mark.parametrize("filename", _SCHEMA_NAMES)
def test_committed_schema_matches_model(filename: str) -> None:
    path = SCHEMAS_DIR / filename
    assert path.exists(), f"{filename} отсутствует — запусти scripts/generate_schemas.py"
    assert path.read_text(encoding="utf-8") == build_schemas()[filename], (
        f"{filename} расходится с моделью — перегенерируй, руками не правь"
    )


def test_find_drift_reports_clean() -> None:
    assert find_drift() == []


def test_no_orphan_schema_files() -> None:
    on_disk = {p.name for p in SCHEMAS_DIR.glob("*.schema.json")}
    assert on_disk == set(_SCHEMA_NAMES)


# --- Детерминизм и формат ----------------------------------------------------


def test_generation_is_deterministic() -> None:
    assert build_schemas() == build_schemas()


def test_each_schema_is_valid_json_with_trailing_newline() -> None:
    for content in build_schemas().values():
        assert content.endswith("\n")
        parsed = json.loads(content)
        assert parsed["$schema"] == "https://json-schema.org/draft/2020-12/schema"
        assert parsed["additionalProperties"] is False  # extra="forbid" отражён


# --- Примеры конфигов валидны против моделей (требование 6) ------------------


def test_vacancy_example_validates_against_model() -> None:
    raw = (CONFIG_DIR / "examples/vacancy.example.yaml").read_text(encoding="utf-8")
    VacancyConfig.model_validate(yaml.safe_load(raw))


def test_sources_example_validates_against_model() -> None:
    sources = load_sources(CONFIG_DIR / "sources.example.yaml")
    assert [s.id for s in sources] == [
        "example_general_jobs",
        "example_it_community",
        "example_disabled",
    ]


def test_broken_example_would_fail() -> None:
    # Страж: пустой обязательный title отвергается — валидация примеров реально работает.
    with pytest.raises(ValidationError):
        VacancyConfig.model_validate({"id": "x", "title": ""})


# --- Схемы не содержат чувствительного (требование 7) -----------------------


def test_schemas_contain_no_sensitive_values() -> None:
    # Токены реальной утечки: заглушки chat_id из примеров, секреты, PEM-ключи.
    forbidden = ("-1000000000", "api_key", "secret", "password", "session", "-----begin")
    for filename, content in build_schemas().items():
        low = content.lower()
        for token in forbidden:
            assert token not in low, f"{token!r} просочился в {filename}"
