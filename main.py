"""Entry point: runs the Telegram bot, the RSS collector and the daily digest."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from datetime import time as dtime
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

from database import Database
from curator import Curator
from digest import DEFAULT_SUMMARY_CHARS, DigestScheduler
from rss_monitor import FeedCollector
from telegram_bot import BOT_COMMANDS, build_application, send_digest_message
from telegram_user import UserSession

logger = logging.getLogger(__name__)


def configure_logging() -> None:
    """Configure root logging with a sensible default format."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.INFO)


def _parse_digest_time(raw: str) -> dtime:
    """Parse a HH:MM string into a time, exiting on invalid input."""
    parts = raw.strip().split(":")
    if len(parts) != 2:
        logger.error("DAILY_DIGEST_TIME must look like HH:MM (got %r)", raw)
        sys.exit(1)
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError:
        logger.error("DAILY_DIGEST_TIME must look like HH:MM (got %r)", raw)
        sys.exit(1)
    if not (0 <= hour < 24 and 0 <= minute < 60):
        logger.error("DAILY_DIGEST_TIME is out of range: %r", raw)
        sys.exit(1)
    return dtime(hour=hour, minute=minute)


def load_config() -> dict:
    """Load required configuration from environment variables.

    Raises:
        SystemExit: if a required variable is missing or invalid.
    """
    load_dotenv()

    token = os.getenv("TELEGRAM_BOT_TOKEN")
    admin_raw = os.getenv("TELEGRAM_ADMIN_ID")
    chat_raw = os.getenv("TELEGRAM_CHAT_ID", "")
    db_path = os.getenv("DATABASE_PATH", "data/rss_bot.db")
    digest_time_raw = os.getenv("DAILY_DIGEST_TIME", "07:00")
    tz_name = os.getenv("TIMEZONE", "Asia/Jakarta")
    summary_raw = os.getenv("SUMMARY_MAX_CHARS", str(DEFAULT_SUMMARY_CHARS))
    send_empty_raw = os.getenv("SEND_EMPTY_DIGEST", "false")
    first_run_raw = os.getenv("FIRST_RUN_MAX_ITEMS", "10")
    ai_enabled_raw = os.getenv("AI_ENABLED", "true")
    ai_base_url = os.getenv("AI_BASE_URL", "http://10.7.0.1:20128/v1")
    ai_key = os.getenv("AI_API_KEY", "")
    ai_model = os.getenv("AI_MODEL", "ocg/deepseek-v4.1-flash")
    ai_language = os.getenv("AI_LANGUAGE", "English")
    ai_timeout_raw = os.getenv("AI_TIMEOUT_SECONDS", "60")
    max_digest_raw = os.getenv("MAX_DIGEST_ITEMS", "12")
    split_raw = os.getenv("DIGEST_SPLIT", "true")
    min_cve_raw = os.getenv("MIN_CVE_ITEMS", "3")
    cve_score_raw = os.getenv("CVE_MIN_SCORE", "7.0")
    channel_interval_raw = os.getenv("TELEGRAM_FETCH_INTERVAL_MINUTES", "120")
    channel_check_raw = os.getenv("TELEGRAM_CHECK_MINUTES", "15")
    tg_api_id_raw = os.getenv("TELEGRAM_API_ID", "")
    tg_api_hash = os.getenv("TELEGRAM_API_HASH", "")
    tg_session = os.getenv("TELEGRAM_SESSION", "")
    tg_session_file = os.getenv(
        "TELEGRAM_SESSION_FILE", "data/telegram_session.txt"
    )

    if not token:
        logger.error("TELEGRAM_BOT_TOKEN is required")
        sys.exit(1)
    if not admin_raw:
        logger.error("TELEGRAM_ADMIN_ID is required")
        sys.exit(1)

    try:
        admin_id = int(admin_raw)
    except ValueError:
        logger.error("TELEGRAM_ADMIN_ID must be an integer")
        sys.exit(1)

    chat_id = admin_id
    if chat_raw.strip():
        try:
            chat_id = int(chat_raw)
        except ValueError:
            logger.error("TELEGRAM_CHAT_ID must be an integer")
            sys.exit(1)

    try:
        summary_chars = int(summary_raw)
    except ValueError:
        logger.error("SUMMARY_MAX_CHARS must be an integer")
        sys.exit(1)
    if summary_chars < 40:
        logger.error("SUMMARY_MAX_CHARS must be at least 40")
        sys.exit(1)

    try:
        first_run_max_items = int(first_run_raw)
    except ValueError:
        logger.error("FIRST_RUN_MAX_ITEMS must be an integer")
        sys.exit(1)

    try:
        ai_timeout = float(ai_timeout_raw)
    except ValueError:
        logger.error("AI_TIMEOUT_SECONDS must be a number")
        sys.exit(1)

    try:
        max_digest_items = int(max_digest_raw)
    except ValueError:
        logger.error("MAX_DIGEST_ITEMS must be an integer")
        sys.exit(1)
    if max_digest_items < 1:
        logger.error("MAX_DIGEST_ITEMS must be at least 1")
        sys.exit(1)

    try:
        min_cve_items = int(min_cve_raw)
        cve_min_score = float(cve_score_raw)
    except ValueError:
        logger.error("MIN_CVE_ITEMS must be an integer and CVE_MIN_SCORE a number")
        sys.exit(1)
    if min_cve_items < 0 or not 0.0 <= cve_min_score <= 10.0:
        logger.error("MIN_CVE_ITEMS >= 0 and 0 <= CVE_MIN_SCORE <= 10 required")
        sys.exit(1)

    try:
        channel_interval = int(channel_interval_raw)
        channel_check = int(channel_check_raw)
    except ValueError:
        logger.error(
            "TELEGRAM_FETCH_INTERVAL_MINUTES and TELEGRAM_CHECK_MINUTES "
            "must be integers"
        )
        sys.exit(1)
    if channel_interval < 15 or channel_check < 1:
        logger.error(
            "TELEGRAM_FETCH_INTERVAL_MINUTES must be >= 15 and "
            "TELEGRAM_CHECK_MINUTES >= 1"
        )
        sys.exit(1)

    tg_api_id = 0
    if tg_api_id_raw.strip():
        try:
            tg_api_id = int(tg_api_id_raw)
        except ValueError:
            logger.error("TELEGRAM_API_ID must be an integer")
            sys.exit(1)

    ai_enabled = ai_enabled_raw.strip().lower() in {"1", "true", "yes", "on"}
    if ai_enabled and not ai_key:
        logger.warning(
            "AI_ENABLED is set but AI_API_KEY is empty; sending plain previews"
        )
        ai_enabled = False

    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        logger.error("Unknown TIMEZONE %r (use an IANA name)", tz_name)
        sys.exit(1)

    return {
        "token": token,
        "admin_id": admin_id,
        "chat_id": chat_id,
        "db_path": db_path,
        "digest_time": _parse_digest_time(digest_time_raw),
        "timezone": tz,
        "summary_chars": summary_chars,
        "send_empty": send_empty_raw.strip().lower() in {"1", "true", "yes", "on"},
        "split_messages": split_raw.strip().lower() in {"1", "true", "yes", "on"},
        "first_run_max_items": first_run_max_items,
        "ai": {
            "enabled": ai_enabled,
            "base_url": ai_base_url,
            "api_key": ai_key,
            "model": ai_model,
            "language": ai_language,
            "timeout": ai_timeout,
            "max_digest_items": max_digest_items,
            "min_cve_items": min_cve_items,
            "cve_min_score": cve_min_score,
        },
        "channel_interval": channel_interval,
        "channel_check": channel_check,
        "telegram": {
            "api_id": tg_api_id,
            "api_hash": tg_api_hash,
            "session": tg_session,
            "session_file": tg_session_file,
        },
    }


