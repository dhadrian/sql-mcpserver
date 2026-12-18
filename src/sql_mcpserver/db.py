"""Database access layer: reflection-based, parameterized CRUD on top of SQLAlchemy Core."""

from __future__ import annotations

import base64
import datetime as dt
import logging
import uuid
from contextlib import contextmanager
from decimal import Decimal
from typing import Any, Iterator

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
from sqlalchemy.engine import Connection, Engine, Result
from sqlalchemy.exc import DBAPIError, NoSuchTableError

from .audit import AuditLog
from .sqlguard import QueryError, ensure_read_only

__all__ = ["QueryError", "SQLDatabase", "ensure_read_only", "to_jsonable"]

log = logging.getLogger("sql_mcpserver")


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
    except (ValueError, ArithmeticError) as exc:
        raise QueryError(f"Invalid value for column '{column.name}': {exc}") from exc
    return value


def _now_for(column) -> Any:
    """Current UTC time in a form the column accepts."""
    now = dt.datetime.now(dt.timezone.utc)
    ctype = column.type
    if "DATETIMEOFFSET" in type(ctype).__name__.upper() or getattr(ctype, "timezone", False):
        return now
    try:
        py_type = ctype.python_type
    except NotImplementedError:
        py_type = None
    if py_type is dt.date:
        return now.date()
    if py_type is str:
        return now.isoformat(timespec="seconds")
    return now.replace(tzinfo=None)  # naive DATETIME columns hold UTC


def _split_name(name: str, schema: str | None) -> tuple[str | None, str]:
    """Accept ``name`` + ``schema``, or a qualified ``schema.name`` / ``[schema].[name]``."""
    name = name.strip()
    if not name:
        raise QueryError("A name is required.")
    if schema is None and "." in name:
        if name.startswith("["):
            close = name.find("].")
            if close != -1:
                schema, name = name[1:close], name[close + 2 :]
        else:
            schema, name = name.split(".", 1)
    strip = lambda part: part[1:-1].replace("]]", "]") if part.startswith("[") and part.endswith("]") else part  # noqa: E731
    return (strip(schema.strip()) if schema else None), strip(name.strip())


def _mssql_quote(schema: str | None, name: str) -> str:
    q = lambda part: "[" + part.replace("]", "]]") + "]"  # noqa: E731
    return f"{q(schema)}.{q(name)}" if schema else q(name)


# --------------------------------------------------------------------------- #
# Filters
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
_LIST_OPERATORS = {"in", "not in"}


# --------------------------------------------------------------------------- #
# SQL Server catalog queries (names are always bound parameters)
# --------------------------------------------------------------------------- #
_MSSQL_FIND_OBJECT = text(
    "SELECT o.object_id, OBJECT_SCHEMA_NAME(o.object_id) AS schema_name, o.name, o.type_desc "
    "FROM sys.objects AS o WHERE o.object_id = OBJECT_ID(:name)"
)

_MSSQL_REFERENCED = text(
    """
    SELECT ref.referenced_server_name AS server_name,
           ref.referenced_database_name AS database_name,
           COALESCE(ref.referenced_schema_name, OBJECT_SCHEMA_NAME(ref.referenced_id)) AS schema_name,
           ref.referenced_entity_name AS object_name,
           o.type_desc AS object_type,
           MAX(CAST(ref.is_selected AS int)) AS is_selected,
           MAX(CAST(ref.is_updated AS int)) AS is_updated,
           MAX(CAST(ref.is_select_all AS int)) AS is_select_all
    FROM sys.dm_sql_referenced_entities(:name, 'OBJECT') AS ref
    LEFT JOIN sys.objects AS o ON o.object_id = ref.referenced_id
    GROUP BY ref.referenced_server_name, ref.referenced_database_name, ref.referenced_schema_name,
             ref.referenced_id, ref.referenced_entity_name, o.type_desc
    """
)

_MSSQL_REFERENCED_FALLBACK = text(
    """
    SELECT DISTINCT sed.referenced_server_name AS server_name,
           sed.referenced_database_name AS database_name,
           COALESCE(sed.referenced_schema_name, OBJECT_SCHEMA_NAME(sed.referenced_id)) AS schema_name,
           sed.referenced_entity_name AS object_name,
           o.type_desc AS object_type
    FROM sys.sql_expression_dependencies AS sed
    LEFT JOIN sys.objects AS o ON o.object_id = sed.referenced_id
    WHERE sed.referencing_id = :object_id
    """
)

