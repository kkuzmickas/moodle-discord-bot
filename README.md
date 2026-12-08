# Moodle Notifications, Personal KTU Timetable & Temporary Channels Discord Bot

A **Discord bot** built with `discord.py` that automates Moodle assignment deadline boards, delivers encrypted personal KTU AIS timetable and final exam reminders via Direct Messages, and manages on-demand temporary text and voice workspaces with automatic inactivity cleanup.

## Key Features

* **Shared Moodle `.ics` Deadline Board (`/moodle`):**
  * Supports multiple Moodle calendar feeds per Discord server and merges all feeds assigned to the same channel into **1 single pinned board** showing the **3 nearest upcoming deadlines**.
  * Color-codes the board based on configurable urgency thresholds (default: `7, 3, 1` days) and automatically refreshes when a deadline passes.
  * Provides interactive **`Aprašymas`** (*Description*) buttons for tasks that include descriptions, opening the full details privately without cluttering the channel.
  * Automatically cleans up Discord's `"pinned a message"` system notice and masks sensitive `authtoken` query parameters.
* **Personal KTU AIS Timetable & Exam DM Reminders (`/schedule`):**
  * **Encrypted Student Code Storage:** Links via student code (e.g., `F9691`) or full `tv_rprt2.ical1?p=...` URL and encrypts the code at rest using a keyed stream cipher with HMAC-SHA256 authentication.
  * **Daily Lecture Summaries (`/schedule daily`):** Sends today's or tomorrow's classes at a chosen `HH:MM` time, including building/room formatting (e.g., `XI r. - 102 aud.`), lecturer info, free-gap indicators, and an option to skip days without classes.
  * **Final Exam Alerts (`/schedule exams`):** Tracks `Pagrindinis galutinis atsiskaitymas` events with multi-day reminders (`14, 7, 3, 1` days before), an exam-day hours-before alert, and instant notifications if the exam room or date/time changes.
  * **1 Persistent Message Principle:** Daily schedule cards and exam alerts are sent as standard non-dismissible DMs in two dedicated slots (1 for schedule, 1 for exams); the previous message in that category is automatically deleted before sending a new one.
* **Temporary Text & Voice Channels (`/add`, `/add_members`, `/extend`):**
  * Creates a paired text and voice channel inside a configured server category, with course name **autocomplete** populated from your Moodle `.ics` feeds.
  * **Public or Private Access:** Optionally restrict access at creation (`members` parameter) or later via `/add_members` or the channel's interactive user/role dropdown menu.
  * **Dual-Activity Inactivity Tracking:** Channels are deleted only after the timeout expires (up to **14 days**: `30m`–`14d` or `1`–`20160` min) with **no human participants** in the voice channel **and** **no new messages** in the text channel. Includes an instant **"Uždaryti kanalus dabar"** (*Close channels now*) button.
* **Server Configuration & Diagnostics (`/config`):**
  * Configure custom bot status (`/config status`), default category and timeout, role-gated `/config` permissions (`/config role`), and view/download redacted bot logs directly in Discord (`/config logs`).

---

## Slash Commands

### Moodle Feed Management (`/moodle` — Server Only)

| Command | Parameters | Description |
| :--- | :--- | :--- |
| `/moodle add` | `channel`, `days` *(default: `7, 3, 1`)* | Opens a modal to register a new Moodle `.ics` export URL and optional feed name. |
| `/moodle list` | — | Lists all configured Moodle feeds, target channels, thresholds, pinned board link, and IDs. |
| `/moodle remove` | `id` | Deletes a Moodle feed by ID and updates or unpins the channel's shared board. |
| `/moodle upcoming` | `days` *(default: `14`)* | Displays up to 15 upcoming deadlines across all server feeds within the given period. |

### Personal KTU Timetable (`/schedule` — Server or DM)

| Command | Parameters | Description |
| :--- | :--- | :--- |
| `/schedule link` | — | Opens a modal to link or update your KTU student code or `.ics` URL (encrypted at rest). |
| `/schedule daily` | `enabled`, `time` *(default: `07:30`)*, `day` *(`today`/`tomorrow`)*, `skip_empty` *(default: `True`)* | Configures automated daily DM lecture summaries. |
| `/schedule exams` | `enabled` *(default: `True`)*, `days_before` *(default: `14, 7, 3, 1`)*, `hours_before` *(0–48, default: `2`)*, `track_changes` *(default: `True`)* | Configures DM alerts and room/time change tracking for `Pagrindinis galutinis atsiskaitymas`. |
| `/schedule view` | `day` *(`today` / `tomorrow` / `exams`)* | Sends your current schedule or final exams list to DMs, replacing the previous card in that category. |
| `/schedule status` | — | Displays your current personal timetable and reminder configuration. |
| `/schedule unlink` | — | Permanently deletes your encrypted student code, preferences, snapshots, and last persistent DM cards. |

