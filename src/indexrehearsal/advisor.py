"""Conservative SQL hints; SQLite remains the authority on usable indexes.

No user SQL is executed by this module. Unsupported/ambiguous constructs fall
back to the columns observed by the SQLite authorizer.
"""
import json
import re
from collections import defaultdict

from .engine import ident, deadline
from .audit import ASCII_UPPER


TOKEN = re.compile(r"""(?P<space>\s+|--[^\r\n]*|/\*[\s\S]*?\*/)|(?P<string>'(?:''|[^'])*')|(?P<quoted>"(?:""|[^"])*"|`(?:``|[^`])*`|\[[^\]]*\])|(?P<param>\?[0-9]*|[:@$][\w]+)|(?P<number>\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)|(?P<word>[^\W\d][\w$]*)|(?P<op><=|>=|<>|!=|==|[=<>+*/%~&|.-])|(?P<punct>[(),;])""", re.UNICODE)
CLAUSES = {"WHERE", "JOIN", "ON", "USING", "GROUP", "ORDER", "HAVING", "LIMIT", "OFFSET", "WINDOW", "UNION", "INTERSECT", "EXCEPT"}
KEYWORDS = CLAUSES | {"FROM", "AS", "LEFT", "RIGHT", "FULL", "INNER", "OUTER", "CROSS", "NATURAL", "INDEXED", "NOT", "BY", "SELECT", "AND", "OR", "COLLATE", "ASC", "DESC", "NULLS", "FIRST", "LAST"}
FUNCTIONS = {"lower", "upper", "length", "trim", "ltrim", "rtrim", "abs"}


def tokens(sql):
    if len(sql) > 100_000:
        return []
    out = []
    pos = 0
    while pos < len(sql):
        m = TOKEN.match(sql, pos)
        if not m:
            return []
        pos = m.end()
        if m.lastgroup != "space":
            out.append((m.lastgroup, m.group()))
        if len(out) > 4096:
            return []
    return out


def word(token):
    return token[1].upper() if token[0] == "word" else ""


def identifier(token):
    kind, value = token
    if kind == "word":
        return value
    if kind == "quoted":
        if value.startswith("["):
            return value[1:-1]
        return value[1:-1].replace(value[0]*2, value[0])
    return None


def fold(value):
    return value.translate(ASCII_UPPER)


def key_id(key):
    return json.dumps(key, sort_keys=True, ensure_ascii=True, separators=(",", ":"))


