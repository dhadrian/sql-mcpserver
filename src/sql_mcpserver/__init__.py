"""SQL MCP server with read-only and CRUD modes."""

from .db import QueryError, SQLDatabase
from .server import create_server, main

__all__ = ["QueryError", "SQLDatabase", "create_server", "main"]
__version__ = "0.1.0"
