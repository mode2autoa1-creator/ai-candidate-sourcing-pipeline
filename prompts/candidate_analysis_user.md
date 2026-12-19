<!--
prompt_version: candidate-analysis-v3

ПЕРЕМЕННАЯ ЧАСТЬ. Идёт ПОСЛЕ статичного префикса (system + schema + examples + вакансии).

Порядок обязателен и продиктован ценой: кэш DeepSeek работает по полному совпадению
префикса. Всё статичное — выше, всё переменное — здесь. См. docs/COST_MODEL.md §3.

Плейсхолдеры {{...}} подставляет n8n.

v3 (2026-08-17) не менял эту, переменную часть — правился только системный промпт
(правило перевода role_verdict → axes.role). Версия поднята здесь потому, что
prompt_version — общий контракт пары файлов, а не версия каждого по отдельности;
расхождение маркеров теперь ловится тестом
(test_prompt_version_marker_agrees_across_both_prompt_files_and_workflow).

В отличие от системного промпта, этот файл — документация шаблона, а не источник,
из которого n8n читает текст: переменную часть узел `Build DeepSeek messages`
собирает в коде. Байт-в-байт совпадения не требуется (эта часть не кэшируется);
структура блоков и порядок — требуется.
-->

## Author (public metadata)

```json
{{author_json}}
```

## Message

Source: {{source_name}}
Published: {{published_at}}

```text
{{message_text}}
```

---

Analyse the message above against the active vacancies. Return only valid json
matching the schema.

Remember: no scores, no percentages. Enum verdicts and evidence only.
`triggered_disqualifiers` is required for every vacancy — an empty list if none apply.
