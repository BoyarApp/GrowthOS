"""Exercise the Steward integration contract without assuming its source layout.

GROWTHOS_URL=http://localhost:8000 GROWTHOS_TOKEN=... python -m integrations.steward_mcp
This example reads tool metadata and usage only; it performs no public action.
"""

import asyncio
import json
import os

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


async def main():
    endpoint = os.environ.get("GROWTHOS_URL", "http://localhost:8000").rstrip("/") + "/mcp"
    token = os.environ["GROWTHOS_TOKEN"]
    async with httpx.AsyncClient(headers={"Authorization": "Bearer " + token}, timeout=30) as http:
        async with streamable_http_client(endpoint, http_client=http) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                print(json.dumps({"tools": [tool.name for tool in tools.tools]}, indent=2))
                result = await session.call_tool("get_balance", {})
                print(json.dumps(result.structuredContent, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
