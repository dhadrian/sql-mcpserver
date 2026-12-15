# sql-mcpserver

An MCP server that lets an AI assistant read from and, if you allow it, write to a SQL database.
It runs on SQLAlchemy, so it works with **SQL Server, PostgreSQL, MySQL/MariaDB, SQLite**
and any other database SQLAlchemy supports.

## Modes

| Mode | Tools |
|------|-------|
| `read` (default) | `list_schemas`, `list_tables`, `describe_table`, `read_query`, `select_rows` |
| `crud` | everything in `read`, plus `insert_rows`, `update_rows`, `delete_rows`, `execute_sql` |

In `read` mode the write tools are not registered at all, so the client never sees them.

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

| Flag | Env var | Default |
|------|---------|---------|
| `--url` | `DATABASE_URL` | *(required)* |
| `--mode` | `SQL_MCP_MODE` | `read` |
| `--max-rows` | `SQL_MCP_MAX_ROWS` | `1000` |
| `--transport` | `SQL_MCP_TRANSPORT` | `stdio` (`sse`, `streamable-http`) |

### Example URLs

```text
SQL Server (Windows auth): mssql+pyodbc://@MYSERVER/MyDb?driver=ODBC+Driver+18+for+SQL+Server&trusted_connection=yes&TrustServerCertificate=yes
SQL Server (SQL login):    mssql+pyodbc://user:pass@MYSERVER:1433/MyDb?driver=ODBC+Driver+18+for+SQL+Server&TrustServerCertificate=yes
PostgreSQL:                postgresql+psycopg://user:pass@localhost:5432/mydb
MySQL:                     mysql+pymysql://user:pass@localhost:3306/mydb
SQLite:                    sqlite:///C:/data/app.db
```

URL-encode special characters in passwords (for example `@` becomes `%40`).

## Connect a client

**Claude Code**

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

## Tools

- **`list_schemas`**: lists the schemas in the database.
- **`list_tables(schema?)`**: lists the tables and views.
- **`describe_table(table, schema?)`**: shows columns, types, the primary key, foreign keys and indexes.
- **`read_query(sql, params?, limit?)`**: runs one `SELECT`/`WITH`/`VALUES`/`SHOW` statement with named binds, for example `WHERE id = :id`.
- **`select_rows(table, columns?, where?, order_by?, limit?, offset?, schema?)`**: reads rows without writing SQL.
- **`insert_rows(table, rows, schema?)`**: inserts one or more rows. If you insert a single row, it also returns that row's primary key.
- **`update_rows(table, values, where, schema?)`**: updates the matching rows. `where` must not be empty.
- **`delete_rows(table, where, schema?)`**: deletes the matching rows. `where` must not be empty.
- **`execute_sql(sql, params?)`**: runs any single statement (DDL or DML) in its own transaction.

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
`order_by` takes column names. Put `-` in front for descending order, for example `["-created_at", "id"]`.
You can pass dates as ISO-8601 strings.

## Safety

- Table and column names are checked against the reflected schema. Values are always sent as bound parameters.
- `read_query` refuses multiple statements and write keywords. It also runs inside a transaction that is always rolled back.
- `update_rows` and `delete_rows` require a `where`. To change or delete every row in a table, use `execute_sql`, which is only available in `crud` mode.
- Results are capped at `--max-rows`. If a result is cut off, the response includes `"truncated": true`.
- **For a hard guarantee, give the server a database login that only has the permissions you want**, for example `db_datareader` on SQL Server for `read` mode. The keyword checks are best-effort defence in depth.

## Tests

```bash
pip install -e ".[dev]"
pytest
```
