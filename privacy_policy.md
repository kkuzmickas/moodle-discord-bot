# Privacy Policy

**Last Updated:** December 8, 2026

This Privacy Policy explains how this Discord bot ("the Bot", "we", "our") collects, uses, stores, and protects information when you invite or interact with it on Discord.

---

## 1. Information We Collect

To provide Moodle deadline boards, personal KTU timetable reminders, and temporary channel management, the Bot stores only the minimum data necessary for its features to function:

* **Discord Identifiers:**
  * Server (Guild) IDs
  * Text, Voice, and Category Channel IDs
  * Role IDs (for private temporary channel permission overrides and `/config role` access control)
  * User IDs (specifically temporary channel creators, users granted access to private temporary channels, and users who voluntarily link a personal KTU timetable via `/schedule link`)
  * Message IDs (specifically temporary channel control panel messages, shared pinned Moodle deadline board messages per channel, and the IDs of the Bot's latest persistent schedule and exam Direct Messages per user)
* **User-Provided Configuration & Encrypted Credentials:**
  * **Moodle Calendar Feeds:** Moodle `.ics` export URLs (which may contain a Moodle `authtoken`) and custom feed names provided via `/moodle add`.
  * **Personal KTU Student Code:** Your KTU student code (or `.ics` URL parameter) submitted via `/schedule link`. The extracted code is **immediately encrypted** using a keyed stream cipher with HMAC-SHA256 authentication before being written to the database and is never stored in plaintext.
  * **Personal Schedule Preferences:** Daily summary delivery time, today/tomorrow preference, skip-empty-days setting, final exam reminder intervals (`days_before`, `hours_before`), and room/time change tracking preferences configured via `/schedule daily` and `/schedule exams`.
  * **Server & Channel Settings:** Custom reminder intervals, temporary channel names, inactivity timeouts, management role assignments, and custom Bot status text configured via `/add`, `/extend`, and `/config`.
* **Calendar Event Metadata:**
  * **Moodle `.ics` Metadata:** Event UIDs, titles, descriptions (cached for the top 3 pinned deadlines to power interactive description buttons), course categories (for `/add` name autocomplete), and deadline timestamps.
  * **KTU AIS Exam Snapshots:** Upcoming final exam (`Pagrindinis galutinis atsiskaitymas`) UIDs, titles, start timestamps, and formatted room/building locations stored to detect schedule/room changes and prevent duplicate DM alerts. Daily class schedules are fetched on demand in memory and are **not** permanently stored in the database.

### What We Do **Not** Collect
* We do **not** read, log, or store the content of user messages in any channel (the Bot operates using `Intents.default()` without the `Message Content`, `Server Members`, or `Presence` privileged intents; it only detects message timestamps in active temporary text channels to reset the inactivity timer).
* We do **not** record voice audio or track voice activity outside of checking whether human participants are present in temporary voice channels.
* We do **not** log plaintext KTU student codes or Moodle `authtoken` parameters (all secrets are redacted as `***` in diagnostic logs).
* We do **not** collect real names, email addresses, IP addresses, or Discord passwords.

---

## 2. How We Use Information

The collected data is used strictly to:
1. Periodically fetch configured Moodle `.ics` calendars and maintain a single shared pinned board (showing the 3 nearest deadlines) per designated Discord channel.
2. Fetch your personal KTU AIS timetable on schedule to deliver daily lecture summaries and final exam reminders or room/time change alerts via Direct Messages, maintaining one persistent message per category by deleting the previous message before sending a new one.
3. Create, manage permissions for (including private user and role access), and automatically delete temporary text and voice channels after periods of inactivity.
4. Persist server-specific settings and maintain diagnostic logs (`/config logs`) across Bot restarts.

---

## 3. Data Storage, Encryption, and Security

* **Storage Location:** All persistent data is stored locally in an SQLite database (`moodle_bot.db`) and a rotating diagnostic log file (`bot.log`) on the host server where the Bot is deployed.
* **Encryption at Rest:** Personal KTU student codes are encrypted at rest using a unique random nonce and HMAC-SHA256 authentication derived from the server's `TIMETABLE_SECRET_KEY`.
* **Secret & Token Redaction:** Moodle `authtoken` parameters and KTU student codes (`p=`) are automatically masked (`***`) in Discord outputs (`/moodle list`) and internal logs (`/config logs`).
* **No Third-Party Sharing:** We do not sell, rent, trade, or share your data with any third parties, advertisers, or analytics services. External network requests are made solely to Discord's API, user-configured Moodle `.ics` URLs, and KTU AIS (`uais.cr.ktu.lt`) for users who link their timetable.

---

## 4. Data Retention and Deletion

* **Personal KTU Timetable (`/schedule unlink`):** Running `/schedule unlink` immediately and permanently deletes your encrypted student code, schedule preferences, exam snapshots, and notification history from the database, and attempts to delete the Bot's last persistent schedule and exam messages from your DMs.
* **Temporary Channels:** Records associated with temporary text and voice channels are deleted from the database immediately when the channels are closed manually or automatically removed due to inactivity.
* **Moodle Feeds (`/moodle remove`):** Running `/moodle remove` immediately deletes the corresponding `.ics` URL and its notification history from the database (and unpins the shared board if no feeds remain in that channel).
* **Server Removal:** If you wish to have all data associated with your Discord server permanently deleted, remove the Bot from your server and contact the Bot administrator/host.

---

## 5. Your Rights and Choices

* You can view or remove configured server Moodle feeds at any time using `/moodle list` and `/moodle remove`.
* You can view your personal timetable settings or permanently erase all your personal timetable data at any time using `/schedule status` and `/schedule unlink`.
* Server administrators can inspect or update server settings using `/config view` or revoke the Bot's access at any time by kicking or banning the Bot from their server.

---

## 6. Changes to This Privacy Policy

We may update this Privacy Policy from time to time to reflect changes in the Bot's features or legal requirements. Any updates will be reflected by the "Last Updated" date at the top of this document.

---

## 7. Contact

If you have questions about this Privacy Policy or wish to request data deletion, please contact the Bot maintainer through the official GitHub repository or via the server administrator hosting this instance.
