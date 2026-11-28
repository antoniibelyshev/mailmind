"""MCP server (stdio) exposing the assistant's tools to other agents.

Read-only base: search_threads, get_thread, list_open_items, stats. Opt-in capabilities:
"state" (mark_done, snooze, set_sender_rule, unlink_thread, reopen_thread: local state only)
and "gmail" (search_gmail: read-only fetch into the local DB). Gmail is never modified; nothing
here calls Claude or Telegram. stdout carries the protocol, so all logging goes to stderr.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Sequence
from typing import Any

import anyio
from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

from . import __version__, assistant, db, gmail
from .config import Settings

log = logging.getLogger("mailmind.mcp")


class McpError(Exception):
    """The server cannot start with the requested capabilities."""


def tools_for(allow: Sequence[str]) -> list[dict[str, Any]]:
    """Assistant tool definitions for the base plus the selected capabilities."""
    tools = list(assistant.TOOLS)
    if "state" in allow:
        tools += assistant.STATE_TOOLS
    if "gmail" in allow:
        tools.append(assistant.GMAIL_TOOL)
    return tools


def build_server(
    conn: sqlite3.Connection,
    allow: Sequence[str] = (),
    gmail_search: assistant.GmailSearch | None = None,
) -> Server[Any]:
    """The MCP server serving exactly the tools of `allow` (plus the read-only base)."""
    if "gmail" in allow and gmail_search is None:
        raise McpError("the gmail capability needs a Gmail search function")
    tools = tools_for(allow)
    names = {t["name"] for t in tools}
    listing = [
        types.Tool(name=t["name"], description=t["description"], input_schema=t["input_schema"])
        for t in tools
    ]

    async def on_list_tools(ctx: Any, params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=listing)

    async def on_call_tool(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        def fail(message: str) -> types.CallToolResult:
            text = json.dumps({"error": message})
            return types.CallToolResult(content=[types.TextContent(text=text)], is_error=True)

        if params.name not in names:
            return fail(f"tool {params.name!r} is not available on this server")
        try:
            result = assistant.execute_tool(
                conn,
                params.name,
                dict(params.arguments or {}),
                gmail_search=gmail_search if "gmail" in allow else None,
            )
        except Exception as exc:  # never crash the server on a tool failure
            log.exception("tool %s failed", params.name)
            return fail(str(exc))
        text = json.dumps(result, ensure_ascii=False, default=str)
        is_error = isinstance(result, dict) and "error" in result
        return types.CallToolResult(content=[types.TextContent(text=text)], is_error=is_error)

    return Server(
        "mailmind", version=__version__, on_list_tools=on_list_tools, on_call_tool=on_call_tool
    )


def serve(settings: Settings, allow: Sequence[str]) -> None:
    """Run the stdio server until the client disconnects."""
    gmail_search = None
    conn = db.connect(settings.db_path)
    try:
        if "gmail" in allow:
            client = gmail.try_client(settings)
            if client is None:
                raise McpError(
                    "the gmail capability needs cached Gmail credentials; run `mailmind auth` "
                    "first (or drop --allow gmail)"
                )
            gmail_search = assistant.make_gmail_search(conn, client, settings)
        server = build_server(conn, allow, gmail_search)
        log.info(
            "mailmind MCP server (stdio) capabilities: base%s; tools: %s",
            "".join(f" + {a}" for a in allow),
            ", ".join(t["name"] for t in tools_for(allow)),
        )

        async def main() -> None:
            async with stdio_server() as (read, write):
                await server.run(read, write, server.create_initialization_options())

        anyio.run(main)
    finally:
        conn.close()
