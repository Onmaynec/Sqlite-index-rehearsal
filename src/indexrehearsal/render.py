import html
import json


def text(report):
    lines = [f"indexrehearsal | {report['database']} | SQLite {report['sqlite_version']}", ""]
    for candidate in report["candidates"]:
        lines.append(f"{candidate['name']}  (+{candidate['extra_used_bytes']:,} used bytes, build {candidate['build_ms']:.2f} ms)")
        for query in candidate["queries"]:
            old, new = query["baseline"]["median_ms"], query["candidate"]["median_ms"]
            factor = query["speedup"]
            ratio = f"{factor:.2f}x" if factor is not None else "n/a"
            result = "match" if query["result_match"] else "MISMATCH"
            lines.append(f"  {query['name']}: {old:.3f} -> {new:.3f} ms ({ratio}) | {result}")
            for label, plan in (("before", query["baseline_plan"]), ("after", query["candidate_plan"])):
                for item in plan:
                    lines.append(f"    {label}: {item['detail']}")
        lines.append("")
    lines.append("Result verification: " + ("PASS" if report["result_match"] else "FAIL"))
    return "\n".join(lines)


def e(value):
    return html.escape(str(value), quote=True)


def ms(value):
    return f"{value:.3f} ms"


def render_plan(items):
    return "<ol class='plan'>" + "".join(
        f"<li><span>{e(item['id'])} ← {e(item['parent'])}</span> {e(item['detail'])}</li>" for item in items
    ) + "</ol>"


