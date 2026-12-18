import asyncio
import datetime as dt
import json

import pytest

from sql_mcpserver import AccessDenied, AuditLog, PolicyError, SQLDatabase, create_server, hash_key, load_policy
from sql_mcpserver.authz import generate_key
from sql_mcpserver.server import Databases, build_http_app, main, resolve_local_user

KEYS = {name: f"{name}-secret-key" for name in ("alice", "bob", "root", "olduser", "gone", "writer")}

POLICY = f"""
[stamp]
created_by = "created_by"
created_at = "created_at"
updated_by = "updated_by"
updated_at = "updated_at"

[roles.clerk]
grants = [{{ tables = ["main.orders", "main.order_items"], actions = ["select", "insert", "update", "delete"] }}]
denies = [{{ tables = ["main.orders"], actions = ["delete"] }}]
max_rows_per_write = 2

[roles.auditor]
grants = [{{ tables = ["*"], actions = ["select"] }}]
read_query = true
catalog = true

[roles.admin]
grants = [{{ tables = ["*"], actions = ["select", "insert", "update", "delete"] }}]
read_query = true
catalog = true
execute_sql = true

[roles.separate_login]
grants = [{{ tables = ["*"], actions = ["select", "insert"] }}]
database_url_env = "TEST_WRITER_URL"

[users.alice]
roles = ["clerk"]
key_sha256 = "{hash_key(KEYS['alice'])}"
os_users = ["CORP\\\\alice"]

[users.bob]
roles = ["auditor"]
key_sha256 = "{hash_key(KEYS['bob'])}"

[users.root]
roles = ["admin"]
key_sha256 = "{hash_key(KEYS['root'])}"

[users.olduser]
roles = ["admin"]
key_sha256 = "{hash_key(KEYS['olduser'])}"
expires = 2020-01-01

[users.gone]
roles = ["admin"]
key_sha256 = "{hash_key(KEYS['gone'])}"
disabled = true

[users.writer]
roles = ["separate_login"]
key_sha256 = "{hash_key(KEYS['writer'])}"
"""

SCHEMA = [
    """CREATE TABLE orders (id INTEGER PRIMARY KEY, item TEXT, qty INTEGER,
         created_by TEXT, created_at DATETIME, updated_by TEXT, updated_at DATETIME)""",
    "CREATE TABLE order_items (id INTEGER PRIMARY KEY, order_id INTEGER, sku TEXT)",
    "CREATE TABLE payments (id INTEGER PRIMARY KEY, amount NUMERIC)",
]


def make_db(path, audit=None):
    db = SQLDatabase(f"sqlite:///{path}", audit=audit)
    for stmt in SCHEMA:
        db.execute_sql(stmt)
    return db


@pytest.fixture()
def env(tmp_path, monkeypatch):
    writer_db = make_db(tmp_path / "writer.db")
    monkeypatch.setenv("TEST_WRITER_URL", f"sqlite:///{tmp_path / 'writer.db'}")
    policy_file = tmp_path / "users.toml"
    policy_file.write_text(POLICY, encoding="utf-8")
    policy = load_policy(str(policy_file))
    db = make_db(tmp_path / "main.db", audit=AuditLog(str(tmp_path / "audit.jsonl")))
    db.execute_sql("INSERT INTO payments (amount) VALUES (10)")
    yield {"db": db, "policy": policy, "file": policy_file, "writer_db": writer_db, "tmp": tmp_path}
    db.audit.close()


def server_as(env, user, mode="crud"):
    p = env["policy"].principals[user]
    return create_server(env["db"], mode, policy=env["policy"], local_principal=p)


def tools_of(server):
    return {t.name for t in asyncio.run(server.list_tools())}


def call(server, tool, **args):
    return asyncio.run(server.call_tool(tool, args))


def rows(env, table="orders"):
    return env["db"].select_rows(table)["rows"]


