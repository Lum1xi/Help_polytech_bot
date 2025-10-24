#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Electronic Diary Telegram Bot (aiogram v3.x)

Quick start (local):
1) Python 3.11+
2) Install deps:
   pip install aiogram==3.13.1
3) Create DB:
   export DB_PATH="./data.db"  # optional, defaults to ./data.db
   python - <<'PY'
import os, sqlite3
from pathlib import Path
DB=os.getenv('DB_PATH','./data.db')
Path(DB).parent.mkdir(parents=True, exist_ok=True)
sql=open('create_tables.sql','r',encoding='utf-8').read()
con=sqlite3.connect(DB)
con.executescript(sql)
con.close()
print('DB initialized at', DB)
PY
4) Set environment variables:
   export BOT_TOKEN="123456:ABC..."
   export ADMINS="12345678,987654321"  # comma-separated Telegram user IDs
5) Run:
   python bot.py

Docker:
- Build:  docker build -t diary-bot .
- Run:    docker run -d \
            -e BOT_TOKEN=123456:ABC... \
            -e ADMINS=12345678,987654321 \
            -v $(pwd)/data:/app/data \
            --name diary-bot diary-bot

Notes:
- Uses SQLite in working dir (default ./data.db, or env DB_PATH).
- Stores schedule, homework, completion. Safe to restart container.
- Admin-only actions are guarded by ADMINS list.
"""

import asyncio
import logging
import os
import re
import sqlite3
import json
import html
import cloudscraper
import base64
from datetime import datetime, timedelta, time, date
from typing import Dict, List, Optional, Tuple, Set

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, KeyboardButton,
                           ReplyKeyboardMarkup, Message)
from aiogram.enums import ParseMode
from aiogram.client.default import DefaultBotProperties

# ---------------------- Configuration ----------------------
logging.basicConfig(level=logging.INFO)
BOT_TOKEN = "8367394813:AAFiLrCAsfwAXbBiBu3tws8dopZNAQaktOM"
ADMINS_ENV = "5254665321"
DB_PATH = "./data.db"

# Schedule API Configuration
GROUP_ID = 'OTQ='
CURRENT_WEEK_ID = 'MTM1'  # Week 135: 20-25 жовтня 2025
NEXT_WEEK_ID = 'MTM2'      # Week 136: 27-31 жовтня 2025
SCHEDULE_CHECK_INTERVAL = 120  # 2 хвилини в секундах

# Fixed subject list (alphabetical)
SUBJECTS = [
    "Математика (алгебра)",
    "Англійська мова",
    "Архітектура ПК",
    "Біологія, екологія",
    "Вебдизайн",
    "Всесвітня історія",
    "Географія",
    "Математика (геометрія)",
    "Зарубіжна література",
    "Захист України",
    "Історія України",
    "Комп'ютерна графіка",
    "Українська література",
    "Українська мова",
    "Фізика і астрономія",
    "Фізична культура",
    "Хімія",
    "Економічна теорія",
    "Вступ до спеціальності",
]
SUBJECTS = sorted(SUBJECTS, key=lambda s: s.lower())

if not BOT_TOKEN:
    raise SystemExit("ENV BOT_TOKEN is required")

ADMIN_IDS: List[int] = []
if ADMINS_ENV:
    for part in ADMINS_ENV.split(','):
        part = part.strip()
        if part.isdigit():
            ADMIN_IDS.append(int(part))

# ---------------------- Database Helpers ----------------------

def get_db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH, check_same_thread=False)
    con.row_factory = sqlite3.Row
    return con

# Ensure schema exists
with get_db() as _con:
    try:
        sql_schema = open("create_tables.sql", "r", encoding="utf-8").read()
        _con.executescript(sql_schema)
    except FileNotFoundError:
        # allow running without schema file, but tables must exist
        pass

# ---------------------- Bot Setup ----------------------
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
storage = MemoryStorage()
dp = Dispatcher(storage=storage)
router = Router()

# ---------------------- Constants & Utilities ----------------------
WEEKDAY_UA = [
    "Понеділок", "Вівторок", "Середа", "Четвер", "П'ятниця", "Субота", "Неділя"
]
WEEKDAY_SHORT = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд"]
TIME_PATTERN = re.compile(r"(\d{2}:\d{2}\s*-\s*\d{2}:\d{2})")


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def normalize_subject(name: Optional[str]) -> str:
    """Map aliases/short names to canonical subjects used for homework linkage."""
    if not name:
        return ""
    raw = name.strip()
    key = raw.lower()
    alias_map = {
        "кг": "Комп'ютерна графіка",
        "комп'ютерна графіка": "Комп'ютерна графіка",
        "геометрія": "Математика (геометрія)",
        "математика (геометрія)": "Математика (геометрія)",
        "алгебра": "Математика (алгебра)",
        "математика (алгебра)": "Математика (алгебра)",
        "всесвітня історя": "Всесвітня історія",
        "громадянська освіта (економічна теорія)": "Економічна теорія",
        "громадянська освіта": "Економічна теорія",
    }
    return alias_map.get(key, raw)


def display_subject_for_add(canonical: str) -> str:
    """Return short/alias label for subject in the Add HW menu."""
    mapping = {
        "Математика (алгебра)": "Алгебра",
        "Математика (геометрія)": "Геометрія",
    }
    return mapping.get(canonical, canonical)


def format_date_str(s: Optional[str]) -> str:
    if not s:
        return "—"
    try:
        d = date.fromisoformat(s)
        return d.strftime("%d-%m-%Y")
    except Exception:
        return s


def extract_file_ids(stored: Optional[str]) -> Tuple[List[str], List[str]]:
    """Return (photo_ids, doc_ids) from stored file_id which can be a single
    tagged string like 'photo:ID' or a JSON array of such strings."""
    photos: List[str] = []
    docs: List[str] = []
    if not stored:
        return photos, docs
    try:
        if stored.strip().startswith('['):
            items = json.loads(stored)
            for it in items:
                if isinstance(it, str):
                    if it.startswith('photo:'):
                        photos.append(it.split(':', 1)[1])
                    elif it.startswith('doc:'):
                        docs.append(it.split(':', 1)[1])
            return photos, docs
    except Exception:
        pass
    # fallback single value
    if stored.startswith('photo:'):
        photos.append(stored.split(':', 1)[1])
    elif stored.startswith('doc:'):
        docs.append(stored.split(':', 1)[1])
    return photos, docs


def format_hw_quote(text: str) -> str:
    """Render homework text as a Telegram HTML blockquote box."""
    safe = html.escape(text or "")
    return f"<blockquote>{safe}</blockquote>"


def today_ua_index() -> int:
    return (datetime.now().weekday())  # Monday=0


def weekday_to_date(target_weekday: int, base: Optional[date] = None) -> date:
    if base is None:
        base = datetime.now().date()
    delta = (target_weekday - base.weekday()) % 7
    return base + timedelta(days=delta)


def parse_time_range(s: str) -> Optional[Tuple[time, time]]:
    m = TIME_PATTERN.search(s)
    if not m:
        return None
    try:
        start_s, end_s = [p.strip() for p in m.group(1).split('-')]
        hh1, mm1 = map(int, start_s.split(':'))
        hh2, mm2 = map(int, end_s.split(':'))
        return time(hh1, mm1), time(hh2, mm2)
    except Exception:
        return None


def find_next_occurrence(subject: str, now_dt: Optional[datetime] = None) -> Optional[date]:
    if now_dt is None:
        now_dt = datetime.now()
    with get_db() as con:
        cur = con.cursor()
        cur.execute(
            "SELECT weekday, time FROM schedule WHERE subject=?",
            (subject,),
        )
        candidates: List[Tuple[date, Optional[Tuple[time, time]]]] = []
        for row in cur.fetchall():
            w = int(row["weekday"]) if row["weekday"] is not None else 0
            dt = weekday_to_date(w, now_dt.date())
            tpair = parse_time_range(row["time"] or "")
            if dt == now_dt.date() and tpair is not None and tpair[0] < now_dt.time():
                dt = dt + timedelta(days=7)
            candidates.append((dt, tpair))
        if not candidates:
            return None
        candidates.sort(key=lambda x: (x[0], x[1][0] if x[1] else time(0,0)))
        return candidates[0][0]


def insert_homework(subject: str, text: str, file_id: Optional[str], created_by: int, assigned_date: Optional[date]) -> int:
    now = datetime.now().isoformat(timespec='seconds')
    with get_db() as con:
        cur = con.cursor()
        cur.execute(
            "INSERT INTO homework(subject, text, file_id, created_by, created_at, assigned_date) VALUES(?,?,?,?,?,?)",
            (subject, text, file_id, created_by, now, assigned_date.isoformat() if assigned_date else None),
        )
        con.commit()
        return cur.lastrowid


def update_homework(hw_id: int, *, text: Optional[str] = None, file_id: Optional[str] = None, assigned_date: Optional[date] = None):
    sets = []
    params: List = []
    if text is not None:
        sets.append("text=?")
        params.append(text)
    if file_id is not None:
        sets.append("file_id=?")
        params.append(file_id)
    if assigned_date is not None:
        sets.append("assigned_date=?")
        params.append(assigned_date.isoformat())
    sql = "UPDATE homework SET " + ",".join(sets) + " WHERE id=?"
    params.append(hw_id)
    with get_db() as con:
        con.execute(sql, tuple(params))
        con.commit()


def delete_homework(hw_id: int):
    """Delete homework and all related data including attachments (file_id) and completion records.
    Note: Files remain on Telegram servers - Bot API doesn't allow file deletion."""
    with get_db() as con:
        con.execute("DELETE FROM homework WHERE id=?", (hw_id,))
        con.execute("DELETE FROM completion WHERE hw_id=?", (hw_id,))
        con.commit()


