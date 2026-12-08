import asyncio
import base64
from collections import deque
import hashlib
import hmac
import html
import io
import json
import logging
from logging.handlers import RotatingFileHandler
import math
import os
import re
import secrets
import sys
from datetime import datetime, timedelta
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
TIMETABLE_SECRET_KEY = os.getenv("TIMETABLE_SECRET_KEY", "")
DB_PATH = os.getenv("DB_PATH", "/app/data/moodle_bot.db")
LOG_FILE_PATH = os.getenv(
    "LOG_FILE_PATH", os.path.join(os.path.dirname(DB_PATH) or ".", "bot.log")
)
LOG_LEVEL_NAME = os.getenv("LOG_LEVEL", "INFO").upper()
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL_MINUTES", "30"))
DEFAULT_TEMP_TIMEOUT_MIN = 30
MAX_TEMP_TIMEOUT_MIN = 14 * 24 * 60  # 14 dienų (20160 min.)
LOCAL_TZ = ZoneInfo(os.getenv("TZ", "Europe/Vilnius"))
KTU_TIMETABLE_URL_TEMPLATE = "https://uais.cr.ktu.lt/ktuis/tv_rprt2.ical1?p={code}&t=basic.ics"


class TzFormatter(logging.Formatter):
    """Žurnalo formatuotojas, naudojantis nurodytą lokalią laiko juostą."""

    def formatTime(self, record, datefmt=None):
        dt = datetime.fromtimestamp(record.created, tz=LOCAL_TZ)
        if datefmt:
            return dt.strftime(datefmt)
        return dt.strftime("%Y-%m-%d %H:%M:%S")


class MemoryLogHandler(logging.Handler):
    """Laiko paskutinius N žurnalo įrašų atmintyje komandai /config logs."""

    def __init__(self, maxlen: int = 500):
        super().__init__(level=logging.DEBUG)
        self.records: deque[tuple[int, str]] = deque(maxlen=maxlen)

    def emit(self, record: logging.LogRecord):
        try:
            msg = self.format(record)
            self.records.append((record.levelno, msg))
        except Exception:
            self.handleError(record)

    def get_logs(self, limit: int = 25, min_level: int = logging.DEBUG) -> list[str]:
        filtered = [msg for lvl, msg in self.records if lvl >= min_level]
        return filtered[-limit:]


LOG_FORMAT = "%(asctime)s [%(levelname)-7s] [%(name)s] %(message)s"
log_formatter = TzFormatter(LOG_FORMAT)

console_level = getattr(logging, LOG_LEVEL_NAME, logging.INFO)
console_handler = logging.StreamHandler(sys.stdout)
console_handler.setLevel(console_level)
console_handler.setFormatter(log_formatter)

memory_log_handler = MemoryLogHandler(maxlen=500)
memory_log_handler.setFormatter(log_formatter)

logger = logging.getLogger("moodle-bot")
logger.setLevel(logging.DEBUG)
logger.propagate = False
logger.addHandler(console_handler)
logger.addHandler(memory_log_handler)

discord_logger = logging.getLogger("discord")
discord_logger.setLevel(logging.WARNING)
discord_logger.addHandler(console_handler)
discord_logger.addHandler(memory_log_handler)


def setup_file_logging():
    """Įjungia įrašymą į besisukantį žurnalo failą diske."""
    try:
        log_dir = os.path.dirname(LOG_FILE_PATH)
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)

        if os.path.exists(LOG_FILE_PATH) and not memory_log_handler.records:
            with open(LOG_FILE_PATH, "r", encoding="utf-8", errors="replace") as f:
                tail_lines = deque(f, maxlen=300)
            for line in tail_lines:
                clean_line = line.rstrip("\r\n")
                if not clean_line:
                    continue
                lvl = logging.INFO
                if "[ERROR" in clean_line or "[CRITICAL" in clean_line:
                    lvl = logging.ERROR
                elif "[WARNING" in clean_line:
                    lvl = logging.WARNING
                elif "[DEBUG" in clean_line:
                    lvl = logging.DEBUG
                memory_log_handler.records.append((lvl, clean_line))

        file_handler = RotatingFileHandler(
            LOG_FILE_PATH,
            maxBytes=2 * 1024 * 1024,  # 2 MB
            backupCount=3,
            encoding="utf-8",
        )
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(log_formatter)
        logger.addHandler(file_handler)
        discord_logger.addHandler(file_handler)
    except Exception as exc:
        logger.warning("Nepavyko sukonfigūruoti failinio žurnalo (%s): %s", LOG_FILE_PATH, exc)


def _get_cipher_key() -> bytes:
    """Išveda 32 baitų šifravimo raktą iš TIMETABLE_SECRET_KEY arba DISCORD_TOKEN."""
    seed = (TIMETABLE_SECRET_KEY or DISCORD_TOKEN or "fallback-local-key").encode("utf-8")
    return hashlib.sha256(b"ktu-student-code-encryption-v1:" + seed).digest()


