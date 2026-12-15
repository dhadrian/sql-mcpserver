"""Database access layer: reflection-based, parameterized CRUD on top of SQLAlchemy Core."""

from __future__ import annotations

import base64
import datetime as dt
import re
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    MetaData,
    Table,
    and_,
    create_engine,
    delete,
    insert,
    inspect,
    select,
    text,
    update,
)
from sqlalchemy.engine import Engine, Result
from sqlalchemy.exc import NoSuchTableError


class QueryError(ValueError):
    """Raised for invalid requests (bad table/column names, unsafe SQL, etc.)."""


# --------------------------------------------------------------------------- #
# Read-only SQL guard
# --------------------------------------------------------------------------- #
_READ_START = re.compile(r"^\s*\(*\s*(select|with|values|show)\b", re.IGNORECASE)
_WRITE_KEYWORDS = re.compile(
    r"\b(insert|update|delete|merge|upsert|drop|alter|create|truncate|rename|"
    r"grant|revoke|exec|execute|call|into|attach|detach|vacuum|pragma|copy|lock|"
    r"set|use|begin|commit|rollback|savepoint)\b",
    re.IGNORECASE,
)


def _strip_comments_and_literals(sql: str) -> str:
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)  # block comments
    sql = re.sub(r"--[^\n]*", " ", sql)  # line comments
    sql = re.sub(r"'(?:[^']|'')*'", "''", sql)  # string literals
    return sql


def ensure_read_only(sql: str) -> str:
    """Best-effort check that ``sql`` is a single read-only statement.

    This is defence in depth; the query is also executed inside a transaction
    that is always rolled back. For a hard guarantee, connect with a
    read-only database user.
    """
    cleaned = _strip_comments_and_literals(sql).strip().rstrip(";").strip()
    if not cleaned:
        raise QueryError("Empty query.")
    if ";" in cleaned:
        raise QueryError("Only a single statement is allowed.")
    if not _READ_START.match(cleaned):
        raise QueryError("Only SELECT / WITH / VALUES / SHOW queries are allowed here.")
    found = _WRITE_KEYWORDS.search(cleaned)
    if found:
        raise QueryError(f"Keyword '{found.group(1).upper()}' is not allowed in a read query.")
    return sql.strip().rstrip(";")


