# Moodle Notifications & Temporary Channels Discord Bot

A **Discord bot** built with `discord.py` that automates Moodle assignment deadline reminders and provides on-demand temporary text and voice workspaces. It periodically fetches Moodle `.ics` calendar feeds, sends deadline alerts, displays a live countdown to the next deadline in its Rich Status, and automatically cleans up inactive temporary channels.

## Key Features

* **Moodle `.ics` Calendar Monitoring:**
  * Supports multiple Moodle calendar feeds per Discord server (for individual courses or a full schedule).
  * Sends color-coded embed reminders at customizable intervals before each deadline (default: `7, 3, 1` days).
  * Automatically masks sensitive `authtoken` query parameters when listing feeds.
* **Live Countdown Rich Status:**
  * Updates the bot's custom status in the member list every minute with the remaining time until the nearest upcoming assignment (e.g., `⏰ po 2 d. 4 val. • 1 kontrolinis darbas`).
* **Temporary Text & Voice Channels (`/prideti` & `/pratesti`):**
  * Creates a paired text and voice channel inside a configured server category.
  * Provides course name **autocomplete** populated directly from your Moodle `.ics` feeds.
  * Supports custom inactivity timeouts up to **14 days** (`30m`, `2h`, `3d`, `14d`, or minutes `1`–`20160`) both at creation and via `/pratesti`.
  * **Dual-Activity Inactivity Tracking:** Channels are deleted only after the timeout expires with **no human participants** in the voice channel **and** **no new messages** in the text channel. Includes an instant **"Uždaryti kanalus dabar"** (*Close channels now*) button.
* **Role-Based Configuration (`/config`):**
  * Administrators can assign a specific Discord role allowed to manage `/config` settings.

---

## Slash Commands

### Moodle Feed Management (`/moodle`)

| Command | Parameters | Description |
| :--- | :--- | :--- |
| `/moodle prideti` | `kanalas`, `dienos` *(default: `7, 3, 1`)* | Opens a modal to register a new Moodle `.ics` export URL and optional feed name. |
| `/moodle sarasas` | — | Lists all configured Moodle feeds, target channels, reminder intervals, and IDs. |
| `/moodle istrinti` | `id` | Deletes a Moodle feed and its cached events by ID. |
| `/moodle artimiausi` | `dienos` *(default: `14`)* | Displays all upcoming deadlines within the specified number of days. |

### Temporary Channels

| Command | Parameters | Description |
| :--- | :--- | :--- |
| `/prideti` | `pavadinimas`, `laikas` *(optional)* | Creates a temporary text and voice channel pair. `laikas` accepts `30m`, `2h`, `3d`, `14d`, or minutes (`1`–`20160`). |
| `/pratesti` | `laikas`, `kanalas` *(optional)* | Updates a temporary channel's inactivity timeout (up to `14d`) and resets its inactivity timer. |

### Server Configuration (`/config`)

> Restricted to users with **Manage Server** / **Administrator** permissions or the configured management role.

| Command | Parameters | Description |
| :--- | :--- | :--- |
| `/config kategorija` | `kategorija` *(optional)* | Sets the category where new temporary channels are placed. |
| `/config laikas` | `minutes` (`1`–`20160`) | Sets the default server-wide inactivity timeout in minutes (up to 14 days). |
| `/config role` | `role` *(optional)* | Grants `/config` access to a specific role (administrators only). |
| `/config perziura` | — | Shows current server settings and the number of active temporary workspaces. |

---

## Discord Developer Portal Setup

1. Create an application in the [Discord Developer Portal](https://discord.com/developers/applications) and copy your bot token (`DISCORD_TOKEN`) from the **Bot** tab.
2. **Privileged Gateway Intents:** No privileged intents (*Message Content*, *Server Members*, or *Presence*) are needed—the bot operates using standard `Intents.default()`.
3. **OAuth2 → URL Generator:** Select `bot` and `applications.commands`, then enable the following permissions:
   * `View Channels`
   * `Send Messages`
   * `Embed Links`
   * `Manage Channels` *(required to create and delete temporary channels)*

---

## Configuration (Environment Variables)

| Variable | Required | Default | Description |
| :--- | :---: | :--- | :--- |
| `DISCORD_TOKEN` | Yes | — | Discord bot authentication token. |
| `DB_PATH` | No | `/app/data/moodle_bot.db` | Path to the SQLite database file. |
| `CHECK_INTERVAL_MINUTES` | No | `30` | How often (in minutes) Moodle `.ics` feeds are polled. |
| `TZ` | No | `Europe/Vilnius` | Timezone used for parsing and displaying event deadlines. |

---

## Installation & Deployment

### Option 1: Docker Compose (Recommended)

1. Ensure your project directory contains `bot.py`, `requirements.txt`, `Dockerfile`, and `docker-compose.yml`:

```yaml
services:
  moodle-bot:
    build: .
    container_name: moodle-discord-bot
    restart: unless-stopped
    environment:
      DISCORD_TOKEN: "your_discord_bot_token"
      DB_PATH: "/app/data/moodle_bot.db"
      CHECK_INTERVAL_MINUTES: "30"
      TZ: "Europe/Vilnius"
    volumes:
      - ./data:/app/data
```

2. Build and start the container:

```bash
docker compose up -d --build
```

*(Compatible with **Portainer** Git stacks using **Pull and redeploy**.)*

### Option 2: Running Locally (Python 3.11+)

1. Clone the repository and install dependencies:

```bash
git clone https://github.com/<username>/<repository>.git
cd <repository>
python -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate
pip install discord.py aiohttp aiosqlite icalendar python-dotenv
```

2. Create a `.env` file in the root directory:

```env
DISCORD_TOKEN=your_discord_bot_token
DB_PATH=./data/moodle_bot.db
CHECK_INTERVAL_MINUTES=30
TZ=Europe/Vilnius
```

3. Start the bot:

```bash
python bot.py
```

---

## Architecture & Persistence

* **SQLite Storage (`aiosqlite`):** Feeds, sent notification records, cached upcoming events, guild configurations, and active temporary channel pairs are stored locally in SQLite. Database schema migrations run automatically on startup.
* **Restart Safety:** Upon restarting, the bot reconciles all tracked temporary voice channels with currently connected members so active channels are never deleted prematurely.
