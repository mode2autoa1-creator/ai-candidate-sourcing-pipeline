"""Phase 0 smoke: репозиторий собирается и фикстуры целы, без реальных credentials.

Реализации ещё нет. Эти тесты проверяют подготовку, а не поведение.
"""

import json
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
FIXTURES = REPO / "tests" / "fixtures"


def test_package_imports() -> None:
    import candidate_parser

    assert candidate_parser.__version__
    assert candidate_parser.SCORING_VERSION == "scoring-v1"


def _env_example_assignments() -> dict[str, str]:
    """Только реальные присваивания. Комментарии игнорируем: там секреты
    упоминаются намеренно, в блоке «чего здесь быть не должно»."""
    result: dict[str, str] = {}
    for line in (REPO / ".env.example").read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        result[key.strip()] = value.strip()
    return result


def test_parser_never_holds_model_or_bot_secrets() -> None:
    """Parser не знает ни ключа DeepSeek, ни токена бота (SECURITY.md §1).

    Они живут в n8n credentials. Компрометация parser не даёт ни бюджета
    модели, ни контроля над ботом.
    """
    env = _env_example_assignments()

    assert "DEEPSEEK_API_KEY" not in env, "ключ модели должен жить только в n8n"
    assert "TELEGRAM_BOT_TOKEN" not in env, "токен бота должен жить только в n8n"
    assert "REPORT_CHAT_ID" not in env, "адресат отчётов — забота n8n"


def test_no_real_credentials_in_env_example() -> None:
    """.env.example содержит только placeholders (SECURITY.md §11)."""
    safe_literals = {"true", "false", "INFO", "200", "60", "180", "20"}

    for key, value in _env_example_assignments().items():
        if key.endswith(("_PATH", "_URL", "_NETWORK_NAME")):
            continue  # пути, адреса и имена Docker-сетей — не секреты
        placeholder = (
            "replace_me" in value.lower()
            or value.strip("+0") == ""  # 0000000 / +00000000000
            or value in safe_literals
        )
        assert placeholder, f"{key} похоже содержит реальное значение"


@pytest.mark.regression
def test_scoring_fixture_matches_spec() -> None:
    """Шесть профилей из PROJECT_LOGIC §8.1 на месте и внутренне согласованы.

    Это не тест формулы (её ещё нет) — это защита самой фикстуры от порчи.
    Формулу против неё проверит Phase 6.
    """
    data = json.loads((FIXTURES / "scoring_profiles.json").read_text())
    weights = data["_weights"]
    profiles = data["profiles"]

    assert len(profiles) == 6
    assert sum(weights.values()) == 100

    for p in profiles:
        axes = p["axes"]
        assert set(axes) == set(weights), f"{p['id']}: набор осей не совпадает с весами"

        available = sum(w for k, w in weights.items() if axes[k] != "unknown")
        earned = sum(w for k, w in weights.items() if axes[k] == "match")
        relevance = round(100 * earned / available) if available else 0

        assert relevance == p["expect"]["relevance"], f"{p['id']}: relevance"
        assert available == p["expect"]["coverage"], f"{p['id']}: coverage"


@pytest.mark.regression
def test_naive_sum_would_break_spec() -> None:
    """Защита от регресса к наивной сумме (дефект G-01).

    Фиксирует ПРИЧИНУ, по которой формула такая. Если кто-то решит «упростить»
    скоринг обратно до суммы баллов, этот тест объяснит, почему нельзя.
    """
    data = json.loads((FIXTURES / "scoring_profiles.json").read_text())
    weights = data["_weights"]
    threshold = data["_vacancy"]["notification_threshold"]

    broken = []
    for p in data["profiles"]:
        axes = p["axes"]
        # Честное сравнение: conflict как hard gate применяется к обоим вариантам.
        # Разница между наивной суммой и relevance/coverage — только в трактовке unknown.
        has_conflict = any(state == "conflict" for state in axes.values())
        naive = sum(w for k, w in weights.items() if axes[k] == "match")
        naive_reports = not has_conflict and naive >= threshold

        should_report = p["expect"]["decision"] == "report"
        if naive_reports != should_report:
            broken.append(p["id"])

    assert broken == ["short_strong", "indirect", "relocation"], (
        "Наивная сумма обязана проваливать ровно эти три профиля — "
        "именно поэтому используется relevance/coverage (ADR-0005)"
    )


def test_message_corpus_has_prefilter_traps() -> None:
    """Контрпримеры ADR-0009 на месте: негативное слово внутри реального кандидата."""
    data = json.loads((FIXTURES / "messages_corpus.json").read_text())
    messages = data["messages"]

    assert len(messages) >= 35
    traps = [m for m in messages if m["trap"]]
    assert len(traps) >= 5

    for t in traps:
        assert t["label"] == "candidate"
        assert t["expect_analyze"] is True, f"{t['id']}: контрпример обязан проходить фильтр"

    joined = " ".join(t["text"].lower() for t in traps)
    assert "обучение" in joined
    assert "vacancy" in joined
