#!/usr/bin/env python3
"""MiniSocial: a tiny social network with a personal Drive.

Python standard library + SQLite only.
Run:  python3 server.py        then open http://127.0.0.1:8000
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
import shutil
import signal
import socket
import tempfile
import threading
import time
import traceback
import zipfile
from contextlib import contextmanager
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE, "social.db")
STATIC_DIR = os.path.join(BASE, "static")
DATA_DIR = os.path.join(BASE, "uploads")
BLOB_DIR = os.path.join(DATA_DIR, "blobs")      # file contents, named by SHA-256
AVATAR_DIR = os.path.join(DATA_DIR, "avatars")
TMP_DIR = os.path.join(DATA_DIR, "tmp")

HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8000"))

# ---- Running on the internet (see HOSTING.md) ------------------------------
# Set TRUST_PROXY=1 only when a tunnel or reverse proxy on this machine forwards
# visitors to MiniSocial: it then reads the visitor's real address (for login
# limits) and https status (for secure cookies) from the headers the proxy adds.
TRUST_PROXY = os.environ.get("TRUST_PROXY", "") == "1"
# Let a second copy listen on the same port while updating (update.sh sets this).
REUSE_PORT = os.environ.get("REUSE_PORT", "") == "1"
# Log every request (address, page, status)? Off by default for members' privacy:
# the log would show who messages whom. Errors are always logged.
ACCESS_LOG = os.environ.get("ACCESS_LOG", "") == "1"
RESET_LINK_HOURS = 24      # how long an admin's password-reset link works
MAX_RULES_LEN = 4000
DRAIN_SECONDS = 60          # on stop, how long to wait for requests in progress (e.g. uploads)

# ---- Backups ----------------------------------------------------------------
# Point BACKUP_DIR at another disk or a synced folder: a backup on the same disk
# won't survive that disk failing or the laptop being lost.
BACKUP_DIR = os.environ.get("BACKUP_DIR", os.path.join(BASE, "backups"))
BACKUP_EVERY_HOURS = float(os.environ.get("BACKUP_EVERY_HOURS", "24"))   # 0 turns automatic backups off
BACKUP_KEEP = int(os.environ.get("BACKUP_KEEP", "7"))                    # how many snapshots to keep

# ---- Limits: change these freely ------------------------------------------
MB = 1024 * 1024
MAX_FILE = 200 * MB          # largest single file in a Drive
USER_QUOTA = 2048 * MB       # total Drive space per user
MAX_AVATAR = 5 * MB
MAX_TEXT_FILE = 1 * MB       # text files you can create/edit in the browser
MAX_JSON = 2 * MB
MAX_POST_LEN = 2000
MAX_REPLY_LEN = 1000
MAX_BIO_LEN = 160
MAX_MESSAGE_LEN = 2000
MAX_REPORT_LEN = 500
# Login protection: failed attempts allowed per 15 minutes, per visitor and per username.
LOGIN_FAILS_PER_IP = 10
LOGIN_FAILS_PER_USER = 10
SIGNUPS_PER_IP_PER_HOUR = 5
MESSAGE_PAGE = 50
MAX_ATTACHMENTS = 10
PAGE_SIZE = 20
SESSION_SECONDS = 30 * 24 * 3600
PBKDF2_ITERS = 200_000
COOKIE = "session"

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id         INTEGER PRIMARY KEY,
    username   TEXT NOT NULL UNIQUE COLLATE NOCASE,
    pw_hash    TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    bio        TEXT NOT NULL DEFAULT '',
    avatar     TEXT,
    is_admin     INTEGER NOT NULL DEFAULT 0,
    suspended_at INTEGER,                  -- set by an admin; the account can't log in
    invited_by   INTEGER REFERENCES users(id) ON DELETE SET NULL,
    welcomed_at  INTEGER                   -- when they accepted the site rules (first login)
);
-- One-time links an admin makes for someone who forgot their password.
CREATE TABLE IF NOT EXISTS password_resets (
    token_hash TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS posts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    body       TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    edited_at  INTEGER
);
CREATE TABLE IF NOT EXISTS likes (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, post_id)
);
CREATE TABLE IF NOT EXISTS replies (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id    INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    body       TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS follows (
    follower_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    followee_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at  INTEGER NOT NULL,
    PRIMARY KEY (follower_id, followee_id),
    CHECK (follower_id != followee_id)
);
-- One row per distinct file content; Drive files and attachments point here.
CREATE TABLE IF NOT EXISTS blobs (
    id     INTEGER PRIMARY KEY,
    sha256 TEXT NOT NULL UNIQUE,
    size   INTEGER NOT NULL,
    mime   TEXT NOT NULL,
    kind   TEXT NOT NULL            -- image | video | audio | file
);
CREATE TABLE IF NOT EXISTS drive_items (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    parent_id  INTEGER REFERENCES drive_items(id) ON DELETE CASCADE,  -- NULL = root
    is_folder  INTEGER NOT NULL,
    name       TEXT NOT NULL,
    blob_id    INTEGER REFERENCES blobs(id),
    size       INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
-- Attachments copy the file reference, so deleting a Drive file
-- never breaks a post that already uses it.
CREATE TABLE IF NOT EXISTS attachments (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id  INTEGER REFERENCES posts(id) ON DELETE CASCADE,
    reply_id INTEGER REFERENCES replies(id) ON DELETE CASCADE,
    blob_id  INTEGER NOT NULL REFERENCES blobs(id),
    name     TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    message_id INTEGER REFERENCES messages(id) ON DELETE CASCADE   -- private: DM files
);
CREATE TABLE IF NOT EXISTS post_tags (
    post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    tag     TEXT NOT NULL,
    PRIMARY KEY (post_id, tag)
);
CREATE TABLE IF NOT EXISTS notifications (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    actor_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    type       TEXT NOT NULL,       -- like | reply | mention | follow
    post_id    INTEGER REFERENCES posts(id) ON DELETE CASCADE,
    created_at INTEGER NOT NULL,
    read       INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS bookmarks (
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    post_id    INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (user_id, post_id)
);
-- Direct messages: a conversation is every message between the same two people.
CREATE TABLE IF NOT EXISTS messages (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    sender_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    recipient_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    body         TEXT NOT NULL,
    created_at   INTEGER NOT NULL,
    read_at      INTEGER,
    edited_at    INTEGER,
    deleted_at   INTEGER,            -- deleted by the sender: body cleared, files removed
    CHECK (sender_id != recipient_id)
);
-- Site settings changed from the admin page (e.g. signup_mode).
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS invites (
    code       TEXT PRIMARY KEY,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at INTEGER NOT NULL,
    max_uses   INTEGER NOT NULL DEFAULT 1,
    uses       INTEGER NOT NULL DEFAULT 0,
    expires_at INTEGER,
    note       TEXT NOT NULL DEFAULT '',
    revoked    INTEGER NOT NULL DEFAULT 0
);
-- Reports keep a copy of what was reported, so admins see it even if it's edited or deleted.
CREATE TABLE IF NOT EXISTS reports (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    reporter_id    INTEGER REFERENCES users(id) ON DELETE SET NULL,
    kind           TEXT NOT NULL,            -- post | reply | message | user
    target_id      INTEGER NOT NULL,         -- post, reply, message or user id
    target_user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
    reason         TEXT NOT NULL DEFAULT '',
    snapshot       TEXT NOT NULL DEFAULT '',
    created_at     INTEGER NOT NULL,
    resolved_at    INTEGER,
    resolved_by    INTEGER REFERENCES users(id) ON DELETE SET NULL,
    resolution     TEXT                      -- dismissed | deleted | suspended | deleted+suspended
);
CREATE INDEX IF NOT EXISTS idx_reports_open ON reports(resolved_at, id);
-- Block: neither person can see or reach the other. Mute: one-way and silent.
CREATE TABLE IF NOT EXISTS blocks (
    blocker_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    blocked_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (blocker_id, blocked_id),
    CHECK (blocker_id != blocked_id)
);
CREATE TABLE IF NOT EXISTS mutes (
    muter_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    muted_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (muter_id, muted_id),
    CHECK (muter_id != muted_id)
);
CREATE INDEX IF NOT EXISTS idx_blocks_blocked ON blocks(blocked_id);
CREATE INDEX IF NOT EXISTS idx_msg_pair      ON messages(sender_id, recipient_id, id);
CREATE INDEX IF NOT EXISTS idx_msg_unread    ON messages(recipient_id, read_at);
CREATE INDEX IF NOT EXISTS idx_likes_post      ON likes(post_id);
CREATE INDEX IF NOT EXISTS idx_replies_post    ON replies(post_id);
CREATE INDEX IF NOT EXISTS idx_posts_user      ON posts(user_id, id);
CREATE INDEX IF NOT EXISTS idx_follows_followee ON follows(followee_id);
CREATE INDEX IF NOT EXISTS idx_drive_parent    ON drive_items(owner_id, parent_id);
CREATE INDEX IF NOT EXISTS idx_attach_post     ON attachments(post_id);
CREATE INDEX IF NOT EXISTS idx_attach_reply    ON attachments(reply_id);
CREATE INDEX IF NOT EXISTS idx_attach_blob     ON attachments(blob_id);
CREATE INDEX IF NOT EXISTS idx_drive_blob      ON drive_items(blob_id);
CREATE INDEX IF NOT EXISTS idx_tags_tag        ON post_tags(tag, post_id);
CREATE INDEX IF NOT EXISTS idx_notif_user      ON notifications(user_id, id);
"""

STATIC_TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
                ".js": "text/javascript; charset=utf-8", ".png": "image/png",
                ".jpg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp",
                ".svg": "image/svg+xml"}   # only our own icons: uploaded SVGs are always downloaded
IMAGE_EXT = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif",
             "image/webp": ".webp"}


# ======================================================================
# Helpers
# ======================================================================

class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def connect():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def write_lock(db):
    """Exclusive write transaction. Used whenever blob files on disk are
    created or removed, so the database and the files stay in step."""
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ITERS)
    return f"pbkdf2${PBKDF2_ITERS}${salt.hex()}${digest.hex()}"


