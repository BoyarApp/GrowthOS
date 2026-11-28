"""Read a workspace through the REST SDK; credentials stay in the environment."""

import asyncio
import json
import os

from integrations.growthos_client import GrowthOSClient


async def main():
    async with GrowthOSClient(
        os.environ.get("GROWTHOS_URL", "http://localhost:8000"), os.environ["GROWTHOS_TOKEN"]
    ) as client:
        print(json.dumps(await client.get_balance(), indent=2))


if __name__ == "__main__":
    asyncio.run(main())
