# Terms of Service

**Last Updated:** December 8, 2026

By inviting, configuring, or using this Discord bot ("the Bot") in your Discord server or via Direct Messages, you agree to be bound by these Terms of Service ("Terms"). If you do not agree to these Terms, please do not use the Bot and remove it from your server.

---

## 1. Description of Service

The Bot provides automated Moodle `.ics` deadline tracking via a shared pinned top-3 board, personal KTU AIS timetable daily summaries and final exam Direct Message reminders (`/schedule`), public or private temporary text and voice workspace creation with inactivity-based auto-deletion (`/add`), and server-level configuration and logging utilities (`/config`) within Discord.

---

## 2. Acceptable Use

When using the Bot, you agree **not** to:
* Use the Bot in violation of [Discord's Terms of Service](https://discord.com/terms) or [Discord's Community Guidelines](https://discord.com/guidelines).
* Submit malicious, abusive, or non-calendar URLs into `/moodle add` in an attempt to disrupt the Bot or its host infrastructure.
* Submit another person's KTU student code or unauthorized KTU AIS timetable links into `/schedule link`.
* Abuse temporary channel creation (`/add`) to spam channels, bypass server restrictions, or exhaust Discord API rate limits.
* Attempt to reverse-engineer, exploit, or interfere with the Bot's database, encryption mechanisms, or hosting environment.

---

## 3. User Responsibilities (Calendars, Student Codes & Permissions)

* **Moodle Calendar Export Links:** Moodle `.ics` export URLs often include personal authentication tokens (`authtoken`). You are responsible for ensuring you have the right to share the calendar feed with the target Discord channel and for removing the feed (`/moodle remove`) if your token is compromised or no longer needed.
* **Personal KTU Timetables:** You are responsible for linking only your own KTU student code via `/schedule link` and ensuring your Discord privacy settings allow Direct Messages from server members if you enable daily or exam reminders. You may unlink and erase your data at any time using `/schedule unlink`.
* **Temporary Channels:** Temporary channels are automatically deleted after the configured inactivity period (up to 14 days). You are responsible for saving any important messages, links, or files shared inside temporary channels before they expire or are closed.

---

## 4. Availability and Disclaimer of Warranties

* The Bot is provided on an **"AS IS"** and **"AS AVAILABLE"** basis without warranties of any kind, either express or implied.
* We do not guarantee uninterrupted uptime, instant calendar polling, or error-free operation. External factors—such as Moodle or KTU AIS (`uais.cr.ktu.lt`) server outages, timetable format changes, expired `.ics` tokens, disabled user Direct Messages, or Discord API downtime—may delay or prevent notifications.
* You should not rely solely on the Bot as your only source of academic deadline, lecture, or exam tracking.

---

## 5. Limitation of Liability

To the fullest extent permitted by applicable law, the Bot's developers and instance hosts shall not be liable for any direct, indirect, incidental, or consequential damages resulting from:
* Missed academic assignments, lectures, exams, or room/schedule changes due to delayed, failed, or misconfigured notifications;
* Loss of messages or data resulting from the automatic or manual deletion of temporary channels;
* Unauthorized access to a Moodle calendar feed or KTU timetable resulting from a user sharing their `.ics` URL or student code.

---

## 6. Termination of Access

We reserve the right to restrict, suspend, or terminate access to the Bot for any user or Discord server at any time, with or without notice, particularly in cases of abuse or violation of these Terms. Server administrators may discontinue use at any time by removing the Bot from their server.

---

## 7. Changes to These Terms

We reserve the right to modify these Terms at any time. Continued use of the Bot after updates are published constitutes acceptance of the revised Terms.
