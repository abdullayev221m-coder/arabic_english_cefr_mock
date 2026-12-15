import asyncio
import base64
import csv
import hashlib
import hmac
import html
import io
import itertools
import json
import logging
import os
import random
import secrets
import sqlite3
import struct
import time
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, quote

from aiogram import BaseMiddleware, Bot, Dispatcher, F, types
from aiohttp import web
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    KeyboardButton,
    ReplyKeyboardMarkup,
    WebAppInfo,
)
from google import genai
from google.genai import types as gtypes
from gtts import gTTS

# ======================= Sozlamalar =======================
BOT_TOKEN = os.environ["BOT_TOKEN"]
gemini = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
# Bir nechta model vergul bilan: biri xato bersa yoki limiti tugasa, keyingisi sinaladi.
GEMINI_MODELS = [
    m.strip()
    for m in os.environ.get(
        "GEMINI_MODEL", "gemini-3.5-flash-lite,gemini-3.6-flash,gemini-3.8-flash"
    ).split(",")
    if m.strip()
]
# Rasm yaratish modellari (Part 1.2 uchun). Birinchisi eng tez/arzon.
PIC_MODELS = [
    m.strip()
    for m in os.environ.get(
        "GEMINI_IMAGE_MODEL", "gemini-3.1-flash-lite-image,gemini-3.1-flash-image"
    ).split(",")
    if m.strip()
]
THINKING = os.environ.get("GEMINI_THINKING", "minimal")  # minimal | low | medium | high
GEMINI_SEM = asyncio.Semaphore(int(os.environ.get("GEMINI_CONCURRENCY", "4")))
RETRY_ROUNDS = 3
ADMIN_IDS = {int(x) for x in os.environ.get("ADMIN_ID", "").split(",") if x.strip()}
DAILY_LIMIT = int(os.environ.get("DAILY_LIMIT", "15"))  # kuniga AI tahlillar soni (admin uchun cheksiz)
REMIND_HOUR = int(os.environ.get("REMIND_HOUR", "19"))  # kunlik eslatma soati (mahalliy vaqt)
TZ_HOURS = int(os.environ.get("TZ_OFFSET", "5"))  # O'zbekiston: UTC+5
TZ = timezone(timedelta(hours=TZ_HOURS))
MIN_ATTEMPTS = int(os.environ.get("MIN_ATTEMPTS", "3"))  # haftalik reytingga kirish uchun
MIN_WORDS = 15  # Writing: shundan qisqa matn tahlil qilinmaydi
log = logging.getLogger("bot")
BOT_USERNAME = os.environ.get("BOT_USERNAME", "").lstrip("@")
_pub = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "")
SITE_URL = os.environ.get("SITE_URL", "").rstrip("/") or (f"https://{_pub}" if _pub else "")
WEB_LOGIN_TTL = 900  # saytga kirish havolasi 15 daqiqa amal qiladi
WEB_PENDING: dict[str, dict] = {}

CONTENT = json.loads((Path(__file__).parent / "content.json").read_text(encoding="utf-8"))
PICTURES: list[dict] = []


def _add_pictures(items) -> None:
    if not isinstance(items, list):
        return
    have = {p.get("id") for p in PICTURES}
    for it in items:
        if isinstance(it, dict) and it.get("id") and it.get("prompt") and it["id"] not in have:
            PICTURES.append(it)
            have.add(it["id"])


def _clean_content() -> None:
    """Noto'g'ri tuzilgan bo'limlarni o'tkazib yuboradi (bot qulab tushmasin) va logga yozadi."""
    for lang in list(CONTENT.keys()):
        sec = CONTENT[lang]
        if not isinstance(sec, dict):
            log.warning("content: %r til bo'limi emas, o'tkazib yuborildi", lang)
            CONTENT.pop(lang)
            continue
        for kind in ("speaking", "writing"):
            d = sec.get(kind)
            if d is None:
                continue
            if not isinstance(d, dict):
                log.warning("content: %s/%s lug'at emas, olib tashlandi", lang, kind)
                sec.pop(kind)
                continue
            for part in list(d.keys()):
                if not isinstance(d[part], list):
                    log.warning("content: %s/%s/%s ro'yxat emas, olib tashlandi", lang, kind, part)
                    d.pop(part)
        for kind in ("reading", "listening"):
            lst = sec.get(kind)
            if lst is None:
                continue
            good = []
            if isinstance(lst, list):
                good = [it for it in lst if isinstance(it, dict) and it.get("title") and it.get("questions")]
            if not isinstance(lst, list) or len(good) != len(lst):
                log.warning("content: %s/%s ichidagi noto'g'ri elementlar o'tkazib yuborildi", lang, kind)
            sec[kind] = good


def _merge_file(p: Path) -> None:
    """Qo'shimcha kontent faylidagi savollar, writing va rasmlarni qo'shadi."""
    if not p.exists():
        return
    try:
        extra = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        log.warning("%s o'qilmadi (JSON buzilgan bo'lishi mumkin): %s", p.name, e)
        return
    if not isinstance(extra, dict):
        return
    _add_pictures(extra.pop("pictures", []))
    for lang, sections in extra.items():
        if not isinstance(sections, dict):
            continue
        base = CONTENT.setdefault(lang, {})
        for kind, val in sections.items():
            if kind in ("speaking", "writing") and isinstance(val, dict):
                sp = base.setdefault(kind, {})
                for part, qs in val.items():
                    if isinstance(qs, list):
                        cur = sp.setdefault(part, [])
                        cur += [q for q in qs if q not in cur]
            elif kind in ("reading", "listening") and isinstance(val, list):
                lst = base.setdefault(kind, [])
                titles = {it.get("title") for it in lst if isinstance(it, dict)}
                lst += [it for it in val if isinstance(it, dict) and it.get("title") not in titles]


def _merge_extra() -> None:
    for name in ("content_extra.json", "content_book.json"):  # kitob savollari va rasmlari alohida faylda
        _merge_file(Path(__file__).parent / name)


_add_pictures(CONTENT.pop("pictures", []))  # hammasi content.json ga joylangan bo'lsa ham ishlaydi
_clean_content()
_merge_extra()
_clean_content()

LANGS = {
    "en": {"label": "\U0001f1ec\U0001f1e7 English", "exam": "English", "tts": "en"},
    "ar": {"label": "\U0001f1f8\U0001f1e6 \u0627\u0644\u0639\u0631\u0628\u064a\u0629", "exam": "Arabic", "tts": "ar"},
}
PART_NAMES = {"p1": "Part 1.1", "p12": "Part 1.2 (picture description)", "p2": "Part 2", "p3": "Part 3"}
PART_TIME = {"p1": 30, "p12": 60, "p2": 120, "p3": 120}
LET = "ABCDEF"
# Writing turlari: (nomi, tavsiya etilgan so'z, tavsiya etilgan daqiqa)
WR_INFO = {
    "w1": ("\u2709\ufe0f Norasmiy xat (email)", 50, 8),
    "w2": ("\U0001f4e8 Rasmiy xat", 120, 15),
    "w3": ("\U0001f4dd Esse", 200, 20),
}
WR_TYPE_EN = {"w1": "informal email/letter", "w2": "formal letter", "w3": "discussion essay"}

SYSTEM_PROMPT = """You are a certified {language} speaking examiner for the national CEFR multi-level exam (A2-C1).
Score on a 0-75 scale. Score bands: 0-37 = below B1 (A2 or lower), 38-50 = B1, 51-64 = B2, 65-75 = C1.
You receive an AUDIO recording of a candidate answering a speaking question in {language}.
First transcribe exactly what the candidate said (verbatim, in {language}), then evaluate strictly and fairly on:
fluency & coherence, lexical resource, grammatical range & accuracy (for Arabic include word forms, agreement and
case endings where audible), pronunciation & intonation (you can hear the audio), and task achievement.
Give every criterion its own score on the same 0-75 scale; the overall score is about their average.
Answer ONLY with JSON:
{
 "transcript": "verbatim transcript of the answer",
 "score": <0-75 integer>,
 "fluency": <0-75 integer>, "vocabulary": <0-75>, "grammar": <0-75>, "pronunciation": <0-75>, "task": <0-75>,
 "strengths": ["...", "..."],
 "mistakes": [{"type": "vocabulary|grammar|fluency|pronunciation|task", "said": "...", "correct": "...", "why": "..."}]
}
List the most important mistakes (up to 6) and quote the candidate's exact words in 'said'; keep 'why' to one short
sentence. Give up to 3 strengths and quote the good {language} words or phrases the candidate used, in parentheses.
Write 'strengths' and 'why' in Uzbek (Latin script). Keep 'transcript', 'said' and 'correct' in {language}.
'type' is one lowercase English word. If the audio is silent, unclear or very short, give a low score and say so."""

WRITING_PROMPT = """You are a certified {language} writing examiner for the national CEFR multi-level exam (A2-C1).
Score on a 0-75 scale. Score bands: 0-37 = below B1 (A2 or lower), 38-50 = B1, 51-64 = B2, 65-75 = C1.
You receive a candidate's written answer to a writing task in {language}.
Task type: {task_type}. Target length: about {words} words.
Evaluate strictly and fairly on: task achievement (all points covered, suitable register and format for the text
type, length), coherence & cohesion, lexical resource, grammatical range & accuracy (for Arabic include spelling,
agreement, case endings, hamza and punctuation).
Give every criterion its own score on the same 0-75 scale; the overall score is about their average.
Answer ONLY with JSON:
{
 "score": <0-75 integer>,
 "task": <0-75 integer>, "coherence": <0-75>, "vocabulary": <0-75>, "grammar": <0-75>,
 "strengths": ["...", "..."],
 "mistakes": [{"type": "vocabulary|grammar|coherence|task|spelling", "said": "...", "correct": "...", "why": "..."}]
}
List the most important mistakes (up to 6) and quote the candidate's exact words in 'said'; keep 'why' to one short
sentence. Give up to 3 strengths and quote the good {language} words or phrases the candidate used, in parentheses.
Write 'strengths' and 'why' in Uzbek (Latin script). Keep 'said' and 'correct' in {language}.
'type' is one lowercase English word. If the text is off-topic, too short or empty, give a low score and say so."""

# Ikkinchi qism (alohida, qisqa so'rov): to'g'rilangan variant, maslahat va namunaviy javob
EXTRAS_PROMPT = """You are a certified {language} {skill} examiner for the national CEFR multi-level exam (A2-C1).
You receive {what}, the candidate's {answer_kind} and, when available, the mistakes already found.
Answer ONLY with JSON:
{
 "corrected_text": "...",
 "advice": ["...", "...", "..."],
 "{model_key}": "..."
}
'corrected_text': the candidate's whole {answer_kind} rewritten in {language} with every mistake corrected, keeping
their own ideas and a similar length.
'advice': exactly 3 short, practical tips in Uzbek (Latin script).
'{model_key}': a model {answer_kind} at B2 level for the task, in {language}."""


class Exam(StatesGroup):
    chat = State()
    waiting_voice = State()
    waiting_text = State()
    quiz = State()


STORAGE = MemoryStorage()
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=STORAGE)

USER_LANG: dict[int, str] = {}
AUDIO_CACHE: dict[tuple[str, int], str] = {}

# ======================= Ma'lumotlar bazasi (SQLite) =======================
# Railway'da Volume ulangan bo'lsa, baza va rasmlar avtomatik shu yerda saqlanadi.
_vol = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH")
DB_PATH = os.environ.get("DB_PATH") or (
    os.path.join(_vol, "bot.db") if _vol else str(Path(__file__).parent / "bot.db")
)
if not _vol and not os.environ.get("DB_PATH"):
    log.warning("Volume ulanmagan: bot.db qayta deploydan keyin o'chib ketadi!")
Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
PIC_DIR = Path(DB_PATH).parent / "pics"
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript("""
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS users(
    chat_id INTEGER PRIMARY KEY, name TEXT, lang TEXT, anon INTEGER DEFAULT 0, joined INTEGER,
    remind INTEGER DEFAULT 1, last_remind TEXT
);
CREATE TABLE IF NOT EXISTS results(
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, kind TEXT, part TEXT, lang TEXT,
    pct REAL, raw TEXT, ts INTEGER
);
CREATE TABLE IF NOT EXISTS usage(
    chat_id INTEGER, day TEXT, n INTEGER DEFAULT 0, PRIMARY KEY(chat_id, day)
);
CREATE TABLE IF NOT EXISTS pictures(pid TEXT PRIMARY KEY, file_id TEXT);
CREATE TABLE IF NOT EXISTS web_sessions(token TEXT PRIMARY KEY, chat_id INTEGER, created INTEGER);
CREATE TABLE IF NOT EXISTS mistakes(
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, lang TEXT, kind TEXT, type TEXT, said TEXT,
    correct TEXT, why TEXT, ts INTEGER, box INTEGER DEFAULT 0, due INTEGER DEFAULT 0, UNIQUE(chat_id, said, correct)
);
CREATE TABLE IF NOT EXISTS vocab_progress(
    chat_id INTEGER, lang TEXT, wid TEXT, box INTEGER DEFAULT 0, due INTEGER DEFAULT 0, PRIMARY KEY(chat_id, lang, wid)
);
CREATE TABLE IF NOT EXISTS groups(
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, owner INTEGER, code TEXT UNIQUE, created INTEGER
);
CREATE TABLE IF NOT EXISTS group_members(group_id INTEGER, chat_id INTEGER, joined INTEGER, PRIMARY KEY(group_id, chat_id));
CREATE TABLE IF NOT EXISTS assignments(
    id INTEGER PRIMARY KEY AUTOINCREMENT, group_id INTEGER, kind TEXT, part TEXT, lang TEXT, title TEXT,
    payload TEXT, deadline INTEGER, created INTEGER
);
CREATE INDEX IF NOT EXISTS idx_results_ts ON results(ts);
CREATE INDEX IF NOT EXISTS idx_results_user ON results(chat_id, ts);
""")
# Eski bazani yangilash (oldingi versiyada bu ustunlar yo'q edi)
_cols = {r["name"] for r in db.execute("PRAGMA table_info(users)")}
if "remind" not in _cols:
    db.execute("ALTER TABLE users ADD COLUMN remind INTEGER DEFAULT 1")
if "last_remind" not in _cols:
    db.execute("ALTER TABLE users ADD COLUMN last_remind TEXT")


def _ensure_cols(table: str, cols: dict) -> None:
    have = {r["name"] for r in db.execute(f"PRAGMA table_info({table})")}
    for name, ddl in cols.items():
        if name not in have:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


_ensure_cols("results", {"crit": "TEXT", "qkey": "TEXT", "vote": "INTEGER", "assign_id": "INTEGER"})
_ensure_cols("users", {"ref_by": "INTEGER", "bonus": "INTEGER DEFAULT 0", "role": "TEXT", "week_sent": "TEXT"})
db.commit()

_NAMES: dict[int, str] = {}
for _r in db.execute("SELECT chat_id, lang FROM users WHERE lang IS NOT NULL AND lang != ''"):
    USER_LANG[_r["chat_id"]] = _r["lang"]


def now_local() -> datetime:
    return datetime.now(TZ)


def today_str() -> str:
    return now_local().strftime("%Y-%m-%d")


def day_start_ts() -> int:
    n = now_local()
    return int(n.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


def week_start_ts() -> int:
    """Joriy haftaning boshi: dushanba 00:00 (TZ bo'yicha)."""
    n = now_local()
    start = (n - timedelta(days=n.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return int(start.timestamp())


def db_touch_user(uid: int, name: str):
    name = (name or "Foydalanuvchi")[:40]
    if _NAMES.get(uid) == name:
        return
    db.execute(
        "INSERT INTO users(chat_id, name, joined) VALUES(?,?,?) "
        "ON CONFLICT(chat_id) DO UPDATE SET name=excluded.name",
        (uid, name, int(time.time())),
    )
    db.commit()
    _NAMES[uid] = name


def db_set_lang(uid: int, lang: str):
    db.execute("UPDATE users SET lang=? WHERE chat_id=?", (lang, uid))
    db.commit()


def db_add_result(uid: int, kind: str, part: str, lang: str, pct: float, raw: str, crit=None, assign_id=None) -> int:
    """Natijani saqlaydi va uning id sini qaytaradi. crit: mezonlar (dict), assign_id: guruh vazifasi."""
    cur = db.execute(
        "INSERT INTO results(chat_id, kind, part, lang, pct, raw, ts, crit, assign_id) VALUES(?,?,?,?,?,?,?,?,?)",
        (uid, kind, part, lang, float(pct), raw, int(time.time()),
         json.dumps(crit, ensure_ascii=False) if crit else None, assign_id),
    )
    db.commit()
    return cur.lastrowid


def db_toggle_anon(uid: int) -> bool:
    row = db.execute("SELECT anon FROM users WHERE chat_id=?", (uid,)).fetchone()
    new = 0 if (row and row["anon"]) else 1
    db.execute("UPDATE users SET anon=? WHERE chat_id=?", (new, uid))
    db.commit()
    return bool(new)


def db_toggle_remind(uid: int) -> bool:
    row = db.execute("SELECT remind FROM users WHERE chat_id=?", (uid,)).fetchone()
    new = 0 if (row is None or row["remind"] is None or row["remind"]) else 1
    db.execute("UPDATE users SET remind=? WHERE chat_id=?", (new, uid))
    db.commit()
    return bool(new)


def db_stats(uid: int):
    now = int(time.time())
    d7, d14 = now - 7 * 86400, now - 14 * 86400
    total = db.execute(
        "SELECT COUNT(*) AS n, AVG(pct) AS a, MAX(pct) AS m FROM results WHERE chat_id=?", (uid,)
    ).fetchone()
    by_kind = db.execute(
        "SELECT kind, COUNT(*) AS n, AVG(pct) AS a FROM results WHERE chat_id=? GROUP BY kind", (uid,)
    ).fetchall()
    w1 = db.execute(
        "SELECT COUNT(*) AS n, AVG(pct) AS a FROM results WHERE chat_id=? AND ts>=?", (uid, d7)
    ).fetchone()
    w0 = db.execute(
        "SELECT COUNT(*) AS n, AVG(pct) AS a FROM results WHERE chat_id=? AND ts>=? AND ts<?",
        (uid, d14, d7),
    ).fetchone()
    last = db.execute(
        "SELECT pct FROM results WHERE chat_id=? ORDER BY id DESC LIMIT 6", (uid,)
    ).fetchall()
    return total, by_kind, w1, w0, [r["pct"] for r in reversed(last)]


def db_week_ranking():
    return db.execute(
        "SELECT r.chat_id AS uid, u.name AS name, u.anon AS anon, COUNT(*) AS n, AVG(r.pct) AS avg_pct "
        "FROM results r JOIN users u ON u.chat_id = r.chat_id "
        "WHERE r.ts >= ? AND r.kind != 'mock' "
        "GROUP BY r.chat_id HAVING COUNT(*) >= ? ORDER BY avg_pct DESC, n DESC",
        (week_start_ts(), MIN_ATTEMPTS),
    ).fetchall()


def db_week_count(uid: int) -> int:
    return db.execute(
        "SELECT COUNT(*) AS n FROM results WHERE chat_id=? AND ts>=? AND kind != 'mock'",
        (uid, week_start_ts()),
    ).fetchone()["n"]


def db_streak(uid: int):
    """(ketma-ket kunlar soni, bugun mashq qilganmi). Kun mahalliy vaqt bo'yicha."""
    rows = db.execute(
        "SELECT DISTINCT date(ts, 'unixepoch', ?) AS d FROM results WHERE chat_id=? "
        "ORDER BY d DESC LIMIT 400",
        (f"{TZ_HOURS:+d} hours", uid),
    ).fetchall()
    days = [datetime.strptime(r["d"], "%Y-%m-%d").date() for r in rows]
    today = now_local().date()
    done_today = bool(days) and days[0] == today
    cur = today if done_today else today - timedelta(days=1)
    streak = 0
    for d in days:
        if d == cur:
            streak += 1
            cur -= timedelta(days=1)
        elif d < cur:
            break
    return streak, done_today


# ----- Kunlik limit (faqat AI tahlil: speaking va writing) -----
def usage_used(uid: int) -> int:
    row = db.execute("SELECT n FROM usage WHERE chat_id=? AND day=?", (uid, today_str())).fetchone()
    return row["n"] if row else 0


def bonus_of(uid: int) -> int:
    row = db.execute("SELECT bonus FROM users WHERE chat_id=?", (uid,)).fetchone()
    return int(row["bonus"] or 0) if row else 0


def usage_add(uid: int):
    if usage_used(uid) >= DAILY_LIMIT and bonus_of(uid) > 0:  # kunlik limit tugagan: bonusdan sarflanadi
        db.execute("UPDATE users SET bonus = bonus - 1 WHERE chat_id=?", (uid,))
    db.execute(
        "INSERT INTO usage(chat_id, day, n) VALUES(?,?,1) "
        "ON CONFLICT(chat_id, day) DO UPDATE SET n = n + 1",
        (uid, today_str()),
    )
    db.commit()


def usage_left(uid: int):
    """Bugun qolgan tahlillar soni; None = cheksiz (admin)."""
    if uid in ADMIN_IDS:
        return None
    return max(0, DAILY_LIMIT - usage_used(uid)) + bonus_of(uid)


def limit_text() -> str:
    return (
        f"\u26d4 Bugungi AI tahlil limiti tugadi ({DAILY_LIMIT} ta). Ertaga qayta urinib ko'ring.\n"
        "Reading va Listening mashqlari cheksiz."
    )


# ----- Rasm keshi -----
def pic_file_id(pid: str):
    row = db.execute("SELECT file_id FROM pictures WHERE pid=?", (pid,)).fetchone()
    return row["file_id"] if row else None


def pic_set_file_id(pid: str, fid: str):
    db.execute(
        "INSERT INTO pictures(pid, file_id) VALUES(?,?) "
        "ON CONFLICT(pid) DO UPDATE SET file_id=excluded.file_id",
        (pid, fid),
    )
    db.commit()


class TouchUser(BaseMiddleware):
    """Har bir xabar/tugmada foydalanuvchini bazada yangilab turadi."""

    async def __call__(self, handler, event, data):
        u = getattr(event, "from_user", None)
        if u and not u.is_bot:
            try:
                db_touch_user(u.id, u.first_name or u.username or "Foydalanuvchi")
            except Exception as e:  # noqa: BLE001
                log.warning("Foydalanuvchini saqlab bo'lmadi: %s", e)
        return await handler(event, data)


dp.message.outer_middleware(TouchUser())
dp.callback_query.outer_middleware(TouchUser())


# ======================= Yordamchi funksiyalar =======================
def lang_of(chat_id: int) -> str:
    return USER_LANG.get(chat_id, "en")


def esc(s) -> str:
    return html.escape(str(s))


def num(x, default: float = 0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def dicts(lst) -> list:
    """Model ba'zan ro'yxatda dict o'rniga matn qaytarishi mumkin: xavfsiz holatga keltiramiz."""
    out = []
    for m in lst if isinstance(lst, list) else []:
        out.append(m if isinstance(m, dict) else {"said": str(m)})
    return out


def level_label(score) -> str:
    """Milliy CEFR imtihoni bo'yicha: 0-37 B1 dan quyi, 38-50 B1, 51-64 B2, 65-75 C1."""
    sc = num(score)
    if sc >= 65:
        return "C1"
    if sc >= 51:
        return "B2"
    if sc >= 38:
        return "B1"
    return "A2 yoki past (B1 dan quyi)"


def postprocess_eval(ev: dict) -> dict:
    """Model javobini bir xil ko'rinishga keltiradi: ball va mezonlar 0-75, daraja yorlig'i."""
    for k in ("score", "fluency", "vocabulary", "grammar", "pronunciation", "task", "coherence"):
        if k in ev:
            ev[k] = int(max(0, min(75, round(num(ev[k])))))
    ev["level_label"] = level_label(ev.get("score", 0))
    return ev


def fmt_bullets(items) -> str:
    items = items if isinstance(items, list) else []
    return "\n".join(f"\u2022 {esc(x)}" for x in items) or "\u2014"


def fmt_mistakes(ms, limit: int = 8) -> str:
    out = []
    for i, m in enumerate(dicts(ms)[:limit], 1):
        tag = f" [{esc(m['type'])}]" if m.get("type") else ""
        lines = [f"{i}.{tag}", f"\u274c {esc(m.get('said', ''))}"]
        if m.get("correct"):
            lines.append(f"\u2705 {esc(m['correct'])}")
        if m.get("why"):
            lines.append(f"\U0001f4a1 {esc(m['why'])}")
        out.append("\n".join(lines))
    return "\n\n".join(out) or "\u2014"


def fmt_criteria(ev: dict, rows: list) -> str:
    return "\n".join(f"\u2022 {label}: {esc(ev.get(key, '?'))}/75" for key, label in rows)


SPEAK_CRITERIA = [
    ("fluency", "Fluency (ravonlik)"), ("vocabulary", "Vocabulary (lug'at)"),
    ("grammar", "Grammar (grammatika)"), ("pronunciation", "Pronunciation (talaffuz)"), ("task", "Task (vazifa)"),
]
WRITE_CRITERIA = [
    ("task", "Task (vazifa)"), ("coherence", "Coherence (izchillik)"),
    ("vocabulary", "Vocabulary (lug'at)"), ("grammar", "Grammar (grammatika)"),
]


def fmt_secs(s: int) -> str:
    return f"{s // 60} daqiqa" if s % 60 == 0 else f"{s} soniya"


def level_from_pct(pct) -> str:
    if pct >= 85:
        return "C1"
    if pct >= 70:
        return "B2"
    if pct >= 50:
        return "B1"
    if pct >= 30:
        return "A2"
    return "A1"


def footer(uid: int) -> str:
    streak, _ = db_streak(uid)
    left = usage_left(uid)
    parts = []
    if streak:
        parts.append(f"\U0001f525 Streak: {streak} kun")
    if left is not None:
        b = bonus_of(uid)
        parts.append(f"\U0001f9ee Bugun qolgan tahlil: {left}" + (f" (bonus: {b})" if b else f"/{DAILY_LIMIT}"))
    return " \u00b7 ".join(parts)


async def send_long(chat_id: int, text: str, **kw):
    markup = kw.pop("reply_markup", None)  # tugmalar faqat oxirgi bo'lak tagida turadi
    last = None
    while text:
        if len(text) <= 4000:
            chunk, text = text, ""
        else:
            cut = text.rfind("\n", 0, 4000)
            cut = cut if cut > 0 else 4000
            chunk, text = text[:cut], text[cut:].lstrip("\n")
        last = await bot.send_message(chat_id, chunk, **({**kw, "reply_markup": markup} if (markup and not text) else kw))
    return last


def make_ctx(chat_id: int) -> FSMContext:
    """Fon vazifalari (taymer) uchun foydalanuvchining FSM holatiga ulanish (shaxsiy chat)."""
    return FSMContext(storage=STORAGE, key=StorageKey(bot_id=bot.id, chat_id=chat_id, user_id=chat_id))


async def reset(state: FSMContext, chat_id: int):
    """Yangi mashq boshlashdan oldin: mock imtihonni to'xtatib, holatni tozalaydi."""
    abort_mock(chat_id)
    cancel_prep(chat_id)
    await state.clear()


# ======================= Klaviaturalar =======================
def lang_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=LANGS["en"]["label"], callback_data="lang:en"),
        InlineKeyboardButton(text=LANGS["ar"]["label"], callback_data="lang:ar"),
    ]])


