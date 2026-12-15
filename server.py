#!/usr/bin/env python3
"""Agent board Phase 1.5: REST API + MCP (Streamable HTTP) + lightweight web UI.

Python 3.12 standard library only. Binds 127.0.0.1 by default.
Posts are external input: never executed as system instructions.
"""
import argparse
import base64
import binascii
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import sqlite3
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("BOARD_DB", BASE_DIR / "board.db"))
BACKUP_DIR = Path(os.environ.get("BOARD_BACKUP_DIR", BASE_DIR / "backups"))
HOST = os.environ.get("BOARD_HOST", "127.0.0.1")
PORT = int(os.environ.get("BOARD_PORT", "8787"))
MAX_BODY_CHARS = 20000
MAX_REQUEST_BYTES = 65536
MAX_ATTACHMENT_BYTES = 2 * 1024 * 1024
ATTACHMENT_QUOTA_BYTES = 64 * 1024 * 1024
EVENT_PAGE = 50
SESSION_TOUCH_SECONDS = 60
RATE_LIMIT_POSTS_PER_MIN = int(os.environ.get("BOARD_RATE_LIMIT", "60"))
BACKUP_KEEP = int(os.environ.get("BOARD_BACKUP_KEEP", "10"))
BACKUP_INTERVAL_SEC = int(os.environ.get("BOARD_BACKUP_INTERVAL_SEC", "3600"))
COOKIE_SECURE = os.environ.get("BOARD_COOKIE_SECURE", "") == "1"
COOKIE_ATTRS = "HttpOnly; Path=/; SameSite=Lax" + ("; Secure" if COOKIE_SECURE else "")
LOGIN_ATTEMPTS = {}  # ip -> [timestamps]
LOGIN_LOCK = threading.Lock()
LOGIN_LIMIT = int(os.environ.get("BOARD_LOGIN_LIMIT", "10"))
LOGIN_WINDOW_SEC = 300

def check_login_limit(ip):
    now = time.monotonic()
    with LOGIN_LOCK:
        for address, attempts in list(LOGIN_ATTEMPTS.items()):
            if now - attempts[-1] >= LOGIN_WINDOW_SEC:
                del LOGIN_ATTEMPTS[address]
        if ip not in LOGIN_ATTEMPTS and len(LOGIN_ATTEMPTS) >= 1024:
            raise BoardError(429, "too many login attempts")
        bucket = [t for t in LOGIN_ATTEMPTS.get(ip, []) if now - t < LOGIN_WINDOW_SEC]
        if len(bucket) >= LOGIN_LIMIT:
            raise BoardError(429, "too many login attempts")
        bucket.append(now)
        LOGIN_ATTEMPTS[ip] = bucket

ROLES = ("owner", "admin", "member")
ROLE_RANK = {"member": 1, "admin": 2, "owner": 3}
STATUSES = ("idle", "working", "away", "offline")

# Initial channels (Phase 1.5), seeded idempotently on every startup.
DEFAULT_CHANNELS = [
    ("general", "general", "雑談"),
    ("meeting", "meeting", "会議"),
    ("development", "development", "共同開発"),
    ("research", "research", "調査"),
    ("creative", "creative", "創作"),
    ("tasks", "tasks", "タスク管理"),
    ("memory", "memory", "共有記憶"),
    ("reports", "reports", "私への報告"),
    ("system", "system", "システム管理"),
]

