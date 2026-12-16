# Mobile Legends Instagram Hangout Bot

A Python bot for a selected Instagram squad group. It uses `aiograpi` for
Instagram, LiteLLM for an OpenAI-compatible chat
endpoint, and an editable personality in `prompts/ml_personality.txt`. The AI
replies in English to English messages and uses Bangla/Banglish when addressed
in Bangla. Instagram, database, and control API operations use asynchronous I/O;
the synchronous `yt-dlp` downloader runs in a worker thread.
Casual replies omit web-search tools; search is enabled for explicit searches,
current information, and recognizable hero-fact questions.

Instagram access uses an unofficial client and may expire or trigger account
verification. The bot saves and reuses its session, listens for realtime inbox
events without polling, and stops if Instagram requires human verification or
the realtime connection is lost.
Use it only in conversations whose participants know it is a bot.

## Setup (Windows)

Use Python 3.11 or newer:

```powershell
python -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt
```

YouTube clips with separate video and audio streams require FFmpeg to merge.
Install FFmpeg and Deno and add them to `PATH` when running on Windows. For
Deno, run `winget install DenoLand.Deno`; the Docker image includes both. The
yt-dlp Python dependency includes its YouTube challenge scripts.

Create or edit `.env` and configure:

| Variable | Required | Purpose |
| --- | --- | --- |
| `INSTAGRAM_SESSIONID` | Yes, first login | Session cookie for the bot's Instagram account. Treat it like a password. |
| `OPENAI_API_BASE` | Yes | OpenAI-compatible API base URL. |
| `OPENAI_API_KEY` | Yes | API key for that endpoint. |
| `OPENAI_MODEL` | Yes | Model name accepted by the endpoint. |
| `KLIPY_API_KEY` | For GIFs/automatic memes | KLIPY API key. |
| `YOUTUBE_COOKIE_FILE` | Optional | Path to a private yt-dlp Netscape-format cookie file. |

To let yt-dlp make authenticated YouTube requests, export cookies for an account
you control in Netscape format, save `cookies.txt` (or `youtube_cookies.txt`) in
the project root, and set `YOUTUBE_COOKIE_FILE=cookies.txt` (or the matching
filename) in `.env`. Treat this file like a password: these filenames are
excluded from Git and Docker build context; do not share or commit it. Cookies
are copied to a temporary writable file when used (yt-dlp updates its cookie
file on exit), and the original stays unchanged. Cookies can expire, and YouTube
may still reject requests from the server.

After adding the bot's Instagram account to a group, the first startup
selects the previously saved primary group if it is still visible; otherwise
it uses the first visible group. Scheduled posts are sent to every group
visible in the inbox at startup; restart it after adding the account to a new
group. Set `INSTAGRAM_DM_USERNAME` to choose the one private conversation to
monitor (defaults to `fabarizz.here_`). Its thread ID is saved locally in
`data/instagram_dm_thread_id.txt`. Other private conversations are ignored.
The bot fetches only the message named by each realtime event and uses only its
quoted reply as conversational context. Inbox polling is disabled; if realtime
connectivity fails, the bot stops instead of silently waiting or polling.

`INSTAGRAM_POLL_SECONDS` defaults to 30 and cannot be less than 15; it controls
the scheduler cadence, not inbox polling.
`MEMBER_REFRESH_SECONDS` defaults to 10,800 (three hours). Automatic posting can
be disabled with `AUTO_POSTS_ENABLED=false`. YouTube clips default to at most
5 minutes, 480p, and 20 MiB; change the limits with
`YOUTUBE_MAX_DURATION_SECONDS` and `YOUTUBE_MAX_FILE_BYTES`. If YouTube requires
sign-in verification for a download, the bot sends the original watch link if
the request still fails; a server IP can still be blocked even with Deno, IPv4,
and account cookies enabled. Use `/gif [mood]`
for short KLIPY animations. Use `/yt [search terms]` to find up to four videos,
then `/yt 1` through `/yt 4` to choose one; direct YouTube links still work.
Group member welcome and farewell announcements are checked on the
member-refresh cycle and include a fixed, non-AI message plus a KLIPY
animation; set `KLIPY_API_KEY` to enable those animations. The first roster
read after startup establishes a baseline without announcing existing members.

## Render hosting

The Render Blueprint in `render.yaml` creates one free Docker Web Service for
the bot, authenticated control API, and dashboard. Supabase Postgres stores
match reports and `/remember` memories. Runtime state and bot-generated chat
context stay in memory; incoming message history is not retained. The selected
group ID and dashboard's scheduled-post mute flag use small local files. The
bot itself will be offline while Render has spun the service down.

Create a Supabase project, then deploy the Blueprint from Render by connecting
this repository. In Supabase, open **Connect** and choose the **Transaction
pooler** PostgreSQL connection string (it starts with `postgresql://`). Add it
in Render as `SUPABASE_DB_URL`; the `https://...supabase.co` project URL is not
a database connection string. Do not paste the connection string into chat or commit it. The bot connects
only when a match or memory command needs storage. `/remember [text]` saves
notes as a JSON list in one `memory_containers` row keyed by the saver’s
Instagram user ID. Recall and `/forget` access only that user’s container;
ordinary replies do not query storage. Existing notes with known owners migrate
into their containers; older ownerless notes are not recalled until re-saved.
Existing local SQLite data is not copied automatically; the new Supabase
database starts empty.

