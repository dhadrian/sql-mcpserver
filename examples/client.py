"""A tiny command-line MCP client for trying sql-mcpserver by hand.

Over HTTP (server started with --transport streamable-http):
    python examples/client.py --key <key> tools
    python examples/client.py --key <key> call select_rows table=orders limit=5

Over stdio (the client starts the server itself; everything after "--" is the server command):
    python examples/client.py --stdio tools -- python -m sql_mcpserver --url sqlite:///demo/demo.db --users-file demo/users.toml --mode crud

Arguments are key=value. Values are read as JSON when they parse (numbers, true/false, null,
[lists], {objects}) and as text otherwise. Dots build nested objects, so you rarely need quotes:
    values.qty=5 where.item=pens            ->  {"values": {"qty": 5}, "where": {"item": "pens"}}
    "where.qty.>=" 5   or  "where.qty.>=5"  ->  {"where": {"qty": {">=": 5}}}
    where.id=[1,2]                          ->  {"where": {"id": [1, 2]}}
    rows.0.item=pens rows.0.qty=3           ->  {"rows": [{"item": "pens", "qty": 3}]}
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamablehttp_client

_OP_SUFFIX = re.compile(r"^(.*\.)(>=|<=|!=|<>|=|>|<)(.+)$")  # "where.qty.>=5" -> key "where.qty.>=", value "5"


def parse_args(pairs: list[str]) -> dict:
    out: dict = {}
    it = iter(pairs)
    for pair in it:
        m = _OP_SUFFIX.match(pair)
        if m:
            key, raw = m.group(1) + m.group(2), m.group(3)
        elif "=" in pair:
            key, raw = pair.split("=", 1)
        elif pair.endswith((">=", "<=", "!=", "<>", ">", "<")):
            key, raw = pair, next(it, "")
        else:
            raise SystemExit(f"Expected key=value, got {pair!r}")
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            value = raw
        node = out
        parts = key.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value
    return _lists(out)


def _lists(node):
    """Turn objects whose keys are all 0, 1, 2... into lists: rows.0.item=a -> {"rows": [{"item": "a"}]}."""
    if isinstance(node, dict):
        node = {k: _lists(v) for k, v in node.items()}
        if node and all(k.isdigit() for k in node):
            return [node[k] for k in sorted(node, key=int)]
    return node


def show(result) -> None:
    for block in result.content:
        text = getattr(block, "text", None)
        if text is None:
            print(block)
            continue
        try:
            print(json.dumps(json.loads(text), indent=2, ensure_ascii=False))
        except json.JSONDecodeError:
            print(text)
    if result.isError:
        print("(the server returned an error)", file=sys.stderr)


async def run(session: ClientSession, command: str, rest: list[str]) -> int:
    await session.initialize()
    if command == "tools":
        for tool in (await session.list_tools()).tools:
            summary = (tool.description or "").strip().splitlines()[0]
            print(f"{tool.name:<32} {summary}")
        return 0
    if not rest:
        raise SystemExit("call needs a tool name, e.g.: call select_rows table=orders")
    args = parse_args(rest[1:])
    print(f"> {rest[0]} {json.dumps(args)}", file=sys.stderr)
    result = await session.call_tool(rest[0], args)
    show(result)
    return 1 if result.isError else 0


async def main() -> int:
    argv = sys.argv[1:]
    server_cmd: list[str] = []
    if "--" in argv:
        i = argv.index("--")
        argv, server_cmd = argv[:i], argv[i + 1 :]

    parser = argparse.ArgumentParser(description="Try sql-mcpserver tools from the terminal.")
    parser.add_argument("--url", default="http://127.0.0.1:8000/mcp", help="server URL for HTTP (default: %(default)s)")
    parser.add_argument("--key", help="your API key (HTTP)")
    parser.add_argument("--stdio", action="store_true", help="start the server command given after -- and talk over stdio")
    parser.add_argument("command", choices=["tools", "call"])
    parser.add_argument("rest", nargs="*", help="tool name and key=value arguments")
    args = parser.parse_args(argv)

    if args.stdio:
        if not server_cmd:
            raise SystemExit("--stdio needs the server command after --")
        # pass our whole environment, so DATABASE_URL / SQL_MCP_API_KEY etc. reach the server
        params = StdioServerParameters(command=server_cmd[0], args=server_cmd[1:], env=dict(os.environ))
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                return await run(session, args.command, args.rest)

    headers = {"Authorization": f"Bearer {args.key}"} if args.key else {}
    try:
        async with streamablehttp_client(args.url, headers=headers) as (read, write, _):
            async with ClientSession(read, write) as session:
                return await run(session, args.command, args.rest)
    except BaseException as exc:  # connection refused / 401 arrive wrapped in task groups
        leaf = exc
        while isinstance(leaf, BaseExceptionGroup) and leaf.exceptions:
            leaf = leaf.exceptions[0]
        if isinstance(leaf, (KeyboardInterrupt, SystemExit)):
            raise
        message = str(leaf)
        if "401" in message:
            message = "401 Unauthorized: missing or wrong key (pass --key)."
        print(f"Could not talk to {args.url}: {message}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
