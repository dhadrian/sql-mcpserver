# sql-mcpserver

An MCP server that lets an AI assistant read from and, if you allow it, write to a SQL database.
It runs on SQLAlchemy, so it works with **SQL Server, PostgreSQL, MySQL/MariaDB, SQLite**
and any other database SQLAlchemy supports.

## Modes

| Mode | Tools |
|------|-------|
| `read` (default) | `list_schemas`, `list_tables`, `describe_table`, `read_query`, `select_rows`, `get_object_definition`, and on SQL Server also `get_procedure_dependencies` and `get_objects_referencing_table` |
| `crud` | everything in `read`, plus `insert_rows`, `update_rows`, `delete_rows`, `execute_sql` |

In `read` mode the write tools are not registered at all, so the client never sees them.
Every tool is marked read-only or destructive, so clients that support MCP tool hints can ask before destructive calls.

## Install

```bash
pip install -e .            # core
pip install -e ".[mssql]"   # + pyodbc for SQL Server   (also: postgres, mysql, dev)
```

## Run

```bash
sql-mcpserver --url "<sqlalchemy-url>" --mode crud
# or: python -m sql_mcpserver ...
```

| Flag | Env var | Default | |
|------|---------|---------|---|
| `--url` | `DATABASE_URL` | *(required)* | SQLAlchemy URL |
| `--mode` | `SQL_MCP_MODE` | `read` | `read` or `crud` |
| `--max-rows` | `SQL_MCP_MAX_ROWS` | `1000` | cap on rows returned by any query |
| `--audit-log` | `SQL_MCP_AUDIT_LOG` | off | file to append a JSON line to for every write |
| `--transport` | `SQL_MCP_TRANSPORT` | `stdio` | `stdio`, `streamable-http` or `sse` |
| `--host` | `SQL_MCP_HOST` | `127.0.0.1` | HTTP bind address |
| `--port` | `SQL_MCP_PORT` | `8000` | HTTP port |
| `--auth-token` | `SQL_MCP_AUTH_TOKEN` | none | bearer token required on HTTP (use the env var: command-line arguments are visible to other users of the machine) |

### Example URLs

```text
SQL Server (Windows auth): mssql+pyodbc://@MYSERVER/MyDb?driver=ODBC+Driver+18+for+SQL+Server&trusted_connection=yes&TrustServerCertificate=yes
SQL Server (SQL login):    mssql+pyodbc://user:pass@MYSERVER:1433/MyDb?driver=ODBC+Driver+18+for+SQL+Server&TrustServerCertificate=yes
SQL Server (LocalDB / named instance, via a raw ODBC string, URL-encoded):
                           mssql+pyodbc:///?odbc_connect=DRIVER%3D%7BODBC+Driver+17+for+SQL+Server%7D%3BSERVER%3D%28localdb%29%5CMSSQLLocalDB%3BDATABASE%3DMyDb%3BTrusted_Connection%3Dyes
PostgreSQL:                postgresql+psycopg://user:pass@localhost:5432/mydb
MySQL:                     mysql+pymysql://user:pass@localhost:3306/mydb
SQLite:                    sqlite:///C:/data/app.db
```

URL-encode special characters in passwords (for example `@` becomes `%40`).

## Connect a client

**Claude Code (stdio)**

```bash
claude mcp add sql -e DATABASE_URL="<url>" -e SQL_MCP_MODE=crud -- python -m sql_mcpserver
```

**Claude Desktop / other clients** (`claude_desktop_config.json`, `.mcp.json`, ...)

```json
{
  "mcpServers": {
    "sql": {
      "command": "python",
      "args": ["-m", "sql_mcpserver"],
      "env": {
        "DATABASE_URL": "mssql+pyodbc://@MYSERVER/MyDb?driver=ODBC+Driver+18+for+SQL+Server&trusted_connection=yes&TrustServerCertificate=yes",
        "SQL_MCP_MODE": "read"
      }
    }
  }
}
```

If you haven't run `pip install -e .`, also add `"PYTHONPATH": "<repo>/src"` to `env`.

**Over HTTP** (Cursor, remote agents, several clients sharing one server)

```bash
# PowerShell: $env:SQL_MCP_AUTH_TOKEN = "<long random string>"
export SQL_MCP_AUTH_TOKEN="<long random string>"
sql-mcpserver --url "<url>" --transport streamable-http --host 127.0.0.1 --port 8009
```

```json
{
  "mcpServers": {
    "sql": {
      "type": "http",
      "url": "http://127.0.0.1:8009/mcp",
      "headers": { "Authorization": "Bearer <long random string>" }
    }
  }
}
```

The server refuses to listen on anything other than a loopback address (`127.0.0.1`, `localhost`, `::1`)
unless a token is set. A token does not encrypt traffic: across a network, put the server behind HTTPS.

## Tools