def toggle_completion(hw_id: int, user_id: int, status: int):
    now = datetime.now().isoformat(timespec='seconds')
    with get_db() as con:
        cur = con.cursor()
        cur.execute(
            "INSERT INTO completion(hw_id, user_id, status, changed_at) VALUES(?,?,?,?)\n"
            "ON CONFLICT(hw_id, user_id) DO UPDATE SET status=excluded.status, changed_at=excluded.changed_at",
            (hw_id, user_id, status, now),
        )
        con.commit()


def get_completion_counts(hw_id: int) -> Tuple[int, int]:
    with get_db() as con:
        cur = con.cursor()
        cur.execute("SELECT COUNT(DISTINCT user_id) FROM completion WHERE hw_id=? AND status=1", (hw_id,))
        done = cur.fetchone()[0]
        cur.execute("SELECT COUNT(DISTINCT user_id) FROM completion WHERE hw_id=?", (hw_id,))
        total = cur.fetchone()[0]
        return done, total


def get_schedule_for_day(day_index: int) -> List[sqlite3.Row]:
    with get_db() as con:
        cur = con.cursor()
        cur.execute(
            "SELECT * FROM schedule WHERE weekday=? ORDER BY pair_index",
            (day_index,),
        )
        return cur.fetchall()


def get_hw_for_date(day_date: date) -> List[sqlite3.Row]:
    with get_db() as con:
        cur = con.cursor()
        cur.execute(
            "SELECT * FROM homework WHERE assigned_date=? ORDER BY id DESC",
            (day_date.isoformat(),),
        )
        return cur.fetchall()


def get_hw_for_subject_on_date(subject: str, day_date: date) -> List[sqlite3.Row]:
    with get_db() as con:
        cur = con.cursor()
        cur.execute(
            "SELECT * FROM homework WHERE subject=? AND (assigned_date IS NULL OR assigned_date=?) ORDER BY created_at DESC",
            (subject, day_date.isoformat()),
        )
        return cur.fetchall()


def get_uncompleted_for_user(user_id: int) -> List[sqlite3.Row]:
    with get_db() as con:
        cur = con.cursor()
        cur.execute(
            """
            SELECT h.*,
                   COALESCE((SELECT status FROM completion c WHERE c.hw_id=h.id AND c.user_id=?), 0) AS my_status
            FROM homework h
            WHERE COALESCE((SELECT status FROM completion c WHERE c.hw_id=h.id AND c.user_id=?), 0)=0
            ORDER BY COALESCE(h.assigned_date, ''), h.id DESC
            """,
            (user_id, user_id),
        )
        return cur.fetchall()


def get_all_homework_for_user(user_id: int) -> List[sqlite3.Row]:
    with get_db() as con:
        cur = con.cursor()
        cur.execute(
            """
            SELECT h.*,
                   COALESCE((SELECT status FROM completion c WHERE c.hw_id=h.id AND c.user_id=?), 0) AS my_status
            FROM homework h
            ORDER BY COALESCE(h.assigned_date, ''), h.id DESC
            """,
            (user_id,),
        )
        return cur.fetchall()


def get_subject_options() -> List[str]:
    """Get list of unique subjects from schedule"""
    with get_db() as con:
        cur = con.cursor()
        cur.execute("SELECT DISTINCT subject FROM schedule WHERE subject IS NOT NULL ORDER BY subject")
        subjects = [row[0] for row in cur.fetchall()]
    # normalize aliases to match canonical SUBJECTS for adding HW
    alias_map = {
        "кг": "Комп'ютерна графіка",
        "геометрія": "Математика (геометрія)",
        "алгебра": "Математика (алгебра)",
    }
    normalized = []
    for s in subjects:
        key = s.strip().lower()
        normalized.append(alias_map.get(key, s))
    # ensure canonical names included
    all_set = set(normalized) | set(SUBJECTS)
    return sorted(all_set, key=lambda x: x.lower())



def replace_week_schedule(rows: List[Dict]):
    """Replace all schedule entries with new ones"""
    with get_db() as con:
        # Clear existing schedule
        con.execute("DELETE FROM schedule")
        
        # Insert new entries
        for row in rows:
            con.execute(
                "INSERT INTO schedule(weekday, pair_index, subject, teacher, room, time, class_type) VALUES(?,?,?,?,?,?,?)",
                (row['weekday'], row['pair_index'], row['subject'], row['teacher'], row['room'], row['time'], row['class_type'])
            )
        
        con.commit()


# ---------------------- Schedule API & Auto-Update ----------------------

# Створюємо scraper для обходу Cloudflare
scraper = cloudscraper.create_scraper(
    browser={
        'browser': 'chrome',
        'platform': 'windows',
        'mobile': False
    }
)

def register_user(user_id: int, username: Optional[str] = None, 
                 first_name: Optional[str] = None, last_name: Optional[str] = None):
    """Register or update user in database"""
    now = datetime.now().isoformat(timespec='seconds')
    with get_db() as con:
        con.execute(
            """INSERT INTO users(user_id, username, first_name, last_name, registered_at, notifications_enabled)
               VALUES(?, ?, ?, ?, ?, 1)
               ON CONFLICT(user_id) DO UPDATE SET
               username=excluded.username,
               first_name=excluded.first_name,
               last_name=excluded.last_name""",
            (user_id, username, first_name, last_name, now)
        )
        con.commit()


def get_all_users_with_notifications() -> List[int]:
    """Get all user IDs with notifications enabled"""
    with get_db() as con:
        cur = con.cursor()
        cur.execute("SELECT user_id FROM users WHERE notifications_enabled=1")
        return [row[0] for row in cur.fetchall()]


async def fetch_schedule_from_api(week_id: str) -> Optional[Dict]:
    """Fetch schedule from API"""
    try:
        api_url = f'https://schedule.polytech.cv.ua/api/schedule/lessons?group={GROUP_ID}&week={week_id}'
        logging.info(f'🔄 Завантаження розкладу для тижня {week_id}...')
        
        # Виконуємо в executor, щоб не блокувати event loop
        loop = asyncio.get_event_loop()
        response = await loop.run_in_executor(
            None, 
            lambda: scraper.get(api_url, timeout=15)
        )
        
        if response.status_code == 200:
            data = response.json()
            logging.info(f'✅ Розклад завантажено успішно')
            return data
        else:
            logging.error(f'❌ Помилка API: статус {response.status_code}')
            return None
            
    except Exception as e:
        logging.error(f'❌ Помилка завантаження розкладу: {e}')
        return None


