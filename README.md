# RSS Feed Monitor Telegram Bot

A Python bot that fetches your RSS feeds once a day at a fixed local time, has an LLM pick what is worth reading, and sends one compact digest per feed to a Telegram chat.

## Features

- One fetch per day for RSS: at `DAILY_DIGEST_TIME` the bot pulls every feed, then sends the digest
- Telegram channel sources: public channels are fetched quietly every `TELEGRAM_FETCH_INTERVAL_MINUTES` because their preview only keeps ~20 posts; delivery is still the daily digest
- AI curation per source: keeps actionable items (CVEs, breaches, exploited flaws, tooling), drops opinion, sponsored and personal-blog posts, and writes a short factual summary plus a "what matters today" line
- Per-source `category` and free-text `prompt` to steer the model
- Deterministic fallback: if the model is unreachable, the digest still goes out with plain previews
- Short summaries and link previews disabled
- Automatic catch-up: a digest missed during downtime is fetched and sent on restart
- Failed sends keep their items queued for the next run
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
├── rss_monitor.py      # Source fetching and article collection
├── telegram_source.py  # Public Telegram channel preview parser
├── digest.py           # Digest rendering and daily scheduler
├── curator.py          # AI selection and summarization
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
DAILY_DIGEST_TIME=07:00
TIMEZONE=Asia/Jakarta
SUMMARY_MAX_CHARS=320
AI_ENABLED=true
AI_BASE_URL=http://10.7.0.1:20128/v1
AI_API_KEY=your_router_key
AI_MODEL=ocg/deepseek-v4.1-flash
AI_LANGUAGE=English
AI_TIMEOUT_SECONDS=60
SEND_EMPTY_DIGEST=false
FIRST_RUN_MAX_ITEMS=10
TELEGRAM_FETCH_INTERVAL_MINUTES=120
TELEGRAM_CHECK_MINUTES=15
DATABASE_PATH=data/rss_bot.db
```

| Variable | Description |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | Bot token from @BotFather |
| `TELEGRAM_ADMIN_ID` | Numeric Telegram user id allowed to issue commands and receive digests |
| `DAILY_DIGEST_TIME` | Local time the bot fetches sources and sends the digest, 24-hour `HH:MM` |
| `TIMEZONE` | IANA timezone used to interpret `DAILY_DIGEST_TIME` |
| `SUMMARY_MAX_CHARS` | Maximum characters of summary per entry (default 320) |
| `AI_ENABLED` | `false` turns curation off and sends plain previews |
| `AI_BASE_URL` | OpenAI-compatible base URL, e.g. `http://host:20128/v1` |
| `AI_API_KEY` | Bearer token for that endpoint; empty disables curation |
| `AI_MODEL` | Model id understood by the endpoint |
| `AI_LANGUAGE` | Language for the generated summaries |
| `AI_TIMEOUT_SECONDS` | Per-request timeout for the model call |
| `SEND_EMPTY_DIGEST` | `true` sends a "no new items" message on quiet days |
| `FIRST_RUN_MAX_ITEMS` | Items queued on a source's first fetch (default 10, `0` = all) |
| `TELEGRAM_FETCH_INTERVAL_MINUTES` | How often Telegram channels are fetched in the background (default 120) |
| `TELEGRAM_CHECK_MINUTES` | How often the poller wakes up to look for due channels (default 15) |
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
| `/add_feed <RSS_URL> [category]` | Validate and add a new feed |
| `/add_channel <@name\|t.me/name> [category]` | Add a public Telegram channel |
| `/list_feeds` | Show all monitored feeds with their ids |
| `/remove_feed <FEED_ID>` | Remove a feed by id |
| `/set_category <FEED_ID> <name>` | Set the category label for a feed |
| `/set_prompt <FEED_ID> <text>` | Per-source instruction for the AI curator |
| `/digest_now` | Fetch sources and send the digest immediately |
| `/status` | Pending item count, last digest date and next digest time |