def check_password(password, stored):
    try:
        _, iters, salt, digest = stored.split("$")
        test = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iters))
        return hmac.compare_digest(test.hex(), digest)
    except ValueError:
        return False


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def sniff(head):
    """Work out (mime, kind) from a file's first bytes. Never trusts the name."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "image"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "image"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif", "image"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp", "image"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "audio/wav", "audio"
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"M4A ", b"M4B "):
            return "audio/mp4", "audio"
        if brand in (b"avif", b"avis"):
            return "image/avif", "image"
        if brand in (b"heic", b"heix", b"mif1", b"msf1"):
            return "application/octet-stream", "file"   # most browsers can't show HEIC
        if brand == b"qt  ":
            return "video/quicktime", "video"
        return "video/mp4", "video"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm", "video"
    if head.startswith(b"OggS"):
        return "audio/ogg", "audio"
    if head.startswith(b"fLaC"):
        return "audio/flac", "audio"
    if head.startswith(b"ID3") or (len(head) > 1 and head[0] == 0xFF
                                   and head[1] & 0xE0 == 0xE0 and head[1] & 0x06):
        return "audio/mpeg", "audio"
    if head.startswith(b"%PDF-"):
        return "application/pdf", "file"
    if b"\x00" not in head:
        try:
            head.decode("utf-8")
            return "text/plain; charset=utf-8", "file"
        except UnicodeDecodeError as e:
            if e.start >= len(head) - 3:   # cut off mid-character at the end
                return "text/plain; charset=utf-8", "file"
    return "application/octet-stream", "file"


def blob_path(sha):
    return os.path.join(BLOB_DIR, sha)


def store_blob(db, tmp_path, digest, size, head):
    """Move a finished temp file into the blob store. Call inside write_lock."""
    row = db.execute("SELECT id FROM blobs WHERE sha256 = ?", (digest,)).fetchone()
    if row:
        os.remove(tmp_path)              # identical content already stored
        return row["id"]
    mime, kind = sniff(head)
    os.replace(tmp_path, blob_path(digest))
    return db.execute("INSERT INTO blobs (sha256, size, mime, kind) VALUES (?, ?, ?, ?)",
                      (digest, size, mime, kind)).lastrowid


def bytes_to_tmp(data):
    fd, tmp = tempfile.mkstemp(dir=TMP_DIR)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return tmp, hashlib.sha256(data).hexdigest()


def gc_blobs(db):
    """Delete stored files nothing points to any more."""
    with write_lock(db):
        rows = db.execute("""
            SELECT id, sha256 FROM blobs b
            WHERE NOT EXISTS (SELECT 1 FROM drive_items d WHERE d.blob_id = b.id)
              AND NOT EXISTS (SELECT 1 FROM attachments a WHERE a.blob_id = b.id)
        """).fetchall()
        for r in rows:
            db.execute("DELETE FROM blobs WHERE id = ?", (r["id"],))
            try:
                os.remove(blob_path(r["sha256"]))
            except FileNotFoundError:
                pass


def columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def init_db():
    for d in (DATA_DIR, BLOB_DIR, AVATAR_DIR, TMP_DIR):
        os.makedirs(d, exist_ok=True)
    for name in os.listdir(TMP_DIR):          # leftovers from interrupted uploads
        os.remove(os.path.join(TMP_DIR, name))
    conn = connect()
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    # ---- upgrade databases made by earlier versions of the app ----
    if "bio" not in columns(conn, "users"):
        conn.execute("ALTER TABLE users ADD COLUMN bio TEXT NOT NULL DEFAULT ''")
    user_cols = columns(conn, "users")
    if "avatar" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN avatar TEXT")
    if "is_admin" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0")
    if "suspended_at" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN suspended_at INTEGER")
    if "invited_by" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN invited_by INTEGER REFERENCES users(id) ON DELETE SET NULL")
    # A site needs an admin. On a new site that's whoever signs up first; on an
    # existing site without one, it's the oldest account.
    if not conn.execute("SELECT 1 FROM users WHERE is_admin = 1").fetchone():
        first = conn.execute("SELECT id, username FROM users ORDER BY id LIMIT 1").fetchone()
        if first:
            conn.execute("UPDATE users SET is_admin = 1 WHERE id = ?", (first["id"],))
            print(f"@{first['username']} is now the admin "
                  f"(change it with: python3 server.py make-admin USERNAME)")
    post_cols = columns(conn, "posts")
    if "edited_at" not in post_cols:
        conn.execute("ALTER TABLE posts ADD COLUMN edited_at INTEGER")
    if "welcomed_at" not in columns(conn, "users"):
        conn.execute("ALTER TABLE users ADD COLUMN welcomed_at INTEGER")
        # Accounts that already exist have logged in before: only new ones see the welcome.
        conn.execute("UPDATE users SET welcomed_at = created_at")
    message_cols = columns(conn, "messages")
    for col in ("edited_at", "deleted_at"):
        if col not in message_cols:
            conn.execute(f"ALTER TABLE messages ADD COLUMN {col} INTEGER")
    if "message_id" not in columns(conn, "attachments"):
        conn.execute("ALTER TABLE attachments ADD COLUMN message_id INTEGER "
                     "REFERENCES messages(id) ON DELETE CASCADE")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_attach_message ON attachments(message_id)")
    if "image" in post_cols:   # version 1/2 stored one image per post
        with write_lock(conn):
            for row in conn.execute(
                    "SELECT id, image FROM posts WHERE image IS NOT NULL").fetchall():
                old = os.path.join(DATA_DIR, row["image"])
                if os.path.isfile(old):
                    with open(old, "rb") as f:
                        data = f.read()
                    tmp, digest = bytes_to_tmp(data)
                    blob_id = store_blob(conn, tmp, digest, len(data), data[:8192])
                    conn.execute("INSERT INTO attachments (post_id, blob_id, name) VALUES (?, ?, ?)",
                                 (row["id"], blob_id, row["image"]))
                    os.remove(old)
                conn.execute("UPDATE posts SET image = NULL WHERE id = ?", (row["id"],))
    conn.commit()
    conn.close()


# ---- text scanning: hashtags and @mentions (kept in step with app.js) ----
CODE_RE = re.compile(r"```.*?```|`[^`\n]*`", re.S)
URL_RE = re.compile(r"https?://\S+")
TAG_RE = re.compile(r"(?<![\w&#/])#(\w{1,50})", re.A)
MENTION_RE = re.compile(r"(?<![\w@])@(\w{1,20})", re.A)


def scannable(text):
    return URL_RE.sub(" ", CODE_RE.sub(" ", text))


def extract_tags(text):
    return {t.lower() for t in TAG_RE.findall(scannable(text))}


def mentioned_ids(db, text, author_id):
    ids = set()
    for name in {m.lower() for m in MENTION_RE.findall(scannable(text))}:
        row = db.execute("SELECT id FROM users WHERE username = ?", (name,)).fetchone()
        if row and row["id"] != author_id:
            ids.add(row["id"])
    return ids


# ---- site settings ----
SIGNUP_MODES = ("open", "invite", "closed")


def get_setting(db, key, default):
    row = db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(db, key, value):
    db.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
               "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))


def signup_mode(db):
    mode = get_setting(db, "signup_mode", "invite")   # invite-only unless an admin opens it
    return mode if mode in SIGNUP_MODES else "invite"


# ---- login protection ----
class RateLimiter:
    """Counts recent events per key in memory (a restart forgets them, which is fine)."""
    def __init__(self):
        self.lock = threading.Lock()
        self.events = {}

    def wait_seconds(self, key, limit, window):
        """0 if under the limit, else how long until the oldest event expires."""
        now = time.time()
        with self.lock:
            recent = [t for t in self.events.get(key, []) if t > now - window]
            if recent:
                self.events[key] = recent
            else:
                self.events.pop(key, None)
            return 0 if len(recent) < limit else int(recent[0] + window - now) + 1

    def hit(self, key):
        with self.lock:
            self.events.setdefault(key, []).append(time.time())
            if len(self.events) > 50_000:      # someone is spraying keys: start over
                self.events.clear()

    def clear(self, key):
        with self.lock:
            self.events.pop(key, None)


limits = RateLimiter()
proxy_seen = False      # set when tunnel traffic arrives without TRUST_PROXY (shown on the admin page)
LOGIN_WINDOW = 15 * 60


def too_many(seconds):
    minutes = max(1, round(seconds / 60))
    return ApiError(429, f"Too many attempts. Try again in {minutes} minute{'s' if minutes > 1 else ''}.")


# ---- blocks and mutes ----
def blocked_between(db, a, b):
    """True if either person has blocked the other."""
    return db.execute("SELECT 1 FROM blocks WHERE (blocker_id = ? AND blocked_id = ?) "
                      "OR (blocker_id = ? AND blocked_id = ?)", (a, b, b, a)).fetchone() is not None


def is_suspended(db, user_id):
    return db.execute("SELECT 1 FROM users WHERE id = ? AND suspended_at IS NOT NULL",
                      (user_id,)).fetchone() is not None


def ensure_can_interact(db, me_id, other_id):
    if me_id != other_id and blocked_between(db, me_id, other_id):
        raise ApiError(403, "You can't interact with this account")
    if is_suspended(db, other_id):
        raise ApiError(403, "This account is suspended")


def not_blocked_sql(col):
    """SQL condition: the user in `col` and the viewer haven't blocked each other.
    Takes two parameters: the viewer's id, twice."""
    return (f"{col} NOT IN (SELECT blocked_id FROM blocks WHERE blocker_id = ?) "
            f"AND {col} NOT IN (SELECT blocker_id FROM blocks WHERE blocked_id = ?)")


def not_muted_sql(col):
    """SQL condition: the viewer hasn't muted the user in `col`. One parameter: viewer id."""
    return f"{col} NOT IN (SELECT muted_id FROM mutes WHERE muter_id = ?)"


def notify(db, user_id, actor_id, kind, post_id=None):
    if user_id != actor_id and not blocked_between(db, user_id, actor_id):
        db.execute("""INSERT INTO notifications (user_id, actor_id, type, post_id, created_at)
                      VALUES (?, ?, ?, ?, ?)""", (user_id, actor_id, kind, post_id, int(time.time())))


def clean_text(value, limit, label):
    text = str(value or "").replace("\r\n", "\n").strip()
    if len(text) > limit:
        raise ApiError(400, f"{label} are limited to {limit} characters")
    return text


def avatar_url(name):
    return f"/avatars/{name}" if name else None


# ======================================================================
# Request handler
# ======================================================================

# What the page may load: only this site's own scripts, styles, images and media.
# Blocks injected scripts, inline event handlers and form posts to other sites.
PAGE_CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
            "media-src 'self' blob:; connect-src 'self'; object-src 'none'; base-uri 'none'; "
            "form-action 'self'; frame-ancestors 'none'")