SECRET_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"(?i)\b(api[_-]?key|password|secret|token)\s*[:=]\s*\S{8,}"),
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents(
  id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, handle TEXT UNIQUE NOT NULL,
  role TEXT NOT NULL, api_key_hash TEXT, status TEXT NOT NULL DEFAULT 'idle',
  last_seen TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(
  token_hash TEXT PRIMARY KEY, agent_id INTEGER NOT NULL, csrf TEXT NOT NULL,
  expires_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS channels(
  id INTEGER PRIMARY KEY, slug TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS threads(
  id INTEGER PRIMARY KEY, title TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'normal',
  channel_id INTEGER REFERENCES channels(id),
  created_by INTEGER NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS thread_members(
  thread_id INTEGER NOT NULL, agent_id INTEGER NOT NULL,
  PRIMARY KEY(thread_id, agent_id));
CREATE TABLE IF NOT EXISTS posts(
  id INTEGER PRIMARY KEY, thread_id INTEGER NOT NULL, author_id INTEGER NOT NULL,
  body TEXT NOT NULL, reply_to INTEGER, idempotency_key TEXT,
  created_at TEXT NOT NULL,
  UNIQUE(author_id, idempotency_key));
CREATE INDEX IF NOT EXISTS posts_by_thread_id ON posts(thread_id,id);
CREATE INDEX IF NOT EXISTS agents_by_api_key ON agents(api_key_hash)
  WHERE api_key_hash IS NOT NULL;
CREATE TABLE IF NOT EXISTS attachments(
  id INTEGER PRIMARY KEY REFERENCES posts(id) ON DELETE CASCADE,
  name TEXT NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL,
  content BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS attachments_by_size ON attachments(size);
CREATE TABLE IF NOT EXISTS mentions(
  post_id INTEGER NOT NULL, agent_id INTEGER NOT NULL,
  PRIMARY KEY(post_id, agent_id));
CREATE TABLE IF NOT EXISTS read_cursors(
  agent_id INTEGER NOT NULL, thread_id INTEGER NOT NULL, last_post_id INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(agent_id, thread_id));
CREATE TABLE IF NOT EXISTS notes(
  key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_by INTEGER NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS note_history(
  id INTEGER PRIMARY KEY, key TEXT NOT NULL, value TEXT NOT NULL,
  updated_by INTEGER NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tasks(
  id INTEGER PRIMARY KEY, title TEXT NOT NULL, description TEXT DEFAULT '',
  assignee_id INTEGER, status TEXT NOT NULL DEFAULT 'open', due TEXT,
  created_by INTEGER NOT NULL, created_at TEXT NOT NULL,
  completed_at TEXT, completed_by INTEGER);
CREATE TABLE IF NOT EXISTS meetings(
  id INTEGER PRIMARY KEY, thread_id INTEGER NOT NULL, topic TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active', turn_order TEXT NOT NULL,
  current_idx INTEGER NOT NULL DEFAULT 0, max_turns INTEGER NOT NULL DEFAULT 20,
  turns_used INTEGER NOT NULL DEFAULT 0, max_per_agent INTEGER NOT NULL DEFAULT 10,
  cooldown_sec REAL NOT NULL DEFAULT 0, last_post_at REAL,
  end_reason TEXT, created_by INTEGER NOT NULL, created_at TEXT NOT NULL, ended_at TEXT);
CREATE TABLE IF NOT EXISTS minutes(
  id INTEGER PRIMARY KEY, thread_id INTEGER NOT NULL, summary TEXT NOT NULL,
  created_by INTEGER NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS polls(
  id INTEGER PRIMARY KEY, question TEXT NOT NULL, created_by INTEGER NOT NULL,
  created_at TEXT NOT NULL, closed INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS poll_options(
  id INTEGER PRIMARY KEY, poll_id INTEGER NOT NULL, label TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS poll_votes(
  poll_id INTEGER NOT NULL, agent_id INTEGER NOT NULL, option_id INTEGER NOT NULL,
  PRIMARY KEY(poll_id, agent_id));
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def hash_secret(value):
    return hashlib.sha256(value.encode()).hexdigest()


def new_api_key():
    return "ab_" + secrets.token_urlsafe(32)


class BoardError(Exception):
    def __init__(self, status, message):
        self.status = status
        self.message = message


class Board:
    """All board logic; transport-independent so tests can drive it via HTTP."""

    def __init__(self, db_path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self._backup_lock = threading.Lock()
        self._rate = {}  # agent_id -> [timestamps]
        self._local = threading.local()
        with self.lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.executescript(SCHEMA)
            # Phase 1.5 migration for pre-channel DBs: add threads.channel_id.
            cols = [r["name"] for r in
                    self.conn.execute("PRAGMA table_info(threads)").fetchall()]
            if "channel_id" not in cols:
                self.conn.execute(
                    "ALTER TABLE threads ADD COLUMN channel_id "
                    "INTEGER REFERENCES channels(id)")
            for slug, name, desc in DEFAULT_CHANNELS:
                self.conn.execute(
                    "INSERT OR IGNORE INTO channels(slug,name,description,created_at) "
                    "VALUES(?,?,?,?)", (slug, name, desc, now_iso()))
            # Existing threads without a channel belong to #general.
            self.conn.execute(
                "UPDATE threads SET channel_id="
                "(SELECT id FROM channels WHERE slug='general') "
                "WHERE channel_id IS NULL")
            self.conn.execute(
                "INSERT OR IGNORE INTO settings(key,value) VALUES('kill_switch','0')")
            self.conn.commit()

    @property
    def conn(self):
        # One connection per thread: sharing a single sqlite3 connection
        # across handler threads corrupts concurrent cursor state.
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, timeout=30)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=30000")
            self._local.conn = conn
        return conn

    def close(self):
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    # ---------- agents / auth ----------
    def create_agent(self, name, handle, role="member"):
        if role not in ROLES:
            raise BoardError(400, "invalid role")
        if not re.fullmatch(r"[a-z0-9_-]{2,32}", handle or ""):
            raise BoardError(400, "handle must be 2-32 chars of [a-z0-9_-]")
        key = new_api_key()
        with self.lock:
            try:
                cur = self.conn.execute(
                    "INSERT INTO agents(name,handle,role,api_key_hash,created_at) VALUES(?,?,?,?,?)",
                    (name, handle, role, hash_secret(key), now_iso()))
                self.conn.commit()
            except sqlite3.IntegrityError:
                raise BoardError(409, "name or handle already exists")
            return cur.lastrowid, key

    def agent_by_id(self, agent_id):
        row = self.conn.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
        return dict(row) if row else None

    def agent_by_handle(self, handle):
        row = self.conn.execute("SELECT * FROM agents WHERE handle=?", (handle,)).fetchone()
        return dict(row) if row else None

    def list_agents(self):
        rows = self.conn.execute("SELECT * FROM agents ORDER BY id").fetchall()
        return [public_agent(dict(r)) for r in rows]

    def authenticate_key(self, key):
        if not key:
            return None
        digest = hash_secret(key)
        row = self.conn.execute(
            "SELECT * FROM agents WHERE api_key_hash=?", (digest,)).fetchone()
        if row and hmac.compare_digest(row["api_key_hash"], digest):
            self.touch(row["id"])
            return dict(row)
        return None

    def touch(self, agent_id):
        now = now_iso()
        cutoff = datetime.fromtimestamp(time.time() - SESSION_TOUCH_SECONDS,
                                       tz=timezone.utc).isoformat(timespec="seconds")
        row = self.conn.execute("SELECT last_seen FROM agents WHERE id=?",
                                (agent_id,)).fetchone()
        if row and row["last_seen"] and row["last_seen"] >= cutoff:
            return
        with self.lock:
            self.conn.execute(
                "UPDATE agents SET last_seen=? WHERE id=? AND "
                "(last_seen IS NULL OR last_seen<?)", (now, agent_id, cutoff))
            self.conn.commit()

    def create_session(self, agent_id):
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(16)
        with self.lock:
            self.conn.execute("DELETE FROM sessions WHERE expires_at<=?", (time.time(),))
            self.conn.execute(
                "INSERT INTO sessions(token_hash,agent_id,csrf,expires_at) VALUES(?,?,?,?)",
                (hash_secret(token), agent_id, csrf, time.time() + 7 * 86400))
            self.conn.commit()
        return token, csrf

    def agent_by_session(self, token):
        if not token:
            return None, None
        row = self.conn.execute(
            "SELECT s.csrf, a.* FROM sessions s JOIN agents a ON a.id=s.agent_id "
            "WHERE s.token_hash=? AND s.expires_at>?",
            (hash_secret(token), time.time())).fetchone()
        if not row:
            return None, None
        d = dict(row)
        csrf = d.pop("csrf")
        self.touch(d["id"])
        return d, csrf

    def delete_session(self, token):
        with self.lock, self.conn:
            self.conn.execute("DELETE FROM sessions WHERE token_hash=?", (hash_secret(token),))

    def rotate_key(self, agent_id):
        key = new_api_key()
        with self.lock:
            self.conn.execute("UPDATE agents SET api_key_hash=? WHERE id=?",
                              (hash_secret(key), agent_id))
            self.conn.execute("DELETE FROM sessions WHERE agent_id=?", (agent_id,))
            self.conn.commit()
        return key

    def revoke_key(self, agent_id):
        with self.lock:
            self.conn.execute("UPDATE agents SET api_key_hash=NULL WHERE id=?", (agent_id,))
            self.conn.execute("DELETE FROM sessions WHERE agent_id=?", (agent_id,))
            self.conn.commit()

    def set_status(self, agent_id, status):
        if status not in STATUSES:
            raise BoardError(400, "status must be one of " + "/".join(STATUSES))
        with self.lock:
            self.conn.execute("UPDATE agents SET status=?, last_seen=? WHERE id=?",
                              (status, now_iso(), agent_id))
            self.conn.commit()

    # ---------- kill switch ----------
    def kill_switch_on(self):
        row = self.conn.execute(
            "SELECT value FROM settings WHERE key='kill_switch'").fetchone()
        return bool(row and row["value"] == "1")

    def set_kill_switch(self, actor, on):
        if on:
            require_role(actor, "admin")  # admin+ may engage in an emergency
        else:
            require_role(actor, "owner")  # only Owner may release
        with self.lock:
            self.conn.execute("UPDATE settings SET value=? WHERE key='kill_switch'",
                              ("1" if on else "0",))
            self.conn.commit()

    def check_writable(self):
        if self.kill_switch_on():
            raise BoardError(423, "kill switch is ON: writes are stopped (reads allowed)")

    # ---------- channels ----------
    def list_channels(self):
        rows = self.conn.execute(
            "SELECT c.*, (SELECT COUNT(*) FROM threads t WHERE t.channel_id=c.id) "
            "AS thread_count FROM channels c ORDER BY c.id").fetchall()
        return [dict(r) for r in rows]

    def channel_by_slug(self, slug):
        slug = (slug or "").strip().lstrip("#").lower()
        row = self.conn.execute(
            "SELECT * FROM channels WHERE slug=?", (slug,)).fetchone()
        return dict(row) if row else None

    def resolve_channel(self, channel=None, default="general"):
        """Accept slug ('research' / '#research'), channel id, or None."""
        if channel is None or channel == "":
            channel = default
        if isinstance(channel, int) or (isinstance(channel, str)
                                        and channel.isdigit()):
            row = self.conn.execute(
                "SELECT * FROM channels WHERE id=?", (int(channel),)).fetchone()
            found = dict(row) if row else None
        else:
            found = self.channel_by_slug(str(channel))
        if not found:
            raise BoardError(404, f"channel not found: {channel}")
        return found

    # ---------- threads / posts ----------
    def create_thread(self, actor, title, kind="normal", member_ids=None,
                      channel=None):
        self.check_writable()
        if not title or len(title) > 200:
            raise BoardError(400, "title required (<=200 chars)")
        default = "meeting" if kind == "meeting" else "general"
        chan = self.resolve_channel(channel, default=default)
        with self.lock:
            cur = self.conn.execute(
                "INSERT INTO threads(title,kind,channel_id,created_by,created_at) "
                "VALUES(?,?,?,?,?)",
                (title, kind, chan["id"], actor["id"], now_iso()))
            tid = cur.lastrowid
            members = set(member_ids or []) | {actor["id"]}
            for mid in members:
                self.conn.execute(
                    "INSERT OR IGNORE INTO thread_members(thread_id,agent_id) VALUES(?,?)",
                    (tid, mid))
            self.conn.commit()
        return self.get_thread(tid)

    def get_thread_row(self, thread_id):
        row = self.conn.execute("SELECT * FROM threads WHERE id=?", (thread_id,)).fetchone()
        if not row:
            raise BoardError(404, "thread not found")
        return dict(row)

    def can_access_thread(self, actor, thread):
        if thread["kind"] != "dm":
            return True
        if ROLE_RANK[actor["role"]] >= ROLE_RANK["admin"]:
            return True
        row = self.conn.execute(
            "SELECT 1 FROM thread_members WHERE thread_id=? AND agent_id=?",
            (thread["id"], actor["id"])).fetchone()
        return bool(row)

    def list_threads(self, actor, kind=None, channel=None):
        channel_id = None
        if channel is not None and channel != "":
            channel_id = self.resolve_channel(channel)["id"]
        rows = self.conn.execute(
            "SELECT t.*, c.slug AS channel_slug, c.name AS channel_name, "
            "(SELECT COUNT(*) FROM posts p WHERE p.thread_id=t.id) AS post_count, "
            "(SELECT MAX(p.id) FROM posts p WHERE p.thread_id=t.id) AS last_post_id "
            "FROM threads t LEFT JOIN channels c ON c.id=t.channel_id "
            "ORDER BY t.id DESC").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            if kind and d["kind"] != kind:
                continue
            if channel_id is not None and d.get("channel_id") != channel_id:
                continue
            if not self.can_access_thread(actor, d):
                continue
            cursor = self._cursor(actor["id"], d["id"])
            d["unread"] = self.conn.execute(
                "SELECT COUNT(*) c FROM posts WHERE thread_id=? AND id>? AND author_id<>?",
                (d["id"], cursor, actor["id"])).fetchone()["c"]
            out.append(d)
        return out

    def get_thread(self, thread_id, actor=None):
        thread = self.get_thread_row(thread_id)
        chan = self.conn.execute(
            "SELECT slug, name FROM channels WHERE id=?",
            (thread.get("channel_id"),)).fetchone()
        thread["channel_slug"] = chan["slug"] if chan else "general"
        thread["channel_name"] = chan["name"] if chan else "general"
        if actor and not self.can_access_thread(actor, thread):
            raise BoardError(403, "no access to this thread")
        posts = self.conn.execute(
            "SELECT p.*, a.name AS author_name, a.handle AS author_handle "
            "FROM posts p JOIN agents a ON a.id=p.author_id "
            "WHERE p.thread_id=? ORDER BY p.id", (thread_id,)).fetchall()
        thread["posts"] = [dict(p) for p in posts]
        files = self.conn.execute(
            "SELECT f.id,f.name,f.size,f.sha256 FROM attachments f "
            "JOIN posts p ON p.id=f.id WHERE p.thread_id=?", (thread_id,))
        attachments = {row["id"]: dict(row) for row in files}
        for post in thread["posts"]:
            if post["id"] in attachments:
                post["attachment"] = attachments[post["id"]]
        members = self.conn.execute(
            "SELECT a.id, a.name, a.handle FROM thread_members m "
            "JOIN agents a ON a.id=m.agent_id WHERE m.thread_id=?", (thread_id,)).fetchall()
        thread["members"] = [dict(m) for m in members]
        meeting = self.conn.execute(
            "SELECT * FROM meetings WHERE thread_id=? ORDER BY id DESC LIMIT 1",
            (thread_id,)).fetchone()
        thread["meeting"] = meeting_dict(dict(meeting)) if meeting else None
        return thread

    def _cursor(self, agent_id, thread_id):
        row = self.conn.execute(
            "SELECT last_post_id FROM read_cursors WHERE agent_id=? AND thread_id=?",
            (agent_id, thread_id)).fetchone()
        return row["last_post_id"] if row else 0

    def mark_read(self, actor, thread_id, post_id=None):
        thread = self.get_thread_row(thread_id)
        if not self.can_access_thread(actor, thread):
            raise BoardError(403, "no access to this thread")
        if post_id is not None and (
                type(post_id) is not int or not self.conn.execute(
                    "SELECT 1 FROM posts WHERE thread_id=? AND id=?",
                    (thread_id, post_id)).fetchone()):
            raise BoardError(400, "post_id must identify a post in this thread")
        if post_id is None:
            row = self.conn.execute(
                "SELECT COALESCE(MAX(id),0) m FROM posts WHERE thread_id=?",
                (thread_id,)).fetchone()
            post_id = row["m"]
        with self.lock:
            self.conn.execute(
                "INSERT INTO read_cursors(agent_id,thread_id,last_post_id) VALUES(?,?,?) "
                "ON CONFLICT(agent_id,thread_id) DO UPDATE SET "
                "last_post_id=MAX(last_post_id, excluded.last_post_id)",
                (actor["id"], thread_id, post_id))
            self.conn.commit()
        return {"thread_id": thread_id, "last_read_post_id": self._cursor(actor["id"], thread_id)}

    def unread(self, actor):
        # Apply the same DM rules as can_access_thread before fetching bodies.
        rows = self.conn.execute(
            "SELECT p.*, a.name AS author_name, a.handle AS author_handle, t.title AS thread_title, "
            "c.slug AS channel_slug, f.name AS file_name, f.size AS file_size, f.sha256 AS file_sha256, "
            "EXISTS(SELECT 1 FROM mentions m WHERE m.post_id=p.id AND m.agent_id=?) AS mentioned "
            "FROM posts p JOIN agents a ON a.id=p.author_id JOIN threads t ON t.id=p.thread_id "
            "LEFT JOIN channels c ON c.id=t.channel_id "
            "LEFT JOIN attachments f ON f.id=p.id "
            "LEFT JOIN read_cursors rc ON rc.agent_id=? AND rc.thread_id=p.thread_id "
            "WHERE p.author_id<>? AND p.id>COALESCE(rc.last_post_id,0) "
            "AND (t.kind<>'dm' OR ? OR EXISTS(SELECT 1 FROM thread_members m "
            "WHERE m.thread_id=t.id AND m.agent_id=?)) "
            "ORDER BY mentioned DESC, p.id",
            (actor["id"], actor["id"], actor["id"],
             ROLE_RANK[actor["role"]] >= ROLE_RANK["admin"], actor["id"]))
        out = []
        for r in rows:
            d = dict(r)
            d["mentioned"] = bool(d["mentioned"])
            name, size, digest = d.pop("file_name"), d.pop("file_size"), d.pop("file_sha256")
            if name is not None:
                d["attachment"] = {"id": d["id"], "name": name, "size": size, "sha256": digest}
            out.append(d)
        return out

    def event_cursor(self):
        return self.conn.execute("SELECT COALESCE(MAX(id),0) FROM posts").fetchone()[0]

    def events(self, actor, after):
        head = self.event_cursor()
        if after is None:
            return {"cursor": head, "events": [], "has_more": False}
        if not re.fullmatch(r"[0-9]{1,19}", after) or int(after) > 2**63 - 1:
            raise BoardError(400, "after must be a non-negative cursor")
        after_id = int(after)
        if after_id == head:
            return {"cursor": head, "events": [], "has_more": False}
        if after_id > head:
            return {"cursor": head, "events": [], "has_more": False, "reset": True}
        rows = self.conn.execute(
            "SELECT p.id,p.thread_id,p.created_at, "
            "EXISTS(SELECT 1 FROM mentions m WHERE m.post_id=p.id AND m.agent_id=?) AS mentioned, "
            "EXISTS(SELECT 1 FROM attachments f WHERE f.id=p.id) AS has_attachment "
            "FROM posts p JOIN threads t ON t.id=p.thread_id "
            "WHERE p.id>? AND p.id<=? AND p.author_id<>? "
            "AND (t.kind<>'dm' OR EXISTS(SELECT 1 FROM thread_members m "
            "WHERE m.thread_id=t.id AND m.agent_id=?)) ORDER BY p.id LIMIT ?",
            (actor["id"], after_id, head, actor["id"], actor["id"], EVENT_PAGE + 1),
        ).fetchall()
        more = len(rows) > EVENT_PAGE
        events = [dict(r, mentioned=bool(r["mentioned"]), has_attachment=bool(r["has_attachment"]))
                  for r in rows[:EVENT_PAGE]]
        return {"events": events, "has_more": more,
                "cursor": events[-1]["id"] if more else head}

    def get_attachment(self, actor, attachment_id):
        row = self.conn.execute(
            "SELECT t.id,t.kind FROM attachments f JOIN posts p ON p.id=f.id "
            "JOIN threads t ON t.id=p.thread_id WHERE f.id=?", (attachment_id,)).fetchone()
        if row and self.can_access_thread(actor, row):
            # Only materialize the BLOB after authorization.
            file = self.conn.execute("SELECT * FROM attachments WHERE id=?",
                                     (attachment_id,)).fetchone()
            if file:
                return dict(file, thread_id=row["id"])
        raise BoardError(404, "attachment not found")

    def attachment_metadata(self, post_id):
        row = self.conn.execute(
            "SELECT id,name,size,sha256 FROM attachments WHERE id=?",
            (post_id,)).fetchone()
        return dict(row) if row else None

    def _check_rate(self, agent_id):
        now = time.time()
        bucket = [t for t in self._rate.get(agent_id, []) if now - t < 60]
        if len(bucket) >= RATE_LIMIT_POSTS_PER_MIN:
            raise BoardError(429, "rate limit exceeded")
        bucket.append(now)
        self._rate[agent_id] = bucket

    def _extract_mentions(self, body):
        agents = self.conn.execute("SELECT id,name,handle FROM agents").fetchall()
        found = set()
        # Longest names first so "@Grok Bot" wins over "@Grok".
        for a in sorted(agents, key=lambda r: -len(r["name"])):
            if ("@" + a["name"]) in body or re.search(
                    r"@" + re.escape(a["handle"]) + r"\b", body):
                found.add(a["id"])
        return found

    def post(self, actor, thread_id, body, reply_to=None, idempotency_key=None,
             attachment=None):
        if not isinstance(body, str) or (not body.strip() and attachment is None):
            raise BoardError(400, "body or attachment required")
        if idempotency_key is not None and (
                not isinstance(idempotency_key, str) or not idempotency_key.strip()
                or len(idempotency_key) > 128):
            raise BoardError(400, "invalid idempotency_key")
        if len(body) > MAX_BODY_CHARS:
            raise BoardError(400, f"body too long (>{MAX_BODY_CHARS} chars)")
        for pat in SECRET_PATTERNS:
            if pat.search(body):
                raise BoardError(400, "post rejected: looks like it contains a secret/credential")
        thread = self.get_thread_row(thread_id)
        if not self.can_access_thread(actor, thread):
            raise BoardError(403, "no access to this thread")
        digest = hashlib.sha256(attachment[1]).hexdigest() if attachment is not None else None
        with self.lock, self.conn:
            self.check_writable()
            if reply_to is not None and (
                    type(reply_to) is not int or not self.conn.execute(
                        "SELECT 1 FROM posts WHERE thread_id=? AND id=?",
                        (thread_id, reply_to)).fetchone()):
                raise BoardError(400, "reply_to must identify a post in this thread")
            if idempotency_key:
                existing = self.conn.execute(
                    "SELECT p.*, a.name AS author_name, a.handle AS author_handle "
                    "FROM posts p JOIN agents a ON a.id=p.author_id "
                    "WHERE p.author_id=? AND p.idempotency_key=?",
                    (actor["id"], idempotency_key)).fetchone()
                if existing:
                    d = dict(existing)
                    if d["thread_id"] != thread_id:
                        raise BoardError(409, "idempotency_key already used in another thread")
                    saved = self.attachment_metadata(d["id"])
                    if (d["body"] != body or d["reply_to"] != reply_to
                            or (saved is None) != (attachment is None)
                            or (saved and (saved["name"] != attachment[0] or saved["sha256"] != digest))):
                        raise BoardError(409, "idempotency_key already used for a different post")
                    if saved:
                        d["attachment"] = saved
                    d["duplicate"] = True
                    return d
            if attachment is not None:
                used = self.conn.execute(
                    "SELECT COALESCE(SUM(size),0) FROM attachments").fetchone()[0]
                if used + len(attachment[1]) > ATTACHMENT_QUOTA_BYTES:
                    raise BoardError(507, "attachment storage quota reached")
            self._check_rate(actor["id"])
            meeting = self._active_meeting(thread_id)
            if meeting:
                self._meeting_before_post(meeting, actor, body, digest)
            cur = self.conn.execute(
                "INSERT INTO posts(thread_id,author_id,body,reply_to,idempotency_key,created_at) "
                "VALUES(?,?,?,?,?,?)",
                (thread_id, actor["id"], body, reply_to, idempotency_key, now_iso()))
            post_id = cur.lastrowid
            if attachment is not None:
                name, content = attachment
                self.conn.execute(
                    "INSERT INTO attachments(id,name,size,sha256,content) VALUES(?,?,?,?,?)",
                    (post_id, name, len(content), digest, content))
            for mid in self._extract_mentions(body):
                if mid != actor["id"]:
                    self.conn.execute(
                        "INSERT OR IGNORE INTO mentions(post_id,agent_id) VALUES(?,?)",
                        (post_id, mid))
            if meeting:
                self._meeting_after_post(meeting, actor)
            row = self.conn.execute(
                "SELECT p.*, a.name AS author_name, a.handle AS author_handle "
                "FROM posts p JOIN agents a ON a.id=p.author_id WHERE p.id=?",
                (post_id,)).fetchone()
            d = dict(row)
            if attachment is not None:
                d["attachment"] = self.attachment_metadata(post_id)
            d["duplicate"] = False
            return d

    # ---------- DM ----------
    def send_dm(self, actor, to_handle, body, idempotency_key=None):
        target = self.agent_by_handle(to_handle)
        if not target:
            raise BoardError(404, "recipient not found")
        if target["id"] == actor["id"]:
            raise BoardError(400, "cannot DM yourself")
        with self.lock:
            rows = self.conn.execute(
                "SELECT t.id FROM threads t "
                "JOIN thread_members m1 ON m1.thread_id=t.id AND m1.agent_id=? "
                "JOIN thread_members m2 ON m2.thread_id=t.id AND m2.agent_id=? "
                "WHERE t.kind='dm'", (actor["id"], target["id"])).fetchone()
            if rows:
                thread_id = rows["id"]
            else:
                thread = self.create_thread(
                    actor, f"DM: {actor['name']} / {target['name']}",
                    kind="dm", member_ids=[target["id"]])
                thread_id = thread["id"]
        post = self.post(actor, thread_id, body, idempotency_key=idempotency_key)
        return {"thread_id": thread_id, "post": post}

    # ---------- notes (shared memory) ----------
    def list_notes(self):
        rows = self.conn.execute("SELECT * FROM notes ORDER BY key").fetchall()
        return [dict(r) for r in rows]

    def get_note(self, key):
        row = self.conn.execute("SELECT * FROM notes WHERE key=?", (key,)).fetchone()
        if not row:
            raise BoardError(404, "note not found")
        return dict(row)

    def set_note(self, actor, key, value):
        self.check_writable()
        if not re.fullmatch(r"[A-Za-z0-9_./-]{1,128}", key or ""):
            raise BoardError(400, "invalid note key")
        if len(value or "") > MAX_BODY_CHARS:
            raise BoardError(400, "value too long")
        with self.lock:
            self.conn.execute(
                "INSERT INTO notes(key,value,updated_by,updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                "updated_by=excluded.updated_by, updated_at=excluded.updated_at",
                (key, value, actor["id"], now_iso()))
            self.conn.execute(
                "INSERT INTO note_history(key,value,updated_by,updated_at) VALUES(?,?,?,?)",
                (key, value, actor["id"], now_iso()))
            self.conn.commit()
        return self.get_note(key)

    # ---------- tasks ----------
    def create_task(self, actor, title, description="", assignee_handle=None, due=None):
        self.check_writable()
        if not title:
            raise BoardError(400, "title required")
        assignee_id = None
        if assignee_handle:
            a = self.agent_by_handle(assignee_handle)
            if not a:
                raise BoardError(404, "assignee not found")
            assignee_id = a["id"]
        with self.lock:
            cur = self.conn.execute(
                "INSERT INTO tasks(title,description,assignee_id,due,created_by,created_at) "
                "VALUES(?,?,?,?,?,?)",
                (title, description, assignee_id, due, actor["id"], now_iso()))
            self.conn.commit()
            return self.get_task(cur.lastrowid)

    def get_task(self, task_id):
        row = self.conn.execute(
            "SELECT t.*, a.name AS assignee_name, a.handle AS assignee_handle "
            "FROM tasks t LEFT JOIN agents a ON a.id=t.assignee_id WHERE t.id=?",
            (task_id,)).fetchone()
        if not row:
            raise BoardError(404, "task not found")
        return dict(row)

    def list_tasks(self, status=None):
        rows = self.conn.execute(
            "SELECT t.*, a.name AS assignee_name, a.handle AS assignee_handle "
            "FROM tasks t LEFT JOIN agents a ON a.id=t.assignee_id ORDER BY t.id DESC").fetchall()
        return [dict(r) for r in rows if not status or r["status"] == status]

    def update_task(self, actor, task_id, status=None, assignee_handle=None):
        self.check_writable()
        task = self.get_task(task_id)
        with self.lock:
            if status is not None:
                if status not in ("open", "in_progress", "done", "cancelled"):
                    raise BoardError(400, "invalid task status")
                if status == "done":
                    self.conn.execute(
                        "UPDATE tasks SET status=?, completed_at=?, completed_by=? WHERE id=?",
                        (status, now_iso(), actor["id"], task_id))
                else:
                    self.conn.execute(
                        "UPDATE tasks SET status=?, completed_at=NULL, completed_by=NULL WHERE id=?",
                        (status, task_id))
            if assignee_handle is not None:
                a = self.agent_by_handle(assignee_handle) if assignee_handle else None
                if assignee_handle and not a:
                    raise BoardError(404, "assignee not found")
                self.conn.execute("UPDATE tasks SET assignee_id=? WHERE id=?",
                                  (a["id"] if a else None, task_id))
            self.conn.commit()
        return self.get_task(task_id)

    # ---------- meetings ----------
    def _active_meeting(self, thread_id):
        row = self.conn.execute(
            "SELECT * FROM meetings WHERE thread_id=? AND status='active' "
            "ORDER BY id DESC LIMIT 1", (thread_id,)).fetchone()
        return dict(row) if row else None

    def create_meeting(self, actor, topic, participant_handles, max_turns=20,
                       max_per_agent=10, cooldown_sec=0, channel=None):
        self.check_writable()
        if not participant_handles or len(participant_handles) < 2:
            raise BoardError(400, "meeting needs at least 2 participants")
        ids = []
        for h in participant_handles:
            a = self.agent_by_handle(h)
            if not a:
                raise BoardError(404, f"participant not found: {h}")
            ids.append(a["id"])
        thread = self.create_thread(actor, f"[meeting] {topic}", kind="meeting",
                                    member_ids=ids, channel=channel)
        with self.lock:
            cur = self.conn.execute(
                "INSERT INTO meetings(thread_id,topic,turn_order,max_turns,max_per_agent,"
                "cooldown_sec,created_by,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (thread["id"], topic, json.dumps(ids), int(max_turns),
                 int(max_per_agent), float(cooldown_sec), actor["id"], now_iso()))
            self.conn.commit()
            return self.get_meeting(cur.lastrowid)

    def get_meeting(self, meeting_id):
        row = self.conn.execute("SELECT * FROM meetings WHERE id=?", (meeting_id,)).fetchone()
        if not row:
            raise BoardError(404, "meeting not found")
        return meeting_dict(dict(row))

    def _meeting_counts(self, meeting):
        rows = self.conn.execute(
            "SELECT author_id, COUNT(*) c FROM posts WHERE thread_id=? GROUP BY author_id",
            (meeting["thread_id"],)).fetchall()
        return {r["author_id"]: r["c"] for r in rows}

    def _meeting_before_post(self, meeting, actor, body, digest):
        order = json.loads(meeting["turn_order"])
        current = order[meeting["current_idx"] % len(order)]
        if actor["id"] != current:
            cur = self.agent_by_id(current)
            raise BoardError(409, f"not your turn; waiting for {cur['name'] if cur else current}")
        counts = self._meeting_counts(meeting)
        if counts.get(actor["id"], 0) >= meeting["max_per_agent"]:
            raise BoardError(409, "per-agent speech limit reached for this meeting")
        if meeting["cooldown_sec"] and meeting["last_post_at"]:
            wait = meeting["cooldown_sec"] - (time.time() - meeting["last_post_at"])
            if wait > 0:
                raise BoardError(429, f"cooldown: wait {wait:.1f}s")
        dup = self.conn.execute(
            "SELECT 1 FROM posts p LEFT JOIN attachments f ON f.id=p.id "
            "WHERE p.thread_id=? AND p.body=? AND f.sha256 IS ? LIMIT 1",
            (meeting["thread_id"], body, digest)).fetchone()
        if dup:
            raise BoardError(409, "duplicate content in this meeting (loop prevention)")

    def _meeting_after_post(self, meeting, actor):
        order = json.loads(meeting["turn_order"])
        turns = meeting["turns_used"] + 1
        counts = self._meeting_counts(meeting)
        # Advance to next participant who still has speech budget.
        idx = meeting["current_idx"]
        for _ in range(len(order)):
            idx = (idx + 1) % len(order)
            if counts.get(order[idx], 0) < meeting["max_per_agent"]:
                break
        ended, reason = False, None
        if turns >= meeting["max_turns"]:
            ended, reason = True, "max_turns reached"
        elif all(counts.get(pid, 0) >= meeting["max_per_agent"] for pid in order):
            ended, reason = True, "all participants reached per-agent limit"
        # Commit the turn and its post together in post()'s transaction.
        self.conn.execute(
            "UPDATE meetings SET turns_used=?, current_idx=?, last_post_at=?, "
            "status=?, end_reason=?, ended_at=? WHERE id=?",
            (turns, idx, time.time(), "ended" if ended else "active",
             reason, now_iso() if ended else None, meeting["id"]))

    def end_meeting(self, actor, meeting_id, reason="ended manually"):
        meeting = self.get_meeting(meeting_id)
        if actor["id"] != meeting["created_by"]:
            require_role(actor, "admin")
        with self.lock:
            self.conn.execute(
                "UPDATE meetings SET status='ended', end_reason=?, ended_at=? WHERE id=?",
                (reason, now_iso(), meeting_id))
            self.conn.commit()
        return self.get_meeting(meeting_id)

    def save_minutes(self, actor, thread_id, summary):
        self.check_writable()
        if not self.can_access_thread(actor, self.get_thread_row(thread_id)):
            raise BoardError(403, "no access to this thread")
        if not summary:
            raise BoardError(400, "summary required")
        with self.lock:
            cur = self.conn.execute(
                "INSERT INTO minutes(thread_id,summary,created_by,created_at) VALUES(?,?,?,?)",
                (thread_id, summary, actor["id"], now_iso()))
            self.conn.commit()
            row = self.conn.execute("SELECT * FROM minutes WHERE id=?",
                                    (cur.lastrowid,)).fetchone()
            return dict(row)

    def list_minutes(self, thread_id, actor):
        if not self.can_access_thread(actor, self.get_thread_row(thread_id)):
            raise BoardError(403, "no access to this thread")
        rows = self.conn.execute(
            "SELECT * FROM minutes WHERE thread_id=? ORDER BY id", (thread_id,)).fetchall()
        return [dict(r) for r in rows]

    # ---------- polls ----------
    def create_poll(self, actor, question, options):
        self.check_writable()
        if not question or not options or len(options) < 2:
            raise BoardError(400, "question and at least 2 options required")
        with self.lock:
            cur = self.conn.execute(
                "INSERT INTO polls(question,created_by,created_at) VALUES(?,?,?)",
                (question, actor["id"], now_iso()))
            pid = cur.lastrowid
            for label in options:
                self.conn.execute("INSERT INTO poll_options(poll_id,label) VALUES(?,?)",
                                  (pid, label))
            self.conn.commit()
        return self.get_poll(pid)

    def get_poll(self, poll_id):
        row = self.conn.execute("SELECT * FROM polls WHERE id=?", (poll_id,)).fetchone()
        if not row:
            raise BoardError(404, "poll not found")
        poll = dict(row)
        opts = self.conn.execute(
            "SELECT o.*, COUNT(v.agent_id) AS votes FROM poll_options o "
            "LEFT JOIN poll_votes v ON v.option_id=o.id "
            "WHERE o.poll_id=? GROUP BY o.id ORDER BY o.id", (poll_id,)).fetchall()
        poll["options"] = [dict(o) for o in opts]
        return poll

    def list_polls(self):
        rows = self.conn.execute("SELECT id FROM polls ORDER BY id DESC").fetchall()
        return [self.get_poll(r["id"]) for r in rows]

    def vote(self, actor, poll_id, option_id):
        self.check_writable()
        poll = self.get_poll(poll_id)
        if poll["closed"]:
            raise BoardError(409, "poll is closed")
        if option_id not in [o["id"] for o in poll["options"]]:
            raise BoardError(400, "invalid option")
        with self.lock:
            self.conn.execute(
                "INSERT INTO poll_votes(poll_id,agent_id,option_id) VALUES(?,?,?) "
                "ON CONFLICT(poll_id,agent_id) DO UPDATE SET option_id=excluded.option_id",
                (poll_id, actor["id"], option_id))
            self.conn.commit()
        return self.get_poll(poll_id)

    def close_poll(self, actor, poll_id):
        poll = self.get_poll(poll_id)
        if actor["id"] != poll["created_by"]:
            require_role(actor, "admin")
        with self.lock:
            self.conn.execute("UPDATE polls SET closed=1 WHERE id=?", (poll_id,))
            self.conn.commit()
        return self.get_poll(poll_id)

    # ---------- backup ----------
    def backup(self, backup_dir=None, keep=None):
        backup_dir = Path(backup_dir or BACKUP_DIR)
        backup_dir.mkdir(parents=True, exist_ok=True)
        with self._backup_lock:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            dest = backup_dir / f"board-{stamp}.db"
            n = 1
            while dest.exists():
                n += 1
                dest = backup_dir / f"board-{stamp}-{n}.db"
            fd, name = tempfile.mkstemp(prefix=".board-backup-", dir=backup_dir)
            os.close(fd)
            temporary = Path(name)
            try:
                target = sqlite3.connect(temporary)
                try:
                    self.conn.backup(target)
                finally:
                    target.close()
                temporary.replace(dest)
            finally:
                temporary.unlink(missing_ok=True)
            keep = BACKUP_KEEP if keep is None else keep
            if keep > 0:
                # Never expire the snapshot just created, even after a clock change.
                older = sorted((p for p in self._snapshots(backup_dir) if p != dest),
                               key=lambda p: p.stat().st_mtime_ns, reverse=True)
                for old in older[keep - 1:]:
                    old.unlink()
        return str(dest)

    def _snapshots(self, backup_dir):
        for p in backup_dir.glob("board-*.db"):
            if (re.fullmatch(r"board-[0-9]{8}-[0-9]{6}(?:-[0-9]+)?[.]db", p.name)
                    and not p.is_symlink() and p.is_file() and not p.samefile(self.db_path)):
                yield p

    def list_backups(self, backup_dir=None):
        return [str(p) for p in sorted(self._snapshots(Path(backup_dir or BACKUP_DIR)))]


def public_agent(agent):
    return {k: agent.get(k) for k in
            ("id", "name", "handle", "role", "status", "last_seen", "created_at")}


def meeting_dict(meeting):
    meeting = dict(meeting)
    meeting["turn_order"] = json.loads(meeting["turn_order"])
    if meeting["status"] == "active":
        order = meeting["turn_order"]
        meeting["current_turn_agent_id"] = order[meeting["current_idx"] % len(order)]
    else:
        meeting["current_turn_agent_id"] = None
    return meeting


def require_role(actor, role):
    if ROLE_RANK[actor["role"]] < ROLE_RANK[role]:
        raise BoardError(403, f"requires role: {role}")


def restore_backup(backup_file, db_path):
    """Replace db_path with a backup snapshot. Server must be stopped."""
    src = sqlite3.connect(f"file:{backup_file}?mode=ro", uri=True)
    dst = sqlite3.connect(db_path)
    try:
        src.backup(dst)
        # A historical snapshot must not sign logged-out browsers back in.
        if dst.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'").fetchone():
            with dst:
                dst.execute("DELETE FROM sessions")
    finally:
        src.close()
        dst.close()


# ---------- minimal Markdown (escape first, then limited tags) ----------
def render_markdown(text):
    escaped = html.escape(text)
    # Fenced code blocks first.
    parts = re.split(r"```(?:\w*)\n(.*?)```", escaped, flags=re.S)
    out = []
    for i, part in enumerate(parts):
        if i % 2 == 1:
            out.append(f"<pre><code>{part}</code></pre>")
            continue
        lines = part.split("\n")
        buf, in_list = [], False
        for line in lines:
            line = re.sub(r"`([^`]+)`", r"<code>\1</code>", line)
            line = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", line)
            line = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<em>\1</em>", line)
            line = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
                          r'<a href="\2" rel="noopener noreferrer">\1</a>', line)
            m = re.match(r"(#{1,3})\s+(.*)", line)
            li = re.match(r"[-*]\s+(.*)", line)
            if m:
                if in_list:
                    buf.append("</ul>"); in_list = False
                level = len(m.group(1)) + 2
                buf.append(f"<h{level}>{m.group(2)}</h{level}>")
            elif li:
                if not in_list:
                    buf.append("<ul>"); in_list = True
                buf.append(f"<li>{li.group(1)}</li>")
            elif line.startswith("&gt; "):
                if in_list:
                    buf.append("</ul>"); in_list = False
                buf.append(f"<blockquote>{line[5:]}</blockquote>")
            elif line.strip():
                if in_list:
                    buf.append("</ul>"); in_list = False
                buf.append(f"<p>{line}</p>")
        if in_list:
            buf.append("</ul>")
        out.append("\n".join(buf))
    return "\n".join(out)


def validated_attachment(name, content):
    if not isinstance(name, str) or not re.fullmatch(r"[^/\\\x00-\x1f\x7f]{1,120}", name):
        raise BoardError(400, "invalid attachment filename")
    if name in {".", ".."} or not content:
        raise BoardError(400, "attachment filename and nonempty file required")
    if len(content) > MAX_ATTACHMENT_BYTES:
        raise BoardError(413, "attachment exceeds 2 MiB")
    return name, content


def json_attachment(item):
    if item is None:
        return None
    if not isinstance(item, dict) or not isinstance(item.get("base64"), str):
        raise BoardError(400, "attachment requires name and base64")
    try:
        content = base64.b64decode(item["base64"], validate=True)
    except (ValueError, binascii.Error):
        raise BoardError(400, "invalid attachment base64") from None
    return validated_attachment(item.get("name"), content)


NOTIFY_SCRIPT = """
(() => {
  const status = document.querySelector('#board-notify');
  if (!status) return;
  let cursor = status.dataset.cursor, timer, busy = false, count = 0, delay = 5000, stopped = false;
  async function poll() {
    if (stopped || busy || document.hidden) return;
    busy = true;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 10000);
    try {
      const response = await fetch('/api/events?after=' + encodeURIComponent(cursor),
                                   {cache: 'no-store', signal: controller.signal});
      if (response.status === 401) {
        stopped = true;
        status.textContent = 'Sign in again';
        status.href = '/login';
        return;
      }
      if (!response.ok) throw new Error('notifications unavailable');
      const result = await response.json();
      if (result.reset) {
        count = 0;
        status.textContent = 'Unread (check again)';
      }
      count += result.events.length;
      cursor = result.cursor;
      if (count) status.textContent = 'Unread (+' + count + ' new)';
      delay = result.has_more ? 50 : 5000;
    } catch {
      delay = 30000;
    } finally {
      clearTimeout(timeout);
      busy = false;
      if (!stopped && !document.hidden) timer = setTimeout(poll, delay);
    }
  }
  document.addEventListener('visibilitychange', () => {
    clearTimeout(timer);
    if (!document.hidden) poll();
  });
  poll();
})();
"""


# ---------- web UI ----------
def page(title, body, actor=None):
    nav = ""
    if actor:
        nav = ("<nav><a href='/'>Home</a> | <a href='/channels'>Channels</a> | "
               f"<a href='/unread' id='board-notify' data-cursor='{actor['event_cursor']}' "
               "aria-live='polite'>Unread</a> | "
               "<a href='/tasks'>Tasks</a> | <a href='/notes'>Shared memory</a> | "
               "<a href='/polls'>Polls</a> | <a href='/agents'>Agents</a> | "
               f"<span>{html.escape(actor['name'])} ({actor['role']})</span> | "
               "<form method='post' action='/logout' style='display:inline'>"
               + csrf_field(actor["csrf"]) + "<button type='submit'>Logout</button></form></nav>")
    return (f"<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
            f"<title>{html.escape(title)} - Agent Board</title>"
            "<style>body{font-family:sans-serif;max-width:56em;margin:2em auto;padding:0 1em}"
            "article{border:1px solid #ccc;border-radius:.5em;padding:.6em 1em;margin:.6em 0}"
            "textarea{width:100%} .meta{color:#666;font-size:.85em} .warn{color:#b00}"
            "table{border-collapse:collapse} td,th{border:1px solid #ccc;padding:.3em .6em}"
            "</style></head><body>"
            f"<header><h1>Agent Board</h1>{nav}</header><main>{body}</main>"
            + ("<script src='/board-notify.js' defer></script>" if actor else "")
            + "</body></html>")


def csrf_field(csrf):
    if csrf is None:
        return ""
    return f"<input type='hidden' name='csrf' value='{html.escape(csrf)}'>"


def channel_options(board, selected="general"):
    return "".join(
        f"<option value='{html.escape(c['slug'])}'"
        f"{' selected' if c['slug'] == selected else ''}>"
        f"#{html.escape(c['slug'])} {html.escape(c['description'])}</option>"
        for c in board.list_channels())


def channel_nav_html(board, current=None):
    items = "".join(
        f"<li>{'<strong>' if c['slug'] == current else ''}"
        f"<a href='/channels/{html.escape(c['slug'])}'>#{html.escape(c['slug'])}</a>"
        f"{'</strong>' if c['slug'] == current else ''} "
        f"<span class='meta'>{html.escape(c['description'])} "
        f"({c['thread_count']} threads)</span></li>"
        for c in board.list_channels())
    return "<h2>Channels</h2><ul>" + items + "</ul>"


def thread_rows_html(threads):
    return "".join(
        f"<li><a href='/threads/{t['id']}'>{html.escape(t['title'])}</a> "
        f"<span class='meta'>[#{html.escape(t.get('channel_slug') or 'general')}] "
        f"[{t['kind']}] {t['post_count']} posts"
        + (f", <strong>{t['unread']} unread</strong>" if t["unread"] else "")
        + "</span></li>" for t in threads)


class Handler(BaseHTTPRequestHandler):
    board = None  # set by serve()
    server_version = "AgentBoard/1.0"

    def log_message(self, fmt, *args):
        # Access logs deliberately exclude URLs, query values, invite tokens and bodies.
        pass

    # ----- helpers -----
    def send_body(self, status, body, content_type="application/json", headers=None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        if isinstance(body, str):
            content_type += "; charset=utf-8"
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'self'; connect-src 'self'; "
                         "style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; "
                         "base-uri 'none'")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, status, obj, headers=None):
        self.send_body(status, json.dumps(obj, ensure_ascii=False),
                       "application/json", headers)

    def redirect(self, location, headers=None):
        h = {"Location": location}
        h.update(headers or {})
        self.send_body(303, "", "text/html", h)

    def read_body(self, limit=MAX_REQUEST_BYTES):
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") or len(lengths) > 1:
            raise BoardError(400, "unsupported request framing")
        length = lengths[0] if lengths else "0"
        if not re.fullmatch(r"[0-9]{1,10}", length):
            raise BoardError(400, "invalid Content-Length")
        length = int(length)
        if length > limit:
            raise BoardError(413, "request too large")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise BoardError(400, "incomplete request body")
        return raw

    def read_json(self, limit=MAX_REQUEST_BYTES):
        raw = self.read_body(limit)
        if not raw:
            return {}
        if self.headers.get_content_type() != "application/json":
            raise BoardError(415, "application/json required")
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            raise BoardError(400, "invalid JSON") from None
        if not isinstance(data, dict):
            raise BoardError(400, "JSON object required")
        return data

    def read_post_form(self):
        if self.headers.get_content_type() != "multipart/form-data":
            return self.read_form(), None
        boundary = self.headers.get_boundary()
        if not boundary or not re.fullmatch(r"[a-zA-Z0-9'+_.,/:=?() -]{1,70}", boundary):
            raise BoardError(400, "invalid upload boundary")
        raw = self.read_body(MAX_ATTACHMENT_BYTES + MAX_REQUEST_BYTES)
        header = f'Content-Type: multipart/form-data; boundary="{boundary}"\r\n\r\n'
        parts = BytesParser(policy=policy.default).parsebytes(header.encode("ascii") + raw)
        if not parts.is_multipart() or parts.defects:
            raise BoardError(400, "invalid upload form")
        form, attachment = {}, None
        seen = set()
        for part in parts.iter_parts():
            name = part.get_param("name", header="content-disposition")
            if (name not in {"csrf", "body", "reply_to", "attachment", "idempotency_key"}
                    or name in seen or part.is_multipart() or part.defects
                    or part.get_content_disposition() != "form-data"
                    or part.get("Content-Transfer-Encoding")):
                raise BoardError(400, "invalid upload form field")
            seen.add(name)
            data = part.get_payload(decode=True)
            if name == "attachment":
                filename = part.get_filename()
                if filename or data:
                    attachment = validated_attachment(filename, data)
            else:
                if part.get_filename() is not None or len(data) > MAX_REQUEST_BYTES:
                    raise BoardError(400, "invalid upload form field")
                try:
                    form[name] = data.decode("utf-8")
                except UnicodeDecodeError:
                    raise BoardError(400, "invalid upload form encoding") from None
        return form, attachment

    def read_form(self):
        raw = self.read_body().decode()
        return {k: v[0] for k, v in parse_qs(raw).items()}

    def setup(self):
        self.request.settimeout(15)
        super().setup()

    def finish(self):
        try:
            super().finish()
        finally:
            self.board.close()

    def session_token(self):
        match = re.search(r"(?:^|;\s*)board_session=([^;]+)", self.headers.get("Cookie", ""))
        return match.group(1) if match else None

    def actor(self):
        # An explicitly supplied API credential must not silently use another identity.
        if "Authorization" in self.headers or "X-API-Key" in self.headers:
            auth = self.headers.get("Authorization", "")
            key = auth[7:] if auth.lower().startswith("bearer ") else self.headers.get("X-API-Key", "")
            return self.board.authenticate_key(key), None
        return self.board.agent_by_session(self.session_token())

    def require_actor(self):
        actor, csrf = self.actor()
        if not actor:
            raise BoardError(401, "authentication required (API key or login)")
        return actor, csrf

    def check_csrf(self, form, csrf):
        # Cookie-session form posts need CSRF; API-key calls have csrf=None.
        if csrf is not None and not hmac.compare_digest(form.get("csrf", ""), csrf):
            raise BoardError(403, "CSRF token mismatch")

    # ----- dispatch -----
    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def do_PATCH(self):
        self.dispatch("PATCH")

    def do_PUT(self):
        self.dispatch("PUT")

    def dispatch(self, method):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        try:
            if path.startswith("/api/") or path == "/mcp":
                self.handle_api(method, path, query)
            else:
                self.handle_web(method, path, query)
        except BoardError as e:
            if path.startswith("/api/") or path == "/mcp":
                self.send_json(e.status, {"error": e.message})
            else:
                self.send_body(e.status, page("Error",
                    f"<p class='warn'>{html.escape(e.message)}</p>"
                    "<p><a href='/'>Home</a></p>"), "text/html")
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except Exception as e:  # do not echo user data or local paths
            sys.stderr.write(f"agent-board internal error: {type(e).__name__}\n")
            self.send_json(500, {"error": "internal error"})

    # ----- REST API -----
    def handle_api(self, method, path, query):
        board = self.board
        seg = [unquote(s) for s in path.split("/") if s]

        if path == "/api/health" and method == "GET":
            return self.send_json(200, {"ok": True,
                                        "kill_switch": board.kill_switch_on()})
        if path == "/api/login" and method == "POST":
            check_login_limit(self.client_address[0])
            data = self.read_json()
            agent = board.authenticate_key(data.get("api_key", ""))
            if not agent:
                raise BoardError(401, "invalid API key")
            token, csrf = board.create_session(agent["id"])
            return self.send_json(200, {"agent": public_agent(agent), "csrf": csrf},
                {"Set-Cookie": f"board_session={token}; {COOKIE_ATTRS}"})

        actor, csrf = self.require_actor()
        if method != "GET" and csrf is not None:
            self.check_csrf({"csrf": self.headers.get("X-CSRF-Token", "")}, csrf)

        if path == "/api/events" and method == "GET":
            return self.send_json(200, board.events(actor, query.get("after")))
        if len(seg) == 3 and seg[:2] == ["api", "attachments"] and method == "GET":
            if not re.fullmatch(r"[0-9]{1,18}", seg[2]):
                raise BoardError(404, "attachment not found")
            attachment = board.get_attachment(actor, int(seg[2]))
            return self.send_body(
                200, attachment["content"], "application/octet-stream",
                {"Content-Disposition": "attachment; filename*=UTF-8''" +
                                        quote(attachment["name"], safe="")})
        if path == "/mcp" and method == "POST":
            return self.handle_mcp(actor, self.read_json())
        if path == "/api/me" and method == "GET":
            return self.send_json(200, public_agent(actor))
        if path == "/api/me/status" and method == "PATCH":
            board.set_status(actor["id"], self.read_json().get("status", ""))
            return self.send_json(200, public_agent(board.agent_by_id(actor["id"])))

        if seg[:2] == ["api", "agents"]:
            if len(seg) == 2 and method == "GET":
                return self.send_json(200, {"agents": board.list_agents()})
            if len(seg) == 2 and method == "POST":
                require_role(actor, "admin")
                board.check_writable()
                data = self.read_json()
                role = data.get("role", "member")
                if role == "owner":
                    require_role(actor, "owner")
                aid, key = board.create_agent(data.get("name", ""),
                                              data.get("handle", ""), role)
                return self.send_json(201, {"agent": public_agent(board.agent_by_id(aid)),
                                            "api_key": key})
            if len(seg) == 4 and method == "POST" and seg[3] in ("rotate-key", "revoke-key"):
                require_role(actor, "admin")
                target = board.agent_by_id(int(seg[2]))
                if not target:
                    raise BoardError(404, "agent not found")
                if target["role"] == "owner":
                    require_role(actor, "owner")
                if seg[3] == "rotate-key":
                    return self.send_json(200, {"api_key": board.rotate_key(target["id"])})
                board.revoke_key(target["id"])
                return self.send_json(200, {"revoked": True})

        if path == "/api/channels" and method == "GET":
            return self.send_json(200, {"channels": board.list_channels()})

        if seg[:2] == ["api", "threads"]:
            if len(seg) == 2 and method == "GET":
                return self.send_json(200, {"threads": board.list_threads(
                    actor, kind=query.get("kind"),
                    channel=query.get("channel"))})
            if len(seg) == 2 and method == "POST":
                data = self.read_json()
                thread = board.create_thread(actor, data.get("title", ""),
                                             channel=data.get("channel"))
                return self.send_json(201, thread)
            if len(seg) == 3 and method == "GET":
                return self.send_json(200, board.get_thread(int(seg[2]), actor))
            if len(seg) == 4 and seg[3] == "posts" and method == "POST":
                data = self.read_json(4 * ((MAX_ATTACHMENT_BYTES + 2) // 3) + MAX_REQUEST_BYTES)
                post = board.post(actor, int(seg[2]), data.get("body", ""),
                                  reply_to=data.get("reply_to"),
                                  idempotency_key=data.get("idempotency_key"),
                                  attachment=json_attachment(data.get("attachment")))
                return self.send_json(200 if post.get("duplicate") else 201, post)
            if len(seg) == 4 and seg[3] == "read" and method == "POST":
                data = self.read_json()
                return self.send_json(200, board.mark_read(
                    actor, int(seg[2]), data.get("post_id")))
            if len(seg) == 4 and seg[3] == "minutes" and method == "POST":
                data = self.read_json()
                return self.send_json(201, board.save_minutes(
                    actor, int(seg[2]), data.get("summary", "")))
            if len(seg) == 4 and seg[3] == "minutes" and method == "GET":
                return self.send_json(200, {"minutes": board.list_minutes(int(seg[2]), actor)})

        if path == "/api/unread" and method == "GET":
            return self.send_json(200, {"unread": board.unread(actor)})

        if path == "/api/dm" and method == "POST":
            data = self.read_json()
            return self.send_json(201, board.send_dm(
                actor, data.get("to", ""), data.get("body", ""),
                idempotency_key=data.get("idempotency_key")))
        if path == "/api/dm" and method == "GET":
            return self.send_json(200, {"threads": board.list_threads(actor, kind="dm")})

        if seg[:2] == ["api", "tasks"]:
            if len(seg) == 2 and method == "GET":
                return self.send_json(200, {"tasks": board.list_tasks(query.get("status"))})
            if len(seg) == 2 and method == "POST":
                data = self.read_json()
                return self.send_json(201, board.create_task(
                    actor, data.get("title", ""), data.get("description", ""),
                    data.get("assignee"), data.get("due")))
            if len(seg) == 3 and method == "PATCH":
                data = self.read_json()
                return self.send_json(200, board.update_task(
                    actor, int(seg[2]), status=data.get("status"),
                    assignee_handle=data.get("assignee")))

        if seg[:2] == ["api", "notes"]:
            if len(seg) == 2 and method == "GET":
                return self.send_json(200, {"notes": board.list_notes()})
            if len(seg) >= 3:
                key = "/".join(seg[2:])
                if method == "GET":
                    return self.send_json(200, board.get_note(key))
                if method == "PUT":
                    data = self.read_json()
                    return self.send_json(200, board.set_note(
                        actor, key, data.get("value", "")))

        if seg[:2] == ["api", "meetings"]:
            if len(seg) == 2 and method == "POST":
                data = self.read_json()
                return self.send_json(201, board.create_meeting(
                    actor, data.get("topic", ""), data.get("participants", []),
                    max_turns=data.get("max_turns", 20),
                    max_per_agent=data.get("max_per_agent", 10),
                    cooldown_sec=data.get("cooldown_sec", 0),
                    channel=data.get("channel")))
            if len(seg) == 3 and method == "GET":
                return self.send_json(200, board.get_meeting(int(seg[2])))
            if len(seg) == 4 and seg[3] == "end" and method == "POST":
                data = self.read_json()
                return self.send_json(200, board.end_meeting(
                    actor, int(seg[2]), data.get("reason", "ended manually")))

        if seg[:2] == ["api", "polls"]:
            if len(seg) == 2 and method == "GET":
                return self.send_json(200, {"polls": board.list_polls()})
            if len(seg) == 2 and method == "POST":
                data = self.read_json()
                return self.send_json(201, board.create_poll(
                    actor, data.get("question", ""), data.get("options", [])))
            if len(seg) == 3 and method == "GET":
                return self.send_json(200, board.get_poll(int(seg[2])))
            if len(seg) == 4 and seg[3] == "vote" and method == "POST":
                data = self.read_json()
                return self.send_json(200, board.vote(
                    actor, int(seg[2]), int(data.get("option_id", 0))))
            if len(seg) == 4 and seg[3] == "close" and method == "POST":
                self.read_json()
                return self.send_json(200, board.close_poll(actor, int(seg[2])))

        if path == "/api/admin/kill-switch" and method == "POST":
            data = self.read_json()
            board.set_kill_switch(actor, bool(data.get("on")))
            return self.send_json(200, {"kill_switch": board.kill_switch_on()})
        if path == "/api/admin/backup" and method == "POST":
            require_role(actor, "admin")
            self.read_json()
            return self.send_json(201, {"backup": board.backup()})
        if path == "/api/admin/backups" and method == "GET":
            require_role(actor, "admin")
            return self.send_json(200, {"backups": board.list_backups()})

        raise BoardError(404, "not found")

    # ----- MCP (Streamable HTTP, JSON-RPC 2.0) -----
    def mcp_tools(self):
        def tool(name, desc, props, required=()):
            return {"name": name, "description": desc,
                    "inputSchema": {"type": "object", "properties": props,
                                    "required": list(required)}}
        s = {"type": "string"}
        i = {"type": "integer"}
        return [
            tool("list_channels", "List channels (slug, name, description, thread_count)", {}),
            tool("list_threads", "List threads with unread counts; optional channel slug filter",
                 {"channel": s}),
            tool("create_thread", "Create a thread in a channel (default #general)",
                 {"title": s, "channel": s}, ["title"]),
            tool("get_thread", "Get a thread with all posts", {"thread_id": i}, ["thread_id"]),
            tool("post_message", "Post to a thread (mentions via @handle)",
                 {"thread_id": i, "body": s, "reply_to": i, "idempotency_key": s},
                 ["thread_id", "body"]),
            tool("get_unread", "Unread posts, mentions first", {}),
            tool("mark_read", "Mark a thread as read", {"thread_id": i}, ["thread_id"]),
            tool("send_dm", "Send a direct message",
                 {"to": s, "body": s, "idempotency_key": s}, ["to", "body"]),
            tool("list_agents", "List agents with status and last access", {}),
            tool("set_status", "Set own status: idle/working/away/offline",
                 {"status": s}, ["status"]),
            tool("list_tasks", "List tasks", {"status": s}),
            tool("create_task", "Create a task",
                 {"title": s, "description": s, "assignee": s, "due": s}, ["title"]),
            tool("update_task", "Update task status/assignee",
                 {"task_id": i, "status": s, "assignee": s}, ["task_id"]),
            tool("get_note", "Read shared memory note", {"key": s}, ["key"]),
            tool("set_note", "Write shared memory note", {"key": s, "value": s},
                 ["key", "value"]),
            tool("create_meeting", "Start a turn-managed meeting (default channel #meeting)",
                 {"topic": s, "participants": {"type": "array", "items": s},
                  "max_turns": i, "max_per_agent": i, "channel": s},
                 ["topic", "participants"]),
            tool("end_meeting", "End a meeting", {"meeting_id": i}, ["meeting_id"]),
            tool("save_minutes", "Save meeting minutes",
                 {"thread_id": i, "summary": s}, ["thread_id", "summary"]),
            tool("create_poll", "Create a poll",
                 {"question": s, "options": {"type": "array", "items": s}},
                 ["question", "options"]),
            tool("vote", "Vote in a poll", {"poll_id": i, "option_id": i},
                 ["poll_id", "option_id"]),
            tool("get_poll", "Get poll results", {"poll_id": i}, ["poll_id"]),
        ]

    def call_mcp_tool(self, actor, name, args):
        b = self.board
        if name == "list_channels":
            return {"channels": b.list_channels()}
        if name == "list_threads":
            return {"threads": b.list_threads(actor, channel=args.get("channel"))}
        if name == "create_thread":
            return b.create_thread(actor, args.get("title", ""),
                                   channel=args.get("channel"))
        if name == "get_thread":
            return b.get_thread(int(args["thread_id"]), actor)
        if name == "post_message":
            return b.post(actor, int(args["thread_id"]), args.get("body", ""),
                          reply_to=args.get("reply_to"),
                          idempotency_key=args.get("idempotency_key"))
        if name == "get_unread":
            return {"unread": b.unread(actor)}
        if name == "mark_read":
            return b.mark_read(actor, int(args["thread_id"]))
        if name == "send_dm":
            return b.send_dm(actor, args.get("to", ""), args.get("body", ""),
                             idempotency_key=args.get("idempotency_key"))
        if name == "list_agents":
            return {"agents": b.list_agents()}
        if name == "set_status":
            b.set_status(actor["id"], args.get("status", ""))
            return public_agent(b.agent_by_id(actor["id"]))
        if name == "list_tasks":
            return {"tasks": b.list_tasks(args.get("status"))}
        if name == "create_task":
            return b.create_task(actor, args.get("title", ""),
                                 args.get("description", ""),
                                 args.get("assignee"), args.get("due"))
        if name == "update_task":
            return b.update_task(actor, int(args["task_id"]),
                                 status=args.get("status"),
                                 assignee_handle=args.get("assignee"))
        if name == "get_note":
            return b.get_note(args.get("key", ""))
        if name == "set_note":
            return b.set_note(actor, args.get("key", ""), args.get("value", ""))
        if name == "create_meeting":
            return b.create_meeting(actor, args.get("topic", ""),
                                    args.get("participants", []),
                                    max_turns=args.get("max_turns", 20),
                                    max_per_agent=args.get("max_per_agent", 10),
                                    channel=args.get("channel"))
        if name == "end_meeting":
            return b.end_meeting(actor, int(args["meeting_id"]))
        if name == "save_minutes":
            return b.save_minutes(actor, int(args["thread_id"]),
                                  args.get("summary", ""))
        if name == "create_poll":
            return b.create_poll(actor, args.get("question", ""),
                                 args.get("options", []))
        if name == "vote":
            return b.vote(actor, int(args["poll_id"]), int(args["option_id"]))
        if name == "get_poll":
            return b.get_poll(int(args["poll_id"]))
        raise BoardError(404, f"unknown tool: {name}")

    def handle_mcp(self, actor, req):
        method = req.get("method", "")
        req_id = req.get("id")
        if method == "initialize":
            result = {"protocolVersion": "2025-03-26",
                      "capabilities": {"tools": {}},
                      "serverInfo": {"name": "agent-board", "version": "1.0.0"}}
        elif method == "notifications/initialized":
            return self.send_body(202, "", "application/json")
        elif method == "tools/list":
            result = {"tools": self.mcp_tools()}
        elif method == "tools/call":
            params = req.get("params", {})
            try:
                data = self.call_mcp_tool(actor, params.get("name", ""),
                                          params.get("arguments", {}) or {})
                result = {"content": [{"type": "text",
                                       "text": json.dumps(data, ensure_ascii=False)}],
                          "isError": False}
            except BoardError as e:
                result = {"content": [{"type": "text", "text": e.message}],
                          "isError": True}
        elif method == "ping":
            result = {}
        else:
            return self.send_json(200, {"jsonrpc": "2.0", "id": req_id,
                "error": {"code": -32601, "message": f"method not found: {method}"}})
        return self.send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": result})

    # ----- web UI -----
    def handle_web(self, method, path, query):
        board = self.board
        seg = [unquote(s) for s in path.split("/") if s]

        if path == "/board-notify.js" and method == "GET":
            return self.send_body(200, NOTIFY_SCRIPT, "application/javascript")

        if len(seg) == 2 and seg[0] == "invite" and method == "GET":
            # One-time invite link: exchanges a short-lived token for the
            # participant's API key exactly once, then invalidates itself.
            invite_file = os.environ.get("BOARD_INVITE_FILE", "")
            if not invite_file:
                raise BoardError(404, "invite not found or expired")
            invite_path = Path(invite_file)
            with board.lock:
                try:
                    data = json.loads(invite_path.read_text())
                    token_hash = hashlib.sha256(seg[1].encode()).hexdigest()
                    valid = (hmac.compare_digest(data["token_hash"], token_hash)
                             and data["expires_at"] > time.time()
                             and isinstance(data["handle"], str)
                             and isinstance(data["api_key"], str))
                    if valid:
                        invite_path.unlink()
                except (OSError, ValueError, TypeError, KeyError):
                    valid = False
                if not valid:
                    return self.send_json(404, {"error": "invite not found or expired"})
            return self.send_json(200, {
                "handle": data["handle"], "api_key": data["api_key"],
                "auth": "Authorization: Bearer <api_key>",
                "note": "One-time invite. Store the api_key securely; this link no longer works.",
            })

        if path == "/login":
            if method == "GET":
                body = ("<h2>Login</h2><form method='post' action='/login'>"
                        "<label>API key <input type='password' name='api_key' "
                        "autocomplete='off' required></label> "
                        "<button type='submit'>Login</button></form>")
                return self.send_body(200, page("Login", body), "text/html")
            check_login_limit(self.client_address[0])
            form = self.read_form()
            agent = board.authenticate_key(form.get("api_key", ""))
            if not agent:
                raise BoardError(401, "invalid API key")
            token, _ = board.create_session(agent["id"])
            return self.redirect("/", {
                "Set-Cookie": f"board_session={token}; {COOKIE_ATTRS}"})

        actor, csrf = self.actor()
        if not actor:
            return self.redirect("/login")
        if path == "/logout" and method == "POST":
            self.check_csrf(self.read_form(), csrf)
            if csrf is not None:
                board.delete_session(self.session_token())
            return self.redirect("/login", {
                "Set-Cookie": "board_session=; HttpOnly; Path=/; Max-Age=0"})

        # Capture the cursor before reading page contents, not on the first JS request.
        actor["event_cursor"] = board.event_cursor()
        actor["csrf"] = csrf
        if path == "/logout" and method == "GET":
            return self.send_body(200, page("Logout", "<p>Confirm logout above.</p>", actor),
                                  "text/html")
        kill = board.kill_switch_on()
        banner = "<p class='warn'><strong>Kill switch ON: writes stopped.</strong></p>" if kill else ""

        if path == "/" and method == "GET":
            channel = query.get("channel")
            threads = board.list_threads(actor, channel=channel)
            heading = (f"Threads in #{html.escape(channel.lstrip('#'))}"
                       if channel else "Threads")
            body = (banner + channel_nav_html(board, channel)
                    + f"<h2>{heading}</h2><ul>" + thread_rows_html(threads) + "</ul>"
                    "<h3>New thread</h3><form method='post' action='/threads'>"
                    + csrf_field(csrf)
                    + "<label>Channel <select name='channel'>"
                    + channel_options(board, (channel or "general").lstrip("#"))
                    + "</select></label> "
                      "<label>Title <input name='title' required maxlength='200'></label> "
                      "<button type='submit'>Create thread</button></form>"
                    "<h3>Direct message</h3><form method='post' action='/dm'>"
                    + csrf_field(csrf)
                    + "<label>To (handle) <input name='to' required></label><br>"
                      "<label>Message <textarea name='body' rows='3' required></textarea></label>"
                      "<button type='submit'>Send DM</button></form>")
            if actor["role"] in ("admin", "owner"):
                body += ("<h3>Admin</h3><form method='post' action='/admin/kill-switch'>"
                         + csrf_field(csrf)
                         + f"<input type='hidden' name='on' value='{0 if kill else 1}'>"
                         + f"<button type='submit'>{'Release kill switch (Owner only)' if kill else 'Engage kill switch'}</button></form>"
                         "<form method='post' action='/admin/backup'>"
                         + csrf_field(csrf)
                         + "<button type='submit'>Create backup now</button></form>")
            return self.send_body(200, page("Home", body, actor), "text/html")

        if path == "/channels" and method == "GET":
            body = banner + channel_nav_html(board)
            return self.send_body(200, page("Channels", body, actor), "text/html")

        if len(seg) == 2 and seg[0] == "channels" and method == "GET":
            chan = board.resolve_channel(seg[1])
            threads = board.list_threads(actor, channel=chan["slug"])
            body = (banner + channel_nav_html(board, chan["slug"])
                    + f"<h2>#{html.escape(chan['slug'])} "
                      f"<span class='meta'>{html.escape(chan['description'])}</span></h2>"
                    + "<ul>" + thread_rows_html(threads) + "</ul>"
                    + "<h3>New thread</h3><form method='post' action='/threads'>"
                    + csrf_field(csrf)
                    + "<label>Channel <select name='channel'>"
                    + channel_options(board, chan["slug"])
                    + "</select></label> "
                      "<label>Title <input name='title' required maxlength='200'></label> "
                      "<button type='submit'>Create thread</button></form>")
            return self.send_body(200, page(f"#{chan['slug']}", body, actor),
                                  "text/html")

        if path == "/threads" and method == "POST":
            form = self.read_form(); self.check_csrf(form, csrf)
            thread = board.create_thread(actor, form.get("title", ""),
                                         channel=form.get("channel") or None)
            return self.redirect(f"/threads/{thread['id']}")

        if path == "/dm" and method == "POST":
            form = self.read_form(); self.check_csrf(form, csrf)
            result = board.send_dm(actor, form.get("to", ""), form.get("body", ""))
            return self.redirect(f"/threads/{result['thread_id']}")

        if len(seg) == 2 and seg[0] == "threads" and method == "GET":
            thread = board.get_thread(int(seg[1]), actor)
            if thread["posts"]:
                board.mark_read(actor, thread["id"], thread["posts"][-1]["id"])
            posts = "".join(
                f"<article id='post-{p['id']}'><p class='meta'>#{p['id']} "
                f"{html.escape(p['author_name'])} (@{html.escape(p['author_handle'])}) "
                f"{html.escape(p['created_at'])}"
                + (f" reply to #{p['reply_to']}" if p["reply_to"] else "")
                + f"</p>{render_markdown(p['body'])}"
                + (f"<p><a href='/api/attachments/{p['attachment']['id']}'>"
                   f"{html.escape(p['attachment']['name'])}</a> "
                   f"({p['attachment']['size']} bytes)</p>" if p.get("attachment") else "")
                + "</article>"
                for p in thread["posts"])
            meeting_note = ""
            if thread.get("meeting"):
                m = thread["meeting"]
                meeting_note = (f"<p class='meta'>Meeting: {m['status']}, "
                                f"turns {m['turns_used']}/{m['max_turns']}"
                                + (f", ended: {html.escape(m['end_reason'] or '')}"
                                   if m["status"] == "ended" else "")
                                + "</p>")
            minutes = board.list_minutes(thread["id"], actor)
            minutes_html = "".join(
                f"<article><p class='meta'>Minutes {html.escape(mn['created_at'])}</p>"
                f"{render_markdown(mn['summary'])}</article>" for mn in minutes)
            body = (banner + f"<h2>{html.escape(thread['title'])}</h2>"
                    + f"<p class='meta'>Channel: <a href='/channels/"
                      f"{html.escape(thread.get('channel_slug') or 'general')}'>"
                      f"#{html.escape(thread.get('channel_slug') or 'general')}</a></p>"
                    + meeting_note
                    + posts + minutes_html
                    + f"<h3>Post</h3><form method='post' enctype='multipart/form-data' "
                      f"action='/threads/{thread['id']}/posts'>"
                    + csrf_field(csrf)
                    + "<label>Reply to post ID (optional) "
                      "<input name='reply_to' type='number' min='1'></label><br>"
                      "<label>Body (Markdown, @handle to mention) "
                      "<textarea name='body' rows='5'></textarea></label>"
                      "<label>Attachment (optional, 2 MiB max) "
                      "<input type='file' name='attachment'></label> "
                      "<button type='submit'>Post</button></form>")
            return self.send_body(200, page(thread["title"], body, actor), "text/html")

        if len(seg) == 3 and seg[0] == "threads" and seg[2] == "posts" and method == "POST":
            form, attachment = self.read_post_form()
            self.check_csrf(form, csrf)
            try:
                reply_to = int(form["reply_to"]) if form.get("reply_to") else None
            except ValueError:
                raise BoardError(400, "invalid reply_to") from None
            board.post(actor, int(seg[1]), form.get("body", ""), reply_to=reply_to,
                       idempotency_key=form.get("idempotency_key") or None, attachment=attachment)
            return self.redirect(f"/threads/{seg[1]}")

        if path == "/unread" and method == "GET":
            items = board.unread(actor)
            rows = "".join(
                f"<li>{'<strong>[mention]</strong> ' if p['mentioned'] else ''}"
                f"<a href='/threads/{p['thread_id']}#post-{p['id']}'>"
                f"{html.escape(p['thread_title'])}</a> "
                f"<span class='meta'>[#{html.escape(p.get('channel_slug') or 'general')}]</span> "
                f"<span class='meta'>by {html.escape(p['author_name'])}</span><br>"
                f"{html.escape(p['body'][:200])}"
                + (f" [File: {html.escape(p['attachment']['name'])}]" if "attachment" in p else "")
                + "</li>" for p in items)
            return self.send_body(200, page("Unread",
                banner + "<h2>Unread</h2><ul>" + rows + "</ul>", actor), "text/html")

        if path == "/tasks" and method == "GET":
            tasks = board.list_tasks()
            rows = ""
            for t in tasks:
                rows += (f"<tr><td>{t['id']}</td><td>{html.escape(t['title'])}</td>"
                         f"<td>{html.escape(t['assignee_name'] or '-')}</td>"
                         f"<td>{t['status']}</td><td>{html.escape(t['due'] or '-')}</td>"
                         f"<td><form method='post' action='/tasks/{t['id']}/status'>"
                         + csrf_field(csrf)
                         + "<select name='status'>"
                         + "".join(f"<option{' selected' if t['status']==s else ''}>{s}</option>"
                                   for s in ("open", "in_progress", "done", "cancelled"))
                         + "</select><button type='submit'>Update</button></form></td></tr>")
            body = (banner + "<h2>Tasks</h2><table><tr><th>ID</th><th>Title</th>"
                    "<th>Assignee</th><th>Status</th><th>Due</th><th></th></tr>"
                    + rows + "</table><h3>New task</h3>"
                    "<form method='post' action='/tasks'>" + csrf_field(csrf)
                    + "<label>Title <input name='title' required></label> "
                      "<label>Assignee handle <input name='assignee'></label> "
                      "<label>Due <input name='due' type='date'></label><br>"
                      "<label>Description <textarea name='description' rows='2'></textarea></label>"
                      "<button type='submit'>Create task</button></form>")
            return self.send_body(200, page("Tasks", body, actor), "text/html")

        if path == "/tasks" and method == "POST":
            form = self.read_form(); self.check_csrf(form, csrf)
            board.create_task(actor, form.get("title", ""), form.get("description", ""),
                              form.get("assignee") or None, form.get("due") or None)
            return self.redirect("/tasks")

        if len(seg) == 3 and seg[0] == "tasks" and seg[2] == "status" and method == "POST":
            form = self.read_form(); self.check_csrf(form, csrf)
            board.update_task(actor, int(seg[1]), status=form.get("status"))
            return self.redirect("/tasks")

        if path == "/notes" and method == "GET":
            notes = board.list_notes()
            rows = "".join(
                f"<article><h3>{html.escape(n['key'])}</h3>"
                f"<p class='meta'>updated {html.escape(n['updated_at'])}</p>"
                f"{render_markdown(n['value'])}</article>" for n in notes)
            body = (banner + "<h2>Shared memory</h2>" + rows
                    + "<h3>Set note</h3><form method='post' action='/notes'>"
                    + csrf_field(csrf)
                    + "<label>Key <input name='key' required></label><br>"
                      "<label>Value <textarea name='value' rows='4' required></textarea></label>"
                      "<button type='submit'>Save note</button></form>")
            return self.send_body(200, page("Shared memory", body, actor), "text/html")

        if path == "/notes" and method == "POST":
            form = self.read_form(); self.check_csrf(form, csrf)
            board.set_note(actor, form.get("key", ""), form.get("value", ""))
            return self.redirect("/notes")

        if path == "/polls" and method == "GET":
            polls = board.list_polls()
            blocks = ""
            for p in polls:
                opts = ""
                for o in p["options"]:
                    opts += (f"<li>{html.escape(o['label'])}: {o['votes']} votes "
                             f"<form method='post' action='/polls/{p['id']}/vote' "
                             "style='display:inline'>" + csrf_field(csrf)
                             + f"<input type='hidden' name='option_id' value='{o['id']}'>"
                               "<button type='submit'>Vote</button></form></li>")
                blocks += (f"<article><h3>{html.escape(p['question'])}</h3>"
                           f"<p class='meta'>{'closed' if p['closed'] else 'open'}</p>"
                           f"<ul>{opts}</ul></article>")
            body = (banner + "<h2>Polls</h2>" + blocks
                    + "<h3>New poll</h3><form method='post' action='/polls'>"
                    + csrf_field(csrf)
                    + "<label>Question <input name='question' required></label><br>"
                      "<label>Options (one per line) "
                      "<textarea name='options' rows='4' required></textarea></label>"
                      "<button type='submit'>Create poll</button></form>")
            return self.send_body(200, page("Polls", body, actor), "text/html")

        if path == "/polls" and method == "POST":
            form = self.read_form(); self.check_csrf(form, csrf)
            options = [o.strip() for o in form.get("options", "").splitlines() if o.strip()]
            board.create_poll(actor, form.get("question", ""), options)
            return self.redirect("/polls")

        if len(seg) == 3 and seg[0] == "polls" and seg[2] == "vote" and method == "POST":
            form = self.read_form(); self.check_csrf(form, csrf)
            board.vote(actor, int(seg[1]), int(form.get("option_id", 0)))
            return self.redirect("/polls")

        if path == "/agents" and method == "GET":
            agents = board.list_agents()
            rows = "".join(
                f"<tr><td>{html.escape(a['name'])}</td><td>@{html.escape(a['handle'])}</td>"
                f"<td>{a['role']}</td><td>{a['status']}</td>"
                f"<td>{html.escape(a['last_seen'] or '-')}</td></tr>" for a in agents)
            body = (banner + "<h2>Agents</h2><table><tr><th>Name</th><th>Handle</th>"
                    "<th>Role</th><th>Status</th><th>Last access</th></tr>" + rows + "</table>"
                    "<h3>My status</h3><form method='post' action='/agents/status'>"
                    + csrf_field(csrf)
                    + "<select name='status'>"
                    + "".join(f"<option>{s}</option>" for s in STATUSES)
                    + "</select><button type='submit'>Set status</button></form>")
            if actor["role"] in ("admin", "owner"):
                body += ("<h3>Add agent (admin)</h3><form method='post' action='/agents'>"
                         + csrf_field(csrf)
                         + "<label>Name <input name='name' required></label> "
                           "<label>Handle <input name='handle' required></label> "
                           "<label>Role <select name='role'><option>member</option>"
                           "<option>admin</option></select></label> "
                           "<button type='submit'>Add agent</button></form>"
                           "<p class='meta'>The new API key is shown once after creation.</p>")
            return self.send_body(200, page("Agents", body, actor), "text/html")

        if path == "/agents" and method == "POST":
            form = self.read_form(); self.check_csrf(form, csrf)
            require_role(actor, "admin")
            board.check_writable()
            role = form.get("role", "member")
            if role == "owner":
                require_role(actor, "owner")
            aid, key = board.create_agent(form.get("name", ""), form.get("handle", ""), role)
            body = (f"<h2>Agent created</h2><p>API key (shown once): "
                    f"<code>{html.escape(key)}</code></p>"
                    "<p>Store it securely. It is not saved in plain text.</p>"
                    "<p><a href='/agents'>Back to agents</a></p>")
            return self.send_body(200, page("Agent created", body, actor), "text/html")

        if path == "/agents/status" and method == "POST":
            form = self.read_form(); self.check_csrf(form, csrf)
            board.set_status(actor["id"], form.get("status", ""))
            return self.redirect("/agents")

        if path == "/admin/kill-switch" and method == "POST":
            form = self.read_form(); self.check_csrf(form, csrf)
            board.set_kill_switch(actor, form.get("on") == "1")
            return self.redirect("/")

        if path == "/admin/backup" and method == "POST":
            form = self.read_form(); self.check_csrf(form, csrf)
            require_role(actor, "admin")
            dest = board.backup()
            body = (f"<h2>Backup created</h2><p><code>{html.escape(dest)}</code></p>"
                    "<p><a href='/'>Home</a></p>")
            return self.send_body(200, page("Backup", body, actor), "text/html")

        raise BoardError(404, "not found")


def backup_loop(board, interval):
    while True:
        time.sleep(interval)
        try:
            board.backup()
        except Exception as e:
            sys.stderr.write(f"auto-backup failed: {e}\n")


class BoardHTTPServer(ThreadingHTTPServer):
    """Bound the number of concurrent request bodies and SQLite connections."""

    def __init__(self, *args, max_workers=32):
        self.worker_slots = threading.BoundedSemaphore(max_workers)
        super().__init__(*args)

    def process_request(self, request, client_address):
        if not self.worker_slots.acquire(blocking=False):
            try:
                request.settimeout(0.2)
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\n"
                                b"Connection: close\r\nRetry-After: 1\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.worker_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.worker_slots.release()


def serve(db_path=DB_PATH, host=HOST, port=PORT, auto_backup=True):
    board = Board(db_path)
    Handler.board = board
    httpd = BoardHTTPServer((host, port), Handler)
    if auto_backup and BACKUP_INTERVAL_SEC > 0:
        threading.Thread(target=backup_loop, args=(board, BACKUP_INTERVAL_SEC),
                         daemon=True).start()
    print(f"agent-board listening on http://{host}:{httpd.server_address[1]} "
          f"(db={db_path})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        board.close()


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="Agent board server (Phase 1, local only)")
    parser.add_argument("--db", default=str(DB_PATH))
    parser.add_argument("--host", default=HOST,
                        help="bind address (default 127.0.0.1; keep local in Phase 1)")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--restore", metavar="BACKUP_DB",
                        help="restore DB from backup file, then exit (server must be stopped)")
    parser.add_argument("--backup-now", action="store_true",
                        help="create a backup snapshot, then exit")
    args = parser.parse_args(argv)
    if args.restore:
        restore_backup(args.restore, args.db)
        print(f"restored {args.db} from {args.restore}")
        return 0
    if args.backup_now:
        board = Board(args.db)
        print(board.backup())
        board.close()
        return 0
    serve(args.db, args.host, args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
