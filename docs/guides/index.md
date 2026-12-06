# Практические руководства

## Первая репетиция

```sh
indexrehearsal doctor
indexrehearsal init app.sqlite --workload starter.json
indexrehearsal validate starter.json --database app.sqlite
indexrehearsal app.sqlite starter.json --format json --html rehearsal.html > report.json
indexrehearsal rank report.json
```

Отредактируйте нагрузку, чтобы она отражала реальные запросы и веса. Не используйте случайные значения без контроля детерминизма.

## Остальные сценарии

- [Найти лишние индексы](../audit.md).
- [Подобрать индексы по SQL](../suggest.md).
- [Импортировать отредактированный профиль](../profile.md).
- [Проверить сочетания](../combine.md).
- [Проверить регрессии](../compare.md).
- [Оценить компромиссы чтения, записи и места](../rank.md).
- [Воспроизводимые эталонные нагрузки](../benchmarks/README.md).
- [Спроектировать конкурентную нагрузку и WAL](../concurrency.md).
- [Методика и ограничения](../measurement.md).

[Главная](../index.md)
