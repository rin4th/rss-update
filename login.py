"""One-time Telegram login for the user-session channel reader.

Run it yourself — the phone code and 2FA password are typed here, never shared:

    python login.py                     # writes data/telegram_session.txt
    python login.py --out /tmp/ses.txt  # or a custom path

Get API_ID and API_HASH from https://my.telegram.org/apps. They can also come
from TELEGRAM_API_ID / TELEGRAM_API_HASH in the environment (or .env).
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import stat
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.sessions import StringSession

DEFAULT_OUT = "data/telegram_session.txt"


def _ask(prompt: str, default: str = "") -> str:
    try:
        value = input(prompt).strip()
    except EOFError:
        raise SystemExit("Login cancelled: no input available.")
    return value or default


async def login(api_id: int, api_hash: str, out_path: Path) -> None:
    """Authenticate interactively and write the session string to a file."""
    client: Any = TelegramClient(StringSession(), api_id, api_hash)
    await client.start(
        phone=lambda: _ask("Phone number (+countrycode): "),
        password=lambda: getpass.getpass("2FA password (blank if none): ") or "",
    )

    me = await client.get_me()
    session_string = client.session.save()
    await client.disconnect()  # type: ignore[misc]

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(session_string, encoding="utf-8")
    out_path.chmod(stat.S_IRUSR | stat.S_IWUSR)

    resolved = out_path.resolve()
    name = getattr(me, "username", None) or getattr(me, "first_name", "")
    print(f"Logged in as {name}.")
    print(f"Session written to {resolved} (mode 600).")
    if str(resolved).startswith("/app/"):
        print(
            "This is the container's data volume, not your repo checkout.\n"
            "Check it with: docker compose exec rss-bot ls -l /app/data\n"
            "Keep it there by running login through compose:\n"
            "  docker compose run --rm rss-bot python login.py"
        )
    print(
        "Set TELEGRAM_SESSION_FILE to this path, or copy the string into "
        "TELEGRAM_SESSION."
    )


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Create a Telegram session string")
    parser.add_argument(
        "--out", default=os.getenv("TELEGRAM_SESSION_FILE", DEFAULT_OUT)
    )
    args = parser.parse_args()

    api_id_raw = os.getenv("TELEGRAM_API_ID", "") or _ask("API ID: ")
    try:
        api_id = int(api_id_raw)
    except ValueError:
        raise SystemExit("API ID must be a number from https://my.telegram.org/apps")
    api_hash = os.getenv("TELEGRAM_API_HASH", "") or _ask("API hash: ")

    asyncio.run(login(api_id, api_hash, Path(args.out)))


if __name__ == "__main__":
    main()
