"""Copies the relay's tools and instructions into angelia_post/connect.py.

Run it after changing a tool: python -m tests.update_connect
"""
import asyncio
import json
import tempfile
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from angelia_post import connect, server
from angelia_post.store import Store

START = "# --- copied from the relay by tests/update_connect.py; do not edit ---\n"
END = "# --- end of the copy ---\n"


def relay_tools() -> list:
    with tempfile.TemporaryDirectory() as folder:
        mcp = FastMCP("Angelia Post")
        server.add_tools(mcp, Store(Path(folder) / "unused.sqlite3"))
        tools = asyncio.run(mcp.list_tools())
    return [tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in tools]


def main() -> None:
    path = Path(connect.__file__)
    text = path.read_text(encoding="utf-8")
    before, rest = text.split(START)
    after = rest.split(END)[1]
    tools = "".join(f"    {json.dumps(json.dumps(tool, separators=(',', ':')))},\n" for tool in relay_tools())
    lines = "".join(f"    {json.dumps(line)}\n" for line in server.INSTRUCTIONS.splitlines(keepends=True))
    path.write_text(f"{before}{START}INSTRUCTIONS = (\n{lines})\nTOOLS = [json.loads(tool) for tool in (\n{tools})]\n"
                    f"{END}{after}", encoding="utf-8")


if __name__ == "__main__":
    main()
