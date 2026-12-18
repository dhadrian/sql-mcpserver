"""SQL Server integration tests.

Run against a disposable database by setting SQL_MCP_TEST_MSSQL_URL, e.g.
    mssql+pyodbc:///?odbc_connect=DRIVER%3D%7BODBC+Driver+17+for+SQL+Server%7D%3BSERVER%3D%28localdb%29%5CMSSQLLocalDB%3BDATABASE%3Dmcp_test%3BTrusted_Connection%3Dyes
The tests create their objects in a new schema and drop it afterwards.
"""

import asyncio
import os
import uuid

import pytest
from sqlalchemy import text

from sql_mcpserver import QueryError, SQLDatabase, create_server

URL = os.environ.get("SQL_MCP_TEST_MSSQL_URL")
pytestmark = pytest.mark.skipif(not URL, reason="SQL_MCP_TEST_MSSQL_URL not set")


@pytest.fixture(scope="module")
def mssql():
    db = SQLDatabase(URL)
    s = f"mcpt_{uuid.uuid4().hex[:8]}"
    ddl = [
        f"CREATE SCHEMA {s}",
        f"""CREATE TABLE {s}.orders (
                id INT IDENTITY PRIMARY KEY, customer NVARCHAR(50) NOT NULL,
                amount DECIMAL(10, 2), created DATETIMEOFFSET DEFAULT SYSDATETIMEOFFSET(), archived BIT DEFAULT 0)""",
        f"CREATE TABLE {s}.order_log (id INT IDENTITY PRIMARY KEY, note NVARCHAR(200))",
        f"""CREATE PROCEDURE {s}.add_order @customer NVARCHAR(50), @amount DECIMAL(10,2) AS
                INSERT INTO {s}.orders (customer, amount) VALUES (@customer, @amount)""",
        f"CREATE PROCEDURE {s}.get_orders AS SELECT id, customer, amount FROM {s}.orders",
        f"""CREATE PROCEDURE {s}.archive_big AS BEGIN
                UPDATE {s}.orders SET archived = 1 WHERE amount > 100;
                INSERT INTO {s}.order_log (note) VALUES ('archived');
                EXEC {s}.get_orders;
            END""",
        f"CREATE VIEW {s}.big_orders AS SELECT id, customer FROM {s}.orders WHERE amount > 100",
        f"CREATE PROCEDURE {s}.uses_missing AS SELECT * FROM {s}.does_not_exist",
        f"""CREATE TABLE {s}.tickets (
                id INT IDENTITY PRIMARY KEY, title NVARCHAR(50),
                created_by NVARCHAR(50), created_at DATETIMEOFFSET,
                updated_by NVARCHAR(50), updated_at DATETIME2)""",
        f"""CREATE TABLE {s}.ticket_history (
                id INT IDENTITY PRIMARY KEY, ticket_id INT, changed_by NVARCHAR(50))""",
        f"""CREATE TRIGGER {s}.tr_tickets ON {s}.tickets AFTER INSERT, UPDATE AS
                INSERT INTO {s}.ticket_history (ticket_id, changed_by)
                SELECT id, CAST(SESSION_CONTEXT(N'mcp_user') AS NVARCHAR(50)) FROM inserted""",
    ]
    with db.engine.begin() as conn:
        for stmt in ddl:
            conn.execute(text(stmt))
    yield db, s
    with db.engine.begin() as conn:
        for obj in ("TABLE ticket_history", "TABLE tickets", "PROCEDURE uses_missing", "VIEW big_orders", "PROCEDURE archive_big", "PROCEDURE get_orders",
                    "PROCEDURE add_order", "TABLE order_log", "TABLE orders"):
            kind, name = obj.split()
            conn.execute(text(f"DROP {kind} IF EXISTS {s}.{name}"))
        conn.execute(text(f"DROP SCHEMA {s}"))
    db.engine.dispose()


def by_name(rows, key="object_name"):
    return {r[key]: r for r in rows}


def test_tools_registered(mssql):
    db, _ = mssql
    names = {t.name for t in asyncio.run(create_server(db, "read").list_tools())}
    assert {"get_procedure_dependencies", "get_objects_referencing_table", "get_object_definition"} <= names


def test_procedure_dependencies_read_write(mssql):
    db, s = mssql
    res = db.get_procedure_dependencies(f"{s}.archive_big")
    assert res["object"]["type"] == "SQL_STORED_PROCEDURE"
    deps = by_name(res["dependencies"])
    assert deps["orders"]["access"] == "read/write"
    assert deps["order_log"]["access"] == "write"
    assert deps["get_orders"]["access"] == "execute"
    assert db.get_procedure_dependencies("get_orders", schema=s)["dependencies"][0]["access"] == "read"
    assert by_name(db.get_procedure_dependencies(f"[{s}].[add_order]")["dependencies"])["orders"]["access"] == "write"


