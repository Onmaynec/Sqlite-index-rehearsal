from .render import e, ms


def signed(value):
    return "н/д" if value is None else f"{value:+.1f}%"


def relative(value):
    return "н/д" if value is None else f"{value:.3f}×"


def verdict(result):
    return {"passed": "Проверка пройдена", "failed": "Проверка не пройдена",
            "incomparable": "Недостаточно сопоставимых данных"}[result["gate_status"]]


CROSS_RESULT_LABELS = {
    "matched": "Защищённые отпечатки совпали",
    "counts_only": "Счётчики совпали; содержимое не проверено",
    "unknown": "Недостаточно данных для межзапусковой проверки",
    "mismatch": "Результаты между запусками различаются",
}


def compare_text(result):
    lines = [
        f"SQLite {result['before']['sqlite_version']} → {result['after']['sqlite_version']}",
        f"Пороги: {result['threshold_pct']:g}% и {result['threshold_ms']:g} мс",
        f"{verdict(result)}; общих измерений: {len(result['items'])}; превышений порога: {result['threshold_exceeded_count']}",
    ]
    for key in ("relative", "p95", "p99"):
        limit = result.get(key + "_threshold_pct")
        if limit is not None:
            lines.append(f"Порог {key}: {limit:g}%")
    for warning in result["warnings"]:
        lines.append(f"  {'Ограничение' if warning['blocking'] else 'Примечание'}: {warning['message']}")
    if not result["checks_match"]:
        lines.append("  Проверка результатов внутри отчётов или между запусками не пройдена.")
    if result["allow_incomparable"] and not result["comparable"] and result["gate_enabled"]:
        lines.append("  Проверка принудительно разрешена при несопоставимых данных.")
    for item in result["items"]:
        label = "Чтение" if item["kind"] == "queries" else "Запись"
        status = " · превышение порога" if item["threshold_exceeded"] else ""
        lines.append(f"\n{item['candidate']} / {label} / {item['name']}{status}")
        lines.append(f"  Медиана варианта: {ms(item['candidate_before_ms'])} → {ms(item['candidate_after_ms'])} ({signed(item['change_pct'])})")
        lines.append(f"  Медиана базы: {ms(item['baseline_before_ms'])} → {ms(item['baseline_after_ms'])}")
        lines.append(f"  p95 варианта: {ms(item['p95_before_ms'])} → {ms(item['p95_after_ms'])}")
        lines.append(f"  Время варианта / базы: {relative(item['relative_before'])} → {relative(item['relative_after'])} ({signed(item['relative_change_pct'])})")
        if item.get("p99_before_ms") is not None and item.get("p99_after_ms") is not None:
            lines.append(f"  p99 варианта: {ms(item['p99_before_ms'])} → {ms(item['p99_after_ms'])}")
        if item.get("regression_metrics"):
            lines.append("  Превышены: " + ", ".join(item["regression_metrics"]))
        lines.append("  Межзапусковая проверка: " + CROSS_RESULT_LABELS[item["cross_result_status"]])
        if item.get("baseline_plan_changed") or item.get("candidate_plan_changed"):
            lines.append("  План запроса изменился.")
    for item in result["storage"]:
        lines.append(f"  Место · {item['candidate']}: {item['extra_used_before_bytes']:+,} → {item['extra_used_after_bytes']:+,} байт (изменение {item['delta_bytes']:+,})")
    for item in result["differences"]:
        lines.append(f"  {'Добавлено' if item['status'] == 'added' else 'Удалено'}: {item['candidate']} / {item['name']}")
    return "\n".join(lines)


def plan_details(item):
    sections = []
    for key, title in (("baseline_plan", "План базы"), ("candidate_plan", "План варианта")):
        if not item.get(key + "_changed"):
            continue
        before = "".join(f"<li>{e(line)}</li>" for line in item[key + "_before"])
        after = "".join(f"<li>{e(line)}</li>" for line in item[key + "_after"])
        sections.append(f"<details><summary>{title} изменился</summary><div class='plans'><div><h4>До</h4><ul>{before}</ul></div><div><h4>После</h4><ul>{after}</ul></div></div></details>")
    return "".join(sections)