def convert_api_schedule_to_db_format(api_data: Dict) -> List[Dict]:
    """Convert API schedule format to database format"""
    if not api_data or 'data' not in api_data:
        return []
    
    def extract_time(datetime_str: str) -> str:
        """Extract time from datetime string like '27.09.2025 09:40'"""
        if not datetime_str:
            return ''
        # Формат: "DD.MM.YYYY HH:MM"
        parts = datetime_str.split(' ')
        if len(parts) >= 2:
            return parts[1]  # Повертаємо тільки час "HH:MM"
        return datetime_str
    
    rows = []
    for lesson in api_data['data']:
        day_of_week = lesson.get('dayOfWeek', 1)
        # API використовує 1-7 (Пн-Нд), а ми 0-6
        weekday = day_of_week - 1 if day_of_week > 0 else 0
        
        pair_index = lesson.get('number', 1)
        subject = normalize_subject(lesson.get('subject', ''))
        teacher = lesson.get('teacher', '')
        classroom = lesson.get('class', '')
        start_time_raw = lesson.get('start_time', '')
        end_time_raw = lesson.get('end_time', '')
        tag = lesson.get('tag', '')
        
        # Витягуємо тільки час без дати
        start_time = extract_time(start_time_raw)
        end_time = extract_time(end_time_raw)
        
        time_str = f"{start_time} - {end_time}" if start_time and end_time else start_time
        
        rows.append({
            'weekday': weekday,
            'pair_index': pair_index,
            'subject': subject,
            'teacher': teacher,
            'room': classroom,
            'time': time_str,
            'class_type': tag
        })
    
    return rows


def get_schedule_cache(week_id: str) -> Optional[str]:
    """Get cached schedule data"""
    with get_db() as con:
        cur = con.cursor()
        cur.execute("SELECT schedule_data FROM schedule_cache WHERE week_id=? ORDER BY id DESC LIMIT 1", (week_id,))
        row = cur.fetchone()
        return row[0] if row else None


def save_schedule_cache(week_id: str, schedule_data: str):
    """Save schedule data to cache"""
    now = datetime.now().isoformat(timespec='seconds')
    with get_db() as con:
        con.execute(
            "INSERT INTO schedule_cache(schedule_data, week_id, updated_at) VALUES(?,?,?)",
            (schedule_data, week_id, now)
        )
        con.commit()


def week_id_to_int(week_id: str) -> int:
    try:
        return int(base64.b64decode(week_id).decode())
    except Exception:
        return 0


def int_to_week_id(week_num: int) -> str:
    return base64.b64encode(str(week_num).encode()).decode()


def get_week_date_range_from_api_data(api_data: Dict) -> Optional[Tuple[date, date]]:
    """Extract min/max date in API data (if any)."""
    try:
        dates: List[date] = []
        for lesson in api_data.get('data', []):
            st = lesson.get('start_time')
            if st:
                d = st.split(' ')[0]
                dates.append(datetime.strptime(d, "%d.%m.%Y").date())
        if dates:
            return min(dates), max(dates)
        return None
    except Exception:
        return None


async def autodetect_week_ids() -> Optional[Tuple[str, str]]:
    """Auto-detect CURRENT_WEEK_ID and NEXT_WEEK_ID around the configured values.
    Strategy:
      1) Probe weeks in a window around current configured id (±6). If invalid, use a base.
      2) Pick the one whose date range contains today.
      3) NEXT = current + 1 (if available), else compute from number.
    Returns tuple (current_week_id, next_week_id) or None if failed.
    """
    today = datetime.now().date()

    base_num = week_id_to_int(CURRENT_WEEK_ID)
    if base_num <= 0:
        base_num = 130  # safe baseline

    probed: Dict[int, Tuple[date, date]] = {}

    # Probe a window of weeks around base
    for delta in range(-6, 9):
        num = base_num + delta
        if num <= 0:
            continue
        wid = int_to_week_id(num)
        data = await fetch_schedule_from_api(wid)
        if not data:
            continue
        rng = get_week_date_range_from_api_data(data)
        if rng:
            probed[num] = rng

    if not probed:
        return None

    # Select the week containing today
    current_num: Optional[int] = None
    for num, (dmin, dmax) in probed.items():
        if dmin <= today <= dmax:
            current_num = num
            break

    if current_num is None:
        # Fallback: choose the closest future week; otherwise the latest past week
        future = sorted([n for n, (dmin, dmax) in probed.items() if dmin >= today])
        if future:
            current_num = future[0]
        else:
            current_num = max(probed.keys())

    cur_id = int_to_week_id(current_num)
    next_id = int_to_week_id(current_num + 1)
    return cur_id, next_id

def compare_schedules(old_rows: List[Dict], new_rows: List[Dict]) -> Dict[str, List[Dict]]:
    """Compare two schedules and return changes grouped by day"""
    changes_by_day: Dict[int, List[Dict]] = {}
    
    # Створюємо ключі для порівняння
    def make_key(row: Dict) -> str:
        return f"{row['weekday']}_{row['pair_index']}"
    
    old_dict = {make_key(r): r for r in old_rows}
    new_dict = {make_key(r): r for r in new_rows}
    
    all_keys = set(old_dict.keys()) | set(new_dict.keys())
    
    for key in all_keys:
        old_lesson = old_dict.get(key)
        new_lesson = new_dict.get(key)
        
        if old_lesson != new_lesson:
            weekday = new_lesson['weekday'] if new_lesson else old_lesson['weekday']
            if weekday not in changes_by_day:
                changes_by_day[weekday] = []
            
            change_info = {
                'old': old_lesson,
                'new': new_lesson,
                'type': 'modified' if (old_lesson and new_lesson) else ('added' if new_lesson else 'removed')
            }
            changes_by_day[weekday].append(change_info)
    
    return changes_by_day


def format_schedule_changes(changes_by_day: Dict[int, List[Dict]]) -> str:
    """Format schedule changes for notification message"""
    if not changes_by_day:
        return ""
    
    days_names = ["Понеділок", "Вівторок", "Середа", "Четвер", "П'ятниця", "Субота", "Неділя"]
    
    message = "📝 <b>Зміни в розкладі:</b>\n\n"
    
    for weekday in sorted(changes_by_day.keys()):
        day_name = days_names[weekday] if weekday < 7 else f"День {weekday}"
        changes = changes_by_day[weekday]
        
        message += f"📅 <b>{day_name}</b>\n"
        
        for change in changes:
            change_type = change['type']
            old_lesson = change['old']
            new_lesson = change['new']
            
            if change_type == 'added':
                lesson = new_lesson
                message += f"  ➕ <b>{lesson['pair_index']} пара:</b> {lesson['subject']}\n"
                message += f"      👨‍🏫 {lesson['teacher']}\n"
                message += f"      🏢 {lesson['room']}\n"
                message += f"      🕐 {lesson['time']}\n"
            
            elif change_type == 'removed':
                lesson = old_lesson
                message += f"  ➖ <b>{lesson['pair_index']} пара:</b> {lesson['subject']} (скасовано)\n"
            
            elif change_type == 'modified':
                message += f"  🔄 <b>{new_lesson['pair_index']} пара:</b>\n"
                if old_lesson['subject'] != new_lesson['subject']:
                    message += f"      📚 {old_lesson['subject']} → {new_lesson['subject']}\n"
                if old_lesson['teacher'] != new_lesson['teacher']:
                    message += f"      👨‍🏫 {old_lesson['teacher']} → {new_lesson['teacher']}\n"
                if old_lesson['room'] != new_lesson['room']:
                    message += f"      🏢 {old_lesson['room']} → {new_lesson['room']}\n"
                if old_lesson['time'] != new_lesson['time']:
                    message += f"      🕐 {old_lesson['time']} → {new_lesson['time']}\n"
        
        message += "\n"
    
    return message


