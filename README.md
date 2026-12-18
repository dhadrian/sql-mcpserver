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

## Try it from the terminal

```powershell
python -m venv .venv
.venv\Scripts\activate                 # cmd and PowerShell; macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
python examples/setup_demo.py          # demo/demo.db, demo/users.toml, demo/keys.txt (prints keys for alice, bob, root)

# terminal 1: the server
sql-mcpserver --url sqlite:///demo/demo.db --users-file demo/users.toml --mode crud --transport streamable-http --audit-log demo/writes.jsonl

# terminal 2: call it as different users
python examples/client.py --key <alice key> tools
python examples/client.py --key <alice key> call insert_rows table=orders rows.0.item=staples rows.0.qty=4
python examples/client.py --key <alice key> call update_rows table=orders values.qty=5 where.item=staples
python examples/client.py --key <alice key> call delete_rows table=orders where.item=staples      # refused: no delete right
python examples/client.py --key <bob key> call read_query "sql=SELECT item, qty, updated_by FROM orders"
type demo\writes.jsonl
```

`examples/client.py` takes `key=value` arguments. Dots build nested objects, and numbers make lists, so `values.qty=5 where.item=staples`
becomes `{"values": {"qty": 5}, "where": {"item": "staples"}}` and `rows.0.item=staples` becomes `{"rows": [{"item": "staples"}]}`. No JSON quoting is needed in any shell. Run `python examples/client.py -h` for stdio mode.
The **MCP Inspector** gives you a browser UI: `npx @modelcontextprotocol/inspector@0.15.0 sql-mcpserver --url sqlite:///demo/demo.db --users-file demo/users.toml --mode crud`
(Node 20; the 2.x Inspector needs Node 22 or later).

Build a wheel to install elsewhere: `pip install build` then `python -m build`. This writes `dist/sql_mcpserver-<version>-py3-none-any.whl`, which you install with `pip install <file>.whl`.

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
| `--users-file` | `SQL_MCP_USERS_FILE` | none | users, roles and rights (TOML); turns on per-user authentication |
| `--audit-log` | `SQL_MCP_AUDIT_LOG` | off | file to append a JSON line to for every write and every refused call |
| `--transport` | `SQL_MCP_TRANSPORT` | `stdio` | `stdio`, `streamable-http` or `sse` |
| `--host` | `SQL_MCP_HOST` | `127.0.0.1` | HTTP bind address |
| `--port` | `SQL_MCP_PORT` | `8000` | HTTP port |
| `--auth-token` | `SQL_MCP_AUTH_TOKEN` | none | one shared bearer token for HTTP, when there is no users file (use the env var: command-line arguments are visible to other users of the machine) |
| `--generate-key` | | | print a new user key and the hash for the users file, then exit |
| | `SQL_MCP_API_KEY` | | stdio only: log in with a user key instead of the Windows/OS login |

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

## Users, roles and rights

Without a users file, anyone who can reach the server can use every tool its mode allows. With
`--users-file users.toml`, every caller has to prove who they are, and can only do what their roles allow.

```toml
# Columns the server fills in itself on every insert/update (only in tables that have them).
# Callers can't set these columns, so nobody can claim someone else made a change.
[stamp]
created_by = "created_by"
created_at = "created_at"
updated_by = "updated_by"
updated_at = "updated_at"

[roles.reader]
grants = [{ tables = ["*"], actions = ["select"] }]

[roles.sales_clerk]
grants = [{ tables = ["sales.*"], actions = ["select", "insert", "update"] }]
denies = [{ tables = ["sales.payments"], actions = ["update", "delete"] }]   # a deny always wins
max_rows_per_write = 50                    # bigger updates/deletes are rolled back and refused
database_url_env = "SQL_MCP_URL_CLERK"     # optional: this role connects with its own database login

[roles.dba]
grants = [{ tables = ["*"], actions = ["select", "insert", "update", "delete"] }]
read_query = true     # raw SELECT through read_query
catalog = true        # procedure/view source and dependency tools
execute_sql = true    # arbitrary SQL, DDL included

[users.alice]
roles = ["sales_clerk"]
key_sha256 = "3f1c..."          # from: sql-mcpserver --generate-key
os_users = ["CORP\\alice"]      # stdio: alice may start the server under this Windows login
expires = 2027-06-30            # optional
disabled = false                # optional: set true to cut someone off
```

- **Logging in.** Over HTTP, each user sends their own key (`Authorization: Bearer <key>`). The server checks it on *every* request, so one user can't use another user's session. Only a hash of each key is stored. For stdio, the server checks who started it: the Windows/OS login listed in `os_users`, or a key in `SQL_MCP_API_KEY`. If neither matches an active user, it won't start.
- **Rights.**
  - Actions are `select`, `insert`, `update` and `delete`, granted on `schema.table` patterns (`dbo.orders`, `sales.*`, `*`).
  - Users only see the tools and tables they have rights to. Anything else is refused and logged with `"status": "denied"`.
  - `read_query`, `execute_sql` and the catalog tools are off unless a role turns them on. Raw SQL can reach any table the database login can, so give these only to trusted roles, or use a separate database login for that role.
- **Who changed what.** Each change is recorded in three places:
  1. **On the record**, in the `[stamp]` columns.
  2. **In the write log**, under `user`.
  3. **In the database session**, for your own triggers and audit tables: `SESSION_CONTEXT(N'mcp_user')` on SQL Server, `current_setting('mcp.user', true)` on PostgreSQL, `@mcp_user` on MySQL. For example:

  ```sql
  CREATE TRIGGER sales.tr_orders_audit ON sales.orders AFTER INSERT, UPDATE, DELETE AS
    INSERT INTO sales.orders_audit (order_id, changed_by, changed_at)
    SELECT COALESCE(i.id, d.id), CAST(SESSION_CONTEXT(N'mcp_user') AS nvarchar(128)), SYSUTCDATETIME()
    FROM inserted i FULL JOIN deleted d ON i.id = d.id;
  ```

- **Database rights.** A role can connect with its own login (`database_url_env`), so SQL Server enforces the same limits too: for example `db_datareader` for readers, and `INSERT, UPDATE` on `sales` only for clerks.

Restart the server after editing the users file. `execute_sql` is not stamped or row-limited. It is still logged with the user's name and passes the name to the session, but keep it for admins.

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

With `--audit-log writes.jsonl`, every write attempt (successful or not) and every refused call appends one JSON line:

```json
{"ts": "2026-12-15T06:15:04.544+00:00", "tool": "update_rows", "user": "alice", "client": "claude-code/2.1.0 127.0.0.1:55776",
 "table": "orders", "params": {"values": {"status": "shipped"}, "where": {"id": 42}},
 "sql": "UPDATE orders SET status=?, updated_by=?, updated_at=? WHERE orders.id = ?", "rowcount": 1, "status": "ok", "duration_ms": 12.4}
{"ts": "2026-12-15T06:16:10.102+00:00", "tool": "delete_rows", "user": "alice", "client": "claude-code/2.1.0 127.0.0.1:55776",
 "table": "sales.payments", "status": "denied", "error": "User 'alice' is not allowed to delete on sales.payments."}
```

- `user` is the authenticated user (needs a users file). `client` comes from the MCP session: the client's name and version, plus its address over HTTP. Neither is ever taken from tool arguments, so the AI can't fill them in.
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
- With a users file, each caller is authenticated on every request and limited to their roles. Refused calls are logged, and stamp columns can't be set by callers.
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