_MSSQL_REFERENCING = text(
    """
    SELECT DISTINCT OBJECT_SCHEMA_NAME(o.object_id) AS schema_name, o.name AS object_name, o.type_desc AS object_type
    FROM sys.sql_expression_dependencies AS sed
    JOIN sys.objects AS o ON o.object_id = sed.referencing_id
    WHERE sed.referenced_id = :object_id
       OR (sed.referenced_id IS NULL
           AND sed.referenced_entity_name = :name
           AND (sed.referenced_schema_name IS NULL OR sed.referenced_schema_name = :schema))
    """
)

_MSSQL_ACCESS_TO = text(
    """
    SELECT MAX(CAST(is_selected AS int)) AS is_selected,
           MAX(CAST(is_updated AS int)) AS is_updated,
           MAX(CAST(is_select_all AS int)) AS is_select_all
    FROM sys.dm_sql_referenced_entities(:name, 'OBJECT')
    WHERE referenced_id = :object_id
    """
)

_MSSQL_DEFINITION = text(
    "SELECT OBJECT_SCHEMA_NAME(o.object_id) AS schema_name, o.name, o.type_desc, "
    "OBJECT_DEFINITION(o.object_id) AS definition "
    "FROM sys.objects AS o WHERE o.object_id = OBJECT_ID(:name)"
)

MAX_REFERENCING_OBJECTS = 200


def _access(is_selected: Any, is_updated: Any, is_select_all: Any, object_type: str | None) -> str:
    reads = bool(is_selected) or bool(is_select_all)
    writes = bool(is_updated)
    if reads and writes:
        return "read/write"
    if writes:
        return "write"
    if reads:
        return "read"
    if object_type and "PROCEDURE" in object_type:
        return "execute"
    return "reference"


