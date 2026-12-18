"""MCP server exposing SQL read and CRUD tools, with per-user authentication and rights."""

from __future__ import annotations

import argparse
import getpass
import hmac
import ipaddress
import logging
import os
import threading
from contextvars import ContextVar
from typing import Any, Callable

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from .audit import AuditLog
from .authz import UNRESTRICTED, AccessDenied, Policy, PolicyError, Principal, generate_key, load_policy
from .db import SQLDatabase

log = logging.getLogger("sql_mcpserver")

MODES = ("read", "crud")
TRANSPORTS = ("stdio", "sse", "streamable-http")
SCOPE_KEY = "sql_mcpserver.principal"

_READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
_INSERT = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
_UPDATE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False)
_DELETE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False)
_EXECUTE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)

# Which tools a user may see and call at all. Table-level rights are checked inside the tools.
TOOL_RIGHTS: dict[str, Callable[[Principal], bool]] = {
    "list_schemas": lambda p: True,
    "list_tables": lambda p: True,
    "describe_table": lambda p: True,
    "select_rows": lambda p: p.has_action("select"),
    "read_query": lambda p: p.unrestricted or p.read_query,
    "get_object_definition": lambda p: p.unrestricted or p.catalog,
    "get_procedure_dependencies": lambda p: p.unrestricted or p.catalog,
    "get_objects_referencing_table": lambda p: p.unrestricted or p.catalog,
    "insert_rows": lambda p: p.has_action("insert"),
    "update_rows": lambda p: p.has_action("update"),
    "delete_rows": lambda p: p.has_action("delete"),
    "execute_sql": lambda p: p.unrestricted or p.execute_sql,
}


def tool_allowed(p: Principal, name: str) -> bool:
    rule = TOOL_RIGHTS.get(name)
    return bool(rule and rule(p))


_current: ContextVar[Principal | None] = ContextVar("sql_mcpserver_principal", default=None)


class Gate:
    """Works out who is calling: from the HTTP request (set by ApiKeyAuthMiddleware),
    or, for stdio, the user resolved when the server started."""

    def __init__(self, policy: Policy | None, local: Principal | None = None):
        self.policy = policy
        self.local = local

    def principal(self, mcp: FastMCP) -> Principal:
        if self.policy is None:
            return UNRESTRICTED
        request = None
        try:
            request = mcp.get_context().request_context.request
        except (ValueError, LookupError, AttributeError):
            pass
        if request is not None:
            p = request.scope.get(SCOPE_KEY)
            if p is None or not p.is_active():
                raise AccessDenied("Not authenticated: send 'Authorization: Bearer <your key>'.")
            return p
        if self.local is not None and self.local.is_active():
            return self.local
        raise AccessDenied("Not authenticated.")


class SecureFastMCP(FastMCP):
    """FastMCP that shows each user only the tools they may use and checks every call."""

    def __init__(self, *args, gate: Gate, **kwargs):
        self.gate = gate  # must exist before FastMCP registers its handlers
        self.on_denied: Callable[[Principal | None, str, str], None] | None = None
        super().__init__(*args, **kwargs)

    def _denied(self, p: Principal | None, tool: str, exc: AccessDenied) -> None:
        if self.on_denied:
            self.on_denied(p, tool, str(exc))

    async def list_tools(self):
        tools = await super().list_tools()
        try:
            p = self.gate.principal(self)
        except AccessDenied:
            return []
        return [t for t in tools if tool_allowed(p, t.name)]

    async def call_tool(self, name: str, arguments: dict[str, Any]):
        try:
            p = self.gate.principal(self)
        except AccessDenied as exc:
            self._denied(None, name, exc)
            raise
        if not tool_allowed(p, name):
            exc = AccessDenied(f"User '{p.name}' is not allowed to use {name}.")
            self._denied(p, name, exc)
            raise exc
        token = _current.set(p)
        try:
            return await super().call_tool(name, arguments)
        finally:
            _current.reset(token)