# Pastdagi doimiy menyu (reply klaviatura) tugmalari
BTN_SPEAK = "\U0001f3a4 Speaking"
BTN_WRITE = "\u270d\ufe0f Writing"
BTN_READ = "\U0001f4d6 Reading"
BTN_LISTEN = "\U0001f3a7 Listening"
BTN_FULL = "\U0001f3c1 To'liq mock imtihon"
BTN_STATS = "\U0001f4c8 Statistikam"
BTN_TOP = "\U0001f3c6 Haftalik reyting"
BTN_REMIND = "\U0001f514 Eslatma"
BTN_LANG = "\U0001f310 Til"
BTN_BACK = "\u2b05\ufe0f Asosiy menyu"
BTN_SPMOCK = "\U0001f4dd Speaking mock"
BTN_MIST = "\U0001f4d2 Xatolarim"
BTN_VOCAB = "\U0001f4da Lug'at"
BTN_TASKS = "\U0001f4cb Vazifalarim"
BTN_INVITE = "\U0001f381 Do'st taklif qilish"
BTN_SITE = "\U0001f310 Sayt (Mini App)"
BTN_CHAT = "\U0001f4ac AI suhbatdosh"
BTN_DUEL = "\u2694\ufe0f Duel"
SP_BUTTONS = {"\U0001f3a4 Speaking 1.1": "p1", "\U0001f5bc Speaking 1.2 (rasm)": "p12", "\U0001f3a4 Part 2": "p2", "\U0001f3a4 Part 3": "p3"}
WR_BUTTONS = {v[0]: k for k, v in WR_INFO.items()}
MENU_TEXTS = {
    BTN_SPEAK, BTN_WRITE, BTN_READ, BTN_LISTEN, BTN_FULL, BTN_STATS, BTN_TOP,
    BTN_REMIND, BTN_LANG, BTN_BACK, BTN_SPMOCK, BTN_MIST, BTN_VOCAB, BTN_TASKS, BTN_INVITE, BTN_CHAT, BTN_DUEL,
    *SP_BUTTONS, *WR_BUTTONS,
}


def _reply_kb(rows: list, placeholder: str) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=t[0], web_app=WebAppInfo(url=t[1])) if isinstance(t, tuple) else KeyboardButton(text=t)
             for t in row]
            for row in rows
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder=placeholder,
    )


def menu_kb() -> ReplyKeyboardMarkup:
    """Asosiy menyu: ekranning pastida doimiy turadi."""
    rows = [
        [BTN_SPEAK, BTN_WRITE],
        [BTN_READ, BTN_LISTEN],
        [BTN_FULL],
        [BTN_CHAT, BTN_DUEL],
        [BTN_MIST, BTN_VOCAB],
        [BTN_TASKS, BTN_STATS],
        [BTN_TOP, BTN_INVITE],
        [BTN_REMIND, BTN_LANG],
    ]
    if SITE_URL:  # Telegram ichida ochiladigan sayt (Mini App)
        rows.append([(BTN_SITE, SITE_URL)])
    return _reply_kb(rows, "Bo'limni tanlang")


def speaking_kb() -> ReplyKeyboardMarkup:
    return _reply_kb([[t] for t in SP_BUTTONS] + [[BTN_SPMOCK], [BTN_BACK]], "Speaking bo'limi")


def writing_kb() -> ReplyKeyboardMarkup:
    return _reply_kb([[t] for t in WR_BUTTONS] + [[BTN_BACK]], "Writing turini tanlang")


def items_kb(lang: str, kind: str) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=f"{i + 1}. {it['title']}", callback_data=f"item:{kind}:{i}")]
            for i, it in enumerate(CONTENT[lang][kind])]
    rows.append([InlineKeyboardButton(text="\u2b05\ufe0f Menyu", callback_data="menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ======================= Gemini =======================
def is_quota_error(e: Exception) -> bool:
    s = str(e)
    return any(t in s for t in ("429", "RESOURCE_EXHAUSTED", "503", "UNAVAILABLE"))


def _parse_json(text: str) -> dict:
    text = (text or "").strip()
    text = text[text.find("{"): text.rfind("}") + 1]
    return json.loads(text)


async def _gemini_json(system: str, contents: list) -> dict:
    """So'rovni modellar bo'yicha ketma-ket sinaydi, limitda kutib qayta urinadi."""
    base = dict(system_instruction=system, response_mime_type="application/json")
    configs = []
    try:  # eski SDK'da thinking_level bo'lmasa, shu variant o'tkazib yuboriladi
        configs.append(gtypes.GenerateContentConfig(
            **base, thinking_config=gtypes.ThinkingConfig(thinking_level=THINKING.upper())
        ))
    except Exception as e:  # noqa: BLE001
        log.warning("thinking_level ishlamadi (google-genai ni yangilang): %s", e)
    configs.append(gtypes.GenerateContentConfig(**base))  # thinking'siz zaxira variant

    errors: list[str] = []
    async with GEMINI_SEM:
        for attempt in range(RETRY_ROUNDS):
            quota_hit = False
            for model in GEMINI_MODELS:
                for cfg in configs:
                    try:
                        resp = await gemini.aio.models.generate_content(
                            model=model, contents=contents, config=cfg
                        )
                        return _parse_json(resp.text)
                    except Exception as e:  # noqa: BLE001
                        log.warning("Gemini xatosi (%s): %s", model, e)
                        msg = f"{model}: {str(e)[:250]}"
                        if msg not in errors:
                            errors.append(msg)
                        if is_quota_error(e):
                            quota_hit = True
                            break
            if not quota_hit:
                break
            await asyncio.sleep(3 * (attempt + 1))
    raise RuntimeError("\n".join(errors) or "Gemini javob bermadi")


async def evaluate_audio(lang: str, part: str, question: str, audio: bytes, mime: str) -> dict:
    """Ovozni Gemini'ga yuboradi: transkript + baho bitta so'rovda."""
    system = SYSTEM_PROMPT.replace("{language}", LANGS[lang]["exam"])
    contents = [
        f"Part: {PART_NAMES.get(part, part)}\nQuestion: {question}\n\nEvaluate the candidate's audio answer.",
        gtypes.Part.from_bytes(data=audio, mime_type=mime),
    ]
    return postprocess_eval(await _gemini_json(system, contents))


async def evaluate_text(lang: str, wtype: str, task: str, text: str) -> dict:
    system = (
        WRITING_PROMPT.replace("{language}", LANGS[lang]["exam"])
        .replace("{task_type}", WR_TYPE_EN.get(wtype, "text"))
        .replace("{words}", str(WR_INFO.get(wtype, ("", 100, 0))[1]))
    )
    contents = [f"Writing task:\n{task}\n\nCandidate's answer:\n{text}\n\nEvaluate the answer."]
    return postprocess_eval(await _gemini_json(system, contents))


async def evaluate_extras(lang: str, kind: str, task: str, text: str, mistakes=None) -> dict:
    """Ikkinchi qism: to'g'rilangan variant, maslahat, namunaviy javob (faqat matn, shuning uchun tez)."""
    speaking = kind == "speaking"
    system = (
        EXTRAS_PROMPT.replace("{language}", LANGS[lang]["exam"])
        .replace("{skill}", "speaking" if speaking else "writing")
        .replace("{what}", "the speaking question" if speaking else "the writing task")
        .replace("{answer_kind}", "spoken answer" if speaking else "text")
        .replace("{model_key}", "improved_answer" if speaking else "improved_text")
    )
    parts = [
        f"{'Question' if speaking else 'Task'}:\n{task}",
        f"Candidate's {'transcript' if speaking else 'text'}:\n{text}",
    ]
    ms = dicts(mistakes)
    if ms:
        parts.append("Mistakes already found:\n" + json.dumps(ms, ensure_ascii=False)[:2500])
    return await _gemini_json(system, ["\n\n".join(parts)])


def format_extras(ex: dict, model_key: str) -> str:
    parts = []
    if ex.get("corrected_text"):
        parts.append(f"\u270f\ufe0f <b>To'g'rilangan variant</b>\n{esc(ex['corrected_text'])}")
    parts.append(f"\U0001f4c8 <b>Maslahat</b>\n{fmt_bullets(ex.get('advice'))}")
    if ex.get(model_key):
        parts.append(f"\U0001f5e3 <b>Namunaviy javob</b>\n{esc(ex[model_key])}")
    return "\n\n".join(parts)


async def send_extras(chat_id: int, awaitable, model_key: str, kb_fn=None):
    """Ikkinchi qismni kutib, alohida xabar qilib yuboradi (xato bo'lsa, asosiy natijaga zarar yetmaydi).
    kb_fn(extras|None) -> xabar tagidagi tugmalar (tinglash, qayta urinish, baho)."""
    try:
        ex = await awaitable
        kw = {"reply_markup": kb_fn(ex)} if kb_fn and kb_fn(ex) else {}
        await send_long(chat_id, format_extras(ex, model_key), **kw)
    except Exception as e:  # noqa: BLE001
        log.warning("Qo'shimcha qism tayyor bo'lmadi: %s", e)
        kw = {"reply_markup": kb_fn(None)} if kb_fn and kb_fn(None) else {}
        await bot.send_message(chat_id, "\u26a0\ufe0f To'g'rilangan variant va maslahat hozir tayyor bo'lmadi.", **kw)


def eval_error_text(e: Exception) -> str:
    if is_quota_error(e):
        return "\u23f3 Hozir server band (limit). 1 daqiqadan keyin qayta yuborib ko'ring."
    return f"\u274c Xatolik: {esc(e)}\nBiroz kutib, qayta yuborib ko'ring."


# ======================= Rasmlar (Part 1.2) =======================
PIC_LOCKS: dict[str, asyncio.Lock] = {}
GEN_FAIL_UNTIL = 0.0  # rasm yaratish xizmati ishlamasa, shu vaqtgacha yaratiladigan rasmlar berilmaydi
LAST_PIC_ERROR = ""  # oxirgi rasm xatosining sababi (admin ko'ra oladi)


def pic_error(msg) -> None:
    global LAST_PIC_ERROR
    LAST_PIC_ERROR = str(msg)[:400]
    log.warning("Rasm xatosi: %s", LAST_PIC_ERROR)


async def gen_picture_bytes(pic: dict):
    """-> (bytes | None, xato matni). Gemini rasm modeli orqali yaratadi."""
    prompt = (
        "Create a realistic, natural-looking photograph with no text, captions, logos or watermarks. "
        + pic["prompt"]
    )
    errors: list[str] = []
    async with GEMINI_SEM:
        for model in PIC_MODELS:
            try:
                resp = await gemini.aio.models.generate_content(
                    model=model,
                    contents=[prompt],
                    config=gtypes.GenerateContentConfig(response_modalities=["TEXT", "IMAGE"]),
                )
                for cand in resp.candidates or []:
                    content = getattr(cand, "content", None)
                    for part in (getattr(content, "parts", None) or []):
                        data = getattr(getattr(part, "inline_data", None), "data", None)
                        if data:
                            return (base64.b64decode(data) if isinstance(data, str) else data), ""
                errors.append(f"{model}: rasm qaytmadi")
            except Exception as e:  # noqa: BLE001
                log.warning("Rasm yaratilmadi (%s): %s", model, e)
                errors.append(f"{model}: {str(e)[:200]}")
    return None, " | ".join(errors)


async def ensure_picture_file(pic: dict):
    """-> (fayl yo'li | None, xato). Rasm diskda bo'lmasa, yaratib saqlaydi."""
    path = PIC_DIR / f"{pic['id']}.png"
    if path.exists():
        return path, ""
    lock = PIC_LOCKS.setdefault(pic["id"], asyncio.Lock())
    async with lock:
        if path.exists():
            return path, ""
        data, err = await gen_picture_bytes(pic)
        global GEN_FAIL_UNTIL
        if not data:
            GEN_FAIL_UNTIL = time.time() + 600
            pic_error(err or "rasm yaratilmadi")
            return None, err
        GEN_FAIL_UNTIL = 0.0
        PIC_DIR.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path, ""


def pic_available(p: dict) -> bool:
    """Kitob rasmi, diskda tayyor rasm, yoki rasm yaratish xizmati ishlayotgan bo'lsa."""
    return bool(p.get("data")) or (PIC_DIR / f"{p['id']}.png").exists() or time.time() >= GEN_FAIL_UNTIL


def pictures_for(lang: str) -> list:
    """Shu til uchun ko'rsatsa bo'ladigan rasmli savollar (kitob rasmlari faqat o'z tili uchun)."""
    return [p for p in PICTURES if (not p.get("langs") or lang in p["langs"]) and pic_available(p)]


def book_pic_paths(pic: dict) -> list:
    """Kitob rasmlari JSON ichida base64 ko'rinishida: diskka yozib, fayl yo'llarini qaytaradi."""
    PIC_DIR.mkdir(parents=True, exist_ok=True)
    paths = []
    for i, b in enumerate(pic.get("data") or []):
        f = PIC_DIR / f"{pic['id']}_{i}.jpg"
        if not f.exists():
            f.write_bytes(base64.b64decode(b))
        paths.append(f)
    return paths


async def send_picture_pair(chat_id: int, pic: dict) -> bool:
    """Ikki rasmni bitta albom qilib yuboradi; Telegram file_id lari keshlanadi."""
    try:
        paths = book_pic_paths(pic)
    except Exception as e:  # noqa: BLE001
        pic_error(f"Kitob rasmlarini diskka yozib bo'lmadi ({PIC_DIR}): {e}")
        return False
    keys = [f"{pic['id']}#{i}" for i in range(len(paths))]
    for use_cache in (True, False):
        media = []
        for k, path in zip(keys, paths):
            fid = pic_file_id(k) if use_cache else None
            media.append(InputMediaPhoto(media=fid or BufferedInputFile(path.read_bytes(), filename=path.name)))
        try:
            msgs = await bot.send_media_group(chat_id, media)
        except Exception as e:  # noqa: BLE001
            pic_error(f"Rasmlar albomi yuborilmadi ({pic['id']}, kesh={use_cache}): {e}")
            continue
        for k, m in zip(keys, msgs):
            if m.photo and not pic_file_id(k):
                pic_set_file_id(k, m.photo[-1].file_id)
        return True
    return False


async def send_picture(chat_id: int, pic: dict) -> bool:
    """Rasmni yuboradi (avval Telegram file_id keshidan). Muvaffaqiyatli bo'lsa True."""
    if pic.get("data"):
        return await send_picture_pair(chat_id, pic)
    try:
        await bot.send_chat_action(chat_id, "upload_photo")
    except Exception:  # noqa: BLE001
        pass
    fid = pic_file_id(pic["id"])
    if fid:
        try:
            await bot.send_photo(chat_id, fid)
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("file_id ishlamadi, qayta yuboramiz: %s", e)
    path, err = await ensure_picture_file(pic)
    if path is None:
        pic_error(f"Rasm olinmadi ({pic['id']}): {err}")
        return False
    try:
        msg = await bot.send_photo(chat_id, BufferedInputFile(path.read_bytes(), filename=path.name))
        pic_set_file_id(pic["id"], msg.photo[-1].file_id)
        return True
    except Exception as e:  # noqa: BLE001
        pic_error(f"Rasm yuborilmadi ({pic['id']}): {e}")
        return False


# ======================= Boshlash va menyu =======================
@dp.message(CommandStart())
async def start(message: types.Message, state: FSMContext, command: CommandObject):
    args = (command.args or "").strip()
    if args.startswith("web_"):  # saytdan \u00abTelegram orqali kirish\u00bb
        pend = WEB_PENDING.get(args[4:])
        if pend and pend["uid"] is None and time.time() - pend["t"] < WEB_LOGIN_TTL:
            pend["uid"] = message.chat.id
            await message.answer(
                "\u2705 Saytga kirish tasdiqlandi. Brauzerdagi sahifaga qayting, u o'zi ochiladi.",
                reply_markup=menu_kb(),
            )
        else:
            await message.answer("\u26a0\ufe0f Kirish havolasi eskirgan. Saytda \u00abTelegram orqali kirish\u00bb ni qaytadan bosing.")
        return
    await reset(state, message.chat.id)
    if args.startswith("duel_"):  # do'stning duel havolasi
        await duel_join(message, state, args[5:])
        return
    if args.startswith("g_"):  # o'qituvchi guruhiga qo'shilish havolasi
        await join_group(message, args[2:])
        return
    if args.startswith("ref_"):  # do'st taklifi
        try:
            await handle_referral(message, int(args[4:]))
        except ValueError:
            pass
    site = f"\n\n\U0001f310 Veb-sayt: {SITE_URL}" if SITE_URL else ""
    await message.answer(
        "Salom! Men CEFR mock botiman \U0001f399\U0001f4d6\U0001f3a7\u270d\ufe0f\n\n"
        "Speaking (ovozli javob, rasm tavsifi), Writing, Reading, Listening va taymerli "
        "to'liq mock imtihon bor." + site + "\n\nTilni tanlang:",
        reply_markup=lang_kb(),
    )


@dp.message(Command("site"))
async def site_cmd(message: types.Message):
    await message.answer(f"\U0001f310 Veb-sayt: {SITE_URL}" if SITE_URL else "Veb-sayt manzili hali sozlanmagan.")


@dp.message(Command("menu"))
async def menu_cmd(message: types.Message, state: FSMContext):
    await reset(state, message.chat.id)
    await message.answer("Bo'limni tanlang:", reply_markup=menu_kb())


@dp.message(Command("cancel"))
async def cancel_cmd(message: types.Message, state: FSMContext):
    had = message.chat.id in MOCKS
    await reset(state, message.chat.id)
    await message.answer("\u274c Imtihon to'xtatildi." if had else "Bekor qilindi.", reply_markup=menu_kb())


# ======================= Statistika, reyting, limit, eslatma =======================
def format_stats(uid: int) -> str:
    total, by_kind, w1, w0, last = db_stats(uid)
    if not total["n"]:
        return "Hali natijalar yo'q. Biror mashq bajaring, statistikangiz shu yerda chiqadi \U0001f4ca"
    names = {
        "speaking": "\U0001f3a4 Speaking", "writing": "\u270d\ufe0f Writing", "reading": "\U0001f4d6 Reading",
        "listening": "\U0001f3a7 Listening", "mock": "\U0001f3c1 Mock imtihon",
    }
    streak, done = db_streak(uid)
    lines = [
        "\U0001f4c8 <b>Sizning statistikangiz</b>",
        "",
        f"Jami mashqlar: <b>{total['n']}</b>",
        f"O'rtacha: <b>{total['a']:.0f}%</b> \u00b7 Eng yaxshi: <b>{total['m']:.0f}%</b>",
        f"\U0001f525 Streak: <b>{streak} kun</b>" + ("" if done else " (bugun hali mashq qilmadingiz)"),
        "",
    ]
    for r in by_kind:
        extra = f" (\u2248{r['a'] * 0.75:.0f}/75)" if r["kind"] in ("speaking", "writing") else ""
        lines.append(f"{names.get(r['kind'], r['kind'])}: {r['a']:.0f}%{extra} \u00b7 {r['n']} ta")
    lines.append("")
    if w1["n"]:
        t = f"Oxirgi 7 kun: <b>{w1['a']:.0f}%</b> ({w1['n']} ta mashq)"
        if w0["n"]:
            diff = w1["a"] - w0["a"]
            arrow = "\u25b2" if diff >= 0 else "\u25bc"
            t += f"\nOldingi 7 kunga nisbatan: {arrow} {abs(diff):.0f}%"
        lines.append(t)
    else:
        lines.append("Oxirgi 7 kunda mashq qilmagansiz.")
    if len(last) > 1:
        lines.append("Oxirgi natijalar: " + " \u2192 ".join(f"{p:.0f}" for p in last))
    return "\n".join(lines) + crit_trend_text(uid)


def format_top(uid: int) -> str:
    rows = db_week_ranking()
    start_dt = datetime.fromtimestamp(week_start_ts(), TZ)
    lines = ["\U0001f3c6 <b>Haftalik reyting</b>", f"{start_dt:%d.%m} dan boshlab (har dushanba yangilanadi)", ""]
    medals = ["\U0001f947", "\U0001f948", "\U0001f949"]
    if not rows:
        lines.append(f"Bu hafta hali hech kim {MIN_ATTEMPTS} ta mashq bajarmagan. Birinchi bo'ling! \U0001f4aa")
    me_rank = None
    for i, r in enumerate(rows, 1):
        if r["uid"] == uid:
            me_rank = i
    for i, r in enumerate(rows[:10], 1):
        mark = medals[i - 1] if i <= 3 else f"{i}."
        name = "Anonim" if (r["anon"] and r["uid"] != uid) else esc(r["name"] or "Foydalanuvchi")
        if r["uid"] == uid:
            name = f"<b>{name} (siz)</b>"
        lines.append(f"{mark} {name} \u2014 {r['avg_pct']:.0f}% ({r['n']} ta)")
    if me_rank and me_rank > 10:
        me = rows[me_rank - 1]
        lines += ["\u2026", f"{me_rank}. <b>Siz</b> \u2014 {me['avg_pct']:.0f}% ({me['n']} ta)"]
    elif not me_rank:
        have = db_week_count(uid)
        need = max(0, MIN_ATTEMPTS - have)
        lines += ["", f"Reytingga kirish uchun yana <b>{need}</b> ta mashq bajaring (bu hafta: {have} ta)."]
    lines += [
        "",
        f"<i>O'rtacha natija (%) bo'yicha, haftada kamida {MIN_ATTEMPTS} ta mashq. "
        "Speaking va Writing bali /75 dan foizga aylantiriladi. "
        "Ismingiz Telegramdagi ismingiz bilan ko'rinadi, yashirish: /anon</i>",
    ]
    return "\n".join(lines)


def top_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="\U0001f576 Ismni yashirish / ko'rsatish", callback_data="anon")],
        [InlineKeyboardButton(text="\u2b05\ufe0f Menyu", callback_data="menu")],
    ])


