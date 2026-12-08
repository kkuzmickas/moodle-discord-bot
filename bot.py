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
from datetime import date, datetime, timedelta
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
MAX_TEMP_TIMEOUT_MIN = 14 * 24 * 60  # 14 days (20160 min)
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


def parse_iso_date(raw: str) -> date | None:
    """Iš pilno formato datos 'YYYY-MM-DD' (pvz. '2026-12-14') grąžina date objektą."""
    text = raw.strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return None


def parse_assessment_deadline(raw: str) -> datetime | None:
    """
    Iš pilno formato datos 'YYYY-MM-DD' (pvz. '2026-12-14') arba 'YYYY-MM-DD HH:MM'
    grąžina lokalios laiko juostos datetime objektą (jei laikas nenurodytas – 23:59).
    """
    text = raw.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            dt = datetime.strptime(text, "%Y-%m-%d")
            return datetime(dt.year, dt.month, dt.day, 23, 59, tzinfo=LOCAL_TZ)
        except ValueError:
            return None

    if re.fullmatch(r"\d{4}-\d{2}-\d{2}\s+([01]?\d|2[0-3]):[0-5]\d", text):
        try:
            parts = text.split()
            d_part = datetime.strptime(parts[0], "%Y-%m-%d").date()
            hh_mm = parse_hhmm(parts[1])
            if not hh_mm:
                return None
            hour, minute = map(int, hh_mm.split(":"))
            return datetime(d_part.year, d_part.month, d_part.day, hour, minute, tzinfo=LOCAL_TZ)
        except ValueError:
            return None

    return None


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


def build_assessments_board_view(top3: list[dict]) -> discord.ui.View | None:
    """Sukuria mygtukus 'N. Aprašymas' tiems TOP 3 atsiskaitymams, kurie turi aprašymą."""
    view = discord.ui.View(timeout=None)
    has_buttons = False

    for idx, ev in enumerate(top3, start=1):
        desc = (ev.get("description") or "").strip()
        if not desc:
            continue
        view.add_item(
            discord.ui.Button(
                label=f"{idx}. Aprašymas",
                emoji="📄",
                style=discord.ButtonStyle.secondary,
                custom_id=f"assessment_desc:{idx}",
            )
        )
        has_buttons = True

    return view if has_buttons else None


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


async def fetch_guild_manual_events(guild_id: int, now: datetime) -> list[dict]:
    """Nuskaito aktyvius ranka įvestus serverio atsiskaitymus bendram sąrašui."""
    now_ts = int(now.timestamp())
    manual_events: list[dict] = []

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT id, module_name, assessment_type, title, deadline_ts, description
            FROM manual_assessments
            WHERE guild_id = ? AND deadline_ts > ?
            ORDER BY deadline_ts ASC
            """,
            (guild_id, now_ts),
        ) as cursor:
            rows = await cursor.fetchall()

    for row in rows:
        dl_dt = datetime.fromtimestamp(row["deadline_ts"], tz=LOCAL_TZ)
        manual_events.append(
            {
                "uid": f"manual-{row['id']}",
                "summary": f"{row['title']} ({row['assessment_type']})",
                "description": (row["description"] or "").strip(),
                "course": row["module_name"],
                "feed_name": "Rankinis įrašas",
                "deadline": dl_dt,
            }
        )

    return manual_events


ASSESSMENT_TYPE_CHOICES = [
    app_commands.Choice(name="Lab work (Laboratorinis darbas)", value="Laboratorinis darbas"),
    app_commands.Choice(name="Colloquium (Kolokviumas)", value="Kolokviumas"),
    app_commands.Choice(name="Test (Kontrolinis darbas)", value="Kontrolinis darbas"),
    app_commands.Choice(name="Midterm exam (Tarpinis egzaminas)", value="Tarpinis egzaminas"),
    app_commands.Choice(
        name="Final exam (Pagrindinis galutinis atsiskaitymas)",
        value="Pagrindinis galutinis atsiskaitymas",
    ),
    app_commands.Choice(
        name="Practical / Exercise (Pratybos / Praktinis darbas)",
        value="Pratybos / Praktinis darbas",
    ),
    app_commands.Choice(
        name="Project / Homework (Projektas / Namų darbas)",
        value="Projektas / Namų darbas",
    ),
    app_commands.Choice(name="Other (Kita)", value="Kita"),
]


async def apply_assessment_overrides(guild_id: int, events: list[dict]) -> list[dict]:
    """Pritaiko rankiniu būdu redaguotus laukus automatiniams Moodle (.ics) atsiskaitymams."""
    if not events:
        return []

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT event_uid, module_name, title, deadline_ts, description
            FROM assessment_overrides
            WHERE guild_id = ?
            """,
            (guild_id,),
        ) as cursor:
            rows = await cursor.fetchall()

    if not rows:
        return [dict(ev) for ev in events]

    overrides_by_uid = {row["event_uid"]: row for row in rows}
    result: list[dict] = []
    for ev in events:
        updated = dict(ev)
        ov = overrides_by_uid.get(ev.get("uid", ""))
        if ov is not None:
            if ov["module_name"] is not None:
                updated["course"] = ov["module_name"]
            if ov["title"] is not None:
                updated["summary"] = ov["title"]
            if ov["deadline_ts"] is not None:
                updated["deadline"] = datetime.fromtimestamp(ov["deadline_ts"], tz=LOCAL_TZ)
            if ov["description"] is not None:
                updated["description"] = ov["description"]
        result.append(updated)

    return result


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
    target_date: date,
    day_events: list[dict],
    is_tomorrow: bool,
    now: datetime,
    custom_label: str | None = None,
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
    label = (
        custom_label
        if custom_label is not None
        else ("Rytojaus tvarkaraštis" if is_tomorrow else "Šiandienos tvarkaraštis")
    )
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