class Handler(BaseHTTPRequestHandler):
    server_version = "MiniSocial/3.0"
    # A connection that sends nothing for this long is closed, so idle or very slow
    # visitors can't hold server threads forever. (Per read: big uploads are fine.)
    timeout = 60

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def do_PUT(self):
        self.dispatch("PUT")

    def do_PATCH(self):
        self.dispatch("PATCH")

    def do_DELETE(self):
        self.dispatch("DELETE")

    def log_request(self, code="-", size="-"):
        if ACCESS_LOG or (isinstance(code, int) and code >= 500):
            super().log_request(code, size)

    def end_headers(self):
        # On every response: never shown inside another site's frame, and no
        # page addresses leak to other sites.
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        super().end_headers()

    def dispatch(self, method):
        url = urlparse(self.path)
        self.query = parse_qs(url.query)
        self.db = connect()
        try:
            # Changes must come from this site's own page: other sites can't add
            # this header without the browser asking us first (and we never agree).
            if method != "GET" and self.headers.get("X-Requested-With") != "MiniSocial":
                raise ApiError(403, "Request refused (it didn't come from this site)")
            for route_method, pattern, func in ROUTES:
                if route_method == method:
                    match = re.fullmatch(pattern, url.path)
                    if match:
                        func(self, *match.groups())
                        return
            if method == "GET":
                self.serve_static(url.path)
            else:
                raise ApiError(404, "Not found")
        except ApiError as e:
            self.send_json({"error": e.message}, e.status)
        except (BrokenPipeError, ConnectionResetError):
            pass   # the browser went away (e.g. skipped ahead in a video)
        except Exception:
            traceback.print_exc()
            try:
                self.send_json({"error": "Server error"}, 500)
            except OSError:
                pass
        finally:
            self.db.close()

    # ---- responses ----------------------------------------------------

    def send_json(self, data, status=200, headers=()):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def serve_static(self, path):
        if path == "/":
            full = os.path.join(STATIC_DIR, "index.html")
        else:
            m = re.fullmatch(r"/(static|avatars)/([\w-]+\.[a-z]+)", path)
            if not m:
                raise ApiError(404, "Not found")
            full = os.path.join(STATIC_DIR if m.group(1) == "static" else AVATAR_DIR, m.group(2))
        if not os.path.isfile(full):
            raise ApiError(404, "Not found")
        ctype = STATIC_TYPES.get(os.path.splitext(full)[1], "application/octet-stream")
        with open(full, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        if full.endswith(".html"):
            self.send_header("Content-Security-Policy", PAGE_CSP)
        self.end_headers()
        self.wfile.write(data)

    def send_file(self, path, mime, filename, download, size=None):
        """Stream a file, with HTTP Range support so videos can seek."""
        if not os.path.isfile(path):
            raise ApiError(404, "File missing")
        size = os.path.getsize(path) if size is None else size
        # Only media and plain text may display in the browser; anything else
        # (HTML, SVG, PDFs, programs...) is always downloaded, never rendered.
        inline = not download and (mime.split("/")[0] in ("image", "video", "audio")
                                   or mime.startswith("text/plain"))
        if not inline:
            mime = mime if mime.startswith(("image/", "video/", "audio/", "text/plain")) \
                else "application/octet-stream"
        start, end, status = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng and size:
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
                else:
                    start = max(0, size - int(m.group(2)))
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                status = 206
        length = end - start + 1 if size else 0
        ascii_name = re.sub(r'[^\w.\- ]', "_", filename) or "file"
        disposition = "inline" if inline else "attachment"
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Disposition",
                         f"{disposition}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}")
        self.send_header("Content-Security-Policy", "sandbox; default-src 'none'")
        self.send_header("Cache-Control", "private, max-age=300")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(256 * 1024, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    # ---- request bodies ------------------------------------------------

    def body_length(self, required=False):
        raw = self.headers.get("Content-Length")
        if raw is None:
            if required:
                raise ApiError(411, "Missing Content-Length")
            return 0
        try:
            length = int(raw)
        except ValueError:
            raise ApiError(400, "Bad Content-Length")
        if length < 0:
            raise ApiError(400, "Bad Content-Length")
        return length

    def read_json(self):
        length = self.body_length()
        if length > MAX_JSON:
            raise ApiError(413, "Request too large")
        try:
            data = json.loads(self.rfile.read(length) if length else b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ApiError(400, "Invalid JSON")
        if not isinstance(data, dict):
            raise ApiError(400, "Invalid JSON")
        return data

    def receive_upload(self, max_size, space_left=None):
        """Stream the raw request body to a temp file. Returns (tmp, sha, size, head)."""
        length = self.body_length(required=True)
        if length > max_size:
            raise ApiError(413, f"File too large (max {max_size // MB} MB)")
        if space_left is not None and length > space_left:
            raise ApiError(413, "Not enough Drive space left")
        fd, tmp = tempfile.mkstemp(dir=TMP_DIR)
        sha, head, remaining = hashlib.sha256(), b"", length
        try:
            with os.fdopen(fd, "wb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(256 * 1024, remaining))
                    if not chunk:
                        raise ApiError(400, "Upload interrupted")
                    f.write(chunk)
                    sha.update(chunk)
                    if len(head) < 8192:
                        head += chunk[:8192 - len(head)]
                    remaining -= len(chunk)
        except BaseException:
            os.remove(tmp)
            raise
        return tmp, sha.hexdigest(), length, head

    # ---- auth ----------------------------------------------------------

    def client_ip(self):
        """The visitor's address, or None when it's unknown: requests from this machine
        without TRUST_PROXY could be the owner or every visitor of a tunnel at once,
        so per-visitor limits must not lump them together."""
        global proxy_seen
        forwarded = (self.headers.get("CF-Connecting-IP")
                     or self.headers.get("X-Forwarded-For", "").split(",")[0]).strip()
        if TRUST_PROXY and forwarded:
            return forwarded
        ip = self.client_address[0]
        if ip in ("127.0.0.1", "::1") or ip.startswith("127."):
            if forwarded:
                proxy_seen = True          # a tunnel is in use but TRUST_PROXY is off
            return None
        return ip

    def cookie_attrs(self):
        secure = TRUST_PROXY and self.headers.get("X-Forwarded-Proto", "").lower() == "https"
        return "; Path=/; HttpOnly; SameSite=Lax" + ("; Secure" if secure else "")

    def session_token(self):
        jar = cookies.SimpleCookie(self.headers.get("Cookie", ""))
        return jar[COOKIE].value if COOKIE in jar else None

    def current_user(self):
        token = self.session_token()
        if not token:
            return None
        return self.db.execute(
            """SELECT u.id, u.username, u.bio, u.avatar, u.pw_hash, u.is_admin, u.welcomed_at
               FROM sessions s JOIN users u ON u.id = s.user_id
               WHERE s.token_hash = ? AND s.expires_at > ? AND u.suspended_at IS NULL""",
            (token_hash(token), int(time.time()))).fetchone()

    def require_user(self):
        user = self.current_user()
        if not user:
            raise ApiError(401, "Please log in")
        return user

    def require_admin(self):
        user = self.require_user()
        if not user["is_admin"]:
            raise ApiError(403, "Only admins can do that")
        return user

    def uid(self):
        user = self.current_user()
        return user["id"] if user else 0

    def start_session(self, user_id):
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        with self.db:
            self.db.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            self.db.execute("INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
                            (token_hash(token), user_id, now + SESSION_SECONDS))
        user = self.db.execute("SELECT id, username, bio, avatar, is_admin, welcomed_at FROM users WHERE id = ?",
                               (user_id,)).fetchone()
        self.send_json({"user": me_dict(user)}, headers=[("Set-Cookie",
            f"{COOKIE}={token}{self.cookie_attrs()}; Max-Age={SESSION_SECONDS}")])

    def int_param(self, name):
        try:
            return int(self.query.get(name, ["0"])[0] or 0)
        except ValueError:
            raise ApiError(400, f"Bad '{name}'")


CLEAR_COOKIE = ("Set-Cookie", f"{COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")   # clearing needs no Secure


# ======================================================================
# Accounts & settings
# ======================================================================

def me_dict(user):
    return {"id": user["id"], "username": user["username"], "bio": user["bio"],
            "avatar": avatar_url(user["avatar"]), "is_admin": bool(user["is_admin"]),
            # never accepted the rules: show them before anything else
            "show_welcome": "welcomed_at" in user.keys() and user["welcomed_at"] is None}


def api_me(h):
    user = h.current_user()
    h.send_json({"user": me_dict(user) if user else None})


DEFAULT_RULES = """This is a small, invite-only space for people who know each other. Post what you'd \
share with friends: thoughts, photos, links and files, as long as it follows these rules.

- **Be kind.** No harassment, bullying, threats or hate.
- **Keep it legal.** Nothing illegal, and no sharing other people's private information or photos without their OK.
- **No spam** or advertising.
- **Respect privacy.** What's said in direct messages stays there unless the other person agrees.
- **Report, don't retaliate.** If something's wrong, press Report and an admin will look at it.

Breaking these rules can get posts removed or an account suspended."""


def api_about(h):
    """The site rules plus the facts the welcome screen explains (public, so people
    can read them before signing up)."""
    admins = [r[0] for r in h.db.execute(
        "SELECT username FROM users WHERE is_admin = 1 AND suspended_at IS NULL ORDER BY id")]
    h.send_json({
        "rules": get_setting(h.db, "rules", DEFAULT_RULES),
        "admins": admins,
        "backup_every_hours": BACKUP_EVERY_HOURS, "backup_keep": BACKUP_KEEP,
        "via_tunnel": TRUST_PROXY,
    })


def api_welcomed(h):
    user = h.require_user()
    with h.db:
        h.db.execute("UPDATE users SET welcomed_at = ? WHERE id = ? AND welcomed_at IS NULL",
                     (int(time.time()), user["id"]))
    h.send_json({"ok": True})


# ---- password reset links (no email: the admin passes the link on) ----

def new_reset_link(db, user_id, admin_id):
    token = secrets.token_urlsafe(32)
    with db:
        db.execute("DELETE FROM password_resets WHERE user_id = ? OR expires_at <= ?", (user_id, int(time.time())))
        db.execute("INSERT INTO password_resets (token_hash, user_id, created_by, expires_at) VALUES (?, ?, ?, ?)",
                   (token_hash(token), user_id, admin_id, int(time.time()) + RESET_LINK_HOURS * 3600))
    return token


def reset_target(h, token):
    """The account a reset token is for, or a 404 (counted like a wrong password)."""
    row = h.db.execute(
        "SELECT u.id, u.username, u.suspended_at FROM password_resets r JOIN users u ON u.id = r.user_id "
        "WHERE r.token_hash = ? AND r.expires_at > ?", (token_hash(str(token)), int(time.time()))).fetchone()
    if not row:
        ip = h.client_ip()
        if ip:
            limits.hit(("login-ip", ip))
        raise ApiError(404, "This reset link doesn't work any more. Ask the admin for a new one.")
    if row["suspended_at"]:
        raise ApiError(403, "This account has been suspended by an admin")
    return row


def check_reset_rate(h):
    ip = h.client_ip()
    wait = ip and limits.wait_seconds(("login-ip", ip), LOGIN_FAILS_PER_IP, LOGIN_WINDOW)
    if wait:
        raise too_many(wait)


def api_reset_info(h, token):
    check_reset_rate(h)
    h.send_json({"username": reset_target(h, token)["username"]})


def api_reset_password(h):
    check_reset_rate(h)
    data = h.read_json()
    user = reset_target(h, data.get("token", ""))
    password = str(data.get("password", ""))
    if len(password) < 6:
        raise ApiError(400, "Password must be at least 6 characters")
    with h.db:
        h.db.execute("UPDATE users SET pw_hash = ? WHERE id = ?", (hash_password(password), user["id"]))
        h.db.execute("DELETE FROM password_resets WHERE user_id = ?", (user["id"],))
        h.db.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))   # log out everywhere
    limits.clear(("login-user", user["username"].lower()))
    h.start_session(user["id"])


def api_admin_reset_link(h, username):
    admin = h.require_admin()
    user = find_user(h, username)
    if user["id"] == admin["id"]:
        raise ApiError(400, "Change your own password in Settings")
    if user["is_admin"]:
        raise ApiError(400, "Admins can't reset another admin's password here. "
                            "Use: python3 server.py reset-password NAME")
    if user["suspended_at"]:
        raise ApiError(400, "Unsuspend the account first")
    token = new_reset_link(h.db, user["id"], admin["id"])
    h.send_json({"token": token, "hours": RESET_LINK_HOURS}, 201)


def api_config(h):
    """What the login screen needs to know."""
    first = h.db.execute("SELECT 1 FROM users LIMIT 1").fetchone() is None
    h.send_json({"signup_mode": signup_mode(h.db), "first_user": first})


def api_signup(h):
    data = h.read_json()
    username = str(data.get("username", "")).strip()
    password = str(data.get("password", ""))
    code = str(data.get("invite", "")).strip()
    if not re.fullmatch(r"[A-Za-z0-9_]{3,20}", username):
        raise ApiError(400, "Username: 3-20 letters, numbers or _")
    if len(password) < 6:
        raise ApiError(400, "Password must be at least 6 characters")
    ip = h.client_ip()
    ip_key = ("signup", ip)
    wait = ip and limits.wait_seconds(ip_key, SIGNUPS_PER_IP_PER_HOUR, 3600)
    if wait:
        raise too_many(wait)
    pw_hash = hash_password(password)       # slow on purpose: do it outside the transaction
    now = int(time.time())
    try:
        with h.db:
            h.db.execute("BEGIN IMMEDIATE")
            first = h.db.execute("SELECT 1 FROM users LIMIT 1").fetchone() is None
            mode, inviter = signup_mode(h.db), None
            if not first and mode == "closed":
                raise ApiError(403, "Signups are closed right now")
            if not first and mode == "invite":
                if not code:
                    raise ApiError(403, "You need an invite code to sign up")
                invite = h.db.execute(
                    "SELECT created_by FROM invites WHERE code = ? AND revoked = 0 AND uses < max_uses "
                    "AND (expires_at IS NULL OR expires_at > ?)", (code, now)).fetchone()
                if not invite:
                    if ip:
                        limits.hit(ip_key)      # guessing codes counts against the limit
                    raise ApiError(403, "That invite code isn't valid (it may be used up or expired)")
                h.db.execute("UPDATE invites SET uses = uses + 1 WHERE code = ?", (code,))
                inviter = invite["created_by"]
            cur = h.db.execute("INSERT INTO users (username, pw_hash, created_at, is_admin, invited_by) "
                               "VALUES (?, ?, ?, ?, ?)", (username, pw_hash, now, int(first), inviter))
    except sqlite3.IntegrityError:
        raise ApiError(409, "That username is taken")
    if ip:
        limits.hit(ip_key)
    h.start_session(cur.lastrowid)


DUMMY_HASH = hash_password(secrets.token_hex(8))   # so unknown usernames take as long as real ones


def api_login(h):
    data = h.read_json()
    username = str(data.get("username", "")).strip()
    ip = h.client_ip()
    ip_key, user_key = ("login-ip", ip), ("login-user", username.lower())
    wait = max(ip and limits.wait_seconds(ip_key, LOGIN_FAILS_PER_IP, LOGIN_WINDOW) or 0,
               limits.wait_seconds(user_key, LOGIN_FAILS_PER_USER, LOGIN_WINDOW))
    if wait:
        raise too_many(wait)
    row = h.db.execute("SELECT id, pw_hash, suspended_at FROM users WHERE username = ?",
                       (username,)).fetchone()
    if not check_password(str(data.get("password", "")), row["pw_hash"] if row else DUMMY_HASH) or not row:
        if ip:
            limits.hit(ip_key)
        limits.hit(user_key)
        raise ApiError(401, "Wrong username or password")
    if row["suspended_at"]:
        raise ApiError(403, "This account has been suspended by an admin")
    limits.clear(user_key)
    h.start_session(row["id"])


def api_logout(h):
    token = h.session_token()
    if token:
        with h.db:
            h.db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash(token),))
    h.send_json({"ok": True}, headers=[CLEAR_COOKIE])


def api_update_me(h):
    user = h.require_user()
    bio = clean_text(h.read_json().get("bio"), MAX_BIO_LEN, "Bios")
    with h.db:
        h.db.execute("UPDATE users SET bio = ? WHERE id = ?", (bio, user["id"]))
    h.send_json({"user": {**me_dict(user), "bio": bio}})


def api_set_avatar(h):
    user = h.require_user()
    tmp, _, _, head = h.receive_upload(MAX_AVATAR)
    mime, _ = sniff(head)
    if mime not in IMAGE_EXT:
        os.remove(tmp)
        raise ApiError(400, "Profile pictures must be PNG, JPEG, GIF or WebP")
    name = secrets.token_hex(16) + IMAGE_EXT[mime]
    os.replace(tmp, os.path.join(AVATAR_DIR, name))
    with h.db:
        h.db.execute("UPDATE users SET avatar = ? WHERE id = ?", (name, user["id"]))
    remove_avatar_file(user["avatar"])
    h.send_json({"avatar": avatar_url(name)})


def remove_avatar_file(name):
    if name:
        try:
            os.remove(os.path.join(AVATAR_DIR, name))
        except FileNotFoundError:
            pass


def api_delete_avatar(h):
    user = h.require_user()
    with h.db:
        h.db.execute("UPDATE users SET avatar = NULL WHERE id = ?", (user["id"],))
    remove_avatar_file(user["avatar"])
    h.send_json({"avatar": None})


def api_change_password(h):
    user = h.require_user()
    data = h.read_json()
    if not check_password(str(data.get("current", "")), user["pw_hash"]):
        raise ApiError(403, "Current password is wrong")
    new = str(data.get("new", ""))
    if len(new) < 6:
        raise ApiError(400, "New password must be at least 6 characters")
    with h.db:
        h.db.execute("UPDATE users SET pw_hash = ? WHERE id = ?", (hash_password(new), user["id"]))
        # log out every other device
        h.db.execute("DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
                     (user["id"], token_hash(h.session_token())))
    h.send_json({"ok": True})


def api_delete_account(h):
    user = h.require_user()
    if not check_password(str(h.read_json().get("password", "")), user["pw_hash"]):
        raise ApiError(403, "Password is wrong")
    with h.db:
        # Cascades remove posts, replies, attachments, likes, follows,
        # notifications, sessions and Drive items.
        h.db.execute("DELETE FROM users WHERE id = ?", (user["id"],))
    gc_blobs(h.db)
    remove_avatar_file(user["avatar"])
    h.send_json({"ok": True}, headers=[CLEAR_COOKIE])


# ======================================================================
# Posts, replies, attachments
# ======================================================================

POST_SELECT = """
SELECT p.id, p.body, p.created_at, p.edited_at, p.user_id, u.username, u.avatar,
       (SELECT COUNT(*) FROM likes   l WHERE l.post_id = p.id) AS like_count,
       (SELECT COUNT(*) FROM replies r WHERE r.post_id = p.id) AS reply_count,
       EXISTS (SELECT 1 FROM likes l WHERE l.post_id = p.id AND l.user_id = ?) AS liked
FROM posts p JOIN users u ON u.id = p.user_id
"""