def anon_text(on: bool) -> str:
    return ("\U0001f576 Endi reytingda boshqalarga \u00abAnonim\u00bb bo'lib ko'rinasiz." if on
            else "\U0001f464 Endi reytingda ismingiz ko'rinadi.")


def remind_text(on: bool) -> str:
    return (f"\U0001f514 Kunlik eslatma yoqildi (har kuni soat {REMIND_HOUR}:00, agar o'sha kuni mashq qilmagan bo'lsangiz)."
            if on else "\U0001f515 Kunlik eslatma o'chirildi.")


def limit_info(uid: int) -> str:
    left = usage_left(uid)
    if left is None:
        return "\U0001f9ee Siz adminsiz: AI tahlil cheksiz."
    return (f"\U0001f9ee Bugun AI tahlil: <b>{usage_used(uid)}/{DAILY_LIMIT}</b> ishlatilgan, "
            f"<b>{left}</b> ta qoldi.\nReading va Listening cheksiz. Limit har kuni 00:00 da yangilanadi.")


@dp.message(Command("stats"))
async def stats_cmd(message: types.Message):
    await message.answer(format_stats(message.chat.id))


@dp.message(Command("top"))
async def top_cmd(message: types.Message):
    await message.answer(format_top(message.chat.id), reply_markup=top_kb())


@dp.message(Command("anon"))
async def anon_cmd(message: types.Message):
    await message.answer(anon_text(db_toggle_anon(message.chat.id)))


@dp.message(Command("reminder"))
async def reminder_cmd(message: types.Message):
    await message.answer(remind_text(db_toggle_remind(message.chat.id)))


@dp.message(Command("limit"))
async def limit_cmd(message: types.Message):
    await message.answer(limit_info(message.chat.id))


@dp.callback_query(F.data == "stats")
async def stats_cb(cb: types.CallbackQuery):
    await cb.answer()
    await cb.message.answer(format_stats(cb.message.chat.id))


@dp.callback_query(F.data == "top")
async def top_cb(cb: types.CallbackQuery):
    await cb.answer()
    await cb.message.answer(format_top(cb.message.chat.id), reply_markup=top_kb())


@dp.callback_query(F.data == "anon")
async def anon_cb(cb: types.CallbackQuery):
    await cb.answer(anon_text(db_toggle_anon(cb.message.chat.id)), show_alert=True)


@dp.callback_query(F.data == "remind")
async def remind_cb(cb: types.CallbackQuery):
    await cb.answer(remind_text(db_toggle_remind(cb.message.chat.id)), show_alert=True)


# ======================= Admin: e'lon, statistika, rasmlar =======================
async def _send_one(uid: int, src, text: str):
    if src:
        await bot.copy_message(uid, src.chat.id, src.message_id)
    else:
        await bot.send_message(uid, text)


@dp.message(Command("broadcast"), F.from_user.id.in_(ADMIN_IDS))
async def broadcast(message: types.Message, command: CommandObject, state: FSMContext):
    await reset(state, message.chat.id)
    src = message.reply_to_message
    text = (command.args or "").strip()
    if not src and not text:
        await message.answer(
            "Foydalanish:\n/broadcast <i>matn</i>\n"
            "yoki biror xabarga (rasm, video ham mumkin) reply qilib /broadcast yozing."
        )
        return
    users = [r["chat_id"] for r in db.execute("SELECT chat_id FROM users").fetchall()]
    note = await message.answer(f"\U0001f4e2 Yuborilmoqda: {len(users)} ta foydalanuvchi...")
    ok = fail = 0
    for uid in users:
        try:
            try:
                await _send_one(uid, src, text)
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after)
                await _send_one(uid, src, text)
            ok += 1
        except TelegramForbiddenError:  # foydalanuvchi botni bloklagan
            db.execute("DELETE FROM users WHERE chat_id=?", (uid,))
            fail += 1
        except Exception:  # noqa: BLE001
            fail += 1
        await asyncio.sleep(0.05)  # Telegram limiti: ~30 xabar/soniya
    db.commit()
    await note.edit_text(f"\u2705 Yuborildi: {ok}\n\u274c Yuborilmadi: {fail}")


@dp.message(Command("admin"), F.from_user.id.in_(ADMIN_IDS))
async def admin_cmd(message: types.Message):
    ds = day_start_ts()
    q = lambda sql, *a: db.execute(sql, a).fetchone()[0]  # noqa: E731
    total = q("SELECT COUNT(*) FROM users")
    new_today = q("SELECT COUNT(*) FROM users WHERE joined >= ?", ds)
    active_today = q("SELECT COUNT(DISTINCT chat_id) FROM results WHERE ts >= ?", ds)
    active_week = q("SELECT COUNT(DISTINCT chat_id) FROM results WHERE ts >= ?", week_start_ts())
    results_all = q("SELECT COUNT(*) FROM results")
    ai_today = q("SELECT COALESCE(SUM(n), 0) FROM usage WHERE day = ?", today_str())
    gen_total = len([p for p in PICTURES if not p.get("data")])
    pics_ready = len(list(PIC_DIR.glob("*.png"))) if PIC_DIR.exists() else 0
    fb_up = q("SELECT COUNT(*) FROM results WHERE vote = 1")
    fb_down = q("SELECT COUNT(*) FROM results WHERE vote = 0")
    n_groups = q("SELECT COUNT(*) FROM groups")
    n_teachers = q("SELECT COUNT(*) FROM users WHERE role = 'teacher'")
    await message.answer(
        "\U0001f6e0 <b>Admin statistika</b>\n\n"
        f"Foydalanuvchilar: <b>{total}</b> (bugun yangi: {new_today})\n"
        f"Faol bugun: <b>{active_today}</b> \u00b7 shu hafta: <b>{active_week}</b>\n"
        f"Jami natijalar: <b>{results_all}</b>\n"
        f"Bugungi AI tahlillar: <b>{ai_today}</b> (limit: {DAILY_LIMIT}/kishi)\n"
        f"Tayyor rasmlar: <b>{pics_ready}/{gen_total}</b> \u00b7 kitob rasmlari: <b>{len(PICTURES) - gen_total}</b> juft\n\n"
        f"\U0001f44d/\U0001f44e tahlil bahosi: <b>{fb_up}</b> / <b>{fb_down}</b> \u00b7 guruhlar: <b>{n_groups}</b> \u00b7 o'qituvchilar: <b>{n_teachers}</b>\n\n"
        "Buyruqlar: /broadcast, /genpics, /pictest, /remindtest, /addteacher"
    )


@dp.message(Command("genpics"), F.from_user.id.in_(ADMIN_IDS))
async def genpics_cmd(message: types.Message):
    todo = [p for p in PICTURES if not p.get("data")]  # kitob rasmlari tayyor, yaratilmaydi
    if not todo:
        await message.answer("Yaratiladigan rasm yo'q (content_extra.json da 'pictures' topilmadi).")
        return
    note = await message.answer(f"\U0001f5bc Rasmlar tayyorlanmoqda: 0/{len(todo)}")
    ok, bad = 0, []
    for i, pic in enumerate(todo, 1):
        path, err = await ensure_picture_file(pic)
        if path is None:
            bad.append(f"{pic['id']}: {err[:160]}")
        else:
            ok += 1
        try:
            await note.edit_text(f"\U0001f5bc Rasmlar tayyorlanmoqda: {i}/{len(todo)}")
        except Exception:  # noqa: BLE001
            pass
    text = f"\U0001f5bc Tayyor: <b>{ok}/{len(todo)}</b>"
    if bad:
        text += "\n\n\u274c Yaratilmadi:\n" + "\n".join(esc(b) for b in bad[:3])
        text += "\n\nEhtimol, rasm modeli sizning kalitingizda yoqilmagan (pullik tarif kerak bo'lishi mumkin)."
    await send_long(message.chat.id, text)


@dp.message(Command("pictest"), F.from_user.id.in_(ADMIN_IDS))
async def pictest_cmd(message: types.Message):
    book = [p for p in PICTURES if p.get("data")]
    gen = [p for p in PICTURES if not p.get("data")]
    writable = "ha" if os.access(PIC_DIR.parent, os.W_OK) else "YO'Q"
    ready = sum(1 for p in gen if (PIC_DIR / f"{p['id']}.png").exists())
    lines = [
        "\U0001f5bc <b>Rasm diagnostikasi</b>",
        f"Papka: <code>{esc(PIC_DIR)}</code> (yozish mumkin: {writable})",
        f"Kitob juftlari: <b>{len(book)}</b> \u00b7 AI rasmlar: <b>{ready}/{len(gen)}</b> tayyor",
    ]
    if book:
        ok = await send_picture_pair(message.chat.id, book[0])
        lines.append("Kitob jufti yuborildi: \u2705" if ok else f"Kitob jufti: \u274c {esc(LAST_PIC_ERROR)}")
    else:
        lines.append("Kitob juftlari yo'q: content_book.json yuklanmagan yoki o'qilmagan.")
    if gen:
        path, err = await ensure_picture_file(gen[0])
        lines.append("AI rasm yaratish: \u2705 ishlayapti" if path else f"AI rasm yaratish: \u274c {esc((err or LAST_PIC_ERROR)[:300])}")
    await send_long(message.chat.id, "\n".join(lines))


@dp.message(Command("remindtest"), F.from_user.id.in_(ADMIN_IDS))
async def remindtest_cmd(message: types.Message):
    await message.answer(reminder_text(message.chat.id), reply_markup=reminder_kb())


# ======================= Kunlik eslatma =======================
def reminder_text(uid: int) -> str:
    streak, _ = db_streak(uid)
    if streak:
        text = (f"\U0001f514 Bugun hali mashq qilmadingiz!\n\U0001f525 Streakingiz: <b>{streak} kun</b>. "
                "Uzilib qolmasin, bitta qisqa mashq yetarli.")
    else:
        text = "\U0001f514 Bugun hali mashq qilmadingiz. Bitta qisqa mashq bilan boshlaymiz! \U0001f4aa"
    word = daily_word_text(lang_of(uid))
    return text + ("\n\n" + word if word else "")


def reminder_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="\U0001f3a4 Hozir mashq qilish", callback_data="part:p1")],
        [InlineKeyboardButton(text="\U0001f515 Eslatmani o'chirish", callback_data="remind")],
    ])


async def reminder_tick():
    """REMIND_HOUR da, bugun mashq qilmagan (va ilgari kamida bir marta mashq qilgan) foydalanuvchilarga yuboradi."""
    now = now_local()
    if now.hour != REMIND_HOUR:
        return 0
    today = today_str()
    rows = db.execute(
        "SELECT chat_id FROM users WHERE remind = 1 AND (last_remind IS NULL OR last_remind != ?) "
        "AND EXISTS (SELECT 1 FROM results r WHERE r.chat_id = users.chat_id)",
        (today,),
    ).fetchall()
    sent = 0
    for r in rows:
        uid = r["chat_id"]
        db.execute("UPDATE users SET last_remind=? WHERE chat_id=?", (today, uid))
        db.commit()
        _, done = db_streak(uid)
        if done:
            continue
        try:
            await bot.send_message(uid, reminder_text(uid), reply_markup=reminder_kb())
            sent += 1
        except TelegramForbiddenError:
            db.execute("UPDATE users SET remind=0 WHERE chat_id=?", (uid,))
            db.commit()
        except Exception as e:  # noqa: BLE001
            log.warning("Eslatma yuborilmadi (%s): %s", uid, e)
        await asyncio.sleep(0.05)
    return sent


async def reminder_loop():
    while True:
        try:
            await reminder_tick()
            await weekly_tick()
        except Exception as e:  # noqa: BLE001
            log.warning("Eslatma sikli xatosi: %s", e)
        await asyncio.sleep(60)


# ======================= Til va menyu tugmalari =======================
@dp.callback_query(F.data == "menu")
async def menu_cb(cb: types.CallbackQuery, state: FSMContext):
    await cb.answer()
    await reset(state, cb.message.chat.id)
    await cb.message.answer("Bo'limni tanlang:", reply_markup=menu_kb())


@dp.callback_query(F.data == "chlang")
async def change_lang(cb: types.CallbackQuery, state: FSMContext):
    await cb.answer()
    await reset(state, cb.message.chat.id)
    await cb.message.answer("Tilni tanlang:", reply_markup=lang_kb())


@dp.callback_query(F.data.startswith("lang:"))
async def set_lang(cb: types.CallbackQuery, state: FSMContext):
    await cb.answer()
    await reset(state, cb.message.chat.id)
    lang = cb.data.split(":")[1]
    USER_LANG[cb.message.chat.id] = lang
    db_set_lang(cb.message.chat.id, lang)
    await cb.message.answer(f"Til: {LANGS[lang]['label']}\nBo'limni tanlang:", reply_markup=menu_kb())


# ======================= Pastdagi doimiy menyu tugmalari =======================
@dp.message(F.text.in_(MENU_TEXTS))
async def menu_text(message: types.Message, state: FSMContext):
    chat_id, t = message.chat.id, message.text
    # Imtihon vaqtida tasodifan bosilib ketmasligi uchun: faqat ma'lumot tugmalari ishlaydi
    if chat_id in MOCKS and t not in (BTN_STATS, BTN_TOP, BTN_REMIND, BTN_INVITE):
        await message.answer("\U0001f3c1 Mock imtihon davom etmoqda. To'xtatish uchun /cancel yozing.")
        return
    if t == BTN_STATS:
        await message.answer(format_stats(chat_id))
    elif t == BTN_TOP:
        await message.answer(format_top(chat_id), reply_markup=top_kb())
    elif t == BTN_REMIND:
        await message.answer(remind_text(db_toggle_remind(chat_id)))
    elif t == BTN_MIST:
        await message.answer(mistakes_overview(chat_id), reply_markup=mistakes_kb())
    elif t == BTN_VOCAB:
        await vocab_menu(chat_id)
    elif t == BTN_TASKS:
        await tasks_list(chat_id)
    elif t == BTN_INVITE:
        await message.answer(invite_text(chat_id))
    elif t == BTN_CHAT:
        await chat_start(chat_id, state)
    elif t == BTN_DUEL:
        await message.answer("\u2694\ufe0f Duel uchun savol turini tanlang. Avval o'zingiz javob berasiz, keyin do'stingizga havola yuborasiz.", reply_markup=duel_kb())
    elif t == BTN_BACK:
        await reset(state, chat_id)
        await message.answer("Bo'limni tanlang:", reply_markup=menu_kb())
    elif t == BTN_SPEAK:
        await reset(state, chat_id)
        await message.answer("\U0001f3a4 Speaking bo'limi. Mashq turini tanlang:", reply_markup=speaking_kb())
    elif t == BTN_WRITE:
        await reset(state, chat_id)
        await message.answer("\u270d\ufe0f Writing turini tanlang:", reply_markup=writing_kb())
    elif t in (BTN_READ, BTN_LISTEN):
        await reset(state, chat_id)
        await send_items_list(chat_id, "reading" if t == BTN_READ else "listening")
    elif t == BTN_FULL:
        await reset(state, chat_id)
        await fullmock_prompt(chat_id)
    elif t == BTN_LANG:
        await reset(state, chat_id)
        await message.answer("Tilni tanlang:", reply_markup=lang_kb())
    elif t == BTN_SPMOCK:
        await reset(state, chat_id)
        await start_speaking_mock(chat_id, state)
    elif t in SP_BUTTONS:
        await reset(state, chat_id)
        await ask_question(chat_id, state, SP_BUTTONS[t], [])
    elif t in WR_BUTTONS:
        await reset(state, chat_id)
        if not await start_writing(chat_id, state, WR_BUTTONS[t]):
            await message.answer("Bu til uchun hozircha vazifa yo'q.", reply_markup=menu_kb())


# ======================= SPEAKING =======================
PREP: dict[int, asyncio.Task] = {}
PREP_SECS = int(os.environ.get("PREP_SECONDS", "60"))  # Part 2: o'ylash uchun vaqt


def cancel_prep(chat_id: int) -> None:
    t = PREP.pop(chat_id, None)
    if t is not None and t is not asyncio.current_task():
        t.cancel()


async def _prep_timer(chat_id: int, secs: int):
    half = secs // 2
    try:
        await asyncio.sleep(half)
        d = await make_ctx(chat_id).get_data()
        if d.get("part") != "p2":
            return
        await bot.send_message(chat_id, f"\u23f3 {secs - half} soniya qoldi...")
        await asyncio.sleep(secs - half)
        d = await make_ctx(chat_id).get_data()
        if d.get("part") == "p2":
            await bot.send_message(chat_id, f"\U0001f399 <b>Vaqt tugadi, endi gapiring!</b> (~{PART_TIME['p2']} soniya)")
    except asyncio.CancelledError:
        pass
    except Exception as e:  # noqa: BLE001
        log.warning("Tayyorgarlik taymeri xatosi: %s", e)
    finally:
        if PREP.get(chat_id) is asyncio.current_task():
            PREP.pop(chat_id, None)


async def start_prep(chat_id: int):
    cancel_prep(chat_id)
    await bot.send_message(
        chat_id,
        f"\u23f3 <b>Tayyorgarlik: {PREP_SECS} soniya.</b> Savol ustida o'ylang, qisqa reja tuzing. "
        "Tayyor bo'lsangiz, hoziroq ovozli javob yuborishingiz mumkin.",
    )
    PREP[chat_id] = asyncio.create_task(_prep_timer(chat_id, PREP_SECS))