async def broadcast_message(message: str):
    """Send message to all users with notifications enabled"""
    users = get_all_users_with_notifications()
    success_count = 0
    fail_count = 0
    
    for user_id in users:
        try:
            await bot.send_message(user_id, message)
            success_count += 1
            await asyncio.sleep(0.05)  # Невелика затримка для уникнення flood
        except Exception as e:
            logging.warning(f"Не вдалося відправити повідомлення користувачу {user_id}: {e}")
            fail_count += 1
    
    logging.info(f"Розіслано повідомлень: {success_count}, помилок: {fail_count}")


async def check_and_update_schedule():
    """Check for schedule updates and notify users"""
    try:
        # Поточні ідентифікатори тижнів (mutable globals)
        global CURRENT_WEEK_ID, NEXT_WEEK_ID

        # Перевіряємо поточний тиждень
        current_schedule_data = await fetch_schedule_from_api(CURRENT_WEEK_ID)
        
        if current_schedule_data:
            current_cache = get_schedule_cache(CURRENT_WEEK_ID)
            new_schedule_json = json.dumps(current_schedule_data, sort_keys=True)
            
            if current_cache != new_schedule_json:
                # Є зміни в поточному тижні
                new_rows = convert_api_schedule_to_db_format(current_schedule_data)
                # Спочатку зберігаємо кеш, потім шлемо повідомлення (щоб уникнути дублю при збоях)
                save_schedule_cache(CURRENT_WEEK_ID, new_schedule_json)

                if current_cache:
                    # Порівнюємо зі старим розкладом
                    old_data = json.loads(current_cache)
                    old_rows = convert_api_schedule_to_db_format(old_data)
                    changes = compare_schedules(old_rows, new_rows)
                    
                    if changes:
                        # Відправляємо повідомлення про зміни
                        changes_msg = format_schedule_changes(changes)
                        await broadcast_message(f"⚠️ <b>Оновлено розклад на поточний тиждень!</b>\n\n{changes_msg}")
                        logging.info("Виявлено зміни в поточному розкладі")
                else:
                    # Новий розклад (перший раз)
                    await broadcast_message("📋 <b>З'явився розклад на поточний тиждень!</b>")
                    logging.info("Новий розклад збережено")

                # Оновлюємо БД
                replace_week_schedule(new_rows)
        
        # Перевіряємо наступний тиждень
        next_schedule_data = await fetch_schedule_from_api(NEXT_WEEK_ID)
        
        if next_schedule_data:
            next_cache = get_schedule_cache(NEXT_WEEK_ID)
            new_schedule_json = json.dumps(next_schedule_data, sort_keys=True)
            
            if not next_cache:
                # Новий розклад на наступний тиждень
                save_schedule_cache(NEXT_WEEK_ID, new_schedule_json)
                await broadcast_message("📅 <b>З'явився розклад на наступний тиждень!</b>")
                logging.info("Новий розклад на наступний тиждень")
            elif next_cache != new_schedule_json:
                # Є зміни в наступному тижні
                old_data = json.loads(next_cache)
                old_rows = convert_api_schedule_to_db_format(old_data)
                new_rows = convert_api_schedule_to_db_format(next_schedule_data)
                changes = compare_schedules(old_rows, new_rows)
                
                if changes:
                    changes_msg = format_schedule_changes(changes)
                    await broadcast_message(f"⚠️ <b>Оновлено розклад на наступний тиждень!</b>\n\n{changes_msg}")
                    save_schedule_cache(NEXT_WEEK_ID, new_schedule_json)
                    logging.info("Виявлено зміни в розкладі наступного тижня")

        # Автоматичне переключення тижнів (ролловер):
        # Якщо сьогоднішня дата пізніше за останню дату поточного тижня — зсуваємо вікно тижнів вперед
        if current_schedule_data:
            try:
                dates = []
                for lesson in current_schedule_data.get('data', []):
                    st = lesson.get('start_time')
                    if st:
                        d = st.split(' ')[0]
                        dates.append(datetime.strptime(d, "%d.%m.%Y").date())
                if dates:
                    last_day = max(dates)
                    today = datetime.now().date()
                    if today > last_day:
                        cur_num = week_id_to_int(CURRENT_WEEK_ID)
                        nxt_num = week_id_to_int(NEXT_WEEK_ID)
                        # Якщо NEXT не одразу після CURRENT, коригуємо
                        if nxt_num != cur_num + 1:
                            nxt_num = cur_num + 1
                        # Зсуваємо
                        CURRENT_WEEK_ID = int_to_week_id(nxt_num)
                        NEXT_WEEK_ID = int_to_week_id(nxt_num + 1)
                        logging.info(f"Автооновлено тижні: CURRENT={CURRENT_WEEK_ID}, NEXT={NEXT_WEEK_ID}")
            except Exception as e:
                logging.warning(f"Не вдалося виконати ролловер тижнів: {e}")
    
    except Exception as e:
        logging.error(f"Помилка перевірки розкладу: {e}")


async def schedule_checker_task():
    """Background task to check schedule every 2 minutes"""
    await asyncio.sleep(10)  # Почекати 10 секунд після запуску
    
    while True:
        try:
            await check_and_update_schedule()
        except Exception as e:
            logging.error(f"Помилка в schedule_checker_task: {e}")
        
        await asyncio.sleep(SCHEDULE_CHECK_INTERVAL)


# ---------------------- Keyboard Builders ----------------------

def build_main_menu(is_admin_user: bool) -> ReplyKeyboardMarkup:
    keyboard = [
        [KeyboardButton(text="📅 Розклад і ДЗ"), KeyboardButton(text="📚 Всі ДЗ")],
        [KeyboardButton(text="🔎 Всі невиконані"), KeyboardButton(text="👤 Мій статус")]
    ]
    if is_admin_user:
        keyboard.append([KeyboardButton(text="➕ Додати ДЗ")])
    return ReplyKeyboardMarkup(keyboard=keyboard, resize_keyboard=True)


