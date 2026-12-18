"""SQL MCP server with read-only and CRUD modes and per-user rights."""

from .audit import AuditLog
from .authz import AccessDenied, Policy, PolicyError, Principal, generate_key, hash_key, load_policy
from .db import SQLDatabase
from .server import create_server, main
from .sqlguard import QueryError, ensure_read_only

__all__ = [
    "AccessDenied",
    "AuditLog",
    "Policy",
    "PolicyError",
    "Principal",
    "QueryError",
    "SQLDatabase",
    "create_server",
    "ensure_read_only",
    "generate_key",
    "hash_key",
    "load_policy",
    "main",
]
__version__ = "0.3.0"
