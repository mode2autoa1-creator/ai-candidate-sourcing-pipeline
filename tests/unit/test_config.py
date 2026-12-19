"""Тесты загрузки и валидации конфигурации (Phase 1, первый шаг).

Порядок как в задаче: сначала «битый конфиг падает сразу», затем позитивные и
негативные случаи. Тесты работают на временных файлах, реальный конфиг не трогают.
"""

from pathlib import Path

import pytest

from candidate_parser.config import (
    load_sources,
    load_vacancies,
    serialize_vacancies_for_prompt,
)
from candidate_parser.domain.errors import ConfigError

REPO = Path(__file__).resolve().parents[2]

VALID_VACANCY = """
id: bdm_portugal
title: Business Development Manager
must_have: [B2B sales, English]
minimum_experience_years: 3
accepted_work_modes: [remote, hybrid]
notification_threshold: 70
min_coverage: 40
"""

VALID_SOURCES = """
sources:
  - id: general_jobs
    name: Jobs Chat
    telegram_chat_id: -1000000000001
    enabled: true
    languages: [en, ru]
    category: general_jobs
"""


def _write(directory: Path, name: str, text: str) -> Path:
    path = directory / name
    path.write_text(text, encoding="utf-8")
    return path


# --- 1. Битый конфиг падает сразу -------------------------------------------


def test_broken_yaml_fails_fast(tmp_path: Path) -> None:
    _write(tmp_path, "broken.yaml", "id: [unclosed\ntitle: x")
    with pytest.raises(ConfigError) as exc:
        load_vacancies(tmp_path)
    assert "YAML" in str(exc.value)


def test_broken_yaml_error_hides_file_content(tmp_path: Path) -> None:
    # Секретоподобное значение на валидной строке + синтаксическая ошибка ниже.
    _write(tmp_path, "leak.yaml", "title: SUPER_SECRET_VALUE\nid: [unclosed")
    with pytest.raises(ConfigError) as exc:
        load_vacancies(tmp_path)
    assert "SUPER_SECRET_VALUE" not in str(exc.value)


def test_validation_error_hides_field_values(tmp_path: Path) -> None:
    # Лишнее поле с чувствительным значением — в тексте ошибки значения быть не должно.
    _write(tmp_path, "v.yaml", "id: ok\ntitle: Role\nsecret_note: LEAKED_TOKEN_123")
    with pytest.raises(ConfigError) as exc:
        load_vacancies(tmp_path)
    message = str(exc.value)
    assert "LEAKED_TOKEN_123" not in message
    assert "secret_note" in message  # путь до поля называть можно


# --- 2. Позитивные случаи ----------------------------------------------------


def test_valid_vacancy_loads(tmp_path: Path) -> None:
    _write(tmp_path, "bdm_portugal.yaml", VALID_VACANCY)
    vacancies = load_vacancies(tmp_path)
    assert len(vacancies) == 1
    vac = vacancies[0]
    assert vac.id == "bdm_portugal"
    assert vac.active is True  # значение по умолчанию
    assert vac.report_cooldown_days == 30  # значение по умолчанию


def test_repo_example_vacancy_is_valid(tmp_path: Path) -> None:
    example = (REPO / "config/examples/vacancy.example.yaml").read_text(encoding="utf-8")
    _write(tmp_path, "example.yaml", example)
    vacancies = load_vacancies(tmp_path)
    assert len(vacancies) == 1
    assert vacancies[0].id == "bdm_edtech_portugal"


def test_valid_sources_load(tmp_path: Path) -> None:
    path = _write(tmp_path, "sources.yaml", VALID_SOURCES)
    sources = load_sources(path)
    assert len(sources) == 1
    assert sources[0].languages[0].value == "en"


def test_loader_reads_only_yaml_and_sorts(tmp_path: Path) -> None:
    # Разные имена файлов, порядок id обратный алфавиту имён — результат по id.
    _write(tmp_path, "z_first.yaml", VALID_VACANCY.replace("bdm_portugal", "aaa_role"))
    _write(tmp_path, "a_second.yaml", VALID_VACANCY.replace("bdm_portugal", "zzz_role"))
    _write(tmp_path, "README.md", "# not a vacancy")
    _write(tmp_path, "notes.txt", "id: ignored")
    (tmp_path / ".hidden.yaml").write_text(VALID_VACANCY, encoding="utf-8")

    vacancies = load_vacancies(tmp_path)
    ids = [v.id for v in vacancies]
    assert ids == ["aaa_role", "zzz_role"]  # только 2 yaml, отсортированы по id


# --- 3. Негативные случаи ----------------------------------------------------


def test_unknown_field_rejected(tmp_path: Path) -> None:
    _write(tmp_path, "v.yaml", "id: ok\ntitle: Role\nsalary: 5000")
    with pytest.raises(ConfigError) as exc:
        load_vacancies(tmp_path)
    assert "salary" in str(exc.value)


def test_empty_required_value_rejected(tmp_path: Path) -> None:
    _write(tmp_path, "v.yaml", "id: ok\ntitle: '   '")  # пробелы → пусто после strip
    with pytest.raises(ConfigError):
        load_vacancies(tmp_path)