def test_procedure_with_missing_reference(mssql):
    db, s = mssql
    res = db.get_procedure_dependencies(f"{s}.uses_missing")
    assert "does_not_exist" in by_name(res["dependencies"])


def test_objects_referencing_table(mssql):
    db, s = mssql
    res = db.get_objects_referencing_table(f"{s}.orders")
    refs = by_name(res["referenced_by"])
    assert refs["add_order"]["access"] == "write"
    assert refs["get_orders"]["access"] == "read"
    assert refs["archive_big"]["access"] == "read/write"
    assert refs["big_orders"]["object_type"] == "VIEW" and refs["big_orders"]["access"] == "read"
    assert res["truncated"] is False


def test_object_definition(mssql):
    db, s = mssql
    assert "CREATE PROCEDURE" in db.get_object_definition(f"{s}.add_order")["definition"]
    assert db.get_object_definition("big_orders", schema=s)["type"] == "VIEW"
    with pytest.raises(QueryError, match="No definition"):
        db.get_object_definition(f"{s}.orders")
    with pytest.raises(QueryError, match="not found"):
        db.get_object_definition(f"{s}.nope")


def test_name_injection_is_harmless(mssql):
    db, s = mssql
    with pytest.raises(QueryError, match="not found"):
        db.get_procedure_dependencies(f"x'; DROP TABLE {s}.orders; --")
    assert db.select_rows("orders", schema=s)["row_count"] >= 0  # table still there


def test_crud_and_datetimeoffset(mssql):
    db, s = mssql
    out = db.insert_rows("orders", [{"customer": "ann", "amount": "150.50"}], schema=s)
    assert out["inserted"] == 1 and out["primary_key"]["id"] >= 1
    db.insert_rows("orders", [{"customer": "ben", "amount": 20}, {"customer": "cy"}], schema=s)
    page = db.select_rows("orders", schema=s, limit=1, offset=1)  # OFFSET without ORDER BY
    assert page["row_count"] == 1
    rows = db.read_query(f"SELECT customer, amount, created FROM {s}.orders WHERE customer = :c", {"c": "ann"})["rows"]
    assert rows[0]["amount"] == "150.50" and "T" in rows[0]["created"]  # DATETIMEOFFSET as ISO text
    assert db.update_rows("orders", {"amount": 99}, {"customer": "ann"}, schema=s) == {"updated": 1}
    assert db.delete_rows("orders", {"customer": ["ben", "cy"]}, schema=s) == {"deleted": 2}


def test_read_query_blocks_batched_write(mssql):
    db, s = mssql
    for sql in (
        f"SELECT TOP 1 1 AS x DELETE FROM {s}.orders COMMIT",
        f"SELECT '--' AS a DELETE FROM {s}.orders",
        f"WITH c AS (SELECT TOP 1 * FROM {s}.orders) DELETE FROM c",
    ):
        with pytest.raises(QueryError):
            db.read_query(sql)


STAMP = {"created_by": "created_by", "created_at": "created_at", "updated_by": "updated_by", "updated_at": "updated_at"}


def test_user_reaches_triggers_and_is_stamped(mssql):
    base, s = mssql
    db = SQLDatabase(engine=base.engine, stamp=STAMP)
    db.insert_rows("tickets", [{"title": "printer"}], schema=s, user="alice")
    db.update_rows("tickets", {"title": "printer jam"}, {"title": "printer"}, schema=s, user="bob")
    db.update_rows("tickets", {"title": "printer fixed"}, {"title": "printer jam"}, schema=s)  # no user

    t = db.select_rows("tickets", schema=s)["rows"][0]
    assert t["created_by"] == "alice" and t["updated_by"] == "bob"  # the anonymous write left updated_by alone
    assert t["created_at"].endswith("+00:00")  # DATETIMEOFFSET stored as UTC
    assert "T" in t["updated_at"]

    history = [h["changed_by"] for h in db.select_rows("ticket_history", schema=s, order_by=["id"])["rows"]]
    assert history == ["alice", "bob", None]  # the name is cleared between writes on pooled connections


def test_row_limit_uses_real_rowcount(mssql):
    base, s = mssql
    db = SQLDatabase(engine=base.engine, stamp=STAMP)
    db.insert_rows("tickets", [{"title": "a"}, {"title": "b"}], schema=s, user="alice")
    with pytest.raises(QueryError, match="would affect"):
        db.update_rows("tickets", {"title": "z"}, {"title": ["a", "b"]}, schema=s, user="alice", max_rows=1)
    assert db.select_rows("tickets", where={"title": "z"}, schema=s)["row_count"] == 0
    assert db.delete_rows("tickets", {"title": ["a", "b"]}, schema=s, user="alice", max_rows=2) == {"deleted": 2}