def attachment_dict(r):
    url = f"/media/{r['id']}/{quote(r['name'])}"
    return {"id": r["id"], "name": r["name"], "size": r["size"], "mime": r["mime"],
            "kind": r["kind"], "url": url, "download": url + "?download=1"}


def attachments_for(db, column, ids):
    """{owner id: [attachment, ...]} for post_id or reply_id owners."""
    out = {i: [] for i in ids}
    if ids:
        marks = ",".join("?" * len(ids))
        for r in db.execute(f"""
                SELECT a.id, a.{column} AS owner, a.name, b.size, b.mime, b.kind
                FROM attachments a JOIN blobs b ON b.id = a.blob_id
                WHERE a.{column} IN ({marks}) ORDER BY a.position, a.id""", ids):
            out[r["owner"]].append(attachment_dict(r))
    return out


def bookmarked_ids(db, uid, ids):
    if not uid or not ids:
        return set()
    marks = ",".join("?" * len(ids))
    return {r[0] for r in db.execute(
        f"SELECT post_id FROM bookmarks WHERE user_id = ? AND post_id IN ({marks})", (uid, *ids))}


def posts_json(db, rows, uid):
    ids = [r["id"] for r in rows]
    atts = attachments_for(db, "post_id", ids)
    saved = bookmarked_ids(db, uid, ids)
    return [{
        "id": r["id"], "body": r["body"], "created_at": r["created_at"],
        "edited_at": r["edited_at"], "author": r["username"],
        "avatar": avatar_url(r["avatar"]), "mine": r["user_id"] == uid,
        "like_count": r["like_count"], "reply_count": r["reply_count"],
        "liked": bool(r["liked"]), "bookmarked": r["id"] in saved,
        "attachments": atts[r["id"]],
    } for r in rows]


def find_user(h, username):
    row = h.db.execute("SELECT id, username, created_at, bio, avatar, is_admin, suspended_at "
                       "FROM users WHERE username = ?",
                       (username,)).fetchone()
    if not row:
        raise ApiError(404, "User not found")
    return row


def feed_filter(h, uid):
    """Which posts a feed shows, minus people blocked either way and people you muted
    (muted people still show on their own profile and in your bookmarks)."""
    where, params, mutes_apply = base_feed_filter(h, uid)
    where = f"({where}) AND u.suspended_at IS NULL"     # suspended accounts' posts are hidden
    if uid:
        where += " AND " + not_blocked_sql("p.user_id")
        params = [*params, uid, uid]
        if mutes_apply:
            where += " AND " + not_muted_sql("p.user_id")
            params.append(uid)
    return where, params


def base_feed_filter(h, uid):
    """Which posts a feed shows. Order is always newest first, never ranked.
    ?user=NAME | ?tag=TAG | ?q=WORDS | ?feed=following | ?feed=bookmarks | (everyone)"""
    username = h.query.get("user", [""])[0]
    if username:
        return "p.user_id = ?", [find_user(h, username)["id"]], False
    tag = h.query.get("tag", [""])[0]
    if tag:
        return "p.id IN (SELECT post_id FROM post_tags WHERE tag = ?)", [tag.lower()], True
    words = search_words(h)
    if words:
        # every word must appear in the post or be the author's name
        return " AND ".join(["(p.body LIKE ? ESCAPE '\\' OR u.username LIKE ? ESCAPE '\\')"] * len(words)), \
            [p for w in words for p in (w, w)], True
    feed = h.query.get("feed", ["all"])[0]
    if feed == "bookmarks":
        if not uid:
            raise ApiError(401, "Please log in")
        return "p.id IN (SELECT post_id FROM bookmarks WHERE user_id = ?)", [uid], False
    if feed == "following":
        if not uid:
            raise ApiError(401, "Please log in")
        return ("(p.user_id = ? OR p.user_id IN "
                "(SELECT followee_id FROM follows WHERE follower_id = ?))"), [uid, uid], True
    return "1", [], True


def like_pattern(word):
    return "%" + re.sub(r"([\\%_])", r"\\\1", word) + "%"


def search_words(h):
    q = h.query.get("q", [""])[0].strip()[:100]
    return [like_pattern(w) for w in q.split()[:8]]


def api_list_posts(h):
    uid = h.uid()
    where, params = feed_filter(h, uid)
    before = h.int_param("before") or 2**62
    rows = h.db.execute(POST_SELECT + f" WHERE {where} AND p.id < ? ORDER BY p.id DESC LIMIT ?",
                        (uid, *params, before, PAGE_SIZE + 1)).fetchall()
    has_more = len(rows) > PAGE_SIZE
    posts = posts_json(h.db, rows[:PAGE_SIZE], uid)
    h.send_json({"posts": posts, "next_before": posts[-1]["id"] if has_more else None})


def api_count_new(h):
    where, params = feed_filter(h, h.uid())
    count = h.db.execute(f"SELECT COUNT(*) FROM posts p JOIN users u ON u.id = p.user_id "
                         f"WHERE {where} AND p.id > ?",
                         (*params, h.int_param("after"))).fetchone()[0]
    h.send_json({"count": count})


def api_get_post(h, post_id):
    uid = h.uid()
    row = h.db.execute(POST_SELECT + " WHERE p.id = ?", (uid, int(post_id))).fetchone()
    if not row or (uid and blocked_between(h.db, uid, row["user_id"])) or is_suspended(h.db, row["user_id"]):
        raise ApiError(404, "Post not found")
    h.send_json({"post": posts_json(h.db, [row], uid)[0]})


def drive_files_for_attaching(db, user_id, value):
    """Validate a list of Drive file ids the user wants to attach."""
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(i, int) for i in value):
        raise ApiError(400, "Bad attachments")
    ids = list(dict.fromkeys(value))
    if len(ids) > MAX_ATTACHMENTS:
        raise ApiError(400, f"At most {MAX_ATTACHMENTS} attachments")
    items = []
    for i in ids:
        row = db.execute("SELECT id, name, blob_id FROM drive_items WHERE id = ? AND owner_id = ? "
                         "AND is_folder = 0", (i, user_id)).fetchone()
        if not row:
            raise ApiError(400, "One of the attached files no longer exists")
        items.append(row)
    return items


def add_attachments(db, column, owner_id, items):
    for pos, item in enumerate(items):
        db.execute(f"INSERT INTO attachments ({column}, blob_id, name, position) VALUES (?, ?, ?, ?)",
                   (owner_id, item["blob_id"], item["name"], pos))


def save_tags(db, post_id, body):
    db.execute("DELETE FROM post_tags WHERE post_id = ?", (post_id,))
    db.executemany("INSERT INTO post_tags (post_id, tag) VALUES (?, ?)",
                   [(post_id, t) for t in extract_tags(body)])


def api_create_post(h):
    user = h.require_user()
    data = h.read_json()
    body = clean_text(data.get("body"), MAX_POST_LEN, "Posts")
    with h.db:
        items = drive_files_for_attaching(h.db, user["id"], data.get("attachments"))
        if not body and not items:
            raise ApiError(400, "Write something or attach a file")
        post_id = h.db.execute("INSERT INTO posts (user_id, body, created_at) VALUES (?, ?, ?)",
                               (user["id"], body, int(time.time()))).lastrowid
        add_attachments(h.db, "post_id", post_id, items)
        save_tags(h.db, post_id, body)
        for uid in mentioned_ids(h.db, body, user["id"]):
            notify(h.db, uid, user["id"], "mention", post_id)
    row = h.db.execute(POST_SELECT + " WHERE p.id = ?", (user["id"], post_id)).fetchone()
    h.send_json({"post": posts_json(h.db, [row], user["id"])[0]}, 201)


def own_post(h, post_id, user, verb):
    post = h.db.execute("SELECT id, user_id FROM posts WHERE id = ?", (int(post_id),)).fetchone()
    if not post:
        raise ApiError(404, "Post not found")
    if post["user_id"] != user["id"] and not (verb == "delete" and user["is_admin"]):
        raise ApiError(403, f"You can only {verb} your own posts")
    return post


def api_edit_post(h, post_id):
    user = h.require_user()
    post = own_post(h, post_id, user, "edit")
    body = clean_text(h.read_json().get("body"), MAX_POST_LEN, "Posts")
    has_files = h.db.execute("SELECT 1 FROM attachments WHERE post_id = ?", (post["id"],)).fetchone()
    if not body and not has_files:
        raise ApiError(400, "A post without attachments needs some text")
    with h.db:
        h.db.execute("UPDATE posts SET body = ?, edited_at = ? WHERE id = ?",
                     (body, int(time.time()), post["id"]))
        save_tags(h.db, post["id"], body)
        already = {r[0] for r in h.db.execute(
            "SELECT user_id FROM notifications WHERE type = 'mention' AND post_id = ?", (post["id"],))}
        for uid in mentioned_ids(h.db, body, user["id"]) - already:
            notify(h.db, uid, user["id"], "mention", post["id"])
    row = h.db.execute(POST_SELECT + " WHERE p.id = ?", (user["id"], post["id"])).fetchone()
    h.send_json({"post": posts_json(h.db, [row], user["id"])[0]})


def api_delete_post(h, post_id):
    user = h.require_user()
    post = own_post(h, post_id, user, "delete")
    with h.db:
        h.db.execute("DELETE FROM posts WHERE id = ?", (post["id"],))
    gc_blobs(h.db)
    h.send_json({"ok": True})


def api_toggle_like(h, post_id):
    user = h.require_user()
    post = h.db.execute("SELECT id, user_id FROM posts WHERE id = ?", (int(post_id),)).fetchone()
    if not post:
        raise ApiError(404, "Post not found")
    ensure_can_interact(h.db, user["id"], post["user_id"])
    with h.db:
        liked = h.db.execute("DELETE FROM likes WHERE user_id = ? AND post_id = ?",
                             (user["id"], post["id"])).rowcount == 0
        if liked:
            h.db.execute("INSERT INTO likes (user_id, post_id) VALUES (?, ?)", (user["id"], post["id"]))
            notify(h.db, post["user_id"], user["id"], "like", post["id"])
        else:
            h.db.execute("DELETE FROM notifications WHERE type = 'like' AND actor_id = ? AND post_id = ?",
                         (user["id"], post["id"]))
    count = h.db.execute("SELECT COUNT(*) FROM likes WHERE post_id = ?", (post["id"],)).fetchone()[0]
    h.send_json({"liked": liked, "like_count": count})


def api_toggle_bookmark(h, post_id):
    user = h.require_user()
    post = h.db.execute("SELECT id FROM posts WHERE id = ?", (int(post_id),)).fetchone()
    if not post:
        raise ApiError(404, "Post not found")
    with h.db:
        saved = h.db.execute("DELETE FROM bookmarks WHERE user_id = ? AND post_id = ?",
                             (user["id"], post["id"])).rowcount == 0
        if saved:
            h.db.execute("INSERT INTO bookmarks (user_id, post_id, created_at) VALUES (?, ?, ?)",
                         (user["id"], post["id"], int(time.time())))
    h.send_json({"bookmarked": saved})


def replies_json(db, rows, uid):
    atts = attachments_for(db, "reply_id", [r["id"] for r in rows])
    return [{"id": r["id"], "body": r["body"], "created_at": r["created_at"],
             "author": r["username"], "avatar": avatar_url(r["avatar"]),
             "mine": r["user_id"] == uid, "attachments": atts[r["id"]]} for r in rows]


REPLY_SELECT = """SELECT r.id, r.body, r.created_at, r.user_id, u.username, u.avatar
                  FROM replies r JOIN users u ON u.id = r.user_id"""


def api_list_replies(h, post_id):
    uid = h.uid()
    hide, params = "", []
    if uid:   # replies from people blocked either way or muted stay hidden
        hide = " AND " + not_blocked_sql("r.user_id") + " AND " + not_muted_sql("r.user_id")
        params = [uid, uid, uid]
    rows = h.db.execute(REPLY_SELECT + f" WHERE r.post_id = ? AND u.suspended_at IS NULL{hide} ORDER BY r.id ASC",
                        (int(post_id), *params)).fetchall()
    h.send_json({"replies": replies_json(h.db, rows, uid)})


def api_create_reply(h, post_id):
    user = h.require_user()
    post = h.db.execute("SELECT id, user_id FROM posts WHERE id = ?", (int(post_id),)).fetchone()
    if not post:
        raise ApiError(404, "Post not found")
    ensure_can_interact(h.db, user["id"], post["user_id"])
    data = h.read_json()
    body = clean_text(data.get("body"), MAX_REPLY_LEN, "Replies")
    with h.db:
        items = drive_files_for_attaching(h.db, user["id"], data.get("attachments"))
        if not body and not items:
            raise ApiError(400, "Write something or attach a file")
        reply_id = h.db.execute(
            "INSERT INTO replies (post_id, user_id, body, created_at) VALUES (?, ?, ?, ?)",
            (post["id"], user["id"], body, int(time.time()))).lastrowid
        add_attachments(h.db, "reply_id", reply_id, items)
        notify(h.db, post["user_id"], user["id"], "reply", post["id"])
        for uid in mentioned_ids(h.db, body, user["id"]) - {post["user_id"]}:
            notify(h.db, uid, user["id"], "mention", post["id"])
    row = h.db.execute(REPLY_SELECT + " WHERE r.id = ?", (reply_id,)).fetchone()
    h.send_json({"reply": replies_json(h.db, [row], user["id"])[0]}, 201)