class Databases:
    """The default connection plus one per distinct role login (database_url_env)."""

    def __init__(self, default: SQLDatabase, factory: Callable[[str], SQLDatabase] | None = None):
        self.default = default
        self._factory = factory or (
            lambda url: SQLDatabase(url, max_rows=default.max_rows, audit=default.audit, stamp=default.stamp)
        )
        self._by_url: dict[str, SQLDatabase] = {}
        self._lock = threading.Lock()

    def for_principal(self, p: Principal) -> SQLDatabase:
        if not p.database_url:
            return self.default
        with self._lock:
            db = self._by_url.get(p.database_url)
            if db is None:
                db = self._by_url[p.database_url] = self._factory(p.database_url)
            return db

    def dispose(self) -> None:
        for db in [self.default, *self._by_url.values()]:
            db.engine.dispose()


def create_server(
    db: SQLDatabase,
    mode: str = "read",
    host: str = "127.0.0.1",
    port: int = 8000,
    policy: Policy | None = None,
    local_principal: Principal | None = None,
    databases: Databases | None = None,
) -> SecureFastMCP:
    """Build the MCP server.

    Without a policy every caller may use every tool the mode allows. With a policy
    (users file) each caller must authenticate and is limited to their roles' rights.
    Write tools are only registered when ``mode == "crud"``; SQL Server dependency
    tools only when connected to SQL Server.
    """
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}, got {mode!r}")
    if policy is not None:
        db.stamp = dict(policy.stamp)
    dbs = databases or Databases(db)

    mcp = SecureFastMCP(
        "sql-mcpserver",
        gate=Gate(policy, local_principal),
        instructions=(
            "Tools for working with a SQL database. Start with list_tables and describe_table "
            "to learn the schema. Prefer select_rows / insert_rows / update_rows / delete_rows "
            "(parameterized, validated against the schema) over raw SQL. "
            f"Server mode: {mode}. Database: {db.dialect}."
            + (" Access is per user: tools and tables you are not allowed to use are hidden or refused." if policy else "")
        ),
        host=host,
        port=port,
    )

    def me() -> Principal:
        p = _current.get()
        if p is None:  # only reachable when a tool function is called outside call_tool
            if policy is None:
                return UNRESTRICTED
            raise AccessDenied("Not authenticated.")
        return p

    def user_of(p: Principal) -> str | None:
        return None if p.unrestricted else p.name

    def client() -> str | None:
        """The calling app and address, from the MCP session (never from tool arguments)."""
        parts = []
        try:
            ctx = mcp.get_context()
            params = ctx.session.client_params
            if params and params.clientInfo:
                parts.append(f"{params.clientInfo.name}/{params.clientInfo.version}")
            request = getattr(ctx.request_context, "request", None)
            addr = getattr(request, "client", None)
            if addr:
                parts.append(f"{addr.host}:{addr.port}")
        except Exception:  # outside a request (e.g. direct calls in tests)
            pass
        return " ".join(parts) or None

    def on_denied(p: Principal | None, tool: str, message: str, table: str | None = None) -> None:
        dbs.default.audit.write(
            {"tool": tool, "user": p.name if p else None, "client": client(), "table": table,
             "status": "denied", "error": message}
        )
        log.warning("Access denied: %s", message)

    mcp.on_denied = on_denied

    def guard(p: Principal, action: str, schema: str, table: str, tool: str) -> None:
        try:
            p.check(action, schema, table)
        except AccessDenied as exc:
            on_denied(p, tool, str(exc), f"{schema}.{table}")
            raise

    def target(table: str, schema: str | None) -> tuple[Principal, SQLDatabase, str]:
        p = me()
        d = dbs.for_principal(p)
        return p, d, schema or d.default_schema

    # ------------------------------------------------------------------ read
    @mcp.tool(annotations=_READ)
    def list_schemas() -> list[str]:
        """List the schemas (namespaces) in the database."""
        p = me()
        return [s for s in dbs.for_principal(p).list_schemas() if p.can_see_schema(s)]

    @mcp.tool(annotations=_READ)
    def list_tables(schema: str | None = None) -> dict:
        """List tables and views. `schema` defaults to the connection's default schema."""
        p, d, s = target("", schema)
        res = d.list_tables(schema)
        res["tables"] = [t for t in res["tables"] if p.can_see(s, t)]
        res["views"] = [v for v in res["views"] if p.can_see(s, v)]
        return res

    @mcp.tool(annotations=_READ)
    def describe_table(table: str, schema: str | None = None) -> dict:
        """Show columns, types, primary key, foreign keys and indexes for a table."""
        p, d, s = target(table, schema)
        if not p.can_see(s, table):
            exc = AccessDenied(f"User '{p.name}' has no rights on {s}.{table}.")
            on_denied(p, "describe_table", str(exc), f"{s}.{table}")
            raise exc
        return d.describe_table(table, schema)

    @mcp.tool(annotations=_READ)
    def read_query(sql: str, params: dict[str, Any] | None = None, limit: int | None = None) -> dict:
        """Run a single read-only SQL query (SELECT / WITH / VALUES / SHOW).

        Use named bind parameters, e.g. sql="SELECT * FROM users WHERE id = :id",
        params={"id": 5}. Results are capped at `limit` (and the server max).
        Statements that write or change state are rejected.
        """
        return dbs.for_principal(me()).read_query(sql, params, limit)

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
        p, d, s = target(table, schema)
        guard(p, "select", s, table, "select_rows")
        return d.select_rows(table, columns, where, order_by, limit, offset, schema)

    @mcp.tool(annotations=_READ)
    def get_object_definition(name: str, schema: str | None = None) -> dict:
        """Show the source code of a view, stored procedure, function or trigger
        (on databases other than SQL Server: views only). `name` may be "schema.name"."""
        return dbs.for_principal(me()).get_object_definition(name, schema)

    if db.dialect == "mssql":

        @mcp.tool(annotations=_READ)
        def get_procedure_dependencies(name: str, schema: str | None = None) -> dict:
            """List the tables, views, procedures and functions that a stored procedure
            (or function, view, trigger) uses, and whether it reads, writes or executes each.
            `name` may be "schema.name"."""
            return dbs.for_principal(me()).get_procedure_dependencies(name, schema)

        @mcp.tool(annotations=_READ)
        def get_objects_referencing_table(table: str, schema: str | None = None) -> dict:
            """List the stored procedures, functions, views and triggers that reference a
            table, and whether each one reads or writes it. `table` may be "schema.name"."""
            return dbs.for_principal(me()).get_objects_referencing_table(table, schema)

    if mode != "crud":
        return mcp

    # ----------------------------------------------------------------- write
    @mcp.tool(annotations=_INSERT)
    def insert_rows(table: str, rows: list[dict[str, Any]], schema: str | None = None) -> dict:
        """Insert one or more rows. Each row is {"column": value}. Dates may be ISO-8601 strings."""
        p, d, s = target(table, schema)
        guard(p, "insert", s, table, "insert_rows")
        return d.insert_rows(table, rows, schema, user=user_of(p), client=client(), max_rows=p.max_rows_per_write)

    @mcp.tool(annotations=_UPDATE)
    def update_rows(
        table: str, values: dict[str, Any], where: dict[str, Any], schema: str | None = None
    ) -> dict:
        """Update rows matching `where` (same syntax as select_rows; must be non-empty)
        with `values` ({"column": new_value}). Returns the number of rows updated."""
        p, d, s = target(table, schema)
        guard(p, "update", s, table, "update_rows")
        return d.update_rows(
            table, values, where, schema, user=user_of(p), client=client(), max_rows=p.max_rows_per_write
        )

    @mcp.tool(annotations=_DELETE)
    def delete_rows(table: str, where: dict[str, Any], schema: str | None = None) -> dict:
        """Delete rows matching `where` (same syntax as select_rows; must be non-empty).
        Returns the number of rows deleted."""
        p, d, s = target(table, schema)
        guard(p, "delete", s, table, "delete_rows")
        return d.delete_rows(table, where, schema, user=user_of(p), client=client(), max_rows=p.max_rows_per_write)

    @mcp.tool(annotations=_EXECUTE)
    def execute_sql(sql: str, params: dict[str, Any] | None = None) -> dict:
        """Execute arbitrary SQL (DDL such as CREATE/ALTER, or DML) in its own transaction.
        Use named bind parameters (:name) for values. Prefer the structured tools when possible."""
        p = me()
        return dbs.for_principal(p).execute_sql(sql, params, user=user_of(p), client=client())

    return mcp


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def _bearer(scope) -> bytes:
    for key, value in scope.get("headers") or []:
        if key.lower() == b"authorization":
            return value
    return b""


