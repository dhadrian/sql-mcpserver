"""Read-only SQL checks.

``ensure_read_only`` decides whether a raw SQL string is a single read-only
statement. It scans the text once, the way the target database would, so that
quotes, quoted identifiers and comments are recognised in the right order (for
example ``'--'`` is a string, not the start of a comment). Anything the
scanner cannot classify with confidence is rejected.

This is one layer of three: ``read_query`` also runs inside a transaction that
is always rolled back, and in a database-enforced read-only transaction where
the database supports one (PostgreSQL, MySQL/MariaDB, SQLite). The only hard
guarantee is a database login without write permissions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


class QueryError(ValueError):
    """Raised for invalid requests (bad table/column names, unsafe SQL, etc.)."""


@dataclass(frozen=True)
class DialectRules:
    backslash_escapes: bool = False  # MySQL: \ escapes inside '...' and "..."
    nested_comments: bool = False  # PostgreSQL, SQL Server: /* /* */ */
    hash_comments: bool = False  # MySQL: # comment
    dash_needs_space: bool = False  # MySQL: "--" is a comment only when followed by whitespace
    dollar_quotes: bool = False  # PostgreSQL: $tag$ ... $tag$
    e_strings: bool = False  # PostgreSQL: E'...' uses backslash escapes
    brackets: bool = False  # SQL Server, SQLite: [identifier]
    backticks: bool = False  # MySQL, SQLite: `identifier`
    executable_comments: bool = False  # MySQL: /*! ... */ runs its contents


_MYSQL = DialectRules(
    backslash_escapes=True,
    hash_comments=True,
    dash_needs_space=True,
    backticks=True,
    executable_comments=True,
)

RULES: dict[str, DialectRules] = {
    "mssql": DialectRules(nested_comments=True, brackets=True),
    "postgresql": DialectRules(nested_comments=True, dollar_quotes=True, e_strings=True),
    "mysql": _MYSQL,
    "mariadb": _MYSQL,
    "sqlite": DialectRules(brackets=True, backticks=True),
}
ANSI = DialectRules()

_WS = " \t\r\n\f\v"
_DOLLAR_TAG = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$")


def _ident_char(ch: str) -> bool:
    return ch.isalnum() or ch in "_$#@"


def _skip_quoted(sql: str, i: int, close: str, backslash: bool) -> int:
    """Return the index just past the quoted region opened at ``sql[i]``."""
    j, n = i + 1, len(sql)
    while j < n:
        ch = sql[j]
        if backslash and ch == "\\":
            j += 2
            continue
        if ch == close:
            if j + 1 < n and sql[j + 1] == close:  # doubled quote = escaped quote
                j += 2
                continue
            return j + 1
        j += 1
    raise QueryError("Unterminated quoted string or identifier.")


def _skip_block_comment(sql: str, i: int, nested: bool) -> int:
    j, n, depth = i + 2, len(sql), 1
    while j < n:
        if nested and sql.startswith("/*", j):
            depth += 1
            j += 2
        elif sql.startswith("*/", j):
            depth -= 1
            j += 2
            if depth == 0:
                return j
        else:
            j += 1
    raise QueryError("Unterminated block comment.")


def strip_sql(sql: str, rules: DialectRules = ANSI) -> str:
    """Return ``sql`` with comments removed and every string literal replaced by
    ``''`` and every quoted identifier by ``""``, so only executable code remains."""
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""

        # line comments
        if ch == "-" and nxt == "-" and (
            not rules.dash_needs_space or i + 2 >= n or sql[i + 2] in _WS
        ):
            end = sql.find("\n", i)
            i = n if end == -1 else end
            out.append(" ")
            continue
        if ch == "#" and rules.hash_comments:
            end = sql.find("\n", i)
            i = n if end == -1 else end
            out.append(" ")
            continue

        # block comments
        if ch == "/" and nxt == "*":
            if rules.executable_comments and sql.startswith("/*!", i):
                raise QueryError("MySQL executable comments (/*! ... */) are not allowed.")
            i = _skip_block_comment(sql, i, rules.nested_comments)
            out.append(" ")
            continue

        # string literals
        if ch == "'":
            backslash = rules.backslash_escapes or (
                rules.e_strings
                and i > 0
                and sql[i - 1] in "eE"
                and (i < 2 or not _ident_char(sql[i - 2]))
            )
            i = _skip_quoted(sql, i, "'", backslash)
            out.append("''")
            continue
        if ch == "$" and rules.dollar_quotes and (i == 0 or not _ident_char(sql[i - 1])):
            m = _DOLLAR_TAG.match(sql, i)
            if m:
                tag = m.group(0)
                end = sql.find(tag, m.end())
                if end == -1:
                    raise QueryError("Unterminated dollar-quoted string.")
                i = end + len(tag)
                out.append("''")
                continue

        # quoted identifiers (strings in MySQL; either way their contents are not code)
        if ch == '"':
            i = _skip_quoted(sql, i, '"', rules.backslash_escapes)
            out.append('""')
            continue
        if ch == "`" and rules.backticks:
            i = _skip_quoted(sql, i, "`", False)
            out.append('""')
            continue
        if ch == "[" and rules.brackets:
            i = _skip_quoted(sql, i, "]", False)
            out.append('""')
            continue

        out.append(ch)
        i += 1
    return "".join(out)


_READ_START = re.compile(r"^\(*\s*(select|with|values|show)\b", re.IGNORECASE)

# Statements and clauses that write or change state. In SQL Server several
# statements can share one batch without semicolons, so these are rejected
# anywhere in the query, not only at the start.
_BLOCKED_KEYWORDS = (
    "insert update delete merge drop alter create truncate grant revoke deny "
    "exec execute into attach detach pragma set setuser use begin commit rollback "
    "savepoint dbcc kill backup restore shutdown reconfigure checkpoint waitfor "
    "enable disable send receive writetext updatetext "
    "openrowset opendatasource openquery"
).split()

# Functions with side effects that a rollback does not undo (sequences, files,
# other sessions, remote databases, sleeps and advisory locks).
_BLOCKED_FUNCTIONS = (
    # PostgreSQL
    "nextval setval set_config pg_sleep pg_sleep_for pg_sleep_until pg_terminate_backend "
    "pg_cancel_backend pg_reload_conf pg_rotate_logfile pg_switch_wal pg_create_restore_point "
    "pg_read_file pg_read_binary_file pg_ls_dir pg_stat_file lo_import lo_export lo_unlink "
    "lo_create lo_from_bytea lo_put dblink dblink_exec dblink_connect dblink_send_query "
    "pg_advisory_lock pg_advisory_xact_lock pg_advisory_lock_shared pg_try_advisory_lock "
    "pg_try_advisory_xact_lock pg_notify "
    # MySQL / MariaDB
    "sleep benchmark get_lock release_lock release_all_locks load_file sys_exec sys_eval "
    # SQLite
    "load_extension writefile readfile"
).split()

_BLOCKED = re.compile(r"\b(" + "|".join(_BLOCKED_KEYWORDS + _BLOCKED_FUNCTIONS) + r")\b", re.IGNORECASE)
# SQL Server extended/system procedures (xp_cmdshell, sp_executesql, ...)
_BLOCKED_PROC = re.compile(r"\b((?:xp|sp)_\w+)", re.IGNORECASE)


def ensure_read_only(sql: str, dialect: str | None = None) -> str:
    """Raise ``QueryError`` unless ``sql`` is a single read-only statement.

    Returns the statement with surrounding whitespace and trailing semicolons removed.
    """
    rules = RULES.get((dialect or "").lower(), ANSI)
    code = strip_sql(sql, rules).strip()
    while code.endswith(";"):
        code = code[:-1].rstrip()
    if not code:
        raise QueryError("Empty query.")
    if ";" in code:
        raise QueryError("Only a single statement is allowed.")
    if not _READ_START.match(code):
        raise QueryError("Only SELECT / WITH / VALUES / SHOW queries are allowed here.")
    found = _BLOCKED.search(code) or _BLOCKED_PROC.search(code)
    if found:
        raise QueryError(
            f"'{found.group(1).upper()}' is not allowed in a read query. "
            "Use the write tools (crud mode) to change data."
        )

    statement = sql.strip()
    while statement.endswith(";"):
        statement = statement[:-1].rstrip()
    return statement