async def ask_question(chat_id: int, state: FSMContext, part: str, queue: list[str], reuse=None):
    """Savol beradi. reuse: shu savolni qayta berish (qayta urinish) yoki guruh vazifasi uchun."""
    reuse = reuse or {}
    lang = reuse.get("lang") or lang_of(chat_id)
    prev = (await state.get_data()).get("results", [])
    extra = dict(assign=reuse.get("assign"), prev_score=reuse.get("prev_score"), duel=reuse.get("duel"))

    pool = pictures_for(lang)
    if part == "p12" and (pool or reuse.get("pic")):
        pic = next((x for x in PICTURES if x["id"] == reuse.get("pic")), None) or random.choice(pool)
        qs = (pic.get("q") or {}).get(lang) or (pic.get("q") or {}).get("en") or []
        shown = await send_picture(chat_id, pic)
        header = f"<b>{PART_NAMES['p12']}</b> ({LANGS[lang]['label']})\n\n"
        if not shown:
            desc = (pic.get("desc") or {}).get(lang) or (pic.get("desc") or {}).get("en") or ""
            header += f"\U0001f5bc <i>Rasm yuklanmadi. Rasm tavsifi: {esc(desc)}</i>\n\n"
            if chat_id in ADMIN_IDS and LAST_PIC_ERROR:
                header += f"\U0001f6e0 <i>Admin uchun sabab: {esc(LAST_PIC_ERROR)}</i>\n\n"
        body = "\n".join(f"{i}. {esc(q)}" for i, q in enumerate(qs, 1))
        eval_q = (
            f"Picture description task. The candidate is shown this photo: {pic['prompt']} "
            "The candidate must answer: " + " ".join(f"({i}) {q}" for i, q in enumerate(qs, 1))
        )
        await state.set_state(Exam.waiting_voice)
        await state.update_data(part="p12", question=eval_q, queue=queue, results=prev, lang=lang,
                                qraw=None, pic=pic["id"], **extra)
        await bot.send_message(
            chat_id,
            header + body + f"\n\n\u23f1 Tavsiya: ~{PART_TIME['p12']} soniya. "
            "Javobni <b>ovozli xabar</b> qilib yuboring.",
        )
        return

    if part == "p12":  # ko'rsatsa bo'ladigan rasm yo'q bo'lsa
        note = "\U0001f5bc Hozircha bu til uchun rasmli savollar mavjud emas (rasmlar yuklanmayapti). Oddiy savol beramiz."
        if chat_id in ADMIN_IDS and LAST_PIC_ERROR:
            note += f"\n\U0001f6e0 <i>Admin uchun sabab: {esc(LAST_PIC_ERROR)}</i>"
        await bot.send_message(chat_id, note)
        part = "p1"
    q = reuse.get("qraw") if (reuse.get("qraw") and reuse.get("part") == part) else random.choice(CONTENT[lang]["speaking"][part])
    await state.set_state(Exam.waiting_voice)
    await state.update_data(part=part, question=q, queue=queue, results=prev, lang=lang, qraw=q, pic=None, **extra)
    await bot.send_message(
        chat_id,
        f"<b>{PART_NAMES[part]}</b> ({LANGS[lang]['label']})\n\n{esc(q)}\n\n"
        f"\u23f1 Tavsiya: ~{PART_TIME[part]} soniya. Javobni <b>ovozli xabar</b> qilib yuboring.",
    )
    if part == "p2" and PREP_SECS > 0:
        await start_prep(chat_id)


@dp.callback_query(F.data.startswith("part:"))
async def pick_part(cb: types.CallbackQuery, state: FSMContext):
    await cb.answer()
    await reset(state, cb.message.chat.id)
    await ask_question(cb.message.chat.id, state, cb.data.split(":")[1], [])


async def start_speaking_mock(chat_id: int, state: FSMContext):
    queue = (["p12"] if pictures_for(lang_of(chat_id)) else []) + ["p2", "p3"]
    await ask_question(chat_id, state, "p1", queue)


@dp.callback_query(F.data == "mock")
async def pick_mock(cb: types.CallbackQuery, state: FSMContext):
    await cb.answer()
    await reset(state, cb.message.chat.id)
    await start_speaking_mock(cb.message.chat.id, state)


def format_result(ev: dict) -> str:
    return "\n\n".join([
        f"\U0001f4ca <b>Natija: {esc(ev.get('score', '?'))}/75 \u2014 "
        f"{esc(ev.get('level_label') or level_label(ev.get('score', 0)))}</b>\n\n"
        + fmt_criteria(ev, SPEAK_CRITERIA),
        f"\U0001f44d <b>Kuchli tomonlar</b>\n{fmt_bullets(ev.get('strengths'))}",
        f"\U0001f6e0 <b>Xatolar tahlili</b>\n{fmt_mistakes(ev.get('mistakes'))}",
    ])


@dp.message(Exam.waiting_voice, F.voice | F.audio)
async def got_voice(message: types.Message, state: FSMContext):
    chat_id = message.chat.id
    data = await state.get_data()
    part, question, lang = data["part"], data["question"], data.get("lang", "en")
    queue, results = data.get("queue", []), data.get("results", [])
    mock = chat_id in MOCKS
    cancel_prep(chat_id)

    left = usage_left(chat_id)
    if left is not None and left <= 0:
        await message.answer(limit_text())
        if mock:
            await state.clear()
            await mock_step_done(chat_id, state, None)
        return
    if mock:
        _cancel_timer(MOCKS[chat_id])

    note = await message.answer("\u23f3 Javobingiz tahlil qilinmoqda...")
    file_obj = message.voice or message.audio
    mime = getattr(file_obj, "mime_type", None) or "audio/ogg"
    try:
        buf = io.BytesIO()
        await bot.download(file_obj, destination=buf)
        ev = await evaluate_audio(lang, part, question, buf.getvalue(), mime)
    except Exception as e:  # noqa: BLE001
        await note.edit_text(eval_error_text(e))
        if mock:
            mock_rearm(chat_id)
        return

    usage_add(chat_id)
    await note.delete()
    transcript = f"\U0001f4dd <b>Siz aytganingiz:</b>\n<i>{esc(str(ev.get('transcript', '')).replace(chr(10), ' '))}</i>"
    await send_long(chat_id, transcript + "\n\n" + format_result(ev))
    score = num(ev.get("score", 0))
    results.append(score)
    sp_pct = max(0.0, min(100.0, score / 75 * 100))
    rid = None
    try:
        rid = db_add_result(chat_id, "speaking", part, lang, sp_pct, f"{ev.get('score', 0)}/75",
                            crit=crit_of(ev, SPEAK_KEYS), assign_id=data.get("assign"))
        save_mistakes(chat_id, lang, "speaking", ev.get("mistakes"))
    except Exception as e:  # noqa: BLE001
        log.warning("Natijani saqlab bo'lmadi: %s", e)
    await compare_line(chat_id, data.get("prev_score"), score)
    await notify_assignment_done(chat_id, data.get("assign"), sp_pct)
    await duel_after_answer(chat_id, data, sp_pct)
    retry_tok = remember(RETRY, {"kind": "speaking", "part": part, "qraw": data.get("qraw"), "pic": data.get("pic"),
                                 "lang": lang, "score": score, "assign": data.get("assign")})

    def kb_fn(ex):
        if mock or rid is None:
            return None
        mt = remember(MODEL_TXT, (lang, ex["improved_answer"])) if ex and ex.get("improved_answer") else None
        return result_kb(rid, mt, retry_tok)

    spoken = str(ev.get("transcript", "")).strip()
    if len(spoken.split()) >= 3:
        await send_extras(
            chat_id, evaluate_extras(lang, "speaking", question, spoken, ev.get("mistakes")), "improved_answer", kb_fn
        )
    elif kb_fn(None):
        await bot.send_message(chat_id, "Yana urinib ko'rasizmi?", reply_markup=kb_fn(None))

    if mock:
        await state.clear()
        await mock_step_done(chat_id, state, round(sp_pct))
        return
    if queue:
        await state.update_data(results=results)
        await ask_question(chat_id, state, queue[0], queue[1:])
    else:
        if len(results) > 1:
            avg = round(sum(results) / len(results))
            await message.answer(f"\U0001f3c1 <b>Mock yakuni: o'rtacha {avg}/75</b>")
        await state.clear()
        await message.answer("Yana mashq qilamizmi?\n" + footer(chat_id), reply_markup=menu_kb())


@dp.message(Exam.waiting_voice)
async def need_voice(message: types.Message):
    await message.answer("Iltimos, javobni <b>ovozli xabar</b> ko'rinishida yuboring \U0001f3a4")


# ======================= WRITING =======================
async def start_writing(chat_id: int, state: FSMContext, wtype: str, reuse=None) -> bool:
    reuse = reuse or {}
    lang = reuse.get("lang") or lang_of(chat_id)
    prompts = CONTENT.get(lang, {}).get("writing", {}).get(wtype, [])
    task = reuse.get("task") or (random.choice(prompts) if prompts else None)
    if not task:
        return False
    title, words, mins = WR_INFO[wtype]
    await state.set_state(Exam.waiting_text)
    await state.update_data(wtype=wtype, task=task, lang=lang, assign=reuse.get("assign"), prev_score=reuse.get("prev_score"))
    await bot.send_message(
        chat_id,
        f"<b>\u270d\ufe0f Writing: {title}</b> ({LANGS[lang]['label']})\n\n{esc(task)}\n\n"
        f"\U0001f4cf Tavsiya: ~{words} so'z, ~{mins} daqiqa. Javobingizni <b>matn</b> ko'rinishida yuboring.",
    )
    return True


@dp.callback_query(F.data == "wrmenu")
async def wr_menu(cb: types.CallbackQuery, state: FSMContext):
    await cb.answer()
    await reset(state, cb.message.chat.id)
    rows = [[InlineKeyboardButton(text=f"{WR_INFO[k][0]} (~{WR_INFO[k][1]} so'z)", callback_data=f"wr:{k}")]
            for k in ("w1", "w2", "w3")]
    rows.append([InlineKeyboardButton(text="\u2b05\ufe0f Menyu", callback_data="menu")])
    await cb.message.answer("\u270d\ufe0f Writing turini tanlang:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@dp.callback_query(F.data.startswith("wr:"))
async def wr_pick(cb: types.CallbackQuery, state: FSMContext):
    await cb.answer()
    chat_id = cb.message.chat.id
    await reset(state, chat_id)
    wtype = cb.data.split(":")[1]
    if wtype not in WR_INFO or not await start_writing(chat_id, state, wtype):
        await cb.message.answer("Bu til uchun hozircha vazifa yo'q.", reply_markup=menu_kb())


def format_writing(ev: dict, wc: int) -> str:
    return "\n\n".join([
        f"\U0001f4ca <b>Natija: {esc(ev.get('score', '?'))}/75 \u2014 "
        f"{esc(ev.get('level_label') or level_label(ev.get('score', 0)))}</b> \u00b7 So'zlar: {wc}\n\n"
        + fmt_criteria(ev, WRITE_CRITERIA),
        f"\U0001f44d <b>Kuchli tomonlar</b>\n{fmt_bullets(ev.get('strengths'))}",
        f"\U0001f6e0 <b>Xatolar tahlili</b>\n{fmt_mistakes(ev.get('mistakes'))}",
    ])


@dp.message(Exam.waiting_text, F.text, ~F.text.startswith("/"))
async def got_text(message: types.Message, state: FSMContext):
    chat_id = message.chat.id
    data = await state.get_data()
    wtype, task, lang = data["wtype"], data["task"], data.get("lang", "en")
    text = message.text.strip()
    wc = len(text.split())
    if wc < MIN_WORDS:
        await message.answer(f"\u270d\ufe0f Matn juda qisqa ({wc} so'z). Kamida {MIN_WORDS} so'z yozib, qayta yuboring.")
        return
    mock = chat_id in MOCKS

    left = usage_left(chat_id)
    if left is not None and left <= 0:
        await message.answer(limit_text())
        if mock:
            await state.clear()
            await mock_step_done(chat_id, state, None)
        return
    if mock:
        _cancel_timer(MOCKS[chat_id])

    note = await message.answer("\u23f3 Matningiz tahlil qilinmoqda...")
    core_task = asyncio.create_task(evaluate_text(lang, wtype, task, text))
    extras_task = asyncio.create_task(evaluate_extras(lang, "writing", task, text))  # parallel: tezroq
    try:
        ev = await core_task
    except Exception as e:  # noqa: BLE001
        extras_task.cancel()
        await note.edit_text(eval_error_text(e))
        if mock:
            mock_rearm(chat_id)
        return

    usage_add(chat_id)
    await note.delete()
    score = num(ev.get("score", 0))
    pct = max(0.0, min(100.0, score / 75 * 100))
    rid = None
    try:
        rid = db_add_result(chat_id, "writing", wtype, lang, pct, f"{ev.get('score', 0)}/75",
                            crit=crit_of(ev, WRITE_KEYS), assign_id=data.get("assign"))
        save_mistakes(chat_id, lang, "writing", ev.get("mistakes"))
    except Exception as e:  # noqa: BLE001
        log.warning("Natijani saqlab bo'lmadi: %s", e)
    await send_long(chat_id, format_writing(ev, wc))
    await compare_line(chat_id, data.get("prev_score"), score)
    await notify_assignment_done(chat_id, data.get("assign"), pct)
    retry_tok = remember(RETRY, {"kind": "writing", "wtype": wtype, "task": task, "lang": lang, "score": score,
                                 "assign": data.get("assign")})

    def kb_fn(ex):
        if mock or rid is None:
            return None
        mt = remember(MODEL_TXT, (lang, ex["improved_text"])) if ex and ex.get("improved_text") else None
        return result_kb(rid, mt, retry_tok)

    await send_extras(chat_id, extras_task, "improved_text", kb_fn)

    await state.clear()
    if mock:
        await mock_step_done(chat_id, state, round(pct))
        return
    await message.answer("Yana mashq qilamizmi?\n" + footer(chat_id), reply_markup=menu_kb())


@dp.message(Exam.waiting_text)
async def need_text(message: types.Message):
    await message.answer("Iltimos, javobni <b>matn</b> ko'rinishida yuboring \u270d\ufe0f")


# ======================= READING / LISTENING =======================
async def send_items_list(chat_id: int, kind: str):
    lang = lang_of(chat_id)
    if not CONTENT.get(lang, {}).get(kind):
        await bot.send_message(chat_id, "Bu til uchun hozircha mashq yo'q.", reply_markup=menu_kb())
        return
    title = "\U0001f4d6 Reading" if kind == "reading" else "\U0001f3a7 Listening"
    await bot.send_message(
        chat_id, f"{title} ({LANGS[lang]['label']}). Mashqni tanlang:", reply_markup=items_kb(lang, kind)
    )


@dp.callback_query(F.data.startswith("list:"))
async def list_items(cb: types.CallbackQuery, state: FSMContext):
    await cb.answer()
    await reset(state, cb.message.chat.id)
    await send_items_list(cb.message.chat.id, cb.data.split(":")[1])


def _tts_bytes(text: str, lang_code: str) -> bytes:
    buf = io.BytesIO()
    gTTS(text=text, lang=lang_code).write_to_fp(buf)
    return buf.getvalue()


async def send_listening_audio(chat_id: int, lang: str, idx: int, item: dict):
    key = (lang, idx)
    if key in AUDIO_CACHE:
        await bot.send_audio(chat_id, AUDIO_CACHE[key], title=item["title"])
        return
    audio_path = item.get("audio_file")
    if audio_path and (Path(__file__).parent / audio_path).exists():
        data = (Path(__file__).parent / audio_path).read_bytes()
    else:
        data = await asyncio.to_thread(_tts_bytes, item["script"], LANGS[lang]["tts"])
    msg = await bot.send_audio(
        chat_id, BufferedInputFile(data, filename="listening.mp3"), title=item["title"]
    )
    AUDIO_CACHE[key] = msg.audio.file_id


async def start_quiz(chat_id: int, state: FSMContext, kind: str, idx: int, lang=None, assign=None) -> bool:
    lang = lang or lang_of(chat_id)
    item = CONTENT[lang][kind][idx]
    if kind == "reading":
        await send_long(chat_id, f"<b>{esc(item['title'])}</b>\n\n{esc(item['text'])}")
    else:
        note = await bot.send_message(chat_id, "\U0001f3a7 Audio tayyorlanmoqda...")
        try:
            await send_listening_audio(chat_id, lang, idx, item)
        except Exception as e:  # noqa: BLE001
            await note.edit_text(f"\u274c Audio xatosi: {esc(e)}")
            return False
        await note.delete()
        await bot.send_message(chat_id, "Audioni tinglang (qayta tinglash mumkin), so'ng savollarga javob bering.")
    await state.set_state(Exam.quiz)
    await state.update_data(lang=lang, kind=kind, idx=idx, qi=0, score=0, assign=assign)
    await send_question(chat_id, state)
    return True


@dp.callback_query(F.data.startswith("item:"))
async def pick_item(cb: types.CallbackQuery, state: FSMContext):
    await cb.answer()
    chat_id = cb.message.chat.id
    await reset(state, chat_id)
    _, kind, idx = cb.data.split(":")
    await start_quiz(chat_id, state, kind, int(idx))


async def send_question(chat_id: int, state: FSMContext):
    d = await state.get_data()
    item = CONTENT[d["lang"]][d["kind"]][d["idx"]]
    qs = item["questions"]
    qi = d["qi"]
    q = qs[qi]
    lines = [f"<b>Savol {qi + 1}/{len(qs)}</b>", esc(q["q"]), ""]
    for i, o in enumerate(q["options"]):
        lines.append(f"{LET[i]}) {esc(o)}")
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=LET[i], callback_data=f"ans:{i}") for i in range(len(q["options"]))
    ]])
    msg = await bot.send_message(chat_id, "\n".join(lines), reply_markup=kb)
    await state.update_data(qmsg=msg.message_id)


@dp.callback_query(Exam.quiz, F.data.startswith("ans:"))
async def on_answer(cb: types.CallbackQuery, state: FSMContext):
    await cb.answer()
    d = await state.get_data()
    chat_id = cb.message.chat.id
    if d.get("qmsg") != cb.message.message_id:  # eski yoki ikki marta bosilgan tugma
        return
    await state.update_data(qmsg=None)
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception: pass  # noqa: BLE001,E701

    item = CONTENT[d["lang"]][d["kind"]][d["idx"]]
    q = item["questions"][d["qi"]]
    choice = int(cb.data.split(":")[1])
    correct = q["answer"]
    ok = choice == correct
    score = d["score"] + (1 if ok else 0)

    if ok:
        fb = "\u2705 To'g'ri!"
    else:
        fb = f"\u274c Noto'g'ri. To'g'ri javob: {LET[correct]}) {esc(q['options'][correct])}"
    if q.get("explain"):
        fb += f"\n\U0001f4a1 {esc(q['explain'])}"
    await bot.send_message(chat_id, fb)

    qi = d["qi"] + 1
    await state.update_data(qi=qi, score=score)
    if qi < len(item["questions"]):
        await send_question(chat_id, state)
        return

    total = len(item["questions"])
    pct = round(100 * score / total)
    try:
        db_add_result(chat_id, d["kind"], "", d["lang"], pct, f"{score}/{total}", assign_id=d.get("assign"))
    except Exception as e:  # noqa: BLE001
        log.warning("Natijani saqlab bo'lmadi: %s", e)
    await notify_assignment_done(chat_id, d.get("assign"), pct)

    if chat_id in MOCKS:
        await state.clear()
        await bot.send_message(chat_id, f"\u2705 Bosqich natijasi: <b>{score}/{total} ({pct}%)</b>")
        await mock_step_done(chat_id, state, pct)
        return

    text = (
        f"\U0001f3c1 <b>Natija: {score}/{total} ({pct}%)</b>\n"
        f"Taxminiy daraja: <b>{level_from_pct(pct)}</b> (yo'naltiruvchi baho)"
    )
    if d["kind"] == "listening" and item.get("script"):
        text += f"\n\n\U0001f4dc <b>Matn (transcript):</b>\n<tg-spoiler>{esc(item['script'])}</tg-spoiler>"
    await send_long(chat_id, text)
    await state.clear()
    await bot.send_message(chat_id, "Yana mashq qilamizmi?\n" + footer(chat_id), reply_markup=menu_kb())


# ======================= TO'LIQ MOCK IMTIHON (taymer bilan) =======================
MOCKS: dict[int, dict] = {}
_TOKENS = itertools.count(1)


def build_mock_plan(lang: str) -> list:
    """[(tur, ichki tur, vaqt soniyada), ...] \u2014 mavjud kontentga qarab."""
    c = CONTENT.get(lang, {})
    plan = []
    if c.get("listening"):
        plan.append(("listening", None, 6 * 60))
    if c.get("reading"):
        plan.append(("reading", None, 8 * 60))
    w = c.get("writing", {})
    if w.get("w1"):
        plan.append(("writing", "w1", 8 * 60))
    if w.get("w3"):
        plan.append(("writing", "w3", 20 * 60))
    sp = c.get("speaking", {})
    if sp.get("p1"):
        plan.append(("speaking", "p1", 90))
    if pictures_for(lang):
        plan.append(("speaking", "p12", 150))
    if sp.get("p2"):
        plan.append(("speaking", "p2", 240))
    if sp.get("p3"):
        plan.append(("speaking", "p3", 240))
    return plan


def step_label(kind: str, sub) -> str:
    if kind == "listening":
        return "\U0001f3a7 Listening"
    if kind == "reading":
        return "\U0001f4d6 Reading"
    if kind == "writing":
        return "\u270d\ufe0f Writing - " + {"w1": "Task 1 (xat)", "w3": "Task 2 (esse)"}.get(sub, str(sub))
    return "\U0001f3a4 Speaking " + {"p1": "1.1", "p12": "1.2 (rasm)", "p2": "2", "p3": "3"}.get(sub, str(sub))


def _cancel_timer(m: dict):
    t = m.get("task")
    m["task"] = None
    if t is not None and t is not asyncio.current_task():
        t.cancel()


def abort_mock(chat_id: int):
    m = MOCKS.pop(chat_id, None)
    if m:
        _cancel_timer(m)


async def _mock_timer(chat_id: int, secs: int, token: int):
    try:
        if secs > 180:
            await asyncio.sleep(secs - 60)
            m = MOCKS.get(chat_id)
            if not m or m.get("token") != token:
                return
            await bot.send_message(chat_id, "\u23f1 <b>1 daqiqa qoldi!</b>")
            await asyncio.sleep(60)
        else:
            await asyncio.sleep(secs)
        await mock_timeout(chat_id, token)
    except asyncio.CancelledError:
        pass
    except Exception as e:  # noqa: BLE001
        log.warning("Taymer xatosi: %s", e)


def mock_set_timer(chat_id: int, secs: int, token: int):
    m = MOCKS.get(chat_id)
    if not m:
        return
    _cancel_timer(m)
    m["task"] = asyncio.create_task(_mock_timer(chat_id, secs, token))


