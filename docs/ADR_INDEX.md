# ADR Index

Одна строка на решение. За полным контекстом, последствиями и альтернативами —
в сам ADR. Все приняты 2026-07-17, статус: принято (кроме отмеченных отдельно).

| # | Решение | Одной строкой | Закрывает |
|---|---|---|---|
| [0001](adr/0001-clean-repository-not-fork.md) | Чистый репозиторий | Не форк: доноры дают паттерны, не код; GPL не заимствуем | — |
| [0002](adr/0002-telegram-client-adapter.md) | Telethon за адаптером | Клиент спрятан за `TelegramSourceClient`, без методов отправки | — |
| [0003](adr/0003-n8n-deepseek-boundary.md) | n8n — тонкий адаптер | Вся логика решений в Python: n8n не видит SQLite | G-02 |
| [0004](adr/0004-sqlite-single-writer.md) | SQLite, один writer | WAL, свой migration runner, без ORM и Alembic | — |
| [0005](adr/0005-deterministic-scoring.md) | relevance + coverage | Наивная сумма запрещена; `unknown` вне знаменателя | G-01 |
| [0006](adr/0006-model-returns-enums-not-numbers.md) | Модель даёт enum | Никаких чисел от модели: enum + evidence, код считает | G-04 |
| [0007](adr/0007-talent-pool-quality-gate.md) | Index ≠ Talent Pool | Два слоя: технический индекс и чистая база через gate | — |
| [0008](adr/0008-commit-before-send.md) | Сначала коммит | Необратимая отправка — только после фиксации в базе | G-02 |
| [0009](adr/0009-prefilter-subject-rule.md) | Негатив = субъект | Слово `vacancy`/`обучение` не отклоняет; veto терял 24% | G-03 |
| [0010](adr/0010-deepseek-model-choice.md) | v4-flash, кэш | `deepseek-chat` мёртв 24.07.26; thinking off; ~$2/мес | — |
| [0011](adr/0011-secure-webhook-contract.md) | HMAC на обоих | Webhook отправки — открытый ретранслятор без подписи | — |
| [0012](adr/0012-redis-nonce-store-for-n8n-webhooks.md) | Redis-sidecar для n8n nonce (принято 2026-07-19) | n8n не имеет атомарного check-and-set; `webhook_nonces` живёт в SQLite parser'а, куда n8n не ходит | — |
| [0013](adr/0013-sanitized-n8n-error-detail-in-logs-and-storage.md) | `str(exc)` для `N8n*Error` в логах/БД (принято 2026-07-23) | Санитизация проверена построчно; Stage 8 потерял причину `N8nResponseError` безвозвратно | — |
| [0014](adr/0014-fair-round-robin-analysis-selection.md) | Fair round-robin вместо глобального FIFO (принято 2026-08-20) | Бэклог на одном источнике больше не вытесняет остальные из батча анализа; без нового конфига | — |
| [0015](adr/0015-analysis-usage-telemetry.md) | DeepSeek `usage` → `system_events` (принято 2026-08-24) | Закрывает неисполненное требование COST_MODEL §3.2: cache-hit ratio теперь наблюдаем, best-effort, не блокирует анализ. Код в репозитории, живой n8n/деплой — отдельный шаг владельца | — |
| [0016](adr/0016-lenient-scalar-to-list-coercion.md) | Скаляр вместо списка: оборачивать, а не отвергать (принято 2026-08-27) | Голая строка от модели (`"Fintech"` вместо `["Fintech"]`) больше не роняет весь анализ — главная причина `analysis_failed` после фикса `axes.role`. Терпимость только к `str`; списки объектов и `extra="forbid"` строги как раньше | — |

Дефекты `G-0x` расшифрованы в [GAP_ANALYSIS.md](GAP_ANALYSIS.md).

## Когда заводить новый ADR

- меняется граница компонента, контракт или поток данных;
- добавляется зависимость вне allowlist (`AGENTS §4`);
- отклонение от `PROJECT_LOGIC` / `BUILD_SPEC`;
- меняются веса скоринга, версия промпта или схемы.

Формат: контекст → решение → последствия → альтернативы. Коротко. Нумерация
сквозная, следующий — `0017`. Правило зафиксировано также в `AGENTS §8`.
