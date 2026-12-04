"""Telegram bot command handlers and digest delivery."""

from __future__ import annotations

import asyncio
import html
import logging
from datetime import timedelta
from functools import wraps
from typing import Awaitable, Callable

from telegram import BotCommand, LinkPreviewOptions, Update
from telegram.constants import ParseMode
from telegram.error import RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
)

from database import Database
from rss_monitor import get_feed_title, parse_feed
from taxonomy import CATEGORIES, describe, help_lines, is_valid, normalize
from telegram_source import channel_username, fetch_channel

logger = logging.getLogger(__name__)


WELCOME_MESSAGE = (
    "Welcome to the RSS Feed Monitor bot.\n\n"
    "I collect your RSS feeds and send you one digest per day.\n\n"
    "Use /help to see available commands."
)

HELP_MESSAGE = (
    "Available commands:\n\n"
    "/start - Show welcome message\n"
    "/help - Show this help text\n"
    "/add_feed <RSS_URL> [category] - Add a new RSS feed\n"
    "/add_channel <@name|t.me/name> [category] - Add a public Telegram channel\n"
    "/list_feeds - List monitored feeds\n"
    "/remove_feed <FEED_ID> - Remove a feed by id\n"
    "/set_category <FEED_ID> <name> - Set a feed's category\n"
    "/set_prompt <FEED_ID> <text> - Instruction for the AI curator\n"
    "/chatid - Show this chat id and where digests go\n"
    "/set_digest_chat [default] - Deliver digests to this chat\n"
    "/digest_now - Fetch sources and send the digest immediately\n"
    "/status - Show pending items and the next digest time\n\n"
    "Categories (optional, calibrates the AI):\n"
    + "\n".join(f"  {line}" for line in help_lines())
)


BOT_COMMANDS = [
    BotCommand("start", "Welcome message"),
    BotCommand("help", "List commands and categories"),
    BotCommand("add_feed", "Add an RSS feed: /add_feed <url> [category]"),
    BotCommand("add_channel", "Add a public Telegram channel"),
    BotCommand("list_feeds", "List sources with their categories"),
    BotCommand("remove_feed", "Remove a source by id"),
    BotCommand("set_category", "Set a source category"),
    BotCommand("set_prompt", "Per-source instruction for the AI"),
    BotCommand("chatid", "Show this chat id and the digest target"),
    BotCommand("set_digest_chat", "Deliver digests to this chat"),
    BotCommand("digest_now", "Fetch sources and send the digest now"),
    BotCommand("status", "Pending items and next digest time"),
]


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


def _unknown_category(raw: str) -> str:
    """Build the reply shown when a category is not in the taxonomy."""
    lines = "\n".join(f"  {line}" for line in help_lines())
    return (
        f"Unknown category '{raw}'. Available categories:\n{lines}\n"
        "Leave it empty to skip."
    )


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
        await message.reply_text("Usage: /add_feed <RSS_URL> [category]")
        return

    url = context.args[0].strip()
    category = normalize(" ".join(context.args[1:]))
    if not is_valid(category):
        await message.reply_text(_unknown_category(category))
        return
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

    if category:
        db.set_feed_profile(feed_id, category=category)

    reply = (
        f"Added feed #{feed_id}: {html.escape(title, quote=False)}"
        + (f" [{html.escape(category, quote=False)}]" if category else "")
        + "\nNew articles will appear in the next daily digest."
    )
    await message.reply_text(reply)


