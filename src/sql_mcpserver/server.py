"""MCP server exposing SQL read and CRUD tools."""

from __future__ import annotations

import argparse
import hmac
import ipaddress
import logging
import os
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from .audit import AuditLog
from .db import SQLDatabase

log = logging.getLogger("sql_mcpserver")

MODES = ("read", "crud")
TRANSPORTS = ("stdio", "sse", "streamable-http")

_READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
_INSERT = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
_UPDATE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False)
_DELETE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False)
_EXECUTE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)


def create_server(
    db: SQLDatabase,
    mode: str = "read",
    host: str = "127.0.0.1",
    port: int = 8000,
) -> FastMCP:
    """Build the MCP server. Write tools are only registered when ``mode == "crud"``;
    SQL Server dependency tools only when connected to SQL Server."""
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}, got {mode!r}")

    mcp = FastMCP(
        "sql-mcpserver",
        instructions=(
            "Tools for working with a SQL database. Start with list_tables and describe_table "
            "to learn the schema. Prefer select_rows / insert_rows / update_rows / delete_rows "
            "(parameterized, validated against the schema) over raw SQL. "
            f"Server mode: {mode}. Database: {db.dialect}."
        ),
        host=host,
        port=port,
    )

    def actor() -> str | None:
        """Who is calling, from the MCP session (never from tool arguments)."""
        parts = []
        try:
            ctx = mcp.get_context()
            params = ctx.session.client_params
            if params and params.clientInfo:
                parts.append(f"{params.clientInfo.name}/{params.clientInfo.version}")
            request = getattr(ctx.request_context, "request", None)
            client = getattr(request, "client", None)
            if client:
                parts.append(f"{client.host}:{client.port}")
        except Exception:  # outside a request (e.g. direct calls in tests)
            pass
        return " ".join(parts) or None

    # ------------------------------------------------------------------ read
    @mcp.tool(annotations=_READ)
    def list_schemas() -> list[str]:
        """List the schemas (namespaces) in the database."""
        return db.list_schemas()

    @mcp.tool(annotations=_READ)
    def list_tables(schema: str | None = None) -> dict:
        """List tables and views. `schema` defaults to the connection's default schema."""
        return db.list_tables(schema)

    @mcp.tool(annotations=_READ)
    def describe_table(table: str, schema: str | None = None) -> dict:
        """Show columns, types, primary key, foreign keys and indexes for a table."""
        return db.describe_table(table, schema)

    @mcp.tool(annotations=_READ)
    def read_query(sql: str, params: dict[str, Any] | None = None, limit: int | None = None) -> dict:
        """Run a single read-only SQL query (SELECT / WITH / VALUES / SHOW).

        Use named bind parameters, e.g. sql="SELECT * FROM users WHERE id = :id",
        params={"id": 5}. Results are capped at `limit` (and the server max).
        Statements that write or change state are rejected.
        """
        return db.read_query(sql, params, limit)

    @mcp.tool(annotations=_READ)
    def select_rows(
        table: str,
        columns: list[str] | None = None,
        where: dict[str, Any] | None = None,
        order_by: list[str] | None = None,
        limit: int | None = None,
        offset: int = 0,
        schema: str | None = None,
    ) -> dict:
        """Read rows from a table without writing SQL.

        where: {"col": value} for equality, {"col": null} for IS NULL, {"col": [1, 2]} for IN,
               or {"col": {">=": 10, "<": 20}}. Operators: =, !=, >, >=, <, <=, like,
               not like, in, not in, is null (true/false). Conditions are ANDed.
        order_by: column names; prefix with "-" for descending, e.g. ["-created_at", "id"].
        """
        return db.select_rows(table, columns, where, order_by, limit, offset, schema)

    @mcp.tool(annotations=_READ)
    def get_object_definition(name: str, schema: str | None = None) -> dict:
        """Show the source code of a view, stored procedure, function or trigger
        (on databases other than SQL Server: views only). `name` may be "schema.name"."""
        return db.get_object_definition(name, schema)

    if db.dialect == "mssql":

        @mcp.tool(annotations=_READ)
        def get_procedure_dependencies(name: str, schema: str | None = None) -> dict:
            """List the tables, views, procedures and functions that a stored procedure
            (or function, view, trigger) uses, and whether it reads, writes or executes each.
            `name` may be "schema.name"."""
            return db.get_procedure_dependencies(name, schema)

        @mcp.tool(annotations=_READ)
        def get_objects_referencing_table(table: str, schema: str | None = None) -> dict:
            """List the stored procedures, functions, views and triggers that reference a
            table, and whether each one reads or writes it. `table` may be "schema.name"."""
            return db.get_objects_referencing_table(table, schema)

    if mode != "crud":
        return mcp

    # ----------------------------------------------------------------- write
    @mcp.tool(annotations=_INSERT)
    def insert_rows(table: str, rows: list[dict[str, Any]], schema: str | None = None) -> dict:
        """Insert one or more rows. Each row is {"column": value}. Dates may be ISO-8601 strings."""
        return db.insert_rows(table, rows, schema, actor=actor())

    @mcp.tool(annotations=_UPDATE)
    def update_rows(
        table: str, values: dict[str, Any], where: dict[str, Any], schema: str | None = None
    ) -> dict:
        """Update rows matching `where` (same syntax as select_rows; must be non-empty)
        with `values` ({"column": new_value}). Returns the number of rows updated."""
        return db.update_rows(table, values, where, schema, actor=actor())

    @mcp.tool(annotations=_DELETE)
    def delete_rows(table: str, where: dict[str, Any], schema: str | None = None) -> dict:
        """Delete rows matching `where` (same syntax as select_rows; must be non-empty).
        Returns the number of rows deleted."""
        return db.delete_rows(table, where, schema, actor=actor())

    @mcp.tool(annotations=_EXECUTE)
    def execute_sql(sql: str, params: dict[str, Any] | None = None) -> dict:
        """Execute arbitrary SQL (DDL such as CREATE/ALTER, or DML) in its own transaction.
        Use named bind parameters (:name) for values. Prefer the structured tools when possible."""
        return db.execute_sql(sql, params, actor=actor())

    return mcp


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class BearerAuthMiddleware:
    """ASGI middleware that rejects HTTP requests without ``Authorization: Bearer <token>``."""

    def __init__(self, app, token: str):
        self.app = app
        self._expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            supplied = b""
            for key, value in scope.get("headers") or []:
                if key.lower() == b"authorization":
                    supplied = value
                    break
            if not hmac.compare_digest(supplied, self._expected):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                await send(
                    {
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"www-authenticate", b'Bearer realm="sql-mcpserver"'),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": b'{"error":"unauthorized"}'})
                return
        await self.app(scope, receive, send)


def is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def build_http_app(mcp: FastMCP, transport: str, token: str | None):
    app = mcp.streamable_http_app() if transport == "streamable-http" else mcp.sse_app()
    return BearerAuthMiddleware(app, token) if token else app


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> None:
    env = os.environ.get
    parser = argparse.ArgumentParser(description="MCP server for SQL databases (read / CRUD).")
    parser.add_argument("--url", default=env("DATABASE_URL"), help="SQLAlchemy database URL (env: DATABASE_URL).")
    parser.add_argument(
        "--mode",
        choices=MODES,
        default=env("SQL_MCP_MODE", "read"),
        help="'read' = read-only tools; 'crud' = also insert/update/delete/execute (env: SQL_MCP_MODE).",
    )
    parser.add_argument(
        "--max-rows",
        type=int,
        default=int(env("SQL_MCP_MAX_ROWS", "1000")),
        help="Maximum rows returned by any query (env: SQL_MCP_MAX_ROWS).",
    )
    parser.add_argument(
        "--audit-log",
        default=env("SQL_MCP_AUDIT_LOG"),
        help="File to append a JSON line to for every write attempt (env: SQL_MCP_AUDIT_LOG).",
    )
    parser.add_argument("--transport", choices=TRANSPORTS, default=env("SQL_MCP_TRANSPORT", "stdio"))
    parser.add_argument("--host", default=env("SQL_MCP_HOST", "127.0.0.1"), help="HTTP bind address (env: SQL_MCP_HOST).")
    parser.add_argument("--port", type=int, default=int(env("SQL_MCP_PORT", "8000")), help="HTTP port (env: SQL_MCP_PORT).")
    parser.add_argument(
        "--auth-token",
        default=env("SQL_MCP_AUTH_TOKEN"),
        help="Require 'Authorization: Bearer <token>' on HTTP. Prefer the env var SQL_MCP_AUTH_TOKEN, "
        "since command-line arguments are visible to other users of the machine.",
    )
    args = parser.parse_args(argv)

    if not args.url:
        parser.error("A database URL is required: pass --url or set DATABASE_URL.")
    if args.max_rows < 1:
        parser.error("--max-rows must be at least 1.")
    http = args.transport != "stdio"
    if http and not args.auth_token and not is_loopback(args.host):
        parser.error(
            f"Refusing to listen on {args.host} without authentication. "
            "Set SQL_MCP_AUTH_TOKEN, or bind to 127.0.0.1."
        )

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if args.auth_token and not http:
        log.warning("--auth-token is ignored for the stdio transport.")

    db = SQLDatabase(args.url, max_rows=args.max_rows, audit=AuditLog(args.audit_log))
    mcp = create_server(db, args.mode, host=args.host, port=args.port)
    log.info(
        "Starting sql-mcpserver (mode=%s, dialect=%s, transport=%s%s, write log=%s)",
        args.mode,
        db.dialect,
        args.transport,
        f" on {args.host}:{args.port}" + (" with token" if args.auth_token else "") if http else "",
        args.audit_log or "off",
    )
    try:
        if not http:
            mcp.run(transport="stdio")
        else:
            import uvicorn

            uvicorn.run(build_http_app(mcp, args.transport, args.auth_token), host=args.host, port=args.port)
    finally:
        db.audit.close()


if __name__ == "__main__":
    main()