async def schedule_day_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """Offers quick presets (Today, Tomorrow, Final exams) and full YYYY-MM-DD date input."""
    now = datetime.now(LOCAL_TZ)
    today_iso = now.strftime("%Y-%m-%d")
    tomorrow_iso = (now + timedelta(days=1)).strftime("%Y-%m-%d")

    presets: list[tuple[str, str]] = [
        (f"Today ({today_iso})", "today"),
        (f"Tomorrow ({tomorrow_iso})", "tomorrow"),
        ("Final exams (session)", "exams"),
    ]

    cleaned = current.strip()
    if not cleaned:
        return [app_commands.Choice(name=label, value=val) for label, val in presets]

    lowered = cleaned.lower()
    results: list[app_commands.Choice[str]] = [
        app_commands.Choice(name=label, value=val)
        for label, val in presets
        if lowered in label.lower() or lowered in val
    ]

    parsed = parse_iso_date(cleaned)
    if parsed is not None:
        iso_val = parsed.strftime("%Y-%m-%d")
        if not any(c.value == iso_val for c in results):
            results.insert(0, app_commands.Choice(name=f"Date: {iso_val}", value=iso_val))
    elif re.fullmatch(r"\d{4}-\d{0,2}-?\d{0,2}", cleaned):
        for sample_iso in (today_iso, tomorrow_iso):
            if sample_iso.startswith(cleaned) and not any(
                c.value == sample_iso for c in results
            ):
                results.append(
                    app_commands.Choice(name=f"Date: {sample_iso}", value=sample_iso)
                )

    return results[:25]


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
        description="View your classes for today, tomorrow, a specific date (YYYY-MM-DD), or final exams",
    )
    @app_commands.describe(
        day="Select today/tomorrow/exams or enter a full date (e.g., 2026-12-14)"
    )
    @app_commands.autocomplete(day=schedule_day_autocomplete)
    async def view_schedule(self, interaction: discord.Interaction, day: str = "today"):
        day_clean = day.strip().lower()
        now = datetime.now(LOCAL_TZ)

        custom_date: date | None = None
        if day_clean not in ("today", "tomorrow", "exams"):
            custom_date = parse_iso_date(day_clean)
            if custom_date is None:
                await interaction.response.send_message(
                    "Invalid `day` value. Choose `today`, `tomorrow`, `exams`, or enter a full date in `YYYY-MM-DD` format (e.g., `2026-12-14`).",
                    ephemeral=True,
                )
                return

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
        if day_clean == "exams":
            upcoming_exams = [
                ev for ev in events if ev["is_final_exam"] and ev["end"] > now
            ]
            embed = build_final_exams_embed(upcoming_exams, now)
            guild_ack = "Final exams list sent to your DMs (previous message replaced)."
        else:
            if custom_date is not None:
                target_date = custom_date
                is_tomorrow = target_date == (now + timedelta(days=1)).date()
                if target_date == now.date():
                    custom_label = "Šiandienos tvarkaraštis"
                elif is_tomorrow:
                    custom_label = "Rytojaus tvarkaraštis"
                else:
                    custom_label = "Tvarkaraštis"
            else:
                is_tomorrow = day_clean == "tomorrow"
                target_date = (now + timedelta(days=1)).date() if is_tomorrow else now.date()
                custom_label = None

            day_events = [ev for ev in events if ev["start"].date() == target_date]
            embed = build_daily_schedule_embed(
                target_date,
                day_events,
                is_tomorrow,
                now,
                custom_label=custom_label,
            )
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
            description="Manage Moodle assessment notifications",
            guild_only=True,
        )
        self.bot = bot

    @app_commands.command(
        name="add",
        description="Open a form to add a new Moodle .ics calendar feed",
    )
    @app_commands.describe(
        channel="Text channel where the shared top 3 upcoming assessments message will be pinned",
        days="Day thresholds before deadline for color/alert status (e.g., 7, 3, 1)",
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
        description="List all Moodle calendar feeds configured in this server",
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
        description="Remove a Moodle calendar feed by its ID",
    )
    @app_commands.describe(id="Feed ID from /moodle list")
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
        description="Show upcoming assessments from all feeds and manual entries",
    )
    @app_commands.describe(days="Number of days ahead to display (default: 14)")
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

        now = datetime.now(LOCAL_TZ)
        collected = []

        if interaction.guild_id:
            for ev in await fetch_guild_manual_events(interaction.guild_id, now):
                delta = ev["deadline"] - now
                if 0 <= delta.total_seconds() <= days * 86400:
                    collected.append((ev["deadline"], ev["feed_name"], ev))

        if not feeds and not collected:
            await interaction.followup.send(
                "Pirmiausia pridėkite nuorodą per `/moodle add` arba atsiskaitymą per `/assessment add`.",
                ephemeral=True,
            )
            return

        for feed in feeds:
            try:
                raw_events = await fetch_and_parse_ics(feed["url"])
                if interaction.guild_id:
                    await save_known_courses(interaction.guild_id, raw_events)
                    events = await apply_assessment_overrides(interaction.guild_id, raw_events)
                else:
                    events = raw_events

                for ev in events:
                    delta = ev["deadline"] - now
                    if 0 <= delta.total_seconds() <= days * 86400:
                        ev_copy = dict(ev)
                        ev_copy["feed_name"] = feed["name"]
                        collected.append((ev_copy["deadline"], feed["name"], ev_copy))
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
            source_label = ev.get("course") or feed_name
            lines.append(
                f"• **{ev['summary']}**\n"
                f"  Modulis / šaltinis: {source_label} | Terminas: <t:{ts}:F> (<t:{ts}:R>)"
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
    """Suggests module names extracted from Moodle calendars."""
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


def _make_ics_choice_value(uid: str) -> str:
    """Sukuria iki 100 simbolių ilgio pasirinkimo reikšmę Moodle įvykiui."""
    direct = f"ics:{uid}"
    if len(direct) <= 100:
        return direct
    digest = hashlib.sha256(uid.encode("utf-8")).hexdigest()[:32]
    return f"ics_sha:{digest}"


async def assessment_edit_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """Siūlo tiek ranka įvestus, tiek automatinius Moodle atsiskaitymus redagavimui."""
    if not interaction.guild_id:
        return []

    now = datetime.now(LOCAL_TZ)
    now_ts = int(now.timestamp())
    lowered = current.strip().lower()
    choices: list[app_commands.Choice[str]] = []

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT id, module_name, assessment_type, title, deadline_ts
            FROM manual_assessments
            WHERE guild_id = ? AND deadline_ts > ?
            ORDER BY deadline_ts ASC
            """,
            (interaction.guild_id, now_ts),
        ) as cursor:
            manual_rows = await cursor.fetchall()

    for r in manual_rows:
        dt_str = datetime.fromtimestamp(r["deadline_ts"], tz=LOCAL_TZ).strftime("%Y-%m-%d")
        label = f"[Rankinis #{r['id']}] {r['module_name']} — {r['title']} ({dt_str})"
        if not lowered or lowered in label.lower() or lowered == str(r["id"]):
            choices.append(
                app_commands.Choice(name=label[:100], value=f"manual:{r['id']}")
            )

    bot = interaction.client
    cached_events: list[dict] = []
    if isinstance(bot, MoodleBot):
        cached_events = bot._cached_feed_events.get(interaction.guild_id, [])

    seen_uids: set[str] = set()
    for ev in sorted(cached_events, key=lambda e: e["deadline"]):
        uid = ev.get("uid", "")
        if not uid or uid in seen_uids or ev["deadline"] <= now:
            continue
        seen_uids.add(uid)
        dt_str = ev["deadline"].strftime("%Y-%m-%d")
        mod_prefix = f"{ev['course']} — " if ev.get("course") else ""
        label = f"[Moodle] {mod_prefix}{ev['summary']} ({dt_str})"
        if not lowered or lowered in label.lower() or lowered in uid.lower():
            choices.append(
                app_commands.Choice(
                    name=label[:100],
                    value=_make_ics_choice_value(uid),
                )
            )

    return choices[:25]


class EditAssessmentModal(discord.ui.Modal, title="Redaguoti atsiskaitymą"):
    def __init__(
        self,
        bot: "MoodleBot",
        target_kind: str,
        target_key: str,
        current_module: str,
        current_type: str,
        current_title: str,
        current_date_str: str,
        current_description: str,
    ):
        super().__init__()
        self.bot = bot
        self.target_kind = target_kind  # "manual" arba "ics"
        self.target_key = target_key    # manual_id arba event_uid

        self.module_input = discord.ui.TextInput(
            label="Modulis / šaltinis",
            default=current_module[:100],
            required=True,
            max_length=100,
        )
        self.add_item(self.module_input)

        if target_kind == "manual":
            self.type_input = discord.ui.TextInput(
                label="Atsiskaitymo rūšis",
                default=current_type[:100],
                required=True,
                max_length=100,
            )
            self.add_item(self.type_input)
        else:
            self.type_input = None

        self.title_input = discord.ui.TextInput(
            label="Atsiskaitymo pavadinimas",
            default=current_title[:150],
            required=True,
            max_length=150,
        )
        self.add_item(self.title_input)

        self.date_input = discord.ui.TextInput(
            label="Terminas (YYYY-MM-DD arba YYYY-MM-DD HH:MM)",
            default=current_date_str[:32],
            required=True,
            max_length=32,
        )
        self.add_item(self.date_input)

        self.desc_input = discord.ui.TextInput(
            label="Aprašymas (nebūtina)",
            style=discord.TextStyle.paragraph,
            default=current_description[:3500] if current_description else None,
            required=False,
            max_length=3500,
        )
        self.add_item(self.desc_input)

    async def on_submit(self, interaction: discord.Interaction):
        if not interaction.guild_id:
            await interaction.response.send_message(
                "Ši komanda veikia tik Discord serveryje.", ephemeral=True
            )
            return

        guild_str = fmt_guild(interaction.guild, interaction.guild_id)
        new_module = self.module_input.value.strip()[:100]
        new_title = self.title_input.value.strip()[:150]
        new_desc = (self.desc_input.value or "").strip()[:3500]
        new_type = (
            self.type_input.value.strip()[:100]
            if self.type_input is not None
            else ""
        )

        if not new_module or not new_title or (self.type_input is not None and not new_type):
            await interaction.response.send_message(
                "Modulio, rūšies ir pavadinimo laukai negali būti tušti.",
                ephemeral=True,
            )
            return

        deadline_dt = parse_assessment_deadline(self.date_input.value)
        if deadline_dt is None:
            await interaction.response.send_message(
                "Neteisingas datos formatas. Naudokite `YYYY-MM-DD` arba `YYYY-MM-DD HH:MM` (pvz., `2026-12-14` arba `2026-12-14 14:30`).",
                ephemeral=True,
            )
            return

        now = datetime.now(LOCAL_TZ)
        if deadline_dt <= now:
            await interaction.response.send_message(
                "Nurodyta atsiskaitymo data jau yra praėjusi. Įveskite būsimą datą.",
                ephemeral=True,
            )
            return

        deadline_ts = int(deadline_dt.timestamp())
        now_ts = int(now.timestamp())

        await interaction.response.defer(ephemeral=True)

        async with aiosqlite.connect(DB_PATH) as db:
            if self.target_kind == "manual":
                manual_id = int(self.target_key)
                cursor = await db.execute(
                    """
                    UPDATE manual_assessments
                    SET module_name = ?, assessment_type = ?, title = ?, deadline_ts = ?, description = ?
                    WHERE id = ? AND guild_id = ?
                    """,
                    (
                        new_module,
                        new_type,
                        new_title,
                        deadline_ts,
                        new_desc,
                        manual_id,
                        interaction.guild_id,
                    ),
                )
                if cursor.rowcount == 0:
                    await interaction.followup.send(
                        f"Rankinis atsiskaitymas su ID `{manual_id}` nerastas.",
                        ephemeral=True,
                    )
                    return
            else:
                await db.execute(
                    """
                    INSERT INTO assessment_overrides
                    (guild_id, event_uid, module_name, title, deadline_ts, description, updated_by, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(guild_id, event_uid) DO UPDATE SET
                        module_name = excluded.module_name,
                        title = excluded.title,
                        deadline_ts = excluded.deadline_ts,
                        description = excluded.description,
                        updated_by = excluded.updated_by,
                        updated_at = excluded.updated_at
                    """,
                    (
                        interaction.guild_id,
                        self.target_key,
                        new_module,
                        new_title,
                        deadline_ts,
                        new_desc,
                        interaction.user.id,
                        now_ts,
                    ),
                )

            await db.execute(
                """
                INSERT OR IGNORE INTO known_courses (guild_id, course_name)
                VALUES (?, ?)
                """,
                (interaction.guild_id, new_module),
            )
            await db.commit()

        logger.info(
            "[%s] %s redagavo atsiskaitymą (%s:%s): [%s] %s — terminas %s",
            guild_str,
            interaction.user,
            self.target_kind,
            self.target_key,
            new_module,
            new_title,
            deadline_dt.strftime("%Y-%m-%d %H:%M"),
        )

        await self.bot.check_feeds()

        type_line = f"\n• **Rūšis:** {new_type}" if self.target_kind == "manual" else ""
        desc_preview = (
            f"\n• **Aprašymas:** {new_desc[:200]}{'...' if len(new_desc) > 200 else ''}"
            if new_desc
            else ""
        )
        await interaction.followup.send(
            f"Atsiskaitymas sėkmingai atnaujintas:\n"
            f"• **Modulis / šaltinis:** {new_module}{type_line}\n"
            f"• **Pavadinimas:** {new_title}\n"
            f"• **Terminas:** <t:{deadline_ts}:F> (<t:{deadline_ts}:R>){desc_preview}",
            ephemeral=True,
        )


class AssessmentGroup(app_commands.Group):
    def __init__(self, bot: "MoodleBot"):
        super().__init__(
            name="assessment",
            description="Manage manually added and edited assessments (included in the shared board)",
            guild_only=True,
        )
        self.bot = bot

    @app_commands.command(
        name="add",
        description="Manually add an assessment to the shared upcoming list",
    )
    @app_commands.describe(
        module="Module/course name (suggested from Moodle feeds or enter manually)",
        type="Assessment type (KTU AIS categories)",
        title="Assessment title (e.g., Lab Work 1)",
        date="Due date in full YYYY-MM-DD or YYYY-MM-DD HH:MM format (e.g., 2026-12-14)",
        description="Detailed assessment description: topics, notes, etc. (optional)",
    )
    @app_commands.autocomplete(module=course_name_autocomplete)
    @app_commands.choices(type=ASSESSMENT_TYPE_CHOICES)
    async def add_manual_assessment(
        self,
        interaction: discord.Interaction,
        module: str,
        type: str,
        title: str,
        date: str,
        description: str | None = None,
    ):
        if not interaction.guild_id or not interaction.channel_id:
            await interaction.response.send_message(
                "Ši komanda veikia tik Discord serveryje.", ephemeral=True
            )
            return

        guild_str = fmt_guild(interaction.guild, interaction.guild_id)
        clean_module = module.strip()[:100]
        clean_title = title.strip()[:150]
        clean_desc = (description or "").strip()[:3500]

        if not clean_module or not clean_title:
            await interaction.response.send_message(
                "Modulio ir atsiskaitymo pavadinimai negali būti tušti.",
                ephemeral=True,
            )
            return

        deadline_dt = parse_assessment_deadline(date)
        if deadline_dt is None:
            await interaction.response.send_message(
                "Neteisingas datos formatas. Įveskite pilnu formatu `YYYY-MM-DD` arba `YYYY-MM-DD HH:MM` (pvz., `2026-12-14`).",
                ephemeral=True,
            )
            return

        now = datetime.now(LOCAL_TZ)
        if deadline_dt <= now:
            await interaction.response.send_message(
                "Nurodyta atsiskaitymo data jau yra praėjusi. Įveskite būsimą datą (pvz., `2026-12-14`).",
                ephemeral=True,
            )
            return

        deadline_ts = int(deadline_dt.timestamp())
        now_ts = int(now.timestamp())

        await interaction.response.defer(ephemeral=True)

        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                """
                INSERT INTO manual_assessments
                (guild_id, channel_id, module_name, assessment_type, title, deadline_ts, description, created_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    interaction.guild_id,
                    interaction.channel_id,
                    clean_module,
                    type,
                    clean_title,
                    deadline_ts,
                    clean_desc,
                    interaction.user.id,
                    now_ts,
                ),
            )
            assessment_id = cursor.lastrowid

            await db.execute(
                """
                INSERT OR IGNORE INTO known_courses (guild_id, course_name)
                VALUES (?, ?)
                """,
                (interaction.guild_id, clean_module),
            )
            await db.commit()

        logger.info(
            "[%s] %s pridėjo rankinį atsiskaitymą ID=%s: [%s] %s (%s) — data %s",
            guild_str,
            interaction.user,
            assessment_id,
            clean_module,
            clean_title,
            type,
            deadline_dt.strftime("%Y-%m-%d %H:%M"),
        )

        await self.bot.check_feeds()

        desc_preview = (
            f"\n• **Aprašymas:** {clean_desc[:200]}{'...' if len(clean_desc) > 200 else ''}"
            if clean_desc
            else ""
        )
        await interaction.followup.send(
            f"Atsiskaitymas sėkmingai pridėtas į bendrą sąrašą (ID: `{assessment_id}`):\n"
            f"• **Modulis:** {clean_module}\n"
            f"• **Rūšis:** {type}\n"
            f"• **Pavadinimas:** {clean_title}\n"
            f"• **Data:** <t:{deadline_ts}:F> (<t:{deadline_ts}:R>){desc_preview}",
            ephemeral=True,
        )

    @app_commands.command(
        name="edit",
        description="Edit a manually added or Moodle (.ics) assessment",
    )
    @app_commands.describe(
        assessment="Select the assessment to edit (manual or Moodle)",
        module="New module/course name (leave empty to keep or edit in popup form)",
        type="New assessment type (for manual assessments)",
        title="New assessment title",
        date="New deadline in YYYY-MM-DD or YYYY-MM-DD HH:MM format",
        description="New description text",
        reset_override="Revert manual edits on an automatic Moodle assessment back to original .ics data",
    )
    @app_commands.autocomplete(
        assessment=assessment_edit_autocomplete,
        module=course_name_autocomplete,
    )
    @app_commands.choices(type=ASSESSMENT_TYPE_CHOICES)
    async def edit_assessment(
        self,
        interaction: discord.Interaction,
        assessment: str,
        module: str | None = None,
        type: str | None = None,
        title: str | None = None,
        date: str | None = None,
        description: str | None = None,
        reset_override: bool = False,
    ):
        if not interaction.guild_id:
            await interaction.response.send_message(
                "Ši komanda veikia tik Discord serveryje.", ephemeral=True
            )
            return

        guild_str = fmt_guild(interaction.guild, interaction.guild_id)
        raw_val = assessment.strip()

        target_kind: str | None = None
        target_key: str | None = None

        if raw_val.startswith("manual:") and raw_val[7:].isdigit():
            target_kind = "manual"
            target_key = raw_val[7:]
        elif raw_val.isdigit():
            target_kind = "manual"
            target_key = raw_val
        elif raw_val.startswith("ics:"):
            target_kind = "ics"
            target_key = raw_val[4:]
        elif raw_val.startswith("ics_sha:"):
            target_digest = raw_val[8:]
            for ev in self.bot._cached_feed_events.get(interaction.guild_id, []):
                uid = ev.get("uid", "")
                if hashlib.sha256(uid.encode("utf-8")).hexdigest()[:32] == target_digest:
                    target_kind = "ics"
                    target_key = uid
                    break

        if not target_kind or not target_key:
            await interaction.response.send_message(
                "Pasirinkite atsiskaitymą iš sąrašo arba įveskite rankinio atsiskaitymo ID iš `/assessment list`.",
                ephemeral=True,
            )
            return

        # Jei pasirinkta atšaukti Moodle įrašo redagavimą
        if reset_override:
            if target_kind != "ics":
                await interaction.response.send_message(
                    "`reset_override` veikia tik automatiniams Moodle (`.ics`) atsiskaitymams.",
                    ephemeral=True,
                )
                return

            await interaction.response.defer(ephemeral=True)
            async with aiosqlite.connect(DB_PATH) as db:
                cursor = await db.execute(
                    "DELETE FROM assessment_overrides WHERE guild_id = ? AND event_uid = ?",
                    (interaction.guild_id, target_key),
                )
                await db.commit()

            if cursor.rowcount == 0:
                await interaction.followup.send(
                    "Šis Moodle atsiskaitymas neturėjo rankinių pakeitimų.",
                    ephemeral=True,
                )
                return

            logger.info(
                "[%s] %s atšaukė Moodle atsiskaitymo korekcijas (uid=%s)",
                guild_str,
                interaction.user,
                target_key,
            )
            await self.bot.check_feeds()
            await interaction.followup.send(
                "Moodle atsiskaitymo pakeitimai atšaukti — grąžinti pradiniai `.ics` duomenys.",
                ephemeral=True,
            )
            return

        has_inline_edits = any(
            v is not None for v in (module, type, title, date, description)
        )

        # Jei nepaduoti jokie inline parametrai — atidarome pre-filled Modal
        if not has_inline_edits:
            if target_kind == "manual":
                async with aiosqlite.connect(DB_PATH) as db:
                    db.row_factory = aiosqlite.Row
                    async with db.execute(
                        "SELECT * FROM manual_assessments WHERE id = ? AND guild_id = ?",
                        (int(target_key), interaction.guild_id),
                    ) as cursor:
                        row = await cursor.fetchone()

                if not row:
                    await interaction.response.send_message(
                        f"Rankinis atsiskaitymas su ID `{target_key}` nerastas.",
                        ephemeral=True,
                    )
                    return

                dl_str = datetime.fromtimestamp(row["deadline_ts"], tz=LOCAL_TZ).strftime(
                    "%Y-%m-%d %H:%M"
                )
                modal = EditAssessmentModal(
                    bot=self.bot,
                    target_kind="manual",
                    target_key=target_key,
                    current_module=row["module_name"],
                    current_type=row["assessment_type"],
                    current_title=row["title"],
                    current_date_str=dl_str,
                    current_description=row["description"] or "",
                )
                await interaction.response.send_modal(modal)
                return

            # target_kind == "ics"
            matched_ev = next(
                (
                    ev
                    for ev in self.bot._cached_feed_events.get(interaction.guild_id, [])
                    if ev.get("uid") == target_key
                ),
                None,
            )
            if matched_ev is None:
                # Jei podėlis dar tuščias, užkrauname šaltinius
                await self.bot.check_feeds()
                matched_ev = next(
                    (
                        ev
                        for ev in self.bot._cached_feed_events.get(interaction.guild_id, [])
                        if ev.get("uid") == target_key
                    ),
                    None,
                )

            if matched_ev is None:
                await interaction.response.send_message(
                    "Nepavyko rasti nurodyto Moodle atsiskaitymo. Pasirinkite jį iš sąrašo iš naujo.",
                    ephemeral=True,
                )
                return

            dl_str = matched_ev["deadline"].strftime("%Y-%m-%d %H:%M")
            modal = EditAssessmentModal(
                bot=self.bot,
                target_kind="ics",
                target_key=target_key,
                current_module=matched_ev.get("course") or matched_ev.get("feed_name") or "",
                current_type="",
                current_title=matched_ev["summary"],
                current_date_str=dl_str,
                current_description=matched_ev.get("description") or "",
            )
            await interaction.response.send_modal(modal)
            return

        # Inline parametrų redagavimas
        new_deadline_ts: int | None = None
        if date is not None:
            deadline_dt = parse_assessment_deadline(date)
            if deadline_dt is None:
                await interaction.response.send_message(
                    "Neteisingas datos formatas. Naudokite `YYYY-MM-DD` arba `YYYY-MM-DD HH:MM` (pvz., `2026-12-14`).",
                    ephemeral=True,
                )
                return
            if deadline_dt <= datetime.now(LOCAL_TZ):
                await interaction.response.send_message(
                    "Nurodyta atsiskaitymo data jau yra praėjusi.",
                    ephemeral=True,
                )
                return
            new_deadline_ts = int(deadline_dt.timestamp())

        clean_module = module.strip()[:100] if module is not None else None
        clean_title = title.strip()[:150] if title is not None else None
        clean_desc = description.strip()[:3500] if description is not None else None

        if clean_module == "" or clean_title == "":
            await interaction.response.send_message(
                "Modulio ir pavadinimo reikšmės negali būti tuščios.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        now_ts = int(datetime.now(LOCAL_TZ).timestamp())

        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            if target_kind == "manual":
                async with db.execute(
                    "SELECT * FROM manual_assessments WHERE id = ? AND guild_id = ?",
                    (int(target_key), interaction.guild_id),
                ) as cursor:
                    row = await cursor.fetchone()

                if not row:
                    await interaction.followup.send(
                        f"Rankinis atsiskaitymas su ID `{target_key}` nerastas.",
                        ephemeral=True,
                    )
                    return

                final_module = clean_module if clean_module is not None else row["module_name"]
                final_type = type if type is not None else row["assessment_type"]
                final_title = clean_title if clean_title is not None else row["title"]
                final_dl = new_deadline_ts if new_deadline_ts is not None else row["deadline_ts"]
                final_desc = clean_desc if clean_desc is not None else (row["description"] or "")

                await db.execute(
                    """
                    UPDATE manual_assessments
                    SET module_name = ?, assessment_type = ?, title = ?, deadline_ts = ?, description = ?
                    WHERE id = ? AND guild_id = ?
                    """,
                    (
                        final_module,
                        final_type,
                        final_title,
                        final_dl,
                        final_desc,
                        int(target_key),
                        interaction.guild_id,
                    ),
                )
            else:
                if type is not None:
                    await interaction.followup.send(
                        "Automatiniams Moodle (`.ics`) atsiskaitymams `type` laukas netaikomas (įrašykite jį į `title`).",
                        ephemeral=True,
                    )
                    return

                async with db.execute(
                    "SELECT * FROM assessment_overrides WHERE guild_id = ? AND event_uid = ?",
                    (interaction.guild_id, target_key),
                ) as cursor:
                    ov_row = await cursor.fetchone()

                final_module = clean_module if clean_module is not None else (ov_row["module_name"] if ov_row else None)
                final_title = clean_title if clean_title is not None else (ov_row["title"] if ov_row else None)
                final_dl = new_deadline_ts if new_deadline_ts is not None else (ov_row["deadline_ts"] if ov_row else None)
                final_desc = clean_desc if clean_desc is not None else (ov_row["description"] if ov_row else None)

                await db.execute(
                    """
                    INSERT INTO assessment_overrides
                    (guild_id, event_uid, module_name, title, deadline_ts, description, updated_by, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(guild_id, event_uid) DO UPDATE SET
                        module_name = excluded.module_name,
                        title = excluded.title,
                        deadline_ts = excluded.deadline_ts,
                        description = excluded.description,
                        updated_by = excluded.updated_by,
                        updated_at = excluded.updated_at
                    """,
                    (
                        interaction.guild_id,
                        target_key,
                        final_module,
                        final_title,
                        final_dl,
                        final_desc,
                        interaction.user.id,
                        now_ts,
                    ),
                )

            if clean_module:
                await db.execute(
                    "INSERT OR IGNORE INTO known_courses (guild_id, course_name) VALUES (?, ?)",
                    (interaction.guild_id, clean_module),
                )
            await db.commit()

        logger.info(
            "[%s] %s atnaujino atsiskaitymą (%s:%s) per komandos parametrus",
            guild_str,
            interaction.user,
            target_kind,
            target_key,
        )
        await self.bot.check_feeds()
        await interaction.followup.send(
            "Atsiskaitymo duomenys atnaujinti ir pritaikyti bendroje lentoje.",
            ephemeral=True,
        )

    @app_commands.command(
        name="list",
        description="List all active manually added and edited assessments in this server",
    )
    async def list_manual_assessments(self, interaction: discord.Interaction):
        if not interaction.guild_id:
            await interaction.response.send_message(
                "Ši komanda veikia tik Discord serveryje.", ephemeral=True
            )
            return

        now_ts = int(datetime.now(LOCAL_TZ).timestamp())
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT * FROM manual_assessments
                WHERE guild_id = ? AND deadline_ts > ?
                ORDER BY deadline_ts ASC
                """,
                (interaction.guild_id, now_ts),
            ) as cursor:
                rows = await cursor.fetchall()

            async with db.execute(
                """
                SELECT * FROM assessment_overrides
                WHERE guild_id = ?
                ORDER BY updated_at DESC
                """,
                (interaction.guild_id,),
            ) as cursor:
                ov_rows = await cursor.fetchall()

        if not rows and not ov_rows:
            await interaction.response.send_message(
                "Šiame serveryje nėra aktyvių ranka įvestų ar redaguotų atsiskaitymų. Naudokite `/assessment add` arba `/assessment edit`.",
                ephemeral=True,
            )
            return

        lines = []
        for row in rows[:15]:
            desc_note = (
                f"\n  Aprašymas: *{row['description'][:100]}{'...' if len(row['description']) > 100 else ''}*"
                if row["description"]
                else ""
            )
            lines.append(
                f"**ID `{row['id']}` — [{row['module_name']}] {row['title']} ({row['assessment_type']})**\n"
                f"  Terminas: <t:{row['deadline_ts']}:F> (<t:{row['deadline_ts']}:R>) • Pridėjo <@{row['created_by']}>{desc_note}"
            )

        if ov_rows:
            if lines:
                lines.append("—\n**Redaguoti automatiniai (Moodle) atsiskaitymai:**")
            else:
                lines.append("**Redaguoti automatiniai (Moodle) atsiskaitymai:**")
            for ov in ov_rows[:10]:
                ov_title = ov["title"] or f"UID `{ov['event_uid']}`"
                ov_mod = f"[{ov['module_name']}] " if ov["module_name"] else ""
                ov_dl = (
                    f" • Naujas terminas: <t:{ov['deadline_ts']}:F>"
                    if ov["deadline_ts"]
                    else ""
                )
                lines.append(
                    f"• **{ov_mod}{ov_title}**{ov_dl} • Redagavo <@{ov['updated_by']}>"
                )

        embed = discord.Embed(
            title="Ranka įvesti ir redaguoti atsiskaitymai",
            description="\n\n".join(lines)[:4000],
            color=discord.Color.blurple(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(
        name="remove",
        description="Remove a manually added assessment by its ID",
    )
    @app_commands.describe(id="Assessment ID from /assessment list")
    async def remove_manual_assessment(self, interaction: discord.Interaction, id: int):
        if not interaction.guild_id:
            await interaction.response.send_message(
                "Ši komanda veikia tik Discord serveryje.", ephemeral=True
            )
            return

        guild_str = fmt_guild(interaction.guild, interaction.guild_id)
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT id, title FROM manual_assessments WHERE id = ? AND guild_id = ?",
                (id, interaction.guild_id),
            ) as cursor:
                row = await cursor.fetchone()

            if not row:
                await interaction.response.send_message(
                    f"Rankinis atsiskaitymas su ID `{id}` nerastas.",
                    ephemeral=True,
                )
                return

            await db.execute(
                "DELETE FROM manual_assessments WHERE id = ? AND guild_id = ?",
                (id, interaction.guild_id),
            )
            await db.commit()

        logger.info(
            "[%s] %s pašalino rankinį atsiskaitymą ID=%s ('%s')",
            guild_str,
            interaction.user,
            id,
            row["title"],
        )
        await interaction.response.send_message(
            f"Atsiskaitymas **{row['title']}** (ID: `{id}`) pašalintas.",
            ephemeral=True,
        )
        await self.bot.check_feeds()


async def duration_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """Suggests popular durations or durations calculated from the entered number."""
    cleaned = current.strip()
    if cleaned.isdigit() and int(cleaned) > 0:
        val = int(cleaned)
        suggestions: list[app_commands.Choice[str]] = []
        if val <= MAX_TEMP_TIMEOUT_MIN:
            suggestions.append(app_commands.Choice(name=f"{val} min", value=f"{val}m"))
        if val * 60 <= MAX_TEMP_TIMEOUT_MIN:
            suggestions.append(app_commands.Choice(name=f"{val} h", value=f"{val}h"))
        if val * 1440 <= MAX_TEMP_TIMEOUT_MIN:
            suggestions.append(app_commands.Choice(name=f"{val} d", value=f"{val}d"))
        if suggestions:
            return suggestions

    presets = [
        ("30 min", "30m"),
        ("1 hour", "1h"),
        ("3 hours", "3h"),
        ("1 day", "1d"),
        ("3 days", "3d"),
        ("7 days", "7d"),
        ("14 days (max)", "14d"),
    ]
    return [
        app_commands.Choice(name=label, value=val)
        for label, val in presets
        if not cleaned or cleaned.lower() in label.lower() or cleaned.lower() in val
    ]


@app_commands.command(
    name="add",
    description="Create temporary text and voice channels for a topic or module",
)
@app_commands.describe(
    name="Channel name (Moodle modules are suggested automatically)",
    duration="Inactivity timeout before deletion (e.g., 30m, 2h, 3d, 14d; max 14d)",
    members="Members and/or roles to grant access to (e.g., @John @Group; empty = everyone)",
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
    description="Add selected members or roles to a temporary text and voice channel",
)
@app_commands.describe(
    members="Members and/or roles to add (e.g., @John @Group)",
    channel="Temporary channel (defaults to the current channel)",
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
    description="Extend the inactivity lifetime of a temporary channel (up to 14 days)",
)
@app_commands.describe(
    duration="New inactivity timeout (e.g., 2h, 3d, 14d or minutes: 120; max 14d)",
    channel="Temporary channel (defaults to the current channel)",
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
            description="Manage bot and temporary channel settings",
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
        description="Set the bot's custom status text (leave empty to clear)",
    )
    @app_commands.describe(
        status="Desired bot status text (max 128 chars; leave empty to clear)",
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
        description="Set the role allowed to modify /config settings",
    )
    @app_commands.describe(
        role="Select a role (leave empty to allow administrators only)",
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
        description="Set the category where new temporary channels are created",
    )
    @app_commands.describe(
        category="Select a category (leave empty to create without a category)",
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
        description="Set inactivity minutes (VC and text) before temporary channels are deleted",
    )
    @app_commands.describe(
        minutes="Minutes of inactivity before deletion (1–20160 min, i.e., up to 14 days)",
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
            "[%s] %s pakeitė numatytąjį laikinų kanalų neaktyvumo laiką į %d min.",
            fmt_guild(interaction.guild),
            interaction.user,
            minutes,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(
        name="view",
        description="View current bot and temporary channel configuration",
    )
    async def view_config(self, interaction: discord.Interaction):
        if not interaction.guild:
            await interaction.response.send_message(
                "Ši komanda veikia tik Discord serveryje.", ephemeral=True
            )
            return

        async with aiosqlite.connect(DB_PATH) as db:
            embed = await self._build_status_embed(db, interaction.guild)

        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(
        name="logs",
        description="View recent bot logs or download the full log file",
    )
    @app_commands.describe(
        lines="Number of recent log lines to display (5–50, default: 25)",
        level="Minimum log level filter",
        as_file="Attach the full bot.log file instead of text preview",
    )
    @app_commands.choices(
        level=[
            app_commands.Choice(name="DEBUG (all entries)", value="DEBUG"),
            app_commands.Choice(name="INFO (default)", value="INFO"),
            app_commands.Choice(name="WARNING (warnings and errors)", value="WARNING"),
            app_commands.Choice(name="ERROR (errors only)", value="ERROR"),
        ]
    )
    async def view_logs(
        self,
        interaction: discord.Interaction,
        lines: app_commands.Range[int, 5, 50] = 25,
        level: str = "INFO",
        as_file: bool = False,
    ):
        if as_file:
            if os.path.exists(LOG_FILE_PATH):
                await interaction.response.send_message(
                    "Pridedamas pilnas boto žurnalo failas:",
                    file=discord.File(LOG_FILE_PATH, filename="bot.log"),
                    ephemeral=True,
                )
            else:
                await interaction.response.send_message(
                    "Žurnalo failas diske dar nesukurtas.",
                    ephemeral=True,
                )
            return

        min_lvl = getattr(logging, level.upper(), logging.INFO)
        entries = memory_log_handler.get_logs(limit=lines, min_level=min_lvl)
        if not entries:
            await interaction.response.send_message(
                f"Žurnalo įrašų su lygiu `{level}` ir aukštesniu nerasta.",
                ephemeral=True,
            )
            return

        raw_block = "\n".join(entries)
        if len(raw_block) > 1900:
            raw_block = "...\n" + raw_block[-1890:]

        await interaction.response.send_message(
            f"**Paskutiniai žurnalo įrašai (`{level}+`):**\n```log\n{raw_block}\n```",
            ephemeral=True,
        )

    @app_commands.command(
        name="message",
        description="Send a custom message through the bot",
    )
    @app_commands.describe(
        text="Message text to send (use \\n for new lines)",
        channel="Target text channel (defaults to the current channel)",
    )
    async def send_bot_message(
        self,
        interaction: discord.Interaction,
        text: str,
        channel: discord.TextChannel | None = None,
    ):
        if not interaction.guild:
            await interaction.response.send_message(
                "Ši komanda veikia tik Discord serveryje.", ephemeral=True
            )
            return

        target_channel = channel or interaction.channel
        if not isinstance(target_channel, discord.TextChannel):
            await interaction.response.send_message(
                "Šiame kanale negalima siųsti teksto žinučių.",
                ephemeral=True,
            )
            return

        formatted_text = text.replace("\\n", "\n")
        if not formatted_text.strip():
            await interaction.response.send_message(
                "Žinutės tekstas negali būti tuščias.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)

        chunks: list[str] = []
        remaining = formatted_text
        while len(remaining) > 2000:
            split_idx = remaining.rfind("\n", 0, 2000)
            if split_idx <= 0:
                split_idx = remaining.rfind(" ", 0, 2000)
            if split_idx <= 0:
                split_idx = 2000
            chunks.append(remaining[:split_idx])
            remaining = remaining[split_idx:].lstrip("\n")
        if remaining:
            chunks.append(remaining)

        try:
            for chunk in chunks:
                await target_channel.send(chunk)
        except discord.Forbidden:
            await interaction.followup.send(
                f"Botas neturi teisės siųsti žinučių į {target_channel.mention}.",
                ephemeral=True,
            )
            return
        except Exception as exc:
            await interaction.followup.send(
                f"Nepavyko išsiųsti žinutės: `{exc}`",
                ephemeral=True,
            )
            return

        logger.info(
            "[%s] %s išsiuntė žinutę per botą į kanalą #%s (%s) (dalių: %d)",
            fmt_guild(interaction.guild),
            interaction.user,
            target_channel.name,
            target_channel.id,
            len(chunks),
        )
        await interaction.followup.send(
            f"Žinutė sėkmingai išsiųsta į {target_channel.mention}.",
            ephemeral=True,
        )


class MoodleBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.members = True
        intents.guilds = True
        intents.voice_states = True
        super().__init__(command_prefix=commands.when_mentioned, intents=intents)
        self._cached_feed_events: dict[int, list[dict]] = {}
        self._cached_board_top3: dict[tuple[int, int], list[dict]] = {}

    async def init_db(self):
        db_dir = os.path.dirname(DB_PATH)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)

        async with aiosqlite.connect(DB_PATH) as db:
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
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS feeds (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    url TEXT NOT NULL,
                    alert_days TEXT NOT NULL,
                    pinned_message_id INTEGER
                )
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS sent_notifications (
                    feed_id INTEGER NOT NULL,
                    event_uid TEXT NOT NULL,
                    threshold_days INTEGER NOT NULL,
                    sent_at INTEGER NOT NULL,
                    PRIMARY KEY (feed_id, event_uid, threshold_days)
                )
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS pinned_board_state (
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    message_id INTEGER,
                    content_hash TEXT,
                    PRIMARY KEY (guild_id, channel_id)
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
                CREATE TABLE IF NOT EXISTS manual_assessments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    module_name TEXT NOT NULL,
                    assessment_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    deadline_ts INTEGER NOT NULL,
                    description TEXT,
                    created_by INTEGER NOT NULL,
                    created_at INTEGER NOT NULL
                )
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS assessment_overrides (
                    guild_id INTEGER NOT NULL,
                    event_uid TEXT NOT NULL,
                    module_name TEXT,
                    title TEXT,
                    deadline_ts INTEGER,
                    description TEXT,
                    updated_by INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (guild_id, event_uid)
                )
                """
            )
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
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS user_schedules (
                    user_id INTEGER PRIMARY KEY,
                    encrypted_code TEXT NOT NULL,
                    daily_enabled INTEGER NOT NULL DEFAULT 1,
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
                    alert_key TEXT NOT NULL,
                    sent_at INTEGER NOT NULL,
                    PRIMARY KEY (user_id, event_uid, alert_key)
                )
                """
            )

            # Saugios migracijos senesnėms DB versijoms
            migrations = [
                "ALTER TABLE guild_config ADD COLUMN temp_timeout_minutes INTEGER NOT NULL DEFAULT 30",
                "ALTER TABLE guild_config ADD COLUMN temp_category_id INTEGER",
                "ALTER TABLE guild_config ADD COLUMN config_role_id INTEGER",
                "ALTER TABLE guild_config ADD COLUMN custom_status TEXT",
                "ALTER TABLE feeds ADD COLUMN pinned_message_id INTEGER",
                "ALTER TABLE pinned_board_state ADD COLUMN message_id INTEGER",
                "ALTER TABLE pinned_board_state ADD COLUMN content_hash TEXT",
                "ALTER TABLE manual_assessments ADD COLUMN description TEXT",
                "ALTER TABLE temp_channels ADD COLUMN empty_since INTEGER",
                "ALTER TABLE temp_channels ADD COLUMN custom_timeout_minutes INTEGER",
                "ALTER TABLE temp_channels ADD COLUMN welcome_message_id INTEGER",
                "ALTER TABLE temp_channels ADD COLUMN creator_id INTEGER",
                "ALTER TABLE user_schedules ADD COLUMN last_dm_msg_id INTEGER",
                "ALTER TABLE user_schedules ADD COLUMN last_schedule_msg_id INTEGER",
                "ALTER TABLE user_schedules ADD COLUMN last_exam_msg_id INTEGER",
            ]
            for stmt in migrations:
                try:
                    await db.execute(stmt)
                except Exception:
                    pass

            # Jei senesnė pinned_board_state lentelė turėjo pasenusią schemą, saugiai ją perkuriame
            async with db.execute("PRAGMA table_info(pinned_board_state)") as cursor:
                pbs_cols = {row[1]: row for row in await cursor.fetchall()}

            expected_pbs = {"guild_id", "channel_id", "message_id", "content_hash"}
            has_incompatible_notnull = any(
                col_name not in expected_pbs and col_info[3] == 1 and col_info[4] is None
                for col_name, col_info in pbs_cols.items()
            )
            if pbs_cols and (has_incompatible_notnull or "content_hash" not in pbs_cols):
                await db.execute("ALTER TABLE pinned_board_state RENAME TO pinned_board_state_old")
                await db.execute(
                    """
                    CREATE TABLE pinned_board_state (
                        guild_id INTEGER NOT NULL,
                        channel_id INTEGER NOT NULL,
                        message_id INTEGER,
                        content_hash TEXT,
                        PRIMARY KEY (guild_id, channel_id)
                    )
                    """
                )
                if "message_id" in pbs_cols:
                    await db.execute(
                        """
                        INSERT OR IGNORE INTO pinned_board_state (guild_id, channel_id, message_id)
                        SELECT guild_id, channel_id, message_id FROM pinned_board_state_old
                        """
                    )
                await db.execute("DROP TABLE pinned_board_state_old")
                logger.info("Atlikta pinned_board_state lentelės migracija")

            await db.commit()
        logger.info("Duomenų bazė paruošta (%s)", DB_PATH)

    async def setup_hook(self):
        await self.init_db()
        self.add_view(build_temp_workspace_view())

        self.tree.add_command(ScheduleGroup(self))
        self.tree.add_command(MoodleGroup(self))
        self.tree.add_command(AssessmentGroup(self))
        self.tree.add_command(ConfigGroup(self))
        self.tree.add_command(create_temp_channels)
        self.tree.add_command(add_temp_members_command)
        self.tree.add_command(extend_temp_channel)

        synced = await self.tree.sync()
        logger.info("Sinchronizuotos %d slash komandos", len(synced))

        self.feed_check_loop.start()
        self.schedule_check_loop.start()
        self.temp_channels_loop.start()

    async def apply_custom_status(self, status: str | None):
        if status:
            await self.change_presence(activity=discord.CustomActivity(name=status))
        else:
            await self.change_presence(activity=None)

    async def on_ready(self):
        logger.info("Botas prisijungė kaip %s (ID: %s)", self.user, self.user.id if self.user else "?")
        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute(
                "SELECT custom_status FROM guild_config WHERE custom_status IS NOT NULL LIMIT 1"
            ) as cursor:
                row = await cursor.fetchone()
        if row and row[0]:
            await self.apply_custom_status(row[0])

    async def send_persistent_user_dm(
        self,
        user: discord.abc.User,
        embed: discord.Embed,
        interaction: discord.Interaction | None = None,
    ) -> discord.Message | None:
        """Išsiunčia tvarkaraščio arba egzaminų kortelę į DM, pakeisdamas ankstesnę žinutę."""
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT last_dm_msg_id FROM user_schedules WHERE user_id = ?",
                (user.id,),
            ) as cursor:
                row = await cursor.fetchone()

        old_msg_id = row["last_dm_msg_id"] if row else None

        try:
            dm_channel = user.dm_channel or await user.create_dm()
            if old_msg_id:
                try:
                    await dm_channel.get_partial_message(old_msg_id).delete()
                except Exception:
                    pass

            if interaction is not None:
                sent_msg = await interaction.followup.send(embed=embed, wait=True)
            else:
                sent_msg = await dm_channel.send(embed=embed)

            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute(
                    "UPDATE user_schedules SET last_dm_msg_id = ? WHERE user_id = ?",
                    (sent_msg.id, user.id),
                )
                await db.commit()
            return sent_msg
        except discord.Forbidden:
            logger.warning("Nepavyko išsiųsti DM naudotojui %s (%s): užblokuoti DM", user, user.id)
            return None
        except Exception as exc:
            logger.warning("Klaida siunčiant DM naudotojui %s (%s): %s", user, user.id, exc)
            return None

    async def check_feeds(self):
        """Atnaujina bendras pripinnintas artėjančių atsiskaitymų žinutes kiekviename kanale."""
        now = datetime.now(LOCAL_TZ)
        now_ts = int(now.timestamp())

        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            await db.execute(
                "DELETE FROM manual_assessments WHERE deadline_ts <= ?",
                (now_ts,),
            )
            await db.commit()

            async with db.execute("SELECT * FROM feeds ORDER BY id ASC") as cursor:
                feeds = await cursor.fetchall()

            async with db.execute("SELECT DISTINCT guild_id FROM manual_assessments") as cursor:
                manual_guilds = {r["guild_id"] for r in await cursor.fetchall()}

            async with db.execute(
                "SELECT DISTINCT guild_id, channel_id FROM pinned_board_state"
            ) as cursor:
                existing_boards = await cursor.fetchall()

        # Sugrupuojame šaltinius pagal (guild_id, channel_id)
        channel_feeds: dict[tuple[int, int], list[aiosqlite.Row]] = {}
        for f in feeds:
            channel_feeds.setdefault((f["guild_id"], f["channel_id"]), []).append(f)

        # Užtikriname, kad ir jau sukurtos lentos be feedų atsinaujintų (pvz. kai nelieka įrašų)
        for b in existing_boards:
            channel_feeds.setdefault((b["guild_id"], b["channel_id"]), [])

        # Jei serveryje yra tik rankinių atsiskaitymų be feedų, pridedame jų kanalą
        if manual_guilds:
            async with aiosqlite.connect(DB_PATH) as db:
                db.row_factory = aiosqlite.Row
                async with db.execute(
                    "SELECT DISTINCT guild_id, channel_id FROM manual_assessments"
                ) as cursor:
                    for r in await cursor.fetchall():
                        key = (r["guild_id"], r["channel_id"])
                        if not any(g == r["guild_id"] for g, _ in channel_feeds):
                            channel_feeds.setdefault(key, [])

        guild_manual_cache: dict[int, list[dict]] = {}
        new_feed_cache: dict[int, list[dict]] = {}

        for (guild_id, channel_id), f_list in channel_feeds.items():
            guild = self.get_guild(guild_id)
            if not guild:
                continue
            channel = guild.get_channel(channel_id)
            if not isinstance(channel, discord.TextChannel):
                continue

            if guild_id not in guild_manual_cache:
                guild_manual_cache[guild_id] = await fetch_guild_manual_events(guild_id, now)

            all_events: list[dict] = list(guild_manual_cache[guild_id])
            seen_uids: set[str] = {ev["uid"] for ev in all_events}
            thresholds: set[int] = {7, 3, 1}

            for feed in f_list:
                for d in parse_days_list(feed["alert_days"]):
                    thresholds.add(d)
                try:
                    raw_events = await fetch_and_parse_ics(feed["url"])
                    await save_known_courses(guild_id, raw_events)
                    events = await apply_assessment_overrides(guild_id, raw_events)
                    for ev in events:
                        ev["feed_name"] = feed["name"]
                        new_feed_cache.setdefault(guild_id, []).append(dict(ev))
                        if ev["deadline"] > now and ev["uid"] not in seen_uids:
                            seen_uids.add(ev["uid"])
                            all_events.append(dict(ev))
                except Exception as exc:
                    logger.warning(
                        "[%s] Klaida atnaujinant Moodle feed ID=%s (%s): %s",
                        fmt_guild(guild, guild_id),
                        feed["id"],
                        mask_url(feed["url"]),
                        exc,
                    )

            all_events.sort(key=lambda e: e["deadline"])
            top3 = all_events[:3]
            self._cached_board_top3[(guild_id, channel_id)] = [dict(ev) for ev in top3]

            sorted_thresholds = sorted(thresholds, reverse=True)
            color = discord.Color.blue()
            if top3:
                nearest_days = (top3[0]["deadline"] - now).total_seconds() / 86400
                if nearest_days <= 1:
                    color = discord.Color.red()
                elif nearest_days <= 3:
                    color = discord.Color.orange()
                elif any(nearest_days <= t for t in sorted_thresholds):
                    color = discord.Color.gold()
                else:
                    color = discord.Color.green()

            if not top3:
                embed = discord.Embed(
                    title="Artimiausi atsiskaitymai",
                    description="Šiuo metu artėjančių atsiskaitymų nėra.",
                    color=discord.Color.green(),
                    timestamp=now,
                )
                hash_basis = "EMPTY"
            else:
                embed = discord.Embed(
                    title="Artimiausi atsiskaitymai (TOP 3)",
                    color=color,
                    timestamp=now,
                )
                hash_parts = []
                for idx, ev in enumerate(top3, start=1):
                    dl_ts = int(ev["deadline"].timestamp())
                    source_label = (
                        ev.get("course") or ev.get("feed_name") or "Nenurodyta"
                    )[:256]
                    item_title = f"{idx}. {ev['summary']}"[:256]
                    has_desc = bool((ev.get("description") or "").strip())

                    embed.add_field(
                        name=item_title,
                        value="\u200b",
                        inline=False,
                    )
                    embed.add_field(
                        name="Modulis / šaltinis",
                        value=source_label,
                        inline=True,
                    )
                    embed.add_field(
                        name="Terminas",
                        value=f"<t:{dl_ts}:F> (<t:{dl_ts}:R>)",
                        inline=True,
                    )
                    hash_parts.append(
                        f"{ev['uid']}|{dl_ts}|{item_title}|{source_label}|{int(has_desc)}"
                    )
                hash_basis = "||".join(hash_parts)

            board_view = build_assessments_board_view(top3)
            embed.set_footer(
                text=f"Iš viso artėjančių atsiskaitymų: {len(all_events)} • Atnaujinama kas {CHECK_INTERVAL} min."
            )
            new_hash = hashlib.sha256(hash_basis.encode("utf-8")).hexdigest()

            async with aiosqlite.connect(DB_PATH) as db:
                db.row_factory = aiosqlite.Row
                async with db.execute(
                    """
                    SELECT message_id, content_hash FROM pinned_board_state
                    WHERE guild_id = ? AND channel_id = ?
                    """,
                    (guild_id, channel_id),
                ) as cursor:
                    board = await cursor.fetchone()

                msg_id = board["message_id"] if board else None
                old_hash = board["content_hash"] if board else None

                if msg_id and old_hash == new_hash:
                    continue

                target_msg: discord.Message | None = None
                if msg_id:
                    try:
                        target_msg = await channel.fetch_message(msg_id)
                        await target_msg.edit(embed=embed, view=board_view)
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        target_msg = None

                if target_msg is None:
                    try:
                        target_msg = await channel.send(embed=embed, view=board_view)
                        try:
                            await target_msg.pin(reason="Bendra artėjančių atsiskaitymų lenta")
                        except Exception:
                            pass
                    except Exception as exc:
                        logger.error(
                            "[%s] Nepavyko išsiųsti atsiskaitymų lentos į kanalą %s: %s",
                            fmt_guild(guild, guild_id),
                            channel_id,
                            exc,
                        )
                        continue

                await db.execute(
                    """
                    INSERT INTO pinned_board_state (guild_id, channel_id, message_id, content_hash)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(guild_id, channel_id) DO UPDATE SET
                        message_id = excluded.message_id,
                        content_hash = excluded.content_hash
                    """,
                    (guild_id, channel_id, target_msg.id, new_hash),
                )
                await db.execute(
                    "UPDATE feeds SET pinned_message_id = ? WHERE guild_id = ? AND channel_id = ?",
                    (target_msg.id, guild_id, channel_id),
                )
                await db.commit()

        for g_id, evs in new_feed_cache.items():
            self._cached_feed_events[g_id] = evs

    async def check_personal_schedules(self):
        """Tikrina asmeninius KTU tvarkaraščius: siunčia dienos santraukas ir egzaminų priminimus."""
        now = datetime.now(LOCAL_TZ)
        today_str = now.strftime("%Y-%m-%d")
        current_hhmm = now.strftime("%H:%M")

        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM user_schedules") as cursor:
                users = await cursor.fetchall()

        for row in users:
            user_id = row["user_id"]
            need_daily = (
                bool(row["daily_enabled"])
                and row["daily_time"] == current_hhmm
                and row["last_daily_sent_date"] != today_str
            )
            need_exams = bool(row["exam_enabled"])

            if not need_daily and not need_exams:
                continue

            try:
                student_code = decrypt_student_code(row["encrypted_code"])
                events = await fetch_and_parse_ktu_timetable(student_code)
            except Exception as exc:
                logger.warning(
                    "Nepavyko patikrinti asmeninio tvarkaraščio user_id=%s: %s",
                    user_id,
                    exc,
                )
                continue

            user_obj = self.get_user(user_id)
            if user_obj is None:
                try:
                    user_obj = await self.fetch_user(user_id)
                except Exception:
                    continue

            # 1. Dienos paskaitų santrauka
            if need_daily:
                is_tomorrow = row["daily_target"] == "tomorrow"
                target_date = (now + timedelta(days=1)).date() if is_tomorrow else now.date()
                day_events = [ev for ev in events if ev["start"].date() == target_date]

                if day_events or not row["skip_empty_days"]:
                    embed = build_daily_schedule_embed(
                        target_date=target_date,
                        day_events=day_events,
                        is_tomorrow=is_tomorrow,
                        now=now,
                    )
                    await self.send_persistent_user_dm(user_obj, embed=embed)

                async with aiosqlite.connect(DB_PATH) as db:
                    await db.execute(
                        "UPDATE user_schedules SET last_daily_sent_date = ? WHERE user_id = ?",
                        (today_str, user_id),
                    )
                    await db.commit()

            # 2. Pagrindinių galutinių atsiskaitymų priminimai ir pokyčių sekimas
            if need_exams:
                upcoming_exams = [
                    ev for ev in events if ev["is_final_exam"] and ev["end"] > now
                ]
                alert_days = parse_days_list(row["exam_alert_days"] or "")
                hours_before = int(row["exam_hours_before"] or 0)
                track_changes = bool(row["track_exam_changes"])

                async with aiosqlite.connect(DB_PATH) as db:
                    db.row_factory = aiosqlite.Row
                    for ex in upcoming_exams:
                        uid = ex["uid"]
                        start_ts = int(ex["start"].timestamp())
                        loc_fmt = ex["location"]

                        # Pokyčių patikra
                        async with db.execute(
                            """
                            SELECT start_ts, location_fmt FROM user_exam_snapshots
                            WHERE user_id = ? AND event_uid = ?
                            """,
                            (user_id, uid),
                        ) as cur:
                            snap = await cur.fetchone()

                        if snap is not None and track_changes:
                            if snap["start_ts"] != start_ts or snap["location_fmt"] != loc_fmt:
                                change_embed = discord.Embed(
                                    title="Pasikeitė galutinio atsiskaitymo informacija!",
                                    description=(
                                        f"**{ex['summary']}**\n"
                                        f"• **Nauja data:** <t:{start_ts}:F> (<t:{start_ts}:R>)\n"
                                        f"• **Nauja vieta:** **{loc_fmt}**"
                                    ),
                                    color=discord.Color.orange(),
                                    timestamp=now,
                                )
                                try:
                                    dm = user_obj.dm_channel or await user_obj.create_dm()
                                    await dm.send(embed=change_embed)
                                except Exception:
                                    pass

                        await db.execute(
                            """
                            INSERT OR REPLACE INTO user_exam_snapshots
                            (user_id, event_uid, summary, start_ts, location_fmt)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (user_id, uid, ex["summary"], start_ts, loc_fmt),
                        )

                        # Priminimai likus N dienų arba N valandų
                        diff_sec = (ex["start"] - now).total_seconds()
                        if diff_sec <= 0:
                            continue

                        days_left = math.ceil(diff_sec / 86400)
                        alert_keys_to_fire: list[tuple[str, str]] = []

                        if days_left in alert_days:
                            alert_keys_to_fire.append(
                                (f"day:{days_left}", f"Liko apie **{days_left} d.**")
                            )

                        if hours_before > 0 and diff_sec <= hours_before * 3600:
                            alert_keys_to_fire.append(
                                (f"hour:{hours_before}", f"Prasideda mažiau nei po **{hours_before} val.**")
                            )

                        for a_key, reason_label in alert_keys_to_fire:
                            async with db.execute(
                                """
                                SELECT 1 FROM user_exam_notifications
                                WHERE user_id = ? AND event_uid = ? AND alert_key = ?
                                """,
                                (user_id, uid, a_key),
                            ) as cur:
                                already = await cur.fetchone()

                            if already:
                                continue

                            rem_embed = discord.Embed(
                                title="Artėja pagrindinis galutinis atsiskaitymas",
                                description=(
                                    f"**{ex['summary']}**\n"
                                    f"• {reason_label}\n"
                                    f"• **Data:** <t:{start_ts}:F> (<t:{start_ts}:R>)\n"
                                    f"• **Vieta:** **{loc_fmt}**"
                                    + (f"\n• **Dėst.:** {ex['teacher']}" if ex["teacher"] else "")
                                ),
                                color=discord.Color.gold(),
                                timestamp=now,
                            )
                            try:
                                dm = user_obj.dm_channel or await user_obj.create_dm()
                                await dm.send(embed=rem_embed)
                                await db.execute(
                                    """
                                    INSERT INTO user_exam_notifications
                                    (user_id, event_uid, alert_key, sent_at)
                                    VALUES (?, ?, ?, ?)
                                    """,
                                    (user_id, uid, a_key, int(now.timestamp())),
                                )
                            except Exception:
                                pass

                    await db.commit()

    async def delete_temp_pair(
        self,
        guild: discord.Guild,
        row: aiosqlite.Row,
        reason: str,
    ):
        """Ištrina laikinų kanalų porą ir pašalina jos įrašą iš duomenų bazės."""
        for ch_id in (row["text_channel_id"], row["voice_channel_id"]):
            ch = guild.get_channel(ch_id)
            if ch is not None:
                try:
                    await ch.delete(reason=reason)
                except Exception as exc:
                    logger.warning(
                        "[%s] Nepavyko ištrinti kanalo %s (%s): %s",
                        fmt_guild(guild),
                        ch_id,
                        reason,
                        exc,
                    )

        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("DELETE FROM temp_channels WHERE id = ?", (row["id"],))
            await db.commit()

        logger.info(
            "[%s] Ištrinti laikini kanalai '%s' (TC=%s, VC=%s) — %s",
            fmt_guild(guild),
            row["name"],
            row["text_channel_id"],
            row["voice_channel_id"],
            reason,
        )

    async def on_message(self, message: discord.Message):
        if message.guild is None or message.author.bot:
            return

        now_ts = int(datetime.now(LOCAL_TZ).timestamp())
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT id, voice_channel_id FROM temp_channels WHERE guild_id = ? AND text_channel_id = ?",
                (message.guild.id, message.channel.id),
            ) as cursor:
                row = await cursor.fetchone()

            if row:
                vc = message.guild.get_channel(row["voice_channel_id"])
                has_humans = isinstance(vc, discord.VoiceChannel) and any(
                    not m.bot for m in vc.members
                )
                new_empty = None if has_humans else now_ts
                await db.execute(
                    "UPDATE temp_channels SET empty_since = ? WHERE id = ?",
                    (new_empty, row["id"]),
                )
                await db.commit()

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ):
        if member.bot:
            return

        affected_channels = {
            ch.id for ch in (before.channel, after.channel) if ch is not None
        }
        if not affected_channels:
            return

        now_ts = int(datetime.now(LOCAL_TZ).timestamp())
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            for vc_id in affected_channels:
                async with db.execute(
                    "SELECT id, guild_id FROM temp_channels WHERE voice_channel_id = ?",
                    (vc_id,),
                ) as cursor:
                    row = await cursor.fetchone()

                if not row:
                    continue

                guild = self.get_guild(row["guild_id"])
                vc = guild.get_channel(vc_id) if guild else None
                has_humans = isinstance(vc, discord.VoiceChannel) and any(
                    not m.bot for m in vc.members
                )
                new_empty = None if has_humans else now_ts
                await db.execute(
                    "UPDATE temp_channels SET empty_since = ? WHERE id = ?",
                    (new_empty, row["id"]),
                )
            await db.commit()

    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type != discord.InteractionType.component or not interaction.data:
            return

        custom_id = interaction.data.get("custom_id")
        if isinstance(custom_id, str) and custom_id.startswith("assessment_desc:"):
            if not interaction.guild_id or not interaction.channel_id:
                await interaction.response.send_message(
                    "Šis veiksmas galimas tik serverio kanale.", ephemeral=True
                )
                return

            idx_str = custom_id.split(":", 1)[1]
            if not idx_str.isdigit():
                return
            target_idx = int(idx_str) - 1

            await interaction.response.defer(ephemeral=True)

            board_key = (interaction.guild_id, interaction.channel_id)
            if board_key not in self._cached_board_top3:
                try:
                    await self.check_feeds()
                except Exception:
                    logger.exception("Klaida atkuriant atsiskaitymų podėlį po paspaudimo")

            top3 = self._cached_board_top3.get(board_key, [])
            if target_idx < 0 or target_idx >= len(top3):
                await interaction.followup.send(
                    "Šis atsiskaitymas jau nebeaktualus arba sąrašas pasikeitė.",
                    ephemeral=True,
                )
                return

            selected = top3[target_idx]
            full_desc = (selected.get("description") or "").strip()
            if not full_desc:
                await interaction.followup.send(
                    "Šis atsiskaitymas neturi papildomo aprašymo.",
                    ephemeral=True,
                )
                return

            dl_ts = int(selected["deadline"].timestamp())
            source_label = (
                selected.get("course") or selected.get("feed_name") or "Nenurodyta"
            )[:256]

            desc_embed = discord.Embed(
                title=f"{target_idx + 1}. {selected['summary']}"[:256],
                description=full_desc[:4000],
                color=discord.Color.blurple(),
            )
            desc_embed.add_field(
                name="Modulis / šaltinis",
                value=source_label,
                inline=True,
            )
            desc_embed.add_field(
                name="Terminas",
                value=f"<t:{dl_ts}:F> (<t:{dl_ts}:R>)",
                inline=True,
            )

            await interaction.followup.send(embed=desc_embed, ephemeral=True)
            return

        if custom_id not in ("add_temp_channel_targets", "close_temp_channels"):
            return

        if not interaction.guild or not isinstance(interaction.user, discord.Member) or not interaction.channel_id:
            await interaction.response.send_message(
                "Šis veiksmas galimas tik serverio kanale.", ephemeral=True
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
                "Šis laikinas kanalas jau uždarytas.", ephemeral=True
            )
            return

        if custom_id == "close_temp_channels":
            is_creator = row["creator_id"] == interaction.user.id
            can_manage = interaction.user.guild_permissions.manage_channels
            if not (is_creator or can_manage):
                await interaction.response.send_message(
                    "Uždaryti kanalus anksčiau laiko gali tik jų kūrėjas arba administratorius.",
                    ephemeral=True,
                )
                return

            await interaction.response.defer(ephemeral=True)
            await self.delete_temp_pair(
                interaction.guild,
                row,
                reason=f"Rankiniu būdu uždarė {interaction.user}",
            )
            return

        if custom_id == "add_temp_channel_targets":
            tc = interaction.guild.get_channel(row["text_channel_id"])
            vc = interaction.guild.get_channel(row["voice_channel_id"])
            if not isinstance(tc, discord.TextChannel) or not isinstance(vc, discord.VoiceChannel):
                await interaction.response.send_message(
                    "Nepavyko rasti susietų laikinų kanalų.", ephemeral=True
                )
                return

            selected_values = interaction.data.get("values", [])
            selected_members: list[discord.Member] = []
            selected_roles: list[discord.Role] = []

            for raw_id in selected_values:
                if not str(raw_id).isdigit():
                    continue
                tid = int(raw_id)
                role = interaction.guild.get_role(tid)
                if role is not None and not role.is_default():
                    selected_roles.append(role)
                    continue
                member = interaction.guild.get_member(tid)
                if member is None:
                    try:
                        member = await interaction.guild.fetch_member(tid)
                    except Exception:
                        member = None
                if member is not None and not member.bot:
                    selected_members.append(member)

            await interaction.response.defer(ephemeral=True)
            all_members, all_roles, newly_members, newly_roles = await grant_temp_channel_access(
                guild=interaction.guild,
                text_channel=tc,
                voice_channel=vc,
                new_members=[interaction.user, *selected_members],
                new_roles=selected_roles,
                creator_id=row["creator_id"],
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

            if newly_members or newly_roles:
                added_mentions = format_targets_list(newly_members, newly_roles)
                await tc.send(
                    embed=discord.Embed(
                        description=f"👥 {interaction.user.mention} suteikė prieigą prie šių kanalų: {added_mentions}",
                        color=discord.Color.blurple(),
                    )
                )
                await interaction.followup.send(
                    f"Pridėta: {added_mentions}", ephemeral=True
                )
            else:
                await interaction.followup.send(
                    "Pasirinkti nariai ar rolės jau turi prieigą prie šių kanalų.",
                    ephemeral=True,
                )

    @tasks.loop(minutes=CHECK_INTERVAL)
    async def feed_check_loop(self):
        try:
            await self.check_feeds()
        except Exception:
            logger.exception("Klaida tikrinant Moodle atsiskaitymų lentas (feed_check_loop)")

    @feed_check_loop.before_loop
    async def before_feed_check_loop(self):
        await self.wait_until_ready()

    @tasks.loop(minutes=1)
    async def schedule_check_loop(self):
        try:
            await self.check_personal_schedules()
        except Exception:
            logger.exception("Klaida tikrinant asmeninius tvarkaraščius (schedule_check_loop)")

    @schedule_check_loop.before_loop
    async def before_schedule_check_loop(self):
        await self.wait_until_ready()

    @tasks.loop(minutes=1)
    async def temp_channels_loop(self):
        try:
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
                if guild is None:
                    continue

                vc = guild.get_channel(row["voice_channel_id"])
                tc = guild.get_channel(row["text_channel_id"])

                if vc is None and tc is None:
                    async with aiosqlite.connect(DB_PATH) as db:
                        await db.execute("DELETE FROM temp_channels WHERE id = ?", (row["id"],))
                        await db.commit()
                    continue

                has_humans = isinstance(vc, discord.VoiceChannel) and any(
                    not m.bot for m in vc.members
                )
                if has_humans:
                    if row["empty_since"] is not None:
                        async with aiosqlite.connect(DB_PATH) as db:
                            await db.execute(
                                "UPDATE temp_channels SET empty_since = NULL WHERE id = ?",
                                (row["id"],),
                            )
                            await db.commit()
                    continue

                empty_since = row["empty_since"]
                if empty_since is None:
                    async with aiosqlite.connect(DB_PATH) as db:
                        await db.execute(
                            "UPDATE temp_channels SET empty_since = ? WHERE id = ?",
                            (now_ts, row["id"]),
                        )
                        await db.commit()
                    continue

                timeout_sec = int(row["timeout_min"]) * 60
                if now_ts - empty_since >= timeout_sec:
                    await self.delete_temp_pair(
                        guild,
                        row,
                        reason=f"Automatinis ištrynimas po {format_duration_lt(row['timeout_min'])} neaktyvumo",
                    )
        except Exception:
            logger.exception("Klaida tikrinant laikinus kanalus (temp_channels_loop)")

    @temp_channels_loop.before_loop
    async def before_temp_channels_loop(self):
        await self.wait_until_ready()


async def main():
    setup_file_logging()
    if not DISCORD_TOKEN:
        logger.critical("Nenustatytas DISCORD_TOKEN aplinkos kintamasis!")
        sys.exit(1)

    bot = MoodleBot()
    async with bot:
        await bot.start(DISCORD_TOKEN)


if __name__ == "__main__":
    asyncio.run(main())
