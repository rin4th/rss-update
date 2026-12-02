"""Entry point: runs the Telegram bot, the RSS collector and the daily digest."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from datetime import time as dtime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

from database import Database
from digest import DEFAULT_SUMMARY_CHARS, DigestScheduler
from rss_monitor import RSSMonitor
from telegram_bot import build_application, send_digest_message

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
    interval_raw = os.getenv("POLLING_INTERVAL_MINUTES", "15")
    db_path = os.getenv("DATABASE_PATH", "data/rss_bot.db")
    digest_time_raw = os.getenv("DAILY_DIGEST_TIME", "08:00")
    tz_name = os.getenv("TIMEZONE", "Asia/Jakarta")
    summary_raw = os.getenv("SUMMARY_MAX_CHARS", str(DEFAULT_SUMMARY_CHARS))
    send_empty_raw = os.getenv("SEND_EMPTY_DIGEST", "false")
    first_run_raw = os.getenv("FIRST_RUN_MAX_ITEMS", "10")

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

    try:
        interval = int(interval_raw)
    except ValueError:
        logger.error("POLLING_INTERVAL_MINUTES must be an integer")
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
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        logger.error("Unknown TIMEZONE %r (use an IANA name)", tz_name)
        sys.exit(1)

    return {
        "token": token,
        "admin_id": admin_id,
        "interval": interval,
        "db_path": db_path,
        "digest_time": _parse_digest_time(digest_time_raw),
        "timezone": tz,
        "summary_chars": summary_chars,
        "send_empty": send_empty_raw.strip().lower() in {"1", "true", "yes", "on"},
        "first_run_max_items": first_run_max_items,
    }


async def run() -> None:
    """Start the Telegram bot, RSS collector and digest scheduler."""
    config = load_config()
    db = Database(config["db_path"])

    application = build_application(
        token=config["token"], admin_id=config["admin_id"], db=db
    )

    async def deliver(text: str) -> None:
        await send_digest_message(application, config["admin_id"], text)

    scheduler = DigestScheduler(
        db=db,
        send=deliver,
        timezone=config["timezone"],
        digest_time=config["digest_time"],
        summary_chars=config["summary_chars"],
        send_empty=config["send_empty"],
    )
    application.bot_data["scheduler"] = scheduler

    monitor = RSSMonitor(
        db=db,
        interval_minutes=config["interval"],
        first_run_max_items=config["first_run_max_items"],
    )

    await application.initialize()
    await application.start()
    if application.updater is not None:
        await application.updater.start_polling()

    # Collect once before scheduling so a restart can still deliver today's
    # digest, then keep polling on the configured interval.
    try:
        await monitor.poll_once()
    except Exception:
        logger.exception("Initial poll failed; continuing")

    try:
        await scheduler.catch_up_if_due()
    except Exception:
        logger.exception("Digest catch-up failed; continuing")

    monitor_task = asyncio.create_task(
        monitor.run_forever(first_poll=False), name="rss-monitor"
    )
    digest_task = asyncio.create_task(
        scheduler.run_forever(), name="digest-scheduler"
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
        await _shutdown(application, monitor_task, digest_task)


async def _shutdown(
    application, monitor_task: asyncio.Task, digest_task: asyncio.Task
) -> None:
    """Cancel background tasks and stop the Telegram application cleanly."""
    for task in (monitor_task, digest_task):
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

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