When you add a feed, the bot fetches and parses it before saving so invalid URLs are rejected immediately.

## How it works

The bot runs three concurrent tasks: the Telegram application (commands), the digest scheduler, and a quiet channel poller.

RSS feeds are fetched only by a digest run. Telegram channels are fetched every `TELEGRAM_FETCH_INTERVAL_MINUTES`, because a channel's web preview keeps only its last ~20 posts; the poller only queues posts and never sends messages.

At `DAILY_DIGEST_TIME` in `TIMEZONE` the scheduler:

1. Fetches every active feed once and stores the entries it has not seen before in the `articles` table with `notified = 0`.
2. For each feed, sends the new entries to the model with the source's `category` and `prompt`, and gets back the ids worth keeping, a 1-2 sentence summary for each, and a short intro line.
3. Renders one message per feed and sends it.
4. Marks every entry notified after a successful send, including the ones the model dropped, so they do not resurface.

Curation details:

- The default policy is strict: keep vulnerabilities with severity, actively exploited flaws, breaches, malware campaigns and notable tool/defense releases; drop opinion, listicles, sponsored and personal-blog posts.
- A feed's `prompt` is appended to that policy, so `/set_prompt 2 skip anything about crypto` narrows one source without touching the others.
- If the model errors, returns invalid JSON twice, or is unreachable, that feed falls back to the plain preview digest. The 07:00 message is never lost because of the model.
- Items dropped by the model are still marked seen, so tomorrow's digest does not re-litigate them.
- Cost per feed per day is roughly 2k input and 600 output tokens.

Delivery details:

- Each entry is rendered as `N. title (link)`, the publication date, and the AI summary cut to `SUMMARY_MAX_CHARS` at a word boundary.
- Link previews are disabled, so Telegram does not attach the article page (or its long description) under every message.
- Digests longer than Telegram's message limit are split into `(cont. i/n)` pages.
- If a send fails, the entries stay queued and go out with the next digest.
- The last digest date is stored in the `meta` table. If the bot was down at the scheduled time, it fetches and sends the missed digest as soon as it starts.
- On a feed's first fetch, only the newest `FIRST_RUN_MAX_ITEMS` entries are queued; the rest of the backlog is recorded as already seen.
- Because the fetch happens once a day, entries that disappear from a feed's window before the next run cannot be seen. Feeds that keep only a handful of entries and publish dozens per day will lose the tail; everything still in the feed is picked up.

Telegram channel limits:

- Only public channels with an open web preview (`t.me/s/<name>`) can be read. Private channels and channels that disable preview expose no posts at all; `/add_channel` rejects them with that message.
- The preview holds ~20 posts. A channel posting more than 20 items per `TELEGRAM_FETCH_INTERVAL_MINUTES` will lose the overflow — measured: CyberMonitum posts ~145/day, so a 120-minute cadence is already close to the limit of a 20-post window.
- Posts have no title, so the first line becomes the headline and the whole post is passed to the model as the summary.

## Database schema

`feeds`

| Column | Type |
| --- | --- |
| id | INTEGER PK AUTOINCREMENT |
| url | TEXT UNIQUE NOT NULL |
| title | TEXT |
| category | TEXT |
| prompt | TEXT |
| kind | TEXT DEFAULT 'rss' |
| interval_minutes | INTEGER |
| last_fetch_at | TIMESTAMP |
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
- Digest looks like plain previews instead of AI summaries — check the logs for "Curation unavailable"; the model endpoint was unreachable or returned junk. Verify `AI_BASE_URL` is reachable from the VPS and that `AI_API_KEY` is set.
- Digest arrived empty or with old items — `FIRST_RUN_MAX_ITEMS` and the migration note above explain the first run.
- "Could not parse that URL as an RSS feed" — the URL did not return a valid RSS or Atom document. Verify it in a browser.
- "/add_channel says the channel exposes no posts" — the channel has no public web preview (private, or preview disabled). Nothing can be done without a user session on that account.