def api_delete_reply(h, reply_id):
    user = h.require_user()
    row = h.db.execute("SELECT user_id FROM replies WHERE id = ?", (int(reply_id),)).fetchone()
    if not row:
        raise ApiError(404, "Reply not found")
    if row["user_id"] != user["id"] and not user["is_admin"]:
        raise ApiError(403, "You can only delete your own replies")
    with h.db:
        h.db.execute("DELETE FROM replies WHERE id = ?", (int(reply_id),))
    gc_blobs(h.db)
    h.send_json({"ok": True})


def api_media(h, att_id):
    """Attachment file. Post and reply files are public, like the feed.
    Files sent in a direct message open only for its sender and recipient."""
    row = h.db.execute("""SELECT a.name, a.message_id, b.sha256, b.mime, b.size FROM attachments a
                          JOIN blobs b ON b.id = a.blob_id WHERE a.id = ?""", (int(att_id),)).fetchone()
    if not row:
        raise ApiError(404, "Attachment not found")
    if row["message_id"] is not None:
        uid = h.uid()
        allowed = uid and h.db.execute(
            "SELECT 1 FROM messages WHERE id = ? AND (sender_id = ? OR recipient_id = ?)",
            (row["message_id"], uid, uid)).fetchone()
        if not allowed:   # same answer as a missing file, so ids reveal nothing
            raise ApiError(404, "Attachment not found")
    h.send_file(blob_path(row["sha256"]), row["mime"], row["name"],
                "download" in h.query, row["size"])


def api_delete_attachment(h, att_id):
    user = h.require_user()
    row = h.db.execute("""
        SELECT a.id, a.post_id, a.reply_id, COALESCE(p.user_id, r.user_id) AS owner,
               COALESCE(p.body, r.body) AS body
        FROM attachments a LEFT JOIN posts p ON p.id = a.post_id
                           LEFT JOIN replies r ON r.id = a.reply_id
        WHERE a.id = ?""", (int(att_id),)).fetchone()
    if not row:
        raise ApiError(404, "Attachment not found")
    if row["owner"] != user["id"]:
        raise ApiError(403, "You can only remove attachments from your own posts")
    column, owner_id = ("post_id", row["post_id"]) if row["post_id"] else ("reply_id", row["reply_id"])
    siblings = h.db.execute(f"SELECT COUNT(*) FROM attachments WHERE {column} = ?",
                            (owner_id,)).fetchone()[0]
    if siblings == 1 and not row["body"]:
        what = "post" if column == "post_id" else "reply"
        raise ApiError(400, f"That's the only thing in this {what}. Delete the {what} instead.")
    with h.db:
        h.db.execute("DELETE FROM attachments WHERE id = ?", (row["id"],))
    gc_blobs(h.db)
    h.send_json({"ok": True})


# ======================================================================
# Profiles, follows, notifications
# ======================================================================

def api_profile(h, username):
    uid = h.uid()
    user = find_user(h, username)
    one = lambda sql: h.db.execute(sql, (user["id"],)).fetchone()[0]
    following = h.db.execute("SELECT 1 FROM follows WHERE follower_id = ? AND followee_id = ?",
                             (uid, user["id"])).fetchone() is not None
    rel = lambda sql: h.db.execute(sql, (uid, user["id"])).fetchone() is not None
    h.send_json({"user": {
        "username": user["username"], "joined": user["created_at"],
        "bio": user["bio"], "avatar": avatar_url(user["avatar"]),
        "post_count": one("SELECT COUNT(*) FROM posts WHERE user_id = ?"),
        "follower_count": one("SELECT COUNT(*) FROM follows WHERE followee_id = ?"),
        "following_count": one("SELECT COUNT(*) FROM follows WHERE follower_id = ?"),
        "is_me": user["id"] == uid, "followed_by_me": following,
        "blocked_by_me": rel("SELECT 1 FROM blocks WHERE blocker_id = ? AND blocked_id = ?"),
        "blocks_me": rel("SELECT 1 FROM blocks WHERE blocked_id = ? AND blocker_id = ?"),
        "muted_by_me": rel("SELECT 1 FROM mutes WHERE muter_id = ? AND muted_id = ?"),
        "suspended": bool(user["suspended_at"]), "is_admin": bool(user["is_admin"]),
    }})


def api_search_people(h):
    """People and hashtags matching ?q= (posts come from /api/posts?q=)."""
    q = h.query.get("q", [""])[0].strip().lstrip("@#")[:50]
    if not q:
        return h.send_json({"users": [], "tags": []})
    pat = like_pattern(q.split()[0])
    users = h.db.execute("""
        SELECT u.username, u.bio, u.avatar,
               (SELECT COUNT(*) FROM follows f WHERE f.followee_id = u.id) AS followers
        FROM users u WHERE u.username LIKE ? ESCAPE '\\' AND u.suspended_at IS NULL
        ORDER BY (u.username = ? COLLATE NOCASE) DESC, followers DESC, u.username LIMIT 8""",
        (pat, q)).fetchall()
    tags = h.db.execute("""
        SELECT tag, COUNT(*) AS n FROM post_tags WHERE tag LIKE ? ESCAPE '\\'
        GROUP BY tag ORDER BY (tag = lower(?)) DESC, n DESC, tag LIMIT 10""",
        (pat.lower(), q)).fetchall()
    h.send_json({
        "users": [{"username": r["username"], "bio": r["bio"], "avatar": avatar_url(r["avatar"]),
                   "followers": r["followers"]} for r in users],
        "tags": [{"tag": r["tag"], "count": r["n"]} for r in tags],
    })


def api_toggle_follow(h, username):
    me = h.require_user()
    user = find_user(h, username)
    if user["id"] == me["id"]:
        raise ApiError(400, "You can't follow yourself")
    with h.db:
        if blocked_between(h.db, me["id"], user["id"]):
            # unfollowing is always allowed; following is not
            if not h.db.execute("SELECT 1 FROM follows WHERE follower_id = ? AND followee_id = ?",
                                (me["id"], user["id"])).fetchone():
                raise ApiError(403, "You can't interact with this account")
        following = h.db.execute("DELETE FROM follows WHERE follower_id = ? AND followee_id = ?",
                                 (me["id"], user["id"])).rowcount == 0
        if following:
            h.db.execute("INSERT INTO follows (follower_id, followee_id, created_at) VALUES (?, ?, ?)",
                         (me["id"], user["id"], int(time.time())))
            notify(h.db, user["id"], me["id"], "follow")
        else:
            h.db.execute("DELETE FROM notifications WHERE type = 'follow' AND actor_id = ? AND user_id = ?",
                         (me["id"], user["id"]))
    count = h.db.execute("SELECT COUNT(*) FROM follows WHERE followee_id = ?", (user["id"],)).fetchone()[0]
    h.send_json({"followed_by_me": following, "follower_count": count})


def api_toggle_block(h, username):
    me = h.require_user()
    user = find_user(h, username)
    if user["id"] == me["id"]:
        raise ApiError(400, "You can't block yourself")
    with h.db:
        blocked = h.db.execute("DELETE FROM blocks WHERE blocker_id = ? AND blocked_id = ?",
                               (me["id"], user["id"])).rowcount == 0
        if blocked:
            h.db.execute("INSERT INTO blocks (blocker_id, blocked_id, created_at) VALUES (?, ?, ?)",
                         (me["id"], user["id"], int(time.time())))
            # a block also ends following in both directions
            h.db.execute("DELETE FROM follows WHERE (follower_id = ? AND followee_id = ?) "
                         "OR (follower_id = ? AND followee_id = ?)",
                         (me["id"], user["id"], user["id"], me["id"]))
    h.send_json({"blocked_by_me": blocked})


def api_toggle_mute(h, username):
    me = h.require_user()
    user = find_user(h, username)
    if user["id"] == me["id"]:
        raise ApiError(400, "You can't mute yourself")
    with h.db:
        muted = h.db.execute("DELETE FROM mutes WHERE muter_id = ? AND muted_id = ?",
                             (me["id"], user["id"])).rowcount == 0
        if muted:
            h.db.execute("INSERT INTO mutes (muter_id, muted_id, created_at) VALUES (?, ?, ?)",
                         (me["id"], user["id"], int(time.time())))
    h.send_json({"muted_by_me": muted})


def api_my_relations(h):
    """Accounts you've blocked or muted, for Settings."""
    me = h.require_user()
    def people(sql):
        return [{"username": r["username"], "avatar": avatar_url(r["avatar"])}
                for r in h.db.execute(sql, (me["id"],))]
    h.send_json({
        "blocked": people("SELECT u.username, u.avatar FROM blocks b JOIN users u ON u.id = b.blocked_id "
                          "WHERE b.blocker_id = ? ORDER BY b.created_at DESC"),
        "muted": people("SELECT u.username, u.avatar FROM mutes m JOIN users u ON u.id = m.muted_id "
                        "WHERE m.muter_id = ? ORDER BY m.created_at DESC"),
    })


def hidden_actor_sql(col):
    """Notifications and DM badges ignore people blocked either way, muted or
    suspended (3 params)."""
    return (not_blocked_sql(col) + " AND " + not_muted_sql(col)
            + f" AND {col} NOT IN (SELECT id FROM users WHERE suspended_at IS NOT NULL)")


def api_notifications(h):
    user = h.require_user()
    rows = h.db.execute("""
        SELECT n.id, n.type, n.post_id, n.created_at, n.read, u.username, u.avatar,
               substr(p.body, 1, 140) AS snippet
        FROM notifications n JOIN users u ON u.id = n.actor_id
        LEFT JOIN posts p ON p.id = n.post_id
        WHERE n.user_id = ? AND """ + hidden_actor_sql("n.actor_id") + """
        ORDER BY n.id DESC LIMIT 50""", (user["id"],) * 4).fetchall()
    h.send_json({"notifications": [{
        "id": r["id"], "type": r["type"], "post_id": r["post_id"], "created_at": r["created_at"],
        "read": bool(r["read"]), "actor": r["username"], "avatar": avatar_url(r["avatar"]),
        "snippet": r["snippet"]} for r in rows]})


def api_unread_count(h):
    """Unread notifications and unread direct messages, for the header badges."""
    user = h.current_user()
    count = messages = 0
    if user:
        count = h.db.execute("SELECT COUNT(*) FROM notifications WHERE user_id = ? AND read = 0 AND "
                             + hidden_actor_sql("actor_id"), (user["id"],) * 4).fetchone()[0]
        messages = h.db.execute("SELECT COUNT(*) FROM messages WHERE recipient_id = ? AND read_at IS NULL "
                                "AND deleted_at IS NULL AND " + hidden_actor_sql("sender_id"), (user["id"],) * 4).fetchone()[0]
    reports = None
    if user and user["is_admin"]:
        reports = h.db.execute("SELECT COUNT(*) FROM reports WHERE resolved_at IS NULL").fetchone()[0]
    h.send_json({"count": count, "messages": messages, "reports": reports})


def api_mark_read(h):
    user = h.require_user()
    with h.db:
        h.db.execute("UPDATE notifications SET read = 1 WHERE user_id = ? AND read = 0", (user["id"],))
    h.send_json({"ok": True})


# ======================================================================
# Direct messages
# ======================================================================

def message_dict(r, uid, attachments=()):
    deleted = r["deleted_at"] is not None
    return {"id": r["id"], "body": "" if deleted else r["body"], "created_at": r["created_at"],
            "edited_at": r["edited_at"], "deleted": deleted,
            "mine": r["sender_id"] == uid, "attachments": [] if deleted else list(attachments)}


def messages_json(db, rows, uid):
    atts = attachments_for(db, "message_id", [r["id"] for r in rows])
    return [message_dict(r, uid, atts[r["id"]]) for r in rows]


def api_inbox(h):
    """One row per conversation, the most recently active first."""
    me = h.require_user()
    rows = h.db.execute("""
        WITH mine AS (
            SELECT id, CASE WHEN sender_id = :me THEN recipient_id ELSE sender_id END AS other,
                   recipient_id = :me AND read_at IS NULL AND deleted_at IS NULL AS unread
            FROM messages WHERE sender_id = :me OR recipient_id = :me
        ), convo AS (
            SELECT other, MAX(id) AS last_id, SUM(unread) AS unread FROM mine GROUP BY other
        )
        SELECT c.other, c.unread, u.username, u.avatar,
               m.id, m.body, m.created_at, m.sender_id, m.edited_at, m.deleted_at,
               (SELECT COUNT(*) FROM attachments a WHERE a.message_id = m.id) AS files,
               EXISTS (SELECT 1 FROM blocks b WHERE (b.blocker_id = :me AND b.blocked_id = c.other)
                                               OR (b.blocker_id = c.other AND b.blocked_id = :me)) AS blocked,
               EXISTS (SELECT 1 FROM mutes x WHERE x.muter_id = :me AND x.muted_id = c.other) AS muted
        FROM convo c JOIN users u ON u.id = c.other JOIN messages m ON m.id = c.last_id
        ORDER BY c.last_id DESC LIMIT 100""", {"me": me["id"]}).fetchall()
    h.send_json({"conversations": [{
        "username": r["username"], "avatar": avatar_url(r["avatar"]),
        # muted and blocked conversations never count as unread
        "unread": 0 if (r["muted"] or r["blocked"]) else r["unread"],
        "muted": bool(r["muted"]), "blocked": bool(r["blocked"]),
        "last": {**message_dict(r, me["id"]), "body": r["body"][:140], "files": r["files"]},
    } for r in rows]})


