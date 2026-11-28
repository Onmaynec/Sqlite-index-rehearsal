from .rank import GROUPS, LABELS, METRICS
from .render import e


STATUS = {"frontier": "На границе Парето", "dominated": "Есть более выгодный вариант", "excluded": "Исключён"}
METRIC_LABELS = {"median": "Медиана", "p95": "p95"}
NOTE = ("Отношения времени усреднены с равным весом каждого сценария, без учёта частоты вызовов. "
        "Граница Парето строится по средним отношениям медиан чтения и записи и изменению занятого места. "
        "p95 и худшие изменения показаны отдельно; различия могут быть следствием шума измерений.")


def plain(value):
    return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in str(value))


def pct(value):
    return "—" if value is None else f"{value:+.2f}%"


def size(value):
    return "—" if value is None else f"{value:+,d} Б".replace(",", " ")


def ms(value):
    return f"{value:.6g}"


def limits(report):
    c = report["constraints"]
    return (f"Занятое место: {size(c['max_extra_bytes']) if c['max_extra_bytes'] is not None else 'без предела'} · "
            f"Худшая медиана чтения: {pct(c['max_read_slowdown_pct']) if c['max_read_slowdown_pct'] is not None else 'без предела'} · "
            f"Худшая медиана записи: {pct(c['max_write_slowdown_pct']) if c['max_write_slowdown_pct'] is not None else 'без предела'}")


def reason_text(item):
    parts = [item["message"]]
    if "name" in item:
        parts.append(plain(item["name"]))
    if "names" in item:
        parts.append(", ".join(map(plain, item["names"])))
    if "metric" in item:
        parts.append(METRIC_LABELS[item["metric"]])
    if "limit" in item:
        fmt = size if item["code"] == "size_limit" else pct
        parts.append((fmt(item["value"]) + " при пределе " if "value" in item else "предел ") + fmt(item["limit"]))
    return " · ".join(parts)


def group_summary(group, metric):
    item = group[metric]
    if item is None:
        return "нет полного измерения"
    return (f"в среднем {pct(item['mean_change_pct'])}; худшее: "
            f"{pct(item['worst_change_pct'])} ({plain(item['worst_name'])})")


def rank_text(report):
    lines = [f"Выбор варианта · {plain(report['database'])} · SQLite {plain(report['sqlite_version'])}",
             limits(report), f"Допущено: {report['eligible_count']} из {len(report['variants'])}",
             "Граница Парето: " + (", ".join(map(plain, report["frontier"])) or "нет допущенных вариантов")]
    lines.extend(report["warnings"])
    for variant in report["variants"]:
        lines.extend(("", f"{plain(variant['name'])} · {STATUS[variant['status']]} · {size(variant['extra_used_bytes'])}"))
        for item in variant["reasons"]:
            lines.append("  Исключение: " + reason_text(item))
        if variant["dominated_by"]:
            lines.append("  Доминируют: " + ", ".join(map(plain, variant["dominated_by"])))
        for kind in GROUPS:
            group = variant[kind]
            lines.append(f"  {LABELS[kind]}: {group['count']} сценариев")
            for metric in METRICS:
                lines.append(f"    {METRIC_LABELS[metric]}: {group_summary(group, metric)}")
            for row in group["items"]:
                values = " · ".join(f"{METRIC_LABELS[metric]} {ms(row[metric]['baseline_ms'])} → "
                                    f"{ms(row[metric]['candidate_ms'])} мс ({pct(row[metric]['change_pct'])})"
                                    for metric in METRICS)
                lines.append(f"    {plain(row['name'])}: {values}")
    lines.extend(("", NOTE))
    return "\n".join(lines)


