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
DEFAULT_TEMP_TIMEOUT_MIN = 30
MAX_TEMP_TIMEOUT_MIN = 14 * 24 * 60  # 14 dienų (20160 min.)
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


def slugify_channel_name(name: str) -> str:
    """Paverčia pavadinimą į tvarkingą Discord teksto kanalo vardą."""
    cleaned = re.sub(r"[^\w\s-]", "", name.lower(), flags=re.UNICODE)
    cleaned = re.sub(r"[\s_]+", "-", cleaned).strip("-")
    return cleaned[:90] or "laikinas-kanalas"


def parse_duration_minutes(raw: str) -> int | None:
    """
    Konvertuoja trukmės tekstą į minutes.
    Palaiko skaičius (pvz. '60') ir vienetus ('30m', '2h', '3d', '14d', '1d 12h').
    """
    text = raw.strip().lower()
    if not text:
        return None

    if text.isdigit():
        return int(text)

    token_pattern = re.compile(
        r"(\d+(?:[.,]\d+)?)\s*(d\.?|dien\w*|h|val\.?|valand\w*|m|min\.?|minut\w*)"
    )
    matches = list(token_pattern.finditer(text))
    if not matches:
        return None

    # Patikriname, ar neliko neatpažintų simbolių
    reconstructed = token_pattern.sub("", text).strip()
    if reconstructed:
        return None

    total_minutes = 0.0
    for match in matches:
        num = float(match.group(1).replace(",", "."))
        unit = match.group(2)
        if unit.startswith("d"):
            total_minutes += num * 1440
        elif unit.startswith(("h", "val")):
            total_minutes += num * 60
        else:
            total_minutes += num

    return int(round(total_minutes))


def format_duration_lt(minutes: int) -> str:
    """Suformatuoja minutes į skaitomą lietuvišką trukmę (pvz. '2 d. 4 val.')."""
    days, rem = divmod(max(1, minutes), 1440)
    hours, mins = divmod(rem, 60)
    parts = []
    if days > 0:
        parts.append(f"{days} d.")
    if hours > 0:
        parts.append(f"{hours} val.")
    if mins > 0:
        parts.append(f"{mins} min.")
    return " ".join(parts)


async def parse_targets_from_text(
    guild: discord.Guild, raw: str
) -> tuple[list[discord.Member], list[discord.Role], list[str]]:
    """
    Iš teksto (pvz. '@Jonas @Grupė' arba ID) ištraukia serverio narius ir roles.
    Grąžina (narių sąrašą, rolių sąrašą, neatpažintų fragmentų sąrašą).
    """
    user_ids: list[int] = []
    role_ids: list[int] = []
    raw_ids: list[int] = []

    seen_users: set[int] = set()
    seen_roles: set[int] = set()
    seen_raw: set[int] = set()

    def _collect_user(match: re.Match) -> str:
        uid = int(match.group(1))
        if uid not in seen_users:
            seen_users.add(uid)
            user_ids.append(uid)
        return " "

    def _collect_role(match: re.Match) -> str:
        rid = int(match.group(1))
        if rid not in seen_roles:
            seen_roles.add(rid)
            role_ids.append(rid)
        return " "

    def _collect_raw(match: re.Match) -> str:
        tid = int(match.group(1))
        if tid not in seen_raw:
            seen_raw.add(tid)
            raw_ids.append(tid)
        return " "

    cleaned = re.sub(r"<@&(\d+)>", _collect_role, raw)
    cleaned = re.sub(r"<@!?(\d+)>", _collect_user, cleaned)
    cleaned = re.sub(r"\b(\d{17,20})\b", _collect_raw, cleaned)

    members: list[discord.Member] = []
    roles: list[discord.Role] = []
    unresolved: list[str] = []

    for rid in role_ids:
        role = guild.get_role(rid)
        if role is not None and not role.is_default():
            roles.append(role)
        else:
            unresolved.append(f"<@&{rid}>")

    for uid in user_ids:
        member = guild.get_member(uid)
        if member is None:
            try:
                member = await guild.fetch_member(uid)
            except (discord.NotFound, discord.HTTPException):
                member = None
        if member is not None:
            members.append(member)
        else:
            unresolved.append(f"<@{uid}>")

    for tid in raw_ids:
        role = guild.get_role(tid)
        if role is not None and not role.is_default():
            if role.id not in seen_roles:
                seen_roles.add(role.id)
                roles.append(role)
            continue

        member = guild.get_member(tid)
        if member is None:
            try:
                member = await guild.fetch_member(tid)
            except (discord.NotFound, discord.HTTPException):
                member = None
        if member is not None:
            if member.id not in seen_users:
                seen_users.add(member.id)
                members.append(member)
        else:
            unresolved.append(str(tid))

    # Jei liko paprasto teksto be @ mention, bandome atpažinti pagal rolę arba nario vardą
    leftover_tokens = [
        tok.strip().lstrip("@")
        for tok in re.split(r"[,;\s]+", cleaned)
        if tok.strip().lstrip("@")
    ]
    for tok in leftover_tokens:
        tok_lower = tok.lower()
        matched_role = next(
            (
                r
                for r in guild.roles
                if not r.is_default() and r.name.lower() == tok_lower
            ),
            None,
        )
        if matched_role is not None:
            if matched_role.id not in seen_roles:
                seen_roles.add(matched_role.id)
                roles.append(matched_role)
            continue

        matched_member = next(
            (
                m
                for m in guild.members
                if m.name.lower() == tok_lower or m.display_name.lower() == tok_lower
            ),
            None,
        )
        if matched_member is not None:
            if matched_member.id not in seen_users:
                seen_users.add(matched_member.id)
                members.append(matched_member)
        else:
            unresolved.append(tok)

    return members, roles, unresolved


def get_channel_allowed_targets(
    guild: discord.Guild, channel: discord.abc.GuildChannel
) -> tuple[bool, list[discord.Member], list[discord.Role]]:
    """
    Patikrina, ar kanalas apribotas konkretiems žmonėms/rolėms, ir grąžina jų sąrašus.
    Grąžina (is_private, members, roles).
    """
    default_ow = channel.overwrites_for(guild.default_role)
    is_private = default_ow.view_channel is False

    members: list[discord.Member] = []
    roles: list[discord.Role] = []
    for target, overwrite in channel.overwrites.items():
        if overwrite.view_channel is not True:
            continue
        if isinstance(target, discord.Member) and not target.bot:
            members.append(target)
        elif isinstance(target, discord.Role) and not target.is_default():
            roles.append(target)

    return is_private, members, roles


def format_targets_list(
    members: list[discord.Member],
    roles: list[discord.Role] | None = None,
    max_len: int = 900,
) -> str:
    """Suformatuoja narių ir rolių paminėjimų sąrašą neviršijant Discord Embed limito."""
    mentions = [r.mention for r in (roles or [])] + [m.mention for m in members]
    if not mentions:
        return "Tik kanalo kūrėjas"

    parts: list[str] = []
    current_len = 0
    for idx, mention in enumerate(mentions):
        added_len = len(mention) + (2 if parts else 0)
        if current_len + added_len > max_len:
            remaining = len(mentions) - idx
            parts.append(f"ir dar {remaining}...")
            break
        parts.append(mention)
        current_len += added_len

    return ", ".join(parts)


