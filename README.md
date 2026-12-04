# RSS Feed Monitor Telegram Bot

A Python bot that fetches your RSS feeds once a day at a fixed local time, has an LLM pick what is worth reading, and sends one compact digest per feed to a Telegram chat.

## Features

- One fetch per day for RSS: at `DAILY_DIGEST_TIME` the bot pulls every feed, then sends the digest
- Telegram channel sources: public channels are fetched quietly every `TELEGRAM_FETCH_INTERVAL_MINUTES` because their preview only keeps ~20 posts; delivery is still the daily digest
- AI curation across all sources: one call keeps only two kinds of items — security news and newly published CVEs — ranks them by importance, merges duplicate stories, and drops blogs, opinion, marketing, tool releases, product/API changelogs and platform release notes
- Per-source `category` and free-text `prompt` give the model context about each source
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
├── telegram_user.py    # MTProto user-session channel reader
├── login.py            # One-time interactive Telegram login
├── digest.py           # Digest rendering and daily scheduler
├── curator.py          # AI selection and summarization
├── taxonomy.py         # Source categories (validated, shown in /help)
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
MAX_DIGEST_ITEMS=12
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
| `TELEGRAM_CHAT_ID` | Chat that receives the daily digest (group/topic id). Defaults to the admin's private chat |
| `DAILY_DIGEST_TIME` | Local time the bot fetches sources and sends the digest, 24-hour `HH:MM` |
| `TIMEZONE` | IANA timezone used to interpret `DAILY_DIGEST_TIME` |
| `SUMMARY_MAX_CHARS` | Maximum characters of summary per entry (default 320) |
| `AI_ENABLED` | `false` turns curation off and sends plain previews |
| `AI_BASE_URL` | OpenAI-compatible base URL, e.g. `http://host:20128/v1` |
| `AI_API_KEY` | Bearer token for that endpoint; empty disables curation |
| `AI_MODEL` | Model id understood by the endpoint |
| `AI_LANGUAGE` | Language for the generated summaries |
| `AI_TIMEOUT_SECONDS` | Per-request timeout for the model call |
| `MAX_DIGEST_ITEMS` | Maximum items kept in the daily digest after ranking (default 12) |
| `DIGEST_SPLIT` | `true` sends an overview message plus one message per item; `false` sends one combined digest |
| `MIN_CVE_ITEMS` | Minimum CVEs in the digest; missing ones are promoted from the queue (default 3, `0` disables) |
| `CVE_MIN_SCORE` | CVSS floor for promoted CVEs (default 7.0) |
| `SEND_EMPTY_DIGEST` | `true` sends a "no new items" message on quiet days |
| `FIRST_RUN_MAX_ITEMS` | Items queued on a source's first fetch (default 10, `0` = all) |
| `TELEGRAM_FETCH_INTERVAL_MINUTES` | How often Telegram channels are fetched in the background (default 120) |
| `TELEGRAM_CHECK_MINUTES` | How often the poller wakes up to look for due channels (default 15) |
| `TELEGRAM_API_ID` | API id from my.telegram.org — enables the user-session reader |
| `TELEGRAM_API_HASH` | API hash from my.telegram.org |
| `TELEGRAM_SESSION` | Session string; alternatively use `TELEGRAM_SESSION_FILE` |
| `TELEGRAM_SESSION_FILE` | Path to the session file (default `data/telegram_session.txt`) |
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

## Telegram channels

There are two ways to read a channel:

1. **User session (recommended).** An MTProto session for a real account reads channel history directly, keeping a per-channel message cursor. No 20-post window, and private channels the account belongs to work. Channels are fetched once as part of the digest.
2. **Public preview (no credentials).** Scrapes `t.me/s/<name>`, limited to the last ~20 posts, so it needs its own background cadence. Used automatically when no session is configured.

### Creating the session

1. Get `api_id` and `api_hash` from https://my.telegram.org/apps.
2. Run the login helper; it asks for the phone number, the code Telegram sends, and the 2FA password if set:
   ```
   docker compose run --rm rss-bot python login.py
   ```
   or `python login.py` in a virtualenv.
3. It writes `data/telegram_session.txt` with mode 600. Inside Docker that path is the `rss-data` volume, not a folder in your repo — verify with `docker compose exec rss-bot ls -l /app/data`. Run the login through `docker compose run` so the file lands on that volume; a bare `docker run --rm` throws it away with the container.
4. Set `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` in `.env` and restart.
5. `/add_channel @name` now stores the source as `telegram_user`.

### Security

The session string is the account, not a scoped token: whoever has it can read every chat the account is in and act as that user. Use a separate account that only joins the channels you want, keep `data/telegram_session.txt` out of git (it is ignored), and log out that session from Telegram settings if it ever leaks. The code only calls `get_messages` and never sends anything as you.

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
| `/chatid` | Show this chat's id and where digests are delivered |
| `/set_digest_chat [default]` | Deliver digests to the chat the command was sent in (or reset) |
| `/digest_now` | Fetch sources and send the digest immediately |
| `/status` | Pending item count, last digest date and next digest time |

When you add a feed, the bot fetches and parses it before saving so invalid URLs are rejected immediately.

Command replies are sent to the chat the command came from, but the daily digest goes to one target chat: `TELEGRAM_CHAT_ID`, or the admin's private chat when unset. Add the bot to a group, send `/set_digest_chat` there, and the digest moves to that group from the next run; `/set_digest_chat default` resets it.