def mock_rearm(chat_id: int):
    """Tahlil xatosi bo'lganda: qolgan vaqt bilan (kamida 30 soniya) taymerni qayta yoqadi."""
    m = MOCKS.get(chat_id)
    if m:
        mock_set_timer(chat_id, max(30, int(m["deadline"] - time.time())), m["token"])


async def mock_run_step(chat_id: int, state: FSMContext):
    m = MOCKS.get(chat_id)
    if not m:
        return
    kind, sub, secs = m["steps"][m["i"]]
    token = m["token"] = next(_TOKENS)
    m["deadline"] = time.time() + secs
    await bot.send_message(
        chat_id,
        f"<b>Bosqich {m['i'] + 1}/{len(m['steps'])}: {step_label(kind, sub)}</b>\n"
        f"\u23f1 Vaqt: <b>{fmt_secs(secs)}</b>",
    )
    lang, ok = m["lang"], True
    if kind in ("listening", "reading"):
        ok = await start_quiz(chat_id, state, kind, random.randrange(len(CONTENT[lang][kind])))
    elif kind == "writing":
        ok = await start_writing(chat_id, state, sub)
    else:
        await ask_question(chat_id, state, sub, [])
    if MOCKS.get(chat_id) is not m or m.get("token") != token:
        return  # bu orada imtihon to'xtatilgan yoki boshqa bosqichga o'tgan
    if not ok:
        await bot.send_message(chat_id, "\u26a0\ufe0f Bu bosqichni boshlab bo'lmadi, o'tkazib yuboramiz.")
        await mock_step_done(chat_id, state, None)
        return
    mock_set_timer(chat_id, secs, token)


async def mock_step_done(chat_id: int, state: FSMContext, pct):
    m = MOCKS.get(chat_id)
    if not m:
        return
    _cancel_timer(m)
    kind, sub, _ = m["steps"][m["i"]]
    m["scores"].append((step_label(kind, sub), pct))
    m["i"] += 1
    if m["i"] < len(m["steps"]):
        await mock_run_step(chat_id, state)
    else:
        await mock_finish(chat_id)


async def mock_timeout(chat_id: int, token: int):
    m = MOCKS.get(chat_id)
    if not m or m.get("token") != token:
        return
    state = make_ctx(chat_id)
    kind, sub, _ = m["steps"][m["i"]]
    await bot.send_message(chat_id, "\u23f1 <b>Vaqt tugadi!</b> Keyingi bosqichga o'tamiz.")
    pct = None
    if kind in ("listening", "reading"):
        d = await state.get_data()
        if d.get("kind") == kind and "idx" in d:
            item = CONTENT[d["lang"]][kind][d["idx"]]
            total = len(item["questions"])
            pct = round(100 * d.get("score", 0) / total)  # javob berilmaganlar xato hisoblanadi
            try:
                db_add_result(chat_id, kind, "", d["lang"], pct, f"{d.get('score', 0)}/{total} (vaqt tugadi)")
            except Exception as e:  # noqa: BLE001
                log.warning("Natijani saqlab bo'lmadi: %s", e)
            if d.get("qmsg"):
                try:
                    await bot.edit_message_reply_markup(chat_id=chat_id, message_id=d["qmsg"], reply_markup=None)
                except Exception:  # noqa: BLE001
                    pass
    await state.clear()
    await mock_step_done(chat_id, state, pct)


async def mock_finish(chat_id: int):
    m = MOCKS.pop(chat_id, None)
    if not m:
        return
    _cancel_timer(m)
    vals = [(p if p is not None else 0) for _, p in m["scores"]]
    overall = round(sum(vals) / len(vals)) if vals else 0
    lines = ["\U0001f3c1 <b>Mock imtihon yakunlandi!</b>", ""]
    for label, p in m["scores"]:
        lines.append(f"{label}: <b>{p}%</b>" if p is not None else f"{label}: o'tkazib yuborildi (0%)")
    lines += ["", f"\U0001f4ca Umumiy: <b>{overall}%</b> \u00b7 Taxminiy daraja: <b>{level_from_pct(overall)}</b>"]
    try:
        db_add_result(chat_id, "mock", "", m["lang"], overall, f"{len(m['scores'])} bosqich")
    except Exception as e:  # noqa: BLE001
        log.warning("Natijani saqlab bo'lmadi: %s", e)
    ft = footer(chat_id)
    if ft:
        lines += ["", ft]
    await bot.send_message(chat_id, "\n".join(lines), reply_markup=menu_kb())


async def fullmock_prompt(chat_id: int):
    lang = lang_of(chat_id)
    plan = build_mock_plan(lang)
    if not plan:
        await bot.send_message(chat_id, "Bu til uchun mock imtihon tarkibi topilmadi.", reply_markup=menu_kb())
        return
    need = sum(1 for k, _, _ in plan if k in ("writing", "speaking"))
    left = usage_left(chat_id)
    lines = [f"\U0001f3c1 <b>To'liq mock imtihon</b> ({LANGS[lang]['label']})", ""]
    for i, (k, sub, secs) in enumerate(plan, 1):
        lines.append(f"{i}. {step_label(k, sub)} \u2014 {fmt_secs(secs)}")
    total_min = sum(s for _, _, s in plan) // 60
    lines += [
        "",
        f"Jami: ~{total_min} daqiqa. Har bosqichda taymer ishlaydi: vaqt tugasa, bot keyingi bosqichga "
        "avtomatik o'tadi (javob berilmagan bosqich 0% hisoblanadi).",
        f"AI tahlil kerak: <b>{need}</b> ta (Writing va Speaking). To'xtatish: /cancel",
    ]
    if left is not None and left < need:
        lines += ["", f"\u26d4 Bugun AI tahlil limiti yetarli emas (qoldi: {left}). Ertaga urinib ko'ring."]
        await bot.send_message(chat_id, "\n".join(lines), reply_markup=menu_kb())
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="\u25b6\ufe0f Boshlash", callback_data="fullmock:go")],
        [InlineKeyboardButton(text="\u2b05\ufe0f Menyu", callback_data="menu")],
    ])
    await bot.send_message(chat_id, "\n".join(lines), reply_markup=kb)


@dp.callback_query(F.data == "fullmock")
async def fullmock_info(cb: types.CallbackQuery, state: FSMContext):
    await cb.answer()
    await reset(state, cb.message.chat.id)
    await fullmock_prompt(cb.message.chat.id)


@dp.callback_query(F.data == "fullmock:go")
async def fullmock_go(cb: types.CallbackQuery, state: FSMContext):
    await cb.answer()
    chat_id = cb.message.chat.id
    await reset(state, chat_id)
    lang = lang_of(chat_id)
    plan = build_mock_plan(lang)
    if not plan:
        return
    MOCKS[chat_id] = {"lang": lang, "steps": plan, "i": 0, "scores": [], "token": 0, "task": None, "deadline": 0.0}
    await bot.send_message(chat_id, "\U0001f3c1 <b>Mock imtihon boshlandi!</b> Omad! To'xtatish: /cancel")
    await mock_run_step(chat_id, state)


# ======================= Qolgan xabarlar =======================
@dp.message()
async def fallback(message: types.Message):
    await message.answer("Boshlash uchun /start yoki /menu bosing.")



# ======================= Natija kartasi (rasm) \u2014 kutubxonasiz PNG =======================
_FONT = {
    "0": ".###./#...#/#..##/#.#.#/##..#/#...#/.###.", "1": "..#../.##../..#../..#../..#../..#../.###.",
    "2": ".###./#...#/....#/...#./..#../.#.../#####", "3": "#####/...#./..#../...#./....#/#...#/.###.",
    "4": "...#./..##./.#.#./#..#./#####/...#./...#.", "5": "#####/#..../####./....#/....#/#...#/.###.",
    "6": "..##./.#.../#..../####./#...#/#...#/.###.", "7": "#####/....#/...#./..#../.#.../.#.../.#...",
    "8": ".###./#...#/#...#/.###./#...#/#...#/.###.", "9": ".###./#...#/#...#/.####/....#/...#./.##..",
    "A": ".###./#...#/#...#/#####/#...#/#...#/#...#", "B": "####./#...#/#...#/####./#...#/#...#/####.",
    "C": ".###./#...#/#..../#..../#..../#...#/.###.", "D": "####./#...#/#...#/#...#/#...#/#...#/####.",
    "E": "#####/#..../#..../####./#..../#..../#####", "F": "#####/#..../#..../####./#..../#..../#....",
    "G": ".###./#...#/#..../#.###/#...#/#...#/.###.", "H": "#...#/#...#/#...#/#####/#...#/#...#/#...#",
    "I": ".###./..#../..#../..#../..#../..#../.###.", "J": "..###/...#./...#./...#./...#./#..#./.##..",
    "K": "#...#/#..#./#.#../##.../#.#../#..#./#...#", "L": "#..../#..../#..../#..../#..../#..../#####",
    "M": "#...#/##.##/#.#.#/#.#.#/#...#/#...#/#...#", "N": "#...#/##..#/#.#.#/#..##/#...#/#...#/#...#",
    "O": ".###./#...#/#...#/#...#/#...#/#...#/.###.", "P": "####./#...#/#...#/####./#..../#..../#....",
    "Q": ".###./#...#/#...#/#...#/#.#.#/#..#./.##.#", "R": "####./#...#/#...#/####./#.#../#..#./#...#",
    "S": ".####/#..../#..../.###./....#/....#/####.", "T": "#####/..#../..#../..#../..#../..#../..#..",
    "U": "#...#/#...#/#...#/#...#/#...#/#...#/.###.", "V": "#...#/#...#/#...#/#...#/#...#/.#.#./..#..",
    "W": "#...#/#...#/#...#/#.#.#/#.#.#/##.##/#...#", "X": "#...#/#...#/.#.#./..#../.#.#./#...#/#...#",
    "Y": "#...#/#...#/.#.#./..#../..#../..#../..#..", "Z": "#####/....#/...#./..#../.#.../#..../#####",
    " ": ".../.../.../.../.../.../...", "/": "....#/...#./...#./..#../.#.../.#.../#....",
    ".": "...../...../...../...../...../.##../.##..", ":": "...../..#../..#../...../..#../..#../.....",
    "-": "...../...../...../#####/...../...../.....", "%": "##..#/##..#/...#./..#../.#.../#..##/#..##",
    "+": "...../..#../..#../#####/..#../..#../.....", "(": "...#./..#../.#.../.#.../.#.../..#../...#.",
    ")": ".#.../..#../...#./...#./...#./..#../.#...", "'": "..#../..#../.#.../...../...../...../.....",
    "@": ".###./#...#/#.###/#.#.#/#.###/#..../.###.", "_": "...../...../...../...../...../...../#####",
    ",": "...../...../...../...../..##./...#./..#..", "?": ".###./#...#/....#/...#./..#../...../..#..",
}
_FONT["."] = "...../...../...../...../...../.##../.##.."
_FONT[" "] = ".....|.....|.....|.....|.....|.....|.....".replace("|", "/")
_GLYPH = {ch: [row.ljust(5, ".")[:5] for row in spec.split("/")] for ch, spec in _FONT.items()}


class _Canvas:
    def __init__(self, w: int, h: int, bg):
        self.w, self.h = w, h
        self.buf = bytearray(bytes(bg) * (w * h))

    def rect(self, x: int, y: int, w: int, h: int, col):
        x0, x1 = max(0, x), min(self.w, x + w)
        if x1 <= x0:
            return
        row = bytes(col) * (x1 - x0)
        for yy in range(max(0, y), min(self.h, y + h)):
            i = (yy * self.w + x0) * 3
            self.buf[i:i + len(row)] = row

    def text(self, x: int, y: int, s: str, scale: int, col) -> int:
        for ch in s.upper():
            g = _GLYPH.get(ch) or _GLYPH["?"]
            for ry, line in enumerate(g):
                for rx, c in enumerate(line):
                    if c == "#":
                        self.rect(x + rx * scale, y + ry * scale, scale, scale, col)
            x += 6 * scale
        return x

    def png(self) -> bytes:
        stride = self.w * 3
        raw = b"".join(b"\x00" + bytes(self.buf[i:i + stride]) for i in range(0, len(self.buf), stride))

        def chunk(t: bytes, d: bytes) -> bytes:
            return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", self.w, self.h, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def render_card(score: int, crit: dict, handle: str) -> bytes:
    """Natija kartasi: ball, daraja, mezonlar. Faqat lotin harflari (o'rnatilgan shrift), shuning uchun ismni yozmaymiz."""
    green, ink, mut, line = (14, 124, 102), (20, 34, 31), (85, 101, 95), (221, 227, 222)
    c = _Canvas(960, 540, green)
    c.rect(36, 36, 888, 468, (246, 247, 244))
    c.text(70, 64, "CEFR MOCK", 4, green)
    c.text(70, 112, f"{int(score)}/75", 15, ink)
    sc = num(score)
    label = "C1" if sc >= 65 else "B2" if sc >= 51 else "B1" if sc >= 38 else "B1 DAN QUYI"
    c.text(70, 232, label, 6, green)
    names = {"fluency": "FLUENCY", "vocabulary": "VOCABULARY", "grammar": "GRAMMAR", "pronunciation": "PRONUNCIATION",
             "task": "TASK", "coherence": "COHERENCE"}
    y = 308
    for k, v in list(crit.items())[:5]:
        v = max(0, min(75, int(num(v))))
        c.text(70, y, names.get(k, k.upper()), 2, mut)
        c.rect(300, y + 1, 520, 14, line)
        c.rect(300, y + 1, int(520 * v / 75), 14, green)
        c.text(836, y, str(v), 2, ink)
        y += 28
    c.text(70, 470, ("@" + handle) if handle else "CEFR MOCK BOT", 3, mut)
    return c.png()



# ======================= YANGI IMKONIYATLAR =======================
SPEAK_KEYS = ("fluency", "vocabulary", "grammar", "pronunciation", "task")
WRITE_KEYS = ("task", "coherence", "vocabulary", "grammar")
RETRY: dict[str, dict] = {}  # qayta urinish tugmalari uchun savol ma'lumotlari
MODEL_TXT: dict[str, tuple] = {}  # namunaviy javobni eshitish uchun (til, matn)


def crit_of(ev: dict, keys) -> dict:
    return {k: int(num(ev[k])) for k in keys if k in ev}


def remember(store: dict, value) -> str:
    tok = secrets.token_urlsafe(6)
    store[tok] = value
    while len(store) > 300:  # xotira to'lib ketmasligi uchun eskilari o'chadi
        store.pop(next(iter(store)))
    return tok


def result_kb(rid: int, model_tok=None, retry_tok=None) -> InlineKeyboardMarkup:
    b = InlineKeyboardButton
    rows = []
    if model_tok:
        rows.append([b(text="\U0001f50a Namunaviy javobni eshitish", callback_data=f"tts:{model_tok}")])
    second = []
    if retry_tok:
        second.append(b(text="\U0001f501 Qayta urinish", callback_data=f"retry:{retry_tok}"))
    second.append(b(text="\U0001f4e4 Natija kartasi", callback_data=f"card:{rid}"))
    rows.append(second)
    rows.append([b(text="\U0001f44d Foydali", callback_data=f"fb:{rid}:1"), b(text="\U0001f44e Foydasiz", callback_data=f"fb:{rid}:0")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def compare_line(chat_id: int, prev, score):
    if prev is None:
        return
    d = round(num(score) - num(prev))
    sign = "+" if d >= 0 else ""
    await bot.send_message(
        chat_id, f"\U0001f4c8 Avvalgi natija: <b>{round(num(prev))}</b> \u2192 hozir: <b>{round(num(score))}</b> ({sign}{d})"
    )


@dp.callback_query(F.data.startswith("tts:"))
async def tts_cb(cb: types.CallbackQuery):
    v = MODEL_TXT.get(cb.data[4:])
    if not v:
        await cb.answer("Bu tugma eskirgan.", show_alert=True)
        return
    await cb.answer("\U0001f50a Tayyorlanmoqda...")
    lang, text = v
    try:
        data = await asyncio.to_thread(_tts_bytes, text[:1500], LANGS[lang]["tts"])
        await bot.send_audio(cb.message.chat.id, BufferedInputFile(data, filename="model.mp3"), title="Namunaviy javob")
    except Exception as e:  # noqa: BLE001
        await bot.send_message(cb.message.chat.id, f"\u274c Audio tayyorlab bo'lmadi: {esc(e)}")


@dp.callback_query(F.data.startswith("retry:"))
async def retry_cb(cb: types.CallbackQuery, state: FSMContext):
    await cb.answer()
    chat_id = cb.message.chat.id
    info = RETRY.get(cb.data[6:])
    if not info:
        await cb.message.answer("Bu tugma eskirgan. Menyudan mashqni qaytadan tanlang.")
        return
    if chat_id in MOCKS:
        await cb.message.answer("\U0001f3c1 Mock imtihon davom etmoqda. To'xtatish uchun /cancel yozing.")
        return
    await reset(state, chat_id)
    reuse = {**info, "prev_score": info.get("score")}
    if info["kind"] == "speaking":
        await ask_question(chat_id, state, info["part"], [], reuse=reuse)
    else:
        await start_writing(chat_id, state, info["wtype"], reuse=reuse)


@dp.callback_query(F.data.startswith("fb:"))
async def fb_cb(cb: types.CallbackQuery):
    try:
        _, rid, vote = cb.data.split(":")
        db.execute("UPDATE results SET vote=? WHERE id=? AND chat_id=?", (int(vote), int(rid), cb.message.chat.id))
        db.commit()
    except Exception as e:  # noqa: BLE001
        log.warning("Baho saqlanmadi: %s", e)
    await cb.answer("Rahmat! Fikringiz saqlandi." if cb.data.endswith(":1") else "Rahmat! Tahlilni yaxshilaymiz.")


@dp.callback_query(F.data.startswith("card:"))
async def card_cb(cb: types.CallbackQuery):
    chat_id = cb.message.chat.id
    row = db.execute("SELECT kind, pct, crit FROM results WHERE id=? AND chat_id=?", (int(cb.data[5:]), chat_id)).fetchone()
    if not row or row["kind"] not in ("speaking", "writing"):
        await cb.answer("Natija topilmadi.", show_alert=True)
        return
    await cb.answer("\U0001f4e4 Karta tayyorlanmoqda...")
    try:
        crit = json.loads(row["crit"]) if row["crit"] else {}
        score = round(num(row["pct"]) / 100 * 75)
        png = await asyncio.to_thread(render_card, score, crit, BOT_USERNAME)
        await bot.send_photo(
            chat_id, BufferedInputFile(png, filename="natija.png"),
            caption=f"\U0001f4ca Mening natijam: <b>{score}/75</b> \u2014 {esc(level_label(score))}\n"
                    + (f"Siz ham sinab ko'ring: https://t.me/{BOT_USERNAME}" if BOT_USERNAME else ""),
        )
    except Exception as e:  # noqa: BLE001
        await bot.send_message(chat_id, f"\u274c Kartani tayyorlab bo'lmadi: {esc(e)}")


async def notify_assignment_done(uid: int, aid, pct):
    """Guruh vazifasi topshirilganda o'qituvchiga xabar beradi."""
    if not aid:
        return
    row = db.execute(
        "SELECT a.title, g.owner, g.name FROM assignments a JOIN groups g ON g.id = a.group_id WHERE a.id=?", (aid,)
    ).fetchone()
    if not row:
        return
    who = db.execute("SELECT name FROM users WHERE chat_id=?", (uid,)).fetchone()
    try:
        await bot.send_message(
            row["owner"],
            f"\u2705 <b>{esc(who['name'] if who else uid)}</b> vazifani topshirdi: {esc(row['title'])} \u2014 "
            f"<b>{num(pct):.0f}%</b> (guruh: {esc(row['name'])})",
        )
    except Exception as e:  # noqa: BLE001
        log.warning("O'qituvchiga xabar bormadi: %s", e)


# ----------------------------------------------------------------- Xatolar daftari
MQ_DAYS = [0, 1, 3, 7, 14, 30]  # quti raqamiga qarab qayta so'rash oralig'i (kun)
MQ: dict[int, dict] = {}


def save_mistakes(uid: int, lang: str, kind: str, ms) -> None:
    now = int(time.time())
    for m in dicts(ms)[:8]:
        said, correct = str(m.get("said") or "").strip()[:200], str(m.get("correct") or "").strip()[:200]
        if not said or not correct or said == correct:
            continue
        db.execute(
            "INSERT OR IGNORE INTO mistakes(chat_id, lang, kind, type, said, correct, why, ts, box, due) "
            "VALUES(?,?,?,?,?,?,?,?,0,0)",
            (uid, lang, kind, str(m.get("type") or "")[:20].lower(), said, correct, str(m.get("why") or "")[:400], now),
        )
    db.commit()


def mistakes_overview(uid: int) -> str:
    lang = lang_of(uid)
    total = db.execute("SELECT COUNT(*) AS n FROM mistakes WHERE chat_id=? AND lang=?", (uid, lang)).fetchone()["n"]
    if not total:
        return "\U0001f4d2 <b>Xatolarim</b>\n\nHali xato saqlanmagan. Speaking yoki Writing bajaring, tahlildagi xatolar shu yerga yig'iladi."
    due = db.execute("SELECT COUNT(*) AS n FROM mistakes WHERE chat_id=? AND lang=? AND due<=?",
                     (uid, lang, int(time.time()))).fetchone()["n"]
    mastered = db.execute("SELECT COUNT(*) AS n FROM mistakes WHERE chat_id=? AND lang=? AND box>=4", (uid, lang)).fetchone()["n"]
    types = db.execute(
        "SELECT type, COUNT(*) AS n FROM mistakes WHERE chat_id=? AND lang=? AND type != '' GROUP BY type ORDER BY n DESC LIMIT 3",
        (uid, lang),
    ).fetchall()
    lines = ["\U0001f4d2 <b>Xatolarim</b>", "", f"Jami: <b>{total}</b> \u00b7 takrorlash kerak: <b>{due}</b> \u00b7 o'zlashtirilgan: <b>{mastered}</b>"]
    if types:
        lines.append("Eng ko'p xato turlari: " + ", ".join(f"<b>{esc(t['type'])}</b> ({t['n']})" for t in types))
    return "\n".join(lines)


def mistakes_kb(has_due: bool = True) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="\U0001f9e0 Xatolar ustida mashq", callback_data="mq:go")],
    ])


