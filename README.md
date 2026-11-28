# Index Rehearsal

[![CI](https://github.com/Onmaynec/sqlite-index-rehearsal/actions/workflows/ci.yml/badge.svg)](https://github.com/Onmaynec/sqlite-index-rehearsal/actions/workflows/ci.yml) [![Release](https://img.shields.io/github/v/release/Onmaynec/sqlite-index-rehearsal)](https://github.com/Onmaynec/sqlite-index-rehearsal/releases)

Try SQLite indexes before changing your database.

Index Rehearsal runs a read workload against a disposable copy of your SQLite database, creates candidate indexes on separate copies, and measures what actually changes. It reports query timings, planner output, storage growth, index construction time, and whether the query results still agree.

![Example workload result](docs/benchmark.svg)

[Example HTML report](docs/example.html)

## Install

Download `indexrehearsal.pyz` from [Releases](https://github.com/Onmaynec/sqlite-index-rehearsal/releases/latest). Python 3.10 or newer is required; there are no third-party runtime packages.

```sh
python indexrehearsal.pyz --version
python indexrehearsal.pyz app.sqlite workload.json --html report.html
```

Alternatively, install the release wheel with pipx or install from a source checkout:

```sh
python -m pip install .
indexrehearsal app.sqlite workload.json --format json
```

## Try it

From a source checkout:

```sh
python examples/create_demo.py demo.sqlite
indexrehearsal demo.sqlite examples/workload.json --html report.html
```

The demo creates a reproducible 60,000-row events table and tests a single-column index against a set of two composite indexes. Open the HTML report in a browser.

## Describe a workload

```json
{
  "queries": [
    {
      "name": "Recent account events",
      "sql": "SELECT id, created_at FROM events WHERE account_id = ? ORDER BY created_at DESC, id DESC LIMIT 20",
      "params": [42],
      "ordered": true
    }
  ],
  "candidates": [
    {
      "name": "Account and time",
      "indexes": [
        {
          "name": "idx_events_account_time",
          "table": "events",
          "columns": ["account_id", "created_at"]
        }
      ]
    }
  ]
}
```

Each candidate is a set of indexes tested together against the same baseline snapshot. Existing indexes are retained. Candidate sets do not accumulate.

Use ordinary deterministic SELECT queries (including CTEs). The source is opened in read-only mode through SQLite's backup API, which captures committed WAL data. Index construction and all measurements happen on copies in a temporary directory.

## Read the results

- Median and nearest-rank p95 of timed executions, including consumption of every returned row.
- Original SQLite query plans before and after the candidate index set.
- Used and allocated database page bytes, including statistics.
- Index creation and optional ANALYZE time.
- Same-result check: hashes of typed returned rows, with duplicates retained. Use `ordered: true` when order matters.

The report is available as terminal text, JSON (`--format json`) and a standalone HTML file (`--html report.html`). It does not include row values or query parameters.

Timings are measurements of a local warm workload, not a prediction of production throughput. A faster SELECT does not mean an index is worthwhile: extra indexes consume storage and add write overhead, which this version does not benchmark.

## CI

```sh
indexrehearsal app.sqlite workload.json --format json > result.json
```

| Exit | Meaning |
| --- | --- |
| 0 | All result checks matched |
| 1 | One or more result checks differed |
| 2 | Configuration, database, SQL or execution error |

A successful result does not assert a performance improvement. Timing gates are intentionally not implemented.

See [workload reference](docs/workload.md) for limits and measurement details.

## Development

```sh
python -m pip install -e .
python -m unittest discover -s tests -v
python scripts/build_zipapp.py
```

MIT licensed.
