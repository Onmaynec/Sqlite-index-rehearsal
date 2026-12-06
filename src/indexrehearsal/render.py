import html

from .engine import key_sql


def key_list(index):
    if "columns" in index:
        return ", ".join(index["columns"])
    return ", ".join(key_sql(key) for key in index["keys"])


def text(report):
    lines = [f"indexrehearsal | {report['database']} | SQLite {report['sqlite_version']}", ""]
    lines.extend(report.get("warnings", []))
    if report.get("complete") is False:
        lines.append("НЕПОЛНЫЙ ОТЧЁТ — не использовать для выбора или CI.")
    for status in report.get("candidate_statuses", []):
        lines.append(f"{status['name']}: {status['status']} {status.get('error', '')}")
    if "preparation" in report:
        prep = report["preparation"]
        lines.append(f"Копирование: {prep['copy_ms']:.2f} мс; логический объём {prep['logical_copy_bytes']:,} байт")
    for candidate in report["candidates"]:
        lines.append(f"{candidate['name']}  ({candidate['extra_used_bytes']:+,} байт, подготовка {candidate['build_ms']:.2f} мс)")
        for index_name in candidate.get("drop_indexes", []):
            lines.append(f"  Удалить: {index_name}")
        for index in candidate["indexes"]:
            predicate = " WHERE " + index["where"] if "where" in index else ""
            lines.append(f"  Добавить: {index['name']} ({key_list(index)}){predicate}")
        for query in candidate["queries"]:
            old, new = query["baseline"]["median_ms"], query["candidate"]["median_ms"]
            factor = query["speedup"]
            ratio = f"{factor:.2f}x" if factor is not None else "н/д"
            result = "совпадает" if query["result_match"] else "НЕ СОВПАДАЕТ"
            lines.append(f"  {query['name']}: {old:.3f} -> {new:.3f} мс ({ratio}) | {result}")
            if "p99_ms" in query["baseline"]:
                lines.append("    " + uncertainty(query))
            for label, plan in (("до", query.get("baseline_plan", [])), ("после", query.get("candidate_plan", []))):
                for item in plan:
                    lines.append(f"    {label}: {item['detail']}")
        for write in candidate.get("writes", []):
            old, new = write["baseline"]["median_ms"], write["candidate"]["median_ms"]
            factor = write["slowdown"]
            ratio = f"{factor:.2f}×" if factor is not None else "н/д"
            result = "совпадают" if write["result_match"] else "РАЗЛИЧАЮТСЯ"
            lines.append(f"  Запись · {write['name']}: {old:.3f} -> {new:.3f} мс (время варианта / базы: {ratio})")
            if "p99_ms" in write["baseline"]:
                lines.append("    " + uncertainty(write))
            lines.append(f"    Общее число изменений: {sum(write['baseline_changes'])} -> {sum(write['candidate_changes'])}; проверка: {result}")
            lines.append(f"    Изменение занятого места: {write['baseline_used_growth_bytes']:+,} -> {write['candidate_used_growth_bytes']:+,} байт")
            for check in write["verification"]:
                status = "совпадают" if check["result_match"] else "различаются"
                lines.append(f"    {check['name']}: {check['rows']} -> {check['candidate_rows']} строк, {status}")
        lines.append("")
    lines.append("Проверка результатов: " + ("совпадают" if report["result_match"] else "различаются"))
    return "\n".join(lines)


def e(value):
    return html.escape(str(value), quote=True)


def ms(value):
    return f"{value:.3f} мс"


def render_plan(items):
    return "<ol class='plan'>" + "".join(
        f"<li><span>{e(item['id'])} ← {e(item['parent'])}</span> {e(item['detail'])}</li>" for item in items
    ) + "</ol>"


def uncertainty(item):
    a, b = item["baseline"], item["candidate"]
    if "p99_ms" not in a:
        return ""
    ci = item.get("paired_ratio_ci95")
    interval = "н/д (мало замеров)" if ci is None else f"{ci[0]:.3f}–{ci[1]:.3f}"
    return (f"p99: {ms(a['p99_ms'])} → {ms(b['p99_ms'])}; ДИ95 отношения: {interval}; "
            f"вес: {item.get('weight', 1)}; стабильность: "
            f"{'да' if item.get('baseline_stable') and item.get('candidate_stable') else 'нет'}")