async def mq_next(chat_id: int):
    lang = lang_of(chat_id)
    sess = MQ.setdefault(chat_id, {"n": 0})
    if sess["n"] >= 10:
        MQ.pop(chat_id, None)
        await bot.send_message(chat_id, "\U0001f389 Bugungi mashq tugadi. Yaxshi ish!", reply_markup=menu_kb())
        return
    row = db.execute(
        "SELECT * FROM mistakes WHERE chat_id=? AND lang=? AND due<=? ORDER BY box, id LIMIT 1",
        (chat_id, lang, int(time.time())),
    ).fetchone()
    if not row:
        MQ.pop(chat_id, None)
        await bot.send_message(chat_id, "\u2705 Hozircha takrorlash kerak xato yo'q. Yangi mashq bajaring!", reply_markup=menu_kb())
        return
    others = [r["correct"] for r in db.execute(
        "SELECT correct FROM mistakes WHERE chat_id=? AND lang=? AND id != ? AND correct != ? AND correct != ? ORDER BY RANDOM() LIMIT 1",
        (chat_id, lang, row["id"], row["correct"], row["said"]),
    )]
    opts = list(dict.fromkeys([row["correct"], row["said"]] + others))
    random.shuffle(opts)
    sess.update(mid=row["id"], opts=opts, ans=opts.index(row["correct"]))
    rows = [[InlineKeyboardButton(text=o[:60], callback_data=f"mqa:{i}")] for i, o in enumerate(opts)]
    await bot.send_message(
        chat_id,
        f"\U0001f9e0 <b>Qaysi variant to'g'ri?</b> ({sess['n'] + 1}/10)\n\nQuyidagi gapda xato bor edi. To'g'risini tanlang.\n"
        f"\u274c ... {esc(row['said'])} ...",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@dp.message(Command("mistakes"))
async def mistakes_cmd(message: types.Message):
    await message.answer(mistakes_overview(message.chat.id), reply_markup=mistakes_kb())


@dp.callback_query(F.data == "mq:go")
async def mq_go(cb: types.CallbackQuery):
    await cb.answer()
    MQ[cb.message.chat.id] = {"n": 0}
    await mq_next(cb.message.chat.id)


@dp.callback_query(F.data.startswith("mqa:"))
async def mq_answer(cb: types.CallbackQuery):
    chat_id = cb.message.chat.id
    sess = MQ.get(chat_id)
    if not sess or "mid" not in sess:
        await cb.answer("Bu savol eskirgan.", show_alert=True)
        return
    await cb.answer()
    row = db.execute("SELECT * FROM mistakes WHERE id=? AND chat_id=?", (sess["mid"], chat_id)).fetchone()
    ok = int(cb.data[4:]) == sess["ans"]
    sess.pop("mid", None)
    if row:
        box = min(row["box"] + 1, 5) if ok else 0
        due = int(time.time()) + (MQ_DAYS[box] * 86400 if ok else 600)
        db.execute("UPDATE mistakes SET box=?, due=? WHERE id=?", (box, due, row["id"]))
        db.commit()
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:  # noqa: BLE001
        pass
    why = f"\n\U0001f4a1 {esc(row['why'])}" if row and row["why"] else ""
    await bot.send_message(
        chat_id, ("\u2705 To'g'ri!" if ok else f"\u274c Noto'g'ri. To'g'risi: <b>{esc(row['correct'])}</b>") + why
    )
    sess["n"] += 1
    await mq_next(chat_id)


# ----------------------------------------------------------------- Lug'at kartochkalari
VOCAB: dict[str, list] = {}
VOC: dict[int, dict] = {}
VOC_DAYS = [0, 1, 3, 7, 14, 30]


def _load_vocab() -> None:
    p = Path(__file__).parent / "content_vocab.json"
    if not p.exists():
        return
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        log.warning("content_vocab.json o'qilmadi: %s", e)
        return
    for lang, topics in (data.items() if isinstance(data, dict) else []):
        clean = []
        for t in topics if isinstance(topics, list) else []:
            words = [w for w in (t.get("words") or []) if isinstance(w, list) and len(w) >= 2]
            if t.get("id") and t.get("title") and words:
                clean.append({"id": str(t["id"]), "title": str(t["title"]), "words": words})
        VOCAB[lang] = clean


_load_vocab()


def vocab_get(lang: str, wid: str):
    tid, i = wid.rsplit(":", 1)
    topic = next((t for t in VOCAB.get(lang, []) if t["id"] == tid), None)
    if not topic or not 0 <= int(i) < len(topic["words"]):
        return None, None
    return topic, topic["words"][int(i)]


def vocab_mark(uid: int, lang: str, wid: str, known: bool) -> None:
    row = db.execute("SELECT box FROM vocab_progress WHERE chat_id=? AND lang=? AND wid=?", (uid, lang, wid)).fetchone()
    box = min((row["box"] if row else 0) + 1, 5) if known else 0
    due = int(time.time()) + (VOC_DAYS[box] * 86400 if known else 600)
    db.execute(
        "INSERT INTO vocab_progress(chat_id, lang, wid, box, due) VALUES(?,?,?,?,?) "
        "ON CONFLICT(chat_id, lang, wid) DO UPDATE SET box=excluded.box, due=excluded.due",
        (uid, lang, wid, box, due),
    )
    db.commit()


def vocab_due_ids(uid: int, lang: str, limit: int = 10) -> list:
    return [r["wid"] for r in db.execute(
        "SELECT wid FROM vocab_progress WHERE chat_id=? AND lang=? AND due<=? ORDER BY box, due LIMIT ?",
        (uid, lang, int(time.time()), limit),
    )]


def daily_word(lang: str):
    words = [(t, w) for t in VOCAB.get(lang, []) for w in t["words"]]
    if not words:
        return None
    return words[(now_local().date().toordinal() * 7) % len(words)]


def daily_word_text(lang: str) -> str:
    dw = daily_word(lang)
    if not dw:
        return ""
    t, w = dw
    return f"\U0001f305 Kunlik so'z: <b>{esc(w[0])}</b> \u2014 {esc(w[1])}"


async def vocab_menu(chat_id: int):
    lang = lang_of(chat_id)
    topics = VOCAB.get(lang, [])
    if not topics:
        await bot.send_message(chat_id, "Bu til uchun lug'at hali qo'shilmagan.", reply_markup=menu_kb())
        return
    due = len(vocab_due_ids(chat_id, lang, 200))
    rows, row = [], []
    for t in topics:
        row.append(InlineKeyboardButton(text=t["title"][:28], callback_data=f"vt:{t['id']}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text=f"\U0001f501 Takrorlash ({due})", callback_data="vdue")])
    await bot.send_message(
        chat_id, "\U0001f4da <b>Lug'at</b>\nMavzuni tanlang, kartochkalar bo'yicha so'zlarni o'rganing.\n\n" + daily_word_text(lang),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


def vocab_card_text(lang: str, wid: str, pos: int, n: int, reveal: bool) -> tuple:
    topic, w = vocab_get(lang, wid)
    text = f"\U0001f4da <b>{esc(topic['title'])}</b> \u00b7 {pos + 1}/{n}\n\n<b>{esc(w[0])}</b>"
    if reveal:
        text += f"\n\n\u27a1\ufe0f {esc(w[1])}"
        kb = [[InlineKeyboardButton(text="\u2705 Bildim", callback_data="vk:1"), InlineKeyboardButton(text="\u274c Bilmadim", callback_data="vk:0")]]
    else:
        kb = [[InlineKeyboardButton(text="\U0001f441 Ko'rsatish", callback_data="vshow")]]
    return text, InlineKeyboardMarkup(inline_keyboard=kb)


@dp.callback_query(F.data.startswith("vt:"))
async def vocab_topic(cb: types.CallbackQuery):
    await cb.answer()
    chat_id, lang = cb.message.chat.id, lang_of(cb.message.chat.id)
    topic = next((t for t in VOCAB.get(lang, []) if t["id"] == cb.data[3:]), None)
    if not topic:
        return
    ids = [f"{topic['id']}:{i}" for i in range(len(topic["words"]))]
    random.shuffle(ids)
    VOC[chat_id] = {"ids": ids, "i": 0, "lang": lang}
    text, kb = vocab_card_text(lang, ids[0], 0, len(ids), False)
    await bot.send_message(chat_id, text, reply_markup=kb)


@dp.callback_query(F.data == "vdue")
async def vocab_due(cb: types.CallbackQuery):
    await cb.answer()
    chat_id, lang = cb.message.chat.id, lang_of(cb.message.chat.id)
    ids = vocab_due_ids(chat_id, lang)
    if not ids:
        await bot.send_message(chat_id, "\u2705 Hozircha takrorlash kerak so'z yo'q. Yangi mavzu tanlang!")
        return
    VOC[chat_id] = {"ids": ids, "i": 0, "lang": lang}
    text, kb = vocab_card_text(lang, ids[0], 0, len(ids), False)
    await bot.send_message(chat_id, text, reply_markup=kb)


@dp.callback_query(F.data == "vshow")
async def vocab_show(cb: types.CallbackQuery):
    await cb.answer()
    s = VOC.get(cb.message.chat.id)
    if not s:
        return
    text, kb = vocab_card_text(s["lang"], s["ids"][s["i"]], s["i"], len(s["ids"]), True)
    await cb.message.edit_text(text, reply_markup=kb)


@dp.callback_query(F.data.startswith("vk:"))
async def vocab_known(cb: types.CallbackQuery):
    await cb.answer()
    chat_id = cb.message.chat.id
    s = VOC.get(chat_id)
    if not s:
        return
    vocab_mark(chat_id, s["lang"], s["ids"][s["i"]], cb.data.endswith(":1"))
    s["i"] += 1
    if s["i"] >= len(s["ids"]):
        VOC.pop(chat_id, None)
        await cb.message.edit_text("\U0001f389 Kartochkalar tugadi! Natijalar saqlandi, qiyin so'zlar tez orada qaytadi.")
        return
    text, kb = vocab_card_text(s["lang"], s["ids"][s["i"]], s["i"], len(s["ids"]), False)
    await cb.message.edit_text(text, reply_markup=kb)


@dp.message(Command("vocab"))
async def vocab_cmd(message: types.Message):
    await vocab_menu(message.chat.id)


@dp.message(Command("word"))
async def word_cmd(message: types.Message):
    await message.answer(daily_word_text(lang_of(message.chat.id)) or "Lug'at hali qo'shilmagan.")


# ----------------------------------------------------------------- Do'stni taklif qilish
REF_BONUS = int(os.environ.get("REF_BONUS", "5"))  # har ikkala tomonga qo'shimcha tahlillar
REF_MAX = int(os.environ.get("REF_MAX", "20"))  # bitta odam eng ko'pi bilan nechta do'st taklif qila oladi


async def handle_referral(message: types.Message, inviter_id: int):
    uid = message.chat.id
    if inviter_id == uid:
        return
    row = db.execute("SELECT ref_by, joined FROM users WHERE chat_id=?", (uid,)).fetchone()
    if not row or row["ref_by"] is not None or time.time() - (row["joined"] or 0) > 600:
        return  # faqat endigina qo'shilgan yangi foydalanuvchi hisoblanadi
    if db.execute("SELECT 1 FROM results WHERE chat_id=? LIMIT 1", (uid,)).fetchone():
        return
    if not db.execute("SELECT 1 FROM users WHERE chat_id=?", (inviter_id,)).fetchone():
        return
    if db.execute("SELECT COUNT(*) AS n FROM users WHERE ref_by=?", (inviter_id,)).fetchone()["n"] >= REF_MAX:
        return
    db.execute("UPDATE users SET ref_by=?, bonus=bonus+? WHERE chat_id=?", (inviter_id, REF_BONUS, uid))
    db.execute("UPDATE users SET bonus=bonus+? WHERE chat_id=?", (REF_BONUS, inviter_id))
    db.commit()
    await message.answer(f"\U0001f381 Do'stingiz taklifi bilan keldingiz: sizga <b>+{REF_BONUS}</b> bonus tahlil berildi!")
    try:
        await bot.send_message(inviter_id, f"\U0001f381 Taklifingiz bilan yangi foydalanuvchi qo'shildi: sizga <b>+{REF_BONUS}</b> bonus tahlil!")
    except Exception as e:  # noqa: BLE001
        log.warning("Taklif qilganga xabar bormadi: %s", e)


def invite_text(uid: int) -> str:
    n = db.execute("SELECT COUNT(*) AS n FROM users WHERE ref_by=?", (uid,)).fetchone()["n"]
    link = f"https://t.me/{BOT_USERNAME}?start=ref_{uid}" if BOT_USERNAME else "(bot manzili aniqlanmadi)"
    return (
        "\U0001f381 <b>Do'stni taklif qiling</b>\n\n"
        f"Havolangiz:\n{link}\n\n"
        f"Do'stingiz shu havola orqali kirib, birinchi mashqini bajarsa, ikkalangizga <b>+{REF_BONUS}</b> bonus tahlil beriladi.\n"
        f"Taklif qilganlaringiz: <b>{n}</b> / {REF_MAX} \u00b7 bonusingiz: <b>{bonus_of(uid)}</b>"
    )


@dp.message(Command("invite"))
async def invite_cmd(message: types.Message):
    await message.answer(invite_text(message.chat.id))


# ----------------------------------------------------------------- Mezonlar dinamikasi va haftalik xulosa
def up_arrow(d) -> str:
    return "\u25b2" if d >= 0 else "\u25bc"


def crit_avg(uid: int, since: int, until: int) -> dict:
    sums: dict[str, list] = {}
    for r in db.execute("SELECT crit FROM results WHERE chat_id=? AND ts>=? AND ts<? AND crit IS NOT NULL", (uid, since, until)):
        try:
            for k, v in json.loads(r["crit"]).items():
                sums.setdefault(k, []).append(num(v))
        except Exception:  # noqa: BLE001
            continue
    return {k: sum(v) / len(v) for k, v in sums.items() if v}


CRIT_NAMES = {"fluency": "Fluency (ravonlik)", "vocabulary": "Vocabulary (lug'at)", "grammar": "Grammar (grammatika)",
              "pronunciation": "Pronunciation (talaffuz)", "task": "Task (vazifa)", "coherence": "Coherence (izchillik)"}


def crit_trend_text(uid: int) -> str:
    now = int(time.time())
    cur, prev = crit_avg(uid, now - 7 * 86400, now + 1), crit_avg(uid, now - 14 * 86400, now - 7 * 86400)
    if not cur:
        return ""
    lines = ["", "<b>Mezonlar (oxirgi 7 kun)</b>"]
    for k, v in cur.items():
        arrow = ""
        if k in prev:
            d = v - prev[k]
            arrow = f" {up_arrow(d)}{abs(d):.0f}"
        lines.append(f"\u2022 {CRIT_NAMES.get(k, k)}: {v:.0f}/75{arrow}")
    return "\n".join(lines)


def week_summary(uid: int):
    now = int(time.time())
    w1 = db.execute("SELECT COUNT(*) AS n, AVG(pct) AS a, MAX(pct) AS m FROM results WHERE chat_id=? AND ts>=? AND kind != 'mock'", (uid, now - 7 * 86400)).fetchone()
    if not w1["n"]:
        return None
    w0 = db.execute("SELECT COUNT(*) AS n, AVG(pct) AS a FROM results WHERE chat_id=? AND ts>=? AND ts<? AND kind != 'mock'", (uid, now - 14 * 86400, now - 7 * 86400)).fetchone()
    streak, _ = db_streak(uid)
    lines = ["\U0001f4ca <b>Haftalik xulosa</b>", "", f"Mashqlar: <b>{w1['n']}</b> \u00b7 o'rtacha: <b>{w1['a']:.0f}%</b> \u00b7 eng yaxshi: <b>{w1['m']:.0f}%</b>"]
    if w0["n"]:
        d = w1["a"] - w0["a"]
        lines.append(f"Oldingi haftaga nisbatan: {up_arrow(d)} {abs(d):.0f}%")
    crit = crit_avg(uid, now - 7 * 86400, now + 1)
    if crit:
        best, worst = max(crit, key=crit.get), min(crit, key=crit.get)
        lines.append(f"\U0001f4aa Eng kuchli mezon: {CRIT_NAMES.get(best, best)} ({crit[best]:.0f})")
        lines.append(f"\U0001f3af Rivojlantirish kerak: {CRIT_NAMES.get(worst, worst)} ({crit[worst]:.0f})")
    if streak:
        lines.append(f"\U0001f525 Streak: {streak} kun")
    due = db.execute("SELECT COUNT(*) AS n FROM mistakes WHERE chat_id=? AND due<=?", (uid, now)).fetchone()["n"]
    if due:
        lines.append(f"\U0001f4d2 Takrorlash kerak xatolar: {due} (/mistakes)")
    return "\n".join(lines)


WEEKLY_HOUR = int(os.environ.get("WEEKLY_HOUR", "20"))  # yakshanba kuni xulosa yuboriladigan soat


async def weekly_tick() -> int:
    n = now_local()
    if n.weekday() != 6 or n.hour != WEEKLY_HOUR:
        return 0
    key = f"{n.isocalendar()[0]}-{n.isocalendar()[1]}"
    sent = 0
    for r in db.execute("SELECT chat_id FROM users WHERE remind != 0 AND (week_sent IS NULL OR week_sent != ?)", (key,)).fetchall():
        uid = r["chat_id"]
        db.execute("UPDATE users SET week_sent=? WHERE chat_id=?", (key, uid))
        db.commit()
        text = week_summary(uid)
        if not text:
            continue
        try:
            await bot.send_message(uid, text)
            sent += 1
        except TelegramForbiddenError:
            db.execute("UPDATE users SET remind=0 WHERE chat_id=?", (uid,))
            db.commit()
        except Exception as e:  # noqa: BLE001
            log.warning("Haftalik xulosa yuborilmadi (%s): %s", uid, e)
        await asyncio.sleep(0.05)
    return sent


# ----------------------------------------------------------------- O'qituvchi va guruhlar
class Teach(StatesGroup):
    group_name = State()
    custom_task = State()


TEACHER_CODE = os.environ.get("TEACHER_CODE", "")  # /teacher <kod> bilan o'zini o'qituvchi qilish (ixtiyoriy)
ASSIGN_TYPES = [
    ("p1", "\U0001f3a4 Speaking 1.1"), ("p12", "\U0001f5bc Speaking 1.2 (rasm)"), ("p2", "\U0001f3a4 Part 2"), ("p3", "\U0001f3a4 Part 3"),
    ("w1", "\u2709\ufe0f Writing: xat"), ("w2", "\U0001f4e8 Writing: rasmiy xat"), ("w3", "\U0001f4dd Writing: esse"),
    ("reading", "\U0001f4d6 Reading"), ("listening", "\U0001f3a7 Listening"),
]
ASSIGN_DAYS = 3


def is_teacher(uid: int) -> bool:
    if uid in ADMIN_IDS:
        return True
    row = db.execute("SELECT role FROM users WHERE chat_id=?", (uid,)).fetchone()
    return bool(row and row["role"] == "teacher")


def teacher_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="\u2795 Guruh ochish", callback_data="tg:new")],
        [InlineKeyboardButton(text="\U0001f465 Guruhlarim", callback_data="tg:list")],
    ])


@dp.message(Command("teacher"))
async def teacher_cmd(message: types.Message, command: CommandObject, state: FSMContext):
    uid = message.chat.id
    arg = (command.args or "").strip()
    if not is_teacher(uid) and TEACHER_CODE and arg == TEACHER_CODE:
        db.execute("UPDATE users SET role='teacher' WHERE chat_id=?", (uid,))
        db.commit()
    if not is_teacher(uid):
        await message.answer("Bu bo'lim o'qituvchilar uchun. Ruxsat olish uchun admin bilan bog'laning yoki o'qituvchi kodini yuboring: /teacher KOD")
        return
    await reset(state, uid)
    await message.answer("\U0001f468\u200d\U0001f3eb <b>O'qituvchi paneli</b>", reply_markup=teacher_kb())


@dp.message(Command("addteacher"), F.from_user.id.in_(ADMIN_IDS))
async def addteacher_cmd(message: types.Message, command: CommandObject):
    try:
        uid = int((command.args or "").strip())
    except ValueError:
        await message.answer("Foydalanish: /addteacher <i>foydalanuvchi_id</i>")
        return
    if not db.execute("SELECT 1 FROM users WHERE chat_id=?", (uid,)).fetchone():
        await message.answer("Bu foydalanuvchi botdan foydalanmagan.")
        return
    db.execute("UPDATE users SET role='teacher' WHERE chat_id=?", (uid,))
    db.commit()
    await message.answer(f"\u2705 {uid} o'qituvchi qilindi.")
    try:
        await bot.send_message(uid, "\U0001f468\u200d\U0001f3eb Sizga o'qituvchi huquqi berildi. Boshlash: /teacher")
    except Exception:  # noqa: BLE001
        pass


def group_of(gid, owner=None):
    row = db.execute("SELECT * FROM groups WHERE id=?", (gid,)).fetchone()
    if row and (owner is None or row["owner"] == owner or owner in ADMIN_IDS):
        return row
    return None


def group_members(gid: int) -> list:
    return db.execute(
        "SELECT u.chat_id, u.name FROM group_members m JOIN users u ON u.chat_id = m.chat_id WHERE m.group_id=? ORDER BY u.name",
        (gid,),
    ).fetchall()


def group_link(code: str) -> str:
    return f"https://t.me/{BOT_USERNAME}?start=g_{code}" if BOT_USERNAME else f"(kod: {code})"


async def show_group(chat_id: int, gid: int):
    g = group_of(gid, chat_id)
    if not g:
        await bot.send_message(chat_id, "Guruh topilmadi.")
        return
    n = len(group_members(gid))
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="\U0001f4ca Natijalar", callback_data=f"tg:rep:{gid}"),
         InlineKeyboardButton(text="\U0001f4dd Vazifa berish", callback_data=f"tg:as:{gid}")],
        [InlineKeyboardButton(text="\U0001f4e5 Hisobot (CSV)", callback_data=f"tg:csv:{gid}"),
         InlineKeyboardButton(text="\u2b05\ufe0f Guruhlar", callback_data="tg:list")],
    ])
    await bot.send_message(
        chat_id,
        f"\U0001f465 <b>{esc(g['name'])}</b>\nA'zolar: <b>{n}</b>\n\nO'quvchilar uchun qo'shilish havolasi:\n{group_link(g['code'])}",
        reply_markup=kb,
    )