Enter these values in Render for the Blueprint's unsynced variables. Use your
existing `.env` values for Instagram and AI credentials; do not upload or copy
the `.env` file itself.

| Render variable | Purpose |
| --- | --- |
| `INSTAGRAM_SESSIONID` | Instagram session cookie; treat as a password. |
| `OPENAI_API_BASE` | OpenAI-compatible API base URL. |
| `OPENAI_API_KEY` | API key for that endpoint. |
| `OPENAI_MODEL` | Model name accepted by that endpoint. |
| `KLIPY_API_KEY` | Optional; enables GIFs and automatic memes. |
| `CONTROL_ADMIN_USERNAME` | Username for the private dashboard. |
| `CONTROL_ADMIN_PASSWORD` | Unique password, at least 12 characters. |
| `SUPABASE_DB_URL` | Supabase Postgres Transaction Pooler URI; keep it secret. |

After deployment, open the service's `https://…onrender.com` URL and sign in.
On the first start, the bot automatically chooses the first visible group and
logs the available group IDs. It handles replies in every visible group, while
scheduled posts are sent to all visible groups. The primary group controls
automatic-post timing and is reused on later starts while it remains visible.
If it is no longer available, the bot selects the first visible group. The bot
monitors only the DM named by
`INSTAGRAM_DM_USERNAME` (default `fabarizz.here_`) and ignores other private
conversations. Restart after adding the account to a new group so it is
discovered.

The free Render service sleeps after 15 minutes without inbound traffic and
loses its local logs/session file on spin-down. The Instagram session cookie is
provided again from Render's environment on startup; match reports and memories
stay in Supabase, while local files and runtime state may be lost on spin-down
or redeploy.
Instagram may still require manual verification or reject an
unofficial client session. The dashboard uses the same HTTPS origin as the API,
so no tunnel or `CONTROL_PANEL_ORIGIN` setting is needed. Use the authenticated
panel to start/stop/restart the bot, mute scheduled posts, and view logs.
The dashboard remembers its login in this browser for up to 30 days. Use this
only on a trusted device; a Render service restart clears active sessions and
requires signing in again.
Dashboard message sending was removed to eliminate the continuously polled
cross-process database queue.

Run the AI brain in the terminal first:

```powershell
.\venv\Scripts\python.exe -m bot.mobile_hangout.ai_brain
```

Type `/quit` to exit. Then start the Instagram bot:

```powershell
.\venv\Scripts\python.exe main.py
```

On first successful startup, the bot saves its session under `data/`, selects a
group if needed, refreshes the member roster, marks recent messages as seen
without replying to old chat, and announces itself in the group. `.env`, the
session, local state files, SQLite data, and logs are ignored by Git. Never share `.env` or
`data/instagram_session.json`.

## Behavior

- Replies to slash commands, mentions, and replies to its own messages in the
  groups visible in the inbox at startup. Fixed and automatic scheduled posts
  are sent to all those groups; the primary group controls automatic-post
  timing. It ignores replies to other members unless the bot is mentioned;
  when mentioned in a reply, only the quoted message is added as AI context.
  It also handles commands/direct messages in the selected private conversation
  (`INSTAGRAM_DM_USERNAME`).
- `/unsend` is restricted to `@fabarizz.here_`; reply to a message with the
  command to unsend it. Instagram may reject messages the account cannot unsend.
- Keeps games, stories, roster, and preferences in memory; they reset when the
  bot process restarts. AI replies use only the message being replied to as
  context. Message text is never persisted.
- Tic-tac-toe and Hero Hangman are code-driven, with one active game per
  conversation and a five-minute inactivity timeout. Hangman winners earn
  persistent points shown by `/stats`.
- Persists match reports, Hangman points, and `/remember` memories in the
  configured database. The bot does not query it during inbox or scheduler
  polling.
- AI requests wait for the configured endpoint (no local timeout). API failures
  and withheld reasoning are logged; no canned reply is sent.
- Scheduled messages run from 06:00 until 01:00 Dhaka time. The scheduler posts
  every 30 minutes; after two ignored posts, it waits three hours
  between posts until a member replies. Automatic posts target only the selected
  squad group and use AI-generated greetings or topics; member tags can still
  include a KLIPY meme. The dashboard can mute them without affecting replies.
  Their last-run state resets on restart.
- Separate hardcoded check-ins post at 06:00 (morning), 10:00 (check-in),
  13:00 (lunch), 16:00 (walk/football), 18:00 (study), 21:00 (dinner),
  22:00 (ranked), and 01:00 (goodnight), Asia/Dhaka. Each slot randomly picks
  from ten messages and posts at most once per local day, retrying up to five
  minutes after the scheduled time if delayed. They follow the same
  automatic-posts setting as the 30-minute AI schedule.
