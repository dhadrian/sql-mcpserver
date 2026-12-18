import asyncio
import json

import pytest
from sqlalchemy.exc import OperationalError

from sql_mcpserver import AuditLog, QueryError, SQLDatabase, create_server
from sql_mcpserver.db import _split_name
from sql_mcpserver.server import build_http_app, is_loopback, main


@pytest.fixture()
def db(tmp_path):
    database = SQLDatabase(f"sqlite:///{tmp_path / 'test.db'}", max_rows=50, audit=AuditLog(str(tmp_path / "audit.jsonl")))
    database.execute_sql(
        "CREATE TABLE users ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " name TEXT NOT NULL,"
        " age INTEGER,"
        " joined DATE)"
    )
    database.execute_sql("CREATE VIEW adults AS SELECT name FROM users WHERE age >= 18")
    database.insert_rows(
        "users",
        [
            {"name": "alice", "age": 30, "joined": "2024-01-15"},
            {"name": "bob", "age": 25, "joined": "2024-03-01"},
            {"name": "carol", "age": None},
        ],
    )
    yield database
    database.audit.close()


def audit_lines(db):
    with open(db.audit.path, encoding="utf-8") as f:
        return [json.loads(line) for line in f]


def tool_names(mode, db):
    tools = asyncio.run(create_server(db, mode).list_tools())
    return {t.name for t in tools}


# ------------------------------------------------------------------ modes
def test_read_mode_hides_write_tools(db):
    names = tool_names("read", db)
    assert {"list_tables", "describe_table", "read_query", "select_rows", "get_object_definition"} <= names
    assert not names & {"insert_rows", "update_rows", "delete_rows", "execute_sql"}


def test_crud_mode_exposes_write_tools(db):
    assert {"insert_rows", "update_rows", "delete_rows", "execute_sql"} <= tool_names("crud", db)


def test_sql_server_tools_only_on_sql_server(db):
    assert not tool_names("crud", db) & {"get_procedure_dependencies", "get_objects_referencing_table"}
    with pytest.raises(QueryError, match="only available on SQL Server"):
        db.get_procedure_dependencies("p")


def test_tool_annotations(db):
    tools = {t.name: t for t in asyncio.run(create_server(db, "crud").list_tools())}
    assert tools["read_query"].annotations.readOnlyHint is True
    assert tools["delete_rows"].annotations.destructiveHint is True
    assert tools["insert_rows"].annotations.readOnlyHint is False


# ------------------------------------------------------------------ reads
def test_schema_tools(db):
    listing = db.list_tables()
    assert "users" in listing["tables"] and "adults" in listing["views"]
    info = db.describe_table("users")
    assert info["primary_key"] == ["id"]
    assert [c["name"] for c in info["columns"]] == ["id", "name", "age", "joined"]


def test_view_definition(db):
    assert "age >= 18" in db.get_object_definition("adults")["definition"]
    with pytest.raises(QueryError):
        db.get_object_definition("users")


def test_select_rows_filters_and_ordering(db):
    res = db.select_rows("users", columns=["name"], where={"age": {">=": 25}}, order_by=["-age"])
    assert [r["name"] for r in res["rows"]] == ["alice", "bob"]
    assert db.select_rows("users", where={"age": None})["rows"][0]["name"] == "carol"
    assert db.select_rows("users", where={"name": ["bob", "carol"]})["row_count"] == 2
    assert db.select_rows("users", where={"joined": {">": "2024-02-01"}})["rows"][0]["joined"] == "2024-03-01"
    assert db.select_rows("users", where={"age": {"is null": False}})["row_count"] == 2


def test_select_rows_limit_and_offset(db):
    res = db.select_rows("users", limit=1, offset=1)
    assert res["row_count"] == 1 and res["truncated"] is True
    assert res["rows"][0]["name"] == "bob"
    with pytest.raises(QueryError):
        db.select_rows("users", offset=-1)


def test_read_query_with_params(db):
    res = db.read_query("SELECT name FROM users WHERE age > :a ORDER BY name", {"a": 20})
    assert [r["name"] for r in res["rows"]] == ["alice", "bob"]


def test_read_query_rejects_comment_trick(db):
    with pytest.raises(QueryError):
        db.read_query("SELECT '--' AS a DELETE FROM users")
    assert db.select_rows("users")["row_count"] == 3


def test_read_connection_is_read_only_in_the_database(db):
    """Even if a write got past the SQL check, SQLite itself refuses it."""
    from sqlalchemy import text

    with pytest.raises(OperationalError, match="readonly"):
        with db._read_only_connection() as conn:
            conn.execute(text("INSERT INTO users (name) VALUES ('mallory')"))
    # The pooled connection is back to normal afterwards.
    db.insert_rows("users", [{"name": "dave"}])
    assert db.select_rows("users", where={"name": ["mallory", "dave"]})["rows"] == [
        {"id": 4, "name": "dave", "age": None, "joined": None}
    ]


