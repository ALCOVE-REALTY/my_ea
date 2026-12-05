"""Small SQLite store in $DATA_DIR: which events were handled, short chat
history, per-sender rate counters, the poll cursor and the pause switch.

Turn on "Persistent storage" for the project in the Employee Deploy Platform so
this survives redeploys (it is then kept in /data and moves with the lease).
Without it the EA still works; it only forgets these after a redeploy.
"""
import json
import os
import sqlite3
import threading
import time

from . import config

_lock = threading.Lock()
_SCHEMA = """
CREATE TABLE IF NOT EXISTS seen_events (event_id TEXT PRIMARY KEY, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat TEXT NOT NULL, role TEXT NOT NULL, text TEXT NOT NULL, at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS history_chat ON history (chat, at);
CREATE TABLE IF NOT EXISTS asks (sender TEXT NOT NULL, at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS asks_sender ON asks (sender, at);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS answers (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, sender TEXT, question TEXT,
    answer TEXT, tools TEXT, seconds REAL, error TEXT);
"""


def _connect():
    os.makedirs(config.DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(config.DB_PATH, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init():
    with _lock, _connect() as c:
        c.executescript(_SCHEMA)


def _run(sql, args=(), fetch=False):
    with _lock:
        conn = _connect()
        try:
            cur = conn.execute(sql, args)
            rows = cur.fetchall() if fetch else None
            conn.commit()
            return rows if fetch else cur.rowcount
        finally:
            conn.close()


def claim_event(event_id):
    """True the first time an event id is seen; False for a retry/duplicate."""
    try:
        _run("INSERT INTO seen_events (event_id, at) VALUES (?, ?)", (event_id, time.time()))
        return True
    except sqlite3.IntegrityError:
        return False


def add_history(chat, role, text):
    _run("INSERT INTO history (chat, role, text, at) VALUES (?, ?, ?, ?)",
         (chat, role, text[:4000], time.time()))


def recent_history(chat):
    since = time.time() - config.EA_HISTORY_MINUTES * 60
    rows = _run("SELECT role, text FROM history WHERE chat = ? AND at >= ? ORDER BY id DESC LIMIT ?",
                (chat, since, config.EA_HISTORY_TURNS * 2), fetch=True)
    rows.reverse()
    # The conversation must start with the user and alternate.
    while rows and rows[0][0] != "user":
        rows.pop(0)
    return [{"role": r, "content": t} for r, t in rows]


def forget_chat(chat):
    _run("DELETE FROM history WHERE chat = ?", (chat,))


def note_ask_and_check(sender):
    """Record a question; False when the sender is over the hourly limit."""
    now = time.time()
    n = _run("SELECT COUNT(*) FROM asks WHERE sender = ? AND at >= ?",
             (sender, now - 3600), fetch=True)[0][0]
    if n >= config.EA_RATE_PER_HOUR:
        return False
    _run("INSERT INTO asks (sender, at) VALUES (?, ?)", (sender, now))
    return True


def get(key, default=None):
    rows = _run("SELECT v FROM kv WHERE k = ?", (key,), fetch=True)
    return json.loads(rows[0][0]) if rows else default


def put(key, value):
    _run("INSERT INTO kv (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
         (key, json.dumps(value)))


def log_answer(sender, question, answer, tools, seconds, error=None):
    _run("INSERT INTO answers (at, sender, question, answer, tools, seconds, error) "
         "VALUES (?, ?, ?, ?, ?, ?, ?)",
         (time.time(), sender, question[:2000], (answer or "")[:4000], json.dumps(tools),
          round(seconds, 2), error))


def recent_answers(limit=20):
    return _run("SELECT at, sender, question, answer, tools, seconds, error FROM answers "
                "ORDER BY id DESC LIMIT ?", (limit,), fetch=True)


def prune():
    week = time.time() - 7 * 86400
    _run("DELETE FROM seen_events WHERE at < ?", (week,))
    _run("DELETE FROM history WHERE at < ?", (time.time() - 86400,))
    _run("DELETE FROM asks WHERE at < ?", (time.time() - 7200,))
    _run("DELETE FROM answers WHERE at < ?", (time.time() - 30 * 86400,))
    _run("DELETE FROM kv WHERE v = 'null'")   # spent connect links / sign-ins
    _run("DELETE FROM kv WHERE k LIKE 'sent:%' AND CAST(v AS REAL) < ?", (time.time() - 3600,))