def rank_html(report):
    cards = []
    overview = []
    for variant in report["variants"]:
        reasons = "".join(f"<li>{e(reason_text(r))}</li>" for r in variant["reasons"])
        why = f"<ul>{reasons}</ul>" if reasons else ""
        if variant["dominated_by"]:
            why += "<p>Доминируют: " + e(", ".join(variant["dominated_by"])) + "</p>"
        overview_cells = []
        for kind in GROUPS:
            group = variant[kind]
            for metric in METRICS:
                summary = group[metric]
                overview_cells.append(f"<td>{pct(summary['mean_change_pct'] if summary else None)}</td>")
        overview.append(f"<tr><th scope='row'>{e(variant['name'])}</th><td class='{variant['status']}'>"
                        f"{STATUS[variant['status']]}</td>{''.join(overview_cells)}"
                        f"<td>{size(variant['extra_used_bytes'])}</td></tr>")
        groups = []
        for kind in GROUPS:
            group = variant[kind]
            rows = []
            for row in group["items"]:
                cells = "".join(
                    f"<td>{ms(row[metric]['baseline_ms'])} → {ms(row[metric]['candidate_ms'])}</td>"
                    f"<td>{pct(row[metric]['change_pct'])}</td>" for metric in METRICS)
                rows.append(f"<tr><th scope='row'>{e(row['name'])}</th>{cells}<td>{'Да' if row['result_match'] else 'Нет'}</td></tr>")
            table = ("<div class='scroll'><table><thead><tr><th>Сценарий</th><th>Медиана, мс</th><th>Δ</th>"
                     "<th>p95, мс</th><th>Δ</th><th>Совпадение</th></tr></thead><tbody>"
                     + "".join(rows) + "</tbody></table></div>") if rows else "<p>Нет сценариев.</p>"
            groups.append(f"<h3>{LABELS[kind]} · {group['count']}</h3>"
                          f"<p>Медиана: {e(group_summary(group, 'median'))}<br>"
                          f"p95: {e(group_summary(group, 'p95'))}</p>{table}")
        cards.append(f"<article><h2>{e(variant['name'])}</h2><p><span class='{variant['status']}'>"
                     f"{STATUS[variant['status']]}</span> · {size(variant['extra_used_bytes'])}</p>"
                     f"{why}{''.join(groups)}</article>")
    frontier = "".join(f"<li>{e(name)}</li>" for name in report["frontier"])
    warnings = "".join(f"<p class='excluded'>{e(warning)}</p>" for warning in report["warnings"])
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"><title>Index Rehearsal · выбор варианта</title>
<style>:root{{color-scheme:dark}}*{{box-sizing:border-box}}body{{margin:0;background:#090909;color:#fafafa;font:14px/1.55 system-ui,sans-serif}}main{{max-width:1100px;margin:auto;padding:32px 20px}}h1{{font-size:clamp(25px,5vw,40px);margin:8px 0;letter-spacing:-.04em}}h2{{font-size:20px;margin:0 0 8px}}h3{{margin-bottom:6px}}p,small,footer{{color:#bbb}}article,section{{background:#111;border:1px solid #292929;border-radius:12px;padding:18px;margin:14px 0;overflow-wrap:anywhere}}.frontier{{color:#8ee2ae}}.excluded{{color:#ffad9e}}.dominated{{color:#e3c697}}.scroll{{overflow-x:auto}}table{{width:100%;border-collapse:collapse;text-align:left;font-variant-numeric:tabular-nums}}th,td{{padding:9px;border-bottom:1px solid #292929}}td{{white-space:nowrap}}th{{font-weight:500}}@media(max-width:600px){{main{{padding:16px 12px}}article,section{{padding:12px}}}}</style></head><body><main>
<small>INDEX REHEARSAL / ВЫБОР ВАРИАНТА</small><h1>{e(report['database'])}</h1><p>SQLite {e(report['sqlite_version'])} · сохранённые измерения</p>
<section><h2>Граница Парето</h2><p>Допущено: {report['eligible_count']} из {len(report['variants'])}</p><p>{e(limits(report))}</p>{'<ul>' + frontier + '</ul>' if frontier else '<p>Нет допущенных вариантов.</p>'}{warnings}</section>
<section><h2>Сводка вариантов</h2><p>Среднее изменение времени относительно собственной базовой стороны.</p><div class='scroll'><table><thead><tr><th>Вариант</th><th>Статус</th><th>Чтение, медиана</th><th>Чтение, p95</th><th>Запись, медиана</th><th>Запись, p95</th><th>Место</th></tr></thead><tbody>{''.join(overview)}</tbody></table></div></section>
{''.join(cards)}<footer>{NOTE}</footer></main></body></html>"""
