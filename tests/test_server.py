import asyncio

import pytest

from sql_mcpserver import QueryError, SQLDatabase, create_server
from sql_mcpserver.db import ensure_read_only


@pytest.fixture()
def db(tmp_path):
    database = SQLDatabase(f"sqlite:///{tmp_path / 'test.db'}", max_rows=50)
    database.execute_sql(
        "CREATE TABLE users ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " name TEXT NOT NULL,"
        " age INTEGER,"
        " joined DATE)"
    )
    database.insert_rows(
        "users",
        [
            {"name": "alice", "age": 30, "joined": "2024-01-15"},
            {"name": "bob", "age": 25, "joined": "2024-03-01"},
            {"name": "carol", "age": None},
        ],
    )
    return database


def tool_names(mode, db):
    tools = asyncio.run(create_server(db, mode).list_tools())
    return {t.name for t in tools}


def test_read_mode_hides_write_tools(db):
    names = tool_names("read", db)
    assert {"list_tables", "describe_table", "read_query", "select_rows"} <= names
    assert not names & {"insert_rows", "update_rows", "delete_rows", "execute_sql"}


def test_crud_mode_exposes_write_tools(db):
    assert {"insert_rows", "update_rows", "delete_rows", "execute_sql"} <= tool_names("crud", db)


def test_schema_tools(db):
    assert "users" in db.list_tables()["tables"]
    info = db.describe_table("users")
    assert info["primary_key"] == ["id"]
    assert [c["name"] for c in info["columns"]] == ["id", "name", "age", "joined"]


def test_select_rows_filters_and_ordering(db):
    res = db.select_rows("users", columns=["name"], where={"age": {">=": 25}}, order_by=["-age"])
    assert [r["name"] for r in res["rows"]] == ["alice", "bob"]
    assert db.select_rows("users", where={"age": None})["rows"][0]["name"] == "carol"
    assert db.select_rows("users", where={"name": ["bob", "carol"]})["row_count"] == 2
    assert db.select_rows("users", where={"joined": {">": "2024-02-01"}})["rows"][0]["joined"] == "2024-03-01"


def test_select_rows_limit_and_offset(db):
    res = db.select_rows("users", limit=1, offset=1)
    assert res["row_count"] == 1 and res["truncated"] is True
    assert res["rows"][0]["name"] == "bob"


def test_read_query_with_params(db):
    res = db.read_query("SELECT name FROM users WHERE age > :a ORDER BY name", {"a": 20})
    assert [r["name"] for r in res["rows"]] == ["alice", "bob"]


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM users",
        "SELECT 1; DROP TABLE users",
        "UPDATE users SET age = 1",
        "WITH x AS (DELETE FROM users RETURNING *) SELECT * FROM x",
        "SELECT * INTO backup FROM users",
        "PRAGMA user_version = 5",
    ],
)
def test_read_query_rejects_writes(sql):
    with pytest.raises(QueryError):
        ensure_read_only(sql)


def test_read_query_allows_keywords_inside_strings_and_identifiers(db):
    ensure_read_only("SELECT 'delete me; please' AS note, last_update FROM t -- drop")
    res = db.read_query("SELECT REPLACE(name, 'a', 'A') AS n FROM users WHERE name = 'alice'")
    assert res["rows"] == [{"n": "Alice"}]


def test_insert_returns_primary_key(db):
    assert db.insert_rows("users", [{"name": "dave", "age": 40}]) == {"inserted": 1, "primary_key": {"id": 4}}


def test_update_and_delete(db):
    assert db.update_rows("users", {"age": 31}, {"name": "alice"}) == {"updated": 1}
    assert db.select_rows("users", where={"name": "alice"})["rows"][0]["age"] == 31
    assert db.delete_rows("users", {"age": {"<": 30}}) == {"deleted": 1}
    assert db.select_rows("users")["row_count"] == 2


def test_update_and_delete_require_where(db):
    with pytest.raises(QueryError):
        db.update_rows("users", {"age": 1}, {})
    with pytest.raises(QueryError):
        db.delete_rows("users", {})


def test_unknown_table_and_column(db):
    with pytest.raises(QueryError, match="not found"):
        db.select_rows("nope")
    with pytest.raises(QueryError, match="Column 'bogus'"):
        db.select_rows("users", where={"bogus": 1})


def test_tool_call_through_mcp(db):
    server = create_server(db, "crud")
    asyncio.run(server.call_tool("insert_rows", {"table": "users", "rows": [{"name": "erin"}]}))
    assert db.select_rows("users", where={"name": "erin"})["row_count"] == 1
