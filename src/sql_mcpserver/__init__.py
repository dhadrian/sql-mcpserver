"""SQL MCP server with read-only and CRUD modes."""

from .audit import AuditLog
from .db import SQLDatabase
from .server import create_server, main
from .sqlguard import QueryError, ensure_read_only

__all__ = ["AuditLog", "QueryError", "SQLDatabase", "create_server", "ensure_read_only", "main"]
__version__ = "0.2.0"
