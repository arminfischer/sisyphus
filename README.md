# Sisyphus Daily Digest

A small, self-hosted dashboard that checks RSS/Atom feeds once a day, then builds
a concise, personalized reading list. The goal is a useful
5–10-minute daily read, not an endless feed.

## What it does

- Checks enabled sources daily (default: 08:00 UTC); a first run starts on initial
  setup if there is no digest for today.
- Imports RSS/Atom URLs and Feedly subscription links.
- Optionally reads a private Reddit Listing JSON feed configured in `.env`; the
  dashboard has a button to import its posts again on demand.
- Removes repeated links, gives GPT-6 Luna a bounded set of recent candidates,
  and shows why each story was selected or skipped.
- Lets you mark a story **Useful** or **Less like this**, and save a short
  preference note for later digests.
- Keeps source health, digest history, feedback, and token/cost estimates in the
  local SQLite database, and emails each completed digest to `NOTIFY_EMAIL`.

The selection call receives feed titles and short excerpts, not full article
pages. Source text is treated as untrusted data. The dashboard explains the
selection factors but does not expose private chain-of-thought.

## Sources included on first start

The following sources are added on a fresh database, or when only legacy Reddit
sources are present:

- The Conversation UK articles, TLDR Newsletter, Hunter Jerusalem, Inogic,
  Microsoft Dynamics CRM, and Nishant Rana

The Feedly links are converted to their underlying RSS/Atom URLs. Previously
configured Reddit sources are disabled and hidden on startup; their old digest
history remains in the database.

## Configuration

Copy `.env.example` to `.env` and set your OpenRouter key:

```powershell
Copy-Item .env.example .env
```

| Variable | Default | Description |
| --- | --- | --- |
| `LLM_BASE_URL` | `https://openrouter.ai/api/v1` | OpenAI-compatible API endpoint |
| `LLM_MODEL` | `openai/gpt-6-luna` | Digest selection and summarization model |
| `LLM_API_KEY` | — | OpenRouter API key |
| `LLM_DAILY_BUDGET_USD` | `0.02` | Maximum reserved LLM spend per UTC day |
| `LLM_INPUT_USD_PER_MILLION` | `0.10` | Input rate used for budget reservations |
| `LLM_OUTPUT_USD_PER_MILLION` | `0.50` | Output rate used for budget reservations |
| `GMAIL_USER` | — | Gmail sender account |
| `GMAIL_APP_PASSWORD` | — | Gmail App Password |
| `NOTIFY_EMAIL` | — | Digest email recipient(s), comma-separated |
| `REDDIT_PRIVATE_JSON_URL` | — | Optional private Reddit Listing JSON URL; kept out of SQLite/UI |
| `DIGEST_HOUR` | `8` | Daily run hour in UTC |
| `DASHBOARD_PORT` | `7070` | Web dashboard port |
| `WEB_FETCH_ALLOWED_HOSTS` | empty | Optional exact `host:port` exceptions for trusted private feeds |

The default rates match the GPT-6 Luna listing on
[OpenRouter](https://openrouter.ai/openai/gpt-6-luna); update the rate variables if
pricing changes. Each request is capped at 30,000 prompt characters and 2,500
completion tokens. The budget reservation conservatively estimates the request
before sending it, and actual token usage/cost is shown in the digest when
available. With the default rates this leaves room below the two-cent daily cap.

Public feed hosts are fetched with DNS validation and pinned connections.
Private/local destinations are blocked unless their exact `host:port` is listed
in `WEB_FETCH_ALLOWED_HOSTS`.

Email uses Gmail SMTP with TLS. Set `GMAIL_USER`, `GMAIL_APP_PASSWORD`, and
`NOTIFY_EMAIL`; create an App Password in Google Account security settings.
Every completed digest, including manual runs, is emailed. Delivery status and
errors appear on the digest page; failed or unconfigured delivery can be retried
after fixing `.env`.

### Private Reddit JSON feed

Set `REDDIT_PRIVATE_JSON_URL` in your local `.env` to the private URL that returns
the Reddit Listing JSON. The app stores only a private-source marker in SQLite;
it does not display or log the URL. The **Import Reddit posts now** button and
the daily refresh import submissions (`t3`) only, skip comments, and label each
item with its subreddit. Self-text posts use their supplied text; link-only posts
are imported only if the linked page can be read. Reddit URLs entered directly
as sources remain unsupported.

## Run locally

```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m agent.main
```

Open [http://localhost:7070](http://localhost:7070). The dashboard can build a
digest immediately, import or pause sources, edit their names/URLs, review
selection decisions, and save feedback.

To run only the dashboard during development:

```powershell
python -m uvicorn agent.dashboard.app:app --reload --port 7070
```

## Docker deployment

```powershell
docker compose build
docker compose up -d
```

The dashboard is available at `http://nas-ip:7070`. Docker persists SQLite data
under `./data`; the existing database is extended with digest tables and its
older goal/research history is not deleted.

The existing Synology publishing and database-sync scripts remain available:

```powershell
.\publish.ps1
.\fetch-prod-db.ps1
.\push-prod-db.ps1
```

Stop the service before copying SQLite files. `fetch-prod-db.ps1` and
`push-prod-db.ps1` retain their existing backup and confirmation behavior.

## Dashboard workflow

1. Paste one or more RSS/Atom URLs or Feedly links into **Quick import** (one per
   line). RSS/Atom sources use their feed title as the display name when available.
2. Use **Build digest now** or let the daily schedule run.
3. Read the short selection reason on each story. Expand **How selection worked**
   to see excluded stories, deferred candidates, source errors, and token usage.
4. Pause or delete sources as needed; deleting hides the source and stops future
   checks but keeps previous digest history. Importing its URL again restores it.
5. Mark stories Useful/Less like this or add a preference such as “prioritize
   Munich events; fewer generic headlines.” Future selection calls include this
   feedback.

The selector considers at most 60 candidates per run and selects no more than 10
stories. Additional candidates stay queued for a later digest rather than being
silently discarded. A busy day may therefore take more than one run to work
through; the dashboard shows the deferred count. Items that remain unprocessed
for more than seven days are marked stale and shown among the skipped items.
