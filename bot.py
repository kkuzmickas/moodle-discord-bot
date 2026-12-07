import asyncio
import logging
import math
import os
import re
from datetime import datetime
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import aiohttp
import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv
from icalendar import Calendar

load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "")
DB_PATH = os.getenv("DB_PATH", "/app/data/moodle_bot.db")
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL_MINUTES", "30"))
LOCAL_TZ = ZoneInfo(os.getenv("TZ", "Europe/Vilnius"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("moodle-bot")


def mask_url(url: str) -> str:
    """Paslepia authtoken parametrą rodant nuorodą sąraše."""
    return re.sub(r"(authtoken=)[^&]+", r"\1***", url)


def parse_days_list(raw: str) -> list[int]:
    """Iš teksto '7, 3, 1' grąžina surikiuotą unikalių dienų sąrašą [7, 3, 1]."""
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    days = sorted({int(p) for p in parts if p.isdigit() and int(p) >= 0}, reverse=True)
    return days


def parse_ics_datetime(dt_prop) -> datetime | None:
    """Konvertuoja iCalendar DTSTART/DTEND į lokalų laiko juostos datetime objektą."""
    if not dt_prop:
        return None
    dt = dt_prop.dt
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            return dt.replace(tzinfo=LOCAL_TZ)
        return dt.astimezone(LOCAL_TZ)
    # Jei įvykis visos dienos (be valandų), laikome terminu dienos pabaigą
    return datetime(dt.year, dt.month, dt.day, 23, 59, tzinfo=LOCAL_TZ)


def extract_course_name(component) -> str:
    """Ištraukia modulio pavadinimą iš CATEGORIES lauko."""
    cats = component.get("categories")
    if not cats:
        return ""
    if isinstance(cats, list):
        items = [str(c) for cat in cats for c in cat.cats]
    else:
        items = [str(c) for c in cats.cats]
    return ", ".join(items)


async def fetch_and_parse_ics(url: str) -> list[dict]:
    """Atsisiunčia .ics failą iš Moodle ir grąžina įvykių sąrašą."""
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url) as resp:
            resp.raise_for_status()
            raw_bytes = await resp.read()

    cal = Calendar.from_ical(raw_bytes)
    events = []

    for component in cal.walk():
        if component.name != "VEVENT":
            continue

        uid = str(component.get("uid", "")).strip()
        summary = str(component.get("summary", "Be pavadinimo")).strip()
        description = str(component.get("description", "")).strip()
        course = extract_course_name(component)

        # Moodle atsiskaitymų terminas dažniausiai yra DTEND (arba lygus DTSTART)
        deadline = parse_ics_datetime(component.get("dtend")) or parse_ics_datetime(
            component.get("dtstart")
        )
        if not uid or not deadline:
            continue

        events.append(
            {
                "uid": uid,
                "summary": summary,
                "description": description,
                "course": course,
                "deadline": deadline,
            }
        )

    events.sort(key=lambda e: e["deadline"])
    return events


class AddFeedModal(discord.ui.Modal, title="Pridėti Moodle kalendorių"):
    feed_name = discord.ui.TextInput(
        label="Pavadinimas (nebūtina)",
        placeholder="Pvz., Visi moduliai arba Grandinių teorija",
        required=False,
        max_length=80,
    )
    feed_url = discord.ui.TextInput(
        label="Moodle .ics eksporto nuoroda",
        style=discord.TextStyle.paragraph,
        placeholder="https://moodle.ktu.edu/calendar/export_execute.php?...",
        required=True,
        max_length=500,
    )

    def __init__(self, bot: "MoodleBot", channel_id: int, days: list[int]):
        super().__init__()
        self.bot = bot
        self.channel_id = channel_id
        self.days = days

    async def on_submit(self, interaction: discord.Interaction):
        url = self.feed_url.value.strip()
        if not url.startswith(("http://", "https://")):
            await interaction.response.send_message(
                "Klaida: nuoroda turi prasidėti `http://` arba `https://`.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)

        # Patikriname, ar nuoroda veikia ir grąžina validų .ics
        try:
            events = await fetch_and_parse_ics(url)
        except Exception as exc:
            await interaction.followup.send(
                f"Nepavyko nuskaityti `.ics` failo iš nurodytos nuorodos:\n`{exc}`",
                ephemeral=True,
            )
            return

        name = self.feed_name.value.strip()
        if not name:
            qs = parse_qs(urlparse(url).query)
            course_id = qs.get("course", ["visi"])[0]
            name = f"Moodle ({course_id})"

        days_str = ",".join(str(d) for d in self.days)

        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                """
                INSERT INTO feeds (guild_id, channel_id, name, url, alert_days)
                VALUES (?, ?, ?, ?, ?)
                """,
                (interaction.guild_id, self.channel_id, name, url, days_str),
            )
            feed_id = cursor.lastrowid
            await db.commit()

        now = datetime.now(LOCAL_TZ)
        upcoming_count = sum(1 for e in events if e["deadline"] > now)

        await interaction.followup.send(
            f"Šaltinis **{name}** (ID: `{feed_id}`) sėkmingai pridėtas.\n"
            f"• **Kanalas:** <#{self.channel_id}>\n"
            f"• **Pranešimai likus:** {', '.join(f'{d} d.' for d in self.days)}\n"
            f"• **Rasta būsimų įvykių:** {upcoming_count}",
            ephemeral=True,
        )

        # Iškart paleidžiame patikrinimą
        await self.bot.check_feeds()


class MoodleGroup(app_commands.Group):
    def __init__(self, bot: "MoodleBot"):
        super().__init__(name="moodle", description="Moodle atsiskaitymų pranešimų valdymas")
        self.bot = bot

    @app_commands.command(
        name="prideti",
        description="Atidaro formą naujai Moodle .ics nuorodai pridėti",
    )
    @app_commands.describe(
        kanalas="Kanalas, į kurį bus siunčiami priminimai",
        dienos="Dienų skaičius iki termino, atskirtas kableliais (pvz.: 7, 3, 1)",
    )
    async def add_feed(
        self,
        interaction: discord.Interaction,
        kanalas: discord.TextChannel,
        dienos: str = "7, 3, 1",
    ):
        parsed_days = parse_days_list(dienos)
        if not parsed_days:
            await interaction.response.send_message(
                "Neteisingas dienų formatas. Naudokite teigiamus skaičius, pvz.: `7, 3, 1`.",
                ephemeral=True,
            )
            return

        modal = AddFeedModal(self.bot, kanalas.id, parsed_days)
        await interaction.response.send_modal(modal)

    @app_commands.command(
        name="sarasas",
        description="Rodo visus šiame serveryje sukonfigūruotus Moodle šaltinius",
    )
    async def list_feeds(self, interaction: discord.Interaction):
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM feeds WHERE guild_id = ? ORDER BY id",
                (interaction.guild_id,),
            ) as cursor:
                rows = await cursor.fetchall()

        if not rows:
            await interaction.response.send_message(
                "Šiame serveryje dar nėra pridėtų Moodle nuorodų. Naudokite `/moodle prideti`.",
                ephemeral=True,
            )
            return

        lines = []
        for row in rows:
            days_formatted = ", ".join(f"{d} d." for d in row["alert_days"].split(","))
            lines.append(
                f"**ID `{row['id']}` — {row['name']}**\n"
                f"Kanalas: <#{row['channel_id']}> | Priminimai: `{days_formatted}`\n"
                f"URL: `{mask_url(row['url'])}`"
            )

        embed = discord.Embed(
            title="Sukonfigūruoti Moodle kalendoriai",
            description="\n\n".join(lines),
            color=discord.Color.blue(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(
        name="istrinti",
        description="Pašalina Moodle kalendoriaus šaltinį pagal jo ID",
    )
    @app_commands.describe(id="Šaltinio ID iš komandos /moodle sarasas")
    async def remove_feed(self, interaction: discord.Interaction, id: int):
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                "DELETE FROM feeds WHERE id = ? AND guild_id = ?",
                (id, interaction.guild_id),
            )
            await db.execute("DELETE FROM sent_notifications WHERE feed_id = ?", (id,))
            await db.commit()

        if cursor.rowcount == 0:
            await interaction.response.send_message(
                f"Šaltinis su ID `{id}` nerastas.", ephemeral=True
            )
        else:
            await interaction.response.send_message(
                f"Šaltinis su ID `{id}` pašalintas.", ephemeral=True
            )

    @app_commands.command(
        name="artimiausi",
        description="Parodo artimiausius atsiskaitymus iš visų pridėtų šaltinių",
    )
    @app_commands.describe(dienos="Kiek dienų į priekį rodyti (numatyta: 14)")
    async def upcoming(self, interaction: discord.Interaction, dienos: int = 14):
        await interaction.response.defer(ephemeral=True)

        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM feeds WHERE guild_id = ?",
                (interaction.guild_id,),
            ) as cursor:
                feeds = await cursor.fetchall()

        if not feeds:
            await interaction.followup.send(
                "Pirmiausia pridėkite nuorodą per `/moodle prideti`.", ephemeral=True
            )
            return

        now = datetime.now(LOCAL_TZ)
        collected = []

        for feed in feeds:
            try:
                events = await fetch_and_parse_ics(feed["url"])
                for ev in events:
                    delta = ev["deadline"] - now
                    if 0 <= delta.total_seconds() <= dienos * 86400:
                        collected.append((ev["deadline"], feed["name"], ev))
            except Exception as exc:
                logger.warning("Klaida nuskaitant feed %s: %s", feed["id"], exc)

        if not collected:
            await interaction.followup.send(
                f"Artimiausias **{dienos} d.** jokių atsiskaitymų nerasta.",
                ephemeral=True,
            )
            return

        collected.sort(key=lambda item: item[0])
        lines = []
        for deadline, feed_name, ev in collected[:15]:
            ts = int(deadline.timestamp())
            course_tag = f"[{ev['course']}] " if ev["course"] else ""
            lines.append(
                f"• **{course_tag}{ev['summary']}**\n"
                f"  Terminas: <t:{ts}:F> (<t:{ts}:R>)"
            )

        embed = discord.Embed(
            title=f"Artimiausi atsiskaitymai ({dienos} d. laikotarpis)",
            description="\n".join(lines),
            color=discord.Color.green(),
        )
        await interaction.followup.send(embed=embed, ephemeral=True)


class MoodleBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        super().__init__(command_prefix="!", intents=intents)
        self.tree.add_command(MoodleGroup(self))
        self._check_lock = asyncio.Lock()

    async def setup_hook(self):
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS feeds (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    url TEXT NOT NULL,
                    alert_days TEXT NOT NULL
                )
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS sent_notifications (
                    feed_id INTEGER NOT NULL,
                    event_uid TEXT NOT NULL,
                    threshold_days INTEGER NOT NULL,
                    deadline_ts INTEGER NOT NULL,
                    PRIMARY KEY (feed_id, event_uid, threshold_days, deadline_ts)
                )
                """
            )
            await db.commit()

        await self.tree.sync()
        self.periodic_check.start()

    async def on_ready(self):
        logger.info("Prisijungta kaip %s (ID: %s)", self.user, self.user.id)

    @tasks.loop(minutes=CHECK_INTERVAL)
    async def periodic_check(self):
        await self.check_feeds()

    @periodic_check.before_loop
    async def before_periodic_check(self):
        await self.wait_until_ready()

    async def check_feeds(self):
        if self._check_lock.locked():
            return

        async with self._check_lock:
            async with aiosqlite.connect(DB_PATH) as db:
                db.row_factory = aiosqlite.Row
                async with db.execute("SELECT * FROM feeds") as cursor:
                    feeds = await cursor.fetchall()

                now = datetime.now(LOCAL_TZ)

                for feed in feeds:
                    channel = self.get_channel(feed["channel_id"])
                    if channel is None:
                        try:
                            channel = await self.fetch_channel(feed["channel_id"])
                        except Exception:
                            logger.warning(
                                "Nepavyko rasti kanalo %s (feed %s)",
                                feed["channel_id"],
                                feed["id"],
                            )
                            continue

                    thresholds = sorted(
                        [int(x) for x in feed["alert_days"].split(",") if x.isdigit()],
                        reverse=True,
                    )
                    if not thresholds:
                        continue

                    try:
                        events = await fetch_and_parse_ics(feed["url"])
                    except Exception as exc:
                        logger.error("Klaida tikrinant feed %s: %s", feed["id"], exc)
                        continue

                    for ev in events:
                        seconds_left = (ev["deadline"] - now).total_seconds()
                        if seconds_left <= 0:
                            continue

                        days_left_ceil = math.ceil(seconds_left / 86400)
                        deadline_ts = int(ev["deadline"].timestamp())

                        # Randame visus slenksčius, kuriuos jau pasiekėme (pvz., liko 2 d., o slenksčiai [7, 3, 1] -> pasiekti 7 ir 3)
                        triggered = [t for t in thresholds if days_left_ceil <= t]
                        if not triggered:
                            continue

                        # Siunčiame tik aktualiausią (mažiausią) slenkstį, o didesnius pažymime kaip praleistus
                        active_threshold = min(triggered)

                        async with db.execute(
                            """
                            SELECT 1 FROM sent_notifications
                            WHERE feed_id = ? AND event_uid = ? AND threshold_days = ? AND deadline_ts = ?
                            """,
                            (feed["id"], ev["uid"], active_threshold, deadline_ts),
                        ) as c:
                            already_sent = await c.fetchone()

                        if not already_sent:
                            await self.send_deadline_embed(
                                channel, feed["name"], ev, active_threshold, days_left_ceil
                            )

                        # Pažymime visus pasiektus slenksčius, kad nesikartotų
                        for t in triggered:
                            await db.execute(
                                """
                                INSERT OR IGNORE INTO sent_notifications
                                (feed_id, event_uid, threshold_days, deadline_ts)
                                VALUES (?, ?, ?, ?)
                                """,
                                (feed["id"], ev["uid"], t, deadline_ts),
                            )
                        await db.commit()

    async def send_deadline_embed(
        self,
        channel: discord.abc.Messageable,
        feed_name: str,
        ev: dict,
        threshold: int,
        days_left: int,
    ):
        deadline_ts = int(ev["deadline"].timestamp())
        color = discord.Color.red() if threshold <= 1 else discord.Color.orange()

        embed = discord.Embed(
            title=f"Artėjantis atsiskaitymas: {ev['summary']}",
            color=color,
            timestamp=datetime.now(LOCAL_TZ),
        )
        if ev["course"]:
            embed.add_field(name="Modulis", value=ev["course"], inline=True)
        embed.add_field(name="Šaltinis", value=feed_name, inline=True)
        embed.add_field(
            name="Terminas",
            value=f"<t:{deadline_ts}:F> (<t:{deadline_ts}:R>)",
            inline=False,
        )

        if ev["description"]:
            clean_desc = ev["description"][:400]
            if len(ev["description"]) > 400:
                clean_desc += "..."
            embed.add_field(name="Aprašymas", value=clean_desc, inline=False)

        embed.set_footer(text=f"Priminimo riba: {threshold} d. (liko ~{days_left} d.)")
        await channel.send(embed=embed)


if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise RuntimeError("Nenurodytas DISCORD_TOKEN aplinkos kintamasis.")
    bot = MoodleBot()
    bot.run(DISCORD_TOKEN)