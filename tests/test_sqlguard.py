import pytest

from sql_mcpserver import QueryError, ensure_read_only

BLOCKED = [
    # plain writes
    ("DELETE FROM users", None),
    ("UPDATE users SET age = 1", None),
    ("SELECT 1; DROP TABLE users", None),
    ("SELECT * INTO backup FROM users", None),
    ("PRAGMA user_version = 5", "sqlite"),
    # comment markers inside strings must not hide what follows
    ("SELECT '--' AS a DELETE FROM t COMMIT", None),
    ("SELECT '--' AS a DELETE FROM t COMMIT", "mssql"),
    ("SELECT '/*' AS a DELETE FROM t --*/", "mssql"),
    # SQL Server: no semicolons needed between statements
    ("SELECT TOP 1 1 AS x DELETE FROM t COMMIT", "mssql"),
    ("SELECT 1 AS x EXEC sp_who", "mssql"),
    ("SELECT 1 AS x sp_executesql N'DELETE FROM t'", "mssql"),
    ("SELECT 1 AS x USE master", "mssql"),
    ("SELECT 1 AS x WAITFOR DELAY '0:0:5'", "mssql"),
    ("SELECT * FROM OPENQUERY(srv, 'DELETE FROM t')", "mssql"),
    ("SELECT 1 AS x SET IMPLICIT_TRANSACTIONS OFF", "mssql"),
    ("SELECT 1 AS x DISABLE TRIGGER ALL ON t", "mssql"),
    ("WITH c AS (SELECT TOP 1 * FROM t) DELETE FROM c", "mssql"),
    # SQL Server nested comments: the quote is inside the comment, DELETE is code
    ("SELECT 1 /* /* */ ' */ DELETE FROM t --'", "mssql"),
    # SQL Server bracket identifiers with escaped ]]
    ("SELECT [a]]b] FROM t DELETE FROM t", "mssql"),
    # MySQL: backslash escapes, # comments, executable comments
    ("SELECT '\\'' INTO OUTFILE '/tmp/x' -- '", "mysql"),
    ("SELECT 1 # '\n INTO OUTFILE '/tmp/x'", "mysql"),
    ("SELECT /*!50000 1 INTO OUTFILE '/tmp/x' */", "mysql"),
    ("SELECT SLEEP(10)", "mysql"),
    ("SELECT LOAD_FILE('/etc/passwd')", "mysql"),
    # PostgreSQL: dollar quotes, E-strings, data-modifying CTEs, side-effect functions
    ("SELECT $$'$$ AS a; DELETE FROM t; SELECT '", "postgresql"),
    ("SELECT $tag$'$tag$ AS a; DELETE FROM t; SELECT '", "postgresql"),
    ("SELECT E'\\'' AS a; DELETE FROM t; --'", "postgresql"),
    ("WITH x AS (DELETE FROM t RETURNING *) SELECT * FROM x", "postgresql"),
    ("SELECT nextval('s')", "postgresql"),
    ("SELECT pg_sleep(10)", "postgresql"),
    ("SELECT dblink_exec('db', 'DELETE FROM t')", "postgresql"),
    ("SELECT * FROM t FOR UPDATE", "postgresql"),
    # malformed input is rejected, not guessed at
    ("SELECT 'unterminated", None),
    ("SELECT 1 /* unterminated", "mssql"),
    ("", None),
    ("  ;  ", None),
]


@pytest.mark.parametrize("sql,dialect", BLOCKED)
def test_blocked(sql, dialect):
    with pytest.raises(QueryError):
        ensure_read_only(sql, dialect)


ALLOWED = [
    ("SELECT 'delete me; please' AS note, last_update FROM t -- drop", None),
    ("SELECT REPLACE(name, 'a', 'A') AS n FROM users", None),
    ('SELECT "update", "delete" FROM t', None),
    ("SELECT [update], [set] FROM [dbo].[t]", "mssql"),
    ("SELECT `update` FROM t", "mysql"),
    ("SELECT 'it''s' AS a FROM t", None),
    ("SELECT N'naïve' AS a", "mssql"),
    ("SELECT 1 /* outer /* inner */ still comment DELETE */ AS x", "mssql"),
    ("SELECT $$ drop table x $$ AS a", "postgresql"),
    ("SELECT 2--1 AS v", "mysql"),
    ("WITH c AS (SELECT 1 AS x) SELECT * FROM c;", None),
    ("(SELECT 1) UNION (SELECT 2)", None),
    ("SELECT * FROM pragma_table_info('users')", "sqlite"),
    ("SHOW TABLES", "mysql"),
    ("VALUES (1), (2)", "postgresql"),
]


@pytest.mark.parametrize("sql,dialect", ALLOWED)
def test_allowed(sql, dialect):
    ensure_read_only(sql, dialect)


def test_trailing_semicolons_removed():
    assert ensure_read_only("SELECT 1 ;; ") == "SELECT 1"