def encrypt_student_code(plain_code: str) -> str:
    """Užšifruoja studento kodą su atsitiktiniu nonce ir HMAC-SHA256 autentifikacija."""
    key = _get_cipher_key()
    enc_key = hmac.new(key, b"enc", hashlib.sha256).digest()
    mac_key = hmac.new(key, b"mac", hashlib.sha256).digest()

    nonce = secrets.token_bytes(16)
    plaintext = plain_code.encode("utf-8")

    keystream = bytearray()
    counter = 0
    while len(keystream) < len(plaintext):
        block = hmac.new(enc_key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        keystream.extend(block)
        counter += 1

    ciphertext = bytes(a ^ b for a, b in zip(plaintext, keystream[: len(plaintext)]))
    tag = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(nonce + tag + ciphertext).decode("ascii")


def decrypt_student_code(token: str) -> str:
    """Dešifruoja studento kodą operatyviojoje atmintyje."""
    key = _get_cipher_key()
    enc_key = hmac.new(key, b"enc", hashlib.sha256).digest()
    mac_key = hmac.new(key, b"mac", hashlib.sha256).digest()

    raw = base64.urlsafe_b64decode(token.encode("ascii"))
    if len(raw) < 48:
        raise ValueError("Pažeistas užšifruoto studento kodo formatas.")

    nonce = raw[:16]
    tag = raw[16:48]
    ciphertext = raw[48:]

    expected_tag = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected_tag):
        raise ValueError("Nepavyko patikrinti užšifruoto studento kodo parašo.")

    keystream = bytearray()
    counter = 0
    while len(keystream) < len(ciphertext):
        block = hmac.new(enc_key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        keystream.extend(block)
        counter += 1

    plaintext = bytes(a ^ b for a, b in zip(ciphertext, keystream[: len(ciphertext)]))
    return plaintext.decode("utf-8")


def extract_ktu_student_code(raw_input: str) -> str | None:
    """
    Iš vartotojo įvesties (studento kodo pvz. 'F9691' arba pilnos KTU AIS nuorodos)
    ištraukia ir patikrina studento kodą.
    """
    text = raw_input.strip()
    if not text:
        return None

    if "://" in text or "tv_rprt2" in text or "p=" in text:
        parsed = urlparse(text if "://" in text else f"https://{text.lstrip('/')}")
        qs = parse_qs(parsed.query)
        p_vals = qs.get("p")
        if p_vals and p_vals[0].strip():
            text = p_vals[0].strip()
        else:
            return None

    if re.fullmatch(r"[A-Za-z0-9_-]{3,24}", text):
        return text
    return None


def fmt_guild(guild: discord.Guild | None, guild_id: int | None = None) -> str:
    """Suformatuoja serverio identifikatorių žurnalo įrašams."""
    if guild is not None:
        return f"{guild.name} ({guild.id})"
    if guild_id is not None:
        return f"guild:{guild_id}"
    return "DM"


def mask_url(url: str) -> str:
    """Paslepia authtoken ir studento kodo (p) parametrus rodant nuorodą žurnaluose."""
    masked = re.sub(r"(authtoken=)[^&]+", r"\1***", url)
    masked = re.sub(r"([?&]p=)[^&]+", r"\1***", masked)
    return masked


def redact_secret(text: str, secret: str | None) -> str:
    """Pašalina studento kodą iš klaidos pranešimų prieš įrašant į žurnalą ar rodant vartotojui."""
    result = mask_url(text)
    if secret:
        result = result.replace(secret, "***")
    return result


def clean_ics_description(raw: str) -> str:
    """Išvalo HTML žymes ir perteklinius tarpus iš aprašymo."""
    if not raw:
        return ""
    text = html.unescape(raw)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</p\s*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    lines = [line.strip() for line in text.splitlines()]
    cleaned = "\n".join(line for line in lines if line)
    return cleaned.strip()


KTU_BUILDING_ROMAN_MAP = {
    "pirmieji": "I",
    "antrieji": "II",
    "tretieji": "III",
    "ketvirtieji": "IV",
    "penktieji": "V",
    "šeštieji": "VI",
    "septintieji": "VII",
    "aštuntieji": "VIII",
    "devintieji": "IX",
    "dešimtieji": "X",
    "vienuoliktieji": "XI",
    "dvyliktieji": "XII",
    "tryliktieji": "XIII",
    "keturioliktieji": "XIV",
    "penkioliktieji": "XV",
    "šešioliktieji": "XVI",
    "septynioliktieji": "XVII",
    "aštuonioliktieji": "XVIII",
    "devynioliktieji": "XIX",
    "dvidešimtieji": "XX",
}


def _int_to_roman(num: int) -> str:
    vals = [
        (1000, "M"), (900, "CM"), (500, "D"), (400, "CD"),
        (100, "C"), (90, "XC"), (50, "L"), (40, "XL"),
        (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I"),
    ]
    out = []
    for v, sym in vals:
        while num >= v:
            out.append(sym)
            num -= v
    return "".join(out)


def format_ktu_location(raw_location: str) -> str:
    """
    Suformatuoja KTU AIS vietą į '{rumai} r. - {auditorija} aud.', pvz. 'XI r. - 102 aud.'.
    """
    if not raw_location or not raw_location.strip():
        return "Vieta nenurodyta"

    cleaned = raw_location.replace("\\;", ";").replace("\\,", ",").strip()
    parts = [p.strip() for p in cleaned.split(";") if p.strip()]
    first_part = parts[0] if parts else cleaned

    room_match = re.sub(
        r"^(?:amfiteatrinė\s+auditorija|auditorija|kompiuterių\s+klasė|laboratorija|seminarų\s+kambarys|kabinetas|aud\.?)\s*",
        "",
        first_part,
        flags=re.IGNORECASE,
    ).strip()

    building_roman: str | None = None
    word_match = re.search(r"\b([a-ząčęėįšųūž]+)\s+rūmai\b", cleaned, flags=re.IGNORECASE)
    if word_match:
        word_lower = word_match.group(1).lower()
        if word_lower in KTU_BUILDING_ROMAN_MAP:
            building_roman = KTU_BUILDING_ROMAN_MAP[word_lower]
        elif re.fullmatch(r"[ivx]+", word_lower):
            building_roman = word_lower.upper()

    if building_roman is None:
        num_match = re.search(r"\b(\d+)\s*(?:-?\s*ieji)?\s+rūmai\b", cleaned, flags=re.IGNORECASE)
        if num_match:
            val = int(num_match.group(1))
            if 1 <= val <= 50:
                building_roman = _int_to_roman(val)

    if building_roman and room_match:
        return f"{building_roman} r. - {room_match} aud."
    if room_match and room_match != first_part:
        return f"{room_match} aud."
    if building_roman:
        return f"{building_roman} r."
    return first_part


def parse_ktu_description(raw_desc: str) -> tuple[str, str]:
    """
    Iš KTU AIS DESCRIPTION lauko grąžina (užsiėmimo_rūšis, dėstytojas).
    Pvz.: ('Teorinės paskaitos', 'EIDUKYNAS Darius')
    """
    cleaned = clean_ics_description(raw_desc).replace("\\;", ";").replace("\\,", ",")
    if not cleaned:
        return "Užsiėmimas", ""

    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    activity_type = lines[0]
    teachers: list[str] = []

    collect_next = False
    for line in lines[1:]:
        if line.lower().startswith("dėstytojas"):
            after_colon = line.split(":", 1)[1].strip() if ":" in line else ""
            if after_colon:
                teachers.append(after_colon)
                collect_next = False
            else:
                collect_next = True
        elif collect_next:
            teachers.append(line)
            collect_next = False

    teacher_str = "; ".join(t.strip(" ;,") for t in teachers if t.strip(" ;,"))
    teacher_str = re.sub(r"\s*;\s*", ", ", teacher_str)
    return activity_type, teacher_str


def get_activity_badge(activity_type: str) -> str:
    """Grąžina vizualų indikatorių pagal KTU užsiėmimo rūšį."""
    lowered = activity_type.lower()
    if "pagrindinis galutinis atsiskaitymas" in lowered:
        return "🟡"
    if "teorin" in lowered:
        return "🔴"
    if "pratyb" in lowered:
        return "🔵"
    if "laboratorin" in lowered:
        return "🟢"
    return "📘"


def parse_days_list(raw: str) -> list[int]:
    """Iš teksto '7, 3, 1' grąžina surikiuotą unikalių dienų sąrašą [7, 3, 1]."""
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    days = sorted({int(p) for p in parts if p.isdigit() and int(p) >= 0}, reverse=True)
    return days


def parse_hhmm(raw: str) -> str | None:
    """Patikrina ir normalizuoja laiką į 'HH:MM' formatą (pvz. '7:30' -> '07:30')."""
    match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", raw.strip())
    if not match:
        return None
    return f"{int(match.group(1)):02d}:{int(match.group(2)):02d}"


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
    masked = mask_url(url)
    logger.debug("Atsisiunčiamas Moodle .ics: %s", masked)
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url) as resp:
            logger.debug("Moodle HTTP atsakas (%s): status=%s", masked, resp.status)
            resp.raise_for_status()
            raw_bytes = await resp.read()

    cal = Calendar.from_ical(raw_bytes)
    events = []

    for component in cal.walk():
        if component.name != "VEVENT":
            continue

        uid = str(component.get("uid", "")).strip()
        summary = str(component.get("summary", "Be pavadinimo")).strip()
        raw_description = str(component.get("description", "")).strip()
        description = clean_ics_description(raw_description)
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
    logger.debug("Išanalizuota %d VEVENT įrašų iš %s", len(events), masked)
    return events


async def fetch_and_parse_ktu_timetable(student_code: str) -> list[dict]:
    """Atsisiunčia asmeninį KTU AIS tvarkaraštį užslaptinant studento kodą žurnaluose."""
    url = KTU_TIMETABLE_URL_TEMPLATE.format(code=student_code)
    masked = mask_url(url)
    logger.debug("Atsisiunčiamas asmeninis KTU tvarkaraštis: %s", masked)

    timeout = aiohttp.ClientTimeout(total=20)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as resp:
                logger.debug("KTU AIS HTTP atsakas (%s): status=%s", masked, resp.status)
                resp.raise_for_status()
                raw_bytes = await resp.read()
    except Exception as exc:
        raise RuntimeError(redact_secret(str(exc), student_code)) from None

    try:
        cal = Calendar.from_ical(raw_bytes)
    except Exception as exc:
        raise RuntimeError(
            f"Neteisingas kalendoriaus formatas: {redact_secret(str(exc), student_code)}"
        ) from None

    events: list[dict] = []
    for component in cal.walk():
        if component.name != "VEVENT":
            continue

        uid = str(component.get("uid", "")).strip()
        summary = str(component.get("summary", "Be pavadinimo")).strip()
        raw_description = str(component.get("description", "")).strip()
        raw_location = str(component.get("location", "")).strip()

        start_dt = parse_ics_datetime(component.get("dtstart"))
        end_dt = parse_ics_datetime(component.get("dtend")) or start_dt
        if not uid or not start_dt:
            continue

        activity_type, teacher = parse_ktu_description(raw_description)
        location_fmt = format_ktu_location(raw_location)
        is_final_exam = "pagrindinis galutinis atsiskaitymas" in activity_type.lower()

        events.append(
            {
                "uid": uid,
                "summary": summary,
                "activity_type": activity_type,
                "teacher": teacher,
                "location": location_fmt,
                "start": start_dt,
                "end": end_dt,
                "is_final_exam": is_final_exam,
            }
        )

    events.sort(key=lambda e: e["start"])
    logger.debug("Išanalizuota %d KTU tvarkaraščio įrašų (%s)", len(events), masked)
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


class LinkTimetableModal(discord.ui.Modal, title="Link Personal KTU Timetable"):
    student_input = discord.ui.TextInput(
        label="KTU Student Code or Full .ics URL",
        style=discord.TextStyle.short,
        placeholder="e.g., F9691 or https://uais.cr.ktu.lt/ktuis/tv_rprt2.ical1?p=...",
        required=True,
        max_length=300,
    )

    async def on_submit(self, interaction: discord.Interaction):
        extracted_code = extract_ktu_student_code(self.student_input.value)
        if not extracted_code:
            await interaction.response.send_message(
                "Invalid student code or KTU timetable URL. Enter your student code (e.g. `F9691`) "
                "or paste the full `tv_rprt2.ical1?p=...` URL.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)

        try:
            events = await fetch_and_parse_ktu_timetable(extracted_code)
        except Exception as exc:
            logger.warning(
                "Naudotojui %s (%s) nepavyko nuskaityti KTU tvarkaraščio: %s",
                interaction.user,
                interaction.user.id,
                redact_secret(str(exc), extracted_code),
            )
            await interaction.followup.send(
                f"Failed to fetch your KTU timetable: `{redact_secret(str(exc), extracted_code)}`",
                ephemeral=True,
            )
            return

        encrypted_code = encrypt_student_code(extracted_code)
        now = datetime.now(LOCAL_TZ)
        upcoming_exams = [
            ev for ev in events if ev["is_final_exam"] and ev["start"] > now
        ]

        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                """
                INSERT INTO user_schedules (user_id, encrypted_code, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    encrypted_code = excluded.encrypted_code,
                    updated_at = excluded.updated_at
                """,
                (interaction.user.id, encrypted_code, int(now.timestamp())),
            )
            for ex in upcoming_exams:
                await db.execute(
                    """
                    INSERT OR REPLACE INTO user_exam_snapshots
                    (user_id, event_uid, summary, start_ts, location_fmt)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        interaction.user.id,
                        ex["uid"],
                        ex["summary"],
                        int(ex["start"].timestamp()),
                        ex["location"],
                    ),
                )
            await db.commit()

        logger.info(
            "Naudotojas %s (%s) susiejo asmeninį KTU tvarkaraštį (įvykių: %d, egzaminų: %d, kodas užšifruotas)",
            interaction.user,
            interaction.user.id,
            len(events),
            len(upcoming_exams),
        )

        await interaction.followup.send(
            "Your KTU timetable has been encrypted and linked.\n"
            f"• **Total events found:** {len(events)}\n"
            f"• **Upcoming final exams (`Pagrindinis galutinis atsiskaitymas`):** {len(upcoming_exams)}\n"
            "• Use `/schedule daily` to configure daily DM lecture summaries.\n"
            "• Use `/schedule exams` to configure final exam reminders.",
            ephemeral=True,
        )


def build_daily_schedule_embed(
    target_date,
    day_events: list[dict],
    is_tomorrow: bool,
    now: datetime,
) -> discord.Embed:
    """Sukuria dienos paskaitų santraukos Embed kortelę."""
    weekdays_lt = [
        "Pirmadienis",
        "Antradienis",
        "Trečiadienis",
        "Ketvirtadienis",
        "Penktadienis",
        "Šeštadienis",
        "Sekmadienis",
    ]
    day_name = weekdays_lt[target_date.weekday()]
    label = "Rytojaus tvarkaraštis" if is_tomorrow else "Šiandienos tvarkaraštis"
    date_str = f"{target_date.strftime('%Y-%m-%d')} ({day_name})"

    if not day_events:
        embed = discord.Embed(
            title=f"{label} • {date_str}",
            description="Šią dieną suplanuotų paskaitų ar atsiskaitymų nėra.",
            color=discord.Color.green(),
            timestamp=now,
        )
        embed.set_footer(text="KTU AIS asmeninis tvarkaraštis")
        return embed

    has_exam = any(ev["is_final_exam"] for ev in day_events)
    embed = discord.Embed(
        title=f"{label} • {date_str}",
        color=discord.Color.gold() if has_exam else discord.Color.blurple(),
        timestamp=now,
    )

    lines: list[str] = []
    prev_end: datetime | None = None

    for ev in day_events:
        if prev_end is not None:
            gap_min = int((ev["start"] - prev_end).total_seconds() // 60)
            if gap_min > 30:
                lines.append(f"⏳ *Laisvas tarpas: {format_duration_lt(gap_min)}*\n")

        start_str = ev["start"].strftime("%H:%M")
        end_str = ev["end"].strftime("%H:%M")
        badge = get_activity_badge(ev["activity_type"])

        block = [
            f"{badge} **{start_str}–{end_str}** | **{ev['summary']}**",
            f"↳ *{ev['activity_type']}* • **{ev['location']}**",
        ]
        if ev["teacher"]:
            block.append(f"↳ Dėst. {ev['teacher']}")

        lines.append("\n".join(block) + "\n")
        prev_end = ev["end"]

    embed.description = "\n".join(lines)[:4000]
    embed.set_footer(text=f"Iš viso užsiėmimų: {len(day_events)} • KTU AIS")
    return embed


def build_final_exams_embed(exams: list[dict], now: datetime) -> discord.Embed:
    """Sukuria pagrindinių galutinių atsiskaitymų sąrašo kortelę."""
    if not exams:
        embed = discord.Embed(
            title="Pagrindiniai galutiniai atsiskaitymai",
            description="Artėjančių pagrindinių galutinių atsiskaitymų tvarkaraštyje nerasta.",
            color=discord.Color.green(),
            timestamp=now,
        )
        return embed

    embed = discord.Embed(
        title="Pagrindiniai galutiniai atsiskaitymai",
        color=discord.Color.gold(),
        timestamp=now,
    )

    prev_exam_date = None
    for idx, ex in enumerate(exams[:10], start=1):
        start_ts = int(ex["start"].timestamp())
        end_str = ex["end"].strftime("%H:%M")
        gap_note = ""
        if prev_exam_date is not None:
            diff_days = (ex["start"].date() - prev_exam_date).days
            gap_note = f"\n*(Tarpas po ankstesnio egzamino: {diff_days} d.)*"

        val_lines = [
            f"Data: <t:{start_ts}:F> – **{end_str}** (<t:{start_ts}:R>)",
            f"Vieta: **{ex['location']}**",
        ]
        if ex["teacher"]:
            val_lines.append(f"Dėst.: {ex['teacher']}")
        if gap_note:
            val_lines.append(gap_note.strip())

        embed.add_field(
            name=f"{idx}. {ex['summary']}"[:256],
            value="\n".join(val_lines)[:1024],
            inline=False,
        )
        prev_exam_date = ex["start"].date()

    embed.set_footer(text=f"Iš viso artėjančių egzaminų: {len(exams)} • KTU AIS")
    return embed


class ScheduleGroup(app_commands.Group):
    def __init__(self, bot: "MoodleBot"):
        super().__init__(
            name="schedule",
            description="Personal KTU timetable & DM exam reminders",
        )
        self.bot = bot

    @app_commands.command(
        name="link",
        description="Link or update your personal KTU AIS timetable (student code is encrypted)",
    )
    async def link_schedule(self, interaction: discord.Interaction):
        await interaction.response.send_modal(LinkTimetableModal())

    @app_commands.command(
        name="daily",
        description="Configure daily DM lecture summary",
    )
    @app_commands.describe(
        enabled="Enable or disable daily DM lecture summary",
        time="Delivery time in HH:MM 24h format (e.g., 07:30 or 20:30)",
        day="Send summary for today's or tomorrow's classes",
        skip_empty="Do not send a DM on days with no classes",
    )
    @app_commands.choices(
        day=[
            app_commands.Choice(name="Today's classes (today)", value="today"),
            app_commands.Choice(name="Tomorrow's classes (tomorrow)", value="tomorrow"),
        ]
    )
    async def configure_daily(
        self,
        interaction: discord.Interaction,
        enabled: bool,
        time: str = "07:30",
        day: str = "today",
        skip_empty: bool = True,
    ):
        normalized_time = parse_hhmm(time)
        if not normalized_time:
            await interaction.response.send_message(
                "Invalid time format. Use 24-hour `HH:MM`, e.g., `07:30` or `20:30`.",
                ephemeral=True,
            )
            return

        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT user_id FROM user_schedules WHERE user_id = ?",
                (interaction.user.id,),
            ) as cursor:
                row = await cursor.fetchone()

            if not row:
                await interaction.response.send_message(
                    "Link your KTU timetable first using `/schedule link`.",
                    ephemeral=True,
                )
                return

            await db.execute(
                """
                UPDATE user_schedules
                SET daily_enabled = ?, daily_time = ?, daily_target = ?, skip_empty_days = ?, last_daily_sent_date = NULL
                WHERE user_id = ?
                """,
                (
                    1 if enabled else 0,
                    normalized_time,
                    day,
                    1 if skip_empty else 0,
                    interaction.user.id,
                ),
            )
            await db.commit()

        logger.info(
            "Naudotojas %s (%s) atnaujino /schedule daily (enabled=%s, time=%s, day=%s, skip_empty=%s)",
            interaction.user,
            interaction.user.id,
            enabled,
            normalized_time,
            day,
            skip_empty,
        )

        status_text = "Enabled" if enabled else "Disabled"
        target_label = "Today's classes" if day == "today" else "Tomorrow's classes"
        await interaction.response.send_message(
            f"Daily DM summary updated:\n"
            f"• **Status:** {status_text}\n"
            f"• **Time:** `{normalized_time}` ({LOCAL_TZ.key})\n"
            f"• **Schedule:** {target_label}\n"
            f"• **Skip free days:** {'Yes' if skip_empty else 'No'}",
            ephemeral=True,
        )

    @app_commands.command(
        name="exams",
        description="Configure DM alerts for 'Pagrindinis galutinis atsiskaitymas'",
    )
    @app_commands.describe(
        enabled="Enable or disable final exam DM reminders",
        days_before="Days before exam to notify (comma-separated, e.g., 14, 7, 3, 1)",
        hours_before="Extra reminder N hours before exam starts (0 to disable, e.g., 2)",
        track_changes="Notify immediately if exam room or date/time changes",
    )
    async def configure_exams(
        self,
        interaction: discord.Interaction,
        enabled: bool = True,
        days_before: str = "14, 7, 3, 1",
        hours_before: app_commands.Range[int, 0, 48] = 2,
        track_changes: bool = True,
    ):
        parsed_days = parse_days_list(days_before)
        if not parsed_days:
            await interaction.response.send_message(
                "Invalid `days_before` format. Use positive numbers, e.g., `14, 7, 3, 1`.",
                ephemeral=True,
            )
            return

        days_str = ",".join(str(d) for d in parsed_days)

        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT user_id FROM user_schedules WHERE user_id = ?",
                (interaction.user.id,),
            ) as cursor:
                row = await cursor.fetchone()

            if not row:
                await interaction.response.send_message(
                    "Link your KTU timetable first using `/schedule link`.",
                    ephemeral=True,
                )
                return

            await db.execute(
                """
                UPDATE user_schedules
                SET exam_enabled = ?, exam_alert_days = ?, exam_hours_before = ?, track_exam_changes = ?
                WHERE user_id = ?
                """,
                (
                    1 if enabled else 0,
                    days_str,
                    hours_before,
                    1 if track_changes else 0,
                    interaction.user.id,
                ),
            )
            await db.commit()

        logger.info(
            "Naudotojas %s (%s) atnaujino /schedule exams (enabled=%s, days=%s, hours=%d, track_changes=%s)",
            interaction.user,
            interaction.user.id,
            enabled,
            days_str,
            hours_before,
            track_changes,
        )

        days_label = ", ".join(f"{d} d." for d in parsed_days)
        hours_label = f"{hours_before} h before start" if hours_before > 0 else "Disabled"
        await interaction.response.send_message(
            f"Final exam (`Pagrindinis galutinis atsiskaitymas`) alerts updated:\n"
            f"• **Status:** {'Enabled' if enabled else 'Disabled'}\n"
            f"• **Days before:** `{days_label}`\n"
            f"• **Exam-day alert:** {hours_label}\n"
            f"• **Room/time change alerts:** {'Enabled' if track_changes else 'Disabled'}",
            ephemeral=True,
        )

    @app_commands.command(
        name="view",
        description="View your classes or final exams right now (replaces previous DM message)",
    )
    @app_commands.describe(day="Select which schedule view to display")
    @app_commands.choices(
        day=[
            app_commands.Choice(name="Today", value="today"),
            app_commands.Choice(name="Tomorrow", value="tomorrow"),
            app_commands.Choice(name="Final exams (session)", value="exams"),
        ]
    )
    async def view_schedule(self, interaction: discord.Interaction, day: str = "today"):
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT encrypted_code FROM user_schedules WHERE user_id = ?",
                (interaction.user.id,),
            ) as cursor:
                row = await cursor.fetchone()

        if not row:
            await interaction.response.send_message(
                "Link your KTU timetable first using `/schedule link`.",
                ephemeral=True,
            )
            return

        in_dm = interaction.guild is None
        await interaction.response.defer(ephemeral=not in_dm)

        try:
            student_code = decrypt_student_code(row["encrypted_code"])
            events = await fetch_and_parse_ktu_timetable(student_code)
        except Exception as exc:
            await interaction.followup.send(
                f"Failed to fetch your timetable: `{exc}`",
                ephemeral=True,
            )
            return

        now = datetime.now(LOCAL_TZ)
        if day == "exams":
            upcoming_exams = [
                ev for ev in events if ev["is_final_exam"] and ev["end"] > now
            ]
            embed = build_final_exams_embed(upcoming_exams, now)
            guild_ack = "Final exams list sent to your DMs (previous message replaced)."
        else:
            is_tomorrow = day == "tomorrow"
            target_date = (now + timedelta(days=1)).date() if is_tomorrow else now.date()
            day_events = [ev for ev in events if ev["start"].date() == target_date]
            embed = build_daily_schedule_embed(target_date, day_events, is_tomorrow, now)
            guild_ack = "Timetable sent to your DMs (previous message replaced)."

        sent = await self.bot.send_persistent_user_dm(
            interaction.user,
            embed=embed,
            interaction=interaction if in_dm else None,
        )

        if not in_dm:
            if sent is not None:
                await interaction.followup.send(guild_ack, ephemeral=True)
            else:
                await interaction.followup.send(
                    "Could not send DM. Please enable Direct Messages from server members.",
                    ephemeral=True,
                )

    @app_commands.command(
        name="status",
        description="Show your current personal timetable & DM reminder settings",
    )
    async def schedule_status(self, interaction: discord.Interaction):
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM user_schedules WHERE user_id = ?",
                (interaction.user.id,),
            ) as cursor:
                row = await cursor.fetchone()

        if not row:
            await interaction.response.send_message(
                "You have not linked a KTU timetable yet. Use `/schedule link`.",
                ephemeral=True,
            )
            return

        daily_status = (
            f"Enabled at **{row['daily_time']}** ({'Today' if row['daily_target'] == 'today' else 'Tomorrow'})"
            if row["daily_enabled"]
            else "Disabled"
        )
        exam_days = ", ".join(f"{d} d." for d in row["exam_alert_days"].split(",") if d)
        exam_hours = (
            f"{row['exam_hours_before']} h before start"
            if row["exam_hours_before"] > 0
            else "Off"
        )
        exam_status = (
            f"Enabled (`{exam_days}`; extra: {exam_hours}; changes: {'On' if row['track_exam_changes'] else 'Off'})"
            if row["exam_enabled"]
            else "Disabled"
        )

        embed = discord.Embed(
            title="Personal KTU Schedule Settings",
            color=discord.Color.teal(),
        )
        embed.add_field(name="Student Code", value="🔒 Encrypted & Hidden", inline=True)
        embed.add_field(
            name="Skip Free Days",
            value="Yes" if row["skip_empty_days"] else "No",
            inline=True,
        )
        embed.add_field(name="Daily DM Summary", value=daily_status, inline=False)
        embed.add_field(
            name="Final Exams (`Pagrindinis galutinis atsiskaitymas`)",
            value=exam_status,
            inline=False,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(
        name="unlink",
        description="Delete your encrypted KTU student code and all personal settings",
    )
    async def unlink_schedule(self, interaction: discord.Interaction):
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT last_dm_msg_id, last_schedule_msg_id, last_exam_msg_id
                FROM user_schedules WHERE user_id = ?
                """,
                (interaction.user.id,),
            ) as cursor:
                existing = await cursor.fetchone()

            if not existing:
                await interaction.response.send_message(
                    "No linked KTU timetable found for your account.",
                    ephemeral=True,
                )
                return

            await db.execute(
                "DELETE FROM user_schedules WHERE user_id = ?",
                (interaction.user.id,),
            )
            await db.execute(
                "DELETE FROM user_exam_snapshots WHERE user_id = ?",
                (interaction.user.id,),
            )
            await db.execute(
                "DELETE FROM user_exam_notifications WHERE user_id = ?",
                (interaction.user.id,),
            )
            await db.commit()

        # Išvalome paskutinę nuolatinę žinutę iš DM, jei ji dar yra
        old_ids = {
            existing[col]
            for col in ("last_dm_msg_id", "last_schedule_msg_id", "last_exam_msg_id")
            if existing[col]
        }
        if old_ids:
            try:
                dm_channel = interaction.user.dm_channel or await interaction.user.create_dm()
                for msg_id in old_ids:
                    try:
                        await dm_channel.get_partial_message(msg_id).delete()
                    except Exception:
                        pass
            except Exception:
                pass

        logger.info(
            "Naudotojas %s (%s) ištrynė savo asmeninio tvarkaraščio duomenis (/schedule unlink)",
            interaction.user,
            interaction.user.id,
        )
        await interaction.response.send_message(
            "Your encrypted student code and personal schedule settings have been permanently deleted.",
            ephemeral=True,
        )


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
        guild_str = fmt_guild(interaction.guild, interaction.guild_id)
        if not url.startswith(("http://", "https://")):
            logger.warning(
                "[%s] %s pateikė neteisingą Moodle URL protokolą",
                guild_str,
                interaction.user,
            )
            await interaction.response.send_message(
                "Klaida: nuoroda turi prasidėti `http://` arba `https://`.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)

        try:
            events = await fetch_and_parse_ics(url)
        except Exception as exc:
            logger.error(
                "[%s] Nepavyko nuskaityti Moodle .ics (%s) naudotojui %s: %s",
                guild_str,
                mask_url(url),
                interaction.user,
                exc,
            )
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

        logger.info(
            "[%s] Pridėtas Moodle šaltinis ID=%s '%s' (kanalas=%s, dienos=%s, būsimų=%d, url=%s) — pridėjo %s",
            guild_str,
            feed_id,
            name,
            self.channel_id,
            days_str,
            upcoming_count,
            mask_url(url),
            interaction.user,
        )

        await interaction.followup.send(
            f"Šaltinis **{name}** (ID: `{feed_id}`) sėkmingai pridėtas.\n"
            f"• **Kanalas:** <#{self.channel_id}>\n"
            f"• **Priminimų ribos:** {', '.join(f'{d} d.' for d in self.days)}\n"
            f"• **Rasta būsimų įvykių:** {upcoming_count}\n"
            f"• Visi šaltiniai šiame kanale sujungiami į **1 bendrą pripinnintą žinutę** su 3 artimiausiais atsiskaitymais.",
            ephemeral=True,
        )

        await self.bot.check_feeds()


class MoodleGroup(app_commands.Group):
    def __init__(self, bot: "MoodleBot"):
        super().__init__(
            name="moodle",
            description="Moodle atsiskaitymų pranešimų valdymas",
            guild_only=True,
        )
        self.bot = bot

    @app_commands.command(
        name="add",
        description="Atidaro formą naujai Moodle .ics nuorodai pridėti",
    )
    @app_commands.describe(
        channel="Kanalas, kuriame bus pripinninta bendra 3 artimiausių atsiskaitymų žinutė",
        days="Dienų ribos iki termino spalvai/priminimui pažymėti (pvz.: 7, 3, 1)",
    )
    async def add_feed(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        days: str = "7, 3, 1",
    ):
        parsed_days = parse_days_list(days)
        if not parsed_days:
            await interaction.response.send_message(
                "Neteisingas dienų formatas. Naudokite teigiamus skaičius, pvz.: `7, 3, 1`.",
                ephemeral=True,
            )
            return

        logger.debug(
            "[%s] %s atidarė /moodle add modalą (kanalas=%s, dienos=%s)",
            fmt_guild(interaction.guild, interaction.guild_id),
            interaction.user,
            channel.id,
            parsed_days,
        )
        modal = AddFeedModal(self.bot, channel.id, parsed_days)
        await interaction.response.send_modal(modal)

    @app_commands.command(
        name="list",
        description="Rodo visus šiame serveryje sukonfigūruotus Moodle šaltinius",
    )
    async def list_feeds(self, interaction: discord.Interaction):
        logger.debug(
            "[%s] %s iškvietė /moodle list",
            fmt_guild(interaction.guild, interaction.guild_id),
            interaction.user,
        )
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM feeds WHERE guild_id = ? ORDER BY id",
                (interaction.guild_id,),
            ) as cursor:
                rows = await cursor.fetchall()

        if not rows:
            await interaction.response.send_message(
                "Šiame serveryje dar nėra pridėtų Moodle nuorodų. Naudokite `/moodle add`.",
                ephemeral=True,
            )
            return

        lines = []
        for row in rows:
            days_formatted = ", ".join(f"{d} d." for d in row["alert_days"].split(","))
            pin_info = (
                f" | Bendra žinutė: https://discord.com/channels/{row['guild_id']}/{row['channel_id']}/{row['pinned_message_id']}"
                if row["pinned_message_id"]
                else ""
            )
            lines.append(
                f"**ID `{row['id']}` — {row['name']}**\n"
                f"Kanalas: <#{row['channel_id']}> | Ribos: `{days_formatted}`{pin_info}\n"
                f"URL: `{mask_url(row['url'])}`"
            )

        embed = discord.Embed(
            title="Sukonfigūruoti Moodle kalendoriai",
            description="\n\n".join(lines),
            color=discord.Color.blue(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(
        name="remove",
        description="Pašalina Moodle kalendoriaus šaltinį pagal jo ID",
    )
    @app_commands.describe(id="Šaltinio ID iš komandos /moodle list")
    async def remove_feed(self, interaction: discord.Interaction, id: int):
        guild_str = fmt_guild(interaction.guild, interaction.guild_id)
        remaining_in_channel = 0
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT channel_id, pinned_message_id FROM feeds WHERE id = ? AND guild_id = ?",
                (id, interaction.guild_id),
            ) as cursor:
                feed_row = await cursor.fetchone()

            if not feed_row:
                logger.warning(
                    "[%s] %s bandė pašalinti neegzistuojantį Moodle šaltinį ID=%s",
                    guild_str,
                    interaction.user,
                    id,
                )
                await interaction.response.send_message(
                    f"Šaltinis su ID `{id}` nerastas.", ephemeral=True
                )
                return

            await db.execute(
                "DELETE FROM feeds WHERE id = ? AND guild_id = ?",
                (id, interaction.guild_id),
            )
            await db.execute("DELETE FROM sent_notifications WHERE feed_id = ?", (id,))

            async with db.execute(
                "SELECT COUNT(*) AS cnt FROM feeds WHERE guild_id = ? AND channel_id = ?",
                (interaction.guild_id, feed_row["channel_id"]),
            ) as cursor:
                remaining_in_channel = (await cursor.fetchone())["cnt"]

            if remaining_in_channel == 0:
                await db.execute(
                    "DELETE FROM pinned_board_state WHERE guild_id = ? AND channel_id = ?",
                    (interaction.guild_id, feed_row["channel_id"]),
                )

            await db.commit()

        if remaining_in_channel == 0 and feed_row["pinned_message_id"] and interaction.guild:
            ch = interaction.guild.get_channel(feed_row["channel_id"])
            if isinstance(ch, discord.TextChannel):
                try:
                    msg = await ch.fetch_message(feed_row["pinned_message_id"])
                    await msg.unpin(reason=f"Pašalintas paskutinis Moodle šaltinis ID={id}")
                except Exception:
                    pass

        logger.info(
            "[%s] %s pašalino Moodle šaltinį ID=%s (liko šaltinių kanale: %d)",
            guild_str,
            interaction.user,
            id,
            remaining_in_channel,
        )
        await interaction.response.send_message(
            f"Šaltinis su ID `{id}` pašalintas.", ephemeral=True
        )

        if remaining_in_channel > 0:
            await self.bot.check_feeds()

    @app_commands.command(
        name="upcoming",
        description="Parodo artimiausius atsiskaitymus iš visų pridėtų šaltinių",
    )
    @app_commands.describe(days="Kiek dienų į priekį rodyti (numatyta: 14)")
    async def upcoming(self, interaction: discord.Interaction, days: int = 14):
        guild_str = fmt_guild(interaction.guild, interaction.guild_id)
        logger.debug(
            "[%s] %s iškvietė /moodle upcoming (days=%s)",
            guild_str,
            interaction.user,
            days,
        )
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
                "Pirmiausia pridėkite nuorodą per `/moodle add`.", ephemeral=True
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
                    if 0 <= delta.total_seconds() <= days * 86400:
                        collected.append((ev["deadline"], feed["name"], ev))
            except Exception as exc:
                logger.warning(
                    "[%s] Klaida nuskaitant feed ID=%s (%s): %s",
                    guild_str,
                    feed["id"],
                    mask_url(feed["url"]),
                    exc,
                )

        if not collected:
            await interaction.followup.send(
                f"Artimiausias **{days} d.** jokių atsiskaitymų nerasta.",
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
            title=f"Artimiausi atsiskaitymai ({days} d. laikotarpis)",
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
    name="add",
    description="Sukuria laikinus teksto ir balso kanalus pasirinkta tema ar moduliu",
)
@app_commands.describe(
    name="Kanalų pavadinimas (automatiškai siūlomi ir Moodle moduliai)",
    duration="Neaktyvumo terminas iki ištrynimo (pvz.: 30m, 2h, 3d, 14d; maks. 14 d.)",
    members="Žmonės ir (arba) rolės, kuriems suteikti prieigą (pvz.: @Jonas @Grupė; tuščia – matys visi)",
)
@app_commands.autocomplete(
    name=course_name_autocomplete,
    duration=duration_autocomplete,
)
@app_commands.guild_only()
async def create_temp_channels(
    interaction: discord.Interaction,
    name: str,
    duration: str | None = None,
    members: str | None = None,
):
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(
            "Ši komanda veikia tik Discord serveryje.", ephemeral=True
        )
        return

    guild_str = fmt_guild(interaction.guild)
    clean_title = name.strip()
    if not clean_title:
        await interaction.response.send_message(
            "Nurodykite netuščią kanalų pavadinimą.", ephemeral=True
        )
        return

    custom_timeout: int | None = None
    if duration is not None and duration.strip():
        parsed_min = parse_duration_minutes(duration)
        if parsed_min is None or parsed_min < 1 or parsed_min > MAX_TEMP_TIMEOUT_MIN:
            logger.warning(
                "[%s] %s nurodė neteisingą trukmę /add komandoje: '%s'",
                guild_str,
                interaction.user,
                duration,
            )
            await interaction.response.send_message(
                "Neteisingas `duration` formatas arba viršyta 14 dienų riba.\n"
                "Naudokite pvz.: `30m`, `2h`, `3d`, `14d` arba skaičių minutėmis (`1`–`20160`).",
                ephemeral=True,
            )
            return
        custom_timeout = parsed_min

    is_private = False
    allowed_members: list[discord.Member] = []
    allowed_roles: list[discord.Role] = []
    if members is not None and members.strip():
        parsed_members, parsed_roles, unresolved = await parse_targets_from_text(
            interaction.guild, members
        )
        if unresolved:
            logger.warning(
                "[%s] %s /add komandoje nurodė neatpažintus taikinius: %s",
                guild_str,
                interaction.user,
                unresolved,
            )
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
        logger.error(
            "[%s] Trūksta Discord teisių sukurti laikinus kanalus '%s' (private=%s)",
            guild_str,
            clean_title,
            is_private,
        )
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
        logger.exception(
            "[%s] Klaida kuriant laikinus kanalus '%s': %s",
            guild_str,
            clean_title,
            exc,
        )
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

    logger.info(
        "[%s] Sukurti laikini kanalai '%s' (TC=%s, VC=%s, timeout=%d min., private=%s, nariai=%d, rolės=%d) — sukūrė %s",
        guild_str,
        clean_title,
        text_channel.id,
        voice_channel.id,
        effective_timeout,
        is_private,
        len(allowed_members),
        len(allowed_roles),
        interaction.user,
    )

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
    name="add_members",
    description="Prideda pasirinktus žmones arba roles į laikiną teksto ir balso kanalą",
)
@app_commands.describe(
    members="Žmonės ir (arba) rolės, kuriuos norite pridėti (pvz.: @Jonas @Grupė)",
    channel="Laikinas kanalas (jei nenurodyta, naudojamas dabartinis kanalas)",
)
@app_commands.guild_only()
async def add_temp_members_command(
    interaction: discord.Interaction,
    members: str,
    channel: discord.TextChannel | discord.VoiceChannel | None = None,
):
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(
            "Ši komanda veikia tik Discord serveryje.", ephemeral=True
        )
        return

    guild_str = fmt_guild(interaction.guild)
    target_id = channel.id if channel is not None else interaction.channel_id
    if not target_id:
        await interaction.response.send_message(
            "Nepavyko nustatyti kanalo.", ephemeral=True
        )
        return

    parsed_members, parsed_roles, unresolved = await parse_targets_from_text(
        interaction.guild, members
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
        logger.warning(
            "[%s] %s bandė pridėti narius į kanalą '%s' (%s) neturėdamas prieigos",
            guild_str,
            interaction.user,
            row["name"],
            tc.id,
        )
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
        logger.error(
            "[%s] Trūksta teisių atnaujinti kanalo '%s' (%s) leidimus",
            guild_str,
            row["name"],
            tc.id,
        )
        await interaction.followup.send(
            "Neturiu teisės keisti kanalo leidimų. Suteikite botui **Manage Channels** ir **Manage Roles** teises.",
            ephemeral=True,
        )
        return
    except Exception as exc:
        logger.exception(
            "[%s] Klaida atnaujinant kanalo '%s' prieigą: %s",
            guild_str,
            row["name"],
            exc,
        )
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
        logger.info(
            "[%s] %s pridėjo prie laikino kanalo '%s' (TC=%s): nariai=%s, rolės=%s",
            guild_str,
            interaction.user,
            row["name"],
            tc.id,
            [str(m) for m in newly_added_members],
            [r.name for r in newly_added_roles],
        )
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
    name="extend",
    description="Pratęsia laikino kanalo gyvavimo terminą (iki 14 dienų)",
)
@app_commands.describe(
    duration="Naujas neaktyvumo terminas (pvz.: 2h, 3d, 14d arba minutėmis: 120; maks. 14 d.)",
    channel="Laikinas kanalas (jei nenurodyta, pratęsiamas dabartinis kanalas)",
)
@app_commands.autocomplete(duration=duration_autocomplete)
@app_commands.guild_only()
async def extend_temp_channel(
    interaction: discord.Interaction,
    duration: str,
    channel: discord.TextChannel | discord.VoiceChannel | None = None,
):
    if not interaction.guild:
        await interaction.response.send_message(
            "Ši komanda veikia tik Discord serveryje.", ephemeral=True
        )
        return

    guild_str = fmt_guild(interaction.guild)
    new_timeout = parse_duration_minutes(duration)
    if new_timeout is None or new_timeout < 1 or new_timeout > MAX_TEMP_TIMEOUT_MIN:
        await interaction.response.send_message(
            "Neteisingas `duration` formatas arba viršyta 14 dienų riba.\n"
            "Naudokite pvz.: `30m`, `2h`, `3d`, `14d` arba skaičių minutėmis (`1`–`20160`).",
            ephemeral=True,
        )
        return

    target_id = channel.id if channel is not None else interaction.channel_id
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
                "Vykdykite `/extend` laikiname teksto kanale arba pasirinkite jį parametre `channel`.",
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

    logger.info(
        "[%s] %s pratęsė laikino kanalo '%s' (TC=%s) terminą iki %d min.",
        guild_str,
        interaction.user,
        row["name"],
        row["text_channel_id"],
        new_timeout,
    )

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

        logger.warning(
            "[%s] %s bandė pasiekti /config be reikiamų teisių",
            fmt_guild(interaction.guild),
            interaction.user,
        )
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

        logger.info(
            "[%s] %s pakeitė boto būsenos tekstą į: %r",
            fmt_guild(interaction.guild),
            interaction.user,
            clean_status,
        )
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

        logger.info(
            "[%s] %s pakeitė /config valdymo rolę į: %s",
            fmt_guild(interaction.guild),
            interaction.user,
            f"{role.name} ({role.id})" if role else "None",
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(
        name="category",
        description="Nustato kategoriją, kurioje atsiras nauji laikini kanalai",
    )
    @app_commands.describe(
        category="Pasirinkite kategoriją (palikite tuščią, jei norite kurti be kategorijos)",
    )
    async def set_category(
        self,
        interaction: discord.Interaction,
        category: discord.CategoryChannel | None = None,
    ):
        if not interaction.guild:
            await interaction.response.send_message(
                "Ši komanda veikia tik Discord serveryje.", ephemeral=True
            )
            return

        category_id = category.id if category is not None else None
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

        logger.info(
            "[%s] %s pakeitė laikinų kanalų kategoriją į: %s",
            fmt_guild(interaction.guild),
            interaction.user,
            f"{category.name} ({category.id})" if category else "None",
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(
        name="timeout",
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

        logger.info(
            "[%s] %s pakeitė numatytąjį neaktyvumo laiką į %d min.",
            fmt_guild(interaction.guild),
            interaction.user,
            minutes,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(
        name="view",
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

    @app_commands.command(
        name="logs",
        description="Parodo išsamius boto žurnalo įrašus (logs)",
    )
    @app_commands.describe(
        lines="Kiek paskutinių žurnalo eilučių parodyti (5–100; numatyta: 25)",
        level="Filtruoti pagal minimalų žurnalo lygį (numatyta: ALL)",
        as_file="Atsiųsti žurnalą kaip .txt failą (numatyta: False)",
    )
    @app_commands.choices(
        level=[
            app_commands.Choice(name="Visi (ALL)", value="DEBUG"),
            app_commands.Choice(name="INFO ir aukštesni", value="INFO"),
            app_commands.Choice(name="WARNING ir klaidos", value="WARNING"),
            app_commands.Choice(name="Tik klaidos (ERROR)", value="ERROR"),
        ]
    )
    async def view_logs(
        self,
        interaction: discord.Interaction,
        lines: app_commands.Range[int, 5, 100] = 25,
        level: str = "DEBUG",
        as_file: bool = False,
    ):
        if not interaction.guild:
            await interaction.response.send_message(
                "Ši komanda veikia tik Discord serveryje.", ephemeral=True
            )
            return

        min_level = getattr(logging, level.upper(), logging.DEBUG)
        logger.debug(
            "[%s] %s peržiūrėjo /config logs (lines=%d, level=%s, as_file=%s)",
            fmt_guild(interaction.guild),
            interaction.user,
            lines,
            level.upper(),
            as_file,
        )

        entries = memory_log_handler.get_logs(limit=lines, min_level=min_level)
        if not entries:
            await interaction.response.send_message(
                f"Žurnalo įrašų su lygiu `{level.upper()}` (arba aukštesniu) nerasta.",
                ephemeral=True,
            )
            return

        full_text = "\n".join(entries)
        level_label = "ALL" if level.upper() == "DEBUG" else level.upper()

        if as_file or len(full_text) > 3800:
            ts_tag = datetime.now(LOCAL_TZ).strftime("%Y%m%d_%H%M%S")
            buf = io.BytesIO(full_text.encode("utf-8"))
            file = discord.File(buf, filename=f"bot_logs_{ts_tag}.txt")
            await interaction.response.send_message(
                content=(
                    f"Pateikiami paskutiniai **{len(entries)}** žurnalo įrašai "
                    f"(filtras: `{level_label}`, konsolės lygis: `{LOG_LEVEL_NAME}`):"
                ),
                file=file,
                ephemeral=True,
            )
            return

        safe_block = full_text.replace("```", "'''")
        embed = discord.Embed(
            title=f"Boto žurnalas (paskutiniai {len(entries)} įrašai | {level_label})",
            description=f"```log\n{safe_block}\n```",
            color=discord.Color.dark_grey(),
        )
        embed.set_footer(
            text=f"Docker konsolės lygis: {LOG_LEVEL_NAME} • Atmintyje saugoma: {len(memory_log_handler.records)}/500"
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)


class MoodleBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        super().__init__(command_prefix="!", intents=intents)
        self.tree.add_command(MoodleGroup(self))
        self.tree.add_command(ScheduleGroup(self))
        self.tree.add_command(create_temp_channels)
        self.tree.add_command(add_temp_members_command)
        self.tree.add_command(extend_temp_channel)
        self.tree.add_command(ConfigGroup(self))
        self._check_lock = asyncio.Lock()
        self._personal_lock = asyncio.Lock()

    async def setup_hook(self):
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        setup_file_logging()
        logger.info(
            "Inicijuojama duomenų bazė (%s) ir failinis žurnalas (%s)",
            DB_PATH,
            LOG_FILE_PATH,
        )

        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS feeds (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    url TEXT NOT NULL,
                    alert_days TEXT NOT NULL,
                    pinned_message_id INTEGER,
                    current_event_uid TEXT,
                    current_deadline_ts INTEGER
                )
                """
            )
            for col_def in (
                "pinned_message_id INTEGER",
                "current_event_uid TEXT",
                "current_deadline_ts INTEGER",
            ):
                try:
                    await db.execute(f"ALTER TABLE feeds ADD COLUMN {col_def}")
                except aiosqlite.OperationalError:
                    pass

            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS pinned_board_state (
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    events_json TEXT NOT NULL,
                    PRIMARY KEY (guild_id, channel_id)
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

            # Asmeninių tvarkaraščių ir egzaminų pranešimų lentelės (1 bendra nuolatinė DM žinutė)
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS user_schedules (
                    user_id INTEGER PRIMARY KEY,
                    encrypted_code TEXT NOT NULL,
                    daily_enabled INTEGER NOT NULL DEFAULT 0,
                    daily_time TEXT NOT NULL DEFAULT '07:30',
                    daily_target TEXT NOT NULL DEFAULT 'today',
                    skip_empty_days INTEGER NOT NULL DEFAULT 1,
                    last_daily_sent_date TEXT,
                    exam_enabled INTEGER NOT NULL DEFAULT 1,
                    exam_alert_days TEXT NOT NULL DEFAULT '14,7,3,1',
                    exam_hours_before INTEGER NOT NULL DEFAULT 2,
                    track_exam_changes INTEGER NOT NULL DEFAULT 1,
                    last_dm_msg_id INTEGER,
                    last_schedule_msg_id INTEGER,
                    last_exam_msg_id INTEGER,
                    updated_at INTEGER NOT NULL
                )
                """
            )
            for col_def in (
                "last_dm_msg_id INTEGER",
                "last_schedule_msg_id INTEGER",
                "last_exam_msg_id INTEGER",
            ):
                try:
                    await db.execute(f"ALTER TABLE user_schedules ADD COLUMN {col_def}")
                except aiosqlite.OperationalError:
                    pass

            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS user_exam_snapshots (
                    user_id INTEGER NOT NULL,
                    event_uid TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    start_ts INTEGER NOT NULL,
                    location_fmt TEXT NOT NULL,
                    PRIMARY KEY (user_id, event_uid)
                )
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS user_exam_notifications (
                    user_id INTEGER NOT NULL,
                    event_uid TEXT NOT NULL,
                    alert_type TEXT NOT NULL,
                    start_ts INTEGER NOT NULL,
                    PRIMARY KEY (user_id, event_uid, alert_type, start_ts)
                )
                """
            )

            await db.commit()

        synced = await self.tree.sync()
        logger.info("Sinchronizuota %d Discord slash komandų", len(synced))
        self.periodic_check.start()
        self.cleanup_temp_channels.start()
        self.process_personal_schedules.start()

    async def on_ready(self):
        logger.info(
            "Botas prisijungė kaip %s (ID: %s) | Serverių: %d | Tikrinimo intervalas: %d min.",
            self.user,
            self.user.id,
            len(self.guilds),
            CHECK_INTERVAL,
        )
        self.tree.on_error = self.on_app_command_error
        await self.reconcile_temp_channels_on_startup()
        await self.restore_custom_status()
        await self.check_feeds()

    async def apply_custom_status(self, status_text: str | None):
        """Nustato arba išvalo boto būsenos tekstą."""
        if not self.is_ready():
            return
        try:
            activity = discord.CustomActivity(name=status_text) if status_text else None
            await self.change_presence(activity=activity)
            logger.debug("Boto būsenos tekstas atnaujintas: %r", status_text)
        except Exception as exc:
            logger.warning("Nepavyko atnaujinti boto statuso: %s", exc)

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

        if row:
            logger.info("Atkuriamas išsaugotas boto statusas: %r", row[0])
        await self.apply_custom_status(row[0] if row else None)

    async def on_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ):
        guild_str = fmt_guild(interaction.guild, interaction.guild_id)
        cmd_name = interaction.command.qualified_name if interaction.command else "nežinoma"

        if isinstance(error, app_commands.CheckFailure):
            logger.warning(
                "[%s] %s nepraėjo teisių patikros komandai /%s",
                guild_str,
                interaction.user,
                cmd_name,
            )
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "Neturite teisės vykdyti šios komandos.", ephemeral=True
                )
            return

        if isinstance(error, app_commands.TransformerError):
            logger.warning(
                "[%s] TransformerError komandoje /%s (naudotojas %s): %s",
                guild_str,
                cmd_name,
                interaction.user,
                error,
            )
            msg = (
                "Nepavyko atpažinti pasirinkto kanalo arba kategorijos. Įsitikinkite, kad:\n"
                "• Komandą vykdote serveryje, o ne DM;\n"
                "• Botas turi teisę **View Channel** šiame kanale arba kategorijoje."
            )
        else:
            logger.exception(
                "[%s] Klaida vykdant komandą /%s (naudotojas %s):",
                guild_str,
                cmd_name,
                interaction.user,
                exc_info=error,
            )
            msg = f"Įvyko klaida vykdant komandą: `{error}`"

        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)

    async def on_interaction(self, interaction: discord.Interaction):
        """Apdoroja interaktyvius laikino kanalo ir Moodle aprašymų komponentus."""
        if (
            interaction.type != discord.InteractionType.component
            or not interaction.guild
            or not interaction.channel_id
        ):
            return

        guild_str = fmt_guild(interaction.guild)
        data = interaction.data or {}
        custom_id = data.get("custom_id") or ""

        if custom_id.startswith("moodle_event_desc:"):
            try:
                idx = int(custom_id.split(":", 1)[1])
            except ValueError:
                await interaction.response.send_message(
                    "Nepavyko atpažinti užduoties indekso.", ephemeral=True
                )
                return

            async with aiosqlite.connect(DB_PATH) as db:
                db.row_factory = aiosqlite.Row
                async with db.execute(
                    """
                    SELECT events_json FROM pinned_board_state
                    WHERE guild_id = ? AND channel_id = ?
                    """,
                    (interaction.guild.id, interaction.channel_id),
                ) as cursor:
                    state_row = await cursor.fetchone()

            if not state_row:
                await interaction.response.send_message(
                    "Šiuo metu išsaugotų užduočių duomenų nėra.", ephemeral=True
                )
                return

            try:
                saved_events = json.loads(state_row["events_json"])
            except Exception:
                saved_events = []

            if idx < 0 or idx >= len(saved_events):
                await interaction.response.send_message(
                    "Ši užduotis jau pasikeitė arba nebeegzistuoja.", ephemeral=True
                )
                return

            ev_data = saved_events[idx]
            desc_text = ev_data.get("description") or "Šiai užduočiai aprašymas nepateiktas."
            course_name = ev_data.get("course") or ev_data.get("feed_name") or ""
            deadline_ts = ev_data.get("deadline_ts")

            detail_embed = discord.Embed(
                title=f"{idx + 1}. {ev_data.get('summary', 'Užduotis')}",
                description=desc_text[:4000],
                color=discord.Color.blurple(),
            )
            if course_name:
                detail_embed.add_field(name="Modulis / šaltinis", value=course_name, inline=True)
            if deadline_ts:
                detail_embed.add_field(
                    name="Terminas",
                    value=f"<t:{deadline_ts}:F> (<t:{deadline_ts}:R>)",
                    inline=True,
                )

            await interaction.response.send_message(embed=detail_embed, ephemeral=True)
            return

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

            logger.info(
                "[%s] %s rankiniu būdu uždarė laikinus kanalus '%s' (TC=%s, VC=%s)",
                guild_str,
                interaction.user,
                row["name"],
                row["text_channel_id"],
                row["voice_channel_id"],
            )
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
                logger.error(
                    "[%s] Trūksta teisių pakeisti kanalo '%s' (%s) leidimus per meniu",
                    guild_str,
                    row["name"],
                    tc.id,
                )
                await interaction.followup.send(
                    "Neturiu teisės keisti kanalo leidimų. Suteikite botui **Manage Channels** ir **Manage Roles** teises.",
                    ephemeral=True,
                )
                return
            except Exception as exc:
                logger.exception(
                    "[%s] Klaida atnaujinant kanalo '%s' prieigą per meniu: %s",
                    guild_str,
                    row["name"],
                    exc,
                )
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
                logger.info(
                    "[%s] %s per kortelės meniu pridėjo į '%s' (TC=%s): nariai=%s, rolės=%s",
                    guild_str,
                    interaction.user,
                    row["name"],
                    tc.id,
                    [str(m) for m in newly_added_members],
                    [r.name for r in newly_added_roles],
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
                    SELECT id, name, voice_channel_id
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
                    logger.debug(
                        "[%s] Žinutė laikiname kanale '%s' (TC=%s) iš %s atnaujino neaktyvumo laikmatį",
                        fmt_guild(message.guild),
                        row["name"],
                        message.channel.id,
                        message.author,
                    )

        await self.process_commands(message)

    async def reconcile_temp_channels_on_startup(self):
        """Po boto perkrovimo sutikrina esamus laikinus balso kanalus su dalyviais."""
        now_ts = int(datetime.now(LOCAL_TZ).timestamp())
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM temp_channels") as cursor:
                rows = await cursor.fetchall()

            logger.info("Sutikrinami laikini kanalai paleidimo metu (rasta DB: %d)", len(rows))

            for row in rows:
                guild = self.get_guild(row["guild_id"])
                guild_str = fmt_guild(guild, row["guild_id"])
                if not guild:
                    logger.warning("[%s] Serveris nepasiekiamas sutikrinant kanalą '%s'", guild_str, row["name"])
                    continue
                vc = guild.get_channel(row["voice_channel_id"])
                if not isinstance(vc, discord.VoiceChannel):
                    logger.info(
                        "[%s] Laikinas VC %s ('%s') nebeegzistuoja — šalinamas iš DB",
                        guild_str,
                        row["voice_channel_id"],
                        row["name"],
                    )
                    await db.execute("DELETE FROM temp_channels WHERE id = ?", (row["id"],))
                    continue

                human_count = sum(1 for m in vc.members if not m.bot)
                if human_count > 0:
                    logger.debug(
                        "[%s] Laikinas VC '%s' (%s) aktyvus (%d dalyviai)",
                        guild_str,
                        row["name"],
                        vc.id,
                        human_count,
                    )
                    await db.execute(
                        "UPDATE temp_channels SET empty_since = NULL WHERE id = ?",
                        (row["id"],),
                    )
                elif row["empty_since"] is None:
                    logger.debug(
                        "[%s] Laikinas VC '%s' (%s) tuščias — paleistas ištrynimo laikmatis",
                        guild_str,
                        row["name"],
                        vc.id,
                    )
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
        guild_str = fmt_guild(member.guild)

        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            for vc in affected_channels:
                async with db.execute(
                    "SELECT id, name FROM temp_channels WHERE voice_channel_id = ?",
                    (vc.id,),
                ) as cursor:
                    tc_row = await cursor.fetchone()
                if tc_row is None:
                    continue

                human_count = sum(1 for m in vc.members if not m.bot)
                if human_count > 0:
                    await db.execute(
                        "UPDATE temp_channels SET empty_since = NULL WHERE id = ?",
                        (tc_row["id"],),
                    )
                    logger.debug(
                        "[%s] %s pakeitė būseną laikiname VC '%s' (%s) — aktyvių dalyvių: %d",
                        guild_str,
                        member,
                        tc_row["name"],
                        vc.id,
                        human_count,
                    )
                else:
                    await db.execute(
                        """
                        UPDATE temp_channels
                        SET empty_since = COALESCE(empty_since, ?)
                        WHERE id = ?
                        """,
                        (now_ts, tc_row["id"]),
                    )
                    logger.info(
                        "[%s] Laikinas VC '%s' (%s) liko tuščias (paskutinis išėjo %s) — pradėtas neaktyvumo skaičiavimas",
                        guild_str,
                        tc_row["name"],
                        vc.id,
                        member,
                    )
            await db.commit()

    async def delete_channel_pair(
        self,
        guild: discord.Guild,
        text_channel_id: int,
        voice_channel_id: int,
        reason: str,
    ):
        guild_str = fmt_guild(guild)
        for ch_id in (voice_channel_id, text_channel_id):
            ch = guild.get_channel(ch_id)
            if ch is not None:
                try:
                    await ch.delete(reason=reason)
                    logger.debug("[%s] Ištrintas kanalas #%s (%s)", guild_str, ch.name, ch_id)
                except discord.NotFound:
                    logger.debug("[%s] Kanalas %s jau buvo ištrintas", guild_str, ch_id)
                except discord.Forbidden:
                    logger.warning("[%s] Trūksta teisių ištrinti kanalą %s", guild_str, ch_id)
                except Exception as exc:
                    logger.error("[%s] Klaida trinant kanalą %s: %s", guild_str, ch_id, exc)

    @tasks.loop(minutes=1)
    async def cleanup_temp_channels(self):
        """Kas minutę tikrina laikinus kanalus bei ar pripinnintas artimiausias įvykis jau nepasibaigė."""
        now_ts = int(datetime.now(LOCAL_TZ).timestamp())
        should_refresh_feeds = False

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
                guild_str = fmt_guild(guild, row["guild_id"])
                if not guild:
                    continue

                vc = guild.get_channel(row["voice_channel_id"])
                tc = guild.get_channel(row["text_channel_id"])

                if vc is None and tc is None:
                    logger.info(
                        "[%s] Abu laikini kanalai '%s' (TC=%s, VC=%s) jau nebeegzistuoja — valoma DB",
                        guild_str,
                        row["name"],
                        row["text_channel_id"],
                        row["voice_channel_id"],
                    )
                    await db.execute("DELETE FROM temp_channels WHERE id = ?", (row["id"],))
                    await db.commit()
                    continue

                if not isinstance(vc, discord.VoiceChannel):
                    logger.info(
                        "[%s] Laikinas balso kanalas %s ('%s') nerastas — ištrinamas ir susietas teksto kanalas %s",
                        guild_str,
                        row["voice_channel_id"],
                        row["name"],
                        row["text_channel_id"],
                    )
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

                inactive_sec = now_ts - empty_since
                if inactive_sec >= row["timeout_min"] * 60:
                    logger.info(
                        "[%s] Automatiškai ištrinami neaktyvūs laikini kanalai '%s' (TC=%s, VC=%s, neaktyvūs %d min., riba %d min.)",
                        guild_str,
                        row["name"],
                        row["text_channel_id"],
                        row["voice_channel_id"],
                        inactive_sec // 60,
                        row["timeout_min"],
                    )
                    await db.execute("DELETE FROM temp_channels WHERE id = ?", (row["id"],))
                    await db.commit()
                    await self.delete_channel_pair(
                        guild,
                        row["text_channel_id"],
                        row["voice_channel_id"],
                        reason=f"Laikinas kanalas neaktyvus ilgiau nei {row['timeout_min']} min.",
                    )

            async with db.execute(
                """
                SELECT 1 FROM feeds
                WHERE current_deadline_ts IS NOT NULL AND current_deadline_ts <= ?
                LIMIT 1
                """,
                (now_ts,),
            ) as cursor:
                if await cursor.fetchone() is not None:
                    should_refresh_feeds = True

        if should_refresh_feeds:
            logger.info("Rastas pasibaigęs pripinninto Moodle įvykio terminas — atnaujinamas TOP 3 sąrašas")
            asyncio.create_task(self.check_feeds())

    @cleanup_temp_channels.before_loop
    async def before_cleanup_temp_channels(self):
        await self.wait_until_ready()

    async def send_persistent_user_dm(
        self,
        user: discord.abc.User,
        *,
        embed: discord.Embed | None = None,
        embeds: list[discord.Embed] | None = None,
        interaction: discord.Interaction | None = None,
    ) -> discord.Message | None:
        """
        Išlaiko tik 1 bendrą nuolatinę (non-dismissible) žinutę vartotojo DM:
        prieš siųsdamas naują tvarkaraščio ar egzaminų žinutę, ištrina ankstesnę.
        """
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT last_dm_msg_id, last_schedule_msg_id, last_exam_msg_id
                FROM user_schedules WHERE user_id = ?
                """,
                (user.id,),
            ) as cursor:
                row = await cursor.fetchone()

        old_msg_ids: list[int] = []
        if row:
            for col in ("last_dm_msg_id", "last_schedule_msg_id", "last_exam_msg_id"):
                val = row[col]
                if val and val not in old_msg_ids:
                    old_msg_ids.append(val)

        try:
            dm_channel = user.dm_channel or await user.create_dm()
        except Exception as exc:
            logger.warning("Nepavyko atidaryti DM kanalo naudotojui %s (%s): %s", user, user.id, exc)
            return None

        for old_id in old_msg_ids:
            try:
                await dm_channel.get_partial_message(old_id).delete()
                logger.debug(
                    "Ištrinta ankstesnė nuolatinė DM žinutė (%s) naudotojui %s (%s)",
                    old_id,
                    user,
                    user.id,
                )
            except discord.NotFound:
                pass
            except Exception as exc:
                logger.debug(
                    "Nepavyko ištrinti ankstesnės DM žinutės (%s) naudotojui %s: %s",
                    old_id,
                    user.id,
                    exc,
                )

        send_kwargs: dict = {}
        if embeds is not None:
            send_kwargs["embeds"] = embeds
        elif embed is not None:
            send_kwargs["embed"] = embed

        try:
            if interaction is not None and interaction.guild is None:
                new_msg = await interaction.followup.send(
                    **send_kwargs,
                    ephemeral=False,
                    wait=True,
                )
            else:
                new_msg = await dm_channel.send(**send_kwargs)
        except discord.Forbidden:
            logger.warning(
                "Negalima išsiųsti DM naudotojui %s (%s) — išjungtos asmeninės žinutės",
                user,
                user.id,
            )
            return None
        except Exception as exc:
            logger.error(
                "Klaida siunčiant nuolatinę DM žinutę naudotojui %s (%s): %s",
                user,
                user.id,
                exc,
            )
            return None

        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                """
                UPDATE user_schedules
                SET last_dm_msg_id = ?, last_schedule_msg_id = NULL, last_exam_msg_id = NULL
                WHERE user_id = ?
                """,
                (new_msg.id, user.id),
            )
            await db.commit()

        return new_msg

    @tasks.loop(minutes=1)
    async def process_personal_schedules(self):
        """Kas minutę tikrina asmenines dienos santraukas bei egzaminų priminimus (DM)."""
        if self._personal_lock.locked():
            return

        async with self._personal_lock:
            now = datetime.now(LOCAL_TZ)
            current_hhmm = now.strftime("%H:%M")
            today_str = now.strftime("%Y-%m-%d")

            async with aiosqlite.connect(DB_PATH) as db:
                db.row_factory = aiosqlite.Row
                async with db.execute("SELECT * FROM user_schedules") as cursor:
                    users = await cursor.fetchall()

                for row in users:
                    user_id = row["user_id"]
                    need_daily = (
                        row["daily_enabled"] == 1
                        and row["daily_time"] == current_hhmm
                        and row["last_daily_sent_date"] != today_str
                    )
                    need_exams = row["exam_enabled"] == 1 and (now.minute % 15 == 0)

                    if not need_daily and not need_exams:
                        continue

                    try:
                        student_code = decrypt_student_code(row["encrypted_code"])
                        events = await fetch_and_parse_ktu_timetable(student_code)
                    except Exception as exc:
                        logger.warning(
                            "Nepavyko nuskaityti KTU tvarkaraščio naudotojui %s: %s",
                            user_id,
                            exc,
                        )
                        continue

                    discord_user = self.get_user(user_id)
                    if discord_user is None:
                        try:
                            discord_user = await self.fetch_user(user_id)
                        except Exception as exc:
                            logger.warning("Nepavyko rasti Discord naudotojo %s: %s", user_id, exc)
                            continue

                    embeds_to_send: list[discord.Embed] = []
                    pending_exam_notifs: list[tuple[str, str, int]] = []
                    pending_snapshot_updates: list[tuple[str, int, str, str]] = []
                    mark_daily_sent = False

                    # 1. Dienos paskaitų santrauka
                    if need_daily:
                        is_tomorrow = row["daily_target"] == "tomorrow"
                        target_date = (now + timedelta(days=1)).date() if is_tomorrow else now.date()
                        day_events = [ev for ev in events if ev["start"].date() == target_date]

                        if not day_events and row["skip_empty_days"] == 1:
                            logger.debug(
                                "Praleidžiama dienos santrauka naudotojui %s (%s) — paskaitų nėra",
                                discord_user,
                                user_id,
                            )
                        else:
                            embeds_to_send.append(
                                build_daily_schedule_embed(
                                    target_date, day_events, is_tomorrow, now
                                )
                            )
                        mark_daily_sent = True

                    # 2. Pagrindiniai galutiniai atsiskaitymai
                    if need_exams:
                        upcoming_exams = [
                            ev for ev in events if ev["is_final_exam"] and ev["start"] > now
                        ]
                        alert_days_list = parse_days_list(row["exam_alert_days"])
                        hours_before = row["exam_hours_before"]

                        for ex in upcoming_exams:
                            start_ts = int(ex["start"].timestamp())
                            end_str = ex["end"].strftime("%H:%M")

                            # 2a. Auditorijos arba laiko pokyčių sekimas
                            if row["track_exam_changes"] == 1:
                                async with db.execute(
                                    """
                                    SELECT start_ts, location_fmt FROM user_exam_snapshots
                                    WHERE user_id = ? AND event_uid = ?
                                    """,
                                    (user_id, ex["uid"]),
                                ) as cursor:
                                    snap = await cursor.fetchone()

                                if snap is None:
                                    await db.execute(
                                        """
                                        INSERT INTO user_exam_snapshots
                                        (user_id, event_uid, summary, start_ts, location_fmt)
                                        VALUES (?, ?, ?, ?, ?)
                                        """,
                                        (user_id, ex["uid"], ex["summary"], start_ts, ex["location"]),
                                    )
                                    await db.commit()
                                elif snap["start_ts"] != start_ts or snap["location_fmt"] != ex["location"]:
                                    changes = []
                                    if snap["start_ts"] != start_ts:
                                        changes.append(
                                            f"• **Laikas:** <t:{snap['start_ts']}:F> → <t:{start_ts}:F>"
                                        )
                                    if snap["location_fmt"] != ex["location"]:
                                        changes.append(
                                            f"• **Vieta:** `{snap['location_fmt']}` → **{ex['location']}**"
                                        )

                                    change_embed = discord.Embed(
                                        title=f"Atnaujinta egzamino informacija: {ex['summary']}",
                                        description="\n".join(changes),
                                        color=discord.Color.orange(),
                                        timestamp=now,
                                    )
                                    change_embed.set_footer(text="Pagrindinis galutinis atsiskaitymas • KTU AIS")
                                    embeds_to_send.append(change_embed)
                                    pending_snapshot_updates.append(
                                        (ex["summary"], start_ts, ex["location"], ex["uid"])
                                    )

                            # 2b. Dienų priminimai (siunčiami nuo 08:00 ryto)
                            days_left = (ex["start"].date() - now.date()).days
                            if days_left in alert_days_list and now.hour >= 8:
                                alert_key = f"day_{days_left}"
                                async with db.execute(
                                    """
                                    SELECT 1 FROM user_exam_notifications
                                    WHERE user_id = ? AND event_uid = ? AND alert_type = ? AND start_ts = ?
                                    """,
                                    (user_id, ex["uid"], alert_key, start_ts),
                                ) as cursor:
                                    already_sent = await cursor.fetchone() is not None

                                if not already_sent:
                                    day_word = "šiandien" if days_left == 0 else f"po {days_left} d."
                                    ex_embed = discord.Embed(
                                        title=f"🟡 Egzaminas {day_word}: {ex['summary']}",
                                        color=discord.Color.red() if days_left <= 1 else discord.Color.gold(),
                                        timestamp=now,
                                    )
                                    ex_embed.add_field(
                                        name="Laikas",
                                        value=f"<t:{start_ts}:F> – **{end_str}** (<t:{start_ts}:R>)",
                                        inline=False,
                                    )
                                    ex_embed.add_field(
                                        name="Vieta",
                                        value=f"**{ex['location']}**",
                                        inline=True,
                                    )
                                    if ex["teacher"]:
                                        ex_embed.add_field(
                                            name="Dėstytojas",
                                            value=ex["teacher"],
                                            inline=True,
                                        )
                                    ex_embed.set_footer(text="Pagrindinis galutinis atsiskaitymas • KTU AIS")
                                    embeds_to_send.append(ex_embed)
                                    pending_exam_notifs.append((ex["uid"], alert_key, start_ts))

                            # 2c. Papildomas priminimas likus N valandų iki egzamino
                            seconds_left = (ex["start"] - now).total_seconds()
                            if hours_before > 0 and 0 < seconds_left <= hours_before * 3600:
                                alert_key = f"hours_{hours_before}"
                                async with db.execute(
                                    """
                                    SELECT 1 FROM user_exam_notifications
                                    WHERE user_id = ? AND event_uid = ? AND alert_type = ? AND start_ts = ?
                                    """,
                                    (user_id, ex["uid"], alert_key, start_ts),
                                ) as cursor:
                                    already_sent = await cursor.fetchone() is not None

                                if not already_sent:
                                    soon_embed = discord.Embed(
                                        title=f"⏰ Netrukus egzaminas: {ex['summary']}",
                                        color=discord.Color.red(),
                                        timestamp=now,
                                    )
                                    soon_embed.add_field(
                                        name="Pradžia",
                                        value=f"<t:{start_ts}:t> – **{end_str}** (<t:{start_ts}:R>)",
                                        inline=True,
                                    )
                                    soon_embed.add_field(
                                        name="Vieta",
                                        value=f"**{ex['location']}**",
                                        inline=True,
                                    )
                                    soon_embed.set_footer(text="Pagrindinis galutinis atsiskaitymas • KTU AIS")
                                    embeds_to_send.append(soon_embed)
                                    pending_exam_notifs.append((ex["uid"], alert_key, start_ts))

                    if embeds_to_send:
                        sent = await self.send_persistent_user_dm(
                            discord_user,
                            embeds=embeds_to_send[:10],
                        )
                        if sent is not None:
                            for summary_val, start_ts_val, loc_val, uid_val in pending_snapshot_updates:
                                await db.execute(
                                    """
                                    UPDATE user_exam_snapshots
                                    SET summary = ?, start_ts = ?, location_fmt = ?
                                    WHERE user_id = ? AND event_uid = ?
                                    """,
                                    (summary_val, start_ts_val, loc_val, user_id, uid_val),
                                )
                            for uid_val, alert_key, start_ts_val in pending_exam_notifs:
                                await db.execute(
                                    """
                                    INSERT OR IGNORE INTO user_exam_notifications
                                    (user_id, event_uid, alert_type, start_ts)
                                    VALUES (?, ?, ?, ?)
                                    """,
                                    (user_id, uid_val, alert_key, start_ts_val),
                                )
                            logger.info(
                                "Atnaujinta nuolatinė asmeninė DM žinutė naudotojui %s (%s) [kortelių: %d]",
                                discord_user,
                                user_id,
                                len(embeds_to_send[:10]),
                            )

                    if mark_daily_sent:
                        await db.execute(
                            "UPDATE user_schedules SET last_daily_sent_date = ? WHERE user_id = ?",
                            (today_str, user_id),
                        )

                    if embeds_to_send or mark_daily_sent:
                        await db.commit()

    @process_personal_schedules.before_loop
    async def before_process_personal_schedules(self):
        await self.wait_until_ready()

    @tasks.loop(minutes=CHECK_INTERVAL)
    async def periodic_check(self):
        await self.check_feeds()

    @periodic_check.before_loop
    async def before_periodic_check(self):
        await self.wait_until_ready()

    def build_moodle_board_embed(
        self,
        top_events: list[dict],
        thresholds: list[int],
        feed_count: int,
        now: datetime,
    ) -> discord.Embed:
        """Sukuria vieną bendrą Embed kortelę su 3 artimiausiais atsiskaitymais."""
        if not top_events:
            embed = discord.Embed(
                title="Artėjantys atsiskaitymai",
                description="Šiuo metu kalendoriuose nėra artėjančių atsiskaitymų.",
                color=discord.Color.green(),
                timestamp=now,
            )
            embed.set_footer(text=f"Šaltinių: {feed_count} • Laukiama naujų įvykių • Atnaujinta")
            return embed

        first_ev = top_events[0]
        seconds_left = max(1.0, (first_ev["deadline"] - now).total_seconds())
        days_left_ceil = math.ceil(seconds_left / 86400)

        triggered = [t for t in thresholds if days_left_ceil <= t]
        if triggered:
            active_threshold = min(triggered)
            color = discord.Color.red() if active_threshold <= 1 else discord.Color.orange()
            footer_text = (
                f"Artimiausias po ~{days_left_ceil} d. (riba: {active_threshold} d.) • "
                f"Šaltinių: {feed_count} • Atnaujinta"
            )
        else:
            color = discord.Color.blue()
            footer_text = (
                f"Artimiausias po ~{days_left_ceil} d. • "
                f"Šaltinių: {feed_count} • Atnaujinta"
            )

        embed = discord.Embed(
            title="Artėjantys atsiskaitymai",
            color=color,
            timestamp=now,
        )

        for idx, ev in enumerate(top_events[:3], start=1):
            deadline_ts = int(ev["deadline"].timestamp())
            module_label = ev["course"] or ev["feed_name"] or "-"
            field_title = f"{idx}. {ev['summary']}"[:256]

            embed.add_field(
                name=field_title,
                value="\u200b",
                inline=False,
            )
            embed.add_field(
                name="Modulis / šaltinis",
                value=module_label[:1024],
                inline=True,
            )
            embed.add_field(
                name="Terminas",
                value=f"<t:{deadline_ts}:F> (<t:{deadline_ts}:R>)",
                inline=True,
            )

        embed.set_footer(text=footer_text)
        return embed

    def build_moodle_board_view(self, top_events: list[dict]) -> discord.ui.View | None:
        """Sukuria mygtukus pilnam aprašymui peržiūrėti tiems iš TOP 3 įvykių, kurie turi aprašymą."""
        view = discord.ui.View(timeout=None)
        has_any_button = False

        for idx, ev in enumerate(top_events[:3]):
            if not ev.get("description"):
                continue
            has_any_button = True
            view.add_item(
                discord.ui.Button(
                    label=f"{idx + 1}. Aprašymas",
                    emoji="📄",
                    style=discord.ButtonStyle.secondary,
                    custom_id=f"moodle_event_desc:{idx}",
                )
            )

        return view if has_any_button else None

    async def _pin_message_safely(
        self,
        channel: discord.abc.Messageable,
        message: discord.Message,
        guild_str: str,
    ):
        """Pripinnina žinutę ir išvalo automatinį Discord 'pinned a message' pranešimą."""
        if message.pinned:
            return
        try:
            await message.pin(reason="Bendra Moodle atsiskaitymų žinutė")
            logger.info(
                "[%s] Pripinninta bendra Moodle žinutė (msg=%s, kanalas=%s)",
                guild_str,
                message.id,
                getattr(channel, "id", "?"),
            )
            if self.user is not None:
                async for sys_msg in channel.history(limit=3):
                    if (
                        sys_msg.type == discord.MessageType.pins_add
                        and sys_msg.author.id == self.user.id
                    ):
                        try:
                            await sys_msg.delete()
                        except Exception:
                            pass
                        break
        except discord.Forbidden:
            logger.warning(
                "[%s] Trūksta teisės Manage Messages pripinninti žinutę (msg=%s, kanalas=%s)",
                guild_str,
                message.id,
                getattr(channel, "id", "?"),
            )
        except Exception as exc:
            logger.warning(
                "[%s] Nepavyko pripinninti žinutės %s: %s",
                guild_str,
                message.id,
                exc,
            )

    async def _adopt_existing_feed_message(
        self,
        channel: discord.abc.Messageable,
    ) -> discord.Message | None:
        """Suranda kanale jau esančią boto priminimo žinutę (pripinnintą arba paskutinę istorijoje)."""
        if self.user is None:
            return None

        def _is_moodle_status_msg(msg: discord.Message) -> bool:
            if msg.author.id != self.user.id or not msg.embeds:
                return False
            title = msg.embeds[0].title or ""
            return title.startswith(("Artėjantis atsiskaitymas", "Artėjantys atsiskaitymai"))

        try:
            for msg in await channel.pins():
                if _is_moodle_status_msg(msg):
                    return msg
        except Exception:
            pass

        try:
            async for msg in channel.history(limit=15):
                if _is_moodle_status_msg(msg):
                    return msg
        except Exception:
            pass

        return None

    async def check_feeds(self):
        if self._check_lock.locked():
            logger.debug("Moodle šaltinių tikrinimas jau vyksta — praleidžiama")
            return

        async with self._check_lock:
            async with aiosqlite.connect(DB_PATH) as db:
                db.row_factory = aiosqlite.Row
                async with db.execute("SELECT * FROM feeds ORDER BY id") as cursor:
                    feeds = await cursor.fetchall()

                if not feeds:
                    logger.debug("Moodle šaltinių tikrinimas: sukonfigūruotų šaltinių nėra")
                    return

                logger.info("Pradedamas Moodle šaltinių tikrinimas (iš viso šaltinių: %d)", len(feeds))
                now = datetime.now(LOCAL_TZ)

                grouped_feeds: dict[tuple[int, int], list[aiosqlite.Row]] = {}
                for feed in feeds:
                    key = (feed["guild_id"], feed["channel_id"])
                    grouped_feeds.setdefault(key, []).append(feed)

                for (guild_id, channel_id), ch_feeds in grouped_feeds.items():
                    guild = self.get_guild(guild_id)
                    guild_str = fmt_guild(guild, guild_id)
                    channel = self.get_channel(channel_id)
                    if channel is None:
                        try:
                            channel = await self.fetch_channel(channel_id)
                        except Exception as exc:
                            logger.warning(
                                "[%s] Nepavyko rasti kanalo %s (%d šaltiniams): %s",
                                guild_str,
                                channel_id,
                                len(ch_feeds),
                                exc,
                            )
                            continue

                    all_thresholds: set[int] = set()
                    collected_events: list[dict] = []
                    seen_event_keys: set[tuple[str, int]] = set()
                    successful_fetches = 0

                    for feed in ch_feeds:
                        for x in feed["alert_days"].split(","):
                            if x.isdigit():
                                all_thresholds.add(int(x))

                        try:
                            events = await fetch_and_parse_ics(feed["url"])
                            await save_known_courses(guild_id, events)
                            successful_fetches += 1
                        except Exception as exc:
                            logger.error(
                                "[%s] Klaida tikrinant Moodle šaltinį ID=%s '%s' (%s): %s",
                                guild_str,
                                feed["id"],
                                feed["name"],
                                mask_url(feed["url"]),
                                exc,
                            )
                            continue

                        for ev in events:
                            if (ev["deadline"] - now).total_seconds() <= 0:
                                continue
                            dl_ts = int(ev["deadline"].timestamp())
                            dedup_key = (ev["uid"], dl_ts)
                            if dedup_key in seen_event_keys:
                                continue
                            seen_event_keys.add(dedup_key)

                            ev_copy = dict(ev)
                            ev_copy["feed_name"] = feed["name"]
                            collected_events.append(ev_copy)

                    if successful_fetches == 0:
                        logger.warning(
                            "[%s] Nepavyko nuskaityti nė vieno šaltinio kanalui %s — žinutė paliekama nepakeista",
                            guild_str,
                            channel_id,
                        )
                        continue

                    collected_events.sort(key=lambda e: e["deadline"])
                    top_events = collected_events[:3]
                    thresholds_sorted = sorted(all_thresholds, reverse=True)

                    embed = self.build_moodle_board_embed(
                        top_events=top_events,
                        thresholds=thresholds_sorted,
                        feed_count=len(ch_feeds),
                        now=now,
                    )
                    view = self.build_moodle_board_view(top_events)

                    candidate_msg_ids: list[int] = []
                    async with db.execute(
                        """
                        SELECT message_id FROM pinned_board_state
                        WHERE guild_id = ? AND channel_id = ?
                        """,
                        (guild_id, channel_id),
                    ) as cursor:
                        state_row = await cursor.fetchone()
                        if state_row and state_row["message_id"] is not None:
                            candidate_msg_ids.append(state_row["message_id"])

                    for f_row in ch_feeds:
                        mid = f_row["pinned_message_id"]
                        if mid is not None and mid not in candidate_msg_ids:
                            candidate_msg_ids.append(mid)

                    target_msg: discord.Message | None = None
                    extra_msg_ids: list[int] = []

                    for mid in candidate_msg_ids:
                        try:
                            fetched = await channel.fetch_message(mid)
                            if target_msg is None:
                                target_msg = fetched
                            else:
                                extra_msg_ids.append(mid)
                        except discord.NotFound:
                            continue
                        except Exception as exc:
                            logger.warning(
                                "[%s] Klaida tikrinant žinutę %s kanale %s: %s",
                                guild_str,
                                mid,
                                channel_id,
                                exc,
                            )

                    for extra_id in extra_msg_ids:
                        try:
                            extra_msg = await channel.fetch_message(extra_id)
                            if extra_msg.pinned:
                                await extra_msg.unpin(reason="Sujungta į 1 bendrą Moodle žinutę")
                        except Exception:
                            pass

                    if target_msg is None:
                        target_msg = await self._adopt_existing_feed_message(channel)
                        if target_msg is not None:
                            logger.info(
                                "[%s] Perimta esama boto žinutė %s kanale %s",
                                guild_str,
                                target_msg.id,
                                channel_id,
                            )

                    try:
                        if target_msg is not None:
                            await target_msg.edit(embed=embed, view=view)
                            await self._pin_message_safely(channel, target_msg, guild_str)
                        else:
                            target_msg = await channel.send(embed=embed, view=view)
                            await self._pin_message_safely(channel, target_msg, guild_str)
                    except Exception as exc:
                        logger.error(
                            "[%s] Nepavyko atnaujinti/išsiųsti bendros Moodle žinutės kanale %s: %s",
                            guild_str,
                            channel_id,
                            exc,
                        )
                        continue

                    prev_events_json = ""
                    async with db.execute(
                        """
                        SELECT events_json FROM pinned_board_state
                        WHERE guild_id = ? AND channel_id = ?
                        """,
                        (guild_id, channel_id),
                    ) as cursor:
                        prev_row = await cursor.fetchone()
                        if prev_row:
                            prev_events_json = prev_row["events_json"]

                    serialized_top = json.dumps(
                        [
                            {
                                "uid": ev["uid"],
                                "summary": ev["summary"],
                                "description": ev["description"],
                                "course": ev["course"],
                                "feed_name": ev["feed_name"],
                                "deadline_ts": int(ev["deadline"].timestamp()),
                            }
                            for ev in top_events
                        ],
                        ensure_ascii=False,
                    )

                    first_uid = top_events[0]["uid"] if top_events else None
                    first_deadline_ts = (
                        int(top_events[0]["deadline"].timestamp()) if top_events else None
                    )

                    await db.execute(
                        """
                        INSERT INTO pinned_board_state (guild_id, channel_id, message_id, events_json)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(guild_id, channel_id) DO UPDATE SET
                            message_id = excluded.message_id,
                            events_json = excluded.events_json
                        """,
                        (guild_id, channel_id, target_msg.id, serialized_top),
                    )
                    await db.execute(
                        """
                        UPDATE feeds
                        SET pinned_message_id = ?, current_event_uid = ?, current_deadline_ts = ?
                        WHERE guild_id = ? AND channel_id = ?
                        """,
                        (target_msg.id, first_uid, first_deadline_ts, guild_id, channel_id),
                    )
                    await db.commit()

                    if prev_events_json != serialized_top:
                        summaries = ", ".join(ev["summary"] for ev in top_events) or "nėra"
                        logger.info(
                            "[%s] Bendra Moodle žinutė (msg=%s, kanalas=%s, šaltinių=%d) atnaujinta -> TOP 3: %s",
                            guild_str,
                            target_msg.id,
                            channel_id,
                            len(ch_feeds),
                            summaries,
                        )

                logger.info("Moodle šaltinių tikrinimas baigtas")


if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise RuntimeError("Nenurodytas DISCORD_TOKEN aplinkos kintamasis.")
    bot = MoodleBot()
    bot.run(DISCORD_TOKEN, log_handler=None)
