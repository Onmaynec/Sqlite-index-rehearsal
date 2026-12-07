# Справочник

- [Нагрузка и структурированные ключи индекса](../workload.md)
- [Форматы JSON Schema](#json-schema)
- [CLI и диагностика](cli.md)
- [Сборка и доставка](release.md)
- [Методика измерений](../measurement.md)
- [Конкурентная нагрузка и WAL](../concurrency.md) · [Анализ](../concurrency-analysis.md)
- [Аудит](../audit.md), [советник](../suggest.md), [импорт профиля](../profile.md)
- [Комбинации](../combine.md), [сравнение](../compare.md), [ранжирование](../rank.md)

## JSON Schema

Схемы Draft 2020-12 предназначены для редакторов и предварительной структурной проверки:

| Формат | Схема |
|---|---|
| Нагрузка (включая нагрузки без кандидатов для аудита/советника) | [workload.schema.json](workload.schema.json) |
| Отредактированный профиль SELECT | [profile.schema.json](profile.schema.json) |
| Сохранённый отчёт последовательной репетиции версии 1 | [report.schema.json](report.schema.json) |
| Конкурентный отчёт версии 2 | [concurrency.schema.json](concurrency.schema.json) |
| Конкурентный отчёт версии 1 (исторический) | [concurrency-v1.schema.json](concurrency-v1.schema.json) |
| Сравнение конкурентных запусков | [concurrency-comparison.schema.json](concurrency-comparison.schema.json) |
| Ранжирование конкуренции | [concurrency-rank.schema.json](concurrency-rank.schema.json) |

JSON Schema не проверяет SQL, уникальность имён без учёта регистра, согласованность статусов и статистики, наличие обязательных полей для защищённых отпечатков и семантику ограничений SQLite. Авторитетная проверка — `validate` и реальная репетиция. Для JSONL каждая строка профиля должна соответствовать элементу `queries` JSON-профиля.

[На главную](../index.md)
