# RSS Feed Monitor Telegram Bot

A Python bot that polls RSS feeds and forwards new articles to a Telegram chat. Feeds are managed dynamically through bot commands and stored in SQLite.

## Features

- Poll multiple RSS feeds on a configurable interval
- Telegram notifications for each new article (title, link, publication date)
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
├── main.py             # Entry point, runs bot + RSS poller
├── database.py         # SQLite schema and CRUD
├── rss_monitor.py      # Feed polling loop
├── telegram_bot.py     # Command handlers and message formatting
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
DATABASE_PATH=data/rss_bot.db
```

| Variable | Description |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | Bot token from @BotFather |
| `TELEGRAM_ADMIN_ID` | Numeric Telegram user id allowed to issue commands and receive notifications |
| `POLLING_INTERVAL_MINUTES` | How often to poll all feeds (minimum effective 1 minute) |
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

When you add a feed, the bot fetches and parses it before saving so invalid URLs are rejected immediately.

## How polling works

On startup the bot launches two concurrent tasks:

1. The Telegram application polls for incoming commands.
2. The RSS monitor iterates every active feed at `POLLING_INTERVAL_MINUTES`, sending one Telegram message per new article and then recording it in the `articles` table.

Articles are identified by their feed-provided `id`/`guid`, falling back to the `link`. An article is only marked processed after a successful Telegram send, so transient delivery failures do not silently drop notifications.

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
| processed_at | TIMESTAMP DEFAULT CURRENT_TIMESTAMP |
| | UNIQUE (feed_id, article_id) |

## Troubleshooting

- "You are not authorized to use this bot." — your Telegram user id does not match `TELEGRAM_ADMIN_ID`.
- No notifications arriving — confirm the feed appears in `/list_feeds`, then check container logs for parse errors.
- "Could not parse that URL as an RSS feed" — the URL did not return a valid RSS or Atom document. Verify it in a browser.