def render_html(report):
    cards = []
    for candidate in report["candidates"]:
        queries = []
        for query in candidate["queries"]:
            a, b = query["baseline"], query["candidate"]
            maximum = max(a["median_ms"], b["median_ms"], 1e-12)
            factor = query["speedup"]
            status = "Same result" if query["result_match"] else "Result mismatch"
            verdict = "ok" if query["result_match"] else "bad"
            args = f"{query['rows']:,} rows · {'ordered' if query['ordered'] else 'unordered'} verification"
            bars = "".join(
                f"<div class='barrow'><span>{label}</span><div class='track'><div class='{klass}' style='width:{100 * sample['median_ms']/maximum:.4f}%'></div></div><strong>{ms(sample['median_ms'])}</strong></div>"
                for label, klass, sample in (("Baseline", "base", a), ("Candidate", "trial", b))
            )
            queries.append(f"""<article class="query"><div class="querytop"><div><h3>{e(query['name'])}</h3><small>{e(args)}</small></div><div class="ratio">{f'{factor:.2f}×' if factor is not None else '—'}<small>median speedup</small></div></div>
{bars}<div class="detailrow"><span class="{verdict}">{status}</span><span>p95: {ms(a['p95_ms'])} → {ms(b['p95_ms'])}</span></div>
<details><summary>Query plans and samples</summary><div class="plans"><div><h4>Baseline</h4>{render_plan(query['baseline_plan'])}</div><div><h4>Candidate</h4>{render_plan(query['candidate_plan'])}</div></div><small>Baseline samples: {e(', '.join(ms(x) for x in a['samples_ms']))}</small><br><small>Candidate samples: {e(', '.join(ms(x) for x in b['samples_ms']))}</small></details></article>""")
        indexes = "".join(f"<li><code>{e(i['name'])}</code><small>{e(i['table'])} ({e(', '.join(i['columns']))})</small></li>" for i in candidate["indexes"])
        cards.append(f"""<section class="candidate"><div class="sectionhead"><div><div class="eyebrow">Index set</div><h2>{e(candidate['name'])}</h2></div><div class="tag">{len(candidate['indexes'])} index(es)</div></div>
<div class="numbers"><div><small>Extra used pages</small><strong>{candidate['extra_used_bytes']/1024:+,.1f} KiB</strong></div><div><small>Build & analyze</small><strong>{ms(candidate['build_ms'])}</strong></div><div><small>Allocated size</small><strong>{candidate['candidate_size']['allocated_bytes']/1024:,.1f} KiB</strong></div></div><ul class="indexes">{indexes}</ul>{''.join(queries)}</section>""")
    settings = report["settings"]
    gate = "PASS" if report["result_match"] else "FAIL"
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"><title>Index Rehearsal · {e(report['database'])}</title><style>
:root{{color-scheme:dark;--muted:#949494;--line:#292929;--panel:#111;--ink:#fafafa;--green:#94d7ae}}*{{box-sizing:border-box}}body{{background:#090909;color:var(--ink);font:14px/1.5 system-ui,sans-serif;margin:0}}header{{height:64px;border-bottom:1px solid var(--line);display:flex;align-items:center;justify-content:space-between;padding:0 max(24px,calc((100% - 1100px)/2));gap:15px}}header strong{{font-size:18px;letter-spacing:-.04em}}main{{max-width:1148px;margin:0 auto;padding:40px 24px}}.hero,.sectionhead,.querytop,.detailrow{{display:flex;justify-content:space-between;align-items:center;gap:12px}}.eyebrow{{font:11px system-ui;letter-spacing:.14em;text-transform:uppercase;color:var(--muted);font-weight:600}}h1{{font-size:clamp(28px,4vw,42px);letter-spacing:-.06em;line-height:1.1;margin:8px 0}}h2{{font-size:22px;letter-spacing:-.04em;margin:6px 0}}h3{{font-size:16px;margin:0 0 5px}}h4{{margin:0 0 10px}}small,.muted{{color:var(--muted);font-size:12px}}.tag{{border:1px solid var(--line);border-radius:30px;padding:6px 12px;white-space:nowrap}}.ok,.trial{{color:var(--green)}}.bad{{color:#f19c9c}}.candidate{{margin:30px 0;border:1px solid var(--line);border-radius:14px;padding:22px;background:var(--panel)}}.numbers{{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin:18px 0}}.numbers>div{{border:1px solid var(--line);padding:14px;border-radius:8px}}.numbers strong{{display:block;font-size:23px;letter-spacing:-.04em;font-variant-numeric:tabular-nums}}ul.indexes{{list-style:none;padding:0;margin:0 0 24px}}.indexes li{{display:flex;gap:12px;align-items:center;padding:8px 0;border-bottom:1px solid var(--line)}}code{{overflow-wrap:anywhere}}.query{{padding:20px 0;border-top:1px solid var(--line)}}.query:last-child{{padding-bottom:0}}.ratio{{font-size:25px;font-weight:650;text-align:right;letter-spacing:-.045em}}.ratio small{{display:block;font-size:11px;font-weight:400;letter-spacing:0}}.barrow{{display:grid;grid-template-columns:80px 1fr 100px;gap:12px;align-items:center;margin:11px 0;font-size:12px}}.barrow strong{{text-align:right;font-variant-numeric:tabular-nums}}.track{{height:12px;border-radius:3px;background:#202020;overflow:hidden}}.track div{{height:100%;border-radius:3px}}.base{{background:#8a8a8a}}.trial{{background:var(--green)}}.detailrow{{font-size:12px;color:var(--muted);margin:14px 0}}details{{border-top:1px solid var(--line);padding-top:12px}}summary{{cursor:pointer;font-size:13px}}.plans{{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin:14px 0}}.plan{{list-style:none;padding:0;overflow-wrap:anywhere;font:12px ui-monospace,monospace}}.plan li{{padding:8px;background:#090909;border-bottom:1px solid var(--line)}}.plan span{{color:var(--muted);display:block;font-size:10px}}footer{{color:var(--muted);font-size:12px}}@media(max-width:650px){{main{{padding:20px 15px}}header{{padding:0 15px}}.hero{{align-items:flex-start;flex-direction:column}}.numbers{{grid-template-columns:1fr}}.plans{{grid-template-columns:1fr}}.candidate{{padding:16px}}.barrow{{grid-template-columns:65px 1fr 75px;gap:7px}}}}
</style></head><body><header><strong>▥ indexrehearsal</strong><span class="eyebrow">SQLite performance lab</span></header><main><div class="hero"><div><div class="eyebrow">Rehearsal result</div><h1>{e(report['database'])}</h1><div class="muted">SQLite {e(report['sqlite_version'])} · {settings['runs']} timed runs · {settings['warmup']} warmups · ANALYZE {'on' if settings['analyze'] else 'off'}</div></div><div class="tag {'ok' if report['result_match'] else 'bad'}">Result check: {gate}</div></div>{''.join(cards)}<footer>Warm-cache local measurements. Compare medians, query plans and result checks together. Page growth includes statistics and other allocated pages. Timing does not measure write overhead or production concurrency.</footer></main></body></html>"""
