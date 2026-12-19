"""Тесты доменных моделей входящего сообщения (Phase 1, второй блок).

Позитивные и негативные случаи для `SourceMessage` и `AuthorMetadata`, плюс
сохранность Unicode/UK/RU/EN и отсутствие утечки текста в ошибках валидации.
"""

import pytest
from pydantic import ValidationError

from candidate_parser.domain.errors import sanitized_validation_message
from candidate_parser.domain.models import AuthorMetadata, SourceMessage

VALID_MESSAGE = {
    "source_id": "portugal_jobs",
    "chat_id": -1001234567890,
    "message_id": 4242,
    "text": "Open to work. Senior Python dev.",
    "published_at": "2026-07-17T10:30:00+00:00",
    "url": "https://t.me/example/4242",
    "has_attachment": False,
    "author": {
        "telegram_user_id": 555,
        "username": "john",
        "display_name": "John",
    },
}


def _message(**overrides: object) -> dict[str, object]:
    data = dict(VALID_MESSAGE)
    data.update(overrides)
    return data


# --- Позитивные --------------------------------------------------------------


def test_valid_message_parses() -> None:
    msg = SourceMessage.model_validate(VALID_MESSAGE)
    assert msg.message_id == 4242
    assert msg.author.username == "john"
    assert msg.published_at.tzinfo is not None


def test_author_all_fields_optional() -> None:
    author = AuthorMetadata.model_validate({})
    assert author.telegram_user_id is None
    assert author.username is None
    assert author.display_name is None


def test_defaults_applied() -> None:
    minimal = {
        "source_id": "src",
        "chat_id": -100,
        "message_id": 1,
        "text": "hi",
        "published_at": "2026-07-17T10:30:00+00:00",
        "author": {},
    }
    msg = SourceMessage.model_validate(minimal)
    assert msg.has_attachment is False
    assert msg.url is None


def test_empty_text_allowed_for_attachment_only() -> None:
    msg = SourceMessage.model_validate(_message(text="", has_attachment=True))
    assert msg.text == ""
    assert msg.has_attachment is True


# --- Сохранность текста (требование 6) ---------------------------------------


def test_text_preserved_verbatim_mixed_languages() -> None:
    # UK + RU + EN + эмодзи + значимые пробелы по краям — всё сохраняется как есть.
    raw = "  Шукаю роботу 🇺🇦 | Ищу работу | Open to work  \n#hr  "
    msg = SourceMessage.model_validate(_message(text=raw))
    assert msg.text == raw  # ни strip, ни нормализации


def test_text_not_stripped() -> None:
    msg = SourceMessage.model_validate(_message(text="   spaced   "))
    assert msg.text == "   spaced   "


def test_text_survives_json_roundtrip() -> None:
    raw = "Привіт! Ділюсь досвідом: Python, FastAPI. Ⓝⓞⓡⓜ"
    msg = SourceMessage.model_validate(_message(text=raw))
    assert msg.model_dump(mode="json")["text"] == raw


# --- Иммутабельность ---------------------------------------------------------


def test_message_is_frozen() -> None:
    msg = SourceMessage.model_validate(VALID_MESSAGE)
    with pytest.raises(ValidationError):
        msg.text = "changed"  # type: ignore[misc]


# --- Негативные: строгие типы и обязательные поля ----------------------------


def test_unknown_field_forbidden() -> None:
    with pytest.raises(ValidationError):
        SourceMessage.model_validate(_message(sender_phone="+35700000000"))


def test_author_unknown_field_forbidden() -> None:
    with pytest.raises(ValidationError):
        AuthorMetadata.model_validate({"telegram_user_id": 1, "email": "a@b.c"})


def test_missing_text_rejected() -> None:
    data = _message()
    del data["text"]
    with pytest.raises(ValidationError):
        SourceMessage.model_validate(data)


def test_text_none_rejected() -> None:
    with pytest.raises(ValidationError):
        SourceMessage.model_validate(_message(text=None))


def test_message_id_must_be_positive() -> None:
    with pytest.raises(ValidationError):
        SourceMessage.model_validate(_message(message_id=0))


def test_message_id_string_rejected() -> None:
    with pytest.raises(ValidationError):
        SourceMessage.model_validate(_message(message_id="4242"))


def test_chat_id_string_rejected() -> None:
    with pytest.raises(ValidationError):
        SourceMessage.model_validate(_message(chat_id="-100"))


def test_naive_datetime_rejected() -> None:
    # Без таймзоны — время не абсолютно, отвергаем.
    with pytest.raises(ValidationError):
        SourceMessage.model_validate(_message(published_at="2026-07-17T10:30:00"))


def test_username_wrong_type_rejected() -> None:
    with pytest.raises(ValidationError):
        SourceMessage.model_validate(
            _message(author={"telegram_user_id": 1, "username": 123})
        )


def test_user_id_string_rejected() -> None:
    with pytest.raises(ValidationError):
        AuthorMetadata.model_validate({"telegram_user_id": "555"})


def test_bad_source_id_pattern_rejected() -> None:
    with pytest.raises(ValidationError):
        SourceMessage.model_validate(_message(source_id="Bad Source!"))


# --- Утечки (требование 7) ---------------------------------------------------


def test_validation_error_does_not_leak_message_text() -> None:
    secret_text = "ПЕРСОНАЛЬНЫЙ_ТЕКСТ_НЕ_ДОЛЖЕН_УТЕЧЬ_0xABCDEF"
    # текст валиден, но message_id — нет: ошибка про message_id, текст ни при чём
    bad = _message(text=secret_text, message_id=-1)
    with pytest.raises(ValidationError) as exc:
        SourceMessage.model_validate(bad)
    message = sanitized_validation_message(exc.value, prefix="SourceMessage")
    assert secret_text not in message
    assert "message_id" in message


def test_validation_error_does_not_leak_personal_values() -> None:
    display_name = "Иван Секретный +357-99-000000"
    bad = _message(
        message_id="oops",  # тип неверный → ошибка
        author={"telegram_user_id": 1, "display_name": display_name},
    )
    with pytest.raises(ValidationError) as exc:
        SourceMessage.model_validate(bad)
    message = sanitized_validation_message(exc.value)
    assert display_name not in message
    assert "+357-99-000000" not in message