- **`list_schemas`**: lists the schemas in the database.
- **`list_tables(schema?)`**: lists the tables and views.
- **`describe_table(table, schema?)`**: shows columns, types, the primary key, foreign keys and indexes.
- **`read_query(sql, params?, limit?)`**: runs one `SELECT`/`WITH`/`VALUES`/`SHOW` statement with named binds, for example `WHERE id = :id`.
- **`select_rows(table, columns?, where?, order_by?, limit?, offset?, schema?)`**: reads rows without writing SQL.
- **`get_object_definition(name, schema?)`**: shows the source of a view, stored procedure, function or trigger. On databases other than SQL Server it covers views only.
- **`get_procedure_dependencies(name, schema?)`** *(SQL Server)*: lists the tables, views, procedures and functions a procedure (or function, view, trigger) uses, each marked `read`, `write`, `read/write`, `execute` or `reference`.
- **`get_objects_referencing_table(table, schema?)`** *(SQL Server)*: lists the procedures, functions, views and triggers that use a table, with whether each reads or writes it.
- **`insert_rows(table, rows, schema?)`**: inserts one or more rows. If you insert a single row, it also returns that row's primary key.
- **`update_rows(table, values, where, schema?)`**: updates the matching rows. `where` must not be empty.
- **`delete_rows(table, where, schema?)`**: deletes the matching rows. `where` must not be empty.
- **`execute_sql(sql, params?)`**: runs any SQL (DDL or DML) in its own transaction.

Names can be passed as `name` + `schema`, or as `schema.name` / `[schema].[name]`.

### `where` syntax

```jsonc
{"status": "active"}                 // =
{"deleted_at": null}                 // IS NULL
{"id": [1, 2, 3]}                    // IN
{"age": {">=": 18, "<": 65}}         // operators, ANDed
{"name": {"like": "A%"}}
{"email": {"is null": false}}        // IS NOT NULL
```

Operators: `=`, `!=`, `<>`, `>`, `>=`, `<`, `<=`, `like`, `not like`, `in`, `not in`, `is null`.
`in` / `not in` take a list; `is null` takes `true` or `false`; an empty condition such as `{"age": {}}` is an error.
`order_by` takes column names. Put `-` in front for descending order, for example `["-created_at", "id"]`.
You can pass dates as ISO-8601 strings.

## Write log

With `--audit-log writes.jsonl`, every write attempt (successful or not) appends one JSON line:

```json
{"ts": "2026-12-15T06:15:04.544+00:00", "tool": "update_rows", "table": "orders", "actor": "claude-code/2.1.0 127.0.0.1:55776",
 "params": {"values": {"status": "shipped"}, "where": {"id": 42}}, "sql": "UPDATE orders SET status=? WHERE orders.id = ?",
 "rowcount": 1, "status": "ok", "duration_ms": 12.4}
```

- `actor` comes from the MCP session (the client's name and version, plus its address over HTTP). It is never taken from tool arguments, so the AI cannot fill it in.
- Long values are shortened to 200 characters and at most 50 rows are logged per insert. The log still contains your data, so protect the file accordingly.
- The file rotates at 10 MB and keeps 5 old files. Reads are not logged.

## Safety

- Table and column names are checked against the reflected schema. Values are always sent as bound parameters, and the SQL Server catalog tools bind object names too.
- `read_query` is protected three ways:
  1. **A SQL scanner** reads the query the way the database would. It follows that database's rules for strings, quoted identifiers and comments: nested comments on SQL Server and PostgreSQL, `#` comments and backslash escapes on MySQL, dollar quotes on PostgreSQL. A comment marker inside a string can't hide anything. The scanner rejects multiple statements, statements that write or change state (anywhere in the query, because SQL Server doesn't need semicolons between statements), `SELECT ... INTO`, side-effect functions such as `nextval`, `pg_sleep`, `xp_cmdshell` and `OPENQUERY`, and anything it can't parse, such as unterminated strings or MySQL `/*! */` comments.
  2. **A database-enforced read-only transaction** where the database supports one: PostgreSQL (`READ ONLY`), MySQL/MariaDB (`START TRANSACTION READ ONLY`) and SQLite (`query_only`).
  3. **A transaction that is always rolled back.**
- `update_rows` and `delete_rows` require a real `where`. To change or delete every row in a table, use `execute_sql`, which is only available in `crud` mode.
- Results are capped at `--max-rows`. If a result is cut off, the response includes `"truncated": true`.
- Over HTTP the server binds to `127.0.0.1` by default and will not bind to a public address without a bearer token.
- **For a hard guarantee, give the server a database login that only has the permissions you want**, for example `db_datareader` on SQL Server for `read` mode. SQL Server has no read-only transactions, so there the scanner and the rollback are the only protections besides the login's permissions.

## Tests

```bash
pip install -e ".[dev]"
pytest
```

The SQL Server integration tests run only when `SQL_MCP_TEST_MSSQL_URL` points at a disposable database.
They create a temporary schema and drop it afterwards:

```powershell
$env:SQL_MCP_TEST_MSSQL_URL = "mssql+pyodbc:///?odbc_connect=DRIVER%3D%7BODBC+Driver+17+for+SQL+Server%7D%3BSERVER%3D%28localdb%29%5CMSSQLLocalDB%3BDATABASE%3Dmcp_test%3BTrusted_Connection%3Dyes"
pytest tests/test_mssql.py
```
