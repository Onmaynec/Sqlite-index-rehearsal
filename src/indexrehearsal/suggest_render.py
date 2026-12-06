from .render import e
from .engine import key_sql


LIMITATION = "Порядок вариантов отражает планы SQLite, а не измеренную скорость. Проверьте чтение, запись и результаты на реальной нагрузке перед изменением базы."


def key_label(item):
    return ", ".join(key_sql(key) for key in item["index"]["keys"]) + (" WHERE " + item["index"]["where"] if "where" in item["index"] else "")



ROLES = {"equality": "равенство", "range": "диапазон", "where": "WHERE",
         "join": "JOIN", "group": "GROUP BY", "order": "ORDER BY"}


def hint_label(hint):
    return f"{hint['table']}.{key_sql(hint['key'])}: " + ", ".join(ROLES.get(r, r) for r in hint["roles"])


def selectivity_lines(report):
    for table, columns in sorted(report.get("selectivity", {}).items()):
        for column, sample in sorted(columns.items()):
            value = sample["distinct_fraction"]
            text = "н/д" if value is None else f"{value:.1%}"
            yield f"{table}.{column}: {text} · строк в выборке: {sample['sample_rows']}"


def failure_label(failure):
    return f"{failure['index']['table']} ({key_label(failure)}) — {failure['status']} / {failure.get('sqlite_error', failure.get('error_type', ''))}"

def summary(report):
    status = report["status"]
    return (f"Вариантов: {report['available']} · проверено: {report['probed']} · "
            f"покрыты существующими индексами: {status['covered']} · "
            f"не выбраны планировщиком: {status['not_selected']} · "
            f"выбраны: {status['selected']} · ошибки/таймауты: {status.get('failed', 0) + status.get('timeout', 0)} · показано: {len(report['suggestions'])}")


def bounds(report):
    settings = report["settings"]
    return (f"Пределы: {settings['probe_limit']} проб, {settings['limit']} предложений, "
            f"{settings['max_key_columns']} столбца в ключе, {settings['column_limit']} столбцов на таблицу в запросе. "
            f"Групп с сокращённым списком столбцов: {report['truncated_groups']}. "
            f"ANALYZE: {'включён' if settings['analyze'] else 'выключен'}. "
            f"Бюджет генерации: {settings.get('generation_limit', 'н/д')}; выборка: {settings.get('sample_rows', 0)} строк.")


def suggest_text(report):
    lines = [f"Подбор индексов · {report['database']} · SQLite {report['sqlite_version']}",
             summary(report), bounds(report), ""]
    if report.get("generation_truncated"):
        lines.append("Исчерпан бюджет генерации; поиск не является полным.")
    if report.get("sampling_warning"):
        lines.append("Оценка разнообразия недоступна; использована эвристика.")
    if report["available"] > report["probed"]:
        lines.append("Часть вариантов осталась непроверенной из-за предела проб.")
    if report["settings"].get("partial_indexes"):
        lines.append("Частичные индексы: отчёт может содержать явные литералы из SQL.")
    for i, item in enumerate(report["suggestions"], 1):
        lines.append(f"{i}. {item['index']['table']} ({key_label(item)}) · {item['index']['name']}")
        lines.append(f"   Вес выбранных запросов: {item.get('weighted_coverage', len(item['evidence'])):g} · выбран в {len(item['evidence'])} запросах · SEARCH: {item['search_count']} · "
                     f"покрывающий: {item['covering_count']} · изменение числа временных B-tree: {-item['sort_delta']:+d}")
        for query in item["evidence"]:
            lines.append(f"   {query['query']}")
            for label, rows in (("до", query["baseline_plan"]), ("после", query["candidate_plan"])):
                lines.extend(f"      {label}: {row['detail']}" for row in rows)
    if not report["suggestions"]:
        lines.append("В проверенном наборе нет подходящих вариантов.")
    lines.extend(("", "Затронутые обычные столбцы (после исключения rowid-алиасов):"))
    for query in report["queries"]:
        groups = "; ".join(f"{group['table']} ({', '.join(group['columns'])})" for group in query["tables"])
        lines.append(f"   {query['name']}: {groups or 'нет'}")
        lines.extend("      " + hint_label(h) for h in query.get("hints", []))
    if report.get("selectivity"):
        lines.append("Разнообразие значений в ограниченной выборке (не точная селективность):")
        lines.extend("   " + line for line in selectivity_lines(report))
    if report.get("failed_probes"):
        lines.append("Сбойные пробы:")
        lines.extend("   " + failure_label(f) for f in report["failed_probes"])
    lines.extend(("", LIMITATION))
    return "\n".join("".join(c if c.isprintable() else ascii(c)[1:-1] for c in line) for line in lines)