# --------------------------------------------------------------------------- #
# Value conversion
# --------------------------------------------------------------------------- #
def to_jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, dt.timedelta):
        return value.total_seconds()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, (list, tuple)):
        return [to_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    return str(value)


def _coerce(column, value: Any) -> Any:
    """Convert JSON-friendly input (e.g. ISO date strings) to the column's Python type."""
    if not isinstance(value, str):
        return value
    try:
        py_type = column.type.python_type
    except NotImplementedError:
        return value
    try:
        if py_type is dt.datetime:
            return dt.datetime.fromisoformat(value)
        if py_type is dt.date:
            return dt.date.fromisoformat(value)
        if py_type is dt.time:
            return dt.time.fromisoformat(value)
        if py_type is Decimal:
            return Decimal(value)
        if py_type is uuid.UUID:
            return uuid.UUID(value)
    except ValueError as exc:
        raise QueryError(f"Invalid value for column '{column.name}': {exc}") from exc
    return value


# --------------------------------------------------------------------------- #
# Database
# --------------------------------------------------------------------------- #
_OPERATORS = {
    "=": lambda c, v: c == v,
    "!=": lambda c, v: c != v,
    "<>": lambda c, v: c != v,
    ">": lambda c, v: c > v,
    ">=": lambda c, v: c >= v,
    "<": lambda c, v: c < v,
    "<=": lambda c, v: c <= v,
    "like": lambda c, v: c.like(v),
    "not like": lambda c, v: c.not_like(v),
    "in": lambda c, v: c.in_(v),
    "not in": lambda c, v: c.not_in(v),
    "is null": lambda c, v: c.is_(None) if v else c.is_not(None),
}


class SQLDatabase:
    def __init__(self, url: str, max_rows: int = 1000, engine: Engine | None = None):
        self.engine = engine or create_engine(url, pool_pre_ping=True)
        self.max_rows = max_rows

    # ---------------- schema ---------------- #
    def _table(self, name: str, schema: str | None = None) -> Table:
        try:
            return Table(name, MetaData(), autoload_with=self.engine, schema=schema)
        except NoSuchTableError as exc:
            raise QueryError(f"Table '{name}' not found.") from exc

    @staticmethod
    def _column(table: Table, name: str):
        if name not in table.c:
            raise QueryError(
                f"Column '{name}' not in table '{table.name}'. "
                f"Available: {', '.join(table.c.keys())}"
            )
        return table.c[name]

    def list_schemas(self) -> list[str]:
        return inspect(self.engine).get_schema_names()

    def list_tables(self, schema: str | None = None) -> dict:
        insp = inspect(self.engine)
        return {
            "schema": schema,
            "tables": insp.get_table_names(schema=schema),
            "views": insp.get_view_names(schema=schema),
        }

    def describe_table(self, table: str, schema: str | None = None) -> dict:
        insp = inspect(self.engine)
        if not insp.has_table(table, schema=schema):
            raise QueryError(f"Table '{table}' not found.")
        columns = [
            {
                "name": c["name"],
                "type": str(c["type"]),
                "nullable": c.get("nullable", True),
                "default": to_jsonable(c.get("default")),
                "autoincrement": to_jsonable(c.get("autoincrement")),
            }
            for c in insp.get_columns(table, schema=schema)
        ]
        return {
            "table": table,
            "schema": schema,
            "columns": columns,
            "primary_key": insp.get_pk_constraint(table, schema=schema).get("constrained_columns", []),
            "foreign_keys": [
                {
                    "columns": fk["constrained_columns"],
                    "references": f"{fk['referred_table']}({', '.join(fk['referred_columns'])})",
                }
                for fk in insp.get_foreign_keys(table, schema=schema)
            ],
            "indexes": [
                {"name": ix["name"], "columns": ix["column_names"], "unique": ix.get("unique", False)}
                for ix in insp.get_indexes(table, schema=schema)
            ],
        }

    # ---------------- helpers ---------------- #
    def _where(self, table: Table, where: dict[str, Any] | None):
        """Build a WHERE clause.

        ``{"col": value}`` -> equality; ``None`` -> IS NULL; list -> IN;
        ``{"col": {">=": 5, "<": 10}}`` -> operators (see ``_OPERATORS``).
        """
        clauses = []
        for name, cond in (where or {}).items():
            col = self._column(table, name)
            if cond is None:
                clauses.append(col.is_(None))
            elif isinstance(cond, list):
                clauses.append(col.in_([_coerce(col, v) for v in cond]))
            elif isinstance(cond, dict):
                for op, val in cond.items():
                    fn = _OPERATORS.get(op.lower().strip())
                    if fn is None:
                        raise QueryError(f"Unknown operator '{op}'. Use one of: {', '.join(_OPERATORS)}")
                    val = [_coerce(col, v) for v in val] if isinstance(val, list) else _coerce(col, val)
                    clauses.append(fn(col, val))
            else:
                clauses.append(col == _coerce(col, cond))
        return and_(*clauses) if clauses else None

    def _rows(self, result: Result, limit: int) -> dict:
        columns = list(result.keys())
        fetched = result.fetchmany(limit + 1)
        truncated = len(fetched) > limit
        rows = [{k: to_jsonable(v) for k, v in zip(columns, r)} for r in fetched[:limit]]
        return {"columns": columns, "rows": rows, "row_count": len(rows), "truncated": truncated}

    def _limit(self, limit: int | None) -> int:
        if limit is None or limit <= 0:
            return self.max_rows
        return min(limit, self.max_rows)

    # ---------------- read ---------------- #
    def read_query(self, sql: str, params: dict[str, Any] | None = None, limit: int | None = None) -> dict:
        sql = ensure_read_only(sql)
        with self.engine.connect() as conn:
            trans = conn.begin()
            try:
                return self._rows(conn.execute(text(sql), params or {}), self._limit(limit))
            finally:
                trans.rollback()

    def select_rows(
        self,
        table: str,
        columns: list[str] | None = None,
        where: dict[str, Any] | None = None,
        order_by: list[str] | None = None,
        limit: int | None = None,
        offset: int = 0,
        schema: str | None = None,
    ) -> dict:
        t = self._table(table, schema)
        cols = [self._column(t, c) for c in columns] if columns else [t]
        stmt = select(*cols)
        clause = self._where(t, where)
        if clause is not None:
            stmt = stmt.where(clause)
        orders = []
        for spec in order_by or []:
            desc = spec.startswith("-") or spec.lower().endswith(" desc")
            name = spec.lstrip("-").split()[0]
            col = self._column(t, name)
            orders.append(col.desc() if desc else col.asc())
        if offset and not orders:  # some dialects (e.g. SQL Server) need ORDER BY with OFFSET
            orders = list(t.primary_key.columns) or [list(t.c)[0]]
        if orders:
            stmt = stmt.order_by(*orders)
        lim = self._limit(limit)
        stmt = stmt.limit(lim + 1)
        if offset:
            stmt = stmt.offset(offset)
        with self.engine.connect() as conn:
            return self._rows(conn.execute(stmt), lim)

    # ---------------- write ---------------- #
    def insert_rows(self, table: str, rows: list[dict[str, Any]], schema: str | None = None) -> dict:
        if not rows:
            raise QueryError("No rows to insert.")
        t = self._table(table, schema)
        payload = [{k: _coerce(self._column(t, k), v) for k, v in row.items()} for row in rows]
        # Rows may supply different column sets; executemany needs uniform keys, so group them
        # (rather than filling gaps with NULL, which would override column defaults).
        groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
        for row in payload:
            groups.setdefault(tuple(sorted(row)), []).append(row)
        with self.engine.begin() as conn:
            for group in groups.values():
                result = conn.execute(insert(t), group)
            out: dict[str, Any] = {"inserted": len(payload)}
            if len(payload) == 1 and t.primary_key.columns:
                try:
                    pk = result.inserted_primary_key
                    out["primary_key"] = {
                        c.name: to_jsonable(v) for c, v in zip(t.primary_key.columns, pk or [])
                    }
                except Exception:  # not all dialects report it
                    pass
            return out

    def update_rows(
        self, table: str, values: dict[str, Any], where: dict[str, Any], schema: str | None = None
    ) -> dict:
        if not values:
            raise QueryError("No values to update.")
        if not where:
            raise QueryError("A non-empty 'where' is required for updates (use execute_sql for full-table updates).")
        t = self._table(table, schema)
        vals = {k: _coerce(self._column(t, k), v) for k, v in values.items()}
        stmt = update(t).where(self._where(t, where)).values(**vals)
        with self.engine.begin() as conn:
            return {"updated": conn.execute(stmt).rowcount}

    def delete_rows(self, table: str, where: dict[str, Any], schema: str | None = None) -> dict:
        if not where:
            raise QueryError("A non-empty 'where' is required for deletes (use execute_sql for full-table deletes).")
        t = self._table(table, schema)
        stmt = delete(t).where(self._where(t, where))
        with self.engine.begin() as conn:
            return {"deleted": conn.execute(stmt).rowcount}

    def execute_sql(self, sql: str, params: dict[str, Any] | None = None) -> dict:
        """Run any single statement (DDL/DML) in its own transaction."""
        with self.engine.begin() as conn:
            result = conn.execute(text(sql), params or {})
            if result.returns_rows:
                return self._rows(result, self.max_rows)
            return {"rowcount": result.rowcount}