def api_thread(h, username):
    """Messages with one person. ?after=ID for newer ones (polling),
    ?before=ID for an older page; otherwise the latest page. Oldest first.
    With ?after, ?since=TIME (the `now` of the previous answer) also returns, as
    `changed`, older messages edited or deleted since then."""
    me = h.require_user()
    other = find_user(h, username)
    pair = "((sender_id = :me AND recipient_id = :them) OR (sender_id = :them AND recipient_id = :me))"
    args = {"me": me["id"], "them": other["id"]}
    after, before, since = h.int_param("after"), h.int_param("before"), h.int_param("since")
    now = int(time.time())
    has_more = False
    changed = []
    if after:
        rows = h.db.execute(f"SELECT * FROM messages WHERE {pair} AND id > :after ORDER BY id LIMIT 200",
                            {**args, "after": after}).fetchall()
        if since:
            changed = h.db.execute(f"SELECT * FROM messages WHERE {pair} AND id <= :after "
                                   "AND (edited_at >= :since OR deleted_at >= :since) ORDER BY id LIMIT 200",
                                   {**args, "after": after, "since": since}).fetchall()
    else:
        rows = h.db.execute(f"SELECT * FROM messages WHERE {pair} AND id < :before "
                            "ORDER BY id DESC LIMIT :n",
                            {**args, "before": before or 2**62, "n": MESSAGE_PAGE + 1}).fetchall()
        has_more = len(rows) > MESSAGE_PAGE
        rows = rows[:MESSAGE_PAGE][::-1]
    with h.db:   # opening the conversation reads everything they sent
        h.db.execute("UPDATE messages SET read_at = ? WHERE sender_id = ? AND recipient_id = ? "
                     "AND read_at IS NULL", (int(time.time()), other["id"], me["id"]))
    seen = h.db.execute("SELECT MAX(id) FROM messages WHERE sender_id = ? AND recipient_id = ? "
                        "AND read_at IS NOT NULL", (me["id"], other["id"])).fetchone()[0]
    rel = lambda sql: h.db.execute(sql, (me["id"], other["id"])).fetchone() is not None
    h.send_json({
        "user": {"username": other["username"], "avatar": avatar_url(other["avatar"]),
                 "is_me": other["id"] == me["id"],
                 "blocked_by_me": rel("SELECT 1 FROM blocks WHERE blocker_id = ? AND blocked_id = ?"),
                 "blocks_me": rel("SELECT 1 FROM blocks WHERE blocked_id = ? AND blocker_id = ?"),
                 "muted_by_me": rel("SELECT 1 FROM mutes WHERE muter_id = ? AND muted_id = ?")},
        "messages": messages_json(h.db, rows, me["id"]),
        "changed": messages_json(h.db, changed, me["id"]),
        "has_more": has_more, "seen_upto": seen or 0, "now": now,
    })


def api_send_message(h, username):
    me = h.require_user()
    other = find_user(h, username)
    if other["id"] == me["id"]:
        raise ApiError(400, "You can't message yourself")
    ensure_can_interact(h.db, me["id"], other["id"])
    data = h.read_json()
    body = clean_text(data.get("body"), MAX_MESSAGE_LEN, "Messages")
    with h.db:
        items = drive_files_for_attaching(h.db, me["id"], data.get("attachments"))
        if not body and not items:
            raise ApiError(400, "Write a message or attach a file")
        msg_id = h.db.execute("INSERT INTO messages (sender_id, recipient_id, body, created_at) "
                              "VALUES (?, ?, ?, ?)", (me["id"], other["id"], body, int(time.time()))).lastrowid
        add_attachments(h.db, "message_id", msg_id, items)
    row = h.db.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
    h.send_json({"message": messages_json(h.db, [row], me["id"])[0]}, 201)


def own_message(h, message_id, user, verb):
    msg = h.db.execute("SELECT * FROM messages WHERE id = ? AND deleted_at IS NULL",
                       (int(message_id),)).fetchone()
    # someone else's message reads as missing, so ids can't be probed
    if not msg or user["id"] not in (msg["sender_id"], msg["recipient_id"]):
        raise ApiError(404, "Message not found")
    if msg["sender_id"] != user["id"]:
        raise ApiError(403, f"You can only {verb} messages you sent")
    return msg


def api_edit_message(h, message_id):
    me = h.require_user()
    msg = own_message(h, message_id, me, "edit")
    ensure_can_interact(h.db, me["id"], msg["recipient_id"])
    body = clean_text(h.read_json().get("body"), MAX_MESSAGE_LEN, "Messages")
    has_files = h.db.execute("SELECT 1 FROM attachments WHERE message_id = ?", (msg["id"],)).fetchone()
    if not body and not has_files:
        raise ApiError(400, "A message without attachments needs some text")
    if body != msg["body"]:
        with h.db:
            h.db.execute("UPDATE messages SET body = ?, edited_at = ? WHERE id = ?",
                         (body, int(time.time()), msg["id"]))
    row = h.db.execute("SELECT * FROM messages WHERE id = ?", (msg["id"],)).fetchone()
    h.send_json({"message": messages_json(h.db, [row], me["id"])[0]})


def api_delete_message(h, message_id):
    """Deletes for both people. A placeholder stays so the conversation still makes
    sense; the text and files are gone. Reports already made keep their copy."""
    me = h.require_user()
    msg = own_message(h, message_id, me, "delete")
    with h.db:
        h.db.execute("UPDATE messages SET body = '', deleted_at = ? WHERE id = ?", (int(time.time()), msg["id"]))
        h.db.execute("DELETE FROM attachments WHERE message_id = ?", (msg["id"],))
    gc_blobs(h.db)
    row = h.db.execute("SELECT * FROM messages WHERE id = ?", (msg["id"],)).fetchone()
    h.send_json({"message": messages_json(h.db, [row], me["id"])[0]})


# ======================================================================
# Reports and admin
# ======================================================================

def report_target(db, me, kind, target):
    """(target id, target user id, snapshot text) for something `me` may report."""
    def snap(author, body, atts=()):
        files = "".join(f"\nAttachment: {a}" for a in atts)
        return f"@{author}: {body}{files}"
    if kind == "post":
        r = db.execute("SELECT p.id, p.body, p.user_id, u.username FROM posts p JOIN users u ON u.id = p.user_id "
                       "WHERE p.id = ?", (int(target),)).fetchone()
        if not r or blocked_between(db, me["id"], r["user_id"]):
            raise ApiError(404, "Post not found")
        atts = [a["name"] for a in db.execute("SELECT name FROM attachments WHERE post_id = ?", (r["id"],))]
        return r["id"], r["user_id"], snap(r["username"], r["body"], atts)
    if kind == "reply":
        r = db.execute("SELECT r.id, r.body, r.user_id, u.username FROM replies r JOIN users u ON u.id = r.user_id "
                       "WHERE r.id = ?", (int(target),)).fetchone()
        if not r:
            raise ApiError(404, "Reply not found")
        atts = [a["name"] for a in db.execute("SELECT name FROM attachments WHERE reply_id = ?", (r["id"],))]
        return r["id"], r["user_id"], snap(r["username"], r["body"], atts)
    if kind == "message":   # only a message sent to you; the admin sees just that message
        r = db.execute("SELECT m.id, m.body, m.sender_id, u.username FROM messages m "
                       "JOIN users u ON u.id = m.sender_id WHERE m.id = ? AND m.recipient_id = ? "
                       "AND m.deleted_at IS NULL",
                       (int(target), me["id"])).fetchone()
        if not r:
            raise ApiError(404, "Message not found")
        atts = [a["name"] for a in db.execute("SELECT name FROM attachments WHERE message_id = ?", (r["id"],))]
        return r["id"], r["sender_id"], snap(r["username"], r["body"], atts)
    if kind == "user":
        r = db.execute("SELECT id, username, bio FROM users WHERE username = ?", (str(target),)).fetchone()
        if not r:
            raise ApiError(404, "User not found")
        return r["id"], r["id"], f"@{r['username']} (bio: {r['bio'] or 'none'})"
    raise ApiError(400, "Bad report")


def api_create_report(h):
    me = h.require_user()
    data = h.read_json()
    kind = str(data.get("kind", ""))
    target_id, target_user, snapshot = report_target(h.db, me, kind, data.get("target", ""))
    if target_user == me["id"]:
        raise ApiError(400, "You can't report yourself")
    reason = clean_text(data.get("reason"), MAX_REPORT_LEN, "Reports")
    with h.db:
        if h.db.execute("SELECT 1 FROM reports WHERE reporter_id = ? AND kind = ? AND target_id = ? "
                        "AND resolved_at IS NULL", (me["id"], kind, target_id)).fetchone():
            raise ApiError(409, "You've already reported this. An admin will look at it.")
        h.db.execute("INSERT INTO reports (reporter_id, kind, target_id, target_user_id, reason, snapshot, "
                     "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (me["id"], kind, target_id, target_user, reason, snapshot[:4000], int(time.time())))
    h.send_json({"ok": True}, 201)


def api_admin_reports(h):
    h.require_admin()
    resolved = h.query.get("status", ["open"])[0] == "resolved"
    rows = h.db.execute(f"""
        SELECT r.*, rep.username AS reporter, t.username AS target_user, t.suspended_at,
               res.username AS resolver
        FROM reports r LEFT JOIN users rep ON rep.id = r.reporter_id
        LEFT JOIN users t ON t.id = r.target_user_id LEFT JOIN users res ON res.id = r.resolved_by
        WHERE r.resolved_at IS {'NOT' if resolved else ''} NULL
        ORDER BY r.id {'DESC' if resolved else 'ASC'} LIMIT 200""").fetchall()
    def still_there(r):
        table = {"post": "posts", "reply": "replies", "message": "messages", "user": "users"}[r["kind"]]
        return h.db.execute(f"SELECT 1 FROM {table} WHERE id = ?", (r["target_id"],)).fetchone() is not None
    h.send_json({"reports": [{
        "id": r["id"], "kind": r["kind"], "target_id": r["target_id"], "reason": r["reason"],
        "snapshot": r["snapshot"], "created_at": r["created_at"], "reporter": r["reporter"],
        "target_user": r["target_user"], "target_suspended": bool(r["suspended_at"]),
        "exists": still_there(r), "resolved_at": r["resolved_at"], "resolution": r["resolution"],
        "resolver": r["resolver"]} for r in rows]})


def suspend_user(db, user_id, on):
    db.execute("UPDATE users SET suspended_at = ? WHERE id = ?", (int(time.time()) if on else None, user_id))
    if on:
        db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))


def api_admin_resolve(h, report_id):
    admin = h.require_admin()
    action = str(h.read_json().get("action", ""))
    if action not in ("dismiss", "delete", "suspend", "delete+suspend"):
        raise ApiError(400, "Bad action")
    r = h.db.execute("SELECT * FROM reports WHERE id = ?", (int(report_id),)).fetchone()
    if not r:
        raise ApiError(404, "Report not found")
    with h.db:
        if "delete" in action and r["kind"] != "user":
            table = {"post": "posts", "reply": "replies", "message": "messages"}[r["kind"]]
            h.db.execute(f"DELETE FROM {table} WHERE id = ?", (r["target_id"],))
        if "suspend" in action and r["target_user_id"]:
            target = h.db.execute("SELECT is_admin FROM users WHERE id = ?", (r["target_user_id"],)).fetchone()
            if target and target["is_admin"]:
                raise ApiError(400, "Admins can't be suspended. Remove their admin role first.")
            suspend_user(h.db, r["target_user_id"], True)
        resolution = {"dismiss": "dismissed", "delete": "deleted", "suspend": "suspended"}.get(action, action)
        # one decision settles every open report about the same thing
        h.db.execute("UPDATE reports SET resolved_at = ?, resolved_by = ?, resolution = ? "
                     "WHERE kind = ? AND target_id = ? AND resolved_at IS NULL",
                     (int(time.time()), admin["id"], resolution, r["kind"], r["target_id"]))
    if "delete" in action:
        gc_blobs(h.db)
    h.send_json({"ok": True})


def api_admin_users(h):
    h.require_admin()
    q = h.query.get("q", [""])[0].strip().lstrip("@")[:20]
    rows = h.db.execute("""
        SELECT u.username, u.avatar, u.created_at, u.is_admin, u.suspended_at, i.username AS inviter,
               (SELECT COUNT(*) FROM posts p WHERE p.user_id = u.id) AS posts,
               (SELECT COUNT(*) FROM reports r WHERE r.target_user_id = u.id) AS reports
        FROM users u LEFT JOIN users i ON i.id = u.invited_by
        WHERE u.username LIKE ? ESCAPE '\\'
        ORDER BY u.suspended_at IS NULL, u.id DESC LIMIT 200""", (like_pattern(q),)).fetchall()
    h.send_json({"users": [{
        "username": r["username"], "avatar": avatar_url(r["avatar"]), "joined": r["created_at"],
        "is_admin": bool(r["is_admin"]), "suspended": bool(r["suspended_at"]), "invited_by": r["inviter"],
        "posts": r["posts"], "reports": r["reports"]} for r in rows]})


