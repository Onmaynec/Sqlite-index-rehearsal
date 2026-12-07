# Index Rehearsal

[![Тесты](https://github.com/Onmaynec/sqlite-index-rehearsal/actions/workflows/ci.yml/badge.svg)](https://github.com/Onmaynec/sqlite-index-rehearsal/actions/workflows/ci.yml) [![Версия](https://img.shields.io/github/v/release/Onmaynec/sqlite-index-rehearsal)](https://github.com/Onmaynec/sqlite-index-rehearsal/releases)

Проверяйте индексы SQLite до внесения изменений в базу данных.

**1.2.0 — Advanced Concurrency Analysis:** валидация, сравнение и Парето-ранжирование конкурентных отчётов; контроль сопоставимости индексов, срезы по сценариям, анализ WAL. [Подробности релиза](docs/releases/v1.2.0.md) · [Документация](docs/index.md).

Index Rehearsal выполняет нагрузку на временной копии базы SQLite, строит предложенные индексы на отдельных копиях и измеряет эффект чтения и записи. В отчёте доступны время выполнения запросов, планы выполнения, прирост размера базы, время создания индексов и проверка совпадения результатов.

![Результаты тестовой нагрузки](docs/benchmark.svg)

[Пример HTML-отчёта](docs/example.html) · [Конкурентная нагрузка и WAL](docs/concurrency.md) · [Конкурентный анализ](docs/concurrency-analysis.md)

[Исследование: один составной индекс SQLite против двух](docs/benchmarks/sqlite-index-pair/README.md)

## Анализ конкурентных измерений

```sh
indexrehearsal concurrency app.sqlite workload.json --rounds 5 --format json > before.json
indexrehearsal validate before.json --kind concurrency
indexrehearsal concurrency-rank before.json --html rank.html
indexrehearsal concurrency app.sqlite workload.json --rounds 5 --format json > after.json
indexrehearsal concurrency-compare before.json after.json --html comparison.html
```

Сравнение требует одинакового снимка, нагрузки, среды, настроек и определений индексов. Ранжирование учитывает пропускную способность, p95 и занятое место, исключает неподтверждённые результаты и включает baseline без изменений. Подробнее: [методика анализа](docs/concurrency-analysis.md).

## Установка

Скачайте `indexrehearsal.pyz` из [последнего релиза](https://github.com/Onmaynec/sqlite-index-rehearsal/releases/latest). Нужен Python 3.10 или новее. Сторонних зависимостей нет.

```sh
python indexrehearsal.pyz --version
python indexrehearsal.pyz app.sqlite workload.json --html report.html
```

Также можно установить wheel из релиза через pipx или установить программу из локальной копии исходников:

```sh
python -m pip install .
indexrehearsal app.sqlite workload.json --format json
```

## Быстрый старт

В каталоге с исходниками выполните:

```sh
python examples/create_demo.py demo.sqlite
indexrehearsal demo.sqlite examples/workload.json --html report.html
```

Пример создаёт воспроизводимую таблицу событий на 60 000 строк и сравнивает одиночный индекс с набором из двух составных индексов. Откройте полученный HTML-отчёт в браузере.

## Автоматический подбор новых индексов

Если известно, какие запросы нужно ускорить, но неясно, какие индексы проверить:

```sh
indexrehearsal suggest app.sqlite workload.json --html suggestions.html --rehearsal-config generated.json
indexrehearsal app.sqlite generated.json --format json --html rehearsal.html > measurements.json
```

Команда `suggest` принимает нагрузку с запросами чтения даже без массива `candidates`. SQLite authorizer определяет затронутые столбцы; советник учитывает подсказки WHERE, JOIN, GROUP BY, ORDER BY, частоту и ограниченную выборку разнообразия значений. Индексы по выражениям, DESC и COLLATE проверяются на временном снимке. Полные обычные ключи, покрытые существующими индексами, исключаются.

```sh
indexrehearsal suggest app.sqlite workload.json --max-key-columns 4 --generation-limit 2048 --probe-limit 64 --partial-indexes
```

Частичные индексы включаются отдельно, поскольку могут содержать явные литералы из SQL.

Предложения основаны на планах, а не измеренных ускорениях. Выгруженная конфигурация сохраняет исходную нагрузку, в том числе запись, и позволяет измерить каждый индекс независимо. Исходная база остаётся неизменной. Нужна SQLite 3.37+.

[Справочник и ограничения подбора](docs/suggest.md) · [Пример отчёта](docs/example-suggest.html).

## Импорт профиля реальной нагрузки

```sh
indexrehearsal import-profile app.sqlite profile.json --workload imported.json
indexrehearsal suggest app.sqlite imported.json --max-key-columns 3 --rehearsal-config generated.json
indexrehearsal app.sqlite generated.json --format json
```

Импорт поддерживает отредактированные JSON/JSONL-профили SELECT: агрегирует точные совпадения SQL, параметров и порядка, переносит частоты в веса, проверяет подготовку на копии базы без исполнения пользовательских запросов. Выходная конфигурация содержит SQL и параметры — проверьте её перед передачей. [Формат профиля и ограничения](docs/profile.md).

## Проверка совместных наборов

```sh
indexrehearsal combine examples/combined-workload.json --candidate Аккаунт --candidate Покупки --candidate Время --max-indexes 3 --limit 4 --rehearsal-config combined.json
indexrehearsal demo.sqlite combined.json --format json > measurements.json
```

Команда перебирает ограниченные сочетания ранее предложенных вариантов, устраняет дубли, отклоняет конфликты и выводит наборы, оставшиеся за пределами ограничения. Измерения выполняются только обычной репетицией на независимых копиях. [Справочник](docs/combine.md).

## Выбор по результатам измерений

После репетиции нескольких вариантов можно отфильтровать слишком дорогие индексы, не запуская измерения заново:

```sh
indexrehearsal rank measurements.json --max-extra-bytes 2097152 --max-read-slowdown-pct 15 --max-write-slowdown-pct 30 --html selection.html
```

Команда `rank` исключает варианты с несовпадающими результатами, неполными измерениями и нарушением заданных пределов. Отчёт сопоставляет изменение времени относительно собственной базовой стороны каждого варианта, а не абсолютную скорость разных прогонов.

На границе Парето остаются варианты, для которых нет другого допущенного варианта одновременно не хуже по чтению, записи и занятому месту и лучше хотя бы по одному из этих критериев. Отдельно показаны p95 и худшие регрессии. Пределы замедления проверяются по медиане **каждого** сценария, а не по среднему.

[Справочник](docs/rank.md) · [Пример отчёта](docs/example-rank.html).

## Описание нагрузки

```json
{
  "queries": [
    {
      "name": "Последние события аккаунта",
      "sql": "SELECT id, created_at FROM events WHERE account_id = ? ORDER BY created_at DESC, id DESC LIMIT 20",
      "params": [42],
      "ordered": true
    }
  ],
  "candidates": [
    {
      "name": "Аккаунт и время",
      "indexes": [
        {
          "name": "idx_events_account_time",
          "table": "events",
          "columns": ["account_id", "created_at"]
        }
      ]
    }
  ]
}
```

Каждый вариант — набор изменений индексов, проверяемых вместе на основе одного и того же снимка базы. Уже существующие индексы сохраняются, кроме явно перечисленных в `drop_indexes`. Изменения из разных вариантов не накапливаются.

Используйте детерминированные запросы SELECT (в том числе с CTE). Исходная база открывается только для чтения. API резервного копирования SQLite учитывает зафиксированные данные из WAL. Построение индексов и измерения выполняются на копиях во временном каталоге.

## Частичные индексы и удаление

В версии 0.2.0 можно сравнить добавление частичного индекса, удаление существующего или его замену. Например, заменить обычный индекс `idx_events_account` индексом только по покупкам:

```json
{
  "name": "Замена индекса",
  "drop_indexes": ["idx_events_account"],
  "indexes": [
    {
      "name": "idx_events_account",
      "table": "events",
      "columns": ["account_id"],
      "where": "kind = 'purchase'"
    }
  ]
}
```

Это объект из массива `candidates`. Удаление выполняется перед добавлением новых индексов, только внутри временной копии. Если нужно проверить одно удаление, поле `indexes` можно не указывать.

Готовый пример с уже существующим индексом:

```sh
python examples/create_demo.py demo-indexed.sqlite --existing-index
indexrehearsal demo-indexed.sqlite examples/index-changes.json --html changes.html
```

[Пример отчёта о замене индексов](docs/example-index-changes.html). Отрицательное изменение занятого места означает высвобождение страниц внутри базы, а не обязательное уменьшение размера файла на диске.

## Составные ключи, collation и выражения

Начиная с 0.6.0, вместо списка `columns` можно задать ключи с направлением сортировки или collation:

```json
{
  "name": "idx_events_order",
  "table": "events",
  "keys": [
    {"column": "account_id", "order": "ASC"},
    {"column": "created_at", "order": "DESC"},
    {"column": "id", "order": "DESC"}
  ]
}
```

Также доступны ключи `{"column": "payload", "collation": "NOCASE"}` и `{"expression": "lower(payload)"}`. В одном индексе можно сочетать столбцы и детерминированные выражения SQLite, включая частичные индексы с `where`. Старый формат `columns` не изменился.

```sh
python examples/create_demo.py demo-keys.sqlite
indexrehearsal demo-keys.sqlite examples/structured-keys.json --html keys.html
```

[Пример отчёта](docs/example-structured-keys.html) · [Формат ключей и ограничения](docs/workload.md#структурированные-ключи-с-060).

## Измерение записи

Начиная с 0.3.0, можно выяснить, во сколько обходится обслуживание индексов при вставках, изменениях и удалениях. Добавьте в конфигурацию массив `writes`:

```json
{
  "writes": [
    {
      "name": "Новые события",
      "statements": [
        {
          "sql": "INSERT INTO events(id, account_id, kind, created_at, payload) VALUES (?, ?, ?, ?, ?)",
          "params": [60001, 42, "purchase", 1700060001, "demo"]
        },
        {
          "sql": "UPDATE events SET kind = ? WHERE id = ?",
          "params": ["view", 60001]
        }
      ],
      "verify": [
        {
          "name": "Итоговое состояние",
          "sql": "SELECT id, account_id, kind FROM events WHERE id = 60001"
        }
      ]
    }
  ]
}
```

Это фрагмент полной конфигурации: также нужен массив `candidates`. Использовать `queries` одновременно необязательно. Доступны INSERT, UPDATE и DELETE, в том числе с CTE. SQL-команды выполняются в одной транзакции на новой временной копии перед каждым замером. Отдельные проверочные SELECT сопоставляют итоговые данные; выбирайте проверки, охватывающие все значимые изменения.

Для режима записи требуется SQLite 3.37+. Узнать версию можно командой `python -c "import sqlite3; print(sqlite3.sqlite_version)"`.

```sh
python examples/create_demo.py demo.sqlite
indexrehearsal demo.sqlite examples/write-workload.json --html write-report.html
```

[Пример смешанного отчёта](docs/example-writes.html). Отношение времени записи варианта к базе больше 1 означает замедление. Копирование базы и проверка результатов не входят в замер; фиксация транзакции входит.

## Что показывает отчёт

- Медиана и 95-й перцентиль времени выполнения, включая чтение всех возвращённых строк.
- Планы выполнения запросов до и после добавления индексов.
- Объём занятых и выделенных страниц базы с учётом статистики.
- Время добавления, удаления и, при необходимости, выполнения ANALYZE.
- Для записи: медиана, p95, число изменений по командам, прирост занятых и выделенных страниц и стабильность итоговых проверок.
- Проверка совпадения результатов по хешам строк с учётом типов и дубликатов. Если порядок строк важен, задайте `ordered: true`.

Результаты доступны в терминале, формате JSON (`--format json`) и отдельном HTML-файле (`--html report.html`). Отчёт не содержит значений возвращённых строк или параметров запросов. Условия `where` и выражения ключей выводятся в отчёте: не включайте в них конфиденциальные значения, если планируете делиться результатами.

Измеряется локальная последовательная нагрузка, а не пропускная способность в продакшене. Ускорение SELECT само по себе не оправдывает добавление индекса: дополнительные индексы занимают место и могут увеличивать стоимость записи. Смешанный отчёт показывает этот компромисс.

## Использование в CI

```sh
indexrehearsal app.sqlite workload.json --format json > result.json
```

| Код возврата | Значение |
| --- | --- |
| 0 | Все результаты совпали |
| 1 | Один или несколько результатов чтения или проверки записи различаются |
| 2 | Ошибка конфигурации, базы, SQL или выполнения |

Код 0 не гарантирует улучшения производительности. Для пороговой проверки времени используйте команду `compare`.

Подробности и ограничения описаны в [справочнике формата нагрузки](docs/workload.md).

## Сравнение отчётов и контроль регрессий

Сохраните результаты двух запусков в JSON. Например, до и после обновления SQLite или приложения:

```sh
indexrehearsal app.sqlite workload.json --format json > before.json
indexrehearsal app.sqlite workload.json --format json > after.json
indexrehearsal compare before.json after.json --html comparison.html
```

Сравнение показывает изменение медианы и p95, отношение времени варианта к базе, изменения планов и занятого места. По умолчанию проверка не проходит, если медиана варианта выросла одновременно не менее чем на 10% и 0,1 мс.

```sh
indexrehearsal compare before.json after.json --threshold-pct 15 --threshold-ms 0.25 --format json
```

Новые отчёты содержат отпечатки снимка базы и нагрузки, настройки и метаданные среды. Если условия различаются или неизвестны, утилита покажет предупреждения и не выдаст успешную пороговую проверку. Для осознанного сравнения разных условий доступен `--allow-incomparable`.

Коды возврата сравнения: 0 — проверка пройдена; 1 — превышение порога или расхождение результатов; 2 — ошибка или недостаточно сопоставимых измерений. Изменение версии SQLite само по себе не блокирует проверку, но отмечается в отчёте.

[Пример сравнения](docs/example-compare.html) · [Подробности методики](docs/compare.md)

## Аудит существующих индексов

Если индексы уже созданы, начните с каталога и поиска пересечений:

```sh
indexrehearsal audit app.sqlite --sizes --html audit.html
```

Аудит показывает ключевые столбцы, уникальность, направление сортировки и, при наличии dbstat, размер индексов. Он находит совпадающие ключи и левые префиксы составных индексов, не предлагая удалять UNIQUE и индексы ограничений. Частичные индексы и выражения исключаются из поиска пересечений.

Можно приложить реальную нагрузку и сразу подготовить независимые варианты удаления:

```sh
indexrehearsal audit app.sqlite --workload workload.json --rehearsal-config removals.json
indexrehearsal app.sqlite removals.json --html removals.html
```

Аудит не меняет исходную базу и не выполняет запросы нагрузки. Найденные пересечения — повод проверить удаление, а не готовый список для DROP INDEX. Требуется SQLite 3.37+.

[Пример отчёта аудита](docs/example-audit.html) · [Справочник по аудиту](docs/audit.md)

## Разработка

```sh
python -m pip install -e .
python -m unittest discover -s tests -v
python scripts/build_zipapp.py
```

Лицензия MIT.
