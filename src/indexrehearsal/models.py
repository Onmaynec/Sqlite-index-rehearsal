"""Public structural types for normalized workload configurations."""
from typing import List, Optional, TypedDict, Union

Scalar = Optional[Union[str, int, float]]


class Statement(TypedDict):
    sql: str
    params: List[Scalar]


class QueryRequired(Statement):
    name: str
    ordered: bool


class Query(QueryRequired, total=False):
    weight: float


class IndexKey(TypedDict, total=False):
    column: str
    expression: str
    order: str
    collation: str


class IndexRequired(TypedDict):
    name: str
    table: str


class Index(IndexRequired, total=False):
    columns: List[str]
    keys: List[IndexKey]
    where: str


class Candidate(TypedDict):
    name: str
    indexes: List[Index]
    drop_indexes: List[str]


class WriteRequired(TypedDict):
    name: str
    statements: List[Statement]
    verify: List[Query]


class Write(WriteRequired, total=False):
    weight: float


class Workload(TypedDict):
    candidates: List[Candidate]
    queries: List[Query]
    writes: List[Write]
    runs: int
    warmup: int
    timeout_ms: int
    max_rows: int
    analyze: bool
    read_mode: str
