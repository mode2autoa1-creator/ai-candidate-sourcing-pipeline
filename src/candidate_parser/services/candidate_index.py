"""Candidate Index — детерминированный upsert/dedup кандидата (`PROJECT_LOGIC
§9.1`/`§10`, поверх уже существующих `migrations/001_initial.sql`,
`storage/repositories.py::CandidateRepository`/`CandidateIdentifierRepository`).

Единственная ответственность этого модуля: превратить набор идентификаторов
одного сообщения в решение «это уже известный кандидат X» / «это новый
кандидат» / «идентификаторы противоречат друг другу — не решать самому».
Ничего не пишет напрямую в SQL — только оркеструет уже существующие
репозитории через `WriteCoordinator`, тем же приёмом, что `services/
report_delivery.py`.

## Приоритет идентификаторов (identity policy, второй проход интеграции)

`telegram_user_id` — сильный, неизменяемый идентификатор (Telegram выдаёт его
один раз навсегда). `telegram_username` — вторичный, ИЗМЕНЯЕМЫЙ идентификатор:
пользователь может освободить handle, и Telegram позволяет другому человеку
занять его. Поэтому username НЕ имеет права самостоятельно (в одиночку)
объединить сообщение с уже существующим кандидатом, если в том же сообщении
присутствует ДРУГОЙ (или ещё неизвестный) `telegram_user_id`:

* `telegram_user_id` резолвится в кандидата X → это X, независимо от того, что
  говорит username (см. ниже — если username при этом резолвится в ДРУГОГО
  уже известного кандидата Y, это конфликт, не молчаливое предпочтение X);
* `telegram_user_id` присутствует, но ЕЩЁ НЕ известен системе (новый), а
  username резолвится в уже существующего кандидата Y — это ровно ситуация
  «username переиспользован» (переезд/освобождение handle). Автообъединение
  здесь ЗАПРЕЩЕНО explicit требованием: создаётся НОВЫЙ кандидат только с
  идентификаторами, которые действительно принадлежат ЭТОМУ сообщению
  (`telegram_user_id` + `extra_identifiers`), устаревшая привязка username к Y
  не трогается и НЕ переносится на нового кандидата (username не прикрепляется
  вообще — иначе это была бы попытка отобрать чужой идентификатор);
* `telegram_user_id` в сообщении вовсе ОТСУТСТВУЕT (анонимный автор/канал,
  `AuthorMetadata` — все поля опциональны) — тогда username остаётся
  ЕДИНСТВЕННЫМ доступным сигналом, и использовать его для сопоставления
  безопасно: противоречить ему нечему.

`email`/`linkedin`/`phone` (через `extra_identifiers`) остаются в ОДНОМ уровне
надёжности с `telegram_user_id` (оба уже подтверждённые, практически
неизменяемые идентификаторы) — это НЕ меняется этой правкой, менялась только
роль username.

`display_name` по-прежнему нигде не участвует (requirement 2 исходной задачи).

## Конфликт (requirement 4, обеих задач)

Конфликт — это когда сообщение ЗАТРАГИВАЕТ ДВУХ И БОЛЕЕ уже существующих
РАЗНЫХ кандидатов одновременно, независимо от того, каким именно
идентификатором (включая username) это обнаружено: `telegram_user_id`
резолвится в X, а username — в Y ≠ X, это ДВА уже известных, но разных
человека — типизированная ошибка, не молчаливый выбор «доверяем user_id».
Это отличается от случая выше («username переиспользован новым, ещё
неизвестным user_id») тем, что там ВТОРОЙ идентификатор (user_id) не указывает
ни на кого — там нечему противоречить, поэтому это не конфликт, а решение
«не сливать» по умолчанию.

`CandidateIdentityConflictError` поднимается ДО первого `INSERT`/`UPDATE`
этого вызова (весь `upsert()` сначала читает по всем идентификаторам, потом
решает, потом уже пишет) — объемлющий `WriteCoordinator.transaction()`/
`UnitOfWork` откатывает всё как единую транзакцию.

## Кандидат без надёжного идентификатора (requirement 5 исходной задачи)

`PROJECT_LOGIC §9.1` уже даёт канонический ответ, откуда он взят, не
изобретён здесь: `candidates.status` включает `uncertain` именно для этого
случая. Сообщение без единого идентификатора создаёт НОВУЮ строку
`status="uncertain"`, без идентификаторов и без попытки fuzzy-объединения.

## PII (requirement 6 исходной задачи)

Ничего в этом модуле не логирует email/телефон/username/текст. Единственный
лог — предупреждение о конфликте, и оно несёт только `candidate_id`
(внутренний PK, не PII) и КАТЕГОРИИ идентификаторов (`"email"`, не значение
email). `CandidateIdentityConflictError.__str__` — по тому же принципу, что
`integrations/errors.py`: безопасен для лога на уровне `WARNING`.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from candidate_parser.domain.models import AuthorMetadata
from candidate_parser.storage.repositories import NewCandidate, NewIdentifier, WriteCoordinator

_LOGGER = logging.getLogger(__name__)

STATUS_PROBABLE_CANDIDATE = "probable_candidate"
STATUS_UNCERTAIN = "uncertain"

_USERNAME_KIND = "telegram_username"


class CandidateIdentityConflictError(Exception):
    """Идентификаторы одного вызова указывают на РАЗНЫХ существующих кандидатов.

    Не объединяется автоматически: ни один существующий `candidates.id` не
    изменяется, новая строка не создаётся — исключение поднимается ДО первой
    записи, объемлющая транзакция откатывается целиком (requirement 4).

    `candidate_ids` — внутренние PK (не PII), отсортированы для
    детерминированности. `conflicting_kinds` — только КАТЕГОРИИ
    идентификаторов (`"telegram_user_id"`, `"email"`, `"telegram_username"`,
    ...), НИКОГДА их значения (requirement 6) — `str(exc)` безопасен для лога
    `WARNING`.
    """

    def __init__(
        self, *, candidate_ids: tuple[int, ...], conflicting_kinds: tuple[str, ...]
    ) -> None:
        super().__init__(
            "conflicting identifiers resolve to different existing candidates: "
            f"candidate_ids={candidate_ids} kinds={conflicting_kinds}"
        )
        self.candidate_ids = candidate_ids
        self.conflicting_kinds = conflicting_kinds


@dataclass(frozen=True, slots=True)
class CandidateUpsertResult:
    """Итог одного вызова `CandidateIndexService.upsert` (requirement 3)."""

    candidate_id: int
    created: bool


def _identifiers_from_author(author: AuthorMetadata) -> list[NewIdentifier]:
    """`telegram_user_id`/`telegram_username` из Telegram-метаданных — единственные
    идентификаторы, которые эта функция извлекает сама (см. докстринг модуля).
    `display_name` НЕ участвует (requirement 2).
    """
    identifiers: list[NewIdentifier] = []
    if author.telegram_user_id is not None:
        identifiers.append(
            NewIdentifier(kind="telegram_user_id", value=str(author.telegram_user_id))
        )
    if author.username:
        identifiers.append(NewIdentifier(kind=_USERNAME_KIND, value=author.username))
    return identifiers


def _dedupe_identifiers(identifiers: Sequence[NewIdentifier]) -> list[NewIdentifier]:
    """Убирает точные дубли `(kind, value)` в пределах одного вызова — не
    доверие к вызывающему коду `extra_identifiers`, а простая гигиена данных:
    без неё повтор одного и того же идентификатора внутри списка упал бы
    некрасивым `IntegrityError` вместо решения «уже привязан, пропускаем»
    ниже. Первое вхождение выигрывает."""
    seen: dict[tuple[str, str], NewIdentifier] = {}
    for identifier in identifiers:
        key = (identifier.kind, identifier.value)
        if key not in seen:
            seen[key] = identifier
    return list(seen.values())


def _split_username(
    identifiers: Sequence[NewIdentifier],
) -> tuple[list[NewIdentifier], NewIdentifier | None]:
    """Отделяет `telegram_username` (вторичный, см. докстринг модуля) от
    остальных («сильных») идентификаторов — `telegram_user_id` и всё, что
    пришло через `extra_identifiers` (email/linkedin/phone). Общая функция
    над УЖЕ ОБЪЕДИНЁННЫМ (author + extra_identifiers) списком, а не только
    над `author.username`, — так политика применяется одинаково, даже если
    будущий вызывающий код когда-нибудь передаст `telegram_username` через
    `extra_identifiers`, а не только через `AuthorMetadata`. При дубле (не
    ожидается на практике) побеждает первое вхождение, тот же приём, что
    `_dedupe_identifiers`."""
    strong: list[NewIdentifier] = []
    username: NewIdentifier | None = None
    for identifier in identifiers:
        if identifier.kind == _USERNAME_KIND:
            if username is None:
                username = identifier
        else:
            strong.append(identifier)
    return strong, username


class CandidateIndexService:
    """Единственная точка upsert/dedup Candidate Index."""

    def __init__(self, coordinator: WriteCoordinator) -> None:
        self._coordinator = coordinator

    async def upsert(
        self,
        *,
        author: AuthorMetadata,
        extra_identifiers: Sequence[NewIdentifier] = (),
        now: datetime,
    ) -> CandidateUpsertResult:
        """Находит существующего кандидата по надёжным идентификаторам либо
        создаёт нового — детерминированно, в одной транзакции (requirement 1).

        `extra_identifiers` — уже провалидированные вызывающим кодом
        `email`/`linkedin`/`phone` (confidence/происхождение — его
        ответственность, см. докстринг модуля); сегодня ни один вызывающий
        код в репозитории их не передаёт (нет источника — `CandidateProfile`
        их не содержит), параметр существует для будущего вызывающего кода.

        Поднимает `CandidateIdentityConflictError`, если сообщение
        затрагивает двух и более РАЗНЫХ уже существующих кандидатов
        (requirement 4) — ничего не записывается, вся транзакция откатывается.
        """
        combined = _dedupe_identifiers(
            [*_identifiers_from_author(author), *extra_identifiers]
        )
        strong, username_ident = _split_username(combined)

        async with self._coordinator.transaction() as uow:
            strong_resolved: list[tuple[NewIdentifier, int | None]] = []
            for identifier in strong:
                candidate_id = await uow.identifiers.find_candidate(
                    identifier.kind, identifier.value
                )
                strong_resolved.append((identifier, candidate_id))

            username_candidate = (
                await uow.identifiers.find_candidate(username_ident.kind, username_ident.value)
                if username_ident is not None
                else None
            )

            strong_candidates = {cid for _, cid in strong_resolved if cid is not None}
            touched_candidates = set(strong_candidates)
            if username_candidate is not None:
                touched_candidates.add(username_candidate)

            if len(touched_candidates) > 1:
                conflicting_kinds = {
                    identifier.kind for identifier, cid in strong_resolved if cid is not None
                }
                if username_candidate is not None and username_ident is not None:
                    conflicting_kinds.add(username_ident.kind)
                _LOGGER.warning(
                    "candidate identity conflict: identifiers resolve to "
                    "different existing candidates",
                    extra={
                        "candidate_ids": sorted(touched_candidates),
                        "conflicting_kinds": sorted(conflicting_kinds),
                    },
                )
                raise CandidateIdentityConflictError(
                    candidate_ids=tuple(sorted(touched_candidates)),
                    conflicting_kinds=tuple(sorted(conflicting_kinds)),
                )

            if strong_candidates:
                # Ровно один "сильный" кандидат (двух быть не может — иначе
                # уже подняли бы конфликт выше). telegram_user_id/extra
                # авторитетны: username либо согласен, либо молчит, либо
                # (см. проверку выше) указывает на ДРУГОГО — тогда мы уже не
                # дошли бы сюда.
                (candidate_id,) = strong_candidates
                to_attach = [identifier for identifier, cid in strong_resolved if cid is None]
                if username_ident is not None and username_candidate is None:
                    to_attach.append(username_ident)  # username ещё не привязан — можно
                await uow.identifiers.add_many(candidate_id, to_attach)
                await uow.candidates.touch_last_seen(candidate_id, now=now)
                return CandidateUpsertResult(candidate_id=candidate_id, created=False)

            if username_candidate is not None:
                has_user_id = any(identifier.kind == "telegram_user_id" for identifier in strong)
                if not has_user_id:
                    # В сообщении вообще нет telegram_user_id — username
                    # остаётся единственным сигналом, противоречить нечему.
                    await uow.identifiers.add_many(username_candidate, strong)
                    await uow.candidates.touch_last_seen(username_candidate, now=now)
                    return CandidateUpsertResult(candidate_id=username_candidate, created=False)
                # telegram_user_id присутствует, но ЕЩЁ НЕ известен системе, а
                # username уже принадлежит ДРУГОМУ кандидату — переиспользованный
                # handle (requirement identity policy: username не должен сам
                # объединять кандидатов при разных user_id). Новый кандидат
                # получает только идентификаторы, реально принадлежащие этому
                # сообщению; устаревшая привязка username к чужому кандидату не
                # трогается и НЕ переносится.
                candidate_id = await uow.add_candidate_with_identifiers(
                    NewCandidate(
                        telegram_user_id=author.telegram_user_id,
                        telegram_username=None,
                        status=STATUS_PROBABLE_CANDIDATE,
                    ),
                    strong,
                )
                return CandidateUpsertResult(candidate_id=candidate_id, created=True)

            # Ничего не резолвится ни к кому — требование 5: канонический
            # случай "нет надёжного идентификатора" (PROJECT_LOGIC §9.1,
            # статус uncertain), если вообще нет ни одного идентификатора.
            if not strong and username_ident is None:
                candidate_id = await uow.candidates.add(NewCandidate(status=STATUS_UNCERTAIN))
                return CandidateUpsertResult(candidate_id=candidate_id, created=True)

            new_identifiers = list(strong)
            if username_ident is not None:
                new_identifiers.append(username_ident)
            candidate_id = await uow.add_candidate_with_identifiers(
                NewCandidate(
                    telegram_user_id=author.telegram_user_id,
                    telegram_username=username_ident.value if username_ident else None,
                    status=STATUS_PROBABLE_CANDIDATE,
                ),
                new_identifiers,
            )
            return CandidateUpsertResult(candidate_id=candidate_id, created=True)
