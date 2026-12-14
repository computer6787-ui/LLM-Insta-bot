# Mobile Legends Instagram Hangout Bot

A Python bot for a selected Instagram squad group and the account's visible
inbox. It uses `instagrapi` for Instagram, LiteLLM for an OpenAI-compatible chat
endpoint, and an editable personality in `prompts/ml_personality.txt`. The AI
replies in English to English messages and uses Bangla/Banglish when addressed
in Bangla.

Instagram access uses an unofficial client and may expire or trigger account
verification. The bot saves and reuses its session, checks the inbox every
7–10 seconds between polls, and stops if Instagram reports a login challenge
or restriction.
Use it only in conversations whose participants know it is a bot.

## Setup (Windows)

Use Python 3.10 or newer:

```powershell
python -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt
```

YouTube clips with separate video and audio streams require FFmpeg to merge.
Install FFmpeg and add it to `PATH` when running on Windows; the Docker image
already includes it.

Create or edit `.env` and configure:

| Variable | Required | Purpose |
| --- | --- | --- |
| `INSTAGRAM_SESSIONID` | Yes, first login | Session cookie for the bot's Instagram account. Treat it like a password. |
| `OPENAI_API_BASE` | Yes | OpenAI-compatible API base URL. |
| `OPENAI_API_KEY` | Yes | API key for that endpoint. |
| `OPENAI_MODEL` | Yes | Model name accepted by the endpoint. |
| `KLIPY_API_KEY` | For GIFs/automatic memes | KLIPY API key. |

After adding the bot's Instagram account to a group, the first startup
automatically selects the first visible group for scheduled posts and saves the
selection in its database. Set `INSTAGRAM_GROUP_ID` to select a different group.
The bot also polls up to 100 visible inbox threads: it replies to every new text
DM, while other group chats require a mention, reply to the bot, or slash
command. Each additional thread keeps its own history and command data.

`INSTAGRAM_POLL_SECONDS` defaults to 30 and cannot be less than 15; it controls
the scheduler cadence. Inbox polling uses a random 7–10 second delay while idle.
`MEMBER_REFRESH_SECONDS` defaults to 10,800 (three hours). Automatic posting can
be disabled with `AUTO_POSTS_ENABLED=false`. YouTube clips default to at most
5 minutes, 480p, and 20 MiB; change the limits with
`YOUTUBE_MAX_DURATION_SECONDS` and `YOUTUBE_MAX_FILE_BYTES`.

## Render hosting

The Render Blueprint in `render.yaml` creates one free Docker Web Service for
the bot, authenticated control API, and dashboard. Supabase Postgres stores
bot state, inbox histories, and the control-message queue, so those survive
Render's free-service spin-downs and redeploys. The bot itself will be offline
while Render has spun the service down.

Create a Supabase project, then deploy the Blueprint from Render by connecting
this repository. In Supabase, open **Connect** and choose the **Transaction
pooler** connection string. Add it in Render as `SUPABASE_DB_URL`; do not paste
it into chat or commit it. The app creates its tables and per-inbox schemas on
first start. Existing local SQLite data is not copied automatically; the new
Supabase database starts empty.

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
logs the available group IDs. To target a different group for scheduled posts,
set `INSTAGRAM_GROUP_ID` to the actual ID (not the list position) in Render and
redeploy. An invalid configured ID falls back to the first visible group.
Replies in other visible groups still require a mention, reply, or command.

The free Render service sleeps after 15 minutes without inbound traffic and
loses its local logs/session file on spin-down. The Instagram session cookie is
provided again from Render's environment on startup; persistent bot data stays
in Supabase. Instagram may still require manual verification or reject an
unofficial client session. The dashboard uses the same HTTPS origin as the API,
so no tunnel or `CONTROL_PANEL_ORIGIN` setting is needed. Use the authenticated
panel to start/stop/restart the bot, mute/unmute scheduled posts, view logs, and
queue a message. `/mute` and `/unmute` are not chat commands.

Run the AI brain in the terminal first:

```powershell
.\venv\Scripts\python.exe -m bot.mobile_hangout.ai_brain
```

Type `/quit` to exit. Then start the Instagram bot:

```powershell
.\venv\Scripts\python.exe main.py
```

