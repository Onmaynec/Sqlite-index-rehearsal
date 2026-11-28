# Workload reference

The input is a JSON object containing nonempty `queries` and `candidates` arrays. Unknown fields and duplicated JSON keys are rejected.

## Options

| Key | Default | Range or type |
| --- | --- | --- |
| runs | 7 | 1–100 |
| warmup | 2 | 0–20 |
| timeout_ms | 5000 | 1–300000 |
| max_rows | 100000 | 1–1000000 |
| analyze | true | boolean |

There can be up to 50 named queries and 16 named candidate sets. A set contains up to 16 ordinary ascending-column indexes; each index contains up to 32 distinct ordinary columns. Table names and column names must already exist. Column spelling is matched exactly. Existing index names may not be reused.

Queries have a name, SQL, optional positional params (JSON array of strings, finite numbers and null) and optional ordered flag (default false). SQL must return rows. An SQLite authorizer denies writes, ATTACH, PRAGMA and other non-read operations; query-only mode is also enabled. Treat workloads and databases as trusted local inputs, not sandboxed programs.

## Measurement

The online backup API makes a baseline from the committed state of the source. A source in WAL mode may require readable WAL/SHM sidecars. SQLite can create or update its coordination sidecars if needed; no DDL/DML is issued against the source.

If analyze is enabled, ANALYZE runs on the baseline and on each candidate after construction. All candidates start from the same analyzed baseline. Index creation is timed together with candidate ANALYZE and commit.

Both connections use the same 16 MiB cache-size setting and in-memory temporary storage. Result verification and plan collection precede warmups. Timed baseline and candidate queries are interleaved, alternating which runs first, and all rows are consumed. Median and nearest-rank p95 are calculated from raw samples, in milliseconds. Small samples make p95 particularly noisy.

Result verification is performed once per side before timed runs. Typed rows are encoded with explicit type and length tags and hashed. With ordered=false, row hashes are sorted before the final digest; multiplicity is retained. With ordered=true, returned order is also significant. Column labels and row count must match. Use deterministic SQL and explicit ORDER BY with a unique tie-breaker if result order is important. Avoid random(), time-sensitive expressions, LIMIT without a deterministic order, and floating point aggregates whose rounding can depend on scan order.

Storage is reported as page_size × page_count and page_size × (page_count − freelist_count), not file-system blocks or the exact size of a single index. Allocation growth may include statistics.

Each SQL step has a best-effort SQLite progress-handler deadline. Backup and index building use at least 30 seconds per operation. It is not a hard wall-clock or memory quota. Result hashing holds up to max_rows digests in memory. Temporary copies can consume significant disk space, and one candidate is removed after its result is produced. Abrupt process termination can leave a temporary directory containing database data.

## JSON

Schema version 1 contains SQLite version, database basename, settings, a global result_match flag and candidate objects. Each candidate has its index specifications, build_ms, baseline_size, candidate_size, extra_used_bytes and query results. Each query has row counts, result_match, ordered, two timing objects (median_ms, p95_ms, min_ms, samples_ms), speedup (baseline/candidate median), and two raw plan arrays (id, parent, detail).

SQLite plan detail strings are shown as provided, not parsed into stable categories. Their format may change between SQLite versions. See the official [EXPLAIN QUERY PLAN documentation](https://sqlite.org/eqp.html).

## Current boundaries

Only SQLite and read workloads. No automatic index recommendation, index removal, expression or partial indexes, write-latency measurement, concurrent workload replay or production deployment. Reports contain database and index names, query names, plans and timings, not row values. Query plans may contain schema details; review before sharing.