def build_temp_workspace_view() -> discord.ui.View:
    """Sukuria laikino kanalo valdymo komponentus (žmonių/rolių meniu ir uždarymo mygtuką)."""
    view = discord.ui.View(timeout=None)
    view.add_item(
        discord.ui.MentionableSelect(
            placeholder="Pridėti žmonių arba rolių į šį kanalą...",
            min_values=1,
            max_values=25,
            custom_id="add_temp_channel_targets",
        )
    )
    view.add_item(
        discord.ui.Button(
            label="Uždaryti kanalus dabar",
            style=discord.ButtonStyle.danger,
            custom_id="close_temp_channels",
        )
    )
    return view


def build_temp_workspace_embed(
    title: str,
    creator_mention: str,
    voice_channel_id: int,
    timeout_min: int,
    allowed_members: list[discord.Member] | None = None,
    allowed_roles: list[discord.Role] | None = None,
    is_private: bool = False,
    extended_by_mention: str | None = None,
) -> discord.Embed:
    """Sukuria laikino kanalo informacinę kortelę."""
    duration_label = format_duration_lt(timeout_min)
    access_line = (
        f"Dalyviai (privatus): {format_targets_list(allowed_members or [], allowed_roles or [])}"
        if is_private
        else "Prieiga: Visi serverio nariai (pasirinkite žmones ar roles žemiau, jei norite apriboti)"
    )

    desc = (
        f"Sukūrė: {creator_mention}\n"
        f"Balso kanalas: <#{voice_channel_id}>\n"
        f"{access_line}\n\n"
        f"Šie kanalai bus automatiškai ištrinti praėjus **{duration_label}** "
        f"nuo paskutinio aktyvumo (kai balso kanale nelieka dalyvių ir nerašoma teksto kanale)."
    )
    if extended_by_mention:
        desc += f"\n\nTerminą atnaujino: {extended_by_mention}"

    return discord.Embed(
        title=f"Laikina darbo erdvė: {title}",
        description=desc,
        color=discord.Color.blurple(),
    )


async def grant_temp_channel_access(
    guild: discord.Guild,
    text_channel: discord.TextChannel,
    voice_channel: discord.VoiceChannel,
    new_members: list[discord.Member],
    new_roles: list[discord.Role] | None = None,
    creator_id: int | None = None,
) -> tuple[
    list[discord.Member],
    list[discord.Role],
    list[discord.Member],
    list[discord.Role],
]:
    """
    Apriboja kanalus tik kūrėjui, esamiems dalyviams/rolėms ir naujai pridėtiems nariams/rolėms.
    Grąžina (visus narius, visas roles, tik naujai pridėtus narius, tik naujai pridėtas roles).
    """
    existing_member_ids: set[int] = set()
    ordered_members: list[discord.Member] = []

    existing_role_ids: set[int] = set()
    ordered_roles: list[discord.Role] = []

    def _add_member(m: discord.Member | None):
        if m is not None and not m.bot and m.id not in existing_member_ids:
            existing_member_ids.add(m.id)
            ordered_members.append(m)

    def _add_role(r: discord.Role | None):
        if r is not None and not r.is_default() and r.id not in existing_role_ids:
            existing_role_ids.add(r.id)
            ordered_roles.append(r)

    if creator_id:
        _add_member(guild.get_member(creator_id))

    for ch in (text_channel, voice_channel):
        for target, overwrite in ch.overwrites.items():
            if overwrite.view_channel is not True:
                continue
            if isinstance(target, discord.Member):
                _add_member(target)
            elif isinstance(target, discord.Role):
                _add_role(target)

    before_member_ids = set(existing_member_ids)
    newly_added_members: list[discord.Member] = []
    for m in new_members:
        if not m.bot and m.id not in before_member_ids:
            newly_added_members.append(m)
        _add_member(m)

    before_role_ids = set(existing_role_ids)
    newly_added_roles: list[discord.Role] = []
    for r in (new_roles or []):
        if not r.is_default() and r.id not in before_role_ids:
            newly_added_roles.append(r)
        _add_role(r)

    default_overwrite = discord.PermissionOverwrite(
        view_channel=False,
        connect=False,
    )
    bot_overwrite = discord.PermissionOverwrite(
        view_channel=True,
        send_messages=True,
        manage_channels=True,
        manage_permissions=True,
        connect=True,
        speak=True,
    )
    allowed_overwrite = discord.PermissionOverwrite(
        view_channel=True,
        send_messages=True,
        read_message_history=True,
        connect=True,
        speak=True,
    )

    for ch in (text_channel, voice_channel):
        await ch.set_permissions(guild.default_role, overwrite=default_overwrite)
        if guild.me is not None:
            await ch.set_permissions(guild.me, overwrite=bot_overwrite)
        for role in ordered_roles:
            await ch.set_permissions(role, overwrite=allowed_overwrite)
        for member in ordered_members:
            await ch.set_permissions(member, overwrite=allowed_overwrite)

    return ordered_members, ordered_roles, newly_added_members, newly_added_roles


def parse_ics_datetime(dt_prop) -> datetime | None:
    """Konvertuoja iCalendar DTSTART/DTEND į lokalų laiko juostos datetime objektą."""
    if not dt_prop:
        return None
    dt = dt_prop.dt
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            return dt.replace(tzinfo=LOCAL_TZ)
        return dt.astimezone(LOCAL_TZ)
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


async def save_known_courses(guild_id: int, events: list[dict]):
    """Išsaugo unikalius modulių pavadinimus iš .ics įvykių autocomplete pasiūlymams."""
    courses = {ev["course"].strip() for ev in events if ev.get("course", "").strip()}
    if not courses:
        return

    async with aiosqlite.connect(DB_PATH) as db:
        for course in courses:
            await db.execute(
                """
                INSERT OR IGNORE INTO known_courses (guild_id, course_name)
                VALUES (?, ?)
                """,
                (guild_id, course[:100]),
            )
        await db.commit()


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

        try:
            events = await fetch_and_parse_ics(url)
        except Exception as exc:
            await interaction.followup.send(
                f"Nepavyko nuskaityti `.ics` failo iš nurodytos nuorodos:\n`{exc}`",
                ephemeral=True,
            )
            return

        if interaction.guild_id:
            await save_known_courses(interaction.guild_id, events)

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
                if interaction.guild_id:
                    await save_known_courses(interaction.guild_id, events)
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