def test_unknown_table_and_column(db):
    with pytest.raises(QueryError, match="not found"):
        db.select_rows("nope")
    with pytest.raises(QueryError, match="Column 'bogus'"):
        db.select_rows("users", where={"bogus": 1})


@pytest.mark.parametrize(
    "where",
    [{"age": {}}, {"age": {"in": 5}}, {"age": {"is null": "yes"}}, {"age": {"~": 1}}],
)
def test_bad_filters_rejected(db, where):
    with pytest.raises(QueryError):
        db.select_rows("users", where=where)


# ------------------------------------------------------------------ writes
def test_insert_returns_primary_key(db):
    assert db.insert_rows("users", [{"name": "dave", "age": 40}]) == {"inserted": 1, "primary_key": {"id": 4}}


def test_update_and_delete(db):
    assert db.update_rows("users", {"age": 31}, {"name": "alice"}) == {"updated": 1}
    assert db.select_rows("users", where={"name": "alice"})["rows"][0]["age"] == 31
    assert db.delete_rows("users", {"age": {"<": 30}}) == {"deleted": 1}
    assert db.select_rows("users")["row_count"] == 2


@pytest.mark.parametrize("where", [{}, None, {"age": {}}])
def test_update_and_delete_require_a_real_filter(db, where):
    with pytest.raises(QueryError):
        db.update_rows("users", {"age": 1}, where)
    with pytest.raises(QueryError):
        db.delete_rows("users", where)
    assert db.select_rows("users", where={"age": 1})["row_count"] == 0
    assert db.select_rows("users")["row_count"] == 3


def test_insert_rejects_empty_row(db):
    with pytest.raises(QueryError):
        db.insert_rows("users", [{}])


# ------------------------------------------------------------------ write log
def test_write_log_records_success_and_failure(db):
    db.update_rows("users", {"age": 31}, {"name": "alice"}, user="alice", client="test-client/1.0")
    with pytest.raises(QueryError):
        db.delete_rows("users", {})
    entries = audit_lines(db)
    tools = [e["tool"] for e in entries]
    assert tools == ["execute_sql", "execute_sql", "insert_rows", "update_rows", "delete_rows"]

    upd = entries[3]
    assert upd["status"] == "ok" and upd["rowcount"] == 1 and upd["user"] == "alice" and upd["client"] == "test-client/1.0"
    assert upd["params"] == {"values": {"age": 31}, "where": {"name": "alice"}}
    assert upd["sql"].startswith("UPDATE users SET age=?")

    failed = entries[4]
    assert failed["status"] == "error" and "non-empty 'where'" in failed["error"]


def test_write_log_shortens_long_values(db):
    db.insert_rows("users", [{"name": "x" * 1000}])
    logged = audit_lines(db)[-1]["params"][0]["name"]
    assert len(logged) < 300 and "+800 chars" in logged


def test_reads_are_not_logged(db):
    before = len(audit_lines(db))
    db.select_rows("users")
    db.read_query("SELECT 1 AS x")
    assert len(audit_lines(db)) == before


def test_tool_call_through_mcp(db):
    server = create_server(db, "crud")
    asyncio.run(server.call_tool("insert_rows", {"table": "users", "rows": [{"name": "erin"}]}))
    assert db.select_rows("users", where={"name": "erin"})["row_count"] == 1


# ------------------------------------------------------------------ names
@pytest.mark.parametrize(
    "name,schema,expected",
    [
        ("MyProc", None, (None, "MyProc")),
        ("dbo.MyProc", None, ("dbo", "MyProc")),
        ("[dbo].[My.Proc]", None, ("dbo", "My.Proc")),
        ("[odd]]name]", "sales", ("sales", "odd]name")),
        ("MyProc", "dbo", ("dbo", "MyProc")),
    ],
)
def test_split_name(name, schema, expected):
    assert _split_name(name, schema) == expected


# ------------------------------------------------------------------ HTTP
def test_http_requires_token(db):
    from starlette.testclient import TestClient

    app = build_http_app(create_server(db, "read"), "streamable-http", token="s3cret")
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
    }
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        assert client.post("/mcp", json=init, headers=headers).status_code == 401
        assert client.post("/mcp", json=init, headers={**headers, "Authorization": "Bearer wrong"}).status_code == 401
        ok = client.post("/mcp", json=init, headers={**headers, "Authorization": "Bearer s3cret"})
        assert ok.status_code == 200, ok.text


def test_refuses_public_bind_without_token(monkeypatch, capsys):
    monkeypatch.delenv("SQL_MCP_AUTH_TOKEN", raising=False)
    with pytest.raises(SystemExit):
        main(["--url", "sqlite://", "--transport", "streamable-http", "--host", "0.0.0.0"])
    assert "without authentication" in capsys.readouterr().err


@pytest.mark.parametrize("host,expected", [("127.0.0.1", True), ("localhost", True), ("::1", True), ("0.0.0.0", False), ("10.0.0.5", False)])
def test_is_loopback(host, expected):
    assert is_loopback(host) is expected
