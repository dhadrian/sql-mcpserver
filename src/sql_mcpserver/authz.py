"""Users, roles and rights.

A users file (TOML) says who may connect and what each person may do:

    [stamp]                         # optional: columns the server fills in on every write
    created_by = "created_by"
    created_at = "created_at"
    updated_by = "updated_by"
    updated_at = "updated_at"

    [roles.sales_clerk]
    grants = [{ tables = ["sales.*"], actions = ["select", "insert", "update"] }]
    denies = [{ tables = ["sales.payments"], actions = ["update", "delete"] }]
    max_rows_per_write = 50         # optional
    read_query = false              # raw SELECT through read_query (can touch any table)
    catalog = false                 # procedure/view source and dependency tools
    execute_sql = false             # arbitrary SQL, DDL included
    database_url_env = "SQL_MCP_URL_CLERK"   # optional: connect this role with its own login

    [users.alice]
    roles = ["sales_clerk"]
    key_sha256 = "<from: sql-mcpserver --generate-key>"
    os_users = ["CORP\\alice"]      # for stdio: who may start the server as alice
    expires = 2027-06-30            # optional
    disabled = false                # optional

Table patterns are "schema.table" globs ("sales.*", "*.audit_*") or "*" for everything.
A deny always beats a grant.
"""

from __future__ import annotations

import datetime as dt
import fnmatch
import hashlib
import os
import re
import secrets
import tomllib
from dataclasses import dataclass, field

from .sqlguard import QueryError

ACTIONS = ("select", "insert", "update", "delete")
STAMP_KEYS = ("created_by", "created_at", "updated_by", "updated_at")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


class AccessDenied(QueryError):
    """The caller is not authenticated, or not allowed to do this."""


class PolicyError(ValueError):
    """The users file is invalid."""


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def generate_key() -> tuple[str, str]:
    """Return a new random API key and its SHA-256 hash (store only the hash)."""
    key = "sqlmcp_" + secrets.token_urlsafe(32)
    return key, hash_key(key)


@dataclass(frozen=True)
class Rule:
    tables: tuple[str, ...]
    actions: frozenset[str]

    def matches(self, action: str, schema: str, table: str) -> bool:
        if action not in self.actions:
            return False
        target = f"{schema}.{table}".lower()
        return any(p == "*" or fnmatch.fnmatchcase(target, p) for p in self.tables)

    def may_touch_schema(self, schema: str) -> bool:
        schema = schema.lower()
        return any(p == "*" or fnmatch.fnmatchcase(schema, p.split(".", 1)[0]) for p in self.tables)


@dataclass
class Principal:
    """An authenticated caller and the combined rights of their roles."""

    name: str
    roles: tuple[str, ...] = ()
    grants: tuple[Rule, ...] = ()
    denies: tuple[Rule, ...] = ()
    read_query: bool = False
    execute_sql: bool = False
    catalog: bool = False
    max_rows_per_write: int | None = None
    database_url: str | None = None
    unrestricted: bool = False  # no users file: everything the server mode allows
    expires: dt.date | None = None
    disabled: bool = False

    def allows(self, action: str, schema: str, table: str) -> bool:
        if self.unrestricted:
            return True
        if any(r.matches(action, schema, table) for r in self.denies):
            return False
        return any(r.matches(action, schema, table) for r in self.grants)

    def check(self, action: str, schema: str, table: str) -> None:
        if not self.allows(action, schema, table):
            raise AccessDenied(f"User '{self.name}' is not allowed to {action} on {schema}.{table}.")

    def can_see(self, schema: str, table: str) -> bool:
        return any(self.allows(a, schema, table) for a in ACTIONS)

    def can_see_schema(self, schema: str) -> bool:
        return self.unrestricted or any(r.may_touch_schema(schema) for r in self.grants)

    def has_action(self, action: str) -> bool:
        return self.unrestricted or any(action in r.actions for r in self.grants)

    def is_active(self, today: dt.date | None = None) -> bool:
        today = today or dt.date.today()
        return not self.disabled and (self.expires is None or today <= self.expires)


UNRESTRICTED = Principal(name="anonymous", unrestricted=True)


@dataclass
class Policy:
    principals: dict[str, Principal]
    stamp: dict[str, str] = field(default_factory=dict)
    _by_key: dict[str, str] = field(default_factory=dict)
    _by_os_user: dict[str, str] = field(default_factory=dict)

    def authenticate_key(self, key: str | None) -> Principal | None:
        if not key:
            return None
        name = self._by_key.get(hash_key(key))
        p = self.principals.get(name) if name else None
        return p if p and p.is_active() else None

    def authenticate_os_user(self, username: str, domain: str | None = None) -> Principal | None:
        candidates = [username.lower()]
        if domain:
            candidates.insert(0, f"{domain}\\{username}".lower())
        for c in candidates:
            name = self._by_os_user.get(c)
            if name:
                p = self.principals[name]
                return p if p.is_active() else None
        return None


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #
def _rules(raw, where: str) -> tuple[Rule, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise PolicyError(f"{where} must be a list of {{ tables = [...], actions = [...] }}.")
    out = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict) or set(item) - {"tables", "actions"}:
            raise PolicyError(f"{where}[{i}] must have exactly 'tables' and 'actions'.")
        tables = item.get("tables") or []
        actions = item.get("actions") or []
        if isinstance(tables, str):
            tables = [tables]
        if isinstance(actions, str):
            actions = [actions]
        for t in tables:
            if not isinstance(t, str) or (t != "*" and "." not in t):
                raise PolicyError(f"{where}[{i}]: table pattern {t!r} must be '*' or 'schema.table' (e.g. 'dbo.orders', 'sales.*').")
        bad = [a for a in actions if a not in ACTIONS]
        if bad or not actions:
            raise PolicyError(f"{where}[{i}]: actions must be some of {', '.join(ACTIONS)}; got {actions!r}.")
        if not tables:
            raise PolicyError(f"{where}[{i}]: 'tables' is empty.")
        out.append(Rule(tuple(t.lower() for t in tables), frozenset(actions)))
    return tuple(out)