def render_write(write):
    a, b = write["baseline"], write["candidate"]
    maximum = max(a["median_ms"], b["median_ms"], 1e-12)
    ratio = f"{write['slowdown']:.2f}×" if write["slowdown"] is not None else "—"
    status = "Результаты совпали" if write["result_match"] else "Результаты различаются"
    verdict = "ok" if write["result_match"] else "bad"
    bars = "".join(
        f"<div class='barrow'><span>{label}</span><div class='track'><div class='{klass}' style='width:{100 * sample['median_ms']/maximum:.4f}%'></div></div><strong>{ms(sample['median_ms'])}</strong></div>"
        for label, klass, sample in (("База", "base", a), ("Вариант", "trial", b))
    )
    checks = "".join(
        f"<li>{e(check['name'])} · {check['rows']} → {check['candidate_rows']} строк · {'совпали' if check['result_match'] else 'различаются'}</li>"
        for check in write["verification"]
    )
    return f"""<article class="query"><div class="querytop"><div><div class="eyebrow">Запись</div><h3>{e(write['name'])}</h3><small>{write['statement_count']} SQL-команд · одна транзакция</small></div><div class="ratio">{ratio}<small>время варианта / базы</small></div></div>
{bars}<div class="detailrow"><span class="{verdict}">{status}</span><span>p95: {ms(a['p95_ms'])} → {ms(b['p95_ms'])}</span></div>
<p class="muted">{e(uncertainty(write))}</p><div class="numbers"><div><small>Число изменений</small><strong>{sum(write['baseline_changes'])} → {sum(write['candidate_changes'])}</strong></div><div><small>Занятое место · база</small><strong>{write['baseline_used_growth_bytes']/1024:+,.1f} КиБ</strong></div><div><small>Занятое место · вариант</small><strong>{write['candidate_used_growth_bytes']/1024:+,.1f} КиБ</strong></div></div>
<details><summary>Проверки после записи и замеры</summary><ul>{checks}</ul><small>Стабильность повторов: база — {'да' if write['baseline_stable'] else 'нет'}, вариант — {'да' if write['candidate_stable'] else 'нет'}; число изменений по командам — {'совпало' if write['changes_match'] else 'различается'}.</small><br><small>Базовые замеры: {e(', '.join(ms(x) for x in a['samples_ms']))}</small><br><small>Замеры варианта: {e(', '.join(ms(x) for x in b['samples_ms']))}</small></details></article>"""