# ------------------------------------------------------------------ tools per user
def test_each_user_sees_only_their_tools(env):
    alice = tools_of(server_as(env, "alice"))
    assert {"select_rows", "insert_rows", "update_rows", "delete_rows"} <= alice
    assert not alice & {"read_query", "execute_sql", "get_object_definition"}

    bob = tools_of(server_as(env, "bob"))
    assert {"select_rows", "read_query", "get_object_definition"} <= bob
    assert not bob & {"insert_rows", "update_rows", "delete_rows", "execute_sql"}

    assert "execute_sql" in tools_of(server_as(env, "root"))


def test_tool_outside_rights_is_refused(env):
    with pytest.raises(AccessDenied, match="not allowed to use execute_sql"):
        call(server_as(env, "alice"), "execute_sql", sql="DROP TABLE payments")
    with pytest.raises(AccessDenied, match="not allowed to use insert_rows"):
        call(server_as(env, "bob"), "insert_rows", table="orders", rows=[{"item": "x"}])
    assert len(rows(env, "payments")) == 1


# ------------------------------------------------------------------ table rights
def test_table_rights_and_deny_beats_grant(env):
    alice = server_as(env, "alice")
    call(alice, "insert_rows", table="order_items", rows=[{"order_id": 1, "sku": "A"}])
    call(alice, "delete_rows", table="order_items", where={"sku": "A"})  # granted

    call(alice, "insert_rows", table="orders", rows=[{"item": "pen", "qty": 1}])
    with pytest.raises(Exception, match="not allowed to delete on main.orders"):
        call(alice, "delete_rows", table="orders", where={"item": "pen"})  # denied
    with pytest.raises(Exception, match="not allowed to insert on main.payments"):
        call(alice, "insert_rows", table="payments", rows=[{"amount": 5}])  # no grant
    with pytest.raises(Exception, match="not allowed to select on main.payments"):
        call(alice, "select_rows", table="payments")
    with pytest.raises(Exception, match="no rights on main.payments"):
        call(alice, "describe_table", table="payments")
    assert [r["item"] for r in rows(env)] == ["pen"]


def test_list_tables_is_filtered(env):
    text = str(call(server_as(env, "alice"), "list_tables"))
    assert "orders" in text and "order_items" in text and "payments" not in text


# ------------------------------------------------------------------ who changed the record
def test_records_are_stamped_with_the_user(env):
    call(server_as(env, "alice"), "insert_rows", table="orders", rows=[{"item": "pen", "qty": 1}])
    r = rows(env)[0]
    assert r["created_by"] == "alice" and r["updated_by"] == "alice"
    assert dt.datetime.fromisoformat(r["created_at"]) <= dt.datetime.utcnow()

    call(server_as(env, "root"), "update_rows", table="orders", values={"qty": 5}, where={"item": "pen"})
    r = rows(env)[0]
    assert r["qty"] == 5 and r["updated_by"] == "root" and r["created_by"] == "alice"


@pytest.mark.parametrize(
    "tool,args",
    [
        ("insert_rows", {"table": "orders", "rows": [{"item": "x", "created_by": "root"}]}),
        ("update_rows", {"table": "orders", "values": {"updated_by": "root"}, "where": {"item": "x"}}),
    ],
)
def test_stamp_columns_cannot_be_spoofed(env, tool, args):
    with pytest.raises(Exception, match="filled in by the server"):
        call(server_as(env, "root"), tool, **args)


def test_write_log_names_the_user(env):
    call(server_as(env, "alice"), "insert_rows", table="orders", rows=[{"item": "pen"}])
    with pytest.raises(Exception):
        call(server_as(env, "alice"), "delete_rows", table="orders", where={"item": "pen"})
    with open(env["tmp"] / "audit.jsonl", encoding="utf-8") as f:
        entries = [json.loads(line) for line in f]
    ins = [e for e in entries if e["tool"] == "insert_rows"][-1]
    assert ins["user"] == "alice" and ins["status"] == "ok"
    denied = [e for e in entries if e["tool"] == "delete_rows"][-1]
    assert denied["status"] == "denied" and denied["user"] == "alice" and denied["table"] == "main.orders"


