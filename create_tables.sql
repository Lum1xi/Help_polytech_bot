-- SQLite schema for the Electronic Diary Telegram Bot
-- Run this once to initialize a fresh database file (e.g., data.db)
-- Compatible with SQLite 3

PRAGMA foreign_keys = ON;

-- 1) Weekly schedule
CREATE TABLE IF NOT EXISTS schedule (
  id INTEGER PRIMARY KEY,
  weekday INTEGER,         -- 0 = Monday .. 6 = Sunday
  pair_index INTEGER,      -- 1,2,3,4,...
  subject TEXT,
  teacher TEXT,
  room TEXT,
  time TEXT,               -- e.g. "08:30-09:50"
  class_type TEXT          -- e.g. "Лек", "Прак", "Лаб", "КГ"
);

CREATE INDEX IF NOT EXISTS idx_schedule_weekday_pair ON schedule(weekday, pair_index);
CREATE INDEX IF NOT EXISTS idx_schedule_subject ON schedule(subject);

-- 2) Homework assignments
CREATE TABLE IF NOT EXISTS homework (
  id INTEGER PRIMARY KEY,
  subject TEXT,            -- must match schedule.subject (not enforced to allow flexible data)
  text TEXT,
  file_id TEXT,            -- Telegram file_id for photo (nullable)
  created_by INTEGER,      -- admin id
  created_at TEXT,         -- ISO timestamp
  assigned_date TEXT       -- YYYY-MM-DD date (nullable)
);

CREATE INDEX IF NOT EXISTS idx_homework_subject ON homework(subject);
CREATE INDEX IF NOT EXISTS idx_homework_assigned_date ON homework(assigned_date);

-- 3) Completion status per user per homework
CREATE TABLE IF NOT EXISTS completion (
  hw_id INTEGER,
  user_id INTEGER,
  status INTEGER,          -- 0 not done, 1 done
  changed_at TEXT,
  PRIMARY KEY(hw_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_completion_hw ON completion(hw_id);
CREATE INDEX IF NOT EXISTS idx_completion_user ON completion(user_id);

-- 4) Users table for notifications
CREATE TABLE IF NOT EXISTS users (
  user_id INTEGER PRIMARY KEY,
  username TEXT,
  first_name TEXT,
  last_name TEXT,
  registered_at TEXT,
  notifications_enabled INTEGER DEFAULT 1  -- 1 = enabled, 0 = disabled
);

CREATE INDEX IF NOT EXISTS idx_users_notifications ON users(notifications_enabled);

-- 5) Schedule cache for change detection
CREATE TABLE IF NOT EXISTS schedule_cache (
  id INTEGER PRIMARY KEY,
  schedule_data TEXT,  -- JSON snapshot of schedule
  week_id TEXT,
  updated_at TEXT
);
