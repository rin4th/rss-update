# RSS Feed Monitor Telegram Bot

A Python bot that collects RSS feeds and sends one compact digest per feed every day to a Telegram chat. Feeds are managed dynamically through bot commands and stored in SQLite.

## Features

- Daily digest per feed at a fixed local time (no per-article spam)
- Short summaries (truncated, HTML stripped) and link previews disabled
- Automatic catch-up: a digest missed during downtime is sent on restart
- Polling and delivery are decoupled, so nothing is lost if Telegram is down
- First digest of a new feed is capped so the backlog does not flood the chat
- Dynamic feed management via bot commands
- Admin-only command authorization
- Persistent state in SQLite, deduplicated by article guid or link

## Requirements

- Python 3.11+ (for local runs)
- Docker and Docker Compose (for containerized runs)
- A Telegram bot token from [@BotFather](https://t.me/BotFather)
- Your Telegram numeric user id (e.g. from [@userinfobot](https://t.me/userinfobot))

## Project layout

```
.
├── main.py             # Entry point: bot, collector and digest scheduler
├── database.py         # SQLite schema, migrations and CRUD
├── rss_monitor.py      # Feed polling and article collection
├── digest.py           # Digest rendering and daily scheduler
├── telegram_bot.py     # Command handlers and message delivery
├── tests/              # Unit tests (stdlib unittest)
├── requirements.txt
├── Dockerfile
├── docker-compose.yml
├── .env.example
└── README.md
```

## Configuration

Copy `.env.example` to `.env` and fill in the values:

```
TELEGRAM_BOT_TOKEN=123456:ABC...
TELEGRAM_ADMIN_ID=123456789
POLLING_INTERVAL_MINUTES=15
DAILY_DIGEST_TIME=08:00
TIMEZONE=Asia/Jakarta
SUMMARY_MAX_CHARS=220
SEND_EMPTY_DIGEST=false
FIRST_RUN_MAX_ITEMS=10
DATABASE_PATH=data/rss_bot.db
```

| Variable | Description |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | Bot token from @BotFather |
| `TELEGRAM_ADMIN_ID` | Numeric Telegram user id allowed to issue commands and receive digests |
| `POLLING_INTERVAL_MINUTES` | How often feeds are checked for new items (minimum effective 1 minute) |
| `DAILY_DIGEST_TIME` | Local time the digest is sent, 24-hour `HH:MM` |
| `TIMEZONE` | IANA timezone used to interpret `DAILY_DIGEST_TIME` |
| `SUMMARY_MAX_CHARS` | Maximum summary characters per entry (default 220) |
| `SEND_EMPTY_DIGEST` | `true` sends a "no new items" message on quiet days |
| `FIRST_RUN_MAX_ITEMS` | Items queued on a feed's first poll (default 10, `0` = all) |
| `DATABASE_PATH` | SQLite file path. In Docker this is set to `/app/data/rss_bot.db` |

## Running locally

```
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env  # then edit values
python main.py
```

## Running with Docker

```
cp .env.example .env  # then edit values
docker compose up -d --build
docker compose logs -f
```

The SQLite database is persisted in the `rss-data` named volume mounted at `/app/data`.

To stop:

```
docker compose down
```

## Bot commands

All commands require that you are the configured `TELEGRAM_ADMIN_ID`.

| Command | Description |
| --- | --- |
| `/start` | Welcome message |
| `/help` | List available commands |
| `/add_feed <RSS_URL>` | Validate and add a new feed |
| `/list_feeds` | Show all monitored feeds with their ids |
| `/remove_feed <FEED_ID>` | Remove a feed by id |
| `/digest_now` | Send the pending digest immediately |
| `/status` | Pending item count, last digest date and next digest time |

When you add a feed, the bot fetches and parses it before saving so invalid URLs are rejected immediately.

## How it works

On startup the bot launches three concurrent tasks:

1. The Telegram application polls for incoming commands.
2. The RSS monitor checks every active feed at `POLLING_INTERVAL_MINUTES` and stores new articles in the `articles` table with `notified = 0`.
3. The digest scheduler waits for `DAILY_DIGEST_TIME` in `TIMEZONE`, then sends one message per feed with that feed's pending articles and marks them notified.

Delivery details:

- Each entry is rendered as `N. title (link)`, the publication date, and a summary cut to `SUMMARY_MAX_CHARS` at a word boundary.
- Link previews are disabled, so Telegram does not attach the article page (or its long description) under every message.
- Digests longer than Telegram's message limit are split into `(cont. i/n)` pages.
- Articles are only marked notified after a successful send; a failed send leaves them queued for the next digest.
- The last digest date is stored in the `meta` table. If the bot was down at the scheduled time, it sends the missed digest as soon as it starts.
- On a feed's first poll, only the newest `FIRST_RUN_MAX_ITEMS` entries are queued; the rest of the backlog is recorded as already seen.

## Database schema

`feeds`

| Column | Type |
| --- | --- |
| id | INTEGER PK AUTOINCREMENT |
| url | TEXT UNIQUE NOT NULL |
| title | TEXT |
| added_at | TIMESTAMP DEFAULT CURRENT_TIMESTAMP |
| active | BOOLEAN DEFAULT 1 |

`articles`

| Column | Type |
| --- | --- |
| id | INTEGER PK AUTOINCREMENT |
| feed_id | INTEGER FK feeds(id) ON DELETE CASCADE |
| article_id | TEXT |
| title | TEXT |
| link | TEXT |
| summary | TEXT |
| published | TEXT |
| notified | INTEGER DEFAULT 0 |
| notified_at | TIMESTAMP |
| processed_at | TIMESTAMP DEFAULT CURRENT_TIMESTAMP |
| | UNIQUE (feed_id, article_id) |

`meta`

| Column | Type |
| --- | --- |
| key | TEXT PK |
| value | TEXT |

Databases created by the first release are migrated in place on startup: the new article columns are added and existing rows are marked as notified, because they were already delivered as individual messages.

## Tests

```
python -m unittest discover -s tests -t .
```

## Troubleshooting

- "You are not authorized to use this bot." — your Telegram user id does not match `TELEGRAM_ADMIN_ID`.
- No digest arriving — run `/status`: it shows the pending count and the next scheduled time. Check that `TIMEZONE` matches your wall clock; the container uses UTC internally, so a wrong timezone shifts the digest by hours.
- Digest arrived empty or with old items — `FIRST_RUN_MAX_ITEMS` and the migration note above explain the first run.
- "Could not parse that URL as an RSS feed" — the URL did not return a valid RSS or Atom document. Verify it in a browser.