def render_html(report):
    notices = []
    if report.get("complete") is False:
        notices.append("НЕПОЛНЫЙ ОТЧЁТ — не использовать для выбора или CI.")
    notices.extend(report.get("warnings", []))
    notices.extend(f"{s['name']}: {s['status']} {s.get('error', '')}" for s in report.get("candidate_statuses", []))
    if "preparation" in report:
        prep = report["preparation"]
        notices.append(f"Копирование: {prep['copy_ms']:.2f} мс; логический объём: {prep['logical_copy_bytes']:,} байт")
    notice_html = "".join(f"<p>{e(n)}</p>" for n in notices)
    cards = []
    for candidate in report["candidates"]:
        queries = []
        for query in candidate["queries"]:
            a, b = query["baseline"], query["candidate"]
            maximum = max(a["median_ms"], b["median_ms"], 1e-12)
            factor = query["speedup"]
            status = "Результаты совпали" if query["result_match"] else "Результаты различаются"
            verdict = "ok" if query["result_match"] else "bad"
            args = f"{query['rows']:,} строк · {'с учётом порядка' if query['ordered'] else 'без учёта порядка'}"
            bars = "".join(
                f"<div class='barrow'><span>{label}</span><div class='track'><div class='{klass}' style='width:{100 * sample['median_ms']/maximum:.4f}%'></div></div><strong>{ms(sample['median_ms'])}</strong></div>"
                for label, klass, sample in (("База", "base", a), ("Вариант", "trial", b))
            )
            queries.append(f"""<article class="query"><div class="querytop"><div><h3>{e(query['name'])}</h3><small>{e(args)}</small></div><div class="ratio">{f'{factor:.2f}×' if factor is not None else '—'}<small>ускорение по медиане</small></div></div>
{bars}<div class="detailrow"><span class="{verdict}">{status}</span><span>p95: {ms(a['p95_ms'])} → {ms(b['p95_ms'])}</span></div>
<p class="muted">{e(uncertainty(query))}</p><details><summary>Планы запросов и замеры</summary><div class="plans"><div><h4>База</h4>{render_plan(query.get('baseline_plan', []))}</div><div><h4>Вариант</h4>{render_plan(query.get('candidate_plan', []))}</div></div><small>Базовые замеры: {e(', '.join(ms(x) for x in a['samples_ms']))}</small><br><small>Замеры варианта: {e(', '.join(ms(x) for x in b['samples_ms']))}</small></details></article>""")
        drops = candidate.get("drop_indexes", [])
        indexes = "".join(f"<li><code>{e(index_name)}</code><small>Удалить</small></li>" for index_name in drops)
        for index in candidate["indexes"]:
            predicate = f" WHERE {e(index['where'])}" if "where" in index else ""
            indexes += f"<li><code>{e(index['name'])}</code><small>Добавить · {e(index['table'])} ({e(key_list(index))}){predicate}</small></li>"
        cards.append(f"""<section class="candidate"><div class="sectionhead"><div><div class="eyebrow">Набор индексов</div><h2>{e(candidate['name'])}</h2></div><div class="tag">+{len(candidate['indexes'])} / −{len(drops)}</div></div>
<div class="numbers"><div><small>Изменение занятого места</small><strong>{candidate['extra_used_bytes']/1024:+,.1f} КиБ</strong></div><div><small>Подготовка и анализ</small><strong>{ms(candidate['build_ms'])}</strong></div><div><small>Выделенный объём</small><strong>{candidate['candidate_size']['allocated_bytes']/1024:,.1f} КиБ</strong></div></div><ul class="indexes">{indexes}</ul>{''.join(queries)}{''.join(render_write(w) for w in candidate.get('writes', []))}</section>""")
    settings = report["settings"]
    gate = "совпали" if report["result_match"] else "различаются"
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"><title>Index Rehearsal · {e(report['database'])}</title><style>
:root{{color-scheme:dark;--muted:#949494;--line:#292929;--panel:#111;--ink:#fafafa;--green:#94d7ae}}*{{box-sizing:border-box}}body{{background:#090909;color:var(--ink);font:14px/1.5 system-ui,sans-serif;margin:0}}header{{height:64px;border-bottom:1px solid var(--line);display:flex;align-items:center;justify-content:space-between;padding:0 max(24px,calc((100% - 1100px)/2));gap:15px}}header strong{{font-size:18px;letter-spacing:-.04em}}main{{max-width:1148px;margin:0 auto;padding:40px 24px}}.hero,.sectionhead,.querytop,.detailrow{{display:flex;justify-content:space-between;align-items:center;gap:12px}}.eyebrow{{font:11px system-ui;letter-spacing:.14em;text-transform:uppercase;color:var(--muted);font-weight:600}}h1{{font-size:clamp(28px,4vw,42px);letter-spacing:-.06em;line-height:1.1;margin:8px 0}}h2{{font-size:22px;letter-spacing:-.04em;margin:6px 0}}h3{{font-size:16px;margin:0 0 5px}}h4{{margin:0 0 10px}}small,.muted{{color:var(--muted);font-size:12px}}.tag{{border:1px solid var(--line);border-radius:30px;padding:6px 12px;white-space:nowrap}}.ok,.trial{{color:var(--green)}}.bad{{color:#f19c9c}}.candidate{{margin:30px 0;border:1px solid var(--line);border-radius:14px;padding:22px;background:var(--panel)}}.numbers{{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin:18px 0}}.numbers>div{{border:1px solid var(--line);padding:14px;border-radius:8px}}.numbers strong{{display:block;font-size:23px;letter-spacing:-.04em;font-variant-numeric:tabular-nums}}ul.indexes{{list-style:none;padding:0;margin:0 0 24px}}.indexes li{{display:flex;flex-wrap:wrap;gap:12px;align-items:center;padding:8px 0;border-bottom:1px solid var(--line)}}code,.indexes small{{overflow-wrap:anywhere}}.query{{padding:20px 0;border-top:1px solid var(--line)}}.query:last-child{{padding-bottom:0}}.ratio{{font-size:25px;font-weight:650;text-align:right;letter-spacing:-.045em}}.ratio small{{display:block;font-size:11px;font-weight:400;letter-spacing:0}}.barrow{{display:grid;grid-template-columns:80px 1fr 100px;gap:12px;align-items:center;margin:11px 0;font-size:12px}}.barrow strong{{text-align:right;font-variant-numeric:tabular-nums}}.track{{height:12px;border-radius:3px;background:#202020;overflow:hidden}}.track div{{height:100%;border-radius:3px}}.base{{background:#8a8a8a}}.trial{{background:var(--green)}}.detailrow{{font-size:12px;color:var(--muted);margin:14px 0}}details{{border-top:1px solid var(--line);padding-top:12px}}summary{{cursor:pointer;font-size:13px}}.plans{{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin:14px 0}}.plan{{list-style:none;padding:0;overflow-wrap:anywhere;font:12px ui-monospace,monospace}}.plan li{{padding:8px;background:#090909;border-bottom:1px solid var(--line)}}.plan span{{color:var(--muted);display:block;font-size:10px}}footer{{color:var(--muted);font-size:12px}}@media(max-width:650px){{main{{padding:20px 15px}}header{{padding:0 15px}}.hero{{align-items:flex-start;flex-direction:column}}.numbers{{grid-template-columns:1fr}}.plans{{grid-template-columns:1fr}}.candidate{{padding:16px}}.barrow{{grid-template-columns:65px 1fr 75px;gap:7px}}}}
</style></head><body><header><strong>▥ indexrehearsal</strong><span class="eyebrow">Измерения SQLite</span></header><main><div class="hero"><div><div class="eyebrow">Результаты проверки</div><h1>{e(report['database'])}</h1><div class="muted">SQLite {e(report['sqlite_version'])} · {settings['runs']} замеров · {settings['warmup']} прогрева · ANALYZE {'включён' if settings['analyze'] else 'выключен'}</div></div><div class="tag {'ok' if report['result_match'] else 'bad'}">Результаты: {gate}</div></div>{notice_html}{''.join(cards)}<footer>Локальные измерения. Режим чтения: {e(settings.get('read_mode', 'warm'))}; запись — на восстановленных копиях, с фиксацией транзакции. Изменение размера включает статистику и другие страницы. Параллельная нагрузка не измеряется.</footer></main></body></html>"""