### Categories

Categories are optional, but they are validated: `/add_feed` and `/set_category` reject anything not in this list, and `/help` prints the same table.

| Category | Use for |
| --- | --- |
| `news` | general security press: incidents, breaches and attacks in the news |
| `vulnerability` | advisories, CVE feeds and patch notes |
| `breach` | leak-site and ransomware victim trackers |
| `malware` | malware families, campaigns and technical analyses |
| `threat-intel` | vendor threat-intelligence reports and aggregators |
| `vendor` | product bulletins and changelogs; kept only when a CVE or incident is involved |
| `blog` | personal or independent research blogs; kept only when a post reports a concrete incident, exploit or CVE-backed vulnerability |
| `platform` | bug bounty and vendor platform updates: feature, API and policy release notes; kept only when it discloses a security incident or a CVE |

The description is passed to the model with each source, so `vendor` is treated more skeptically than `vulnerability`. Leaving the category out is allowed and simply passes no hint.

`blog` and `platform` sources will usually produce nothing — that is intended, not a bug. The exclusion is content-based and applies even with no category; the label only helps the model judge and stops you wondering why a source is quiet.

## How it works

The bot runs three concurrent tasks: the Telegram application (commands), the digest scheduler, and a quiet channel poller.

RSS feeds are fetched only by a digest run. Telegram channels are fetched every `TELEGRAM_FETCH_INTERVAL_MINUTES`, because a channel's web preview keeps only its last ~20 posts; the poller only queues posts and never sends messages.

At `DAILY_DIGEST_TIME` in `TIMEZONE` the scheduler:

1. Fetches every active feed once and stores the entries it has not seen before in the `articles` table with `notified = 0`.
2. Sends every new item, from every source, to the model in a single call, together with each source's category and prompt.
3. Keeps the ranked result: at most `MAX_DIGEST_ITEMS` items, most important first, each with a short factual summary, plus an intro line. Duplicate stories across sources are merged into the most complete version.
4. Renders one digest and sends it.
5. Marks every entry notified after a successful send, including the ones the model dropped, so they do not resurface.

Curation details:

- The briefing accepts exactly two kinds of items: `news` (breaches, ransomware, data leaks, malware campaigns, active exploitation, attacks, regulatory actions with security impact) and `cve` (a published CVE id with severity and affected software). Everything else is dropped: personal blogs, opinion, tool and product releases, research without a real case, funding, events, platform/API changelogs and low-severity CVEs without exploitation.
- Every kept item is labelled `News` or `CVE` next to its source. A `cve` item is only accepted if the source text actually contains a CVE identifier, so the model cannot invent one.
- The digest always carries at least `MIN_CVE_ITEMS` CVEs with CVSS ≥ `CVE_MIN_SCORE`. If the model ranked fewer, the highest-scoring ones still in the queue are appended with an excerpt of the source text as their summary — the ranking cannot bury a critical CVE.
- Because the call sees every source at once, the same story reported by three sources appears once, taken from the version with the most detail.
- A feed's `prompt` is appended to that policy, so `/set_prompt 2 skip anything about crypto` narrows one source without touching the others.
- `critical` and `high` items get a 🔴/🟠 marker in front of the title; the list is already ordered by importance.
- If the model errors, returns invalid JSON twice, or is unreachable, the digest falls back to plain per-source previews. The 07:00 message is never lost because of the model.
- Items dropped by the model are still marked seen, so tomorrow's digest does not re-litigate them.
- Cost per day is roughly 12k input and 2k output tokens for a handful of sources (under a cent).

Delivery details:

- The digest is sent as an overview message (header, "N selected from M", a 2–4 sentence intro) followed by one message per item, so each story can be read, forwarded or quoted on its own. Set `DIGEST_SPLIT=false` to get a single combined message instead.
- Digests longer than Telegram's message limit are split into `(cont. i/n)` pages.
- If a send fails, the entries stay queued and go out with the next digest.
- The last digest date is stored in the `meta` table. If the bot was down at the scheduled time, it fetches and sends the missed digest as soon as it starts.
- On a feed's first fetch, only the newest `FIRST_RUN_MAX_ITEMS` entries are queued; the rest of the backlog is recorded as already seen.
- Because the fetch happens once a day, entries that disappear from a feed's window before the next run cannot be seen. Feeds that keep only a handful of entries and publish dozens per day will lose the tail; everything still in the feed is picked up.

Telegram channel limits:

- With a user session, none of the preview limits apply: history is read through a cursor, so a channel can post hundreds of items and nothing is lost.
- Without a session, only public channels with an open web preview (`t.me/s/<name>`) can be read, and only their last ~20 posts. A channel posting more than 20 items per `TELEGRAM_FETCH_INTERVAL_MINUTES` loses the overflow (CyberMonitum posts ~145/day, which already strains a 120-minute cadence).
- Posts have no title, so the first line becomes the headline and the whole post is passed to the model as the summary. JSON envelopes are unwrapped first (`Title`, or `Content` when there is no title).
- When there is still no usable title — leak-site posts that are pure JSON, for example — the item is flagged `title_missing` and the model writes a short factual headline for it. The source title is only replaced in that case.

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
| last_message_id | INTEGER DEFAULT 0 |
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