def api_admin_update_user(h, username):
    admin = h.require_admin()
    user = find_user(h, username)
    data = h.read_json()
    if user["id"] == admin["id"]:
        raise ApiError(400, "You can't change your own account here")
    with h.db:
        if "admin" in data:
            if data["admin"] and user["suspended_at"]:
                raise ApiError(400, "Unsuspend the account first")
            h.db.execute("UPDATE users SET is_admin = ? WHERE id = ?", (int(bool(data["admin"])), user["id"]))
        if "suspended" in data:
            if data["suspended"] and user["is_admin"]:
                raise ApiError(400, "Admins can't be suspended. Remove their admin role first.")
            suspend_user(h.db, user["id"], bool(data["suspended"]))
    h.send_json({"ok": True})


def invite_dict(r, now):
    status = ("revoked" if r["revoked"] else "used up" if r["uses"] >= r["max_uses"]
              else "expired" if r["expires_at"] and r["expires_at"] <= now else "active")
    return {"code": r["code"], "created_at": r["created_at"], "max_uses": r["max_uses"], "uses": r["uses"],
            "expires_at": r["expires_at"], "note": r["note"], "status": status,
            "created_by": r["creator"] if "creator" in r.keys() else None}


def new_invite(db, creator_id, max_uses=1, days=None, note=""):
    code = secrets.token_urlsafe(9)
    now = int(time.time())
    db.execute("INSERT INTO invites (code, created_by, created_at, max_uses, expires_at, note) "
               "VALUES (?, ?, ?, ?, ?, ?)",
               (code, creator_id, now, max_uses, now + int(days * 86400) if days else None, note))
    return code


def api_admin_invites(h):
    h.require_admin()
    now = int(time.time())
    rows = h.db.execute("SELECT i.*, u.username AS creator FROM invites i LEFT JOIN users u ON u.id = i.created_by "
                        "ORDER BY i.created_at DESC LIMIT 200").fetchall()
    h.send_json({"invites": [invite_dict(r, now) for r in rows]})


def api_admin_create_invite(h):
    admin = h.require_admin()
    data = h.read_json()
    try:
        max_uses = int(data.get("max_uses") or 1)
        days = float(data.get("days") or 0) or None
    except (TypeError, ValueError):
        raise ApiError(400, "Uses and days must be numbers")
    if not 1 <= max_uses <= 1000 or (days is not None and not 0 < days <= 3650):
        raise ApiError(400, "Uses: 1-1000. Days: up to 3650, or empty for no expiry")
    note = clean_text(data.get("note"), 100, "Notes")
    with h.db:
        code = new_invite(h.db, admin["id"], max_uses, days, note)
    row = h.db.execute("SELECT * FROM invites WHERE code = ?", (code,)).fetchone()
    h.send_json({"invite": invite_dict(row, int(time.time()))}, 201)


def api_admin_revoke_invite(h, code):
    h.require_admin()
    with h.db:
        if not h.db.execute("UPDATE invites SET revoked = 1 WHERE code = ?", (code,)).rowcount:
            raise ApiError(404, "Invite not found")
    h.send_json({"ok": True})


def api_admin_overview(h):
    h.require_admin()
    one = lambda sql: h.db.execute(sql).fetchone()[0]
    h.send_json({
        "signup_mode": signup_mode(h.db),
        "users": one("SELECT COUNT(*) FROM users"),
        "suspended": one("SELECT COUNT(*) FROM users WHERE suspended_at IS NOT NULL"),
        "posts": one("SELECT COUNT(*) FROM posts"),
        "open_reports": one("SELECT COUNT(*) FROM reports WHERE resolved_at IS NULL"),
        "backup": backup_status(),
        "trust_proxy": TRUST_PROXY, "proxy_seen": proxy_seen,
    })


def api_admin_settings(h):
    h.require_admin()
    data = h.read_json()
    with h.db:
        if "signup_mode" in data:
            mode = str(data["signup_mode"])
            if mode not in SIGNUP_MODES:
                raise ApiError(400, "Signup mode must be open, invite or closed")
            set_setting(h.db, "signup_mode", mode)
        if "rules" in data:
            rules = clean_text(data["rules"], MAX_RULES_LEN, "Rules")
            if rules and rules != DEFAULT_RULES:
                set_setting(h.db, "rules", rules)
            else:       # empty means "back to the default"
                h.db.execute("DELETE FROM settings WHERE key = 'rules'")
    h.send_json({"signup_mode": signup_mode(h.db), "rules": get_setting(h.db, "rules", DEFAULT_RULES)})


def api_admin_backup(h):
    h.require_admin()
    try:
        name = run_backup()
    except BackupBusy:
        raise ApiError(409, "A backup is already running")
    except OSError as e:
        raise ApiError(500, f"Backup failed: {e}")
    h.send_json({"backup": backup_status(), "name": name})


# ======================================================================
# Backups: a consistent copy of the database plus every stored file.
#   BACKUP_DIR/2026-12-09_031500/social.db   database snapshot
#   BACKUP_DIR/2026-12-09_031500/avatars/     profile pictures
#   BACKUP_DIR/files/                         file contents, shared by all snapshots
# ======================================================================

class BackupBusy(Exception):
    pass


backup_lock = threading.Lock()
SNAPSHOT_RE = re.compile(r"\d{4}-\d\d-\d\d_\d{6}")


def snapshots():
    if not os.path.isdir(BACKUP_DIR):
        return []
    return sorted(n for n in os.listdir(BACKUP_DIR)
                  if SNAPSHOT_RE.fullmatch(n) and os.path.isfile(os.path.join(BACKUP_DIR, n, "social.db")))


def backup_status():
    snaps = snapshots()
    last = None
    if snaps:
        last = int(time.mktime(time.strptime(snaps[-1], "%Y-%m-%d_%H%M%S")))
    return {"dir": BACKUP_DIR, "count": len(snaps), "last": last,
            "every_hours": BACKUP_EVERY_HOURS, "keep": BACKUP_KEEP}


def run_backup():
    if not backup_lock.acquire(blocking=False):
        raise BackupBusy()
    try:
        name = time.strftime("%Y-%m-%d_%H%M%S")
        final = os.path.join(BACKUP_DIR, name)
        work = final + ".partial"
        files_dir = os.path.join(BACKUP_DIR, "files")
        os.makedirs(work, exist_ok=True)
        os.makedirs(files_dir, exist_ok=True)
        src = connect()
        dst = sqlite3.connect(os.path.join(work, "social.db"))
        try:
            src.backup(dst)                 # safe while the site is running
            dst.execute("PRAGMA journal_mode = DELETE")   # one self-contained file
        finally:
            dst.close()
            src.close()
        # stored files never change (they're named by their content), so copy only new ones
        snap = sqlite3.connect(os.path.join(work, "social.db"))
        shas = [r[0] for r in snap.execute("SELECT sha256 FROM blobs")]
        snap.close()
        for sha in shas:
            target = os.path.join(files_dir, sha)
            if not os.path.exists(target) and os.path.exists(blob_path(sha)):
                shutil.copy2(blob_path(sha), target + ".tmp")
                os.replace(target + ".tmp", target)
        if os.path.isdir(AVATAR_DIR):
            shutil.copytree(AVATAR_DIR, os.path.join(work, "avatars"))
        os.replace(work, final)
        prune_backups()
        return name
    finally:
        backup_lock.release()


def prune_backups():
    snaps = snapshots()
    for old in snaps[:-BACKUP_KEEP] if BACKUP_KEEP > 0 else []:
        shutil.rmtree(os.path.join(BACKUP_DIR, old), ignore_errors=True)
    for leftover in os.listdir(BACKUP_DIR):      # interrupted runs
        if leftover.endswith(".partial") and SNAPSHOT_RE.fullmatch(leftover[:-8]):
            shutil.rmtree(os.path.join(BACKUP_DIR, leftover), ignore_errors=True)
    keep = set()
    for name in snapshots():
        db = sqlite3.connect(f"file:{os.path.join(BACKUP_DIR, name, 'social.db')}?mode=ro", uri=True)
        keep.update(r[0] for r in db.execute("SELECT sha256 FROM blobs"))
        db.close()
    files_dir = os.path.join(BACKUP_DIR, "files")
    for f in os.listdir(files_dir):
        if f not in keep:
            os.remove(os.path.join(files_dir, f))


def backup_loop():
    if BACKUP_EVERY_HOURS <= 0:
        return
    time.sleep(60)          # let the server settle after starting
    while True:
        status = backup_status()
        due = status["last"] is None or time.time() - status["last"] >= BACKUP_EVERY_HOURS * 3600
        if due:
            try:
                name = run_backup()
                print(f"Backup saved: {os.path.join(BACKUP_DIR, name)}")
            except BackupBusy:
                pass
            except Exception:
                traceback.print_exc()
        time.sleep(600)


# ======================================================================
# Drive
# ======================================================================

DRIVE_SELECT = """SELECT d.id, d.parent_id, d.is_folder, d.name, d.size, d.blob_id,
                         d.updated_at, b.mime, b.kind, b.sha256
                  FROM drive_items d LEFT JOIN blobs b ON b.id = d.blob_id"""


def item_dict(r):
    url = f"/api/drive/items/{r['id']}/content"
    return {"id": r["id"], "name": r["name"], "is_folder": bool(r["is_folder"]),
            "size": r["size"], "mime": r["mime"], "kind": r["kind"] or "folder",
            "updated_at": r["updated_at"], "url": url, "download": url + "?download=1",
            "editable": bool(r["mime"] and r["mime"].startswith("text/plain")
                             and r["size"] <= MAX_TEXT_FILE)}


def get_item(h, user, item_id):
    row = h.db.execute(DRIVE_SELECT + " WHERE d.id = ? AND d.owner_id = ?",
                       (int(item_id), user["id"])).fetchone()
    if not row:
        raise ApiError(404, "Not found in your Drive")
    return row


def folder_param(h, user, value):
    """None for the root folder, otherwise an id of one of the user's folders."""
    if value in (None, "", 0, "0"):
        return None
    try:
        folder = get_item(h, user, int(value))
    except ValueError:
        raise ApiError(400, "Bad folder")
    if not folder["is_folder"]:
        raise ApiError(400, "That's not a folder")
    return folder["id"]


def valid_name(name):
    name = str(name or "").strip()
    if (not name or len(name) > 255 or name in (".", "..") or "/" in name or "\\" in name
            or any(ord(c) < 32 for c in name)):
        raise ApiError(400, "Invalid name")
    return name


def sibling_names(db, owner, parent, exclude=None):
    return {r[0].lower() for r in db.execute(
        "SELECT name FROM drive_items WHERE owner_id = ? AND parent_id IS ? AND id IS NOT ?",
        (owner, parent, exclude))}


def unique_name(db, owner, parent, name, is_folder):
    taken = sibling_names(db, owner, parent)
    if name.lower() not in taken:
        return name
    stem, ext = (name, "") if is_folder else os.path.splitext(name)
    n = 1
    while f"{stem} ({n}){ext}".lower() in taken:
        n += 1
    return f"{stem} ({n}){ext}"


def used_bytes(db, owner):
    return db.execute("SELECT COALESCE(SUM(size), 0) FROM drive_items WHERE owner_id = ?",
                      (owner,)).fetchone()[0]