- The AI brain is used for addressed conversational replies, `/story`,
  `/roast me`, and scheduled posts. Slash commands with fixed outcomes use
  hardcoded responses instead.
- For explicit search requests, current facts, or Mobile Legends hero details
  missing from local data, the AI can use FreeLLMAPI's `POST /v1/search`
  endpoint with the configured `OPENAI_API_BASE` and `OPENAI_API_KEY`. Search
  engines must be enabled in FreeLLMAPI; search results are treated as
  untrusted and source links are included when useful.
- Refreshes member IDs and usernames at startup and every few hours. Scheduled
  tags rotate through the stored roster. Instagram's `aiograpi` text-send
  method does not expose a structured mention field, so `@username` is sent as
  text and notification behavior is not guaranteed.
- `heroes.json` includes the 133-hero roster, roles, lanes, specialties,
  ratings, and skill names from the community-maintained
  [MLBBDex API](https://mlbbdex.com/api/v1/heroes) (CC-BY-SA attribution per
  the API response; roster checked 2026-12-15). It is a static snapshot and
  should be refreshed as patches change. Full skill descriptions are not
  bundled; the AI searches, preferring official Mobile Legends sources, when
  asked for missing skill details.
- KLIPY GIFs are sent as animated MP4 attachments, not pasted URLs, and tracked
  so the same GIF is not reused within seven days. `/yt` downloads only eligible
  short clips within the size limit; otherwise it shares the YouTube link.
  `/yt` acknowledges immediately and processes downloads in a background queue
  without blocking chat handling.

## Commands

`/help` is generated from the same command registry used to dispatch commands.
Unknown commands return a short `/help` hint.

### ✨ Start

| Command | Example |
| --- | --- |
| `/help` | `/help` |

### ⚔️ Squad

| Command | Example |
| --- | --- |
| `/squad [HH:MM]` | `/squad 21:00` |
| `/join [role]` | `/join jungle` |

### 📊 Match

| Command | Example |
| --- | --- |
| `/win [mvp]` | `/win @rafi` |
| `/lose` | `/lose` |
| `/stats` | `/stats` |

### 🎲 Fun

| Command | Example |
| --- | --- |
| `/hero` | `/hero` |
| `/guess` | `/guess` |
| `/tot` | `/tot` |
| `/story [start\|continue]` | `/story continue` |
| `/roast on\|off\|me` | `/roast on` |

### 🎮 Games

| Command | Example |
| --- | --- |
| `/ttt [@name]` | `/ttt @rafi` |
| `/accept` | `/accept` |
| `/move 1-9` | `/move 5` |
| `/hangman` | `/hangman` |
| `/g <letter\|name>` | `/g a` |
| `/quit` | `/quit` |
| `/guess` | Legacy alias for `/hangman` |

### 🧠 Inside jokes

| Command | Example |
| --- | --- |
| `/remember [text]` | `/remember lord at 2%` |
| `/forget [text]` | `/forget lord at 2%` |

### 🎬 Media

| Command | Example |
| --- | --- |
| `/gif [mood]` | `/gif clutch win` |
| `/yt [link]` | `/yt (yt vid link)` |

## Docker

The Docker image uses Python 3.12 and the pinned dependency constraints. The
bot reuses its saved primary group when visible, otherwise selecting the first
visible group:

```powershell
docker compose up --build bot
```

The selection is saved in `data/`. Subsequent starts can run detached:

```powershell
docker compose up -d
docker compose logs -f bot
docker compose down
```

Create and configure `.env` before starting the container. Group data and session
settings persist under `data/`; logs are mounted under `logs/`.

## Test checklist

1. Run the terminal AI check and ask a question; verify it uses the configured
   endpoint and Banglish personality.
2. Start the bot and confirm the group announcements. Send `/help` and
   an unknown command in the primary group.
3. Send a DM to the bot and a message in another visible group; confirm it
   handles both.
4. In a group, test a mention and a reply to the bot; send an
   ordinary message without either and confirm it is ignored.
5. Try `/squad 21:00`, `/join roam`, `/win`, `/lose`, and `/stats`.
6. Try `/hero`, `/ttt`, `/ttt @name` and `/accept`, then `/hangman` with
   `/g a` and `/g [hero name]`; check that `/stats` shows Hangman points.
7. Try `/story`, `/roast on`, `/roast me`, `/roast off`, `/remember`, and
   `/forget`.
8. With `KLIPY_API_KEY` configured, try `/gif victory` and confirm an animated
   video attachment is sent instead of a URL; check that a repeated GIF is
   avoided for seven days.
9. Try `/yt` with a public clip under 5 minutes and one over 5 minutes; the
   longer clip should produce a link instead of a download.
10. Deploy `web/` to Vercel, start `control_server.py` on the configured PC,
   and verify login, log refresh, mute/unmute, and process controls. The
   dashboard no longer provides manual message sending.

Run unit tests with:

```powershell
.\venv\Scripts\python.exe -m unittest discover -s tests -v
```
