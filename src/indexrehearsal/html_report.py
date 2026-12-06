"""One offline HTML shell for all reports. Only fixed code may run."""
import base64
import hashlib
import html


def e(value: object) -> str:
    return html.escape(str(value), quote=True)


CSS = """
:root{color-scheme:dark;--bg:#090b10;--panel:#131720;--line:#29303e;--ink:#f3f5f8;--muted:#a9b2c2;--green:#97ddb2;--accent:#9bcaff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.6 system-ui,sans-serif}
main{max-width:1180px;margin:auto;padding:32px 24px}body>header{border-bottom:1px solid var(--line);padding:16px max(24px,calc((100% - 1132px)/2));display:flex;align-items:center;justify-content:space-between;gap:12px}
h1{font-size:clamp(26px,5vw,42px);line-height:1.15;letter-spacing:-.04em;margin:8px 0}h2{font-size:21px;margin:0 0 8px}h3{font-size:17px;margin:8px 0}h4{margin:0 0 8px}
small,p,footer,.muted,.eyebrow{color:var(--muted)}p{margin:8px 0 14px}footer{margin-top:24px;font-size:12px}.eyebrow{font-size:11px;font-weight:600;text-transform:uppercase;letter-spacing:.12em}
section,article{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:18px;margin:14px 0;overflow-wrap:anywhere}
.query{border:0;border-top:1px solid var(--line);border-radius:0;padding:16px 0 0;margin-top:16px;background:transparent}
.scroll{overflow-x:auto}table{width:100%;border-collapse:collapse;text-align:left;font-variant-numeric:tabular-nums}th,td{padding:10px;border-bottom:1px solid var(--line);vertical-align:top}th{color:var(--muted);font-weight:600}
.metrics,.numbers,.plans{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin:14px 0}.plans{grid-template-columns:1fr 1fr}
.metrics>div,.numbers>div,.plans>div{border:1px solid var(--line);border-radius:8px;padding:12px;min-width:0}
.metrics strong,.metrics span,.numbers strong,.ratio small{display:block;overflow-wrap:anywhere}.metrics strong,.numbers strong{font-size:18px;font-variant-numeric:tabular-nums}.ratio{font-size:24px;text-align:right;font-weight:650}.ratio small{font-size:11px;font-weight:400}
.hero,.sectionhead,.querytop,.detailrow,article>header{display:flex;align-items:center;justify-content:space-between;gap:12px}.tag{border:1px solid var(--line);border-radius:24px;padding:6px 12px}.ok,.passed,.frontier{color:var(--green)}.bad,.failed,.incomparable,.excluded{color:#ffa8a8}.dominated,.note{color:#f3cb8b}
ul.indexes{list-style:none;padding:0}.indexes li{display:flex;flex-wrap:wrap;gap:12px;padding:8px 0;border-bottom:1px solid var(--line)}
.barrow{display:grid;grid-template-columns:72px minmax(0,1fr) 100px;gap:10px;align-items:center;margin:10px 0}.barrow strong{text-align:right;font-size:12px}.track{height:12px;background:#252b37;border-radius:4px;overflow:hidden}.track div{height:100%;border-radius:4px}.base{background:#8893a3}.trial{background:var(--green)}
details{border-top:1px solid var(--line);padding-top:10px;margin-top:10px}summary{cursor:pointer}code,.plan{font:12px ui-monospace,monospace;overflow-wrap:anywhere}.plan{padding:0;list-style:none}.plan li{padding:8px;background:var(--bg);border-bottom:1px solid var(--line)}.plan span{display:block;color:var(--muted);font-size:10px}
.report-tools{position:sticky;top:0;z-index:2;background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:12px;margin:16px 0;display:flex;flex-wrap:wrap;gap:12px;align-items:end}
.report-tools label{display:flex;flex-direction:column;gap:4px;flex:1;min-width:155px;color:var(--muted)}input,select{background:var(--panel);border:1px solid var(--line);color:var(--ink);padding:9px;border-radius:6px;font:inherit;width:100%}input:focus,select:focus,summary:focus{outline:2px solid var(--accent)}
[hidden]{display:none!important}.report-tools output{min-width:125px;color:var(--muted);font-size:12px}a{color:var(--accent)}
@media(max-width:650px){main{padding:18px 12px}body>header{padding:12px}.metrics,.numbers,.plans{grid-template-columns:1fr}section,article{padding:12px}.hero,.sectionhead,.querytop,article>header{align-items:flex-start;flex-direction:column}.ratio{text-align:left}.barrow{grid-template-columns:60px minmax(0,1fr) 80px}.report-tools{position:static}}
@media print{ :root{color-scheme:light;--bg:#fff;--panel:#fff;--ink:#111;--muted:#555;--line:#ddd;--green:#175a2b}.report-tools{display:none!important}section,article{break-inside:avoid} }
""".strip()

