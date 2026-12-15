"""MCP server exposing SQL read and CRUD tools."""

from __future__ import annotations

import argparse
import logging
import os
from typing import Any

from mcp.server.fastmcp import FastMCP

from .db import SQLDatabase

log = logging.getLogger("sql_mcpserver")

MODES = ("read", "crud")


def create_server(db: SQLDatabase, mode: str = "read") -> FastMCP:
    """Build the MCP server. Write tools are only registered when ``mode == "crud"``."""
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}, got {mode!r}")

    mcp = FastMCP(
        "sql-mcpserver",
        instructions=(
            "Tools for working with a SQL database. Start with list_tables and describe_table "
            "to learn the schema. Prefer select_rows / insert_rows / update_rows / delete_rows "
            "(parameterized, validated against the schema) over raw SQL. "
            f"Server mode: {mode}."
        ),
    )

    # ------------------------------------------------------------------ read
    @mcp.tool()
    def list_schemas() -> list[str]:
        """List the schemas (namespaces) in the database."""
        return db.list_schemas()

    @mcp.tool()
    def list_tables(schema: str | None = None) -> dict:
        """List tables and views. `schema` defaults to the connection's default schema."""
        return db.list_tables(schema)

    @mcp.tool()
    def describe_table(table: str, schema: str | None = None) -> dict:
        """Show columns, types, primary key, foreign keys and indexes for a table."""
        return db.describe_table(table, schema)

    @mcp.tool()
    def read_query(sql: str, params: dict[str, Any] | None = None, limit: int | None = None) -> dict:
        """Run a single read-only SQL query (SELECT / WITH / VALUES / SHOW).

        Use named bind parameters, e.g. sql="SELECT * FROM users WHERE id = :id",
        params={"id": 5}. Results are capped at `limit` (and the server max).
        """
        return db.read_query(sql, params, limit)

    @mcp.tool()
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

    if mode != "crud":
        return mcp

    # ----------------------------------------------------------------- write
    @mcp.tool()
    def insert_rows(table: str, rows: list[dict[str, Any]], schema: str | None = None) -> dict:
        """Insert one or more rows. Each row is {"column": value}. Dates may be ISO-8601 strings."""
        return db.insert_rows(table, rows, schema)

    @mcp.tool()
    def update_rows(
        table: str, values: dict[str, Any], where: dict[str, Any], schema: str | None = None
    ) -> dict:
        """Update rows matching `where` (same syntax as select_rows; must be non-empty)
        with `values` ({"column": new_value}). Returns the number of rows updated."""
        return db.update_rows(table, values, where, schema)

    @mcp.tool()
    def delete_rows(table: str, where: dict[str, Any], schema: str | None = None) -> dict:
        """Delete rows matching `where` (same syntax as select_rows; must be non-empty).
        Returns the number of rows deleted."""
        return db.delete_rows(table, where, schema)

    @mcp.tool()
    def execute_sql(sql: str, params: dict[str, Any] | None = None) -> dict:
        """Execute a single arbitrary SQL statement (DDL such as CREATE/ALTER, or DML) in its
        own transaction. Use named bind parameters (:name) for values. Prefer the structured
        tools when possible."""
        return db.execute_sql(sql, params)

    return mcp


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="MCP server for SQL databases (read / CRUD).")
    parser.add_argument(
        "--url",
        default=os.environ.get("DATABASE_URL"),
        help="SQLAlchemy database URL (env: DATABASE_URL).",
    )
    parser.add_argument(
        "--mode",
        choices=MODES,
        default=os.environ.get("SQL_MCP_MODE", "read"),
        help="'read' = read-only tools; 'crud' = also insert/update/delete/execute (env: SQL_MCP_MODE).",
    )
    parser.add_argument(
        "--max-rows",
        type=int,
        default=int(os.environ.get("SQL_MCP_MAX_ROWS", "1000")),
        help="Maximum rows returned by any query (env: SQL_MCP_MAX_ROWS).",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "sse", "streamable-http"),
        default=os.environ.get("SQL_MCP_TRANSPORT", "stdio"),
    )
    args = parser.parse_args(argv)

    if not args.url:
        parser.error("A database URL is required: pass --url or set DATABASE_URL.")

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    db = SQLDatabase(args.url, max_rows=args.max_rows)
    log.info("Starting sql-mcpserver (mode=%s, dialect=%s)", args.mode, db.engine.dialect.name)
    create_server(db, args.mode).run(transport=args.transport)


if __name__ == "__main__":
    main()