def hints(sql, groups, *, partial=False):
    """Recognize straightforward top-level SELECT clauses, qualified aliases,
    unary deterministic functions and explicit partial predicates. Do not copy
    arbitrary fragments from SQL into DDL."""
    ts = tokens(sql)
    if not ts or word(ts[0]) != "SELECT" or any(word(t) in {"UNION", "INTERSECT", "EXCEPT", "WITH"} for t in ts):
        return [], []
    depth = 0
    levels = []
    for i, t in enumerate(ts):
        levels.append(depth)
        if t[1] == "(":
            depth += 1
        elif t[1] == ")":
            depth -= 1
        elif i and word(t) == "SELECT":
            return [], []
    if depth or min(levels) < 0:
        return [], []
    known = {fold(g["table"]): g["table"] for g in groups}
    cols = {g["table"]: {fold(c): c for c in g["columns"]} for g in groups}
    aliases = {}
    relations = []
    # Only plain catalog relations are resolved. Unknown views/CTEs/subqueries
    # disable the hint parser instead of guessing at their column mappings.
    in_from = False
    for i, t in enumerate(ts):
        if levels[i]:
            continue
        w = word(t)
        if w == "FROM":
            in_from = True
        elif w in {"WHERE", "GROUP", "ORDER", "HAVING", "LIMIT", "WINDOW"}:
            in_from = False
        if w not in {"FROM", "JOIN"} and not (in_from and t[1] == ","):
            continue
        j = i + 1
        if j >= len(ts):
            return [], []
        table = identifier(ts[j])
        if j + 2 < len(ts) and ts[j+1][1] == "." and table and fold(table) == "main":
            j += 2
            table = identifier(ts[j])
        if table is None:
            return [], []
        # Tables with only excluded columns still participate in joins.
        actual = known.get(fold(table))
        if actual is None:
            return [], []
        j += 1
        alias = table
        if j < len(ts) and word(ts[j]) == "AS":
            j += 1
            if j >= len(ts) or identifier(ts[j]) is None:
                return [], []
            alias = identifier(ts[j])
        elif j < len(ts) and identifier(ts[j]) is not None and word(ts[j]) not in KEYWORDS:
            alias = identifier(ts[j])
        if fold(alias) in aliases:
            return [], []
        aliases[fold(alias)] = actual
        relations.append(actual)
    if not aliases:
        return [], []

    def ref(i):
        if i >= len(ts):
            return None
        name = identifier(ts[i])
        if name is None or word(ts[i]) in KEYWORDS:
            return None
        if i + 2 < len(ts) and ts[i+1][1] == ".":
            column = identifier(ts[i+2])
            table = aliases.get(fold(name))
            col = cols.get(table, {}).get(fold(column)) if column else None
            return (table, col, i+3) if col else None
        matches = [(table, cols[table][fold(name)]) for table in relations if fold(name) in cols[table]]
        return (*matches[0], i+1) if len(matches) == 1 else None

    def term(i):
        if i+3 < len(ts) and ts[i][0] == "word" and ts[i][1].lower() in FUNCTIONS and ts[i+1][1] == "(":
            r = ref(i+2)
            if r and r[2] < len(ts) and ts[r[2]][1] == ")":
                table, col, end = r
                return table, {"expression": ts[i][1].lower()+"("+ident(col)+")"}, end+1
        r = ref(i)
        return (r[0], {"column": r[1]}, r[2]) if r else None

    found = {}
    predicates = set()
    clause = None
    i = 0
    while i < len(ts):
        t = ts[i]
        w = word(t)
        if not levels[i]:
            if w in {"WHERE", "ON", "USING", "GROUP", "ORDER"}:
                clause = {"ON": "join", "USING": "join"}.get(w, w.lower())
            elif w in {"FROM", "JOIN", "HAVING", "LIMIT", "OFFSET", "WINDOW"}:
                clause = None
        if clause is None or w in KEYWORDS:
            i += 1
            continue
        parsed = term(i)
        if parsed is None:
            i += 1
            continue
        table, key, end = parsed
        if end+1 < len(ts) and word(ts[end]) == "COLLATE":
            collation = identifier(ts[end+1])
            if collation and collation.upper() in {"BINARY","NOCASE","RTRIM"}:
                key["collation"] = collation.upper()
                end += 2
        # LIMIT and other clauses are not key evidence. GROUP/ORDER preserve
        # positional hints and recognize explicitly requested DESC.
        role = clause
        if role == "where":
            op = ts[end][1] if end < len(ts) else ""
            op_word = word(ts[end]) if end < len(ts) else ""
            prev = ts[i-1][1] if i else ""
            if op in {"=", "=="} or prev in {"=", "=="} or op_word in {"IS", "IN"}:
                role = "equality"
            elif op in {"<", ">", "<=", ">="} or prev in {"<", ">", "<=", ">="} or op_word in {"BETWEEN", "LIKE", "GLOB"}:
                role = "range"
        if role == "order" and end < len(ts) and word(ts[end]) == "DESC":
            key["order"] = "DESC"
        ident_key = (table, key_id(key))
        entry = found.setdefault(ident_key, {"table": table, "key": key, "roles": [], "position": i})
        if role not in entry["roles"]:
            entry["roles"].append(role)
        # Partial predicates: only top-level simple conjuncts, never bound
        # values. Strings are emitted only via the explicitly enabled flag.
        if partial and clause == "where" and "column" in key and len(key) == 1 and levels[i] == 0:
            previous = word(ts[i-1]) if i else ""
            if previous in {"WHERE", "AND"} and not any(word(x) in {"OR", "NOT"} for x in ts[:i]):
                stop = end
                predicate = None
                if end+2 < len(ts) and [word(x) for x in ts[end:end+3]] == ["IS","NOT","NULL"]:
                    stop = end+3
                    predicate = ident(key["column"]) + " IS NOT NULL"
                elif end+1 < len(ts) and ts[end][1] in {"=","=="} and ts[end+1][0] in {"number","string"} and len(ts[end+1][1]) <= 128:
                    stop = end+2
                    predicate = ident(key["column"]) + " = " + ts[end+1][1]
                if predicate and (stop == len(ts) or word(ts[stop]) in {"AND","GROUP","ORDER","HAVING","LIMIT"} or ts[stop][1] == ";") and not any(word(x) == "OR" for x in ts):
                    predicates.add((table, predicate))
        i = end
    return list(found.values()), [{"table": t, "where": p} for t,p in sorted(predicates)]


def sample_selectivity(conn, evidence, *, rows, timeout_ms):
    """Bounded prefix samples, not estimates of actual predicate cardinality."""
    if not rows:
        return {}
    counts = defaultdict(dict)
    for query in evidence:
        weight = query["weight"]
        for group in query["tables"]:
            for col in group["columns"]:
                counts[group["table"]][col] = counts[group["table"]].get(col, 0) + weight
    results = {}
    # Scope: at most 32 tables and 8 columns per table across the workload.
    for table in sorted(counts, key=lambda t: (-sum(counts[t].values()), t))[:32]:
        columns = sorted(counts[table], key=lambda c: (-counts[table][c], c))[:8]
        inner = ", ".join(f"CASE WHEN length({ident(c)}) <= 4096 THEN {ident(c)} END AS {ident(c)}" for c in columns)
        outer = ", ".join("count(DISTINCT "+ident(c)+")" for c in columns)
        with deadline(conn, timeout_ms):
            values = conn.execute(f"SELECT count(*), {outer} FROM (SELECT {inner} FROM main.{ident(table)} LIMIT ?)", (rows,)).fetchone()
        results[table] = {c: {"sample_rows": values[0], "distinct_fraction": value / values[0] if values[0] else None}
                          for c,value in zip(columns, values[1:])}
    return results