def _load_user_session(tg: dict) -> str:
    """Return the session string from the environment or a session file."""
    if tg["session"].strip():
        return tg["session"].strip()
    path = Path(tg["session_file"])
    if path.is_file():
        return path.read_text(encoding="utf-8").strip()
    return ""


def _resolve_digest_chat(db: Database, default: int) -> int:
    """Return the chat id used for digests: stored override, else the default."""
    stored = db.get_meta("digest_chat_id")
    if stored:
        try:
            return int(stored)
        except ValueError:
            logger.warning("Ignoring invalid digest_chat_id in database: %r", stored)
    return default


async def run() -> None:
    """Start the Telegram bot, RSS collector and digest scheduler."""
    config = load_config()
    db = Database(config["db_path"])

    application = build_application(
        token=config["token"], admin_id=config["admin_id"], db=db
    )

    async def deliver(text: str) -> None:
        target = application.bot_data.get("digest_chat_id") or config["chat_id"]
        await send_digest_message(application, int(target), text)

    tg = config["telegram"]
    session_string = _load_user_session(tg)
    user_session: Optional[UserSession] = None
    if session_string and tg["api_id"] and tg["api_hash"]:
        user_session = UserSession(tg["api_id"], tg["api_hash"], session_string)
        logger.info("Telegram user session configured for channel sources")
    elif session_string:
        logger.warning(
            "A Telegram session is present but TELEGRAM_API_ID/HASH are missing"
        )
    else:
        logger.info(
            "No Telegram user session at %s; channel sources use the public "
            "preview (last ~20 posts)",
            tg["session_file"],
        )

    collector = FeedCollector(
        db=db,
        first_run_max_items=config["first_run_max_items"],
        user_session=user_session,
    )

    curator: Optional[Curator] = None
    ai = config["ai"]
    if ai["enabled"]:
        curator = Curator(
            base_url=ai["base_url"],
            api_key=ai["api_key"],
            model=ai["model"],
            language=ai["language"],
            timeout=ai["timeout"],
            max_digest_items=ai["max_digest_items"],
            min_cve_items=ai["min_cve_items"],
            cve_min_score=ai["cve_min_score"],
        )
        logger.info("AI curation enabled (model=%s)", ai["model"])
    else:
        logger.info("AI curation disabled; digests use plain previews")

    scheduler = DigestScheduler(
        db=db,
        send=deliver,
        timezone=config["timezone"],
        digest_time=config["digest_time"],
        summary_chars=config["summary_chars"],
        send_empty=config["send_empty"],
        collect=collector.collect,
        curate=curator.curate if curator is not None else None,
        split_messages=config["split_messages"],
    )
    application.bot_data["scheduler"] = scheduler
    application.bot_data["telegram_interval_minutes"] = config["channel_interval"]
    application.bot_data["user_session"] = user_session
    application.bot_data["digest_chat_id"] = _resolve_digest_chat(
        db, config["chat_id"]
    )
    logger.info(
        "Digest delivery chat: %s", application.bot_data["digest_chat_id"]
    )

    await application.initialize()
    try:
        await application.bot.set_my_commands(BOT_COMMANDS)
        logger.info("Registered %d commands in the Telegram menu", len(BOT_COMMANDS))
    except Exception:
        logger.exception("Could not register the command menu; /help still works")
    await application.start()
    if application.updater is not None:
        await application.updater.start_polling()

    # Nothing is fetched during the day: each digest run fetches every source
    # once and sends the new items immediately. A digest missed while the bot
    # was down is run as soon as it starts.
    try:
        await scheduler.catch_up_if_due()
    except Exception:
        logger.exception("Digest catch-up failed; continuing")

    digest_task = asyncio.create_task(
        scheduler.run_forever(), name="digest-scheduler"
    )
    poller_task = asyncio.create_task(
        _channel_poller(collector, config["channel_check"] * 60),
        name="channel-poller",
    )

    stop_event = asyncio.Event()

    def _request_stop(*_: object) -> None:
        logger.info("Shutdown signal received")
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_stop)
        except NotImplementedError:
            signal.signal(sig, lambda *_: _request_stop())

    logger.info(
        "RSS Feed Monitor bot is running (digest at %s %s)",
        config["digest_time"].strftime("%H:%M"),
        config["timezone"].key,
    )
    try:
        await stop_event.wait()
    finally:
        await _shutdown(application, digest_task, poller_task, user_session)


async def _channel_poller(collector: FeedCollector, check_seconds: int) -> None:
    """Quietly fetch interval-based sources (Telegram channels).

    Collection happens in the background because a channel preview only keeps
    its last ~20 posts; delivery still happens once, in the daily digest.
    """
    while True:
        try:
            await collector.collect(due_only=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Background source poll failed")
        await asyncio.sleep(check_seconds)


async def _shutdown(
    application,
    digest_task: asyncio.Task,
    poller_task: asyncio.Task,
    user_session: Optional[UserSession] = None,
) -> None:
    """Cancel background tasks and stop the Telegram application cleanly."""
    for task in (digest_task, poller_task):
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    if user_session is not None:
        try:
            await user_session.close()
        except Exception:
            logger.exception("Failed to close the user session")

    if application.updater is not None and application.updater.running:
        await application.updater.stop()
    if application.running:
        await application.stop()
    await application.shutdown()
    logger.info("Shutdown complete")


def main() -> None:
    """Configure logging and run the asyncio entry point."""
    configure_logging()
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