# User-derived information is never interpolated into this script. It only
# reads inert text/attributes and changes hidden/order of existing nodes.
SCRIPT = """
(() => {
  const panel = document.querySelector('[data-report-tools]');
  const lists = Array.from(document.querySelectorAll('[data-report-list]')).map(list => ({
    list, items: Array.from(list.children).filter(el => el.hasAttribute('data-report-item'))
  })).filter(group => group.items.length);
  if (!panel || !lists.length) return;
  const search = panel.querySelector('input'), order = panel.querySelector('[data-sort]');
  const status = panel.querySelector('[data-filter]'), count = panel.querySelector('output');
  const statuses = [...new Set(lists.flatMap(g => g.items.map(el => el.dataset.status).filter(Boolean)))].sort();
  for (const value of statuses) {
    const option = document.createElement('option');
    option.value = value; option.textContent = value; status.append(option);
  }
  status.closest('label').hidden = !statuses.length;
  const numeric = lists.some(g => g.items.some(el => el.dataset.number !== undefined && el.dataset.number !== ''));
  for (const option of order.options) if (option.value.startsWith('number')) option.hidden = !numeric;
  panel.hidden = false;
  const collator = new Intl.Collator('ru', {numeric:true, sensitivity:'base'});
  const name = el => el.dataset.name || el.textContent.trim();
  function update() {
    const term = search.value.toLocaleLowerCase(), mode = order.value, filter = status.value;
    let visible = 0, total = 0;
    for (const group of lists) {
      const arranged = group.items.slice();
      if (mode === 'az' || mode === 'za') arranged.sort((a,b) => (mode === 'az' ? 1 : -1)*collator.compare(name(a),name(b)));
      if (mode.startsWith('number')) arranged.sort((a,b) => {
        const x = a.dataset.number, y = b.dataset.number;
        if (x === undefined || x === '' || !Number.isFinite(Number(x))) return y === undefined || y === '' ? 0 : 1;
        if (y === undefined || y === '' || !Number.isFinite(Number(y))) return -1;
        return (mode === 'numberAsc' ? 1 : -1)*(Number(x)-Number(y));
      });
      for (const item of arranged) {
        total++;
        item.hidden = !item.textContent.toLocaleLowerCase().includes(term) || !!filter && item.dataset.status !== filter;
        if (!item.hidden) visible++;
        group.list.append(item);
      }
    }
    count.textContent = 'Показано ' + visible + ' из ' + total;
  }
  search.addEventListener('input', update);
  order.addEventListener('change', update);
  status.addEventListener('change', update);
  update();
})();
""".strip()
SCRIPT_HASH = base64.b64encode(hashlib.sha256(SCRIPT.encode("utf-8")).digest()).decode("ascii")
CSP = f"default-src 'none'; script-src 'sha256-{SCRIPT_HASH}'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; connect-src 'none'; object-src 'none'"

TOOLS = """<div class="report-tools" data-report-tools hidden>
<label>Поиск по отчёту<input type="search" placeholder="Имя, запрос, индекс…" aria-label="Поиск по отчёту"></label>
<label>Статус<select data-filter><option value="">Все статусы</option></select></label>
<label>Сортировка<select data-sort><option value="original">Исходный порядок</option><option value="az">Имя: А–Я</option><option value="za">Имя: Я–А</option><option value="numberAsc">Показатель: по возрастанию</option><option value="numberDesc">Показатель: по убыванию</option></select></label><output aria-live="polite"></output></div>"""


def attrs(name: object, *, status: object = "", number: object = "") -> str:
    return f'data-report-item data-name="{e(name)}" data-status="{e(status)}" data-number="{e(number if number is not None else "")}"'


def document(title: str, body: str) -> str:
    """Body must be trusted markup with every dynamic field escaped."""
    return (f'<!doctype html><html lang="ru"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<meta http-equiv="Content-Security-Policy" content="{CSP}">'
            f'<title>Index Rehearsal · {e(title)}</title><style>{CSS}</style></head>'
            f'<body><header><strong>▥ Index Rehearsal</strong><span class="eyebrow">{e(title)}</span></header>'
            f'<main>{TOOLS}{body}</main><script type="text/javascript">{SCRIPT}</script></body></html>')
