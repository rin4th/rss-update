"""Entry point: starts the Telegram bot and the RSS polling loop together."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from typing import Optional

from dotenv import load_dotenv

from database import Database
from rss_monitor import Article, RSSMonitor
from telegram_bot import build_application, send_article

logger = logging.getLogger(__name__)


def configure_logging() -> None:
    """Configure root logging with a sensible default format."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.INFO)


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

    return {
        "token": token,
        "admin_id": admin_id,
        "interval": interval,
        "db_path": db_path,
    }


async def run() -> None:
    """Start the Telegram bot and RSS monitor and run until cancelled."""
    config = load_config()
    db = Database(config["db_path"])

    application = build_application(
        token=config["token"], admin_id=config["admin_id"], db=db
    )

    async def notify(article: Article) -> None:
        await send_article(application, config["admin_id"], article)

    monitor = RSSMonitor(
        db=db, notify=notify, interval_minutes=config["interval"]
    )

    await application.initialize()
    await application.start()
    if application.updater is not None:
        await application.updater.start_polling()

    monitor_task = asyncio.create_task(
        monitor.run_forever(), name="rss-monitor"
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

    logger.info("RSS Feed Monitor bot is running")
    try:
        await stop_event.wait()
    finally:
        await _shutdown(application, monitor_task)


async def _shutdown(application, monitor_task: asyncio.Task) -> None:
    """Cancel the monitor task and stop the Telegram application cleanly."""
    monitor_task.cancel()
    try:
        await monitor_task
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