_ROLE_KEYS = {"grants", "denies", "read_query", "execute_sql", "catalog", "max_rows_per_write", "database_url_env"}
_USER_KEYS = {"roles", "key_sha256", "os_users", "expires", "disabled"}


def load_policy(path: str, environ: dict[str, str] | None = None) -> Policy:
    environ = os.environ if environ is None else environ
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError as exc:
        raise PolicyError(f"Users file not found: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise PolicyError(f"Users file {path} is not valid TOML: {exc}") from exc

    unknown = set(data) - {"stamp", "roles", "users"}
    if unknown:
        raise PolicyError(f"Unknown section(s) in users file: {', '.join(sorted(unknown))}.")

    stamp = data.get("stamp", {})
    if set(stamp) - set(STAMP_KEYS) or not all(isinstance(v, str) and v for v in stamp.values()):
        raise PolicyError(f"[stamp] may only set {', '.join(STAMP_KEYS)} to column names.")

    roles = data.get("roles", {})
    for rname, r in roles.items():
        extra = set(r) - _ROLE_KEYS
        if extra:
            raise PolicyError(f"[roles.{rname}] has unknown key(s): {', '.join(sorted(extra))}.")
        m = r.get("max_rows_per_write")
        if m is not None and (not isinstance(m, int) or m < 1):
            raise PolicyError(f"[roles.{rname}] max_rows_per_write must be a positive integer.")
        env_name = r.get("database_url_env")
        if env_name and not environ.get(env_name):
            raise PolicyError(f"[roles.{rname}] database_url_env: environment variable {env_name} is not set.")

    users = data.get("users", {})
    if not users:
        raise PolicyError("The users file defines no users.")

    principals: dict[str, Principal] = {}
    by_key: dict[str, str] = {}
    by_os: dict[str, str] = {}
    for uname, u in users.items():
        extra = set(u) - _USER_KEYS
        if extra:
            raise PolicyError(f"[users.{uname}] has unknown key(s): {', '.join(sorted(extra))}.")
        role_names = u.get("roles") or []
        if isinstance(role_names, str):
            role_names = [role_names]
        if not role_names:
            raise PolicyError(f"[users.{uname}] needs at least one role.")
        missing = [r for r in role_names if r not in roles]
        if missing:
            raise PolicyError(f"[users.{uname}] refers to unknown role(s): {', '.join(missing)}.")

        rs = [roles[r] for r in role_names]
        limits = [r.get("max_rows_per_write") for r in rs]
        urls = {environ[r["database_url_env"]] for r in rs if r.get("database_url_env")}
        if len(urls) > 1:
            raise PolicyError(f"[users.{uname}] has roles with different database logins; give them one role.")
        expires = u.get("expires")
        if expires is not None and not isinstance(expires, dt.date):
            raise PolicyError(f"[users.{uname}] expires must be a date like 2027-06-30.")

        p = Principal(
            name=uname,
            roles=tuple(role_names),
            grants=tuple(g for r, n in zip(rs, role_names) for g in _rules(r.get("grants"), f"[roles.{n}].grants")),
            denies=tuple(d for r, n in zip(rs, role_names) for d in _rules(r.get("denies"), f"[roles.{n}].denies")),
            read_query=any(bool(r.get("read_query")) for r in rs),
            execute_sql=any(bool(r.get("execute_sql")) for r in rs),
            catalog=any(bool(r.get("catalog")) for r in rs),
            # the most permissive role wins; a role without a limit means no limit
            max_rows_per_write=None if any(m is None for m in limits) else max(limits),
            database_url=next(iter(urls), None),
            expires=expires,
            disabled=bool(u.get("disabled", False)),
        )
        principals[uname] = p

        key_hash = (u.get("key_sha256") or "").lower()
        if key_hash:
            if not _HEX64.match(key_hash):
                raise PolicyError(f"[users.{uname}] key_sha256 must be 64 hex characters (use --generate-key).")
            if key_hash in by_key:
                raise PolicyError(f"[users.{uname}] uses the same key as user '{by_key[key_hash]}'.")
            by_key[key_hash] = uname
        os_users = u.get("os_users") or []
        if isinstance(os_users, str):
            os_users = [os_users]
        for os_user in os_users:
            k = os_user.lower()
            if k in by_os:
                raise PolicyError(f"OS user {os_user!r} is mapped to both '{by_os[k]}' and '{uname}'.")
            by_os[k] = uname
        if not key_hash and not os_users:
            raise PolicyError(f"[users.{uname}] needs key_sha256 and/or os_users, or they can never log in.")

    return Policy(principals=principals, stamp=dict(stamp), _by_key=by_key, _by_os_user=by_os)
