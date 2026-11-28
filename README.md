# Index Rehearsal

[![Тесты](https://github.com/Onmaynec/sqlite-index-rehearsal/actions/workflows/ci.yml/badge.svg)](https://github.com/Onmaynec/sqlite-index-rehearsal/actions/workflows/ci.yml) [![Версия](https://img.shields.io/github/v/release/Onmaynec/sqlite-index-rehearsal)](https://github.com/Onmaynec/sqlite-index-rehearsal/releases)

Проверяйте индексы SQLite до внесения изменений в базу данных.

Index Rehearsal выполняет нагрузку на временной копии базы SQLite, строит предложенные индексы на отдельных копиях и измеряет эффект чтения и записи. В отчёте доступны время выполнения запросов, планы выполнения, прирост размера базы, время создания индексов и проверка совпадения результатов.

![Результаты тестовой нагрузки](docs/benchmark.svg)

[Пример HTML-отчёта](docs/example.html)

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

Результаты доступны в терминале, формате JSON (`--format json`) и отдельном HTML-файле (`--html report.html`). Отчёт не содержит значений возвращённых строк или параметров запросов. Условия `where` частичных индексов выводятся в отчёте: не включайте в них конфиденциальные значения, если планируете делиться результатами.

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

Код 0 не гарантирует улучшения производительности. Пороговые проверки времени выполнения намеренно не реализованы.

Подробности и ограничения описаны в [справочнике формата нагрузки](docs/workload.md).

## Разработка

```sh
python -m pip install -e .
python -m unittest discover -s tests -v
python scripts/build_zipapp.py
```

Лицензия MIT.