def kb_subjects_filtered(query: str = "") -> InlineKeyboardMarkup:
    q = (query or "").strip().lower()
    items = [s for s in SUBJECTS if q in s.lower()] if q else SUBJECTS[:]
    keyboard = []
    # Add cancel button first
    keyboard.append([InlineKeyboardButton(text="❌ Скасувати", callback_data="cancel_add")])
    for s in items[:100]:
        keyboard.append([InlineKeyboardButton(text=display_subject_for_add(s), callback_data=f"subj:{s}")])
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def kb_notifications_toggle(enabled: bool) -> InlineKeyboardMarkup:
    keyboard = [
        [
            InlineKeyboardButton(text=("✅ Сповіщення УВІМКНЕНО" if enabled else "⚪ Увімкнути сповіщення"), callback_data="notif:on"),
        ],
        [
            InlineKeyboardButton(text=("⚪ Вимкнути сповіщення" if enabled else "✅ Сповіщення ВИМКНЕНО"), callback_data="notif:off"),
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def set_notifications(user_id: int, enabled: bool, username: Optional[str] = None, first_name: Optional[str] = None, last_name: Optional[str] = None):
    now = datetime.now().isoformat(timespec='seconds')
    with get_db() as con:
        con.execute(
            """
            INSERT INTO users(user_id, username, first_name, last_name, registered_at, notifications_enabled)
            VALUES(?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
              username=excluded.username,
              first_name=excluded.first_name,
              last_name=excluded.last_name,
              notifications_enabled=excluded.notifications_enabled
            """,
            (user_id, username, first_name, last_name, now, 1 if enabled else 0)
        )
        con.commit()

def kb_attach_choice() -> InlineKeyboardMarkup:
    keyboard = [
        [InlineKeyboardButton(text="🔜 Наступна пара цього предмету", callback_data="attach:next")],
        [InlineKeyboardButton(text="📅 Вибрати дату/пару", callback_data="attach:pick")]
    ]
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def kb_weekday_choice(week_offset: int = 0) -> InlineKeyboardMarkup:
    """Create weekday selection keyboard with dates"""
    keyboard = []

    # Calculate start of week (Monday)
    today = datetime.now().date()
    start_of_week = today - timedelta(days=today.weekday()) + timedelta(weeks=week_offset)

    # Add weekday buttons in rows of 2 (Mon-Sat)
    for i in range(0, 6, 2):
        row = []
        for j in range(2):
            idx = i + j
            if idx < 6:
                day_date = start_of_week + timedelta(days=idx)
                day_name = WEEKDAY_UA[idx]
                date_str = day_date.strftime("%d-%m-%Y")
                row.append(
                    InlineKeyboardButton(
                        text=f"{day_name} ({date_str})",
                        callback_data=f"weekday:{idx}:{week_offset}"
                    )
                )
        if row:
            keyboard.append(row)

    # Week navigation row: previous left, next right
    nav_row = [
        InlineKeyboardButton(text="⬅️ Попередній тиждень", callback_data=f"prev_week:{week_offset - 1}"),
        InlineKeyboardButton(text="➡️ Наступний тиждень", callback_data=f"next_week:{week_offset + 1}")
    ]
    keyboard.append(nav_row)

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def kb_specific_picker(subject: str) -> InlineKeyboardMarkup:
    # list all unique schedule entries for this subject (avoid duplicates from multiple weeks)
    keyboard = []
    with get_db() as con:
        cur = con.cursor()
        cur.execute(
            "SELECT DISTINCT weekday, pair_index FROM schedule WHERE subject=? ORDER BY weekday, pair_index",
            (subject,),
        )
        seen = set()
        for r in cur.fetchall():
            w = r["weekday"]
            p = r["pair_index"]
            key = (w, p)
            if key in seen:
                continue
            seen.add(key)
            
            # Calculate dates for both current and next week
            today = datetime.now().date()
            current_week_start = today - timedelta(days=today.weekday())
            
            dates = []
            # Check current week
            current_date = current_week_start + timedelta(days=w)
            if current_date >= today:
                dates.append(current_date)
            # Check next week
            next_date = current_week_start + timedelta(days=w, weeks=1)
            dates.append(next_date)
            
            # Show both dates as separate buttons
            for dt in dates:
                date_str = dt.strftime("%d-%m-%Y")
                keyboard.append([InlineKeyboardButton(text=f"{WEEKDAY_SHORT[w]} {p}п {date_str}", callback_data=f"pick:{w}:{p}:{dt.isoformat()}")])
    
    keyboard.append([InlineKeyboardButton(text="↩️ Назад", callback_data="pick:back")])
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def kb_hw_actions(hw_id: int, user_id: int, is_admin_user: bool) -> InlineKeyboardMarkup:
    keyboard = []
    # my status
    with get_db() as con:
        cur = con.cursor()
        cur.execute("SELECT status FROM completion WHERE hw_id=? AND user_id=?", (hw_id, user_id))
        row = cur.fetchone()
    done = bool(row and row[0] == 1)
    if done:
        keyboard.append([InlineKeyboardButton(text="↩️ Зняти відмітку", callback_data=f"todo:{hw_id}:0")])
    else:
        keyboard.append([InlineKeyboardButton(text="✅ Відмітити як виконано", callback_data=f"todo:{hw_id}:1")])
    
    # Admin-only controls
    if is_admin_user:
        admin_buttons = [
            InlineKeyboardButton(text="ℹ️ Подробиці", callback_data=f"info:{hw_id}"),
            InlineKeyboardButton(text="✏️ Редагувати", callback_data=f"edit:{hw_id}"),
            InlineKeyboardButton(text="🗑 Видалити", callback_data=f"del:{hw_id}")
        ]
        keyboard.append(admin_buttons)
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


# ---------------------- States ----------------------
class AddHW(StatesGroup):
    choosing_subject = State()
    choosing_attach = State()
    choosing_specific = State()
    entering_text = State()
    waiting_photo = State()


class EditHW(StatesGroup):
    selecting_field = State()
    editing_text = State()
    editing_photo = State()
    reassigning = State()


# ---------------------- Command Handlers ----------------------
@router.message(Command("start", "help"))
async def cmd_start(message: Message):
    # Реєструємо користувача для отримання сповіщень
    register_user(
        message.from_user.id,
        message.from_user.username,
        message.from_user.first_name,
        message.from_user.last_name
    )
    
    is_adm = is_admin(message.from_user.id)
    menu = build_main_menu(is_adm)
    await message.answer(
        "Вітаю! Це електронний щоденник. Оберіть дію з меню нижче.\n\n"
        "🔔 Ти будеш отримувати сповіщення про зміни в розкладі.",
        reply_markup=menu,
    )



# ---------------------- Schedule & Homework Views ----------------------
async def render_schedule_with_hw(chat_id: int, which: str):
    which_l = which.lower().strip()
    
    # Handle weekday format from inline buttons
    if which.startswith("weekday:"):
        parts = which.split(":")
        day_idx = int(parts[1])
        day_date = date.fromisoformat(parts[2])
    else:
        # Default to today if format unclear
        day_idx = today_ua_index()
        day_date = datetime.now().date()

    sched = get_schedule_for_day(day_idx)
    if not sched:
        await bot.send_message(chat_id, f"{WEEKDAY_UA[day_idx]} — розклад відсутній.")
        return

    lines = [f"<b>{WEEKDAY_UA[day_idx]} — {day_date.strftime('%d-%m-%Y')}</b>"]
    photo_ids: List[str] = []
    doc_ids: List[str] = []
    for r in sched:
        subj = normalize_subject(r["subject"] or "")
        hw_rows = get_hw_for_subject_on_date(subj, day_date)
        lines.append(f"\n<b>{r['pair_index']} пара</b> — <b>{subj}</b>")
        
        # Enhanced display with all details (each on its own line)
        if r["teacher"]:
            lines.append(f"  👨‍🏫 {r['teacher']}")
        if r["room"]:
            lines.append(f"  🏢 {r['room']}")
        if r["time"]:
            lines.append(f"  🕐 {r['time']}")
        if r["class_type"]:
            lines.append(f"  📚 {r['class_type']}")
        
        # homework attached (collect files to send after the text message)
        for h in hw_rows:
            lines.append(f"  📝 ДЗ:")
            lines.append(format_hw_quote(h['text']))
            pids, dids = extract_file_ids(h["file_id"]) 
            photo_ids.extend(pids)
            doc_ids.extend(dids)

    await bot.send_message(chat_id, "\n".join(lines))

    for pid in photo_ids[:10]:
        try:
            await bot.send_photo(chat_id, pid)
        except Exception:
            pass
    for did in doc_ids[:5]:
        try:
            await bot.send_document(chat_id, did)
        except Exception:
            pass


@router.message(Command("showschedule"))
async def cmd_showschedule(message: Message):
    args = message.text.split()[1:] if len(message.text.split()) > 1 else []
    arg = (args[0] if args else "сьогодні").strip().lower()
    await render_schedule_with_hw(message.chat.id, arg)


@router.message(F.text == "📅 Розклад і ДЗ")
async def menu_schedule(message: Message, state: FSMContext):
    # If in AddHW state, cancel it first
    if await state.get_state() == AddHW.choosing_subject:
        await state.clear()
    await message.answer("Оберіть день тижня:", reply_markup=kb_weekday_choice())


# ---------------------- Homework Lists & Toggling ----------------------
async def render_hw_list(chat_id: int, day: Optional[str] = None, user_id: Optional[int] = None):
    rows: List[sqlite3.Row] = []
    title = ""
    if day == "today":
        title = "ДЗ на сьогодні"
        rows = get_hw_for_date(datetime.now().date())
    elif day == "tomorrow":
        title = "ДЗ на завтра"
        base = datetime.now().date() + timedelta(days=1)
        rows = get_hw_for_date(base)
    elif day == "all":
        # all homework for user
        title = "Всі ДЗ"
        if user_id is None:
            rows = []
        else:
            rows = get_all_homework_for_user(user_id)
    else:
        # uncompleted for user
        title = "Всі невиконані"
        if user_id is None:
            rows = []
        else:
            rows = get_uncompleted_for_user(user_id)

    if not rows:
        await bot.send_message(chat_id, f"{title}: нічого не знайдено.")
        return

    lines = [f"<b>{title}</b>"]
    photo_ids: List[str] = []
    doc_ids: List[str] = []
    for h in rows:
        hw_id = h["id"]
        dt = format_date_str(h["assigned_date"])
        kb = kb_hw_actions(hw_id, user_id or 0, is_admin(user_id or 0))
        await bot.send_message(chat_id, f"\n<b>{h['subject']}</b> ({dt})\n📝 ДЗ:\n{format_hw_quote(h['text'])}", reply_markup=kb)
        pids, dids = extract_file_ids(h["file_id"]) 
        for pid in pids[:10]:
            try:
                await bot.send_photo(chat_id, pid)
            except Exception:
                pass
        for did in dids[:5]:
            try:
                await bot.send_document(chat_id, did)
            except Exception:
                pass

    for pid in photo_ids[:10]:
        try:
            await bot.send_photo(chat_id, pid)
        except Exception:
            pass
    for did in doc_ids[:5]:
        try:
            await bot.send_document(chat_id, did)
        except Exception:
            pass


@router.message(F.text.in_(["🔎 Всі невиконані", "📚 Всі ДЗ"]))
async def menu_hw(message: Message, state: FSMContext):
    # If in AddHW state, cancel it first
    if await state.get_state() == AddHW.choosing_subject:
        await state.clear()
    
    if message.text == "📚 Всі ДЗ":
        await render_hw_list(message.chat.id, day="all", user_id=message.from_user.id)
    else:
        await render_hw_list(message.chat.id, day=None, user_id=message.from_user.id)


@router.callback_query(F.data.startswith("weekday:"))
async def cb_weekday_selected(call: CallbackQuery):
    parts = call.data.split(":")
    weekday = int(parts[1])
    week_offset = int(parts[2])
    
    # Calculate the actual date
    today = datetime.now().date()
    start_of_week = today - timedelta(days=today.weekday()) + timedelta(weeks=week_offset)
    day_date = start_of_week + timedelta(days=weekday)
    
    # Load schedule for the selected week into DB
    if week_offset == 0:
        # Current week - load from CURRENT_WEEK_ID
        schedule_data = await fetch_schedule_from_api(CURRENT_WEEK_ID)
    elif week_offset == 1:
        # Next week - load from NEXT_WEEK_ID
        schedule_data = await fetch_schedule_from_api(NEXT_WEEK_ID)
    elif week_offset == -1:
        # Previous week - try CURRENT-1
        prev_week_num = week_id_to_int(CURRENT_WEEK_ID) - 1
        prev_week_id = int_to_week_id(prev_week_num)
        schedule_data = await fetch_schedule_from_api(prev_week_id)
    else:
        # Other weeks - calculate dynamically
        base_week_num = week_id_to_int(CURRENT_WEEK_ID)
        target_week_num = base_week_num + week_offset
        target_week_id = int_to_week_id(target_week_num)
        schedule_data = await fetch_schedule_from_api(target_week_id)
    
    if schedule_data:
        rows = convert_api_schedule_to_db_format(schedule_data)
        replace_week_schedule(rows)
    
    await render_schedule_with_hw(call.message.chat.id, f"weekday:{weekday}:{day_date.isoformat()}")
    await call.answer()


@router.callback_query(F.data.startswith("next_week:"))
async def cb_next_week(call: CallbackQuery):
    week_offset = int(call.data.split(":")[1])
    await call.message.edit_text("Оберіть день тижня:", reply_markup=kb_weekday_choice(week_offset))
    await call.answer()


@router.callback_query(F.data.startswith("prev_week:"))
async def cb_prev_week(call: CallbackQuery):
    week_offset = int(call.data.split(":")[1])
    await call.message.edit_text("Оберіть день тижня:", reply_markup=kb_weekday_choice(week_offset))
    await call.answer()


@router.callback_query(F.data.startswith("todo:"))
async def cb_toggle_done(call: CallbackQuery):
    _, hw_id_s, status_s = call.data.split(":", 2)
    hw_id = int(hw_id_s); status = int(status_s)
    toggle_completion(hw_id, call.from_user.id, status)
    done, total = get_completion_counts(hw_id)
    if status == 1:
        await call.answer(f"Ти позначив як виконане — {done}/{total} студентів", show_alert=False)
    else:
        await call.answer(f"Відмітку знято — {done}/{total} студентів", show_alert=False)


@router.callback_query(F.data.startswith("info:"))
async def cb_info(call: CallbackQuery):
    hw_id = int(call.data.split(":",1)[1])
    with get_db() as con:
        cur = con.cursor()
        cur.execute("SELECT created_by, created_at FROM homework WHERE id=?", (hw_id,))
        row = cur.fetchone()
    if row:
        if is_admin(call.from_user.id):
            # Show full info for admins
            await call.answer(f"Створив: {row['created_by']} | {row['created_at']}", show_alert=True)
        else:
            # Show only creation time for regular users
            await call.answer(f"Створено: {row['created_at']}", show_alert=True)
    else:
        await call.answer("Немає даних", show_alert=True)


@router.callback_query(F.data.startswith("del:"))
async def cb_delete_hw(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return await call.answer("Доступ заборонено", show_alert=True)
    hw_id = int(call.data.split(":",1)[1])
    delete_homework(hw_id)
    await call.message.edit_text("Видалено")
    await call.answer()


# ---------------------- Add Homework Flow ----------------------
@router.message(Command("add"))
async def start_add_hw(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return await message.answer("Доступ заборонено")
    await message.answer("Оберіть предмет зі списку нижче:", reply_markup=kb_subjects_filtered())
    await state.set_state(AddHW.choosing_subject)


@router.message(F.text == "➕ Додати ДЗ")
async def menu_add_hw(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return await message.answer("Доступ заборонено")
    await message.answer("Оберіть предмет зі списку нижче:", reply_markup=kb_subjects_filtered())
    await state.set_state(AddHW.choosing_subject)


@router.message(StateFilter(AddHW.choosing_subject), F.content_type == "text")
async def add_subject_filter(message: Message, state: FSMContext):
    # If user sends text instead of clicking subject button, show menu
    is_adm = is_admin(message.from_user.id)
    menu = build_main_menu(is_adm)
    await message.answer("Будь ласка, оберіть предмет з кнопок нижче або використайте меню:", reply_markup=menu)


@router.callback_query(F.data.startswith("subj:"), StateFilter(AddHW.choosing_subject))
async def cb_pick_subject(call: CallbackQuery, state: FSMContext):
    subject = call.data.split(":",1)[1]
    await state.update_data(subject=subject)
    
    # Add cancel button to attach choice
    base = kb_attach_choice()
    kb = InlineKeyboardMarkup(
        inline_keyboard=base.inline_keyboard + [[InlineKeyboardButton(text="❌ Скасувати", callback_data="cancel_add")]]
    )
    
    await call.message.edit_text(f"Предмет: <b>{subject}</b>\nПрив'язати до:", reply_markup=kb)
    await state.set_state(AddHW.choosing_attach)
    await call.answer()


@router.callback_query(F.data.startswith("attach:"), StateFilter(AddHW.choosing_attach))
async def cb_attach_choice(call: CallbackQuery, state: FSMContext):
    choice = call.data.split(":",1)[1]
    data = await state.get_data()
    subject = data.get("subject")
    if choice == "next":
        dt = find_next_occurrence(subject)
        await state.update_data(assigned_date=dt.isoformat() if dt else None)
        await call.message.edit_text(f"Дата: {dt.isoformat() if dt else '—'}\nНадішли текст ДЗ (можна кілька рядків):")
        await state.set_state(AddHW.entering_text)
    else:
        # Load both current and next week schedules to show all available dates
        current_data = await fetch_schedule_from_api(CURRENT_WEEK_ID)
        next_data = await fetch_schedule_from_api(NEXT_WEEK_ID)
        
        # Merge both weeks into DB
        all_rows = []
        if current_data:
            all_rows.extend(convert_api_schedule_to_db_format(current_data))
        if next_data:
            all_rows.extend(convert_api_schedule_to_db_format(next_data))
        
        if all_rows:
            replace_week_schedule(all_rows)
        
        base = kb_specific_picker(subject)
        kb = InlineKeyboardMarkup(
            inline_keyboard=base.inline_keyboard + [[InlineKeyboardButton(text="❌ Скасувати", callback_data="cancel_add")]]
        )
        await call.message.edit_text("Оберіть конкретну пару цього предмету:", reply_markup=kb)
        await state.set_state(AddHW.choosing_specific)
    await call.answer()


@router.callback_query(F.data.startswith("pick:"), StateFilter(AddHW.choosing_specific))
async def cb_pick_specific(call: CallbackQuery, state: FSMContext):
    parts = call.data.split(":")
    if parts[1] == "back":
        base = kb_attach_choice()
        kb = InlineKeyboardMarkup(
            inline_keyboard=base.inline_keyboard + [[InlineKeyboardButton(text="❌ Скасувати", callback_data="cancel_add")]]
        )
        await call.message.edit_text("Прив'язати до:", reply_markup=kb)
        await state.set_state(AddHW.choosing_attach)
        return await call.answer()
    
    # Parse new format: pick:w:p:date
    w = int(parts[1])
    p = int(parts[2])
    dt = date.fromisoformat(parts[3]) if len(parts) > 3 else weekday_to_date(w)
    
    await state.update_data(assigned_date=dt.isoformat())
    await call.message.edit_text(f"Дата: {dt.isoformat()}\nНадішли текст ДЗ (можна кілька рядків):")
    await state.set_state(AddHW.entering_text)
    await call.answer()


@router.message(StateFilter(AddHW.entering_text), F.content_type == "text")
async def hw_enter_text(message: Message, state: FSMContext):
    await state.update_data(text=message.text)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📷/📄 Додати вкладення", callback_data="att:add")],
        [InlineKeyboardButton(text="⏭ Пропустити", callback_data="att:skip")],
        [InlineKeyboardButton(text="❌ Скасувати", callback_data="cancel_add")]
    ])
    await message.answer("Бажаєш додати вкладення (фото, PDF/DOC)?", reply_markup=kb)
    await state.set_state(AddHW.waiting_photo)


@router.callback_query(F.data.startswith("att:"), StateFilter(AddHW.waiting_photo))
async def cb_att_choice(call: CallbackQuery, state: FSMContext):
    if call.data.endswith("add"):
        # Multi-mode: allow adding multiple attachments
        await state.update_data(files=[])
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💾 Зберегти", callback_data="save_hw")],
            [InlineKeyboardButton(text="❌ Скасувати", callback_data="cancel_add")]
        ])
        await call.message.edit_text("Надішли фото або документи. Коли завершиш — натисни '💾 Зберегти'.", reply_markup=kb)
    else:
        # Skip attachments - stay in waiting_photo state
        await state.update_data(files=[])
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💾 Зберегти", callback_data="save_hw")],
            [InlineKeyboardButton(text="❌ Скасувати", callback_data="cancel_add")]
        ])
        await call.message.edit_text("Підтверди збереження ДЗ:", reply_markup=kb)
    await call.answer()