def plan_html(rows):
    return "<ul>" + "".join(f"<li>{e(row['detail'])}</li>" for row in rows) + "</ul>"


def suggest_html(report):
    items = []
    for item in report["suggestions"]:
        queries = "".join(
            f"<details><summary>{e(query['query'])}</summary><div class='plans'><div><h4>До</h4>"
            f"{plan_html(query['baseline_plan'])}</div><div><h4>После</h4>{plan_html(query['candidate_plan'])}</div></div></details>"
            for query in item["evidence"]
        )
        items.append(f"""<article><h2>{e(item['index']['table'])} ({e(key_label(item))})</h2><code>{e(item['index']['name'])}</code>
<p>Вес запросов: {item.get('weighted_coverage', len(item['evidence'])):g} · выбран в {len(item['evidence'])} запросах · SEARCH: {item['search_count']} · покрывающий: {item['covering_count']} · изменение числа временных B-tree: {-item['sort_delta']:+d}</p>{queries}</article>""")
    if not items:
        items.append("<article>В проверенном наборе нет подходящих вариантов.</article>")
    queries = "".join(
        f"<li><strong>{e(query['name'])}</strong>: " +
        (e("; ".join(f"{group['table']} ({', '.join(group['columns'])})" for group in query["tables"])) or "нет") +
        ("<ul>" + "".join(f"<li>{e(hint_label(h))}</li>" for h in query.get("hints", [])) + "</ul>" if query.get("hints") else "") + "</li>"
        for query in report["queries"]
    )
    shortened = "<p>Часть вариантов осталась непроверенной из-за предела проб.</p>" if report["available"] > report["probed"] else ""
    if report.get("generation_truncated"):
        shortened += "<p>Исчерпан бюджет генерации.</p>"
    if report.get("sampling_warning"):
        shortened += "<p>Оценка разнообразия недоступна.</p>"
    if report["settings"].get("partial_indexes"):
        shortened += "<p class='note'>Частичные индексы: отчёт может содержать явные литералы из SQL.</p>"
    sampled = "".join(f"<li>{e(line)}</li>" for line in selectivity_lines(report))
    samples = f"<section><h2>Разнообразие значений</h2><p>Ограниченная выборка, не точная селективность.</p><ul>{sampled}</ul></section>" if sampled else ""
    failures = "".join(f"<li>{e(failure_label(f))}</li>" for f in report.get("failed_probes", []))
    failed = f"<section><h2>Сбойные пробы</h2><ul>{failures}</ul></section>" if failures else ""
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"><title>Index Rehearsal · подбор индексов</title>
<style>:root{{color-scheme:dark}}*{{box-sizing:border-box}}body{{margin:0;background:#090909;color:#fafafa;font:14px/1.55 system-ui,sans-serif}}main{{max-width:1100px;margin:auto;padding:32px 20px}}h1{{font-size:clamp(25px,5vw,40px);letter-spacing:-.04em;margin:8px 0}}h2{{font-size:20px;margin:0 0 8px}}h4{{margin:0}}small,p,footer{{color:#aaa}}article,section{{background:#111;border:1px solid #292929;border-radius:12px;padding:18px;margin:14px 0;overflow-wrap:anywhere}}.plans{{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-top:10px}}.plans div{{background:#090909;padding:12px;border-radius:8px}}li{{overflow-wrap:anywhere}}details{{border-top:1px solid #292929;padding:10px 0}}summary{{cursor:pointer}}.note{{color:#f5cb91}}@media(max-width:650px){{.plans{{grid-template-columns:1fr}}}}</style></head><body><main>
<small>INDEX REHEARSAL / ПОДБОР ИНДЕКСОВ</small><h1>{e(report['database'])}</h1><p>SQLite {e(report['sqlite_version'])} · предварительная проверка планов</p><section><h2>{len(report['suggestions'])} вариантов для репетиции</h2><p>{e(summary(report))}</p><p>{e(bounds(report))}</p>{shortened}<p class="note">{LIMITATION}</p></section>
{''.join(items)}{failed}<section><h2>Затронутые обычные столбцы</h2><ul>{queries}</ul></section>{samples}<footer>Все пробные индексы независимы. Сложные выражения и запросы могут не распознаваться; частичные индексы требуют явного включения.</footer></main></body></html>"""