async def _reject(scope, send) -> None:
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


class BearerAuthMiddleware:
    """Single shared token (no users file): rejects requests without ``Authorization: Bearer <token>``."""

    def __init__(self, app, token: str):
        self.app = app
        self._expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket") and not hmac.compare_digest(_bearer(scope), self._expected):
            await _reject(scope, send)
            return
        await self.app(scope, receive, send)


class ApiKeyAuthMiddleware:
    """Per-user keys from the users file: identifies the caller and attaches them to the request."""

    def __init__(self, app, policy: Policy):
        self.app = app
        self.policy = policy

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            header = _bearer(scope).decode("latin-1")
            key = header[7:].strip() if header[:7].lower() == "bearer " else None
            p = self.policy.authenticate_key(key)
            if p is None:
                await _reject(scope, send)
                return
            scope[SCOPE_KEY] = p
        await self.app(scope, receive, send)


def is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def build_http_app(mcp: FastMCP, transport: str, token: str | None = None, policy: Policy | None = None):
    app = mcp.streamable_http_app() if transport == "streamable-http" else mcp.sse_app()
    if policy is not None:
        return ApiKeyAuthMiddleware(app, policy)
    if token:
        return BearerAuthMiddleware(app, token)
    return app


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def resolve_local_user(policy: Policy, environ=os.environ) -> Principal | None:
    """For stdio: authenticate with SQL_MCP_API_KEY if set, otherwise by the OS login."""
    key = environ.get("SQL_MCP_API_KEY")
    if key:
        return policy.authenticate_key(key)
    return policy.authenticate_os_user(getpass.getuser(), environ.get("USERDOMAIN"))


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
        "--users-file",
        default=env("SQL_MCP_USERS_FILE"),
        help="TOML file of users, roles and rights; turns on per-user authentication (env: SQL_MCP_USERS_FILE).",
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
        help="Single shared HTTP token, when there is no users file. Prefer the env var SQL_MCP_AUTH_TOKEN, "
        "since command-line arguments are visible to other users of the machine.",
    )
    parser.add_argument(
        "--generate-key", action="store_true", help="Print a new user API key and the hash to put in the users file, then exit."
    )
    args = parser.parse_args(argv)

    if args.generate_key:
        key, digest = generate_key()
        print(f"API key (give this to the user, it is not stored):  {key}")
        print(f'key_sha256 (put this in the users file):            "{digest}"')
        return

    if not args.url:
        parser.error("A database URL is required: pass --url or set DATABASE_URL.")
    if args.max_rows < 1:
        parser.error("--max-rows must be at least 1.")
    if args.users_file and args.auth_token:
        parser.error("Use either a users file (per-user keys) or --auth-token (one shared token), not both.")

    policy = None
    if args.users_file:
        try:
            policy = load_policy(args.users_file)
        except PolicyError as exc:
            parser.error(str(exc))

    http = args.transport != "stdio"
    if http and policy is None and not args.auth_token and not is_loopback(args.host):
        parser.error(
            f"Refusing to listen on {args.host} without authentication. "
            "Use a users file, set SQL_MCP_AUTH_TOKEN, or bind to 127.0.0.1."
        )

    local = None
    if policy is not None and not http:
        local = resolve_local_user(policy)
        if local is None:
            who = "SQL_MCP_API_KEY" if env("SQL_MCP_API_KEY") else f"OS user {env('USERDOMAIN', '')}\\{getpass.getuser()}"
            parser.error(f"Not authorized: {who} does not match an active user in {args.users_file}.")

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if args.auth_token and not http:
        log.warning("--auth-token is ignored for the stdio transport.")

    audit = AuditLog(args.audit_log)
    db = SQLDatabase(args.url, max_rows=args.max_rows, audit=audit, stamp=policy.stamp if policy else None)
    databases = Databases(db)
    mcp = create_server(db, args.mode, host=args.host, port=args.port, policy=policy, local_principal=local, databases=databases)
    log.info(
        "Starting sql-mcpserver (mode=%s, dialect=%s, transport=%s%s, auth=%s, write log=%s)",
        args.mode,
        db.dialect,
        args.transport,
        f" on {args.host}:{args.port}" if http else "",
        (f"users file ({len(policy.principals)} users)" + (f", local user {local.name}" if local else ""))
        if policy
        else ("shared token" if args.auth_token and http else "none"),
        args.audit_log or "off",
    )
    try:
        if not http:
            mcp.run(transport="stdio")
        else:
            import uvicorn

            uvicorn.run(
                build_http_app(mcp, args.transport, args.auth_token, policy), host=args.host, port=args.port
            )
    finally:
        audit.close()
        databases.dispose()


if __name__ == "__main__":
    main()