async def course_name_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """Pasiūlo iš Moodle tvarkaraščių ištrauktus modulių pavadinimus."""
    if not interaction.guild_id:
        return []

    query = f"%{current.strip()}%"
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT course_name FROM known_courses
            WHERE guild_id = ? AND course_name LIKE ?
            ORDER BY course_name ASC
            LIMIT 25
            """,
            (interaction.guild_id, query),
        ) as cursor:
            rows = await cursor.fetchall()

    return [app_commands.Choice(name=row[0][:100], value=row[0][:100]) for row in rows]


async def duration_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """Pasiūlo populiarius arba pagal įvestą skaičių sugeneruotus terminus."""
    cleaned = current.strip()
    if cleaned.isdigit() and int(cleaned) > 0:
        val = int(cleaned)
        suggestions: list[app_commands.Choice[str]] = []
        if val <= MAX_TEMP_TIMEOUT_MIN:
            suggestions.append(app_commands.Choice(name=f"{val} min.", value=f"{val}m"))
        if val * 60 <= MAX_TEMP_TIMEOUT_MIN:
            suggestions.append(app_commands.Choice(name=f"{val} val.", value=f"{val}h"))
        if val * 1440 <= MAX_TEMP_TIMEOUT_MIN:
            suggestions.append(app_commands.Choice(name=f"{val} d.", value=f"{val}d"))
        if suggestions:
            return suggestions

    presets = [
        ("30 min.", "30m"),
        ("1 val.", "1h"),
        ("3 val.", "3h"),
        ("1 diena", "1d"),
        ("3 dienos", "3d"),
        ("7 dienos", "7d"),
        ("14 dienų (maksimumas)", "14d"),
    ]
    return [
        app_commands.Choice(name=label, value=val)
        for label, val in presets
        if not cleaned or cleaned.lower() in label.lower() or cleaned.lower() in val
    ]


@app_commands.command(
    name="prideti",
    description="Sukuria laikinus teksto ir balso kanalus pasirinkta tema ar moduliu",
)
@app_commands.describe(
    pavadinimas="Kanalų pavadinimas (automatiškai siūlomi ir Moodle moduliai)",
    laikas="Neaktyvumo terminas iki ištrynimo (pvz.: 30m, 2h, 3d, 14d; maks. 14 d.)",
    zmones="Žmonės ir (arba) rolės, kuriems suteikti prieigą (pvz.: @Jonas @Grupė; tuščia – matys visi)",
)
@app_commands.autocomplete(
    pavadinimas=course_name_autocomplete,
    laikas=duration_autocomplete,
)
@app_commands.guild_only()
async def create_temp_channels(
    interaction: discord.Interaction,
    pavadinimas: str,
    laikas: str | None = None,
    zmones: str | None = None,
):
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(
            "Ši komanda veikia tik Discord serveryje.", ephemeral=True
        )
        return

    clean_title = pavadinimas.strip()
    if not clean_title:
        await interaction.response.send_message(
            "Nurodykite netuščią kanalų pavadinimą.", ephemeral=True
        )
        return

    custom_timeout: int | None = None
    if laikas is not None and laikas.strip():
        parsed_min = parse_duration_minutes(laikas)
        if parsed_min is None or parsed_min < 1 or parsed_min > MAX_TEMP_TIMEOUT_MIN:
            await interaction.response.send_message(
                "Neteisingas `laikas` formatas arba viršyta 14 dienų riba.\n"
                "Naudokite pvz.: `30m`, `2h`, `3d`, `14d` arba skaičių minutėmis (`1`–`20160`).",
                ephemeral=True,
            )
            return
        custom_timeout = parsed_min

    is_private = False
    allowed_members: list[discord.Member] = []
    allowed_roles: list[discord.Role] = []
    if zmones is not None and zmones.strip():
        parsed_members, parsed_roles, unresolved = await parse_targets_from_text(
            interaction.guild, zmones
        )
        if unresolved:
            await interaction.response.send_message(
                f"Nepavyko atpažinti šių vartotojų ar rolių: {', '.join(unresolved)}.\n"
                "Paminėkite juos naudojant `@vartotojas` arba `@rolė`.",
                ephemeral=True,
            )
            return

        is_private = True
        seen_member_ids: set[int] = set()
        for m in [interaction.user, *parsed_members]:
            if not m.bot and m.id not in seen_member_ids:
                seen_member_ids.add(m.id)
                allowed_members.append(m)

        seen_role_ids: set[int] = set()
        for r in parsed_roles:
            if not r.is_default() and r.id not in seen_role_ids:
                seen_role_ids.add(r.id)
                allowed_roles.append(r)

    await interaction.response.defer(ephemeral=True)

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM guild_config WHERE guild_id = ?",
            (interaction.guild.id,),
        ) as cursor:
            cfg = await cursor.fetchone()

    default_timeout = cfg["temp_timeout_minutes"] if cfg else DEFAULT_TEMP_TIMEOUT_MIN
    effective_timeout = custom_timeout if custom_timeout is not None else default_timeout

    category = None
    if cfg and cfg["temp_category_id"]:
        ch = interaction.guild.get_channel(cfg["temp_category_id"])
        if isinstance(ch, discord.CategoryChannel):
            category = ch

    overwrites: dict[discord.Role | discord.Member, discord.PermissionOverwrite] | None = None
    if is_private:
        overwrites = {
            interaction.guild.default_role: discord.PermissionOverwrite(
                view_channel=False,
                connect=False,
            ),
        }
        if interaction.guild.me is not None:
            overwrites[interaction.guild.me] = discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                manage_channels=True,
                manage_permissions=True,
                connect=True,
                speak=True,
            )
        allowed_ow = discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            connect=True,
            speak=True,
        )
        for role in allowed_roles:
            overwrites[role] = allowed_ow
        for member in allowed_members:
            overwrites[member] = allowed_ow

    text_name = slugify_channel_name(clean_title)
    voice_name = f"{clean_title}"[:100]
    reason = f"Laikini kanalai (sukūrė {interaction.user})"

    try:
        create_text_kwargs: dict = {
            "name": text_name,
            "category": category,
            "topic": f"Laikinas pokalbių kanalas: {clean_title}",
            "reason": reason,
        }
        create_voice_kwargs: dict = {
            "name": voice_name,
            "category": category,
            "reason": reason,
        }
        if overwrites is not None:
            create_text_kwargs["overwrites"] = overwrites
            create_voice_kwargs["overwrites"] = overwrites

        text_channel = await interaction.guild.create_text_channel(**create_text_kwargs)
        voice_channel = await interaction.guild.create_voice_channel(**create_voice_kwargs)
    except discord.Forbidden:
        perm_hint = (
            "**Manage Channels** ir **Manage Roles** (Manage Permissions)"
            if is_private
            else "**Manage Channels**"
        )
        await interaction.followup.send(
            f"Neturiu teisės kurti kanalų su nurodytais leidimais. Suteikite botui {perm_hint} teises serverio nustatymuose.",
            ephemeral=True,
        )
        return
    except Exception as exc:
        await interaction.followup.send(
            f"Nepavyko sukurti kanalų: `{exc}`",
            ephemeral=True,
        )
        return

    welcome_embed = build_temp_workspace_embed(
        title=clean_title,
        creator_mention=interaction.user.mention,
        voice_channel_id=voice_channel.id,
        timeout_min=effective_timeout,
        allowed_members=allowed_members,
        allowed_roles=allowed_roles,
        is_private=is_private,
    )
    welcome_msg = await text_channel.send(
        embed=welcome_embed,
        view=build_temp_workspace_view(),
    )

    now_ts = int(datetime.now(LOCAL_TZ).timestamp())
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO temp_channels
            (guild_id, name, text_channel_id, voice_channel_id, created_at, empty_since, custom_timeout_minutes, welcome_message_id, creator_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                interaction.guild.id,
                clean_title[:100],
                text_channel.id,
                voice_channel.id,
                now_ts,
                now_ts,
                custom_timeout,
                welcome_msg.id,
                interaction.user.id,
            ),
        )
        await db.commit()

    duration_label = format_duration_lt(effective_timeout)
    cat_note = f"\n• Kategorija: **{category.name}**" if category else ""
    access_note = (
        f"\n• Dalyviai: {format_targets_list(allowed_members, allowed_roles)}"
        if is_private
        else "\n• Prieiga: Visi serverio nariai"
    )
    await interaction.followup.send(
        f"Sukurti laikini kanalai temai **{clean_title}**:{cat_note}\n"
        f"• Teksto kanalas: <#{text_channel.id}>\n"
        f"• Balso kanalas: <#{voice_channel.id}>{access_note}\n"
        f"• Automatinis ištrynimas po neaktyvumo (VC ir teksto kanale): po **{duration_label}**",
        ephemeral=True,
    )


@app_commands.command(
    name="prideti_zmones",
    description="Prideda pasirinktus žmones arba roles į laikiną teksto ir balso kanalą",
)
@app_commands.describe(
    zmones="Žmonės ir (arba) rolės, kuriuos norite pridėti (pvz.: @Jonas @Grupė)",
    kanalas="Laikinas kanalas (jei nenurodyta, naudojamas dabartinis kanalas)",
)
@app_commands.guild_only()
async def add_temp_members_command(
    interaction: discord.Interaction,
    zmones: str,
    kanalas: discord.TextChannel | discord.VoiceChannel | None = None,
):
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(
            "Ši komanda veikia tik Discord serveryje.", ephemeral=True
        )
        return

    target_id = kanalas.id if kanalas is not None else interaction.channel_id
    if not target_id:
        await interaction.response.send_message(
            "Nepavyko nustatyti kanalo.", ephemeral=True
        )
        return

    parsed_members, parsed_roles, unresolved = await parse_targets_from_text(
        interaction.guild, zmones
    )
    if unresolved:
        await interaction.response.send_message(
            f"Nepavyko atpažinti šių vartotojų ar rolių: {', '.join(unresolved)}.\n"
            "Paminėkite juos naudojant `@vartotojas` arba `@rolė`.",
            ephemeral=True,
        )
        return

    valid_members = [m for m in parsed_members if not m.bot]
    valid_roles = [r for r in parsed_roles if not r.is_default()]
    if not valid_members and not valid_roles:
        await interaction.response.send_message(
            "Nenurodytas nė vienas serverio narys ar rolė.", ephemeral=True
        )
        return

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT tc.*, COALESCE(tc.custom_timeout_minutes, gc.temp_timeout_minutes, ?) AS timeout_min
            FROM temp_channels tc
            LEFT JOIN guild_config gc ON tc.guild_id = gc.guild_id
            WHERE tc.guild_id = ? AND (tc.text_channel_id = ? OR tc.voice_channel_id = ?)
            """,
            (DEFAULT_TEMP_TIMEOUT_MIN, interaction.guild.id, target_id, target_id),
        ) as cursor:
            row = await cursor.fetchone()

    if not row:
        await interaction.response.send_message(
            "Nurodytas kanalas nėra laikinas arba jau yra uždarytas.",
            ephemeral=True,
        )
        return

    tc = interaction.guild.get_channel(row["text_channel_id"])
    vc = interaction.guild.get_channel(row["voice_channel_id"])
    if not isinstance(tc, discord.TextChannel) or not isinstance(vc, discord.VoiceChannel):
        await interaction.response.send_message(
            "Nepavyko rasti susietų laikinų kanalų.", ephemeral=True
        )
        return

    if not (
        tc.permissions_for(interaction.user).view_channel
        or interaction.user.guild_permissions.manage_channels
    ):
        await interaction.response.send_message(
            "Neturite prieigos prie šio laikino kanalo.", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)

    try:
        all_members, all_roles, newly_added_members, newly_added_roles = (
            await grant_temp_channel_access(
                guild=interaction.guild,
                text_channel=tc,
                voice_channel=vc,
                new_members=[interaction.user, *valid_members],
                new_roles=valid_roles,
                creator_id=row["creator_id"],
            )
        )
    except discord.Forbidden:
        await interaction.followup.send(
            "Neturiu teisės keisti kanalo leidimų. Suteikite botui **Manage Channels** ir **Manage Roles** teises.",
            ephemeral=True,
        )
        return
    except Exception as exc:
        await interaction.followup.send(
            f"Nepavyko atnaujinti kanalo prieigos: `{exc}`",
            ephemeral=True,
        )
        return

    creator_obj = (
        interaction.guild.get_member(row["creator_id"]) if row["creator_id"] else None
    )
    creator_mention = creator_obj.mention if creator_obj else "sukurtas kanalas"

    if row["welcome_message_id"]:
        try:
            welcome_msg = await tc.fetch_message(row["welcome_message_id"])
            updated_embed = build_temp_workspace_embed(
                title=row["name"],
                creator_mention=creator_mention,
                voice_channel_id=vc.id,
                timeout_min=row["timeout_min"],
                allowed_members=all_members,
                allowed_roles=all_roles,
                is_private=True,
            )
            await welcome_msg.edit(
                embed=updated_embed,
                view=build_temp_workspace_view(),
            )
        except Exception:
            pass

    if newly_added_members or newly_added_roles:
        added_mentions = format_targets_list(newly_added_members, newly_added_roles)
        notice_embed = discord.Embed(
            description=f"👥 {interaction.user.mention} suteikė prieigą prie šių kanalų: {added_mentions}",
            color=discord.Color.blurple(),
        )
        await tc.send(embed=notice_embed)
        await interaction.followup.send(
            f"Į kanalą **{row['name']}** (<#{tc.id}>) pridėti: {added_mentions}",
            ephemeral=True,
        )
    else:
        await interaction.followup.send(
            "Nurodyti žmonės ar rolės jau turi prieigą prie šio kanalo (kanalas apribotas tik dalyviams).",
            ephemeral=True,
        )