def test_refused_tools_are_logged(env):
    with pytest.raises(AccessDenied):
        call(server_as(env, "bob"), "execute_sql", sql="DROP TABLE payments")
    with open(env["tmp"] / "audit.jsonl", encoding="utf-8") as f:
        last = json.loads(f.readlines()[-1])
    assert last["tool"] == "execute_sql" and last["user"] == "bob" and last["status"] == "denied"


# ------------------------------------------------------------------ limits
def test_row_limit_per_write(env):
    alice = server_as(env, "alice")
    with pytest.raises(Exception, match="over your limit of 2"):
        call(alice, "insert_rows", table="orders", rows=[{"item": "a"}, {"item": "b"}, {"item": "c"}])
    call(alice, "insert_rows", table="orders", rows=[{"item": "a", "qty": 1}, {"item": "b", "qty": 1}])
    call(alice, "insert_rows", table="orders", rows=[{"item": "c", "qty": 1}])
    with pytest.raises(Exception, match="would affect 3 rows; your limit is 2"):
        call(alice, "update_rows", table="orders", values={"qty": 9}, where={"qty": 1})
    assert {r["qty"] for r in rows(env)} == {1}  # rolled back
    call(server_as(env, "root"), "update_rows", table="orders", values={"qty": 9}, where={"qty": 1})  # no limit
    assert {r["qty"] for r in rows(env)} == {9}


# ------------------------------------------------------------------ separate database login per role
def test_role_with_its_own_database_login(env):
    writer = server_as(env, "writer")
    call(writer, "insert_rows", table="orders", rows=[{"item": "via writer login"}])
    assert env["writer_db"].select_rows("orders")["rows"][0]["item"] == "via writer login"
    assert rows(env) == []  # the default connection was not used


# ------------------------------------------------------------------ authentication
def test_key_authentication(env):
    policy = env["policy"]
    assert policy.authenticate_key(KEYS["alice"]).name == "alice"
    assert policy.authenticate_key("wrong") is None
    assert policy.authenticate_key(None) is None
    assert policy.authenticate_key(KEYS["olduser"]) is None  # expired
    assert policy.authenticate_key(KEYS["gone"]) is None  # disabled


def test_os_user_authentication(env, monkeypatch):
    policy = env["policy"]
    assert policy.authenticate_os_user("Alice", "CORP").name == "alice"
    assert policy.authenticate_os_user("alice", "OTHERDOMAIN") is None
    monkeypatch.setattr("getpass.getuser", lambda: "alice")
    assert resolve_local_user(policy, {"USERDOMAIN": "corp"}).name == "alice"
    assert resolve_local_user(policy, {"SQL_MCP_API_KEY": KEYS["bob"]}).name == "bob"
    assert resolve_local_user(policy, {"SQL_MCP_API_KEY": "nope"}) is None


def test_generate_key():
    key, digest = generate_key()
    assert key.startswith("sqlmcp_") and len(key) > 40 and digest == hash_key(key)


