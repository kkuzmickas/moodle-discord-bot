# Privacy Policy

**Last Updated:** December 7, 2026

This Privacy Policy explains how this Discord bot ("the Bot", "we", "our") collects, uses, stores, and protects information when you invite or interact with it on Discord.

---

## 1. Information We Collect

To provide Moodle deadline notifications and temporary channel management, the Bot stores only the minimum data necessary for its features to function:

* **Discord Identifiers:**
  * Server (Guild) IDs
  * Text, Voice, and Category Channel IDs
  * Role IDs (for permission overrides and `/config role` access control)
  * User IDs (specifically temporary channel creators and users granted access to private temporary channels)
  * Message IDs (specifically the Bot's own control panel messages inside temporary channels)
* **User-Provided Configuration & Content:**
  * Moodle `.ics` calendar export URLs (which may contain a Moodle authentication token) and custom feed names provided via `/moodle prideti`.
  * Custom reminder intervals (e.g., `7, 3, 1` days), temporary channel names, inactivity timeouts, and custom Bot status text.
* **Calendar Event Metadata:**
  * Event UIDs, titles, course categories, and deadline timestamps parsed from configured `.ics` feeds to prevent duplicate notifications and provide course name autocomplete.

### What We Do **Not** Collect
* We do **not** read, log, or store the content of user messages in any channel (the Bot does not use the `Message Content` privileged intent; it only detects message timestamps in active temporary text channels to reset the inactivity timer).
* We do **not** record voice audio or track voice activity outside of checking whether human participants are present in temporary voice channels.
* We do **not** collect real names, email addresses, IP addresses, or Discord passwords.

---

## 2. How We Use Information

The collected data is used strictly to:
1. Periodically fetch configured Moodle `.ics` calendars and post deadline reminder embeds to designated Discord channels.
2. Create, manage permissions for, and automatically delete temporary text and voice channels after periods of inactivity.
3. Persist server-specific settings (default timeouts, categories, allowed configuration roles, and custom status messages) across Bot restarts.

---

## 3. Data Storage and Security

* **Storage Location:** All persistent data is stored locally in an SQLite database (`moodle_bot.db`) on the host server where the Bot is deployed.
* **Token Masking:** Moodle `.ics` URLs containing `authtoken` parameters are masked when displayed in Discord via `/moodle sarasas`.
* **No Third-Party Sharing:** We do not sell, rent, trade, or share your data with any third parties, advertisers, or analytics services. Network requests are made solely to Discord's API and the `.ics` URLs explicitly configured by server users.

---

## 4. Data Retention and Deletion

* **Temporary Channels:** Records associated with temporary text and voice channels are deleted from the database immediately when the channels are closed manually or automatically removed due to inactivity.
* **Moodle Feeds:** Running `/moodle istrinti` immediately removes the corresponding `.ics` URL and its notification history from the database.
* **Server Removal:** If you wish to have all data associated with your Discord server permanently deleted, please remove the Bot from your server and contact the Bot administrator/host.

---

## 5. Your Rights and Choices

* You can view configured feeds and server settings at any time using `/moodle sarasas` and `/config perziura`.
* You can remove any Moodle calendar feed you added using `/moodle istrinti`.
* Server administrators can revoke the Bot's access at any time by kicking or banning the Bot from their Discord server.

---

## 6. Changes to This Privacy Policy

We may update this Privacy Policy from time to time to reflect changes in the Bot's features or legal requirements. Any updates will be reflected by the "Last Updated" date at the top of this document.

---

## 7. Contact

If you have questions about this Privacy Policy or wish to request data deletion, please contact the Bot maintainer through the official GitHub repository or via the server administrator hosting this instance.