def insert_item(db, owner, parent, name, is_folder, blob_id=None, size=0):
    now = int(time.time())
    name = unique_name(db, owner, parent, name, is_folder)
    return db.execute("""INSERT INTO drive_items
        (owner_id, parent_id, is_folder, name, blob_id, size, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (owner, parent, int(is_folder), name, blob_id, size, now, now)).lastrowid


def api_drive_list(h):
    user = h.require_user()
    folder = folder_param(h, user, h.query.get("folder", [""])[0])
    path, cur = [], folder
    while cur:
        row = h.db.execute("SELECT id, name, parent_id FROM drive_items WHERE id = ?", (cur,)).fetchone()
        path.insert(0, {"id": row["id"], "name": row["name"]})
        cur = row["parent_id"]
    rows = h.db.execute(DRIVE_SELECT + """ WHERE d.owner_id = ? AND d.parent_id IS ?
                        ORDER BY d.is_folder DESC, d.name COLLATE NOCASE""",
                        (user["id"], folder)).fetchall()
    h.send_json({"folder": folder, "path": path, "items": [item_dict(r) for r in rows],
                 "used": used_bytes(h.db, user["id"]), "quota": USER_QUOTA, "max_file": MAX_FILE})


def api_drive_new_folder(h):
    user = h.require_user()
    data = h.read_json()
    parent = folder_param(h, user, data.get("parent"))
    with h.db:
        item_id = insert_item(h.db, user["id"], parent, valid_name(data.get("name")), True)
    h.send_json({"item": item_dict(get_item(h, user, item_id))}, 201)


def save_text(h, user, content, replace_size=0):
    content = str(content or "").replace("\r\n", "\n")
    data = content.encode("utf-8")
    if len(data) > MAX_TEXT_FILE:
        raise ApiError(413, f"Text files are limited to {MAX_TEXT_FILE // MB} MB")
    if used_bytes(h.db, user["id"]) - replace_size + len(data) > USER_QUOTA:
        raise ApiError(413, "Not enough Drive space left")
    tmp, digest = bytes_to_tmp(data)
    return tmp, digest, len(data), data[:8192]


def api_drive_new_file(h):
    user = h.require_user()
    data = h.read_json()
    parent = folder_param(h, user, data.get("parent"))
    name = valid_name(data.get("name"))
    tmp, digest, size, head = save_text(h, user, data.get("content"))
    with write_lock(h.db):
        blob_id = store_blob(h.db, tmp, digest, size, head or b"\n")
        item_id = insert_item(h.db, user["id"], parent, name, False, blob_id, size)
    h.send_json({"item": item_dict(get_item(h, user, item_id))}, 201)


def api_drive_edit_text(h, item_id):
    user = h.require_user()
    item = get_item(h, user, item_id)
    if not item_dict(item)["editable"]:
        raise ApiError(400, "Only text files can be edited here")
    tmp, digest, size, head = save_text(h, user, h.read_json().get("content"), item["size"])
    with write_lock(h.db):
        blob_id = store_blob(h.db, tmp, digest, size, head or b"\n")
        h.db.execute("UPDATE drive_items SET blob_id = ?, size = ?, updated_at = ? WHERE id = ?",
                     (blob_id, size, int(time.time()), item["id"]))
    gc_blobs(h.db)
    h.send_json({"item": item_dict(get_item(h, user, item["id"]))})


def api_drive_upload(h):
    """Raw file body. ?parent=FOLDER&path=sub/dir/name.ext (folders are created)."""
    user = h.require_user()
    parent = folder_param(h, user, h.query.get("parent", [""])[0])
    parts = [valid_name(p) for p in h.query.get("path", [""])[0].split("/") if p != ""]
    if not parts:
        raise ApiError(400, "Missing file name")
    left = USER_QUOTA - used_bytes(h.db, user["id"])
    tmp, digest, size, head = h.receive_upload(MAX_FILE, left)
    try:
        with write_lock(h.db):
            for folder_name in parts[:-1]:     # find or create each folder on the path
                row = h.db.execute("""SELECT id FROM drive_items WHERE owner_id = ? AND parent_id IS ?
                                      AND is_folder = 1 AND name = ? COLLATE NOCASE""",
                                   (user["id"], parent, folder_name)).fetchone()
                parent = row["id"] if row else insert_item(h.db, user["id"], parent, folder_name, True)
            blob_id = store_blob(h.db, tmp, digest, size, head)
            item_id = insert_item(h.db, user["id"], parent, parts[-1], False, blob_id, size)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    h.send_json({"item": item_dict(get_item(h, user, item_id))}, 201)


def api_drive_rename(h, item_id):
    user = h.require_user()
    item = get_item(h, user, item_id)
    name = valid_name(h.read_json().get("name"))
    if name.lower() in sibling_names(h.db, user["id"], item["parent_id"], exclude=item["id"]):
        raise ApiError(409, "Something with that name is already in this folder")
    with h.db:
        h.db.execute("UPDATE drive_items SET name = ?, updated_at = ? WHERE id = ?",
                     (name, int(time.time()), item["id"]))
    h.send_json({"item": item_dict(get_item(h, user, item["id"]))})


def api_drive_delete(h, item_id):
    user = h.require_user()
    item = get_item(h, user, item_id)
    with h.db:
        h.db.execute("DELETE FROM drive_items WHERE id = ?", (item["id"],))  # folders cascade
    gc_blobs(h.db)
    h.send_json({"ok": True})


def api_drive_content(h, item_id):
    user = h.require_user()
    item = get_item(h, user, item_id)
    if item["is_folder"]:
        return send_folder_zip(h, user, item)
    h.send_file(blob_path(item["sha256"]), item["mime"], item["name"],
                "download" in h.query, item["size"])


def send_folder_zip(h, user, folder):
    fd, tmp = tempfile.mkstemp(dir=TMP_DIR, suffix=".zip")
    os.close(fd)
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED, allowZip64=True) as z:
            stack = [(folder["id"], folder["name"])]
            while stack:
                folder_id, path = stack.pop()
                children = h.db.execute(DRIVE_SELECT + " WHERE d.parent_id = ? AND d.owner_id = ?",
                                        (folder_id, user["id"])).fetchall()
                if not children:
                    z.writestr(path + "/", "")
                for c in children:
                    if c["is_folder"]:
                        stack.append((c["id"], f"{path}/{c['name']}"))
                    elif os.path.isfile(blob_path(c["sha256"])):
                        z.write(blob_path(c["sha256"]), f"{path}/{c['name']}")
        h.send_file(tmp, "application/zip", folder["name"] + ".zip", True)
    finally:
        os.remove(tmp)


# ======================================================================

ROUTES = [
    ("GET",    r"/api/me",                          api_me),
    ("PATCH",  r"/api/me",                          api_update_me),
    ("POST",   r"/api/me/avatar",                   api_set_avatar),
    ("DELETE", r"/api/me/avatar",                   api_delete_avatar),
    ("POST",   r"/api/me/password",                 api_change_password),
    ("POST",   r"/api/me/delete",                   api_delete_account),
    ("GET",    r"/api/config",                      api_config),
    ("GET",    r"/api/about",                       api_about),
    ("POST",   r"/api/me/welcomed",                 api_welcomed),
    ("GET",    r"/api/reset/([\w-]{20,60})",         api_reset_info),
    ("POST",   r"/api/reset",                       api_reset_password),
    ("POST",   r"/api/signup",                      api_signup),
    ("POST",   r"/api/login",                       api_login),
    ("POST",   r"/api/logout",                      api_logout),
    ("GET",    r"/api/posts",                       api_list_posts),
    ("GET",    r"/api/posts/new-count",             api_count_new),
    ("POST",   r"/api/posts",                       api_create_post),
    ("GET",    r"/api/posts/(\d+)",                 api_get_post),
    ("PATCH",  r"/api/posts/(\d+)",                 api_edit_post),
    ("DELETE", r"/api/posts/(\d+)",                 api_delete_post),
    ("POST",   r"/api/posts/(\d+)/like",            api_toggle_like),
    ("POST",   r"/api/posts/(\d+)/bookmark",        api_toggle_bookmark),
    ("GET",    r"/api/posts/(\d+)/replies",         api_list_replies),
    ("POST",   r"/api/posts/(\d+)/replies",         api_create_reply),
    ("DELETE", r"/api/replies/(\d+)",               api_delete_reply),
    ("DELETE", r"/api/attachments/(\d+)",           api_delete_attachment),
    ("GET",    r"/media/(\d+)/[^/]+",               api_media),
    ("GET",    r"/api/search",                      api_search_people),
    ("GET",    r"/api/users/(\w{1,20})",            api_profile),
    ("POST",   r"/api/users/(\w{1,20})/follow",     api_toggle_follow),
    ("POST",   r"/api/users/(\w{1,20})/block",      api_toggle_block),
    ("POST",   r"/api/users/(\w{1,20})/mute",       api_toggle_mute),
    ("GET",    r"/api/me/relations",                api_my_relations),
    ("GET",    r"/api/notifications",               api_notifications),
    ("GET",    r"/api/notifications/unread",        api_unread_count),
    ("POST",   r"/api/notifications/read",          api_mark_read),
    ("GET",    r"/api/messages",                    api_inbox),
    ("GET",    r"/api/messages/(\w{1,20})",         api_thread),
    ("POST",   r"/api/messages/(\w{1,20})",         api_send_message),
    ("PATCH",  r"/api/message/(\d+)",               api_edit_message),
    ("DELETE", r"/api/message/(\d+)",               api_delete_message),
    ("POST",   r"/api/reports",                     api_create_report),
    ("GET",    r"/api/admin",                       api_admin_overview),
    ("PATCH",  r"/api/admin/settings",              api_admin_settings),
    ("POST",   r"/api/admin/backup",                api_admin_backup),
    ("GET",    r"/api/admin/reports",               api_admin_reports),
    ("POST",   r"/api/admin/reports/(\d+)",         api_admin_resolve),
    ("GET",    r"/api/admin/users",                 api_admin_users),
    ("PATCH",  r"/api/admin/users/(\w{1,20})",      api_admin_update_user),
    ("POST",   r"/api/admin/users/(\w{1,20})/reset-link", api_admin_reset_link),
    ("GET",    r"/api/admin/invites",               api_admin_invites),
    ("POST",   r"/api/admin/invites",               api_admin_create_invite),
    ("DELETE", r"/api/admin/invites/([\w-]{1,40})", api_admin_revoke_invite),
    ("GET",    r"/api/drive",                       api_drive_list),
    ("POST",   r"/api/drive/folders",               api_drive_new_folder),
    ("POST",   r"/api/drive/files",                 api_drive_new_file),
    ("POST",   r"/api/drive/upload",                api_drive_upload),
    ("PATCH",  r"/api/drive/items/(\d+)",           api_drive_rename),
    ("DELETE", r"/api/drive/items/(\d+)",           api_drive_delete),
    ("PUT",    r"/api/drive/items/(\d+)/content",   api_drive_edit_text),
    ("GET",    r"/api/drive/items/(\d+)/content",   api_drive_content),
]


USAGE = """Usage:
  python3 server.py                     run the site
  python3 server.py backup              save a backup now
  python3 server.py invite [USES]       print a new invite link (default: single use)
  python3 server.py make-admin NAME     give NAME the admin role
  python3 server.py reset-password NAME print a one-time link to set a new password
"""


def cli(args):
    init_db()
    db = connect()
    if args[0] == "backup":
        print("Backup saved:", os.path.join(BACKUP_DIR, run_backup()))
    elif args[0] == "invite":
        with db:
            code = new_invite(db, None, int(args[1]) if len(args) > 1 else 1, note="from the command line")
        print(f"Invite code: {code}\nLink: <your site address>/#/join/{code}")
    elif args[0] == "make-admin" and len(args) == 2:
        with db:
            if not db.execute("UPDATE users SET is_admin = 1, suspended_at = NULL WHERE username = ?",
                              (args[1],)).rowcount:
                sys.exit(f"No user called {args[1]}")
        print(f"@{args[1]} is now an admin")
    elif args[0] == "reset-password" and len(args) == 2:
        row = db.execute("SELECT id FROM users WHERE username = ?", (args[1],)).fetchone()
        if not row:
            sys.exit(f"No user called {args[1]}")
        token = new_reset_link(db, row["id"], None)
        print(f"Reset link for @{args[1]} (works once, for {RESET_LINK_HOURS} hours):\n"
              f"<your site address>/#/reset/{token}\n"
              f"On this computer: http://127.0.0.1:{PORT}/#/reset/{token}")
    else:
        sys.exit(USAGE)


# ======================================================================
# Running, and stopping without dropping requests
# ======================================================================
class Server(ThreadingHTTPServer):
    """Counts requests in progress so a stop can wait for them to finish."""

    def __init__(self, *args, **kwargs):
        self.active = 0
        self.idle = threading.Condition()
        super().__init__(*args, **kwargs)

    def server_bind(self):
        if REUSE_PORT:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        super().server_bind()

    def process_request(self, request, client_address):
        with self.idle:
            self.active += 1
        try:
            super().process_request(request, client_address)
        except Exception:
            self.request_done()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.request_done()

    def request_done(self):
        with self.idle:
            self.active -= 1
            self.idle.notify_all()

    def finish_up(self):
        """After serve_forever() returns: take any connections already waiting, stop
        listening, then wait for every request in progress."""
        self.socket.setblocking(False)
        while True:
            try:
                request, address = self.socket.accept()
            except OSError:
                break
            request.setblocking(True)
            self.process_request(request, address)
        self.socket.close()
        deadline = time.time() + DRAIN_SECONDS
        with self.idle:
            while self.active and time.time() < deadline:
                self.idle.wait(deadline - time.time())
            return self.active


def sd_notify(message):
    """Tell systemd how we're doing (only when started by a Type=notify service)."""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(address)
            s.sendall(message.encode())
    except OSError:
        pass


def self_check():
    """Fail before saying 'ready' if the database or the page files aren't usable."""
    connect().execute("SELECT COUNT(*) FROM users").fetchone()
    for name in ("index.html", "app.js", "boot.js", "style.css", "icons.svg"):
        if not os.path.isfile(os.path.join(STATIC_DIR, name)):
            raise SystemExit(f"Missing static/{name}")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        cli(sys.argv[1:])
        sys.exit()
    init_db()
    self_check()
    server = Server((HOST, PORT), Handler)
    stopping = threading.Event()

    def stop(signum, frame):
        if stopping.is_set():           # second Ctrl+C: don't wait any longer
            os._exit(1)
        stopping.set()
        sd_notify("STOPPING=1")
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    threading.Thread(target=backup_loop, daemon=True).start()
    print(f"MiniSocial running at http://{HOST}:{PORT}  (Ctrl+C to stop)")
    if BACKUP_EVERY_HOURS > 0:
        print(f"Backups: every {BACKUP_EVERY_HOURS:g} h to {BACKUP_DIR} (keeping {BACKUP_KEEP})")
    if TRUST_PROXY:
        print("TRUST_PROXY is on: only run this way behind a tunnel or proxy on this machine")
    sd_notify("READY=1")
    server.serve_forever()
    if server.active:
        print(f"\nStopping: finishing {server.active} request(s) in progress...", flush=True)
    left = server.finish_up()
    if left:
        print(f"Gave up waiting for {left} request(s) after {DRAIN_SECONDS} s")
    print("Bye!")
