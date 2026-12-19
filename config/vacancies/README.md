# config/vacancies/

Рабочие вакансии. **Один YAML-файл — одна вакансия.**

- реальные файлы `*.yaml` здесь в `.gitignore` (данные не попадают в репозиторий);
- этот `README.md` загрузчик игнорирует — читаются только `*.yaml` / `*.yml`;
- формат и правила заполнения: [../../docs/VACANCY_FORMAT.md](../../docs/VACANCY_FORMAT.md);
- готовый пример: [../examples/vacancy.example.yaml](../examples/vacancy.example.yaml).

Быстрый старт:

```bash
cp config/examples/vacancy.example.yaml config/vacancies/bdm_portugal.yaml
# отредактировать под реальную вакансию; id должен быть уникальным
```

Имя файла произвольно, но по конвенции = `id` вакансии. Уникальность вакансий
загрузчик проверяет по полю `id`, а не по имени файла.