### Temporary Channels (Server Only)

| Command | Parameters | Description |
| :--- | :--- | :--- |
| `/add` | `name`, `duration` *(optional)*, `members` *(optional)* | Creates a temporary text and voice channel pair. Accepts durations like `30m`, `2h`, `3d`, `14d` (`1`–`20160` min) and optional `@user`/`@role` restrictions. |
| `/add_members` | `members`, `channel` *(optional)* | Grants additional members or roles access to a temporary channel pair and makes it private. |
| `/extend` | `duration`, `channel` *(optional)* | Updates a temporary channel's inactivity timeout (up to `14d`) and resets its inactivity timer. |

### Server Configuration (`/config` — Server Only)

> Restricted to users with **Manage Server** / **Administrator** permissions or the configured management role.

| Command | Parameters | Description |
| :--- | :--- | :--- |
| `/config status` | `status` *(optional)* | Sets or clears the bot's custom Discord status text (max 128 characters). |
| `/config role` | `role` *(optional)* | Grants `/config` access to a specific role (administrators / Manage Server only). |
| `/config category` | `category` *(optional)* | Sets the category where new temporary channels are placed. |
| `/config timeout` | `minutes` (`1`–`20160`) | Sets the default server-wide inactivity timeout in minutes (up to 14 days). |
| `/config view` | — | Shows current server settings and the number of active temporary workspaces. |
| `/config logs` | `lines` *(5–100, default: `25`)*, `level` *(default: `DEBUG`)*, `as_file` *(default: `False`)* | Displays recent redacted diagnostic logs in an embed or exports them as a `.txt` file. |

---

## Discord Developer Portal Setup

1. Create an application in the [Discord Developer Portal](https://discord.com/developers/applications) and copy your bot token (`DISCORD_TOKEN`) from the **Bot** tab.
2. **Privileged Gateway Intents:** No privileged intents (*Message Content*, *Server Members*, or *Presence*) are needed—the bot operates using standard `Intents.default()`.
3. **OAuth2 → URL Generator:** Select `bot` and `applications.commands`, then enable the following permissions:
   * `View Channels`
   * `Send Messages`
   * `Embed Links`
   * `Read Message History`
   * `Manage Messages` *(required to pin the shared Moodle board and remove system pin notifications)*
   * `Manage Channels` *(required to create and delete temporary channels)*
   * `Manage Roles` *(Manage Permissions — required to restrict access on private temporary channels)*

---

## Configuration (Environment Variables)

| Variable | Required | Default | Description |
| :--- | :---: | :--- | :--- |
| `DISCORD_TOKEN` | Yes | — | Discord bot authentication token. |
| `TIMETABLE_SECRET_KEY` | No* | *(falls back to `DISCORD_TOKEN`)* | Dedicated secret key used to derive HMAC-SHA256 encryption keys for KTU student codes. *Strongly recommended in production.* |
| `DB_PATH` | No | `/app/data/moodle_bot.db` | Path to the SQLite database file. |
| `LOG_FILE_PATH` | No | `<DB_PATH_dir>/bot.log` | Path to the rotating log file (2 MB max, 3 backups). |
| `LOG_LEVEL` | No | `INFO` | Console logging verbosity (`DEBUG`, `INFO`, `WARNING`, `ERROR`). |
| `CHECK_INTERVAL_MINUTES` | No | `30` | How often (in minutes) Moodle `.ics` feeds are polled. |
| `TZ` | No | `Europe/Vilnius` | Timezone used for parsing and displaying schedules and deadlines. |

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
      TIMETABLE_SECRET_KEY: "your_random_long_secret_key"
      DB_PATH: "/app/data/moodle_bot.db"
      LOG_LEVEL: "INFO"
      CHECK_INTERVAL_MINUTES: "30"
      TZ: "Europe/Vilnius"
    volumes:
      - ./data:/app/data
