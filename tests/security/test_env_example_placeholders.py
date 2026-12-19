"""Guard: `.env.example` обязан содержать только утверждённые placeholders для
Telegram-credentials, никогда реальные значения.

Мотивация — реальный инцидент: `TELEGRAM_API_ID`/`TELEGRAM_API_HASH` были
случайно вписаны в `.env.example` (tracked-файл, в отличие от `.env`) вместо
placeholder'ов, обнаружено до коммита. Этот тест — CI-барьер против повтора:
если оба поля когда-нибудь снова перестанут совпадать с утверждённым шаблоном
(`.gitignore`/`SECURITY.md §1`: "только placeholders, настоящие значения сюда
не вписывать никогда"), прогон падает раньше, чем это попадёт в коммит.

Намеренно НЕ читает и не открывает реальный `.env` (его не должно быть в
репозитории вообще, `.gitignore`) — сверяется только со статичным списком
утверждённых значений. Сообщение об ошибке называет только ИМЕНА
переменных с расхождением, никогда не найденное значение — иначе сам прогон
теста в CI-логе стал бы новым каналом утечки того же секрета, который тест
должен ловить.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
ENV_EXAMPLE_PATH = REPO_ROOT / ".env.example"

# Единственный утверждённый шаблон. Меняется только вместе с осознанной правкой
# `.env.example` самим человеком, не кодом/линтером.
APPROVED_TELEGRAM_PLACEHOLDERS: dict[str, str] = {
    "TELEGRAM_API_ID": "0000000",
    "TELEGRAM_API_HASH": "replace_me_with_api_hash",
}


def _parse_env_file(text: str) -> dict[str, str]:
    """Минимальный `KEY=value`-парсер — этого достаточно для `.env.example`,
    полноценный `.env`-парсер (кавычки, экранирование) здесь не нужен."""
    values: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        values[key.strip()] = value.strip()
    return values


def test_env_example_telegram_credentials_are_the_approved_placeholders() -> None:
    values = _parse_env_file(ENV_EXAMPLE_PATH.read_text(encoding="utf-8"))

    mismatched_keys = sorted(
        key
        for key, approved in APPROVED_TELEGRAM_PLACEHOLDERS.items()
        if values.get(key) != approved
    )

    # Только имена переменных — НИКОГДА `values[key]` (requirement: не выводить
    # найденные значения, даже в сообщении об упавшем тесте).
    assert not mismatched_keys, (
        ".env.example: значение не совпадает с утверждённым placeholder'ом для "
        f"{', '.join(mismatched_keys)}. Если это реальный секрет — не коммить: "
        "`git restore --source=HEAD -- .env.example`, затем положи реальное "
        "значение только в gitignored `.env`."
    )


def test_env_example_telegram_placeholders_are_present() -> None:
    """Отдельно от сверки значений: сами ключи не должны исчезнуть из файла —
    иначе проверка выше молча перестала бы что-либо проверять (`values.get`
    вернул бы `None` для отсутствующего ключа и тоже считался бы "расхождением",
    но эта проверка называет ровно этот случай явно, не полагаясь на побочный
    эффект первой)."""
    values = _parse_env_file(ENV_EXAMPLE_PATH.read_text(encoding="utf-8"))
    missing_keys = sorted(key for key in APPROVED_TELEGRAM_PLACEHOLDERS if key not in values)
    assert not missing_keys, f".env.example: отсутствуют переменные {', '.join(missing_keys)}"