On first successful startup, the bot saves its session under `data/`, asks you
to choose a group if needed, refreshes the member roster, reads recent messages
without replying to old chat, and announces itself in the group. `.env`, the
session, SQLite data, and logs are ignored by Git. Never share `.env` or
`data/instagram_session.json`.

## Behavior

- Replies to every new text DM, slash commands, messages that mention its
  username, and replies to its messages. It ignores other group chat.
- Keeps chat history, games, stats, stories, and inside jokes separate for each
  inbox thread. The selected squad group's member roster and scheduled posts
  remain tied to that group.
- Scheduled messages run from 06:00 until 01:00 Dhaka time. The scheduler picks
  a random minute each hour; after two ignored posts, it waits three hours
  between posts until a member replies. Automatic posts target only the selected
  squad group and use AI-generated greetings or topics; member tags can still
  include a KLIPY meme. The authenticated web control panel mutes them globally
  and does not stop DM replies.
- Separate hardcoded check-ins post at 06:00 (morning), 10:00 (check-in),
  13:00 (lunch), 16:00 (walk/football), 18:00 (study), 21:00 (dinner),
  22:00 (ranked), and 01:00 (goodnight), Asia/Dhaka. Each slot randomly picks
  from ten messages and posts at most once per local day, retrying up to five
  minutes after the scheduled time if delayed. They follow the same
  automatic-posts setting and panel mute control as the hourly AI schedule.
- The AI brain is used for addressed conversational replies, `/story`,
  `/roast me`, and scheduled posts. Slash commands with fixed outcomes use
  hardcoded responses instead.
- For explicit search requests and factual questions it is unsure about, the AI
  can use FreeLLMAPI's `POST /v1/search` endpoint with the configured
  `OPENAI_API_BASE` and `OPENAI_API_KEY`. Search engines must be enabled in
  FreeLLMAPI; search results are treated as untrusted and source links are
  included when useful.
- Refreshes member IDs and usernames at startup and every few hours. Scheduled
  tags rotate through the stored roster. Instagram's `instagrapi` text-send
  method does not expose a structured mention field, so `@username` is sent as
  text and notification behavior is not guaranteed.
- Hero names, roles, and lanes come only from `heroes.json`. Add or correct data
  there rather than relying on the model to invent game facts.
- KLIPY GIFs are sent as animated MP4 attachments, not pasted URLs, and tracked
  so the same GIF is not reused within seven days. `/yt` downloads only eligible
  short clips within the size limit; otherwise it shares the YouTube link.
  `/yt` acknowledges immediately and processes downloads in a background queue
  so inbox polling can continue.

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

### 🧠 Inside jokes

| Command | Example |
| --- | --- |
| `/remember [text]` | `/remember lord at 2%` |
| `/forget [text]` | `/forget lord at 2%` |

### 🎬 Media

| Command | Example |
| --- | --- |
| `/gif [mood]` | `/gif clutch win` |
| `/yt [link]` | `/yt https://youtu.be/...` |

## Docker

The Docker image uses Python 3.12 and the pinned dependency constraints. The
bot automatically selects the first visible group unless `INSTAGRAM_GROUP_ID`
is configured:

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
2. Start the bot and confirm the selected-group announcement. Send `/help` and
   an unknown command in the selected group.
3. Send a text DM and verify the bot discloses itself and replies. Try `/stats`
   there, then in another thread to confirm per-thread data stays separate.
4. In a different group thread, test a mention and a reply to the bot; send an
   ordinary message without either and confirm it is ignored.
5. Try `/squad 21:00`, `/join roam`, `/win`, `/lose`, and `/stats`.
6. Try `/hero`, `/guess` followed by a hero from `heroes.json`, and `/tot`.
7. Try `/story`, `/roast on`, `/roast me`, `/roast off`, `/remember`, and
   `/forget`.
8. With `KLIPY_API_KEY` configured, try `/gif victory` and confirm an animated
   video attachment is sent instead of a URL; check that a repeated GIF is
   avoided for seven days.
9. Try `/yt` with a public clip under 5 minutes and one over 5 minutes; the
   longer clip should produce a link instead of a download.
10. Deploy `web/` to Vercel, start `control_server.py` on the configured PC,
   and verify login, log refresh, mute/unmute, process controls, and a queued
   manual message. Automatic timing and ignored-post backoff can take several
   hours to verify naturally.

Run unit tests with:

```powershell
.\venv\Scripts\python.exe -m unittest discover -s tests -v
```