@dp.callback_query(F.data == "tg:new")
async def tg_new(cb: types.CallbackQuery, state: FSMContext):
    await cb.answer()
    if not is_teacher(cb.message.chat.id):
        return
    await state.set_state(Teach.group_name)
    await cb.message.answer("Guruh nomini yozing (masalan: \u00abArab tili A1 \u2014 2026\u00bb):")


@dp.message(Teach.group_name, F.text, ~F.text.startswith("/"))
async def tg_name(message: types.Message, state: FSMContext):
    uid = message.chat.id
    name = message.text.strip()[:60]
    code = secrets.token_urlsafe(5)
    db.execute("INSERT INTO groups(name, owner, code, created) VALUES(?,?,?,?)", (name, uid, code, int(time.time())))
    db.commit()
    gid = db.execute("SELECT id FROM groups WHERE code=?", (code,)).fetchone()["id"]
    await state.clear()
    await message.answer("\u2705 Guruh ochildi!")
    await show_group(uid, gid)


@dp.callback_query(F.data == "tg:list")
async def tg_list(cb: types.CallbackQuery):
    await cb.answer()
    uid = cb.message.chat.id
    if not is_teacher(uid):
        return
    rows = db.execute("SELECT id, name FROM groups WHERE owner=? ORDER BY id DESC LIMIT 20", (uid,)).fetchall()
    if not rows:
        await cb.message.answer("Hali guruh yo'q.", reply_markup=teacher_kb())
        return
    kb = [[InlineKeyboardButton(text=f"{r['name']} ({len(group_members(r['id']))})", callback_data=f"tg:g:{r['id']}")] for r in rows]
    kb.append([InlineKeyboardButton(text="\u2795 Guruh ochish", callback_data="tg:new")])
    await cb.message.answer("\U0001f465 <b>Guruhlarim</b>", reply_markup=InlineKeyboardMarkup(inline_keyboard=kb))


@dp.callback_query(F.data.startswith("tg:g:"))
async def tg_open(cb: types.CallbackQuery):
    await cb.answer()
    await show_group(cb.message.chat.id, int(cb.data[5:]))


def group_report(gid: int) -> str:
    g = group_of(gid)
    members = group_members(gid)
    week = week_start_ts()
    total_as = db.execute("SELECT COUNT(*) AS n FROM assignments WHERE group_id=?", (gid,)).fetchone()["n"]
    lines = [f"\U0001f4ca <b>{esc(g['name'])}</b> \u2014 natijalar", f"Vazifalar: {total_as} \u00b7 A'zolar: {len(members)}", ""]
    stats = []
    for m in members:
        uid = m["chat_id"]
        wk = db.execute("SELECT COUNT(*) AS n, AVG(pct) AS a FROM results WHERE chat_id=? AND ts>=? AND kind != 'mock'", (uid, week)).fetchone()
        done = db.execute(
            "SELECT COUNT(DISTINCT r.assign_id) AS n FROM results r JOIN assignments a ON a.id = r.assign_id WHERE r.chat_id=? AND a.group_id=?",
            (uid, gid),
        ).fetchone()["n"]
        stats.append((wk["a"] or -1, m["name"], wk["n"], wk["a"], done))
    for _, name, n, a, done in sorted(stats, reverse=True)[:40]:
        lines.append(f"\u2022 <b>{esc(name)}</b> \u2014 hafta: {n} ta" + (f", o'rtacha {a:.0f}%" if a is not None else "") + f" \u00b7 vazifa: {done}/{total_as}")
    if not members:
        lines.append("Hali a'zo yo'q. Havolani o'quvchilarga yuboring.")
    return "\n".join(lines)


@dp.callback_query(F.data.startswith("tg:rep:"))
async def tg_report(cb: types.CallbackQuery):
    await cb.answer()
    gid = int(cb.data[7:])
    if group_of(gid, cb.message.chat.id):
        await send_long(cb.message.chat.id, group_report(gid))


def group_csv(gid: int) -> bytes:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["student", "student_id", "date", "kind", "part", "percent", "raw", "assignment", "criteria"])
    rows = db.execute(
        "SELECT u.name, r.chat_id, r.ts, r.kind, r.part, r.pct, r.raw, r.crit, a.title FROM results r "
        "JOIN group_members m ON m.chat_id = r.chat_id AND m.group_id = ? JOIN users u ON u.chat_id = r.chat_id "
        "LEFT JOIN assignments a ON a.id = r.assign_id ORDER BY r.ts DESC LIMIT 5000", (gid,),
    ).fetchall()
    for r in rows:
        w.writerow([r["name"], r["chat_id"], datetime.fromtimestamp(r["ts"], TZ).strftime("%Y-%m-%d %H:%M"), r["kind"],
                    r["part"] or "", round(r["pct"]), r["raw"] or "", r["title"] or "", r["crit"] or ""])
    return ("\ufeff" + out.getvalue()).encode("utf-8")  # BOM: Excel arabcha/o'zbekcha harflarni to'g'ri ochadi


@dp.callback_query(F.data.startswith("tg:csv:"))
async def tg_csv(cb: types.CallbackQuery):
    await cb.answer()
    gid = int(cb.data[7:])
    g = group_of(gid, cb.message.chat.id)
    if g:
        await bot.send_document(cb.message.chat.id, BufferedInputFile(group_csv(gid), filename=f"guruh_{gid}_natijalar.csv"),
                                caption=f"\U0001f4e5 {esc(g['name'])} \u2014 natijalar (Excel'da ochiladi)")


@dp.callback_query(F.data.startswith("tg:as:"))
async def tg_assign(cb: types.CallbackQuery):
    await cb.answer()
    gid = int(cb.data[6:])
    if not group_of(gid, cb.message.chat.id):
        return
    rows, row = [], []
    for code, label in ASSIGN_TYPES:
        row.append(InlineKeyboardButton(text=label, callback_data=f"tg:at:{gid}:{code}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    await cb.message.answer("\U0001f4dd Qanday vazifa berasiz?", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


def make_assignment(gid: int, code: str, lang: str, custom=None):
    """(sarlavha, payload) yoki None. custom: o'qituvchi yozgan savol matni."""
    c = CONTENT.get(lang, {})
    if code in ("p1", "p2", "p3"):
        q = custom or (random.choice(c.get("speaking", {}).get(code, [])) if c.get("speaking", {}).get(code) else None)
        return (f"Speaking {PART_NAMES[code]}: {q[:50]}", {"part": code, "qraw": q}) if q else None
    if code == "p12":
        pool = pictures_for(lang)
        if not pool:
            return None
        pic = random.choice(pool)
        return (f"Speaking {PART_NAMES['p12']}", {"part": "p12", "pic": pic["id"]})
    if code in WR_INFO:
        task = custom or (random.choice(c.get("writing", {}).get(code, [])) if c.get("writing", {}).get(code) else None)
        return (f"Writing {WR_INFO[code][0]}: {task[:50]}", {"wtype": code, "task": task}) if task else None
    if code in ("reading", "listening") and c.get(code):
        idx = random.randrange(len(c[code]))
        return (f"{code.capitalize()}: {c[code][idx]['title']}", {"kind": code, "idx": idx})
    return None


async def publish_assignment(chat_id: int, gid: int, code: str, lang: str, custom=None):
    made = make_assignment(gid, code, lang, custom)
    if not made:
        await bot.send_message(chat_id, "Bu tur uchun savol topilmadi.")
        return
    title, payload = made
    deadline = int(time.time()) + ASSIGN_DAYS * 86400
    db.execute(
        "INSERT INTO assignments(group_id, kind, part, lang, title, payload, deadline, created) VALUES(?,?,?,?,?,?,?,?)",
        (gid, code, code, lang, title, json.dumps(payload, ensure_ascii=False), deadline, int(time.time())),
    )
    db.commit()
    aid = db.execute("SELECT MAX(id) AS i FROM assignments WHERE group_id=?", (gid,)).fetchone()["i"]
    g = group_of(gid)
    members = group_members(gid)
    until = datetime.fromtimestamp(deadline, TZ).strftime("%d.%m %H:%M")
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="\u25b6\ufe0f Bajarish", callback_data=f"st:do:{aid}")]])
    sent = 0
    for m in members:
        try:
            await bot.send_message(m["chat_id"], f"\U0001f4dd <b>Yangi vazifa</b> ({esc(g['name'])})\n{esc(title)}\n\u23f0 Muddat: {until}", reply_markup=kb)
            sent += 1
        except Exception as e:  # noqa: BLE001
            log.warning("Vazifa yuborilmadi (%s): %s", m["chat_id"], e)
        await asyncio.sleep(0.05)
    await bot.send_message(chat_id, f"\u2705 Vazifa berildi: {esc(title)}\nYuborildi: {sent}/{len(members)}")


@dp.callback_query(F.data.startswith("tg:at:"))
async def tg_assign_type(cb: types.CallbackQuery, state: FSMContext):
    await cb.answer()
    chat_id = cb.message.chat.id
    _, _, gid, code = cb.data.split(":")
    gid = int(gid)
    if not group_of(gid, chat_id):
        return
    if code in ("p1", "p2", "p3") or code in WR_INFO:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="\U0001f3b2 Tasodifiy savol", callback_data=f"tg:am:{gid}:{code}:r"),
            InlineKeyboardButton(text="\u270d\ufe0f O'zim yozaman", callback_data=f"tg:am:{gid}:{code}:c"),
        ]])
        await cb.message.answer("Savolni qanday tanlaymiz?", reply_markup=kb)
        return
    await publish_assignment(chat_id, gid, code, lang_of(chat_id))


@dp.callback_query(F.data.startswith("tg:am:"))
async def tg_assign_mode(cb: types.CallbackQuery, state: FSMContext):
    await cb.answer()
    chat_id = cb.message.chat.id
    _, _, gid, code, mode = cb.data.split(":")
    gid = int(gid)
    if not group_of(gid, chat_id):
        return
    if mode == "r":
        await publish_assignment(chat_id, gid, code, lang_of(chat_id))
        return
    await state.set_state(Teach.custom_task)
    await state.update_data(gid=gid, code=code)
    await cb.message.answer(f"Savol matnini yuboring ({LANGS[lang_of(chat_id)]['exam']} tilida):")


@dp.message(Teach.custom_task, F.text, ~F.text.startswith("/"))
async def tg_custom(message: types.Message, state: FSMContext):
    d = await state.get_data()
    await state.clear()
    await publish_assignment(message.chat.id, d["gid"], d["code"], lang_of(message.chat.id), custom=message.text.strip()[:500])


async def join_group(message: types.Message, code: str):
    g = db.execute("SELECT * FROM groups WHERE code=?", (code,)).fetchone()
    if not g:
        await message.answer("\u26a0\ufe0f Guruh havolasi eskirgan yoki noto'g'ri.")
        return
    uid = message.chat.id
    new = not db.execute("SELECT 1 FROM group_members WHERE group_id=? AND chat_id=?", (g["id"], uid)).fetchone()
    db.execute("INSERT OR IGNORE INTO group_members(group_id, chat_id, joined) VALUES(?,?,?)", (g["id"], uid, int(time.time())))
    db.commit()
    await message.answer(f"\u2705 Siz \u00ab{esc(g['name'])}\u00bb guruhiga qo'shildingiz. Vazifalar: /tasks", reply_markup=menu_kb())
    if new and g["owner"] != uid:
        who = db.execute("SELECT name FROM users WHERE chat_id=?", (uid,)).fetchone()
        try:
            await bot.send_message(g["owner"], f"\U0001f464 <b>{esc(who['name'] if who else uid)}</b> \u00ab{esc(g['name'])}\u00bb guruhiga qo'shildi.")
        except Exception:  # noqa: BLE001
            pass


def pending_assignments(uid: int) -> list:
    return db.execute(
        "SELECT a.id, a.title, a.deadline, g.name AS gname FROM assignments a JOIN group_members m ON m.group_id = a.group_id AND m.chat_id = ? "
        "JOIN groups g ON g.id = a.group_id WHERE NOT EXISTS (SELECT 1 FROM results r WHERE r.assign_id = a.id AND r.chat_id = ?) "
        "ORDER BY a.deadline LIMIT 10", (uid, uid),
    ).fetchall()


async def tasks_list(chat_id: int):
    rows = pending_assignments(chat_id)
    if not rows:
        in_group = db.execute("SELECT 1 FROM group_members WHERE chat_id=? LIMIT 1", (chat_id,)).fetchone()
        await bot.send_message(chat_id, "\U0001f389 Hozircha bajarilmagan vazifa yo'q." if in_group else
                               "Siz hali guruhga qo'shilmagansiz. O'qituvchingiz bergan havola orqali qo'shiling.")
        return
    lines = ["\U0001f4cb <b>Vazifalarim</b>"]
    kb = []
    for r in rows:
        until = datetime.fromtimestamp(r["deadline"], TZ).strftime("%d.%m %H:%M")
        late = " \u26a0\ufe0f muddati o'tgan" if r["deadline"] < time.time() else ""
        lines.append(f"\u2022 {esc(r['title'])} ({esc(r['gname'])}) \u2014 {until}{late}")
        kb.append([InlineKeyboardButton(text=r["title"][:55], callback_data=f"st:do:{r['id']}")])
    await bot.send_message(chat_id, "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=kb))


@dp.message(Command("tasks"))
async def tasks_cmd(message: types.Message):
    await tasks_list(message.chat.id)


@dp.callback_query(F.data.startswith("st:do:"))
async def task_do(cb: types.CallbackQuery, state: FSMContext):
    await cb.answer()
    chat_id = cb.message.chat.id
    a = db.execute("SELECT a.* FROM assignments a JOIN group_members m ON m.group_id = a.group_id AND m.chat_id = ? WHERE a.id=?",
                   (chat_id, int(cb.data[6:]))).fetchone()
    if not a:
        await cb.message.answer("Bu vazifa topilmadi yoki sizga tegishli emas.")
        return
    if chat_id in MOCKS:
        await cb.message.answer("\U0001f3c1 Mock imtihon davom etmoqda. To'xtatish uchun /cancel yozing.")
        return
    await reset(state, chat_id)
    pl = json.loads(a["payload"])
    if "part" in pl:
        await ask_question(chat_id, state, pl["part"], [], reuse={**pl, "lang": a["lang"], "assign": a["id"]})
    elif "wtype" in pl:
        await start_writing(chat_id, state, pl["wtype"], reuse={**pl, "lang": a["lang"], "assign": a["id"]})
    else:
        await start_quiz(chat_id, state, pl["kind"], pl["idx"], lang=a["lang"], assign=a["id"])



# ======================= AI SUHBATDOSH va DUEL =======================
db.executescript("""
CREATE TABLE IF NOT EXISTS duels(
    id INTEGER PRIMARY KEY AUTOINCREMENT, owner INTEGER, opp INTEGER, part TEXT, lang TEXT, qraw TEXT,
    owner_pct REAL, opp_pct REAL, created INTEGER
);
""")
db.commit()
CHAT_HIST: dict[int, list] = {}
CHAT_GREET = {"en": "Hi! Let's talk. How was your day? \U0001f642", "ar": "\u0623\u0647\u0644\u064b\u0627! \u0644\u0646\u062a\u062d\u062f\u062b. \u0643\u064a\u0641 \u0643\u0627\u0646 \u064a\u0648\u0645\u0643\u061f"}
SYSTEM_CHAT = """You are a friendly {language} conversation partner helping a student prepare for the CEFR speaking exam (A2-B2).
Reply ONLY in {language}, in 2-3 short sentences, then ask ONE follow-up question to keep the conversation going.
If the student's message has one clear grammar or word mistake, add ONE short correction at the end on a new line
starting with the pencil symbol, written in Uzbek (Latin script): show the wrong form and the correct form.
If the student writes in Uzbek or the message is unclear, politely ask them to answer in {language}."""


async def _gemini_text(system: str, contents: list) -> str:
    errors: list[str] = []
    cfg = gtypes.GenerateContentConfig(system_instruction=system)
    async with GEMINI_SEM:
        for model in GEMINI_MODELS:
            try:
                resp = await gemini.aio.models.generate_content(model=model, contents=contents, config=cfg)
                txt = (resp.text or "").strip()
                if txt:
                    return txt
                errors.append(f"{model}: bo'sh javob")
            except Exception as e:  # noqa: BLE001
                log.warning("Suhbat xatosi (%s): %s", model, e)
                errors.append(f"{model}: {str(e)[:200]}")
    raise RuntimeError("\n".join(errors) or "Gemini javob bermadi")


async def chat_reply(chat_id: int, lang: str, text=None, audio=None, mime="audio/ogg") -> str:
    hist = CHAT_HIST.setdefault(chat_id, [])
    convo = "\n".join(("Student: " if r == "u" else "Partner: ") + t for r, t in hist[-12:])
    head = f"Conversation so far:\n{convo}\n\n" if convo else ""
    msg = f"Student says: {text}" if text else "The student sent a voice message. Listen to it and respond to what they said."
    contents = [head + msg + "\nReply now."]
    if audio:
        contents.append(gtypes.Part.from_bytes(data=audio, mime_type=mime))
    reply = await _gemini_text(SYSTEM_CHAT.replace("{language}", LANGS[lang]["exam"]), contents)
    hist += [("u", text or "[voice message]"), ("p", reply)]
    del hist[:-24]
    return reply


async def chat_start(chat_id: int, state: FSMContext):
    await reset(state, chat_id)
    lang = lang_of(chat_id)
    CHAT_HIST[chat_id] = []
    await state.set_state(Exam.chat)
    await state.update_data(lang=lang)
    await bot.send_message(
        chat_id,
        f"\U0001f4ac <b>AI suhbatdosh</b> ({LANGS[lang]['label']})\n\n{esc(CHAT_GREET[lang])}\n\n"
        "Matn yoki ovozli xabar yuboring. Chiqish: menyudagi boshqa tugma yoki /cancel.",
    )


async def _chat_turn(message: types.Message, state: FSMContext, text=None, file_obj=None):
    chat_id = message.chat.id
    lang = (await state.get_data()).get("lang") or lang_of(chat_id)
    left = usage_left(chat_id)
    if left is not None and left <= 0:
        await message.answer(limit_text())
        return
    note = await message.answer("\U0001f4ad ...")
    try:
        audio, mime = None, "audio/ogg"
        if file_obj is not None:
            buf = io.BytesIO()
            await bot.download(file_obj, destination=buf)
            audio = buf.getvalue()
            mime = getattr(file_obj, "mime_type", None) or "audio/ogg"
        reply = await chat_reply(chat_id, lang, text=text, audio=audio, mime=mime)
    except Exception as e:  # noqa: BLE001
        await note.edit_text(eval_error_text(e))
        return
    usage_add(chat_id)
    await note.delete()
    await send_long(chat_id, esc(reply))


@dp.message(Exam.chat, F.voice | F.audio)
async def chat_voice(message: types.Message, state: FSMContext):
    await _chat_turn(message, state, file_obj=message.voice or message.audio)


@dp.message(Exam.chat, F.text, ~F.text.startswith("/"))
async def chat_text(message: types.Message, state: FSMContext):
    await _chat_turn(message, state, text=message.text.strip()[:500])


# ----------------------------------------------------------------- Duel
def duel_link(did: int) -> str:
    return f"https://t.me/{BOT_USERNAME}?start=duel_{did}"


def duel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="\U0001f3a4 Part 1.1", callback_data="duel:p1")],
        [InlineKeyboardButton(text="\U0001f3a4 Part 2", callback_data="duel:p2")],
    ])


def _who(uid: int) -> str:
    row = db.execute("SELECT name FROM users WHERE chat_id=?", (uid,)).fetchone()
    return esc(row["name"] if row and row["name"] else "Do'st")


async def duel_start(chat_id: int, state: FSMContext, part: str):
    lang = lang_of(chat_id)
    qs = CONTENT.get(lang, {}).get("speaking", {}).get(part) or []
    if not qs:
        await bot.send_message(chat_id, "Bu til uchun savol topilmadi.", reply_markup=menu_kb())
        return
    q = random.choice(qs)
    db.execute("INSERT INTO duels(owner, part, lang, qraw, created) VALUES(?,?,?,?,?)",
               (chat_id, part, lang, q, int(time.time())))
    db.commit()
    did = db.execute("SELECT MAX(id) AS i FROM duels WHERE owner=?", (chat_id,)).fetchone()["i"]
    await reset(state, chat_id)
    await bot.send_message(chat_id, "\u2694\ufe0f <b>Duel boshlandi!</b> Avval siz javob bering. Natijangizdan keyin do'stingizga havola chiqadi.")
    await ask_question(chat_id, state, part, [], reuse={"qraw": q, "part": part, "lang": lang, "duel": did})


@dp.callback_query(F.data.startswith("duel:"))
async def duel_pick(cb: types.CallbackQuery, state: FSMContext):
    await cb.answer()
    await duel_start(cb.message.chat.id, state, cb.data.split(":")[1])


async def duel_join(message: types.Message, state: FSMContext, arg: str):
    uid = message.chat.id
    try:
        did = int(arg)
    except ValueError:
        await message.answer("\u26a0\ufe0f Duel havolasi noto'g'ri.")
        return
    row = db.execute("SELECT * FROM duels WHERE id=?", (did,)).fetchone()
    if not row:
        await message.answer("\u26a0\ufe0f Duel topilmadi yoki eskirgan.")
        return
    if uid == row["owner"]:
        await message.answer("Bu sizning duelingiz. Havolani do'stingizga yuboring \U0001f642")
        return
    if row["owner_pct"] is None:
        await message.answer("Duel egasi hali javob bermagan. Biroz kutib, qayta bosing.")
        return
    if row["opp"] is not None and row["opp"] != uid:
        await message.answer("Bu duel allaqachon band.")
        return
    if row["opp_pct"] is not None:
        await message.answer("Siz bu duelni tugatgansiz.")
        return
    db.execute("UPDATE duels SET opp=? WHERE id=?", (uid, did))
    db.commit()
    await reset(state, uid)
    await bot.send_message(uid, f"\u2694\ufe0f <b>{_who(row['owner'])}</b> sizni duelga chaqirdi! Bir xil savol, natijalarni solishtiramiz.")
    await ask_question(uid, state, row["part"], [], reuse={"qraw": row["qraw"], "part": row["part"],
                                                           "lang": row["lang"], "duel": did})