@app_commands.command(
    name="pratesti",
    description="Pratęsia laikino kanalo gyvavimo terminą (iki 14 dienų)",
)
@app_commands.describe(
    laikas="Naujas neaktyvumo terminas (pvz.: 2h, 3d, 14d arba minutėmis: 120; maks. 14 d.)",
    kanalas="Laikinas kanalas (jei nenurodyta, pratęsiamas dabartinis kanalas)",
)
@app_commands.autocomplete(laikas=duration_autocomplete)
@app_commands.guild_only()
async def extend_temp_channel(
    interaction: discord.Interaction,
    laikas: str,
    kanalas: discord.TextChannel | discord.VoiceChannel | None = None,
):
    if not interaction.guild:
        await interaction.response.send_message(
            "Ši komanda veikia tik Discord serveryje.", ephemeral=True
        )
        return

    new_timeout = parse_duration_minutes(laikas)
    if new_timeout is None or new_timeout < 1 or new_timeout > MAX_TEMP_TIMEOUT_MIN:
        await interaction.response.send_message(
            "Neteisingas `laikas` formatas arba viršyta 14 dienų riba.\n"
            "Naudokite pvz.: `30m`, `2h`, `3d`, `14d` arba skaičių minutėmis (`1`–`20160`).",
            ephemeral=True,
        )
        return

    target_id = kanalas.id if kanalas is not None else interaction.channel_id
    if not target_id:
        await interaction.response.send_message(
            "Nepavyko nustatyti kanalo.", ephemeral=True
        )
        return

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT * FROM temp_channels
            WHERE guild_id = ? AND (text_channel_id = ? OR voice_channel_id = ?)
            """,
            (interaction.guild.id, target_id, target_id),
        ) as cursor:
            row = await cursor.fetchone()

        if not row:
            await interaction.response.send_message(
                "Nurodytas kanalas nėra laikinas arba jau yra uždarytas. "
                "Vykdykite `/pratesti` laikiname teksto kanale arba pasirinkite jį parametre `kanalas`.",
                ephemeral=True,
            )
            return

        now_ts = int(datetime.now(LOCAL_TZ).timestamp())
        vc = interaction.guild.get_channel(row["voice_channel_id"])
        has_humans = isinstance(vc, discord.VoiceChannel) and any(
            not m.bot for m in vc.members
        )
        new_empty_since = None if has_humans else now_ts

        await db.execute(
            """
            UPDATE temp_channels
            SET custom_timeout_minutes = ?, empty_since = ?
            WHERE id = ?
            """,
            (new_timeout, new_empty_since, row["id"]),
        )
        await db.commit()

    duration_label = format_duration_lt(new_timeout)
    tc = interaction.guild.get_channel(row["text_channel_id"])

    if isinstance(tc, discord.TextChannel):
        is_private, current_members, current_roles = get_channel_allowed_targets(
            interaction.guild, tc
        )
        creator_obj = (
            interaction.guild.get_member(row["creator_id"])
            if row["creator_id"]
            else None
        )
        creator_mention = creator_obj.mention if creator_obj else "sukurtas kanalas"

        if row["welcome_message_id"]:
            try:
                welcome_msg = await tc.fetch_message(row["welcome_message_id"])
                updated_embed = build_temp_workspace_embed(
                    title=row["name"],
                    creator_mention=creator_mention,
                    voice_channel_id=row["voice_channel_id"],
                    timeout_min=new_timeout,
                    allowed_members=current_members,
                    allowed_roles=current_roles,
                    is_private=is_private,
                    extended_by_mention=interaction.user.mention,
                )
                await welcome_msg.edit(
                    embed=updated_embed,
                    view=build_temp_workspace_view(),
                )
            except Exception:
                pass

        notice_embed = discord.Embed(
            description=(
                f"⏳ {interaction.user.mention} atnaujino šių kanalų gyvavimo terminą: "
                f"jie bus ištrinti praėjus **{duration_label}** nuo paskutinio aktyvumo balso arba teksto kanale."
            ),
            color=discord.Color.green(),
        )
        await tc.send(embed=notice_embed)

    await interaction.response.send_message(
        f"Kanalo **{row['name']}** (<#{row['text_channel_id']}>) neaktyvumo terminas atnaujintas į **{duration_label}**.",
        ephemeral=True,
    )


class ConfigGroup(app_commands.Group):
    def __init__(self, bot: "MoodleBot"):
        super().__init__(
            name="config",
            description="Boto ir laikinų kanalų nustatymų valdymas",
            guild_only=True,
        )
        self.bot = bot

    def _has_admin_perms(self, member: discord.Member) -> bool:
        perms = member.guild_permissions
        return (
            member.guild.owner_id == member.id
            or perms.administrator
            or perms.manage_guild
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "Ši komanda veikia tik Discord serveryje.", ephemeral=True
            )
            return False

        if self._has_admin_perms(interaction.user):
            return True

        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute(
                "SELECT config_role_id FROM guild_config WHERE guild_id = ?",
                (interaction.guild.id,),
            ) as cursor:
                row = await cursor.fetchone()

        role_id = row[0] if row else None
        if role_id and any(r.id == role_id for r in interaction.user.roles):
            return True

        role_hint = (
            f" arba rolės <@&{role_id}>"
            if role_id and interaction.guild.get_role(role_id)
            else ""
        )
        await interaction.response.send_message(
            f"Neturite teisės naudoti `/config` komandų. Reikalinga **Manage Server** teisė{role_hint}.",
            ephemeral=True,
        )
        return False

    async def _build_status_embed(
        self, db: aiosqlite.Connection, guild: discord.Guild
    ) -> discord.Embed:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM guild_config WHERE guild_id = ?",
            (guild.id,),
        ) as cursor:
            cfg = await cursor.fetchone()

        async with db.execute(
            "SELECT COUNT(*) AS cnt FROM temp_channels WHERE guild_id = ?",
            (guild.id,),
        ) as cursor:
            active_cnt = (await cursor.fetchone())["cnt"]

        cat_display = "Nenustatyta (serverio viršuje)"
        if cfg and cfg["temp_category_id"]:
            cat_obj = guild.get_channel(cfg["temp_category_id"])
            cat_display = (
                cat_obj.name if cat_obj else f"ID `{cfg['temp_category_id']}` (nerasta)"
            )

        role_display = "Tik administratoriai (Manage Server)"
        if cfg and cfg["config_role_id"]:
            role_obj = guild.get_role(cfg["config_role_id"])
            role_display = (
                role_obj.mention
                if role_obj
                else f"ID `{cfg['config_role_id']}` (nerasta)"
            )

        status_display = (
            cfg["custom_status"]
            if cfg and cfg["custom_status"]
            else "Nenustatytas"
        )

        timeout_val = cfg["temp_timeout_minutes"] if cfg else DEFAULT_TEMP_TIMEOUT_MIN

        embed = discord.Embed(
            title="Boto ir laikinų kanalų konfigūracija",
            color=discord.Color.teal(),
        )
        embed.add_field(
            name="Kategorija",
            value=cat_display,
            inline=True,
        )
        embed.add_field(
            name="Numatytasis ištrynimo laikas",
            value=f"**{format_duration_lt(timeout_val)}**",
            inline=True,
        )
        embed.add_field(
            name="Valdymo rolė",
            value=role_display,
            inline=False,
        )
        embed.add_field(
            name="Būsenos tekstas",
            value=status_display,
            inline=False,
        )
        embed.add_field(
            name="Aktyvių laikinų porų",
            value=str(active_cnt),
            inline=False,
        )
        return embed

    @app_commands.command(
        name="status",
        description="Nustato boto būsenos tekstą (palikite tuščią, jei norite išjungti)",
    )
    @app_commands.describe(
        status="Norimas boto būsenos tekstas (maks. 128 simboliai; palikite tuščią išvalymui)",
    )
    async def set_status(
        self,
        interaction: discord.Interaction,
        status: str | None = None,
    ):
        if not interaction.guild:
            await interaction.response.send_message(
                "Ši komanda veikia tik Discord serveryje.", ephemeral=True
            )
            return

        clean_status = status.strip() if status and status.strip() else None
        if clean_status and len(clean_status) > 128:
            await interaction.response.send_message(
                "Būsenos tekstas negali viršyti 128 simbolių.",
                ephemeral=True,
            )
            return

        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                """
                INSERT INTO guild_config (guild_id, temp_timeout_minutes, temp_category_id, custom_status)
                VALUES (?, ?, NULL, ?)
                ON CONFLICT(guild_id) DO UPDATE SET custom_status = excluded.custom_status
                """,
                (interaction.guild.id, DEFAULT_TEMP_TIMEOUT_MIN, clean_status),
            )
            await db.commit()
            embed = await self._build_status_embed(db, interaction.guild)

        await self.bot.apply_custom_status(clean_status)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(
        name="role",
        description="Nustato rolę, kuriai leidžiama keisti /config nustatymus",
    )
    @app_commands.describe(
        role="Pasirinkite rolę (palikite tuščią, jei norite leisti tik administratoriams)",
    )
    async def set_role(
        self,
        interaction: discord.Interaction,
        role: discord.Role | None = None,
    ):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "Ši komanda veikia tik Discord serveryje.", ephemeral=True
            )
            return

        if not self._has_admin_perms(interaction.user):
            await interaction.response.send_message(
                "Pakeisti valdymo rolę gali tik serverio administratorius (su **Manage Server** teise).",
                ephemeral=True,
            )
            return

        role_id = role.id if role is not None else None
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                """
                INSERT INTO guild_config (guild_id, temp_timeout_minutes, temp_category_id, config_role_id)
                VALUES (?, ?, NULL, ?)
                ON CONFLICT(guild_id) DO UPDATE SET config_role_id = excluded.config_role_id
                """,
                (interaction.guild.id, DEFAULT_TEMP_TIMEOUT_MIN, role_id),
            )
            await db.commit()
            embed = await self._build_status_embed(db, interaction.guild)

        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(
        name="kategorija",
        description="Nustato kategoriją, kurioje atsiras nauji laikini kanalai",
    )
    @app_commands.describe(
        kategorija="Pasirinkite kategoriją (palikite tuščią, jei norite kurti be kategorijos)",
    )
    async def set_category(
        self,
        interaction: discord.Interaction,
        kategorija: discord.CategoryChannel | None = None,
    ):
        if not interaction.guild:
            await interaction.response.send_message(
                "Ši komanda veikia tik Discord serveryje.", ephemeral=True
            )
            return

        category_id = kategorija.id if kategorija is not None else None
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                """
                INSERT INTO guild_config (guild_id, temp_timeout_minutes, temp_category_id)
                VALUES (?, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET temp_category_id = excluded.temp_category_id
                """,
                (interaction.guild.id, DEFAULT_TEMP_TIMEOUT_MIN, category_id),
            )
            await db.commit()
            embed = await self._build_status_embed(db, interaction.guild)

        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(
        name="laikas",
        description="Nustato, po kiek minučių neaktyvumo (VC ir teksto kanale) ištrinti kanalus",
    )
    @app_commands.describe(
        minutes="Laikas minutėmis nuo paskutinio aktyvumo (1–20160 min., t. y. iki 14 d.)",
    )
    async def set_timeout(
        self,
        interaction: discord.Interaction,
        minutes: app_commands.Range[int, 1, MAX_TEMP_TIMEOUT_MIN],
    ):
        if not interaction.guild:
            await interaction.response.send_message(
                "Ši komanda veikia tik Discord serveryje.", ephemeral=True
            )
            return

        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                """
                INSERT INTO guild_config (guild_id, temp_timeout_minutes, temp_category_id)
                VALUES (?, ?, NULL)
                ON CONFLICT(guild_id) DO UPDATE SET temp_timeout_minutes = excluded.temp_timeout_minutes
                """,
                (interaction.guild.id, minutes),
            )
            await db.commit()
            embed = await self._build_status_embed(db, interaction.guild)

        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(
        name="perziura",
        description="Parodo dabartinius boto ir laikinų kanalų nustatymus",
    )
    async def view_config(self, interaction: discord.Interaction):
        if not interaction.guild:
            await interaction.response.send_message(
                "Ši komanda veikia tik Discord serveryje.", ephemeral=True
            )
            return

        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                """
                INSERT OR IGNORE INTO guild_config (guild_id, temp_timeout_minutes, temp_category_id)
                VALUES (?, ?, NULL)
                """,
                (interaction.guild.id, DEFAULT_TEMP_TIMEOUT_MIN),
            )
            await db.commit()
            embed = await self._build_status_embed(db, interaction.guild)

        await interaction.response.send_message(embed=embed, ephemeral=True)


class MoodleBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        super().__init__(command_prefix="!", intents=intents)
        self.tree.add_command(MoodleGroup(self))
        self.tree.add_command(create_temp_channels)
        self.tree.add_command(add_temp_members_command)
        self.tree.add_command(extend_temp_channel)
        self.tree.add_command(ConfigGroup(self))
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
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS known_courses (
                    guild_id INTEGER NOT NULL,
                    course_name TEXT NOT NULL,
                    PRIMARY KEY (guild_id, course_name)
                )
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS guild_config (
                    guild_id INTEGER PRIMARY KEY,
                    temp_timeout_minutes INTEGER NOT NULL DEFAULT 30,
                    temp_category_id INTEGER,
                    config_role_id INTEGER,
                    custom_status TEXT
                )
                """
            )
            for col_def in (
                "config_role_id INTEGER",
                "custom_status TEXT",
            ):
                try:
                    await db.execute(f"ALTER TABLE guild_config ADD COLUMN {col_def}")
                except aiosqlite.OperationalError:
                    pass

            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS temp_channels (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    text_channel_id INTEGER NOT NULL,
                    voice_channel_id INTEGER NOT NULL,
                    created_at INTEGER NOT NULL,
                    empty_since INTEGER,
                    custom_timeout_minutes INTEGER,
                    welcome_message_id INTEGER,
                    creator_id INTEGER
                )
                """
            )
            for col_def in (
                "custom_timeout_minutes INTEGER",
                "welcome_message_id INTEGER",
                "creator_id INTEGER",
            ):
                try:
                    await db.execute(f"ALTER TABLE temp_channels ADD COLUMN {col_def}")
                except aiosqlite.OperationalError:
                    pass

            await db.commit()

        await self.tree.sync()
        self.periodic_check.start()
        self.cleanup_temp_channels.start()

    async def on_ready(self):
        logger.info("Prisijungta kaip %s (ID: %s)", self.user, self.user.id)
        self.tree.on_error = self.on_app_command_error
        await self.reconcile_temp_channels_on_startup()
        await self.restore_custom_status()

    async def apply_custom_status(self, status_text: str | None):
        """Nustato arba išvalo boto būsenos tekstą."""
        if not self.is_ready():
            return
        try:
            activity = discord.CustomActivity(name=status_text) if status_text else None
            await self.change_presence(activity=activity)
        except Exception as exc:
            logger.debug("Nepavyko atnaujinti boto statuso: %s", exc)

    async def restore_custom_status(self):
        """Paleidus botą atkuria duomenų bazėje išsaugotą būsenos tekstą."""
        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute(
                """
                SELECT custom_status FROM guild_config
                WHERE custom_status IS NOT NULL AND TRIM(custom_status) != ''
                LIMIT 1
                """
            ) as cursor:
                row = await cursor.fetchone()

        await self.apply_custom_status(row[0] if row else None)

    async def on_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ):
        if isinstance(error, app_commands.CheckFailure):
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "Neturite teisės vykdyti šios komandos.", ephemeral=True
                )
            return

        if isinstance(error, app_commands.TransformerError):
            msg = (
                "Nepavyko atpažinti pasirinkto kanalo arba kategorijos. Įsitikinkite, kad:\n"
                "• Komandą vykdote serveryje, o ne DM;\n"
                "• Botas turi teisę **View Channel** šiame kanale arba kategorijoje."
            )
        else:
            logger.exception("Komandos klaida:", exc_info=error)
            msg = f"Įvyko klaida vykdant komandą: `{error}`"

        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)

    async def on_interaction(self, interaction: discord.Interaction):
        """Apdoroja interaktyvius laikino kanalo komponentus (mygtuką ir žmonių/rolių pasirinkimą)."""
        if (
            interaction.type != discord.InteractionType.component
            or not interaction.guild
            or not interaction.channel_id
        ):
            return

        data = interaction.data or {}
        custom_id = data.get("custom_id")

        if custom_id == "close_temp_channels":
            async with aiosqlite.connect(DB_PATH) as db:
                db.row_factory = aiosqlite.Row
                async with db.execute(
                    "SELECT * FROM temp_channels WHERE text_channel_id = ?",
                    (interaction.channel_id,),
                ) as cursor:
                    row = await cursor.fetchone()

                if not row:
                    await interaction.response.send_message(
                        "Šis kanalas jau pažymėtas kaip uždarytas.", ephemeral=True
                    )
                    return

                await db.execute("DELETE FROM temp_channels WHERE id = ?", (row["id"],))
                await db.commit()

            await interaction.response.send_message(
                "Kanalai uždaromi...", ephemeral=True
            )
            await self.delete_channel_pair(
                interaction.guild,
                row["text_channel_id"],
                row["voice_channel_id"],
                reason=f"Rankiniu būdu uždarė {interaction.user}",
            )

        elif custom_id in ("add_temp_channel_targets", "add_temp_channel_users"):
            selected_ids = [int(v) for v in data.get("values", []) if str(v).isdigit()]
            resolved_roles = (data.get("resolved") or {}).get("roles", {})

            selected_members: list[discord.Member] = []
            selected_roles: list[discord.Role] = []

            for target_id_val in selected_ids:
                role = (
                    interaction.guild.get_role(target_id_val)
                    if str(target_id_val) in resolved_roles or not resolved_roles
                    else None
                )
                if role is not None:
                    if not role.is_default():
                        selected_roles.append(role)
                    continue

                member = interaction.guild.get_member(target_id_val)
                if member is None:
                    try:
                        member = await interaction.guild.fetch_member(target_id_val)
                    except (discord.NotFound, discord.HTTPException):
                        member = None
                if member is not None and not member.bot:
                    selected_members.append(member)

            if not selected_members and not selected_roles:
                await interaction.response.send_message(
                    "Pasirinkite bent vieną serverio narį (ne botą) arba rolę (ne `@everyone`).",
                    ephemeral=True,
                )
                return

            async with aiosqlite.connect(DB_PATH) as db:
                db.row_factory = aiosqlite.Row
                async with db.execute(
                    """
                    SELECT tc.*, COALESCE(tc.custom_timeout_minutes, gc.temp_timeout_minutes, ?) AS timeout_min
                    FROM temp_channels tc
                    LEFT JOIN guild_config gc ON tc.guild_id = gc.guild_id
                    WHERE tc.guild_id = ? AND tc.text_channel_id = ?
                    """,
                    (DEFAULT_TEMP_TIMEOUT_MIN, interaction.guild.id, interaction.channel_id),
                ) as cursor:
                    row = await cursor.fetchone()

            if not row:
                await interaction.response.send_message(
                    "Šis kanalas nėra aktyvus laikinas kanalas.",
                    ephemeral=True,
                )
                return

            tc = interaction.guild.get_channel(row["text_channel_id"])
            vc = interaction.guild.get_channel(row["voice_channel_id"])
            if not isinstance(tc, discord.TextChannel) or not isinstance(vc, discord.VoiceChannel):
                await interaction.response.send_message(
                    "Nepavyko rasti susietų laikinų kanalų.",
                    ephemeral=True,
                )
                return

            await interaction.response.defer(ephemeral=True)

            actors: list[discord.Member] = []
            if isinstance(interaction.user, discord.Member):
                actors.append(interaction.user)

            try:
                all_members, all_roles, newly_added_members, newly_added_roles = (
                    await grant_temp_channel_access(
                        guild=interaction.guild,
                        text_channel=tc,
                        voice_channel=vc,
                        new_members=[*actors, *selected_members],
                        new_roles=selected_roles,
                        creator_id=row["creator_id"],
                    )
                )
            except discord.Forbidden:
                await interaction.followup.send(
                    "Neturiu teisės keisti kanalo leidimų. Suteikite botui **Manage Channels** ir **Manage Roles** teises.",
                    ephemeral=True,
                )
                return
            except Exception as exc:
                await interaction.followup.send(
                    f"Nepavyko atnaujinti kanalo prieigos: `{exc}`",
                    ephemeral=True,
                )
                return

            creator_obj = (
                interaction.guild.get_member(row["creator_id"])
                if row["creator_id"]
                else None
            )
            creator_mention = creator_obj.mention if creator_obj else "sukurtas kanalas"

            if interaction.message is not None:
                try:
                    updated_embed = build_temp_workspace_embed(
                        title=row["name"],
                        creator_mention=creator_mention,
                        voice_channel_id=vc.id,
                        timeout_min=row["timeout_min"],
                        allowed_members=all_members,
                        allowed_roles=all_roles,
                        is_private=True,
                    )
                    await interaction.message.edit(
                        embed=updated_embed,
                        view=build_temp_workspace_view(),
                    )
                except Exception:
                    pass

            if newly_added_members or newly_added_roles:
                added_mentions = format_targets_list(
                    newly_added_members, newly_added_roles
                )
                notice_embed = discord.Embed(
                    description=f"👥 {interaction.user.mention} suteikė prieigą prie šių kanalų: {added_mentions}",
                    color=discord.Color.blurple(),
                )
                await tc.send(embed=notice_embed)
                await interaction.followup.send(
                    f"Pridėti: {added_mentions}",
                    ephemeral=True,
                )
            else:
                await interaction.followup.send(
                    "Pasirinkti žmonės ar rolės jau turi prieigą prie šio kanalo.",
                    ephemeral=True,
                )

    async def on_message(self, message: discord.Message):
        """Atnaujina laikino kanalo neaktyvumo laikmatį parašius žinutę teksto kanale."""
        if (
            message.guild is not None
            and not message.author.bot
            and not message.is_system()
        ):
            now_ts = int(datetime.now(LOCAL_TZ).timestamp())
            async with aiosqlite.connect(DB_PATH) as db:
                db.row_factory = aiosqlite.Row
                async with db.execute(
                    """
                    SELECT id, voice_channel_id
                    FROM temp_channels
                    WHERE guild_id = ? AND text_channel_id = ?
                    """,
                    (message.guild.id, message.channel.id),
                ) as cursor:
                    row = await cursor.fetchone()

                if row is not None:
                    vc = message.guild.get_channel(row["voice_channel_id"])
                    has_humans = isinstance(vc, discord.VoiceChannel) and any(
                        not m.bot for m in vc.members
                    )
                    new_empty_since = None if has_humans else now_ts
                    await db.execute(
                        "UPDATE temp_channels SET empty_since = ? WHERE id = ?",
                        (new_empty_since, row["id"]),
                    )
                    await db.commit()

        await self.process_commands(message)

    async def reconcile_temp_channels_on_startup(self):
        """Po boto perkrovimo sutikrina esamus laikinus balso kanalus su dalyviais."""
        now_ts = int(datetime.now(LOCAL_TZ).timestamp())
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM temp_channels") as cursor:
                rows = await cursor.fetchall()

            for row in rows:
                guild = self.get_guild(row["guild_id"])
                if not guild:
                    continue
                vc = guild.get_channel(row["voice_channel_id"])
                if not isinstance(vc, discord.VoiceChannel):
                    await db.execute("DELETE FROM temp_channels WHERE id = ?", (row["id"],))
                    continue

                human_count = sum(1 for m in vc.members if not m.bot)
                if human_count > 0:
                    await db.execute(
                        "UPDATE temp_channels SET empty_since = NULL WHERE id = ?",
                        (row["id"],),
                    )
                elif row["empty_since"] is None:
                    await db.execute(
                        "UPDATE temp_channels SET empty_since = ? WHERE id = ?",
                        (now_ts, row["id"]),
                    )
            await db.commit()

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ):
        """Atnaujina tuščio kanalo laikmatį dalyviams prisijungus arba išėjus."""
        if member.bot or before.channel == after.channel:
            return

        affected_channels = [ch for ch in (before.channel, after.channel) if ch is not None]
        now_ts = int(datetime.now(LOCAL_TZ).timestamp())

        async with aiosqlite.connect(DB_PATH) as db:
            for vc in affected_channels:
                human_count = sum(1 for m in vc.members if not m.bot)
                if human_count > 0:
                    await db.execute(
                        "UPDATE temp_channels SET empty_since = NULL WHERE voice_channel_id = ?",
                        (vc.id,),
                    )
                else:
                    await db.execute(
                        """
                        UPDATE temp_channels
                        SET empty_since = COALESCE(empty_since, ?)
                        WHERE voice_channel_id = ?
                        """,
                        (now_ts, vc.id),
                    )
            await db.commit()

    async def delete_channel_pair(
        self,
        guild: discord.Guild,
        text_channel_id: int,
        voice_channel_id: int,
        reason: str,
    ):
        for ch_id in (voice_channel_id, text_channel_id):
            ch = guild.get_channel(ch_id)
            if ch is not None:
                try:
                    await ch.delete(reason=reason)
                except discord.NotFound:
                    pass
                except discord.Forbidden:
                    logger.warning("Trūksta teisių ištrinti kanalą %s", ch_id)
                except Exception as exc:
                    logger.error("Klaida trinant kanalą %s: %s", ch_id, exc)

    @tasks.loop(minutes=1)
    async def cleanup_temp_channels(self):
        """Kas minutę tikrina, kurių laikinų kanalų neaktyvumo laikas baigėsi."""
        now_ts = int(datetime.now(LOCAL_TZ).timestamp())
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT tc.*, COALESCE(tc.custom_timeout_minutes, gc.temp_timeout_minutes, ?) AS timeout_min
                FROM temp_channels tc
                LEFT JOIN guild_config gc ON tc.guild_id = gc.guild_id
                """,
                (DEFAULT_TEMP_TIMEOUT_MIN,),
            ) as cursor:
                rows = await cursor.fetchall()

            for row in rows:
                guild = self.get_guild(row["guild_id"])
                if not guild:
                    continue

                vc = guild.get_channel(row["voice_channel_id"])
                tc = guild.get_channel(row["text_channel_id"])

                if vc is None and tc is None:
                    await db.execute("DELETE FROM temp_channels WHERE id = ?", (row["id"],))
                    await db.commit()
                    continue

                if not isinstance(vc, discord.VoiceChannel):
                    await db.execute("DELETE FROM temp_channels WHERE id = ?", (row["id"],))
                    await db.commit()
                    await self.delete_channel_pair(
                        guild,
                        row["text_channel_id"],
                        row["voice_channel_id"],
                        reason="Susijęs laikinas balso kanalas jau nebeegzistuoja",
                    )
                    continue

                human_count = sum(1 for m in vc.members if not m.bot)
                if human_count > 0:
                    if row["empty_since"] is not None:
                        await db.execute(
                            "UPDATE temp_channels SET empty_since = NULL WHERE id = ?",
                            (row["id"],),
                        )
                        await db.commit()
                    continue

                empty_since = row["empty_since"]
                if empty_since is None:
                    await db.execute(
                        "UPDATE temp_channels SET empty_since = ? WHERE id = ?",
                        (now_ts, row["id"]),
                    )
                    await db.commit()
                    continue

                if now_ts - empty_since >= row["timeout_min"] * 60:
                    await db.execute("DELETE FROM temp_channels WHERE id = ?", (row["id"],))
                    await db.commit()
                    await self.delete_channel_pair(
                        guild,
                        row["text_channel_id"],
                        row["voice_channel_id"],
                        reason=f"Laikinas kanalas neaktyvus ilgiau nei {row['timeout_min']} min.",
                    )

    @cleanup_temp_channels.before_loop
    async def before_cleanup_temp_channels(self):
        await self.wait_until_ready()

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
                        await save_known_courses(feed["guild_id"], events)
                    except Exception as exc:
                        logger.error("Klaida tikrinant feed %s: %s", feed["id"], exc)
                        continue

                    for ev in events:
                        seconds_left = (ev["deadline"] - now).total_seconds()
                        if seconds_left <= 0:
                            continue

                        days_left_ceil = math.ceil(seconds_left / 86400)
                        deadline_ts = int(ev["deadline"].timestamp())

                        triggered = [t for t in thresholds if days_left_ceil <= t]
                        if not triggered:
                            continue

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
