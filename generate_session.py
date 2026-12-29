"""Optional helper script to generate a Pyrogram/Pyrofork StringSession."""

from __future__ import annotations

import asyncio

from pyrogram import Client


async def main() -> None:
    api_id = int(input("Enter API_ID: ").strip())
    api_hash = input("Enter API_HASH: ").strip()

    async with Client(
        name="session_gen",
        api_id=api_id,
        api_hash=api_hash,
        in_memory=True,
    ) as app:
        session_string = await app.export_session_string()
        print("\n=== YOUR USER_STRING_SESSION (keep this secret!) ===\n")
        print(session_string)
        print("\n====================================================\n")


if __name__ == "__main__":
    asyncio.run(main())
