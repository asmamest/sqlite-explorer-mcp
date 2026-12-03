"""Mini client MCP pour tester le serveur en stdio.

Usage:
    python examples/client_demo.py
"""
import asyncio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import os
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

async def main() -> None:
    params = StdioServerParameters(
        command="python",
        args=["sqlite_explorer.py"],
        env={
            "SQLITE_DB_PATH": os.path.join(BASE, "demo.db"),
            "SQLITE_SCHEMA_DESCRIPTIONS": os.path.join(BASE, "schema_descriptions.json"),
        },
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            tools = await session.list_tools()
            print("Tools disponibles :")
            for t in tools.tools:
                print(" -", t.name)

            print("\n--- list_tables ---")
            r = await session.call_tool("list_tables", {})
            print(r.content[0].text)

            print("\n--- discover_schema_for_question ---")
            r = await session.call_tool(
                "discover_schema_for_question",
                {"question": "clients et leurs commandes"},
            )
            print(r.content[0].text)

            print("\n--- suggest_joins ---")
            r = await session.call_tool(
                "suggest_joins",
                {"table_names": ["orders", "customers"]},
            )
            print(r.content[0].text)


if __name__ == "__main__":
    asyncio.run(main())