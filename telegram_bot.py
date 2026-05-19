"""Telegram bot command handlers and notification sending."""

from __future__ import annotations

import html
import logging
from functools import wraps
from typing import Awaitable, Callable

from telegram import Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
)

from database import Database
from rss_monitor import Article, get_feed_title, parse_feed

logger = logging.getLogger(__name__)


WELCOME_MESSAGE = (
    "Welcome to the RSS Feed Monitor bot.\n\n"
    "I poll your RSS feeds and notify you about new articles.\n\n"
    "Use /help to see available commands."
)

HELP_MESSAGE = (
    "Available commands:\n\n"
    "/start - Show welcome message\n"
    "/help - Show this help text\n"
    "/add_feed <RSS_URL> - Add a new RSS feed\n"
    "/list_feeds - List monitored feeds\n"
    "/remove_feed <FEED_ID> - Remove a feed by id"
)


def admin_only(
    handler: Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[None]],
) -> Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[None]]:
    """Decorator that rejects updates from non-admin users."""

    @wraps(handler)
    async def wrapper(
        update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        admin_id: int = context.application.bot_data["admin_id"]
        user = update.effective_user
        if user is None or user.id != admin_id:
            logger.warning(
                "Rejected command from unauthorized user id=%s",
                getattr(user, "id", None),
            )
            if update.message is not None:
                await update.message.reply_text(
                    "You are not authorized to use this bot."
                )
            return
        await handler(update, context)

    return wrapper


@admin_only
async def cmd_start(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /start."""
    if update.message is not None:
        await update.message.reply_text(WELCOME_MESSAGE)


@admin_only
async def cmd_help(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /help."""
    if update.message is not None:
        await update.message.reply_text(HELP_MESSAGE)


@admin_only
async def cmd_add_feed(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /add_feed <RSS_URL>."""
    message = update.message
    if message is None:
        return

    if not context.args:
        await message.reply_text("Usage: /add_feed <RSS_URL>")
        return

    url = context.args[0].strip()
    db: Database = context.application.bot_data["db"]

    parsed = await _parse_feed_async(url)
    if parsed is None:
        await message.reply_text(
            "Could not parse that URL as an RSS feed. Double-check it and try again."
        )
        return

    title = get_feed_title(parsed, url)
    feed_id = db.add_feed(url, title)

    if feed_id is None:
        await message.reply_text("That feed is already in the list.")
        return

    await message.reply_text(
        f"Added feed #{feed_id}: {title}"
    )


@admin_only
async def cmd_list_feeds(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /list_feeds."""
    message = update.message
    if message is None:
        return

    db: Database = context.application.bot_data["db"]
    feeds = db.list_feeds(active_only=False)

    if not feeds:
        await message.reply_text("No feeds yet. Add one with /add_feed <URL>.")
        return

    lines = ["Monitored feeds:"]
    for feed in feeds:
        title = feed["title"] or "(no title)"
        lines.append(f"#{feed['id']} - {title}\n  {feed['url']}")
    await message.reply_text("\n".join(lines))


@admin_only
async def cmd_remove_feed(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /remove_feed <FEED_ID>."""
    message = update.message
    if message is None:
        return

    if not context.args:
        await message.reply_text("Usage: /remove_feed <FEED_ID>")
        return

    try:
        feed_id = int(context.args[0])
    except ValueError:
        await message.reply_text("Feed id must be an integer.")
        return

    db: Database = context.application.bot_data["db"]
    if db.remove_feed(feed_id):
        await message.reply_text(f"Removed feed #{feed_id}.")
    else:
        await message.reply_text(f"No feed with id {feed_id}.")


async def _parse_feed_async(url: str):
    """Parse a feed off the event loop to keep the bot responsive."""
    import asyncio

    return await asyncio.to_thread(parse_feed, url)


def format_article(article: Article) -> str:
    """Render an article as an HTML-formatted Telegram message."""
    title = html.escape(article.title)
    feed_title = html.escape(article.feed_title)
    published = html.escape(article.published) if article.published else ""

    parts = [
        f"<b>{feed_title}</b>",
        f"<a href=\"{html.escape(article.link, quote=True)}\">{title}</a>",
    ]
    if published:
        parts.append(published)
    return "\n".join(parts)


async def send_article(
    application: Application, chat_id: int, article: Article
) -> None:
    """Send a formatted article message to a chat.

    Raises TelegramError so the caller can decide whether to mark the article
    processed.
    """
    text = format_article(article)
    try:
        await application.bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=False,
        )
    except TelegramError:
        logger.exception("Failed to send article to chat %d", chat_id)
        raise


def build_application(
    token: str, admin_id: int, db: Database
) -> Application:
    """Construct the python-telegram-bot Application with all handlers."""
    application = Application.builder().token(token).build()
    application.bot_data["admin_id"] = admin_id
    application.bot_data["db"] = db

    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("help", cmd_help))
    application.add_handler(CommandHandler("add_feed", cmd_add_feed))
    application.add_handler(CommandHandler("list_feeds", cmd_list_feeds))
    application.add_handler(CommandHandler("remove_feed", cmd_remove_feed))

    return application