# --------------------------------------------------------------------------- #
# Database
# --------------------------------------------------------------------------- #
class SQLDatabase:
    def __init__(
        self,
        url: str | None = None,
        max_rows: int = 1000,
        engine: Engine | None = None,
        audit: AuditLog | None = None,
        stamp: dict[str, str] | None = None,
    ):
        if engine is None and not url:
            raise ValueError("Either url or engine is required.")
        self.engine = engine or create_engine(url, pool_pre_ping=True)
        self.max_rows = max_rows
        self.audit = audit or AuditLog(None)
        self.stamp = dict(stamp or {})  # e.g. {"updated_by": "updated_by", "updated_at": "modified_on"}
        self._default_schema: str | None = None

    @property
    def dialect(self) -> str:
        return self.engine.dialect.name

    @property
    def default_schema(self) -> str:
        if self._default_schema is None:
            self._default_schema = inspect(self.engine).default_schema_name or "main"
        return self._default_schema

    # ---------------- schema ---------------- #
    def _table(self, name: str, schema: str | None = None) -> Table:
        # SQL Server rejects "OUTPUT inserted.id" on tables with triggers (error 334),
        # so read new identity values back with SCOPE_IDENTITY() instead.
        extra = {"implicit_returning": False} if self.dialect == "mssql" else {}
        try:
            return Table(name, MetaData(), autoload_with=self.engine, schema=schema, **extra)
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
                if not cond:
                    raise QueryError(f"Empty condition for column '{name}'. Give at least one operator.")
                for op, val in cond.items():
                    key = op.lower().strip()
                    fn = _OPERATORS.get(key)
                    if fn is None:
                        raise QueryError(f"Unknown operator '{op}'. Use one of: {', '.join(_OPERATORS)}")
                    if key in _LIST_OPERATORS and not isinstance(val, list):
                        raise QueryError(f"Operator '{op}' on column '{name}' needs a list.")
                    if key == "is null" and not isinstance(val, bool):
                        raise QueryError(f"Operator 'is null' on column '{name}' needs true or false.")
                    val = [_coerce(col, v) for v in val] if isinstance(val, list) else _coerce(col, val)
                    clauses.append(fn(col, val))
            else:
                clauses.append(col == _coerce(col, cond))
        return and_(*clauses) if clauses else None

    def _required_where(self, table: Table, where: dict[str, Any] | None, action: str):
        clause = self._where(table, where) if where else None
        if clause is None:
            raise QueryError(
                f"A non-empty 'where' is required for {action} "
                f"(use execute_sql for full-table {action})."
            )
        return clause

    @staticmethod
    def _rows(result: Result, limit: int) -> dict:
        columns = list(result.keys())
        fetched = result.fetchmany(limit + 1)
        truncated = len(fetched) > limit
        result.close()  # free the cursor (SQL Server allows one open result per connection)
        rows = [{k: to_jsonable(v) for k, v in zip(columns, r)} for r in fetched[:limit]]
        return {"columns": columns, "rows": rows, "row_count": len(rows), "truncated": truncated}

    def _limit(self, limit: int | None) -> int:
        if limit is None or limit <= 0:
            return self.max_rows
        return min(limit, self.max_rows)

    def _sql(self, stmt, **kw) -> str:
        return str(stmt.compile(dialect=self.engine.dialect, **kw))

    @contextmanager
    def _read_only_connection(self) -> Iterator[Connection]:
        """A connection whose transaction is always rolled back and, where the database
        supports it, is read-only at the database level."""
        name = self.dialect
        with self.engine.connect() as conn:
            if name == "postgresql":
                conn = conn.execution_options(postgresql_readonly=True)
            trans = conn.begin()
            sqlite_ro = False
            try:
                if name in ("mysql", "mariadb"):
                    conn.exec_driver_sql("START TRANSACTION READ ONLY")
                elif name == "sqlite":
                    conn.exec_driver_sql("PRAGMA query_only = ON")
                    sqlite_ro = True
                yield conn
            finally:
                try:
                    trans.rollback()
                finally:
                    if sqlite_ro:
                        try:
                            conn.exec_driver_sql("PRAGMA query_only = OFF")
                            conn.rollback()
                        except Exception:  # never hand a half-reset connection back to the pool
                            conn.invalidate()

    def _catalog_rows(self, conn: Connection, stmt, **params) -> list[dict]:
        result = conn.execute(stmt, params)
        cols = list(result.keys())
        return [{k: to_jsonable(v) for k, v in zip(cols, row)} for row in result.fetchall()]

    # ---------------- read ---------------- #
    def read_query(self, sql: str, params: dict[str, Any] | None = None, limit: int | None = None) -> dict:
        sql = ensure_read_only(sql, self.dialect)
        with self._read_only_connection() as conn:
            return self._rows(conn.execute(text(sql), params or {}), self._limit(limit))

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
        if offset < 0:
            raise QueryError("offset must be 0 or more.")
        t = self._table(table, schema)
        cols = [self._column(t, c) for c in columns] if columns else [t]
        stmt = select(*cols)
        clause = self._where(t, where)
        if clause is not None:
            stmt = stmt.where(clause)
        orders = []
        for spec in order_by or []:
            spec = spec.strip()
            desc = spec.startswith("-") or spec.lower().endswith(" desc")
            parts = spec.lstrip("-").split()
            if not parts:
                raise QueryError("Empty order_by entry.")
            col = self._column(t, parts[0])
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

    # ---------------- database objects ---------------- #
    def _require_mssql(self, feature: str) -> None:
        if self.dialect != "mssql":
            raise QueryError(f"{feature} is only available on SQL Server (connected to {self.dialect}).")

    def _mssql_object(self, conn: Connection, name: str, schema: str | None) -> dict:
        schema, name = _split_name(name, schema)
        rows = self._catalog_rows(conn, _MSSQL_FIND_OBJECT, name=_mssql_quote(schema, name))
        if not rows:
            raise QueryError(f"Object '{name if not schema else schema + '.' + name}' not found.")
        return rows[0]

    def get_procedure_dependencies(self, name: str, schema: str | None = None) -> dict:
        """Objects (tables, views, procedures, functions) that a procedure, function,
        view or trigger uses, and whether it reads or writes each one."""
        self._require_mssql("get_procedure_dependencies")
        with self._read_only_connection() as conn:
            obj = self._mssql_object(conn, name, schema)
        qualified = _mssql_quote(obj["schema_name"], obj["name"])

        source = "sys.dm_sql_referenced_entities"
        try:
            with self._read_only_connection() as conn:
                rows = self._catalog_rows(conn, _MSSQL_REFERENCED, name=qualified)
            for r in rows:
                r["access"] = _access(r.pop("is_selected"), r.pop("is_updated"), r.pop("is_select_all"), r["object_type"])
        except DBAPIError as exc:
            # The DMF fails when the object references something that no longer exists.
            log.info("dm_sql_referenced_entities failed for %s, falling back: %s", qualified, exc.orig)
            source = "sys.sql_expression_dependencies (read/write details unavailable)"
            with self._read_only_connection() as conn:
                rows = self._catalog_rows(conn, _MSSQL_REFERENCED_FALLBACK, object_id=obj["object_id"])
            for r in rows:
                r["access"] = "unknown"
        rows.sort(key=lambda r: (str(r.get("schema_name")), str(r.get("object_name"))))
        return {
            "object": {"schema": obj["schema_name"], "name": obj["name"], "type": obj["type_desc"]},
            "dependencies": rows,
            "source": source,
        }

    def get_objects_referencing_table(self, table: str, schema: str | None = None) -> dict:
        """Procedures, functions, views and triggers that reference a table (or any object),
        with whether each one reads or writes it."""
        self._require_mssql("get_objects_referencing_table")
        with self._read_only_connection() as conn:
            obj = self._mssql_object(conn, table, schema)
            rows = self._catalog_rows(
                conn,
                _MSSQL_REFERENCING,
                object_id=obj["object_id"],
                name=obj["name"],
                schema=obj["schema_name"],
            )
        rows.sort(key=lambda r: (str(r["object_type"]), str(r["schema_name"]), str(r["object_name"])))
        truncated = len(rows) > MAX_REFERENCING_OBJECTS
        rows = rows[:MAX_REFERENCING_OBJECTS]
        for r in rows:
            try:
                with self._read_only_connection() as conn:
                    acc = self._catalog_rows(
                        conn,
                        _MSSQL_ACCESS_TO,
                        name=_mssql_quote(r["schema_name"], r["object_name"]),
                        object_id=obj["object_id"],
                    )[0]
                r["access"] = _access(acc["is_selected"], acc["is_updated"], acc["is_select_all"], None)
            except DBAPIError:
                r["access"] = "unknown"
        return {
            "object": {"schema": obj["schema_name"], "name": obj["name"], "type": obj["type_desc"]},
            "referenced_by": rows,
            "truncated": truncated,
        }

    def get_object_definition(self, name: str, schema: str | None = None) -> dict:
        """Source code of a view, procedure, function or trigger (views only outside SQL Server)."""
        if self.dialect == "mssql":
            schema, name = _split_name(name, schema)
            with self._read_only_connection() as conn:
                rows = self._catalog_rows(conn, _MSSQL_DEFINITION, name=_mssql_quote(schema, name))
            if not rows:
                raise QueryError(f"Object '{name}' not found.")
            row = rows[0]
            if row["definition"] is None:
                raise QueryError(
                    f"No definition available for '{name}' ({row['type_desc']}): it is encrypted, has no "
                    "source (e.g. a table), or the login lacks VIEW DEFINITION permission."
                )
            return {"schema": row["schema_name"], "name": row["name"], "type": row["type_desc"], "definition": row["definition"]}

        schema, name = _split_name(name, schema)
        insp = inspect(self.engine)
        if name not in insp.get_view_names(schema=schema):
            raise QueryError(f"View '{name}' not found. On {self.dialect}, definitions are available for views only.")
        return {"schema": schema, "name": name, "type": "VIEW", "definition": insp.get_view_definition(name, schema=schema)}

    # ---------------- write ---------------- #
    @contextmanager
    def _write_transaction(self, user: str | None) -> Iterator[Connection]:
        """A write transaction that tells the database who is making the change, so
        triggers can read it: SESSION_CONTEXT(N'mcp_user') on SQL Server,
        current_setting('mcp.user', true) on PostgreSQL, @mcp_user on MySQL."""
        name = self.dialect
        with self.engine.begin() as conn:
            if name == "mssql":
                conn.execute(text("EXEC sp_set_session_context @key = N'mcp_user', @value = :u"), {"u": user})
            elif name == "postgresql" and user:
                conn.execute(text("SELECT set_config('mcp.user', :u, true)"), {"u": user})
            elif name in ("mysql", "mariadb"):
                conn.execute(text("SET @mcp_user = :u"), {"u": user})
            yield conn
            if name == "mssql":  # don't leave the name on a pooled connection
                conn.execute(text("EXEC sp_set_session_context @key = N'mcp_user', @value = NULL"))
            elif name in ("mysql", "mariadb"):
                conn.execute(text("SET @mcp_user = NULL"))

    def _managed_columns(self, t: Table) -> set[str]:
        return {col for col in self.stamp.values() if col in t.c}

    def _reject_managed(self, t: Table, names) -> None:
        bad = self._managed_columns(t) & set(names)
        if bad:
            raise QueryError(f"Column(s) {', '.join(sorted(bad))} are filled in by the server and can't be set.")

    def _stamps(self, t: Table, kinds: tuple[str, ...], user: str | None) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for kind in kinds:
            by, at = self.stamp.get(f"{kind}_by"), self.stamp.get(f"{kind}_at")
            if by and by in t.c and user:
                out[by] = user
            if at and at in t.c:
                out[at] = _now_for(t.c[at])
        return out

    @staticmethod
    def _check_rowcount(count: int, max_rows: int | None, action: str) -> None:
        if max_rows is None:
            return
        if count is None or count < 0:
            raise QueryError(f"Can't verify how many rows the {action} affects, so it was not applied.")
        if count > max_rows:
            raise QueryError(
                f"This {action} would affect {count} rows; your limit is {max_rows}. Nothing was changed."
            )

    def insert_rows(
        self,
        table: str,
        rows: list[dict[str, Any]],
        schema: str | None = None,
        user: str | None = None,
        client: str | None = None,
        max_rows: int | None = None,
    ) -> dict:
        with self.audit.record("insert_rows", user=user, client=client, table=table, schema=schema, params=rows) as entry:
            if not rows:
                raise QueryError("No rows to insert.")
            if max_rows is not None and len(rows) > max_rows:
                raise QueryError(f"{len(rows)} rows is over your limit of {max_rows} per write. Nothing was inserted.")
            t = self._table(table, schema)
            for row in rows:
                self._reject_managed(t, row)
            stamps = self._stamps(t, ("created", "updated"), user)
            payload = [{**{k: _coerce(self._column(t, k), v) for k, v in row.items()}, **stamps} for row in rows]
            if any(not row for row in payload):
                raise QueryError("Each row needs at least one column.")
            # Rows may supply different column sets; executemany needs uniform keys, so group them
            # (rather than filling gaps with NULL, which would override column defaults).
            groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
            for row in payload:
                groups.setdefault(tuple(sorted(row)), []).append(row)
            entry["sql"] = [self._sql(insert(t), column_keys=list(keys)) for keys in groups]
            with self._write_transaction(user) as conn:
                for group in groups.values():
                    result = conn.execute(insert(t), group)
                out: dict[str, Any] = {"inserted": len(payload)}
                if len(payload) == 1 and t.primary_key.columns:
                    try:
                        pk = result.inserted_primary_key
                        if pk is not None and any(v is not None for v in pk):
                            out["primary_key"] = {
                                c.name: to_jsonable(v) for c, v in zip(t.primary_key.columns, pk)
                            }
                    except Exception:  # not all dialects report it
                        pass
            entry["rowcount"] = len(payload)
            return out

    def update_rows(
        self,
        table: str,
        values: dict[str, Any],
        where: dict[str, Any],
        schema: str | None = None,
        user: str | None = None,
        client: str | None = None,
        max_rows: int | None = None,
    ) -> dict:
        with self.audit.record(
            "update_rows", user=user, client=client, table=table, schema=schema,
            params={"values": values, "where": where},
        ) as entry:
            if not values:
                raise QueryError("No values to update.")
            t = self._table(table, schema)
            self._reject_managed(t, values)
            clause = self._required_where(t, where, "updates")
            vals = {k: _coerce(self._column(t, k), v) for k, v in values.items()}
            vals.update(self._stamps(t, ("updated",), user))
            stmt = update(t).where(clause).values(**vals)
            entry["sql"] = self._sql(stmt)
            with self._write_transaction(user) as conn:
                count = conn.execute(stmt).rowcount
                self._check_rowcount(count, max_rows, "update")
            entry["rowcount"] = count
            return {"updated": count}

    def delete_rows(
        self,
        table: str,
        where: dict[str, Any],
        schema: str | None = None,
        user: str | None = None,
        client: str | None = None,
        max_rows: int | None = None,
    ) -> dict:
        with self.audit.record(
            "delete_rows", user=user, client=client, table=table, schema=schema, params={"where": where}
        ) as entry:
            t = self._table(table, schema)
            stmt = delete(t).where(self._required_where(t, where, "deletes"))
            entry["sql"] = self._sql(stmt)
            with self._write_transaction(user) as conn:
                count = conn.execute(stmt).rowcount
                self._check_rowcount(count, max_rows, "delete")
            entry["rowcount"] = count
            return {"deleted": count}

    def execute_sql(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        user: str | None = None,
        client: str | None = None,
    ) -> dict:
        """Run arbitrary SQL (DDL/DML) in its own transaction. Not stamped and not row-limited."""
        with self.audit.record("execute_sql", user=user, client=client, sql=sql, params=params) as entry:
            if not sql or not sql.strip():
                raise QueryError("Empty statement.")
            with self._write_transaction(user) as conn:
                result = conn.execute(text(sql), params or {})
                if result.returns_rows:
                    out = self._rows(result, self.max_rows)
                    entry["rowcount"] = out["row_count"]
                    return out
                entry["rowcount"] = result.rowcount
                return {"rowcount": result.rowcount}
