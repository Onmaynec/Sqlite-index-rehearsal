from .html_report import attrs, document
from .render import e


LIMITS = "Это кандидаты для проверки по реальной нагрузке, а не указания к удалению. Планы отдельных запросов не доказывают, что индекс не используется."


def size_label(item):
    return "н/д" if item["size_bytes"] is None else f"{item['size_bytes']:,} байт".replace(",", " ")


def keys_label(index):
    return ", ".join(
        f"{key['column'] if key['column'] is not None else '(выражение)'} "
        f"{key['collation'] or '?'} {'DESC' if key['descending'] else 'ASC'}"
        for key in index["keys"]
    )


def flags(index):
    labels = []
    if index["origin"] == "pk":
        labels.append("PRIMARY KEY")
    if index["unique"]:
        labels.append("UNIQUE")
    if index["partial"]:
        labels.append("частичный")
    if index["protected"]:
        labels.append("защищён от рекомендации")
    if not index["comparable"]:
        labels.append("вне сравнения ключей")
    return ", ".join(labels) or "обычный"


def reason(rec):
    return "Совпадающий ключ" if rec["kind"] == "duplicate" else "Левый префикс"


def size_note(report):
    return {
        "collected": "Размеры B-tree по dbstat; это не прогноз уменьшения файла.",
        "unavailable": "В этой сборке SQLite нет dbstat; размеры недоступны.",
        "not_requested": "Размеры не запрошены (добавьте --sizes).",
    }[report["size_status"]]


def audit_text(report):
    lines = [
        f"Аудит · {report['database']} · SQLite {report['sqlite_version']}",
        f"Таблиц: {len(report['tables'])} · индексов: {len(report['indexes'])} · кандидатов: {len(report['recommendations'])}",
        size_note(report),
        "",
        "Кандидаты на проверку:",
    ]
    for rec in report["recommendations"]:
        lines.append(f"  {rec['table']}: {rec['index']} → {rec['covered_by']} · {reason(rec)} · {size_label(rec)}")
        if not rec["exportable"]:
            lines.append("    Имя не поддерживается форматом конфигурации нагрузки.")
    if not report["recommendations"]:
        lines.append("  Совпадений по поддерживаемым ключам не найдено.")
    lines.extend(("", "Каталог индексов:"))
    for index in report["indexes"]:
        lines.append(f"  {index['table']}.{index['name']} ({keys_label(index)}) · {flags(index)} · {size_label(index)}")
    if report["workload_supplied"]:
        lines.extend(("", "Планы чтения (без выполнения запросов):"))
        for query in report["query_plans"]:
            lines.append(f"  {query['name']}")
            lines.extend(f"    {entry['detail']}" for entry in query["plan"])
        if not report["query_plans"]:
            lines.append("  В нагрузке нет запросов чтения.")
    lines.extend(("", LIMITS))
    return "\n".join("".join(c if c.isprintable() else ascii(c)[1:-1] for c in line) for line in lines)


def audit_html(report):
    recs = "".join(
        f"<tr {attrs(r['index'], status='Кандидат', number=r['size_bytes'])}><td>{e(r['table'])}</td><td>{e(r['index'])}</td><td>{e(r['covered_by'])}</td>"
        f"<td>{reason(r)}{' (имя вне формата нагрузки)' if not r['exportable'] else ''}</td>"
        f"<td>{size_label(r)}</td></tr>"
        for r in report["recommendations"]
    ) or "<tr><td colspan='5'>Совпадений по поддерживаемым ключам не найдено.</td></tr>"
    indexes = "".join(
        f"<tr {attrs(i['name'], status='Защищён' if i['protected'] else 'Обычный', number=i['size_bytes'])}><td>{e(i['table'])}</td><td>{e(i['name'])}</td><td>{e(keys_label(i))}</td>"
        f"<td>{e(flags(i))}</td><td>{size_label(i)}</td></tr>"
        for i in report["indexes"]
    ) or "<tr><td colspan='5'>Нет индексов.</td></tr>"
    plans = ""
    if report["workload_supplied"]:
        plans = "<section><h2>Планы чтения</h2><p>Без выполнения запросов.</p>"
        for query in report["query_plans"]:
            details = "".join(f"<li>{e(entry['detail'])}</li>" for entry in query["plan"])
            plans += f"<h3>{e(query['name'])}</h3><ul>{details}</ul>"
        if not report["query_plans"]:
            plans += "<p>В нагрузке нет запросов чтения.</p>"
        plans += "</section>"
    return document("Аудит", f"""
<small>INDEX REHEARSAL / АУДИТ</small><h1>{e(report['database'])}</h1><p>SQLite {e(report['sqlite_version'])} · каталог индексов</p>
<section><div class="metrics"><div><small>Таблиц</small><strong>{len(report['tables'])}</strong></div><div><small>Индексов</small><strong>{len(report['indexes'])}</strong></div><div><small>Кандидатов</small><strong>{len(report['recommendations'])}</strong></div></div><p>{size_note(report)}</p><p class="note">{LIMITS}</p></section>
<section><h2>Кандидаты на проверку</h2><div class="scroll"><table><thead><tr><th>Таблица</th><th>Индекс</th><th>Покрывающий индекс</th><th>Основание</th><th>Размер</th></tr></thead><tbody data-report-list>{recs}</tbody></table></div></section>
<section><h2>Каталог индексов</h2><div class="scroll"><table><thead><tr><th>Таблица</th><th>Индекс</th><th>Ключи</th><th>Тип</th><th>Размер</th></tr></thead><tbody data-report-list>{indexes}</tbody></table></div></section>{plans}
<footer>Частичные индексы и индексы по выражениям не участвуют в сопоставлении ключей. UNIQUE и индексы ограничений не предлагаются к удалению.</footer>""")
