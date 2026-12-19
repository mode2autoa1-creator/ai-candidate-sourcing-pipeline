"""Загрузка и валидация конфигурации (fail-fast).

Правила (Phase 1, требования 2–6):
- YAML читается только через `yaml.safe_load` — никаких произвольных объектов;
- ошибки понятные, но без секретов и без полного содержимого конфига
  (см. `ConfigError`);
- дублирующиеся id отвергаются;
- вакансии сериализуются детерминированно ради кэша DeepSeek (COST_MODEL §3).

Источники — один файл со списком (`config/sources.yaml`).
Вакансии — каталог, один файл на вакансию (`config/vacancies/*.yaml`).
"""

import json
from pathlib import Path

import yaml
from pydantic import ValidationError

from candidate_parser.domain.errors import ConfigError, sanitized_validation_message
from candidate_parser.domain.filters import FiltersConfig
from candidate_parser.domain.models import SourceConfig, VacancyConfig

_YAML_SUFFIXES = frozenset({".yaml", ".yml"})


def _yaml_error_message(path: Path, exc: yaml.YAMLError) -> str:
    """Короткое сообщение об ошибке YAML без выдачи содержимого файла."""
    mark = getattr(exc, "problem_mark", None)
    problem = getattr(exc, "problem", None)
    if mark is not None:
        detail = problem or "синтаксическая ошибка"
        return f"{path.name}: ошибка YAML в строке {mark.line + 1}: {detail}"
    return f"{path.name}: не удалось разобрать YAML"


def _validation_error_message(path: Path, exc: ValidationError) -> str:
    """Ошибка валидации конфига без входных значений (см. общий санитайзер)."""
    return sanitized_validation_message(exc, prefix=path.name)


def _load_yaml_mapping(path: Path) -> dict[str, object]:
    """Читает YAML-файл и гарантирует словарь на верхнем уровне."""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"{path.name}: не удалось прочитать файл") from exc

    try:
        parsed: object = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ConfigError(_yaml_error_message(path, exc)) from None

    if parsed is None:
        raise ConfigError(f"{path.name}: файл пустой")
    if not isinstance(parsed, dict):
        kind = type(parsed).__name__
        raise ConfigError(f"{path.name}: ожидался YAML-словарь, получен {kind}")
    return {str(key): value for key, value in parsed.items()}


def load_sources(path: Path) -> list[SourceConfig]:
    """Загружает белый список источников из одного файла."""
    data = _load_yaml_mapping(path)

    items = data.get("sources")
    if not isinstance(items, list) or not items:
        raise ConfigError(f"{path.name}: 'sources' должен быть непустым списком")

    sources: list[SourceConfig] = []
    seen_ids: set[str] = set()
    seen_chat_owner: dict[int, str] = {}

    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ConfigError(f"{path.name}: sources[{index}] должен быть словарём")
        try:
            source = SourceConfig.model_validate(item)
        except ValidationError as exc:
            raise ConfigError(_validation_error_message(path, exc)) from None

        if source.id in seen_ids:
            raise ConfigError(f"{path.name}: дублирующийся source id '{source.id}'")
        if source.telegram_chat_id in seen_chat_owner:
            other = seen_chat_owner[source.telegram_chat_id]
            raise ConfigError(
                f"{path.name}: один telegram_chat_id у источников "
                f"'{other}' и '{source.id}'"
            )
        seen_ids.add(source.id)
        seen_chat_owner[source.telegram_chat_id] = source.id
        sources.append(source)

    return sources


def load_vacancies(directory: Path) -> list[VacancyConfig]:
    """Загружает вакансии из каталога: один YAML-файл — одна вакансия.

    Читаются только `*.yaml`/`*.yml`; скрытые файлы, подкаталоги и любые не-YAML
    (README, документация) игнорируются — рабочие данные не смешиваются с
    документацией. Результат детерминирован: отсортирован по id.
    """
    if not directory.is_dir():
        raise ConfigError(f"{directory.name}: каталог вакансий не найден")

    files = sorted(
        entry
        for entry in directory.iterdir()
        if entry.is_file()
        and entry.suffix in _YAML_SUFFIXES
        and not entry.name.startswith(".")
    )

    vacancies: list[VacancyConfig] = []
    id_owner: dict[str, str] = {}

    for path in files:
        data = _load_yaml_mapping(path)
        if "vacancies" in data:
            raise ConfigError(
                f"{path.name}: похоже на старый формат списка. В новом формате "
                f"один файл = одна вакансия (поля вакансии на верхнем уровне)"
            )
        try:
            vacancy = VacancyConfig.model_validate(data)
        except ValidationError as exc:
            raise ConfigError(_validation_error_message(path, exc)) from None

        if vacancy.id in id_owner:
            raise ConfigError(
                f"дублирующийся vacancy id '{vacancy.id}' в файлах "
                f"'{id_owner[vacancy.id]}' и '{path.name}'"
            )
        id_owner[vacancy.id] = path.name
        vacancies.append(vacancy)

    vacancies.sort(key=lambda vacancy: vacancy.id)
    return vacancies


def load_filters(path: Path) -> FiltersConfig:
    """Загружает и валидирует конфигурацию префильтра (`config/filters.yaml`).

    Тот же приём fail-fast, что и `load_sources`/`load_vacancies`: битый YAML или
    несоответствие схеме — понятная ошибка без содержимого файла (Phase 1,
    требование 5), не частично загруженный объект.
    """
    data = _load_yaml_mapping(path)
    try:
        return FiltersConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(_validation_error_message(path, exc)) from None


def serialize_vacancies_for_prompt(vacancies: list[VacancyConfig]) -> str:
    """Детерминированная сериализация вакансий для статичного префикса промпта.

    Один и тот же набор вакансий обязан давать байт-в-байт одинаковую строку
    независимо от порядка файлов на диске — иначе рушится префикс кэша DeepSeek
    и cache hit (дешевле miss в 50×) превращается в miss. См. COST_MODEL §3.

    Детерминизм обеспечивается двумя уровнями сортировки: записи по `id`, ключи
    внутри записи — `sort_keys=True`.
    """
    payload = [
        vacancy.model_dump(mode="json")
        for vacancy in sorted(vacancies, key=lambda vacancy: vacancy.id)
    ]
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