@router.message(F.content_type.in_(["photo", "document"]), StateFilter(AddHW.waiting_photo))
async def hw_attachment_received(message: Message, state: FSMContext):
    logging.info(f"Received attachment in AddHW.waiting_photo state: {message.content_type}")
    if message.photo:
        file_id = message.photo[-1].file_id
        stored = f"photo:{file_id}"
    elif message.document:
        file_id = message.document.file_id
        stored = f"doc:{file_id}"
    else:
        return
    
    # Always use multi-mode: accumulate files silently
    data = await state.get_data()
    files: List[str] = data.get("files") or []
    files.append(stored)
    await state.update_data(files=files)
    # No confirmation message - just accumulate silently


@router.callback_query(F.data == "save_hw", StateFilter(AddHW.waiting_photo))
async def cb_save_hw(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    subject = data.get("subject")
    text = data.get("text")
    # Use files list for multi-mode
    files_list = data.get("files")
    file_id = json.dumps(files_list) if files_list else None
    assigned_date = data.get("assigned_date")
    dt = date.fromisoformat(assigned_date) if assigned_date else None
    hw_id = insert_homework(subject, text, file_id, call.from_user.id, dt)
    
    files_count = len(files_list) if files_list else 0
    files_text = f" ({files_count} вкладень)" if files_count > 0 else ""
    await call.message.edit_text(f"✅ Збережено ДЗ #{hw_id} для предмету {subject}{files_text}")
    await state.clear()
    await call.answer()


@router.callback_query(F.data == "cancel_add")
async def cb_cancel_add(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.message.edit_text("❌ Додавання ДЗ скасовано")
    await call.answer()


@router.message(Command("cancel"))
async def hw_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Скасовано")


# ---------------------- Editing Homework (basic) ----------------------
@router.callback_query(F.data.startswith("edit:"))
async def cb_edit_hw(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return await call.answer("Доступ заборонено", show_alert=True)
    hw_id = int(call.data.split(":",1)[1])
    await state.update_data(editing_hw_id=hw_id)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📝 Текст", callback_data="e:text"), InlineKeyboardButton(text="📷 Фото", callback_data="e:photo")],
        [InlineKeyboardButton(text="📅 Дата", callback_data="e:date")]
    ])
    await call.message.answer("Що редагувати?", reply_markup=kb)
    await state.set_state(EditHW.selecting_field)
    await call.answer()


@router.callback_query(F.data.startswith("e:"), StateFilter(EditHW.selecting_field))
async def cb_edit_field(call: CallbackQuery, state: FSMContext):
    kind = call.data.split(":",1)[1]
    if kind == "text":
        await call.message.answer("Надішли новий текст ДЗ:")
        await state.set_state(EditHW.editing_text)
    elif kind == "photo":
        await call.message.answer("Надішли нове фото або напиши /remove_photo")
        await state.set_state(EditHW.editing_photo)
    else:
        # date reassignment
        data = await state.get_data()
        hw_id = data.get("editing_hw_id")
        with get_db() as con:
            cur = con.cursor()
            cur.execute("SELECT subject FROM homework WHERE id=?", (hw_id,))
            row = cur.fetchone()
        if not row:
            await call.message.answer("Не знайдено ДЗ")
            await state.clear(); return
        subj = row["subject"]
        await call.message.answer("Оберіть як прив'язати дату:", reply_markup=kb_attach_choice())
        await state.update_data(editing_subject=subj)
        await state.set_state(EditHW.reassigning)
    await call.answer()


@router.message(StateFilter(EditHW.editing_text), F.content_type == "text")
async def do_edit_text(message: Message, state: FSMContext):
    data = await state.get_data()
    hw_id = data.get("editing_hw_id")
    update_homework(hw_id, text=message.text)
    await message.answer("Оновлено текст")
    await state.clear()


@router.message(Command("remove_photo"), StateFilter(EditHW.editing_photo))
async def do_remove_photo(message: Message, state: FSMContext):
    data = await state.get_data()
    hw_id = data.get("editing_hw_id")
    update_homework(hw_id, file_id="")
    await message.answer("Фото видалено")
    await state.clear()


@router.message(StateFilter(EditHW.editing_photo), F.content_type == "photo")
async def do_edit_photo(message: Message, state: FSMContext):
    data = await state.get_data()
    hw_id = data.get("editing_hw_id")
    file_id = message.photo[-1].file_id
    update_homework(hw_id, file_id=file_id)
    await message.answer("Фото оновлено")
    await state.clear()


@router.callback_query(F.data.startswith("attach:"), StateFilter(EditHW.reassigning))
async def cb_edit_attach(call: CallbackQuery, state: FSMContext):
    choice = call.data.split(":",1)[1]
    data = await state.get_data()
    subj = data.get("editing_subject")
    if choice == "next":
        dt = find_next_occurrence(subj)
        if dt:
            update_homework(data.get("editing_hw_id"), assigned_date=dt)
            await call.message.answer(f"Нову дату встановлено: {dt.isoformat()}")
        else:
            await call.message.answer("Не знайдено наступної пари")
        await state.clear()
    else:
        await call.message.answer("Оберіть конкретну пару:", reply_markup=kb_specific_picker(subj))
        await call.answer()


@router.callback_query(F.data.startswith("pick:"), StateFilter(EditHW.reassigning))
async def cb_edit_pick(call: CallbackQuery, state: FSMContext):
    parts = call.data.split(":")
    if parts[1] == "back":
        await call.message.answer("Оберіть як прив'язати дату:", reply_markup=kb_attach_choice())
        return await call.answer()
    w = int(parts[1]); p = int(parts[2])
    dt = weekday_to_date(w)
    with get_db() as con:
        cur = con.cursor()
        cur.execute("SELECT time FROM schedule WHERE weekday=? AND pair_index=? LIMIT 1", (w,p))
        row = cur.fetchone()
    now_dt = datetime.now()
    if dt == now_dt.date() and row is not None:
        tr = parse_time_range(row["time"] or "")
        if tr and tr[0] < now_dt.time():
            dt = dt + timedelta(days=7)
    data = await state.get_data()
    update_homework(data.get("editing_hw_id"), assigned_date=dt)
    await call.message.answer(f"Нову дату встановлено: {dt.isoformat()}")
    await state.clear()
    await call.answer()


# ---------------------- Notifications & Manual Check ----------------------
@router.message(Command("notifications"))
async def toggle_notifications(message: Message):
    """Toggle notifications on/off"""
    user_id = message.from_user.id
    
    with get_db() as con:
        cur = con.cursor()
        cur.execute("SELECT notifications_enabled FROM users WHERE user_id=?", (user_id,))
        row = cur.fetchone()
        
        if row:
            current_status = row[0]
            new_status = 0 if current_status == 1 else 1
            con.execute("UPDATE users SET notifications_enabled=? WHERE user_id=?", (new_status, user_id))
            con.commit()
            
            if new_status == 1:
                await message.answer("🔔 Сповіщення про розклад <b>увімкнено</b>")
            else:
                await message.answer("🔕 Сповіщення про розклад <b>вимкнено</b>")
        else:
            # Користувач не зареєстрований, реєструємо
            register_user(user_id, message.from_user.username, 
                         message.from_user.first_name, message.from_user.last_name)
            await message.answer("🔔 Сповіщення про розклад <b>увімкнено</b>")


@router.message(Command("check_schedule"))
async def manual_schedule_check(message: Message):
    """Manually trigger schedule check (admin only)"""
    if not is_admin(message.from_user.id):
        return await message.answer("Доступ заборонено")
    
    await message.answer("🔄 Перевіряю розклад...")
    await check_and_update_schedule()
    await message.answer("✅ Перевірку завершено")


# ---------------------- Misc Buttons ----------------------
@router.message(F.text == "👤 Мій статус")
async def my_status(message: Message, state: FSMContext):
    # If in AddHW state, cancel it first
    if await state.get_state() == AddHW.choosing_subject:
        await state.clear()
    
    with get_db() as con:
        cur = con.cursor()
        # Count all homework assignments
        cur.execute("SELECT COUNT(*) FROM homework")
        total_hw = cur.fetchone()[0]
        
        # Count completed by user
        cur.execute(
            "SELECT COUNT(*) FROM completion WHERE user_id=? AND status=1",
            (message.from_user.id,)
        )
        done = cur.fetchone()[0]
        
        # Check notification status
        cur.execute("SELECT notifications_enabled FROM users WHERE user_id=?", (message.from_user.id,))
        notif_row = cur.fetchone()
        notif_status = "увімкнені" if (notif_row and notif_row[0] == 1) else "вимкнені"
    
    role_text = ""
    if is_admin(message.from_user.id):
        role_text = "\n👑 Роль: адмін"
    
    await message.answer(
        f"👤 <b>Твій профіль</b>\n\n"
        f"📊 Прогрес: {done}/{total_hw} виконаних ДЗ\n"
        f"🔔 Сповіщення: {notif_status}\n"
        f"{role_text}\n\n"
        f"Керування сповіщеннями нижче ⬇️",
        reply_markup=kb_notifications_toggle(enabled=(notif_row and notif_row[0] == 1))
    )


@router.callback_query(F.data.in_(["notif:on", "notif:off"]))
async def notif_toggle(call: CallbackQuery):
    enable = call.data.endswith(":on")
    
    # Check current state from DB
    with get_db() as con:
        cur = con.cursor()
        cur.execute("SELECT notifications_enabled FROM users WHERE user_id=?", (call.from_user.id,))
        row = cur.fetchone()
        current_enabled = bool(row and row[0] == 1)
    
    # Only update if state actually changes
    if current_enabled != enable:
        set_notifications(
            user_id=call.from_user.id,
            enabled=enable,
            username=call.from_user.username,
            first_name=call.from_user.first_name,
            last_name=call.from_user.last_name,
        )
        try:
            await call.message.edit_reply_markup(reply_markup=kb_notifications_toggle(enabled=enable))
        except Exception:
            pass  # Ignore if message unchanged
        status_text = "увімкнені" if enable else "вимкнені"
        await call.answer(f"Сповіщення {status_text}", show_alert=False)
    else:
        # Already in desired state
        await call.answer("Вже встановлено", show_alert=False)


# ---------------------- Fallback texts ----------------------
@router.message()
async def fallback_text(message: Message, state: FSMContext):
    # If in AddHW state, cancel it first
    if await state.get_state() == AddHW.choosing_subject:
        await state.clear()
    
    is_adm = is_admin(message.from_user.id)
    await message.answer("Оберіть дію з меню нижче.", reply_markup=build_main_menu(is_adm))


# ---------------------- Startup ----------------------
async def main():
    dp.include_router(router)
    # Гарантовано вимкнути webhook (уникає Conflict при переході з webhook на polling)
    try:
        await bot.delete_webhook(drop_pending_updates=True)
    except Exception as e:
        logging.debug(f"delete_webhook failed: {e}")

    # Автодетекція тижнів на старті
    try:
        detected = await autodetect_week_ids()
        if detected:
            global CURRENT_WEEK_ID, NEXT_WEEK_ID
            old_current = CURRENT_WEEK_ID
            CURRENT_WEEK_ID, NEXT_WEEK_ID = detected
            logging.info(f"Автодетектовано тижні на старті: CURRENT={CURRENT_WEEK_ID}, NEXT={NEXT_WEEK_ID}")
            
            # Force reload schedule into DB if week changed
            if old_current != CURRENT_WEEK_ID:
                logging.info("Тиждень змінився - завантажую актуальний розклад в БД...")
                current_data = await fetch_schedule_from_api(CURRENT_WEEK_ID)
                if current_data:
                    rows = convert_api_schedule_to_db_format(current_data)
                    replace_week_schedule(rows)
                    logging.info("✅ Розклад оновлено в БД")
    except Exception as e:
        logging.warning(f"Не вдалося автодетектувати тижні: {e}")

    # Запускаємо фоновий таск для перевірки розкладу
    asyncio.create_task(schedule_checker_task())
    logging.info("🔄 Запущено автоматичну перевірку розкладу (кожні 2 хвилини)")
    
    try:
        await dp.start_polling(bot, skip_updates=True)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.info("Бот зупинено користувачем")