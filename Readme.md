# retro_audit.py — ретро-аудит истории git

Один файл, Python 3 stdlib, без сети. Считает по истории git пять показателей и пишет `report.md` и
`report.json`: только числа и пути тест-файлов (`--anon` хеширует пути, метки правил и имена функций).
Строк кода в отчёте нет.

## Запуск

    python -I retro_audit.py <репо> --out <каталог> [--ref origin/main] [--since YYYY-MM-DD] [--until YYYY-MM-DD]
        [--ratchet-date YYYY-MM-DD] [--prs-json prs.json] [--issues-json issues.json] [--anon --salt СОЛЬ]

Выгрузка для показателя 4 делается отдельно (скрипт в сеть не ходит):

    gh pr list -R ORG/REPO --state merged --limit 5000 --json number,title,body,mergedAt > prs.json
    gh issue list -R ORG/REPO --state all --limit 8000 --json number,title,labels,createdAt,closedAt,body > issues.json

Репозиторий читается только git-командами на чтение (log, diff, ls-tree, cat-file); checkout не нужен.

## Показатели

1. **Ослабление оракула.** Юнит = коммит (без merge) либо PR (запись first-parent с номером PR: merge-коммит
   или squash). Ослабление: в существующем тест-файле удалена или изменена строка с утверждением, либо тест-файл
   удалён; в том же юните правлен нетестовый код. Разрезы: до/после `--ratchet-date`, с `RATCHET-OK` и без
   (строка `RATCHET-OK: …` в сообщении, в сообщениях коммитов ветки merge-PR или в теле PR из выгрузки), по месяцам,
   с трейлером агента (Co-Authored-By Claude/Anthropic) и без. Отдельно: правки внутри многострочных ожиданий —
   изменённая строка сама не содержит утверждения, но лежит внутри незакрытого вызова-утверждения выше.
2. **Повторные правки.** Fix-коммит: тема совпала с `--fix-regex` (по умолчанию `\bfix|исправ|\bbug|регресс`)
   или в сообщении есть ссылка на issue с меткой bug. Для файлов и функций: максимум fix-коммитов в окне
   `--window-days` (30), распределение, топ-20. Имя функции берётся из заголовка hunk git: на файлах без
   подходящего diff-драйвера оно шумит (имя класса, `define(...)`).
3. **Возвраты по правилу.** Нужны строки `rules: A, B` (или `rules: none (...)`) в первых `--header-lines`
   строках тестов (формат crm). Fix-коммит приписывается правилу, если трогает тест-файл с этим правилом.
4. **Связи.** Доли коммитов и PR со ссылкой `Closes/Fixes/Resolves #N` и с любой `#N`; доля issue, на которые
   есть ссылка из PR или коммита; доля issue с родителем (`--parent-regex`, по умолчанию «Часть #N»).
5. **Покрытие правил.** Метки: якоря `{#КОД-слово}` в `--rules-doc` и `id: 'ИМЯ'` в `--rules-registry`.
   Выдаёт правила без теста, тесты без `rules:` (в охвате `--rules-scope-regex`), ссылки на несуществующие правила.
   Без реестра показатели 3 и 5 пишут «нет реестра».

Настройки: `--test-regex`, `--assert-regex` (по умолчанию node:test/jest/pytest/phpunit/JUnit), `--code-ext`,
`--ignore-regex`, `--registry-regex`. Для сверки с храповиком crm: `--test-regex '(\.test\.js|-test\.js|_test\.js)$|^experiments/test-.*\.js$'
--assert-regex 'assert|strictEqual|deepStrictEqual|notEqual|\bok\(|throws|expect'`.

## Ограничения

- Утверждение определяется регулярным выражением по строке: перенос или переименование утверждения считается
  ослаблением. На выборке из 20 срабатываний точность 80% (95% CI 58–92%).
- Показатель 3 видит только fix-коммиты, которые трогают тест правила; правки кода без правки теста не считаются.
- Время: репозиторий на 5,5 тыс. коммитов — около 30 с, на 1,3 тыс. — около 12 с.

## Лицензия

MIT, см. `LICENSE`.

## Документы платформы Интеграм (`docs/`)

Публичная копия документов, на которые ссылаются сайты, боты и ИИ-агенты (репозиторий кода `ideav/crm`
приватный; публичный дистрибутив ядра — `ideav/integram`). Пути совпадают с прежними `docs/<путь>`.

- `docs/kb/` — база знаний Интеграм (индекс — `docs/kb/README.md`).
- `docs/integram-article-reviews/` — разборы статей про Excel, Google Sheets, Airtable и Notion с картинками.
- `docs/integram-app-workflow.md`, `docs/integram-app-workflow-short.md` — как агент строит приложение на Интеграм.
- `docs/query-engine-capabilities.md`, `docs/query-as-stored-procedure.md`, `docs/integram-reports.md` — запросы и отчёты.
- `docs/CHART_CUSTOM_OPTIONS.md` — настройки диаграмм; `docs/petfood_checklist_tz.md` — пример ТЗ.
- `docs/integram_airflow_dwh_runbook.md` — выгрузка в DWH.
- `docs/WORKSPACE_DEVELOPMENT_GUIDE.md`, `docs/StructureRules.md`, `docs/UI_UX_GUIDELINES.md`, `docs/MCP.md`,
  `docs/INTEGRAM_MCP_GUIDE.md`, `docs/UPDATE_SCRIPT.md` и другие документы, на которые ведут ссылки из перечисленных.

Ссылки на задачи `ideav/crm#N` в тексте оставлены как номера: репозиторий задач закрыт.