# ------------------------------------------------------------------ users file validation
@pytest.mark.parametrize(
    "toml,message",
    [
        ('[roles.r]\ngrants=[{tables=["orders"], actions=["select"]}]\n[users.u]\nroles=["r"]\nos_users=["u"]', "schema.table"),
        ('[roles.r]\ngrants=[{tables=["*"], actions=["drop"]}]\n[users.u]\nroles=["r"]\nos_users=["u"]', "actions must be"),
        ('[roles.r]\n[users.u]\nroles=["nope"]\nos_users=["u"]', "unknown role"),
        ('[roles.r]\n[users.u]\nroles=["r"]', "can never log in"),
        ('[roles.r]\n[users.u]\nroles=["r"]\nkey_sha256="abc"', "64 hex"),
        (f'[roles.r]\n[users.a]\nroles=["r"]\nkey_sha256="{"a" * 64}"\n[users.b]\nroles=["r"]\nkey_sha256="{"a" * 64}"', "same key"),
        ('[roles.r]\ndatabase_url_env="NOT_SET_ANYWHERE"\n[users.u]\nroles=["r"]\nos_users=["u"]', "is not set"),
        ('[roles.r]\nexecute = true\n[users.u]\nroles=["r"]\nos_users=["u"]', "unknown key"),
        ('[stamp]\nchanged_by="x"\n[roles.r]\n[users.u]\nroles=["r"]\nos_users=["u"]', "[stamp]"),
        ("[roles.r]\n", "no users"),
        ("not = [valid", "not valid TOML"),
    ],
)
def test_users_file_validation(tmp_path, toml, message):
    f = tmp_path / "users.toml"
    f.write_text(toml, encoding="utf-8")
    with pytest.raises(PolicyError, match=message.replace("[", r"\[")):
        load_policy(str(f))


def test_cli_refuses_unknown_local_user(env, monkeypatch, capsys):
    monkeypatch.setattr("getpass.getuser", lambda: "mallory")
    monkeypatch.delenv("SQL_MCP_API_KEY", raising=False)
    with pytest.raises(SystemExit):
        main(["--url", "sqlite://", "--users-file", str(env["file"])])
    assert "Not authorized" in capsys.readouterr().err


def test_cli_refuses_token_and_users_file_together(env, capsys):
    with pytest.raises(SystemExit):
        main(["--url", "sqlite://", "--users-file", str(env["file"]), "--auth-token", "x"])
    assert "not both" in capsys.readouterr().err


# ------------------------------------------------------------------ HTTP
def _rpc(client, payload, key=None, session=None):
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    if session:
        headers["mcp-session-id"] = session
    resp = client.post("/mcp", json=payload, headers=headers)
    body = None
    for line in resp.text.splitlines():
        if line.startswith("data:"):
            body = json.loads(line[5:])
    if body is None and resp.headers.get("content-type", "").startswith("application/json") and resp.text:
        body = resp.json()
    return resp, body


def _open_session(client, key):
    init = {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
    }
    resp, _ = _rpc(client, init, key)
    assert resp.status_code == 200, resp.text
    session = resp.headers["mcp-session-id"]
    _rpc(client, {"jsonrpc": "2.0", "method": "notifications/initialized"}, key, session)
    return session


def test_http_per_user_keys(env):
    from starlette.testclient import TestClient

    server = create_server(env["db"], "crud", policy=env["policy"])
    app = build_http_app(server, "streamable-http", policy=env["policy"])
    list_tools = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        assert _rpc(client, list_tools)[0].status_code == 401
        assert _rpc(client, list_tools, key="wrong")[0].status_code == 401
        assert _rpc(client, list_tools, key=KEYS["olduser"])[0].status_code == 401

        session = _open_session(client, KEYS["alice"])
        names = {t["name"] for t in _rpc(client, list_tools, KEYS["alice"], session)[1]["result"]["tools"]}
        assert "insert_rows" in names and "read_query" not in names

        # Every request is authenticated on its own: bob cannot ride on alice's session.
        names = {t["name"] for t in _rpc(client, list_tools, KEYS["bob"], session)[1]["result"]["tools"]}
        assert "read_query" in names and "insert_rows" not in names
        insert = {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                  "params": {"name": "insert_rows", "arguments": {"table": "orders", "rows": [{"item": "x"}]}}}
        result = _rpc(client, insert, KEYS["bob"], session)[1]["result"]
        assert result["isError"] is True and "not allowed" in result["content"][0]["text"]

        result = _rpc(client, insert, KEYS["alice"], session)[1]["result"]
        assert result["isError"] is False
    r = rows(env)[0]
    assert r["item"] == "x" and r["created_by"] == "alice"