def test_wrong_type_rejected(tmp_path: Path) -> None:
    _write(tmp_path, "v.yaml", "id: ok\ntitle: Role\nnotification_threshold: high")
    with pytest.raises(ConfigError) as exc:
        load_vacancies(tmp_path)
    assert "notification_threshold" in str(exc.value)


def test_out_of_range_percent_rejected(tmp_path: Path) -> None:
    _write(tmp_path, "v.yaml", "id: ok\ntitle: Role\nmin_coverage: 150")
    with pytest.raises(ConfigError):
        load_vacancies(tmp_path)


def test_bad_id_pattern_rejected(tmp_path: Path) -> None:
    _write(tmp_path, "v.yaml", "id: 'Bad Id!'\ntitle: Role")
    with pytest.raises(ConfigError):
        load_vacancies(tmp_path)


def test_duplicate_vacancy_id_rejected(tmp_path: Path) -> None:
    _write(tmp_path, "one.yaml", VALID_VACANCY)
    _write(tmp_path, "two.yaml", VALID_VACANCY)  # тот же id в другом файле
    with pytest.raises(ConfigError) as exc:
        load_vacancies(tmp_path)
    message = str(exc.value)
    assert "bdm_portugal" in message
    assert "one.yaml" in message and "two.yaml" in message


def test_old_list_format_rejected(tmp_path: Path) -> None:
    _write(tmp_path, "v.yaml", "vacancies:\n  - id: a\n    title: Role")
    with pytest.raises(ConfigError) as exc:
        load_vacancies(tmp_path)
    assert "один файл" in str(exc.value)


def test_invalid_work_mode_rejected(tmp_path: Path) -> None:
    _write(tmp_path, "v.yaml", "id: ok\ntitle: Role\naccepted_work_modes: [freelance]")
    with pytest.raises(ConfigError):
        load_vacancies(tmp_path)


# --- 4. Языковые коды: uk/ru/en, но не UK ------------------------------------


def test_lowercase_uk_accepted(tmp_path: Path) -> None:
    text = VALID_SOURCES.replace("languages: [en, ru]", "languages: [uk, ru, en]")
    path = _write(tmp_path, "sources.yaml", text)
    sources = load_sources(path)
    assert sources[0].languages[0].value == "uk"


def test_uppercase_UK_language_rejected(tmp_path: Path) -> None:
    text = VALID_SOURCES.replace("languages: [en, ru]", "languages: [UK]")
    path = _write(tmp_path, "sources.yaml", text)
    with pytest.raises(ConfigError) as exc:
        load_sources(path)
    assert "languages" in str(exc.value)


def test_empty_languages_rejected(tmp_path: Path) -> None:
    text = VALID_SOURCES.replace("languages: [en, ru]", "languages: []")
    path = _write(tmp_path, "sources.yaml", text)
    with pytest.raises(ConfigError):
        load_sources(path)


# --- 5. Дубли источников -----------------------------------------------------


def test_duplicate_source_id_rejected(tmp_path: Path) -> None:
    text = VALID_SOURCES + """
  - id: general_jobs
    name: Another
    telegram_chat_id: -1000000000002
    languages: [en]
"""
    path = _write(tmp_path, "sources.yaml", text)
    with pytest.raises(ConfigError) as exc:
        load_sources(path)
    assert "general_jobs" in str(exc.value)


def test_duplicate_chat_id_rejected(tmp_path: Path) -> None:
    text = VALID_SOURCES + """
  - id: other_chat
    name: Another
    telegram_chat_id: -1000000000001
    languages: [en]
"""
    path = _write(tmp_path, "sources.yaml", text)
    with pytest.raises(ConfigError) as exc:
        load_sources(path)
    assert "telegram_chat_id" in str(exc.value)


# --- 6. Детерминированная сериализация ----------------------------------------


def test_serialization_is_deterministic(tmp_path: Path) -> None:
    # Один и тот же набор, но созданный в разном порядке имён файлов.
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    va = VALID_VACANCY.replace("bdm_portugal", "alpha")
    vb = VALID_VACANCY.replace("bdm_portugal", "beta")

    _write(dir_a, "1.yaml", va)
    _write(dir_a, "2.yaml", vb)
    # обратный порядок имён + обратный порядок записи
    _write(dir_b, "9.yaml", vb)
    _write(dir_b, "8.yaml", va)

    payload_a = serialize_vacancies_for_prompt(load_vacancies(dir_a))
    payload_b = serialize_vacancies_for_prompt(load_vacancies(dir_b))
    assert payload_a == payload_b
    assert payload_a.index("alpha") < payload_a.index("beta")  # порядок по id


def test_serialization_maps_enums_to_codes(tmp_path: Path) -> None:
    _write(tmp_path, "v.yaml", VALID_VACANCY)
    payload = serialize_vacancies_for_prompt(load_vacancies(tmp_path))
    assert '"remote"' in payload  # enum сериализован как код, не как WorkMode.REMOTE


# --- 7. Каталог отсутствует --------------------------------------------------


def test_missing_directory_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_vacancies(tmp_path / "does_not_exist")