def compare_html(result):
    warnings = "".join(
        f"<li><strong>{'Ограничение' if w['blocking'] else 'Примечание'}:</strong> {e(w['message'])}</li>"
        for w in result["warnings"]
    )
    if not result["checks_match"]:
        warnings += "<li>Проверка результатов внутри отчётов или между запусками не пройдена.</li>"
    if result["allow_incomparable"] and not result["comparable"] and result["gate_enabled"]:
        warnings += "<li>Проверка принудительно разрешена при несопоставимых данных.</li>"
    rows = []
    for item in result["items"]:
        status = "bad" if item["threshold_exceeded"] else "muted"
        badge = "<span class='bad'>Порог превышен</span>" if item["threshold_exceeded"] else "<span class='muted'>В пределах порога</span>"
        label = "Чтение" if item["kind"] == "queries" else "Запись"
        rows.append(f"""<article><header><div><small>{e(item['candidate'])} / {label}</small><h3>{e(item['name'])}</h3></div>{badge}</header>
<div class="metrics"><div><small>Медиана варианта</small><strong>{ms(item['candidate_before_ms'])} → {ms(item['candidate_after_ms'])}</strong><span class="{status}">{signed(item['change_pct'])}</span></div>
<div><small>Медиана базы</small><strong>{ms(item['baseline_before_ms'])} → {ms(item['baseline_after_ms'])}</strong></div>
<div><small>Вариант / база</small><strong>{relative(item['relative_before'])} → {relative(item['relative_after'])}</strong><span>{signed(item['relative_change_pct'])}</span></div></div>
<p class="muted">p95 варианта: {ms(item['p95_before_ms'])} → {ms(item['p95_after_ms'])}</p>
<p class="muted">Межзапусковая проверка: {e(CROSS_RESULT_LABELS[item['cross_result_status']])}</p>{plan_details(item)}</article>""")
    storage = "".join(
        f"<li>{e(item['candidate'])}: {item['extra_used_before_bytes']:+,} → {item['extra_used_after_bytes']:+,} байт (изменение {item['delta_bytes']:+,})</li>"
        for item in result["storage"]
    )
    storage_section = f"<section class='summary'><h2>Дополнительное занятое место</h2><ul>{storage}</ul></section>" if storage else ""
    differences = "".join(f"<li>{'Добавлено' if d['status'] == 'added' else 'Удалено'}: {e(d['candidate'])} / {e(d['name'])}</li>" for d in result["differences"])
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"><title>Index Rehearsal · сравнение</title>
<style>:root{{color-scheme:dark}}*{{box-sizing:border-box}}body{{margin:0;background:#090909;color:#fafafa;font:14px/1.55 system-ui,sans-serif}}main{{max-width:1050px;margin:auto;padding:32px 20px}}h1{{font-size:clamp(25px,5vw,40px);letter-spacing:-.04em;margin:8px 0}}h2{{font-size:21px}}h3{{font-size:18px;margin:3px 0;overflow-wrap:anywhere}}h4{{margin:0}}small,.muted{{color:#aaa}}.bad{{color:#ffa8a8}}.passed{{color:#94d7ae}}.failed,.incomparable{{color:#ffa8a8}}.summary,article{{background:#111;border:1px solid #292929;border-radius:12px;padding:18px;margin:14px 0}}.summary strong{{font-size:22px}}header{{display:flex;justify-content:space-between;align-items:center;gap:12px}}.metrics,.plans{{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;margin-top:15px}}.plans{{grid-template-columns:1fr 1fr}}.metrics>div{{border:1px solid #292929;padding:12px;border-radius:8px}}.metrics strong,.metrics span{{display:block;overflow-wrap:anywhere}}.metrics strong{{font-variant-numeric:tabular-nums;margin:6px 0}}details{{border-top:1px solid #292929;padding-top:8px}}li{{overflow-wrap:anywhere}}@media(max-width:650px){{.metrics,.plans{{grid-template-columns:1fr}}header{{align-items:flex-start;flex-direction:column}}}}</style></head><body><main>
<small>INDEX REHEARSAL / СРАВНЕНИЕ</small><h1>Сравнение отчётов</h1><p class="muted">SQLite {e(result['before']['sqlite_version'])} → {e(result['after']['sqlite_version'])}</p>
<section class="summary"><strong class="{e(result['gate_status'])}">{e(verdict(result))}</strong><p>Общих измерений: {len(result['items'])} · превышений порога: {result['threshold_exceeded_count']} · пороги: {result['threshold_pct']:g}% и {result['threshold_ms']:g} мс</p><ul>{warnings}</ul></section>
{''.join(rows)}{storage_section}<ul>{differences}</ul><footer class="muted">Пороговая проверка медиан не является статистическим тестом. Учитывайте разброс, оборудование и условия измерения.</footer></main></body></html>"""