@admin_only
async def cmd_add_channel(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /add_channel <@name|t.me/name> [category]."""
    message = update.message
    if message is None:
        return

    args = context.args or []
    if not args:
        await message.reply_text(
            "Usage: /add_channel <@name|t.me/name> [category]"
        )
        return

    username = channel_username(args[0])
    if not username:
        await message.reply_text("Could not parse that channel name.")
        return
    category = normalize(" ".join(args[1:]))
    if not is_valid(category):
        await message.reply_text(_unknown_category(category))
        return
    db: Database = context.application.bot_data["db"]
    user_session = context.application.bot_data.get("user_session")

    if user_session is not None:
        try:
            title, _ = await user_session.resolve(args[0])
        except Exception as exc:
            await message.reply_text(
                f"Could not resolve @{username} with your account: {exc}"
            )
            return
        feed_id = db.add_feed(
            f"https://t.me/{username}",
            title or f"Telegram: @{username}",
            kind="telegram_user",
            interval_minutes=None,
        )
        if feed_id is None:
            await message.reply_text("That channel is already in the list.")
            return
        if category:
            db.set_feed_profile(feed_id, category=category)
        await message.reply_text(
            f"Added channel #{feed_id}: {html.escape(title or username, quote=False)}"
            + (f" [{html.escape(category, quote=False)}]" if category else "")
            + "\nRead through your account, so there is no 20-post limit."
        )
        return

    title, posts = await asyncio.to_thread(fetch_channel, username)
    if not posts:
        await message.reply_text(
            f"@{username} exposes no posts. Only public channels with an open "
            "web preview can be read without a Telegram session."
        )
        return

    interval = int(
        context.application.bot_data.get("telegram_interval_minutes", 120)
    )
    feed_id = db.add_feed(
        f"https://t.me/{username}",
        title or f"Telegram: @{username}",
        kind="telegram",
        interval_minutes=interval,
    )
    if feed_id is None:
        await message.reply_text("That channel is already in the list.")
        return

    if category:
        db.set_feed_profile(feed_id, category=category)

    reply = (
        f"Added channel #{feed_id}: {html.escape(title or username, quote=False)}"
        + (f" [{html.escape(category, quote=False)}]" if category else "")
        + f"\nFetched every {interval} min; posts appear in the daily digest."
    )
    await message.reply_text(reply)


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
        category = feed["category"] or "uncategorised"
        kind = feed["kind"] or "rss"
        lines.append(
            f"#{feed['id']} - {title} [{category}] ({kind})\n  {feed['url']}"
        )
        if feed["prompt"]:
            lines.append(f"  prompt: {feed['prompt']}")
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


@admin_only
async def cmd_set_category(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /set_category <FEED_ID> <name>."""
    message = update.message
    if message is None:
        return

    args = context.args or []
    if len(args) < 2:
        await message.reply_text("Usage: /set_category <FEED_ID> <name>")
        return

    try:
        feed_id = int(args[0])
    except ValueError:
        await message.reply_text("Feed id must be an integer.")
        return

    category = normalize(" ".join(args[1:]))
    if not is_valid(category):
        await message.reply_text(_unknown_category(category))
        return
    db: Database = context.application.bot_data["db"]
    if db.set_feed_profile(feed_id, category=category):
        await message.reply_text(
            f"Feed #{feed_id} category set to: {category}"
        )
    else:
        await message.reply_text(f"No feed with id {feed_id}.")


@admin_only
async def cmd_set_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /set_prompt <FEED_ID> <instruction>."""
    message = update.message
    if message is None:
        return

    args = context.args or []
    if len(args) < 2:
        await message.reply_text("Usage: /set_prompt <FEED_ID> <instruction>")
        return

    try:
        feed_id = int(args[0])
    except ValueError:
        await message.reply_text("Feed id must be an integer.")
        return

    prompt = " ".join(args[1:]).strip()
    db: Database = context.application.bot_data["db"]
    if db.set_feed_profile(feed_id, prompt=prompt):
        await message.reply_text(
            f"Feed #{feed_id} instruction set to: {prompt}"
        )
    else:
        await message.reply_text(f"No feed with id {feed_id}.")


@admin_only
async def cmd_chatid(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /chatid: show this chat and the digest target."""
    message = update.message
    chat = update.effective_chat
    if message is None or chat is None:
        return
    target = context.application.bot_data.get("digest_chat_id")
    await message.reply_text(
        f"This chat id: {chat.id}\nDigest target: {target or 'admin chat'}"
    )


@admin_only
async def cmd_set_digest_chat(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /set_digest_chat: send daily digests to the current chat."""
    message = update.message
    chat = update.effective_chat
    if message is None or chat is None:
        return

    db: Database = context.application.bot_data["db"]
    args = context.args or []
    if args and args[0].lower() in {"default", "reset"}:
        db.set_meta("digest_chat_id", "")
        context.application.bot_data["digest_chat_id"] = None
        await message.reply_text(
            "Digest delivery reset to TELEGRAM_CHAT_ID (or the admin chat)."
        )
        return

    db.set_meta("digest_chat_id", str(chat.id))
    context.application.bot_data["digest_chat_id"] = chat.id
    await message.reply_text(
        f"Digests will be delivered to this chat ({chat.id})."
    )


@admin_only
async def cmd_digest_now(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /digest_now: flush the pending queue immediately."""
    message = update.message
    if message is None:
        return

    scheduler = context.application.bot_data.get("scheduler")
    if scheduler is None:
        await message.reply_text("Digest scheduler is not ready yet.")
        return

    status = await message.reply_text("Fetching sources and building digest...")
    fetched, feeds_sent, articles_sent = await scheduler.run_digest(force=True)
    if articles_sent:
        summary = (
            f"Digest sent: {articles_sent} item(s) from {feeds_sent} source(s) "
            f"({fetched} fetched)."
        )
    else:
        summary = f"Nothing new to send right now ({fetched} fetched)."
    await status.edit_text(summary)


@admin_only
async def cmd_status(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /status: report queue size and schedule."""
    message = update.message
    if message is None:
        return

    db: Database = context.application.bot_data["db"]
    scheduler = context.application.bot_data.get("scheduler")

    feeds = db.list_feeds(active_only=True)
    pending = db.count_pending()
    last = db.get_meta("last_digest_date") or "never"

    lines = [
        f"Feeds: {len(feeds)} active",
        f"Pending articles: {pending}",
        f"Last digest: {last}",
        f"Digest chat: {context.application.bot_data.get('digest_chat_id') or 'admin chat'}",
    ]
    if scheduler is not None and scheduler.next_run is not None:
        lines.append(
            "Next digest: "
            f"{scheduler.next_run.strftime('%Y-%m-%d %H:%M')} ({scheduler.tz.key})"
        )
    await message.reply_text("\n".join(lines))


async def _parse_feed_async(url: str):
    """Parse a feed off the event loop to keep the bot responsive."""
    return await asyncio.to_thread(parse_feed, url)


async def send_digest_message(
    application: Application, chat_id: int, text: str
) -> None:
    """Send one formatted digest page with link previews disabled.

    Splitting the digest into several messages can hit Telegram's per-chat
    flood limit; a RetryAfter is slept off and retried once.

    Raises:
        TelegramError: if Telegram rejects the message.
    """

    async def _send() -> None:
        await application.bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )

    try:
        await _send()
    except RetryAfter as exc:
        retry_after = getattr(exc, "retry_after", 5)
        delay = (
            retry_after.total_seconds()
            if isinstance(retry_after, timedelta)
            else float(retry_after)
        )
        logger.warning("Telegram flood wait %.0fs; retrying once", delay)
        await asyncio.sleep(delay + 1)
        await _send()
    except TelegramError:
        logger.exception("Failed to send digest to chat %d", chat_id)
        raise


def build_application(
    token: str, admin_id: int, db: Database
) -> Application:
    """Construct the python-telegram-bot Application with all handlers."""
    application = Application.builder().token(token).build()
    application.bot_data["admin_id"] = admin_id
    application.bot_data["db"] = db
    application.bot_data["scheduler"] = None

    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("help", cmd_help))
    application.add_handler(CommandHandler("add_feed", cmd_add_feed))
    application.add_handler(CommandHandler("add_channel", cmd_add_channel))
    application.add_handler(CommandHandler("list_feeds", cmd_list_feeds))
    application.add_handler(CommandHandler("remove_feed", cmd_remove_feed))
    application.add_handler(CommandHandler("set_category", cmd_set_category))
    application.add_handler(CommandHandler("set_prompt", cmd_set_prompt))
    application.add_handler(CommandHandler("chatid", cmd_chatid))
    application.add_handler(
        CommandHandler("set_digest_chat", cmd_set_digest_chat)
    )
    application.add_handler(CommandHandler("digest_now", cmd_digest_now))
    application.add_handler(CommandHandler("status", cmd_status))

    return application