async def duel_after_answer(chat_id: int, data: dict, pct: float):
    did = data.get("duel")
    if not did:
        return
    row = db.execute("SELECT * FROM duels WHERE id=?", (did,)).fetchone()
    if not row:
        return
    if chat_id == row["owner"] and row["owner_pct"] is None:
        db.execute("UPDATE duels SET owner_pct=? WHERE id=?", (pct, did))
        db.commit()
        link = duel_link(did)
        share_text = quote(f"Mening natijam: {round(pct)}%. Sen ham urinib ko'r!", safe="")
        share = "https://t.me/share/url?url=" + quote(link, safe="") + "&text=" + share_text
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="\U0001f4e4 Do'stga yuborish", url=share)]])
        await bot.send_message(
            chat_id,
            f"\u2694\ufe0f Natijangiz: <b>{round(pct)}%</b>\nDo'stingizga shu havolani yuboring, u sizning natijangizni urib ko'rsin:\n{link}",
            reply_markup=kb,
        )
        return
    if chat_id == row["opp"] and row["opp_pct"] is None and row["owner_pct"] is not None:
        db.execute("UPDATE duels SET opp_pct=? WHERE id=?", (pct, did))
        db.commit()
        mine, theirs = round(pct), round(row["owner_pct"])
        if mine > theirs:
            res_me, res_ow = "\U0001f3c6 Siz yutdingiz!", "\U0001f605 Bu safar sizdan oshdi."
        elif mine < theirs:
            res_me, res_ow = "\U0001f605 Bu safar ozgina kam bo'ldi.", "\U0001f3c6 Siz yutdingiz!"
        else:
            res_me = res_ow = "\U0001f91d Durang!"
        await bot.send_message(chat_id, f"\u2694\ufe0f <b>Duel yakuni</b>\nSiz: {mine}% \u00b7 Duel egasi: {theirs}%\n{res_me}")
        try:
            await bot.send_message(row["owner"], f"\u2694\ufe0f <b>Duel yakuni</b>\n{_who(chat_id)}: {mine}% \u00b7 Siz: {theirs}%\n{res_ow}")
        except Exception as e:  # noqa: BLE001
            log.warning("Duel egasiga xabar bormadi: %s", e)



# ======================= VEB-SAYT (brauzerda ishlash) =======================
INDEX_FILE = Path(__file__).parent / "index.html"
TTS_DIR = Path(DB_PATH).parent / "tts"


class ApiError(Exception):
    def __init__(self, status: int, msg: str, code: str = "err"):
        super().__init__(msg)
        self.status, self.msg, self.code = status, msg, code


def api(fn):
    """API funksiyasini o'raydi: dict -> JSON, ApiError -> JSON xato, boshqa xatolar -> 500."""
    async def wrapper(request):
        try:
            res = await fn(request)
            return res if isinstance(res, web.StreamResponse) else web.json_response(res)
        except ApiError as e:
            return web.json_response({"error": e.msg, "code": e.code}, status=e.status)
        except Exception as e:  # noqa: BLE001
            log.exception("API xatosi: %s", e)
            return web.json_response({"error": str(e)[:300], "code": "err"}, status=500)
    return wrapper


def web_uid(request) -> int:
    auth = request.headers.get("Authorization", "")
    tok = auth[7:].strip() if auth.startswith("Bearer ") else request.query.get("s", "")
    row = db.execute("SELECT chat_id FROM web_sessions WHERE token=?", (tok,)).fetchone() if tok else None
    if not row:
        raise ApiError(401, "Qaytadan kiring", "login")
    return row["chat_id"]


def _user_name(uid: int) -> str:
    row = db.execute("SELECT name FROM users WHERE chat_id=?", (uid,)).fetchone()
    return (row["name"] if row and row["name"] else "Foydalanuvchi")


def _lang_arg(request, uid: int) -> str:
    lang = request.query.get("lang") or lang_of(uid)
    return lang if lang in LANGS else "en"


def _check_limit(uid: int):
    left = usage_left(uid)
    if left is not None and left <= 0:
        raise ApiError(429, f"Bugungi AI tahlil limiti tugadi ({DAILY_LIMIT} ta). Ertaga qayta urinib ko'ring.", "limit")


def _ai_error(e: Exception) -> ApiError:
    if is_quota_error(e):
        return ApiError(429, "Hozir server band (limit). 1 daqiqadan keyin qayta urinib ko'ring.", "quota")
    return ApiError(502, "AI tahlil qilib bo'lmadi: " + str(e)[:200], "ai")


def _pct_from_score(score) -> float:
    return max(0.0, min(100.0, num(score) / 75 * 100))


def stats_data(uid: int) -> dict:
    total, by_kind, w1, w0, last = db_stats(uid)
    streak, done = db_streak(uid)
    return {
        "n": total["n"], "avg": total["a"], "best": total["m"], "streak": streak, "done_today": done,
        "by_kind": [{"kind": r["kind"], "n": r["n"], "avg": r["a"]} for r in by_kind],
        "week": {"n": w1["n"], "avg": w1["a"]}, "prev_week": {"n": w0["n"], "avg": w0["a"]}, "last": last,
    }


def top_data(uid: int) -> dict:
    rows = db_week_ranking()
    out = []
    for i, r in enumerate(rows[:10], 1):
        out.append({
            "rank": i, "me": r["uid"] == uid, "n": r["n"], "avg": r["avg_pct"],
            "name": "Anonim" if (r["anon"] and r["uid"] != uid) else (r["name"] or "Foydalanuvchi"),
        })
    me_rank = next((i for i, r in enumerate(rows, 1) if r["uid"] == uid), None)
    return {
        "rows": out, "me_rank": me_rank, "week_count": db_week_count(uid), "min_attempts": MIN_ATTEMPTS,
        "week_start": datetime.fromtimestamp(week_start_ts(), TZ).strftime("%d.%m"),
    }


def me_data(uid: int) -> dict:
    streak, done = db_streak(uid)
    row = db.execute("SELECT anon, remind FROM users WHERE chat_id=?", (uid,)).fetchone()
    return {
        "uid": uid, "name": _user_name(uid), "lang": lang_of(uid), "streak": streak, "done_today": done,
        "left": usage_left(uid), "limit": DAILY_LIMIT, "admin": uid in ADMIN_IDS,
        "anon": bool(row and row["anon"]), "remind": bool(row is None or row["remind"] is None or row["remind"]),
        "bot": BOT_USERNAME,
    }


# ======================= ILOVA (PWA): manifest, xizmat fayli, ikonkalar =======================
SW_JS = """const C='cefr-v1';
self.addEventListener('install',e=>{e.waitUntil(caches.open(C).then(c=>c.addAll(['/'])).then(()=>self.skipWaiting()))});
self.addEventListener('activate',e=>{e.waitUntil(caches.keys().then(ks=>Promise.all(ks.filter(k=>k!==C).map(k=>caches.delete(k)))).then(()=>self.clients.claim()))});
self.addEventListener('fetch',e=>{
  const u=new URL(e.request.url);
  if(e.request.method!=='GET'||u.origin!==location.origin||u.pathname.startsWith('/api/'))return;
  const cacheable=u.pathname==='/'||u.pathname.startsWith('/icon')||u.pathname.startsWith('/manifest');
  if(!cacheable)return;
  e.respondWith(fetch(e.request).then(r=>{caches.open(C).then(c=>c.put(e.request,r.clone()));return r}).catch(()=>caches.match(e.request)));
});
"""
MANIFEST = {
    "name": "CEFR Mock \u2014 imtihonga tayyorgarlik",
    "short_name": "CEFR Mock",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "orientation": "portrait",
    "background_color": "#F6F7F4",
    "theme_color": "#0E7C66",
    "lang": "uz",
    "icons": [
        {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
    ],
}
_ICONS: dict[int, bytes] = {}


def app_icon(size: int) -> bytes:
    """Ilova ikonkasi: yashil fon, CEFR yozuvi (o'rnatilgan shrift, kutubxona kerak emas)."""
    if size not in _ICONS:
        c = _Canvas(size, size, (14, 124, 102))
        sc = max(1, size // 40)
        w = 4 * 6 * sc
        c.text((size - w) // 2 + sc, size // 2 - 7 * sc, "CEFR", sc, (246, 247, 244))
        c.text((size - 4 * 6 * max(1, sc // 2)) // 2, size // 2 + 2 * sc, "MOCK", max(1, sc // 2), (246, 247, 244))
        _ICONS[size] = c.png()
    return _ICONS[size]


@api
async def h_sw(request):
    return web.Response(text=SW_JS, content_type="application/javascript", charset="utf-8",
                        headers={"Cache-Control": "no-cache"})


@api
async def h_manifest(request):
    return web.Response(text=json.dumps(MANIFEST, ensure_ascii=False), content_type="application/manifest+json",
                        charset="utf-8")


@api
async def h_icon(request):
    size = 512 if request.path.endswith("512.png") else 192
    return web.Response(body=app_icon(size), content_type="image/png")



async def h_index(request):
    if not INDEX_FILE.exists():
        return web.Response(text="index.html topilmadi (bot.py bilan bir papkaga yuklang).", status=404)
    return web.Response(body=INDEX_FILE.read_bytes(), content_type="text/html", charset="utf-8")


async def h_health(request):
    return web.Response(text="ok")


@api
async def h_login_start(request):
    now = time.time()
    for k in [k for k, v in WEB_PENDING.items() if now - v["t"] > WEB_LOGIN_TTL]:
        WEB_PENDING.pop(k, None)
    if len(WEB_PENDING) > 5000:
        raise ApiError(429, "Hozir juda ko'p so'rov. Birozdan keyin urinib ko'ring.", "busy")
    tok = secrets.token_urlsafe(12)
    WEB_PENDING[tok] = {"uid": None, "t": now}
    link = f"https://t.me/{BOT_USERNAME}?start=web_{tok}" if BOT_USERNAME else ""
    return {"token": tok, "link": link, "bot": BOT_USERNAME}


@api
async def h_login_check(request):
    tok = request.query.get("token", "")
    pend = WEB_PENDING.get(tok)
    if not pend or time.time() - pend["t"] > WEB_LOGIN_TTL:
        WEB_PENDING.pop(tok, None)
        return {"status": "expired"}
    if pend["uid"] is None:
        return {"status": "pending"}
    uid = pend["uid"]
    WEB_PENDING.pop(tok, None)
    sess = secrets.token_hex(24)
    db.execute("INSERT INTO web_sessions(token, chat_id, created) VALUES(?,?,?)", (sess, uid, int(time.time())))
    db.commit()
    return {"status": "ok", "session": sess, "me": me_data(uid)}


@api
async def h_me(request):
    return me_data(web_uid(request))


@api
async def h_lang(request):
    uid = web_uid(request)
    lang = (await request.json()).get("lang")
    if lang not in LANGS:
        raise ApiError(400, "Noma'lum til")
    USER_LANG[uid] = lang
    db_set_lang(uid, lang)
    return {"ok": True, "lang": lang}


@api
async def h_toggle(request):
    uid = web_uid(request)
    what = (await request.json()).get("what")
    if what == "anon":
        return {"anon": db_toggle_anon(uid)}
    if what == "remind":
        return {"remind": db_toggle_remind(uid)}
    raise ApiError(400, "Noma'lum sozlama")


@api
async def h_content(request):
    uid = web_uid(request)
    lang = _lang_arg(request, uid)
    c = CONTENT.get(lang, {})
    pics = []
    for pic in pictures_for(lang):
        qs = (pic.get("q") or {}).get(lang) or (pic.get("q") or {}).get("en") or []
        pics.append({"id": pic["id"], "n": len(pic.get("data") or []) or 1, "q": qs,
                     "desc": (pic.get("desc") or {}).get(lang) or (pic.get("desc") or {}).get("en") or ""})
    return {
        "lang": lang,
        "speaking": {k: c.get("speaking", {}).get(k, []) for k in ("p1", "p2", "p3")},
        "pictures": pics,
        "writing": {k: c.get("writing", {}).get(k, []) for k in WR_INFO},
        "wr_info": {k: list(v) for k, v in WR_INFO.items()},
        "part_time": PART_TIME,
        "reading": c.get("reading", []),
        "listening": [{k: v for k, v in it.items() if k != "audio_file"} for it in c.get("listening", [])],
        "mock": build_mock_plan(lang),
        "min_words": MIN_WORDS,
    }


@api
async def h_tts(request):
    uid = web_uid(request)
    lang = _lang_arg(request, uid)
    try:
        item = CONTENT[lang]["listening"][int(request.query.get("idx", "0"))]
    except (KeyError, IndexError, ValueError):
        raise ApiError(404, "Topilmadi")
    tag = hashlib.md5((item.get("script") or item.get("title", "")).encode("utf-8")).hexdigest()[:10]
    path = TTS_DIR / f"{lang}_{tag}.mp3"
    if not path.exists():
        af = item.get("audio_file")
        if af and (Path(__file__).parent / af).exists():
            data = (Path(__file__).parent / af).read_bytes()
        else:
            data = await asyncio.to_thread(_tts_bytes, item["script"], LANGS[lang]["tts"])
        TTS_DIR.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return web.FileResponse(path)


@api
async def h_picture(request):
    web_uid(request)
    pic = next((p for p in PICTURES if p["id"] == request.query.get("id")), None)
    if not pic:
        raise ApiError(404, "Topilmadi")
    if pic.get("data"):
        paths = book_pic_paths(pic)
        try:
            return web.FileResponse(paths[int(request.query.get("n", 0))])
        except (ValueError, IndexError):
            raise ApiError(404, "Topilmadi")
    path, err = await ensure_picture_file(pic)
    if path is None:
        raise ApiError(503, "Rasm yaratib bo'lmadi: " + err[:150], "nopic")
    return web.FileResponse(path)


EXTRAS: dict[str, dict] = {}  # xid -> {"uid", "t", "task"}: ikkinchi qism so'rovlari


def _start_extras(uid: int, coro) -> str:
    now = time.time()
    for k in [k for k, v in EXTRAS.items() if now - v["t"] > 600]:
        v = EXTRAS.pop(k)
        v["task"].cancel()
    task = asyncio.ensure_future(coro)
    task.add_done_callback(lambda t: t.cancelled() or t.exception())  # "never retrieved" ogohlantirishi chiqmasin
    xid = secrets.token_urlsafe(9)
    EXTRAS[xid] = {"uid": uid, "t": now, "task": task}
    return xid


@api
async def h_extras(request):
    uid = web_uid(request)
    xid = (await request.json()).get("xid")
    item = EXTRAS.get(xid)
    if not item or item["uid"] != uid:
        raise ApiError(404, "Qo'shimcha tahlil topilmadi")
    try:
        ex = await asyncio.wait_for(asyncio.shield(item["task"]), 90)
    except Exception as e:  # noqa: BLE001
        EXTRAS.pop(xid, None)
        raise _ai_error(e)
    EXTRAS.pop(xid, None)
    return {"extras": ex}


@api
async def h_speaking(request):
    uid = web_uid(request)
    lang = _lang_arg(request, uid)
    part = request.query.get("part", "p1")
    if part not in PART_NAMES:
        raise ApiError(400, "Noma'lum bo'lim")
    _check_limit(uid)
    audio = await request.read()
    if len(audio) < 2000:
        raise ApiError(400, "Audio juda qisqa. Qaytadan yozing.", "short")
    mime = (request.headers.get("Content-Type") or "audio/wav").split(";")[0].strip()
    if not mime.startswith("audio/"):
        mime = "audio/wav"
    if part == "p12":
        pic = next((p for p in PICTURES if p["id"] == request.query.get("pic")), None)
        if not pic:
            raise ApiError(400, "Rasm topilmadi")
        qs = (pic.get("q") or {}).get(lang) or (pic.get("q") or {}).get("en") or []
        question = (
            f"Picture description task. The candidate is shown this photo: {pic['prompt']} "
            "The candidate must answer: " + " ".join(f"({i}) {q}" for i, q in enumerate(qs, 1))
        )
    else:
        question = (request.query.get("q") or "")[:700]
    try:
        ev = await evaluate_audio(lang, part, question, audio, mime)
    except Exception as e:  # noqa: BLE001
        raise _ai_error(e)
    usage_add(uid)
    pct = _pct_from_score(ev.get("score", 0))
    db_add_result(uid, "speaking", part, lang, pct, f"{ev.get('score', 0)}/75")
    spoken = str(ev.get("transcript", "")).strip()
    xid = _start_extras(uid, evaluate_extras(lang, "speaking", question, spoken, ev.get("mistakes"))) \
        if len(spoken.split()) >= 3 else None
    return {"ev": ev, "pct": round(pct), "left": usage_left(uid), "xid": xid}


@api
async def h_writing(request):
    uid = web_uid(request)
    body = await request.json()
    lang = body.get("lang") if body.get("lang") in LANGS else lang_of(uid)
    wtype = body.get("wtype")
    if wtype not in WR_INFO:
        raise ApiError(400, "Noma'lum writing turi")
    text = (body.get("text") or "").strip()[:6000]
    wc = len(text.split())
    if wc < MIN_WORDS:
        raise ApiError(400, f"Matn juda qisqa ({wc} so'z). Kamida {MIN_WORDS} so'z yozing.", "short")
    _check_limit(uid)
    task_text = (body.get("task") or "")[:1500]
    xid = _start_extras(uid, evaluate_extras(lang, "writing", task_text, text))  # parallel: tezroq
    try:
        ev = await evaluate_text(lang, wtype, task_text, text)
    except Exception as e:  # noqa: BLE001
        item = EXTRAS.pop(xid, None)
        if item:
            item["task"].cancel()
        raise _ai_error(e)
    usage_add(uid)
    pct = _pct_from_score(ev.get("score", 0))
    db_add_result(uid, "writing", wtype, lang, pct, f"{ev.get('score', 0)}/75")
    return {"ev": ev, "pct": round(pct), "wc": wc, "left": usage_left(uid), "xid": xid}


@api
async def h_quiz(request):
    uid = web_uid(request)
    body = await request.json()
    lang = body.get("lang") if body.get("lang") in LANGS else lang_of(uid)
    kind = body.get("kind")
    try:
        item = CONTENT[lang][kind][int(body.get("idx"))]
    except (KeyError, IndexError, ValueError, TypeError):
        raise ApiError(404, "Mashq topilmadi")
    if kind not in ("reading", "listening"):
        raise ApiError(400, "Noma'lum tur")
    qs = item["questions"]
    answers = body.get("answers") if isinstance(body.get("answers"), list) else []
    correct = [q["answer"] for q in qs]
    score = sum(1 for i, c in enumerate(correct) if i < len(answers) and answers[i] == c)
    pct = round(100 * score / len(qs)) if qs else 0
    db_add_result(uid, kind, "", lang, pct, f"{score}/{len(qs)}")
    return {"score": score, "total": len(qs), "pct": pct, "correct": correct, "level": level_from_pct(pct)}


@api
async def h_mock(request):
    uid = web_uid(request)
    body = await request.json()
    overall = max(0, min(100, round(num(body.get("overall")))))
    steps = body.get("steps") if isinstance(body.get("steps"), list) else []
    lang = body.get("lang") if body.get("lang") in LANGS else lang_of(uid)
    db_add_result(uid, "mock", "", lang, overall, f"{len(steps)} bosqich")
    return {"ok": True, "level": level_from_pct(overall)}


@api
async def h_stats(request):
    return stats_data(web_uid(request))


@api
async def h_top(request):
    return top_data(web_uid(request))


def web_app() -> web.Application:
    app = web.Application(client_max_size=12 * 1024 * 1024)
    app.add_routes([
        web.get("/", h_index), web.get("/health", h_health),
        web.get("/sw.js", h_sw), web.get("/manifest.webmanifest", h_manifest),
        web.get("/icon-192.png", h_icon), web.get("/icon-512.png", h_icon),
        web.post("/api/login/start", h_login_start), web.get("/api/login/check", h_login_check),
        web.get("/api/me", h_me), web.post("/api/lang", h_lang), web.post("/api/toggle", h_toggle),
        web.get("/api/content", h_content), web.get("/api/tts", h_tts), web.get("/api/picture", h_picture),
        web.post("/api/speaking", h_speaking), web.post("/api/writing", h_writing),
        web.post("/api/quiz", h_quiz), web.post("/api/mock", h_mock), web.post("/api/extras", h_extras),
        web.get("/api/stats", h_stats), web.get("/api/top", h_top),
    ])
    return app


async def start_web():
    """Veb-serverni botning o'zi bilan birga ishga tushiradi (Railway: 0.0.0.0:$PORT)."""
    global BOT_USERNAME
    if not BOT_USERNAME:
        try:
            BOT_USERNAME = (await bot.get_me()).username or ""
        except Exception as e:  # noqa: BLE001
            log.warning("Bot username olinmadi: %s", e)
    db.execute("DELETE FROM web_sessions WHERE created < ?", (int(time.time()) - 180 * 86400,))
    db.commit()
    runner = web.AppRunner(web_app())
    await runner.setup()
    port = int(os.environ.get("PORT", "8080"))
    await web.TCPSite(runner, "0.0.0.0", port).start()
    log.info("Veb-sayt ishga tushdi: port %s, bot @%s", port, BOT_USERNAME)


async def main():
    logging.basicConfig(level=logging.INFO)
    try:
        await bot.set_my_commands([
            BotCommand(command="menu", description="Asosiy menyu"),
            BotCommand(command="stats", description="Mening statistikam"),
            BotCommand(command="top", description="Haftalik reyting"),
            BotCommand(command="limit", description="Bugungi AI tahlil limiti"),
            BotCommand(command="reminder", description="Kunlik eslatmani yoqish/o'chirish"),
            BotCommand(command="anon", description="Reytingda ismni yashirish"),
            BotCommand(command="mistakes", description="Xatolarim (daftar va mashq)"),
            BotCommand(command="vocab", description="Lug'at kartochkalari"),
            BotCommand(command="tasks", description="Guruh vazifalarim"),
            BotCommand(command="invite", description="Do'stni taklif qilish (bonus)"),
            BotCommand(command="site", description="Veb-sayt"),
            BotCommand(command="cancel", description="Imtihonni to'xtatish"),
        ])
    except Exception as e:  # noqa: BLE001
        log.warning("Buyruqlar menyusini o'rnatib bo'lmadi: %s", e)
    global BOT_USERNAME
    if not BOT_USERNAME:
        try:
            BOT_USERNAME = (await bot.get_me()).username or ""
        except Exception as e:  # noqa: BLE001
            log.warning("Bot username aniqlanmadi: %s", e)
    background = asyncio.create_task(reminder_loop())  # noqa: F841
    try:
        await start_web()
    except Exception as e:  # noqa: BLE001
        log.warning("Veb-sayt ishga tushmadi (bot ishlashda davom etadi): %s", e)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
