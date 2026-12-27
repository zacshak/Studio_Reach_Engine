"""Pipeline contract between System 1 (newly_added) and the Hermes scraper.

This is the IMPLEMENTATION. Hermes never imports it directly — it goes through
HermesScraper/scraper_interface.py, which re-exports only get_pending / read_lead
/ write_result and hides everything below (schema, triggers, connections, seeding).

The contract:
  - reads of newly_added go through a read-only connection (cannot write it)
  - writes go ONLY to scrape_tracker
scrape_tracker carries the game data (copied from newly_added by a trigger) PLUS the
scraped results, so it is self-contained for export.
"""
import json
import os
import re
import sqlite3
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from contextlib import closing
from email.errors import HeaderParseError
from email.headerregistry import Address
if __package__:
    from .discovery_recovery import SCHEMA as DISCOVERY_RECOVERY_SCHEMA
else:
    from discovery_recovery import SCHEMA as DISCOVERY_RECOVERY_SCHEMA

try:
    import libsql                      # Turso/libSQL client (sqlite3 DBAPI drop-in)
except ImportError:                    # not installed locally -> local sqlite path only
    libsql = None

# pipeline.py lives in the System 1 folder, alongside the DB it owns
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache.sqlite")
TIMEOUT = 15  # seconds to wait on a locked DB before raising


def _load_env():
    """Pull KEY=VALUE from the repo-root .env into os.environ (local convenience;
    in the cloud the host injects these as real env vars). Doesn't override existing."""
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
    if os.path.exists(p):
        for line in open(p, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


_load_env()
# When TURSO_DATABASE_URL is set, the whole pipeline talks to the remote Turso DB
# (cloud-shared). When it's empty, everything falls back to the local cache.sqlite —
# byte-identical to the pre-Turso behaviour, so local dev needs no creds.
TURSO_URL = os.environ.get("TURSO_DATABASE_URL", "")
TURSO_TOKEN = os.environ.get("TURSO_AUTH_TOKEN", "")

STATUSES = ("pending", "seeded", "scraped", "no_email", "invalid", "failed")
# 'scraped' = email recovered by scraping the studio site (higher provenance than
# 'seeded', which is Steam-provided). Treated exactly like 'seeded' downstream:
# it has an email, so it's out of the 'pending' work queue and into the mail flow.
# 'invalid' means a non-empty email-like value failed validation. It is quarantined
# from the outreach state machine and hidden from user-facing queues.
# Visible outreach states, in dashboard order. 'Sending' is an internal atomic
# claim state and is intentionally not exposed as a user-facing status.
# Pending = not triaged yet; Triaged = triage decided pass or flag (triage_decision
# says which); Accepted = approved for outreach, waiting for a draft.
MAIL_STATUSES = ("Pending", "Triaged", "Invalid", "Verifying", "Accepted", "Drafted", "Scheduled",
                 "Sent", "Replied")
INTERNAL_MAIL_STATUSES = ("Sending",)
# Accept moves Triaged -> Verifying; the verify job (Mail_Sender/verify_accepted.py) checks
# the email and media and moves it on to Accepted, or back to Triaged with email_issue set.
MAIL_TRANSITIONS = {
    "Verifying": "Triaged",
    "Drafted": "Accepted",
    "Scheduled": "Drafted",
    "Replied": "Sent",
}
# Pre-acceptance states, and the one a pre-acceptance row returns to (it keeps its
# triage decision, so it is Triaged again if it was ever triaged).
UNACCEPTED_STATUSES = ("Pending", "Triaged")
UNACCEPTED_SQL = "CASE WHEN triage_decision IS NULL THEN 'Pending' ELSE 'Triaged' END"

# Canonical scrape_tracker schema — ONE definition, used both for fresh DBs and
# for the rebuild migration below (SQLite's ALTER can only append a column, so
# positioning Mail_status after short_descript requires a table rebuild).
_SCHEMA = """(
    appid          INTEGER PRIMARY KEY,
    game_name      TEXT,
    short_descript TEXT,
    Mail_status    TEXT NOT NULL DEFAULT 'Pending',
    mail_template  INTEGER,
    scrape_status  TEXT NOT NULL DEFAULT 'pending',
    emails         TEXT,
    steam_url      TEXT,
    website        TEXT,
    support_info   TEXT,
    developers     TEXT,
    publishers     TEXT,
    genres         TEXT,
    added_at       TEXT,
    sent_at        TEXT,
    Require_Socials INTEGER NOT NULL DEFAULT 0,
    Socials_Data   TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(Socials_Data)),
    Socials_Request_ID TEXT,
    release_date   TEXT,
    triage_decision TEXT CHECK (triage_decision IN ('pass','flag')),
    triage_reason  TEXT,
    triage_criteria_id INTEGER,
    triaged_at     TEXT
)"""
# columns carried over on rebuild (all but Mail_status / mail_template, which take
# their defaults)
_REBUILD_COLS = ("appid, game_name, short_descript, scrape_status, emails, "
                 "steam_url, website, support_info, developers, publishers, "
                 "genres, added_at")
# Triage rubric text, shared by every game reviewed in one batch.
_TRIAGE_CRITERIA_SCHEMA = """(
    id          INTEGER PRIMARY KEY,
    text        TEXT NOT NULL UNIQUE,
    created_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)"""
# Additive triage columns. A human Keep turns a flag into pass (reason records it).
TRIAGE_COLUMNS = (
    ("triage_decision", "TEXT CHECK (triage_decision IN ('pass','flag'))"),
    ("triage_reason", "TEXT"),
    ("triage_criteria_id", "INTEGER"),
    ("triaged_at", "TEXT"),
)
# Bounce scanning (nightly reply check, review-mails.yml): only bounces received after `since` are
# processed, and each bounce message is handled once.
_BOUNCE_STATE_SCHEMA = """(
    id     INTEGER PRIMARY KEY CHECK (id = 1),
    since  TEXT NOT NULL
)"""
_BOUNCE_LOG_SCHEMA = """(
    message_id  TEXT PRIMARY KEY,
    recipient   TEXT,
    appids      TEXT,
    outcome     TEXT NOT NULL,
    detail      TEXT,
    seen_at     TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)"""
_EMAIL_VERIFICATION_CACHE_SCHEMA = """(
    email        TEXT PRIMARY KEY,
    result_json  TEXT NOT NULL,
    verified_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)"""

# Separate metadata avoids rebuilding scrape_tracker and stays compatible with old readers.
_MAIL_SEND_ATTEMPT_SCHEMA = """(
    appid       INTEGER PRIMARY KEY REFERENCES scrape_tracker(appid) ON DELETE CASCADE,
    token       TEXT NOT NULL,
    message_id  TEXT,
    started_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)"""

# Sending accounts (multi-account rotation). Passwords never live here: they come from
# the SENDER_ACCOUNTS secret. daily_cap is mails per rolling 24 hours; 0 = not used.
_SENDER_ACCOUNTS_SCHEMA = """(
    email            TEXT PRIMARY KEY,
    provider         TEXT NOT NULL CHECK (provider IN ('google','microsoft')),
    daily_cap        INTEGER NOT NULL DEFAULT 0 CHECK (daily_cap >= 0),
    display_name     TEXT,
    last_status      TEXT,
    last_checked_at  TEXT,
    added_at         TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)"""
# Microsoft sign-in tokens for sending accounts, encrypted with MS_TOKEN_KEY (GitHub secret).
# Test mails to addresses no checker can settle (Mail_Sender/address_probe.py). One row per
# address, its history in address_test_log; webapp/address-tests.js keeps the same schema.
_ADDRESS_TESTS_SCHEMA = """(
    email      TEXT PRIMARY KEY,
    status     TEXT NOT NULL,
    why        TEXT,
    batch      TEXT,
    message_id TEXT,
    queued_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    sent_at    TEXT,
    status_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    detail     TEXT,
    reply      TEXT
)"""
_ADDRESS_TEST_LOG_SCHEMA = """(
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    email   TEXT NOT NULL,
    at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    event   TEXT NOT NULL,
    detail  TEXT,
    notice  TEXT
)"""
_ADDRESS_TEST_STATE_SCHEMA = "(id INTEGER PRIMARY KEY CHECK (id = 1), paused_until TEXT, reason TEXT)"
_OAUTH_TOKENS_SCHEMA = """(
    email       TEXT PRIMARY KEY,
    token_enc   TEXT NOT NULL,
    updated_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)"""
# One row per mail SMTP accepted, by sending account; counts against daily_cap.
_MAIL_SEND_LOG_SCHEMA = """(
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    appid    INTEGER NOT NULL,
    sender   TEXT NOT NULL,
    sent_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)"""

# One review per conversation (game): what was decided and up to which message. Same schema as
# webapp/reviews.js REVIEW_SCHEMA, which also creates it on demand.
_REPLY_REVIEWS_SCHEMA = """(
    appid INTEGER PRIMARY KEY,
    reviewed_at TEXT NOT NULL,
    reviewed_through TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('replied','skipped','no_action','follow_up')),
    follow_up_after TEXT,
    note TEXT
)"""

# Direct outreach: mails sent by hand (outside the SRE send run) to studios that are not leads
# in scrape_tracker, e.g. careers inboxes. The reply check follows their threads like
# SRE mails. Their conversation key in mail_replies / reply_reviews is -id (negative, so it can
# never collide with a Steam appid). Same schema as webapp/direct.js DIRECT_SCHEMA.
_DIRECT_OUTREACH_SCHEMA = """(
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign   TEXT NOT NULL,
    studio     TEXT NOT NULL,
    contact    TEXT,
    email      TEXT NOT NULL,
    mailbox    TEXT NOT NULL,
    subject    TEXT,
    message_id TEXT NOT NULL UNIQUE,
    sent_at    TEXT NOT NULL,
    note       TEXT,
    added_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)"""

# The conversation after our outreach, for the dashboard's Replies view. One row per message
# (reply_id = its Message-ID): direction 'in' = the studio's message, 'out' = our own later
# message in the same thread. status of an 'in' row: unread / read (the mailbox's read flag)
# or replied (we mailed after it); 'out' rows are 'sent'. our_* is the outreach mail.
_MAIL_REPLIES_SCHEMA = """(
    reply_id     TEXT PRIMARY KEY,
    appid        INTEGER NOT NULL,
    mailbox      TEXT NOT NULL,
    from_name    TEXT,
    from_addr    TEXT,
    subject      TEXT,
    received_at  TEXT,
    body         TEXT,
    status       TEXT NOT NULL DEFAULT 'unread',
    our_subject  TEXT,
    our_body     TEXT,
    our_sent_at  TEXT,
    updated_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    mark_read_pending INTEGER NOT NULL DEFAULT 0,
    direction    TEXT NOT NULL DEFAULT 'in'
)"""

# Where the reply check stopped in each mailbox (Mail_Sender/reply_watch.py), so the next check
# reads only mail that arrived since. state is JSON: Gmail API mailboxes keep a historyId, IMAP
# mailboxes the UIDVALIDITY and next UID of each folder.
_MAILBOX_CURSOR_SCHEMA = """(
    mailbox     TEXT PRIMARY KEY,
    state       TEXT NOT NULL,
    updated_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)"""

# Replies to studios that the owner approved, waiting to be sent from the mailbox that received
# the studio's mail (Mail_Sender/reply_send.py, send-replies.yml). One row per reply; a row is
# sent at most once: queued -> sending -> sent, or failed (never retried on its own).
_REPLY_OUTBOX_SCHEMA = """(
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    appid        INTEGER NOT NULL,
    mailbox      TEXT NOT NULL,
    to_addr      TEXT NOT NULL,
    subject      TEXT NOT NULL,
    body         TEXT NOT NULL,
    in_reply_to  TEXT NOT NULL UNIQUE,
    message_id   TEXT,
    status       TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','sending','sent','failed')),
    error        TEXT,
    created_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    sent_at      TEXT
)"""

# tracker columns seeded from newly_added (the rest are filled by the scraper)
SEED_COLS = ("appid", "game_name", "short_descript", "steam_url",
             "website", "support_info", "developers", "publishers", "genres")

# newly_added columns the trigger reads. System 1 adds these lazily (only when a
# lead carries that field), so the trigger could reference a not-yet-created
# column and abort System 1's insert at fire time. init_tracker guarantees they
# exist first. (TEXT is harmless: System 1 stores everything as TEXT too.)
_TRIGGER_NEEDS = ("name", "short_description", "website", "support_info",
                  "developers", "publishers", "genres", "release_date")

# Auto-sync trigger. Uses INSERT ... WHERE NOT EXISTS (NOT "INSERT OR IGNORE"):
# an outer `INSERT OR REPLACE` on newly_added (cache_put does this on re-fetch)
# would override an inner IGNORE and wipe scrape progress — the NOT EXISTS guard
# avoids any conflict, so an existing tracker row is left completely untouched.
# A lead whose support_info already carries a valid email is born 'seeded' with that
# email pre-filled, so Hermes never has to scrape it. A missing or malformed Steam email
# (e.g. a website or "<redacted>" in the email box) is dropped: the lead is born Pending
# with no email, so it is triaged and researched like any other no-email game.
_TRIGGER_SQL = """
CREATE TRIGGER IF NOT EXISTS trg_sync_scrape_tracker
AFTER INSERT ON newly_added
BEGIN
  INSERT INTO scrape_tracker
    (appid, game_name, short_descript, scrape_status, emails,
     Mail_status, steam_url, website, support_info, developers, publishers, genres, added_at, release_date)
  SELECT
    NEW.appid,
    NEW.name,
    NEW.short_description,
    CASE
      WHEN nullif(trim(json_extract(coalesce(NEW.support_info,'{}'),'$.email')),'') IS NOT NULL
       AND instr(trim(json_extract(coalesce(NEW.support_info,'{}'),'$.email')), '@') > 1
       AND instr(substr(trim(json_extract(coalesce(NEW.support_info,'{}'),'$.email')),
                        instr(trim(json_extract(coalesce(NEW.support_info,'{}'),'$.email')), '@') + 1), '.') > 1
       AND trim(json_extract(coalesce(NEW.support_info,'{}'),'$.email')) NOT LIKE '% %'
        THEN 'seeded'
      ELSE 'pending'
    END,
    CASE
      WHEN nullif(trim(json_extract(coalesce(NEW.support_info,'{}'),'$.email')),'') IS NOT NULL
       AND instr(trim(json_extract(coalesce(NEW.support_info,'{}'),'$.email')), '@') > 1
       AND instr(substr(trim(json_extract(coalesce(NEW.support_info,'{}'),'$.email')),
                        instr(trim(json_extract(coalesce(NEW.support_info,'{}'),'$.email')), '@') + 1), '.') > 1
       AND trim(json_extract(coalesce(NEW.support_info,'{}'),'$.email')) NOT LIKE '% %'
        THEN trim(json_extract(coalesce(NEW.support_info,'{}'),'$.email'))
    END,
    'Pending',
    'https://store.steampowered.com/app/' || NEW.appid || '/',
    NEW.website,
    NEW.support_info,
    (SELECT group_concat(value, ', ')
       FROM json_each(coalesce(NEW.developers,'[]'))),
    (SELECT group_concat(value, ', ')
       FROM json_each(coalesce(NEW.publishers,'[]'))),
    (SELECT group_concat(json_extract(value,'$.description'), ', ')
       FROM json_each(coalesce(NEW.genres,'[]'))),
    NEW.fetched_at,
    CASE WHEN json_valid(NEW.release_date) THEN
      CASE WHEN json_type(NEW.release_date, '$.date') = 'text'
        THEN nullif(trim(json_extract(NEW.release_date, '$.date')), '') END
    END
  WHERE NOT EXISTS (SELECT 1 FROM scrape_tracker WHERE appid = NEW.appid);
END
"""

_ensured = False  # init_tracker() runs once per process, not on every call


class _Rows:
    """Buffers a libsql cursor so sqlite3-style call sites keep working: libsql
    cursors aren't directly iterable and exhaust on read, so we fetch up front."""
    def __init__(self, cur):
        self.rowcount = getattr(cur, "rowcount", -1)
        self._rows = cur.fetchall()
        self._i = 0

    def __iter__(self):
        return iter(self._rows)

    def fetchall(self):
        return self._rows

    def fetchone(self):
        if self._i < len(self._rows):
            self._i += 1
            return self._rows[self._i - 1]
        return None


def retryable_db_error(exc):
    return any(s in str(exc).lower() for s in (
        "dns error", "failed to lookup", "error trying to connect", "connection refused",
        "connection reset", "connection closed", "stream not found", "timed out",
        "timeout", "unexpected eof", "incomplete message", "broken pipe",
        "status=502", "status=503", "status=504"))


class _Conn:
    """Thin libsql connection proxy: execute() returns a buffered, iterable result
    and closing a write scope rolls back unfinished work without losing a clean handle."""
    def __init__(self, raw):
        self._raw = raw
        self._in_transaction = False

    def execute(self, *a):
        sql = str(a[0]).lstrip().upper()
        read = sql.startswith(("SELECT", "PRAGMA"))
        for attempt in range(4):
            try:
                if self._raw is None:
                    self._raw = libsql.connect(TURSO_URL, auth_token=TURSO_TOKEN)
                if not read:
                    # A failed response can still have opened or mutated a transaction.
                    self._in_transaction = True
                result = _Rows(self._raw.execute(*a))
                if sql.split()[0] in ("COMMIT", "END", "ROLLBACK") and not sql.startswith("ROLLBACK TO"):
                    self._in_transaction = False
                return result
            except Exception as exc:
                active = self._in_transaction or getattr(self._raw, "in_transaction", False) is True
                if active or not read or not retryable_db_error(exc) or attempt == 3:
                    raise
                delay = 2 ** attempt
                print(f"Turso read failed; reconnecting in {delay}s ({exc})", file=sys.stderr)
                self.invalidate()
                time.sleep(delay)

    def invalidate(self):
        raw, self._raw = self._raw, None
        self._in_transaction = False
        try:
            if raw is not None:
                raw.close()
        except Exception:
            pass

    def close(self):
        if self._in_transaction or getattr(self._raw, "in_transaction", False) is True:
            try:
                self.rollback()
            except Exception:
                # Never retain an uncertain transaction for the next caller to commit.
                self.invalidate()

    def commit(self):
        self._raw.commit()
        self._in_transaction = False

    def rollback(self):
        self._raw.rollback()
        self._in_transaction = False

    def executescript(self, script):
        self._in_transaction = True
        return self._raw.executescript(script)

    def __getattr__(self, n):
        return getattr(self._raw, n)


class _ReadView:
    """Borrow the shared connection without owning an enclosing write transaction."""
    def __init__(self, conn):
        self._conn = conn

    def close(self):
        pass

    def __getattr__(self, name):
        return getattr(self._conn, name)


# ponytail: one cached remote connection PER THREAD — a fresh libsql.connect() is a
# ~1.1s handshake to ap-south-1, and every query paid it. libsql connections are
# thread-bound (can't be used off the thread that opened them), so the web app's
# optimistic-UI background threads each need their own. thread-local gives that: the
# main script thread reuses one, each daemon worker lazily opens its own. close()
# rolls back unfinished writes but preserves the clean connection for reuse.
_TLS = threading.local()


def _turso():
    conn = getattr(_TLS, "conn", None)
    if conn is None:
        conn = _Conn(libsql.connect(TURSO_URL, auth_token=TURSO_TOKEN))
        _TLS.conn = conn
    return conn


def reconnect():
    """Discard this thread's remote handle before retrying an idempotent operation."""
    conn = getattr(_TLS, "conn", None)
    if conn is not None:
        conn.invalidate()


def _rw():
    if TURSO_URL:
        return _turso()
    return sqlite3.connect(DB_PATH, timeout=TIMEOUT)


def _ro():
    if TURSO_URL:
        # Turso has no local mode=ro handle; the read-only contract (guarding
        # newly_added from Hermes) is relaxed in cloud mode — Hermes runs locally.
        return _ReadView(_turso())
    # read-only handle: any write raises sqlite3.OperationalError
    return sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=TIMEOUT)


def connect():
    """A writable connection for the discovery scripts (batch_fetch / find_new /
    lead_discovery), so they write to the SAME store as the rest of the pipeline —
    Turso when configured, else the local file (tests). They own newly_added /
    known_comingsoon; this just hands them the right connection."""
    return _rw()


def _ddl_text(sql):
    """A CREATE statement reduced for comparison with the copy the database stores: without
    IF NOT EXISTS and without any whitespace. SQLite stores the text as written; Turso
    re-formats it ("nullif (trim (" for "nullif(trim("), so spacing cannot be compared.
    Letter case is kept: a changed string literal must still count as a change."""
    return re.sub(r"\s+", "", re.sub(r"(?i)\bIF\s+NOT\s+EXISTS\b", "", sql or "")).rstrip(";")


def init_tracker():
    """Create the tracker table + auto-sync trigger; enable WAL. Idempotent.

    On a database that is already set up this only reads. Every job runs it at start, and
    each CREATE ... IF NOT EXISTS is still a write to Turso: about 25 of them in one open
    transaction, plus dropping and re-creating the trigger, held the database's single write
    lock for several seconds at the start of every job while the dashboard's writes waited."""
    global _ensured
    with closing(_rw()) as conn:
        if not TURSO_URL:
            conn.execute("PRAGMA journal_mode=WAL")  # local: readers don't block writer
            # (Turso manages its own storage/concurrency — WAL pragma N/A there)
        objects = dict(conn.execute("SELECT name, sql FROM sqlite_master").fetchall())

        def create(name, ddl):
            """Run a CREATE ... IF NOT EXISTS only when the table or index is missing."""
            if name not in objects:
                conn.execute(ddl)
                objects[name] = ddl

        create("scrape_tracker", f"CREATE TABLE IF NOT EXISTS scrape_tracker {_SCHEMA}")
        create("pending_discovery", DISCOVERY_RECOVERY_SCHEMA)
        # migrate older DBs whose table predates a column (IF NOT EXISTS won't add it)
        have = {c[1] for c in conn.execute("PRAGMA table_info(scrape_tracker)")}
        if "support_info" not in have:
            conn.execute("ALTER TABLE scrape_tracker ADD COLUMN support_info TEXT")
        if "scraped_at" in have and "added_at" not in have:
            conn.execute("ALTER TABLE scrape_tracker RENAME COLUMN scraped_at TO added_at")
        # add Mail_status IN POSITION (after short_descript) via a one-time rebuild —
        # ALTER ADD COLUMN can only append, so we recreate the table from _SCHEMA and
        # copy the existing rows over (Mail_status takes its 'Pending' default). The
        # trigger must be dropped first — it references scrape_tracker, so the table
        # can't be dropped while it exists; it's recreated below regardless.
        if "Mail_status" not in {c[1] for c in conn.execute("PRAGMA table_info(scrape_tracker)")}:
            conn.executescript(
                "DROP TRIGGER IF EXISTS trg_sync_scrape_tracker;"
                "DROP TABLE IF EXISTS _scrape_tracker_new;"
                f"CREATE TABLE _scrape_tracker_new {_SCHEMA};"
                f"INSERT INTO _scrape_tracker_new ({_REBUILD_COLS}) "
                f"SELECT {_REBUILD_COLS} FROM scrape_tracker;"
                "DROP TABLE scrape_tracker;"
                "ALTER TABLE _scrape_tracker_new RENAME TO scrape_tracker;")
        # drop the unused country/engine columns; add mail_template (the chosen mail
        # variant, set on mail approval). ALTER DROP/ADD COLUMN needs SQLite >= 3.35.
        cols = {c[1] for c in conn.execute("PRAGMA table_info(scrape_tracker)")}
        for dead in ("country", "engine"):
            if dead in cols:
                conn.execute(f"ALTER TABLE scrape_tracker DROP COLUMN {dead}")
        if "mail_template" not in cols:
            conn.execute("ALTER TABLE scrape_tracker ADD COLUMN mail_template INTEGER")
        if "sent_at" not in cols:
            conn.execute("ALTER TABLE scrape_tracker ADD COLUMN sent_at TEXT")
        if "Require_Socials" not in cols:
            conn.execute("ALTER TABLE scrape_tracker ADD COLUMN Require_Socials "
                         "INTEGER NOT NULL DEFAULT 0")
        if "Socials_Data" not in cols:
            conn.execute("ALTER TABLE scrape_tracker ADD COLUMN Socials_Data "
                         "TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(Socials_Data))")
        if "Socials_Request_ID" not in cols:
            conn.execute("ALTER TABLE scrape_tracker ADD COLUMN Socials_Request_ID TEXT")
        if "release_date" not in cols:
            conn.execute("ALTER TABLE scrape_tracker ADD COLUMN release_date TEXT")
        for name, decl in TRIAGE_COLUMNS:
            if name not in cols:
                conn.execute(f"ALTER TABLE scrape_tracker ADD COLUMN {name} {decl}")
        create("triage_criteria", f"CREATE TABLE IF NOT EXISTS triage_criteria {_TRIAGE_CRITERIA_SCHEMA}")
        if "email_issue" not in cols:  # why the last email was dropped (JSON), for the dashboard
            conn.execute("ALTER TABLE scrape_tracker ADD COLUMN email_issue TEXT")
        if "dev_game_count" not in cols:  # games the developer has on Steam, set at discovery
            conn.execute("ALTER TABLE scrape_tracker ADD COLUMN dev_game_count INTEGER")
        create("mail_bounce_state", f"CREATE TABLE IF NOT EXISTS mail_bounce_state {_BOUNCE_STATE_SCHEMA}")
        create("mail_bounce_log", f"CREATE TABLE IF NOT EXISTS mail_bounce_log {_BOUNCE_LOG_SCHEMA}")
        create("email_verification_cache", "CREATE TABLE IF NOT EXISTS email_verification_cache "
               f"{_EMAIL_VERIFICATION_CACHE_SCHEMA}")
        create("mail_send_attempt", "CREATE TABLE IF NOT EXISTS mail_send_attempt "
               f"{_MAIL_SEND_ATTEMPT_SCHEMA}")
        if "sender" not in {c[1] for c in conn.execute("PRAGMA table_info(mail_send_attempt)")}:
            conn.execute("ALTER TABLE mail_send_attempt ADD COLUMN sender TEXT")
        create("sender_accounts", f"CREATE TABLE IF NOT EXISTS sender_accounts {_SENDER_ACCOUNTS_SCHEMA}")
        create("mail_send_log", f"CREATE TABLE IF NOT EXISTS mail_send_log {_MAIL_SEND_LOG_SCHEMA}")
        create("oauth_tokens", f"CREATE TABLE IF NOT EXISTS oauth_tokens {_OAUTH_TOKENS_SCHEMA}")
        create("address_tests", f"CREATE TABLE IF NOT EXISTS address_tests {_ADDRESS_TESTS_SCHEMA}")
        create("address_test_log", f"CREATE TABLE IF NOT EXISTS address_test_log {_ADDRESS_TEST_LOG_SCHEMA}")
        create("address_test_state", f"CREATE TABLE IF NOT EXISTS address_test_state {_ADDRESS_TEST_STATE_SCHEMA}")
        create("address_tests_status", "CREATE INDEX IF NOT EXISTS address_tests_status "
               "ON address_tests(status, sent_at)")
        create("address_test_log_email", "CREATE INDEX IF NOT EXISTS address_test_log_email "
               "ON address_test_log(email, id)")
        create("address_test_log_at", "CREATE INDEX IF NOT EXISTS address_test_log_at "
               "ON address_test_log(at)")
        create("mail_replies", f"CREATE TABLE IF NOT EXISTS mail_replies {_MAIL_REPLIES_SCHEMA}")
        create("reply_reviews", f"CREATE TABLE IF NOT EXISTS reply_reviews {_REPLY_REVIEWS_SCHEMA}")
        create("direct_outreach", f"CREATE TABLE IF NOT EXISTS direct_outreach {_DIRECT_OUTREACH_SCHEMA}")
        create("mailbox_cursor", f"CREATE TABLE IF NOT EXISTS mailbox_cursor {_MAILBOX_CURSOR_SCHEMA}")
        create("reply_outbox", f"CREATE TABLE IF NOT EXISTS reply_outbox {_REPLY_OUTBOX_SCHEMA}")
        if "mark_read_pending" not in {c[1] for c in conn.execute("PRAGMA table_info(mail_replies)")}:
            # set by the dashboard's Mark as read; cleared once the mailbox has the read flag
            conn.execute("ALTER TABLE mail_replies ADD COLUMN mark_read_pending INTEGER NOT NULL DEFAULT 0")
        if "direction" not in {c[1] for c in conn.execute("PRAGMA table_info(mail_replies)")}:
            # 'in' = the studio's message, 'out' = ours later in the same thread
            conn.execute("ALTER TABLE mail_replies ADD COLUMN direction TEXT NOT NULL DEFAULT 'in'")
        create("mail_send_log_sender_time", "CREATE INDEX IF NOT EXISTS mail_send_log_sender_time "
               "ON mail_send_log(sender, sent_at)")
        # Turso bills every row a query scans. The dashboard and the send loop repeat these
        # lookups all day, so without an index each one re-reads the whole table.
        create("mail_send_log_time", "CREATE INDEX IF NOT EXISTS mail_send_log_time "
               "ON mail_send_log(sent_at, sender)")
        create("mail_replies_appid", "CREATE INDEX IF NOT EXISTS mail_replies_appid "
               "ON mail_replies(appid)")
        create("mail_send_log_appid", "CREATE INDEX IF NOT EXISTS mail_send_log_appid "
               "ON mail_send_log(appid)")
        create("mail_replies_mark_read", "CREATE INDEX IF NOT EXISTS mail_replies_mark_read "
               "ON mail_replies(mark_read_pending) WHERE mark_read_pending=1")
        create("direct_outreach_email", "CREATE INDEX IF NOT EXISTS direct_outreach_email "
               "ON direct_outreach(lower(trim(email)))")
        create("scrape_tracker_status", "CREATE INDEX IF NOT EXISTS scrape_tracker_status "
               "ON scrape_tracker(Mail_status, triage_decision, scrape_status)")
        # Column order is not a contract. Preserve additive columns, indexes and triggers.
        # guarantee the columns the trigger reads exist on newly_added, so an insert
        # can never abort with "no such column: NEW.x" (see _TRIGGER_NEEDS)
        na = {c[1] for c in conn.execute("PRAGMA table_info(newly_added)")}
        if na:  # newly_added exists (System 1 owns it); add only what's missing
            for col in _TRIGGER_NEEDS:
                if col not in na:
                    conn.execute(f'ALTER TABLE newly_added ADD COLUMN "{col}" TEXT')
        # Keep the trigger at its latest definition: re-create it only when the stored one
        # differs. COMMIT the DROP before the CREATE: on some libsql clients the two share an
        # uncommitted implicit tx and the CREATE runs while the trigger still exists
        # server-side -> "trigger already exists". CREATE ... IF NOT EXISTS is a further
        # guard so this can never abort the run.
        if _ddl_text(objects.get("trg_sync_scrape_tracker")) != _ddl_text(_TRIGGER_SQL):
            conn.execute("DROP TRIGGER IF EXISTS trg_sync_scrape_tracker")
            conn.commit()
            conn.execute(_TRIGGER_SQL)
        if getattr(conn, "_in_transaction", False) or getattr(conn, "in_transaction", False) is True:
            conn.commit()      # only when something was created: a current database gets no write
    _ensured = True


def _ensure():
    if not _ensured:
        init_tracker()


BULK_ROWS = 300   # rows per bulk statement: one round trip each, small enough for any payload limit


def _chunks(rows, size=BULK_ROWS):
    return [rows[i:i + size] for i in range(0, len(rows), size)]


def _jload(v):
    try:
        return json.loads(v) if isinstance(v, str) else v
    except json.JSONDecodeError:
        return None


def normalize_email(raw):
    """Return the first deliverable address, or '' for missing/malformed input."""
    if not isinstance(raw, str):
        return ""
    addr = ((raw or "").split(",", 1)[0] or "").strip()
    if not addr or any(ch.isspace() for ch in addr):
        return ""
    try:
        parsed = Address(addr_spec=addr)
    except (ValueError, HeaderParseError):
        return ""
    if not parsed.username or not parsed.domain or "." not in parsed.domain:
        return ""
    return addr


def email_state(raw):
    """Classify a stored email as missing, valid, or invalid."""
    if raw is not None and not isinstance(raw, str):
        return "invalid"
    value = (raw or "").strip()
    if not value:
        return "missing"
    return "valid" if normalize_email(value) else "invalid"


def _email_cache_key(email):
    return email.strip().casefold() if isinstance(email, str) else ""


def get_email_verification(email):
    """Return a cached definitive QEV response for an email, if present."""
    key = _email_cache_key(email)
    if not key:
        return None
    _ensure()
    with closing(_ro()) as conn:
        row = conn.execute(
            "SELECT result_json FROM email_verification_cache WHERE email=?", (key,)
        ).fetchone()
    if not row:
        return None
    try:
        result = json.loads(row[0])
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(result, dict) or str(result.get("result", "")).lower() not in ("valid", "invalid"):
        return None
    if "email" in result and _email_cache_key(result["email"]) != key:
        return None
    return result


def cache_email_verification(email, result):
    """Cache only definitive QEV responses; unknown results remain retryable."""
    key = _email_cache_key(email)
    outcome = str(result.get("result", "")).lower() if isinstance(result, dict) else ""
    if not key or outcome not in ("valid", "invalid"):
        return False
    if "email" in result and _email_cache_key(result["email"]) != key:
        return False
    try:
        encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return False
    _ensure()
    with closing(_rw()) as conn:
        conn.execute(
            "INSERT INTO email_verification_cache (email, result_json) VALUES (?, ?) "
            "ON CONFLICT(email) DO UPDATE SET result_json=excluded.result_json, "
            "verified_at=CURRENT_TIMESTAMP",
            (key, encoded),
        )
        conn.commit()
    return True


def _without_known_invalid(conn, emails):
    """Drop addresses already verified invalid (or bounced), so research cannot loop on
    an address we know is dead. Keeps the original order."""
    if not isinstance(emails, str):
        return emails
    parts = [e.strip() for e in emails.split(",") if e.strip()]
    if not parts:
        return emails
    dead = set()
    for email in parts:
        row = conn.execute("SELECT result_json FROM email_verification_cache WHERE email=?",
                           (_email_cache_key(email),)).fetchone()
        if row and str((_jload(row[0]) or {}).get("result", "")).lower() == "invalid":
            dead.add(email)
    return ", ".join(e for e in parts if e not in dead)


def discovery_status(raw):
    """Map a Steam contact value to its initial scrape_tracker state. A malformed value
    counts as no email ('pending'), so the lead stays reviewable and gets researched."""
    return "seeded" if email_state(raw) == "valid" else "pending"


def _names(v):
    """developers/publishers JSON ['A','B'] -> 'A, B'."""
    return ", ".join(str(x) for x in (_jload(v) or []))


def _genres(v):
    """genres JSON [{id,description}] -> 'Action, Indie'."""
    return ", ".join(g.get("description", "") for g in (_jload(v) or [])
                     if isinstance(g, dict))


def _support_email(v):
    """support_info JSON {'email','url'} -> the email (or '' if none)."""
    d = _jload(v)
    return (d.get("email") or "").strip() if isinstance(d, dict) else ""


def _release_date(value):
    """Preserve Steam's display date, including approximate dates and TBA."""
    data = _jload(value)
    date = data.get("date") if isinstance(data, dict) else None
    return date.strip() or None if isinstance(date, str) else None


def seed_pending():
    """Backfill and reconcile discovery states from newly_added.

    Only untouched leads are reconciled; accepted/sent leads keep their outreach
    history. Returns the number of rows newly added to scrape_tracker.

    Writes go out in bulk and only for rows that actually change. The database has one
    writer at a time, and a statement per row (about 0.5 s each from a GitHub runner) held
    that write lock for 14 minutes with 1,720 untriaged games, stalling every dashboard
    write for as long.
    """
    _ensure()
    with closing(_ro()) as ro:
        src = ro.execute(
            "SELECT appid, name, short_description, website, support_info, "
            "developers, publishers, genres, fetched_at, release_date FROM newly_added").fetchall()
        have = {r[0]: r[1:] for r in ro.execute(
            "SELECT appid, scrape_status, Mail_status, emails, triage_decision FROM scrape_tracker")}
    updates, inserts = [], []
    for appid, name, brief, website, support, devs, pubs, genres, fetched_at, release in src:
        email = _support_email(support)
        status = discovery_status(email)
        # A malformed Steam email is dropped, never stored: the lead has no email.
        stored_email = email if status == "seeded" else None
        if appid in have:
            current_scrape, current_mail, current_email, triage = have[appid]
            if (current_mail in ("Pending", "Triaged", "Invalid")
                    and current_scrape in ("pending", "seeded", "invalid")):
                target_mail = "Pending" if triage is None else "Triaged"   # UNACCEPTED_SQL
                if (current_scrape, current_email, current_mail) != (status, stored_email, target_mail):
                    updates.append([appid, status, stored_email])
            continue
        inserts.append([appid, name, brief, f"https://store.steampowered.com/app/{appid}/",
                        website or "", support or "", _names(devs), _names(pubs), _genres(genres),
                        stored_email, status, "Pending", fetched_at, _release_date(release)])
        have[appid] = (status, "Pending", stored_email, None)
    if not updates and not inserts:
        return 0
    columns = (*SEED_COLS, "emails", "scrape_status", "Mail_status", "added_at", "release_date")
    with closing(_rw()) as conn:
        for chunk in _chunks(updates):
            # The status guard repeats the check above inside the statement, so a game
            # accepted or sent since the read is left alone.
            conn.execute(
                "UPDATE scrape_tracker SET scrape_status=json_extract(j.value,'$[1]'), "
                f"emails=json_extract(j.value,'$[2]'), Mail_status={UNACCEPTED_SQL} "
                "FROM json_each(?) AS j WHERE scrape_tracker.appid=json_extract(j.value,'$[0]') "
                "AND scrape_tracker.Mail_status IN ('Pending','Triaged','Invalid') "
                "AND scrape_tracker.scrape_status IN ('pending','seeded','invalid')",
                (json.dumps(chunk),))
        for chunk in _chunks(inserts):
            conn.execute(
                f"INSERT INTO scrape_tracker ({','.join(columns)}) SELECT "
                + ",".join(f"json_extract(value,'$[{i}]')" for i in range(len(columns)))
                + " FROM json_each(?) WHERE NOT EXISTS "
                "(SELECT 1 FROM scrape_tracker s WHERE s.appid=json_extract(value,'$[0]'))",
                (json.dumps(chunk),))
        conn.commit()
    return len(inserts)


def get_pending(limit=None):
    """Unresolved and failed leads not yet accepted, eligible for scraping."""
    if limit is not None and (not isinstance(limit, int) or limit < 1):
        raise ValueError("limit must be a positive integer")
    _ensure()
    with closing(_ro()) as conn:
        q = ("SELECT appid FROM scrape_tracker WHERE scrape_status IN ('pending','failed') "
             "AND Mail_status IN ('Pending','Triaged') ORDER BY appid")
        if limit:
            rows = conn.execute(q + " LIMIT ?", (limit,)).fetchall()
        else:
            rows = conn.execute(q).fetchall()
    return [r[0] for r in rows]


def scrape_status_appids(*statuses):
    """Appids at any of the given scrape_status values ('pending'|'seeded'|'scraped'|
    'no_email'|'invalid'|'failed')."""
    if not statuses or any(status not in STATUSES for status in statuses):
        raise ValueError(f"statuses must be one or more of {STATUSES}")
    _ensure()
    placeholders = ",".join("?" * len(statuses))
    with closing(_ro()) as conn:
        rows = conn.execute(
            f"SELECT appid FROM scrape_tracker WHERE scrape_status IN ({placeholders}) "
            "ORDER BY appid", statuses).fetchall()
    return [r[0] for r in rows]


def pending_websites():
    """Website URLs of every 'pending' lead that actually has one (non-empty),
    as a flat list. The scrape target list for fishing emails off studio sites."""
    return [w for _, w in pending_leads()]


def pending_leads():
    """(appid, website) for every 'pending' lead that has a non-empty website.
    Lets a caller map a scraped URL back to the lead it belongs to."""
    _ensure()
    with closing(_ro()) as conn:
        rows = conn.execute(
            "SELECT appid, website FROM scrape_tracker "
            "WHERE scrape_status='pending' AND website IS NOT NULL AND website<>'' "
            "ORDER BY appid").fetchall()
    return [(r[0], r[1]) for r in rows]


def read_lead(appid):
    """The complete newly_added row for one appid, as a {column: value} dict
    (read-only). Returns None if the appid isn't in newly_added."""
    with closing(_ro()) as conn:
        cols = [c[1] for c in conn.execute("PRAGMA table_info(newly_added)")]
        row = conn.execute("SELECT * FROM newly_added WHERE appid=?", (appid,)).fetchone()
    return dict(zip(cols, row)) if row is not None else None


def write_result(appid, *, scrape_status, emails=None, website=None):
    """Write scrape results for ONE appid into scrape_tracker (and nowhere else).
    Only the fields you pass are touched; seeded game data (incl. added_at) is
    left intact."""
    if scrape_status not in STATUSES:
        raise ValueError(f"bad status {scrape_status!r}; expected one of {STATUSES}")
    _ensure()
    with closing(_rw()) as conn:
        current = conn.execute(
            "SELECT emails, Mail_status, scrape_status FROM scrape_tracker WHERE appid=?",
            (int(appid),)).fetchone()
        if current is None:
            raise ValueError(f"lead {appid} no longer exists; discovery must seed it")
        if current[1] not in UNACCEPTED_STATUSES or current[2] not in ("pending", "failed", "no_email"):
            raise ValueError(f"stale scrape result for appid {appid}")
        if emails is not None:
            emails = _without_known_invalid(conn, emails)
        candidate = emails if emails is not None else (current[0] if current else None)
        if scrape_status in ("scraped", "invalid"):
            scrape_status = "scraped" if normalize_email(candidate) else (
                "invalid" if (candidate or "").strip() else "no_email")
        if scrape_status == "no_email" and emails is None:
            emails = ""
        sets = ["scrape_status=?"]
        vals = [scrape_status]
        if not current or current[1] not in ("Sent", "Replied"):
            if scrape_status == "invalid":
                sets.append("Mail_status='Invalid'")
            elif current and current[1] == "Invalid":
                sets.append(f"Mail_status={UNACCEPTED_SQL}")
        for col, val in (("emails", emails), ("website", website)):
            if val is not None:
                sets.append(f"{col}=?")
                vals.append(val)
        vals.append(appid)
        row = conn.execute(
            f"UPDATE scrape_tracker SET {','.join(sets)} WHERE appid=? "
            "AND Mail_status IN ('Pending','Triaged') AND scrape_status IN ('pending','failed','no_email') "
            "RETURNING appid",
            vals).fetchone()
        if row is None:
            raise ValueError(f"lead {appid} was deleted or outreach advanced during scrape")
        conn.commit()


# --- review actions (used by the Leads Reviewer) ------------------------
def mail_status_appids(status):
    """Appids whose Mail_status equals `status` (e.g. 'Pending'). Read-only."""
    if status not in MAIL_STATUSES + INTERNAL_MAIL_STATUSES:
        raise ValueError(f"bad mail status {status!r}")
    _ensure()
    with closing(_ro()) as conn:
        return [r[0] for r in conn.execute(
            "SELECT appid FROM scrape_tracker WHERE Mail_status=? ORDER BY appid",
            (status,))]


def mail_status_emails(status):
    """(appid, emails) for one mail state, fetched in a single remote read."""
    if status not in MAIL_STATUSES + INTERNAL_MAIL_STATUSES:
        raise ValueError(f"bad mail status {status!r}")
    _ensure()
    with closing(_ro()) as conn:
        return [(r[0], r[1] or "") for r in conn.execute(
            "SELECT appid, emails FROM scrape_tracker WHERE Mail_status=? ORDER BY appid",
            (status,))]


def triage_pending_appids():
    """Untriaged leads (Pending) the AI may triage."""
    _ensure()
    with closing(_ro()) as conn:
        return [r[0] for r in conn.execute(
            "SELECT appid FROM scrape_tracker WHERE Mail_status='Pending' ORDER BY appid")]


def triage_flagged_appids():
    """Triaged leads flagged by triage, awaiting a human Keep or Reject."""
    _ensure()
    with closing(_ro()) as conn:
        return [r[0] for r in conn.execute(
            "SELECT appid FROM scrape_tracker WHERE Mail_status='Triaged' "
            "AND triage_decision='flag' ORDER BY appid")]


KEEP_SQL = ("UPDATE scrape_tracker SET triage_decision='pass', "
            "triage_reason='Passed by user (AI flagged: ' || coalesce(triage_reason,'') || ')', "
            "triaged_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') "
            "WHERE appid=? AND Mail_status='Triaged' AND triage_decision='flag' RETURNING appid")


def mark_triage_kept(appid):
    """Human Keep: overrides a flag to pass, recording the override in the reason."""
    _ensure()
    with closing(_rw()) as conn:
        row = conn.execute(KEEP_SQL, (int(appid),)).fetchone()
        conn.commit()
    return row is not None


def approval_ready_appids():
    """Appids ready for Game Approval: Triaged as pass AND scrape_status has an
    actual email ('seeded' or 'scraped')."""
    _ensure()
    with closing(_ro()) as conn:
        return [r[0] for r in conn.execute(
            "SELECT appid FROM scrape_tracker WHERE Mail_status='Triaged' "
            "AND triage_decision='pass' AND scrape_status IN ('seeded','scraped') ORDER BY appid")]


def nomail_ready_appids():
    """Triaged-as-pass appids awaiting scraping or settled without a usable email."""
    _ensure()
    with closing(_ro()) as conn:
        return [r[0] for r in conn.execute(
            "SELECT appid FROM scrape_tracker WHERE Mail_status='Triaged' "
            "AND triage_decision='pass' AND scrape_status IN ('pending','no_email','failed') "
            "ORDER BY appid")]


def set_mail_status(appid, status):
    """Apply one legal user-facing outreach transition."""
    _ensure()
    with closing(_rw()) as conn:
        if status == "Invalid":
            row = conn.execute(
                "UPDATE scrape_tracker SET Mail_status='Invalid' "
                "WHERE appid=? AND scrape_status='invalid' "
                "AND Mail_status NOT IN ('Sent','Replied') RETURNING appid",
                (int(appid),)).fetchone()
        elif status in MAIL_TRANSITIONS:
            previous = (("Accepted", "Scheduled") if status == "Drafted"
                        else (MAIL_TRANSITIONS[status],))
            placeholders = ",".join("?" * len(previous))
            email_guard = (" AND scrape_status IN ('seeded','scraped')"
                           if status in ("Verifying", "Drafted", "Scheduled") else "")
            if status == "Verifying":  # only games triaged as pass can be accepted
                email_guard += " AND triage_decision='pass'"
            row = conn.execute(
                f"UPDATE scrape_tracker SET Mail_status=? WHERE appid=? "
                f"AND Mail_status IN ({placeholders}){email_guard} RETURNING appid",
                (status, int(appid), *previous)).fetchone()
        else:
            raise ValueError(f"{status!r} is not a direct outreach transition")
        conn.commit()
    if row is None:
        raise ValueError(f"illegal transition to {status!r} for appid {appid}")


def complete_saved_draft(appid, template, submission=None):
    """Atomically complete a persisted draft, including an uncertain prior commit.

    A retry may confirm the same draft in a later state, but must never rewind it.
    """
    template = int(template)
    _ensure()
    guard, args = '', [template, int(appid)]
    if submission:
        if submission['scrape_status'] not in ('seeded', 'scraped'):
            raise ValueError('invalid draft scrape state')
        guard = " AND emails=? AND scrape_status=? AND COALESCE(CAST(mail_template AS TEXT),'')=?"
        args.extend([submission['email'], submission['scrape_status'], submission['selected_template']])
    with closing(_rw()) as conn:
        row = conn.execute(
            "UPDATE scrape_tracker SET Mail_status='Drafted',mail_template=? "
            "WHERE appid=? AND Mail_status='Accepted' AND scrape_status IN ('seeded','scraped')"
            + guard + " RETURNING appid", args).fetchone()
        if row is None:
            current = conn.execute(
                "SELECT Mail_status,mail_template,emails,scrape_status FROM scrape_tracker WHERE appid=?",
                (int(appid),)).fetchone()
            matching = current and current[0] in ('Drafted','Scheduled','Sending','Sent','Replied') and current[1] == template
            if submission:
                matching = matching and current[2] == submission['email'] and current[3] == submission['scrape_status']
            if not matching:
                raise ValueError(f'Saved draft no longer matches row {appid}; no state changed')
        conn.commit()


def complete_mcp_draft(appid, template, expected_email, expected_scrape, selected_template=''):
    """Recover a saved MCP draft only for the exact recipient it was prepared for."""
    if expected_scrape not in ('seeded', 'scraped'):
        raise ValueError('invalid draft scrape state')
    _ensure()
    with closing(_rw()) as conn:
        row = conn.execute(
            "UPDATE scrape_tracker SET Mail_status='Drafted',mail_template=? "
            "WHERE appid=? AND Mail_status='Accepted' AND emails=? AND scrape_status=? "
            "AND COALESCE(CAST(mail_template AS TEXT),'')=? RETURNING appid",
            (template, int(appid), expected_email, expected_scrape, selected_template)).fetchone()
        conn.commit()
    if row is None:
        raise ValueError('Saved draft recipient or state changed; review required')


def get_emails(appid):
    """The emails string stored for one lead (comma-separated, '' if none)."""
    _ensure()
    with closing(_ro()) as conn:
        row = conn.execute("SELECT emails FROM scrape_tracker WHERE appid=?",
                           (int(appid),)).fetchone()
    return (row[0] or "") if row else ""


def set_mail_template(appid, template):
    """Record the mail variant while a draft is being written or reviewed."""
    _ensure()
    with closing(_rw()) as conn:
        row = conn.execute(
            "UPDATE scrape_tracker SET mail_template=? "
            "WHERE appid=? AND Mail_status IN ('Accepted','Drafted') RETURNING appid",
            (int(template), int(appid)),
        ).fetchone()
        conn.commit()
    if row is None:
        raise ValueError(f"cannot set mail template for appid {appid} in its current state")


def get_mail_template(appid):
    """The approved mail variant N for a lead, or None."""
    _ensure()
    with closing(_ro()) as conn:
        row = conn.execute("SELECT mail_template FROM scrape_tracker WHERE appid=?",
                           (int(appid),)).fetchone()
    return row[0] if row else None


def delete_newly_added(appid):
    """Drop a lead from newly_added ONLY (its scrape_tracker row is kept)."""
    _ensure()
    with closing(_rw()) as conn:
        conn.execute("DELETE FROM newly_added WHERE appid=?", (int(appid),))
        conn.commit()


def claim_mail(appid, *, token=None, message_id=None, expected_email=None, sender=None):
    """Atomically reserve one Scheduled mail. False means another run/state owns it."""
    _ensure()
    token = token or uuid.uuid4().hex
    with closing(_rw()) as conn:
        email_guard = " AND emails=?" if expected_email is not None else ""
        row = conn.execute(
            "UPDATE scrape_tracker SET Mail_status='Sending' "
            "WHERE appid=? AND Mail_status='Scheduled' "
            f"AND scrape_status IN ('seeded','scraped'){email_guard} RETURNING appid",
            (int(appid), expected_email) if email_guard else (int(appid),)).fetchone()
        if row is not None:
            conn.execute(
                "INSERT INTO mail_send_attempt (appid,token,message_id,sender) VALUES (?,?,?,?) "
                "ON CONFLICT(appid) DO UPDATE SET token=excluded.token, "
                "message_id=excluded.message_id, sender=excluded.sender, "
                "started_at=CURRENT_TIMESTAMP",
                (int(appid), token, message_id, sender))
        conn.commit()
    return row is not None


def get_send_attempt(appid):
    """Active claim only. Completed evidence is available through reply_evidence()."""
    _ensure()
    with closing(_ro()) as conn:
        row = conn.execute("SELECT a.token,a.message_id FROM mail_send_attempt a "
                           "JOIN scrape_tracker s ON s.appid=a.appid "
                           "WHERE a.appid=? AND s.Mail_status='Sending'",
                           (int(appid),)).fetchone()
    return row


def set_attempt_message_id(appid, message_id, *, token):
    """Record the Message-ID the provider actually used (the Gmail API replaces ours), so
    replies are matched to the real thread. Only the claim owner may change it."""
    _ensure()
    with closing(_rw()) as conn:
        conn.execute("UPDATE mail_send_attempt SET message_id=? WHERE appid=? AND token=?",
                     (message_id, int(appid), token))
        conn.commit()


def attempt_started_at(appid):
    """UTC 'YYYY-MM-DD HH:MM:SS' of the active claim, or None."""
    _ensure()
    with closing(_ro()) as conn:
        row = conn.execute("SELECT started_at FROM mail_send_attempt WHERE appid=?",
                           (int(appid),)).fetchone()
    return row[0] if row else None


def attempt_senders(appids=None):
    """{appid: sending account} for stored attempts (None = sent before rotation)."""
    _ensure()
    with closing(_ro()) as conn:
        rows = conn.execute("SELECT appid, sender FROM mail_send_attempt").fetchall()
    wanted = None if appids is None else {int(a) for a in appids}
    return {r[0]: r[1] for r in rows if wanted is None or r[0] in wanted}


def sender_accounts():
    """Configured sending accounts, as dicts, in a stable order."""
    _ensure()
    with closing(_ro()) as conn:
        rows = conn.execute("SELECT email, provider, daily_cap, display_name FROM "
                            "sender_accounts ORDER BY email").fetchall()
    return [dict(email=r[0], provider=r[1], daily_cap=int(r[2] or 0), display_name=r[3])
            for r in rows]


def sent_last_24h():
    """{sender: mails sent in the last 24 hours, plus mails it is sending right now}."""
    _ensure()
    with closing(_ro()) as conn:
        rows = conn.execute(
            "SELECT sender, count(*) FROM ("
            " SELECT sender FROM mail_send_log WHERE sent_at >= datetime('now','-1 day')"
            " UNION ALL SELECT a.sender FROM mail_send_attempt a JOIN scrape_tracker s"
            " ON s.appid=a.appid WHERE s.Mail_status='Sending' AND a.sender IS NOT NULL"
            ") GROUP BY sender").fetchall()
    return {r[0]: int(r[1]) for r in rows}


def set_sender_status(email, status):
    """Record the last login/send outcome for the dashboard (never a password)."""
    _ensure()
    with closing(_rw()) as conn:
        conn.execute("UPDATE sender_accounts SET last_status=?, last_checked_at="
                     "strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE email=?",
                     (str(status)[:200], email))
        conn.commit()


def get_oauth_token(email):
    """The encrypted token blob for a mailbox, or None."""
    _ensure()
    with closing(_ro()) as conn:
        row = conn.execute("SELECT token_enc FROM oauth_tokens WHERE email=?",
                           (email.lower(),)).fetchone()
    return row[0] if row else None


def set_oauth_token(email, token_enc):
    _ensure()
    with closing(_rw()) as conn:
        conn.execute("INSERT INTO oauth_tokens (email, token_enc) VALUES (?,?) ON CONFLICT(email) "
                     "DO UPDATE SET token_enc=excluded.token_enc, updated_at=CURRENT_TIMESTAMP",
                     (email.lower(), token_enc))
        conn.commit()


def reply_evidence():
    """Sent leads with retained thread evidence, excluding legacy sends without an ID."""
    _ensure()
    with closing(_ro()) as conn:
        return conn.execute(
            "SELECT s.appid,s.emails,a.message_id,a.started_at FROM scrape_tracker s "
            "JOIN mail_send_attempt a ON a.appid=s.appid "
            "WHERE s.Mail_status='Sent' AND a.message_id IS NOT NULL "
            "AND a.message_id!='' ORDER BY s.appid").fetchall()


def replied_threads():
    """(appid, emails, our Message-ID, attempt start, sending mailbox) for Replied games."""
    _ensure()
    with closing(_ro()) as conn:
        return conn.execute(
            "SELECT s.appid,s.emails,a.message_id,a.started_at,a.sender FROM scrape_tracker s "
            "JOIN mail_send_attempt a ON a.appid=s.appid "
            "WHERE s.Mail_status='Replied' AND a.message_id IS NOT NULL "
            "AND a.message_id!='' ORDER BY s.appid").fetchall()


def send_starts():
    """{address (casefolded): [start time of every mail we sent to it]} over Sent and Replied
    games and direct outreach mails. The reply scan uses it to attach a reply that carries no
    thread headers to the most recent mail sent to that address, never to an older one."""
    _ensure()
    with closing(_ro()) as conn:
        rows = conn.execute(
            "SELECT s.emails, a.started_at FROM scrape_tracker s JOIN mail_send_attempt a "
            "ON a.appid=s.appid WHERE s.Mail_status IN ('Sent','Replied') "
            "AND a.started_at IS NOT NULL").fetchall()
        rows += [(email, _utc_seconds(sent_at)) for email, sent_at in conn.execute(
            "SELECT email, sent_at FROM direct_outreach").fetchall()]
    out = {}
    for raw, started in rows:
        addr = normalize_email(raw).casefold()
        if addr and started:
            out.setdefault(addr, []).append(started)
    return out


def _utc_seconds(when):
    """'YYYY-MM-DD HH:MM:SS' in UTC, the format mail_send_attempt.started_at uses and the reply
    scan parses (mailer._imap_since). Accepts ISO 8601 with T / Z / an offset."""
    parsed = datetime.fromisoformat(str(when).strip().replace("Z", "+00:00"))
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed.strftime("%Y-%m-%d %H:%M:%S")


def direct_threads():
    """(-id, email, our Message-ID, sent time, sending mailbox) for every direct outreach mail,
    in the shape of replied_threads(). All are followed (not only answered ones): a direct mail
    has no Replied state of its own; the reply check stores only threads with replies."""
    _ensure()
    with closing(_ro()) as conn:
        return [(-int(i), email, mid, _utc_seconds(sent_at), mailbox) for i, email, mid, sent_at, mailbox in conn.execute(
            "SELECT id, email, message_id, sent_at, mailbox FROM direct_outreach ORDER BY id").fetchall()]


def add_direct_outreach(campaign, studio, email, mailbox, message_id, sent_at,
                        contact=None, subject=None, note=None):
    """Register one hand-sent mail (idempotent on message_id). Returns its conversation key (-id)."""
    if not (campaign and studio and email and mailbox and message_id and sent_at):
        raise ValueError("campaign, studio, email, mailbox, message_id and sent_at are required")
    mid = message_id.strip()
    if not (mid.startswith("<") and mid.endswith(">")):
        mid = f"<{mid.strip('<>')}>"
    sent_at = _utc_seconds(sent_at)
    _ensure()
    with closing(_rw()) as conn:
        conn.execute("INSERT INTO direct_outreach (campaign, studio, contact, email, mailbox, subject, "
                     "message_id, sent_at, note) VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(message_id) DO "
                     "UPDATE SET campaign=excluded.campaign, studio=excluded.studio, contact=excluded.contact, "
                     "email=excluded.email, mailbox=excluded.mailbox, subject=excluded.subject, "
                     "sent_at=excluded.sent_at, note=excluded.note",
                     (campaign, studio, contact, email.strip().lower(), mailbox.strip().lower(), subject,
                      mid, sent_at, note))
        conn.commit()
        row = conn.execute("SELECT id FROM direct_outreach WHERE message_id=?", (mid,)).fetchone()
    return -int(row[0])


def stored_our_message(appid):
    """(our_subject, our_body, our_sent_at) already saved for this game, or None."""
    _ensure()
    with closing(_ro()) as conn:
        return conn.execute("SELECT our_subject, our_body, our_sent_at FROM mail_replies "
                            "WHERE appid=? AND direction='in' AND our_body IS NOT NULL LIMIT 1",
                            (int(appid),)).fetchone()


def save_reply(reply):
    """Insert or refresh one message of a conversation (dict with the mail_replies columns;
    direction defaults to 'in')."""
    _ensure()
    cols = ("reply_id", "appid", "mailbox", "from_name", "from_addr", "subject", "received_at",
            "body", "status", "our_subject", "our_body", "our_sent_at", "direction")
    values = [reply.get(c) for c in cols]
    values[-1] = values[-1] or "in"
    # A reply marked read on the dashboard stays read until the mailbox catches up.
    updates = ", ".join(f"{c}=excluded.{c}" for c in cols[1:] if c != "status")
    updates += (", status=CASE WHEN mail_replies.mark_read_pending=1 AND excluded.status='unread' "
                "THEN 'read' ELSE excluded.status END")
    with closing(_rw()) as conn:
        conn.execute(f"INSERT INTO mail_replies ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) "
                     f"ON CONFLICT(reply_id) DO UPDATE SET {updates}, updated_at=CURRENT_TIMESTAMP",
                     values)
        conn.commit()


def stored_reply_ids():
    """[(reply_id, conversation key)] of every stored message (the studio's and ours). The
    reply check follows a conversation through them: a new mail that answers one belongs to it."""
    _ensure()
    with closing(_ro()) as conn:
        return conn.execute("SELECT reply_id, appid FROM mail_replies ORDER BY reply_id").fetchall()


def used_mailboxes(mailboxes):
    """Which of these (as {lower case}) have a stored reply-check position or have sent a mail.
    Mail recorded another way (webapp/direct.js) is picked up by the nightly full check."""
    _ensure()
    with closing(_ro()) as conn:
        return {box.lower() for box in mailboxes if box and conn.execute(
            "SELECT 1 FROM mailbox_cursor WHERE mailbox=? UNION ALL "
            "SELECT 1 FROM mail_send_log WHERE sender IN (?,?) LIMIT 1", (box.lower(), box, box.lower())).fetchone()}


def mailbox_cursor(mailbox):
    """Where the last reply check stopped in this mailbox (a dict), or None."""
    _ensure()
    with closing(_ro()) as conn:
        row = conn.execute("SELECT state FROM mailbox_cursor WHERE mailbox=?",
                           (mailbox.lower(),)).fetchone()
    state = _jload(row[0]) if row else None
    return state if isinstance(state, dict) else None


def set_mailbox_cursor(mailbox, state):
    _ensure()
    with closing(_rw()) as conn:
        conn.execute("INSERT INTO mailbox_cursor (mailbox, state) VALUES (?,?) ON CONFLICT(mailbox) "
                     "DO UPDATE SET state=excluded.state, updated_at=CURRENT_TIMESTAMP",
                     (mailbox.lower(), json.dumps(state, sort_keys=True)))
        conn.commit()


def queue_reply(appid, mailbox, to_addr, subject, body, in_reply_to):
    """Queue one approved reply. in_reply_to is the Message-ID of the studio's mail it answers;
    a second reply to the same mail is refused, so nothing is ever queued twice.
    Returns the row id, or None when a reply to that mail already exists."""
    if not all(str(v or "").strip() for v in (mailbox, to_addr, subject, body, in_reply_to)):
        raise ValueError("mailbox, to_addr, subject, body and in_reply_to are required")
    _ensure()
    with closing(_rw()) as conn:
        row = conn.execute(
            "INSERT INTO reply_outbox (appid, mailbox, to_addr, subject, body, in_reply_to) "
            "VALUES (?,?,?,?,?,?) ON CONFLICT(in_reply_to) DO NOTHING RETURNING id",
            (int(appid), mailbox.strip().lower(), to_addr.strip(), subject, body, in_reply_to.strip())).fetchone()
        conn.commit()
    return row[0] if row else None


def queued_replies():
    """[(id, appid, mailbox, to_addr, subject, body, in_reply_to)] waiting to be sent."""
    _ensure()
    with closing(_ro()) as conn:
        return conn.execute("SELECT id, appid, mailbox, to_addr, subject, body, in_reply_to FROM reply_outbox "
                            "WHERE status='queued' ORDER BY id").fetchall()


def _retry_write(work):
    """Run work() again on a fresh connection when the database connection drops. Only for
    writes that are safe to repeat: the first try may have been saved with its answer lost."""
    for attempt in range(4):
        try:
            return work()
        except Exception as exc:
            if attempt == 3 or not retryable_db_error(exc):
                raise
            delay = 2 ** attempt
            print(f"Turso write failed; reconnecting in {delay}s ({exc})", file=sys.stderr)
            reconnect()
            time.sleep(delay)


def claim_reply(reply_id, message_id):
    """queued -> sending, recording the Message-ID the reply goes out with. False when the row
    is not queued any more (another run took it): the caller must not send. message_id must be
    new for every call: it is how a repeated try recognises its own claim."""
    def work():
        _ensure()
        with closing(_rw()) as conn:
            row = conn.execute("UPDATE reply_outbox SET status='sending', message_id=? WHERE id=? AND "
                               "(status='queued' OR (status='sending' AND message_id=?)) RETURNING id",
                               (message_id, int(reply_id), message_id)).fetchone()
            conn.commit()
        return row is not None
    return _retry_write(work)


def finish_reply(reply_id, status, error=None):
    """sending -> sent or failed. A row left 'sending' (the run died mid-send) is never sent
    again on its own: whether the mail went out has to be checked by hand."""
    if status not in ("sent", "failed"):
        raise ValueError("status must be 'sent' or 'failed'")
    def work():
        _ensure()
        with closing(_rw()) as conn:
            conn.execute("UPDATE reply_outbox SET status=?, error=?, sent_at=CASE WHEN ?='sent' THEN "
                         "strftime('%Y-%m-%dT%H:%M:%SZ','now') ELSE sent_at END WHERE id=? AND status='sending'",
                         (status, (str(error)[:300] if error else None), status, int(reply_id)))
            conn.commit()
    _retry_write(work)


def replies_to_mark_read():
    """(reply_id, mailbox, from_addr) the dashboard marked read, not yet flagged in the mailbox."""
    _ensure()
    with closing(_ro()) as conn:
        return conn.execute("SELECT reply_id, mailbox, from_addr FROM mail_replies "
                            "WHERE mark_read_pending=1 AND direction='in' ORDER BY mailbox").fetchall()


def reply_marked_read(reply_id):
    _ensure()
    with closing(_rw()) as conn:
        conn.execute("UPDATE mail_replies SET mark_read_pending=0, updated_at=CURRENT_TIMESTAMP "
                     "WHERE reply_id=?", (reply_id,))
        conn.commit()


def requeue_missing_draft(appid):
    """Return only an unclaimed Scheduled lead to the draft queue."""
    _ensure()
    with closing(_rw()) as conn:
        row = conn.execute(
            "UPDATE scrape_tracker SET Mail_status='Accepted' WHERE appid=? "
            "AND Mail_status='Scheduled' AND scrape_status IN ('seeded','scraped') "
            "RETURNING appid", (int(appid),)).fetchone()
        conn.commit()
    return row is not None


def repair_invalid_rows():
    """Reconcile unsent rows whose stored email and pipeline states disagree."""
    _ensure()
    changed = []
    with closing(_rw()) as conn:
        rows = conn.execute(
            "SELECT appid, scrape_status, emails, Mail_status, triage_decision FROM scrape_tracker"
        ).fetchall()
        for appid, scrape_status, emails, mail_status, decision in rows:
            state = email_state(emails)
            unaccepted = "Triaged" if decision else "Pending"
            outreach_state = mail_status in ("Accepted", "Drafted", "Scheduled", "Sending")
            source_state = scrape_status in ("seeded", "scraped")
            if mail_status in ("Sending", "Sent", "Replied"):
                continue
            if state == "invalid":
                target = ("invalid", "Invalid")
            elif state == "missing" and (outreach_state or source_state
                                         or scrape_status == "invalid"):
                target = ("pending", unaccepted)
            elif state == "valid" and (scrape_status == "invalid"
                                       or mail_status == "Invalid"):
                target = ("scraped", unaccepted)
            else:
                continue
            if target == (scrape_status, mail_status):
                continue
            row = conn.execute(
                "UPDATE scrape_tracker SET scrape_status=?, Mail_status=? WHERE appid=? "
                "AND Mail_status=? AND emails IS ? AND scrape_status=? RETURNING appid",
                (*target, appid, mail_status, emails, scrape_status)).fetchone()
            if row is not None:
                changed.append(appid)
        conn.commit()
    return changed


def quarantine_unusable(appid):
    """Remove an unusable recipient from outreach, preserving missing vs malformed."""
    _ensure()
    with closing(_rw()) as conn:
        row = conn.execute(
            "SELECT emails, Mail_status, triage_decision FROM scrape_tracker WHERE appid=?",
            (int(appid),)).fetchone()
        if row and row[1] not in ("Sending", "Sent", "Replied"):
            state = email_state(row[0])
            if state != "valid":
                target = ("pending", "Triaged" if row[2] else "Pending") if state == "missing" else (
                    "invalid", "Invalid")
                conn.execute(
                    "UPDATE scrape_tracker SET scrape_status=?, Mail_status=? WHERE appid=? "
                    "AND emails IS ? AND Mail_status NOT IN ('Sending','Sent','Replied')",
                    (*target, int(appid), row[0]))
        conn.commit()


def quarantine_verified_invalid(appid, *, expected_email=None):
    """Quarantine a Scheduled recipient rejected by external mailbox verification."""
    _ensure()
    with closing(_rw()) as conn:
        guard = " AND emails=?" if expected_email is not None else ""
        row = conn.execute(
            "UPDATE scrape_tracker SET scrape_status='invalid', Mail_status='Invalid' "
            f"WHERE appid=? AND Mail_status='Scheduled'{guard} RETURNING appid",
            (int(appid), expected_email) if guard else (int(appid),),
        ).fetchone()
        conn.commit()
    return row is not None


def _issue(email, reason, source, **extra):
    return json.dumps({"email": email, "reason": str(reason)[:300], "source": source,
                       "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), **extra},
                      ensure_ascii=False)


def verifying_rows():
    """(appid, emails, scrape_status) for every game waiting in Verifying."""
    _ensure()
    with closing(_ro()) as conn:
        return [(r[0], r[1] or "", r[2]) for r in conn.execute(
            "SELECT appid, emails, scrape_status FROM scrape_tracker "
            "WHERE Mail_status='Verifying' ORDER BY appid")]


def finish_verification(appid, *, expected_email):
    """Verifying -> Accepted once the email and the media both checked out."""
    _ensure()
    with closing(_rw()) as conn:
        row = conn.execute(
            "UPDATE scrape_tracker SET Mail_status='Accepted', email_issue=NULL "
            "WHERE appid=? AND Mail_status='Verifying' AND emails=? AND triage_decision='pass' "
            "AND scrape_status IN ('seeded','scraped') RETURNING appid",
            (int(appid), expected_email)).fetchone()
        conn.commit()
    return row is not None


def return_unverified(appid, *, expected_email, reason):
    """Verifying -> Triaged keeping the email: the address could not be verified either way,
    or the media could not be rebuilt. email_issue has kept=true so the dashboard says
    "try again" rather than "email cleared"."""
    _ensure()
    with closing(_rw()) as conn:
        row = conn.execute(
            "UPDATE scrape_tracker SET Mail_status='Triaged', email_issue=? "
            "WHERE appid=? AND Mail_status='Verifying' AND emails=? RETURNING appid",
            (_issue(normalize_email(expected_email), reason, "accept", kept=True), int(appid),
             expected_email)).fetchone()
        conn.commit()
    return row is not None


def reject_email(appid, *, expected_email, reason, source, from_statuses,
                 researched_to_invalid):
    """Drop a dead address.

    The game goes back to "no email" (scrape_status 'no_email', emails cleared, Pending or
    Triaged by its triage decision) so a new address can be researched and accepted again.
    With researched_to_invalid, an address that was already researched (scrape_status
    'scraped') ends the game as Invalid instead, so it cannot loop forever.
    Returns 'no_mail', 'invalid', or None when the row moved or its email changed.
    """
    statuses = tuple(from_statuses)
    placeholders = ",".join("?" * len(statuses))
    _ensure()
    with closing(_rw()) as conn:
        current = conn.execute(
            "SELECT scrape_status FROM scrape_tracker WHERE appid=? AND emails=? "
            f"AND Mail_status IN ({placeholders})",
            (int(appid), expected_email, *statuses)).fetchone()
        if current is None:
            return None
        issue = _issue(normalize_email(expected_email), reason, source)
        if researched_to_invalid and current[0] == "scraped":
            outcome, sql = "invalid", (
                "UPDATE scrape_tracker SET scrape_status='invalid', Mail_status='Invalid', "
                "email_issue=? ")
        else:
            outcome, sql = "no_mail", (
                "UPDATE scrape_tracker SET scrape_status='no_email', emails='', "
                f"Mail_status={UNACCEPTED_SQL}, email_issue=? ")
        row = conn.execute(
            sql + f"WHERE appid=? AND emails=? AND Mail_status IN ({placeholders}) RETURNING appid",
            (issue, int(appid), expected_email, *statuses)).fetchone()
        conn.commit()
    return outcome if row else None


def _table_exists(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (name,)).fetchone() is not None


def previous_mail_to(email, *, appid=None):
    """One mail per address: a short note naming an earlier mail to `email`, or None.

    Looks at Steam games that were sent (or are being sent), research-campaign mails (To or
    Cc) and direct outreach. `appid` is the game asking, so it never matches itself."""
    key = normalize_email(email).casefold()
    if not key:
        return None
    _ensure()
    with closing(_ro()) as conn:
        for other, name, status, sent_at, raw in conn.execute(
                "SELECT appid, game_name, Mail_status, sent_at, emails FROM scrape_tracker "
                "WHERE Mail_status IN ('Sending','Sent','Replied') AND appid IS NOT ? "
                "AND instr(lower(emails), ?) > 0 ORDER BY sent_at, appid", (appid, key)):
            if normalize_email(raw).casefold() == key:
                when = f", {str(sent_at)[:10]}" if sent_at else ""
                return f"{name or 'a game'} (appid {other}, {status}{when})"
        if _table_exists(conn, "research_campaign"):
            row = conn.execute(
                "SELECT studio, mail_status, sent_at FROM research_campaign "
                "WHERE +mail_status IN ('Sending','Sent','Bounced') "
                "AND (mail_status<>'Bounced' OR sent_at IS NOT NULL) "   # a bounced test mail is not a pitch
                "AND (lower(trim(to_email))=? OR lower(trim(cc_email))=?) ORDER BY sent_at LIMIT 1",
                (key, key)).fetchone()
            if row:
                return f"the {row[0]} campaign mail ({row[1]}{', ' + str(row[2])[:10] if row[2] else ''})"
        if _table_exists(conn, "direct_outreach"):
            row = conn.execute(
                "SELECT studio, campaign, sent_at FROM direct_outreach WHERE lower(trim(email))=? "
                "ORDER BY sent_at LIMIT 1", (key,)).fetchone()
            if row:
                return f"the {row[1] or 'direct'} mail to {row[0]}{' (' + str(row[2])[:10] + ')' if row[2] else ''}"
    return None


def address_hold(*emails):
    """Why no mail may go to these addresses now, or None. Only an address whose test mail is
    in state ok, or that never needed one, is free (Mail_Sender/address_probe.py)."""
    _ensure()
    with closing(_ro()) as conn:
        for email in emails:
            key = normalize_email(email).casefold()
            row = key and conn.execute("SELECT status, detail FROM address_tests WHERE email=? AND status<>'ok'",
                                       (key,)).fetchone()
            if row:
                return f"test mail to {key} is {row[0]}{f' ({row[1]})' if row[1] else ''}"
    return None


def sent_control(sender):
    """(to, Message-ID, started 'YYYY-MM-DD HH:MM:SS') of the latest mail this mailbox is
    known to have sent (a Steam game marked Sent/Replied, or a campaign/direct mail), or None.
    Before a missing mail is treated as never sent, the same Sent search must find this one:
    that proves the search works for this mailbox right now."""
    key = (sender or "").strip().casefold()
    if not key:
        return None
    _ensure()
    best = None
    with closing(_ro()) as conn:
        row = conn.execute(
            "SELECT s.emails, a.message_id, a.started_at FROM mail_send_attempt a "
            "JOIN scrape_tracker s ON s.appid=a.appid WHERE s.Mail_status IN ('Sent','Replied') "
            "AND lower(a.sender)=? AND a.message_id IS NOT NULL AND a.message_id!='' "
            "AND a.started_at IS NOT NULL ORDER BY a.started_at DESC LIMIT 1", (key,)).fetchone()
        if row and normalize_email(row[0]):
            best = (normalize_email(row[0]), row[1], str(row[2])[:19])
        if _table_exists(conn, "direct_outreach"):
            row = conn.execute(
                "SELECT email, message_id, sent_at FROM direct_outreach WHERE lower(mailbox)=? "
                "AND message_id IS NOT NULL AND message_id!='' AND sent_at IS NOT NULL "
                "ORDER BY sent_at DESC LIMIT 1", (key,)).fetchone()
            if row and normalize_email(row[0]) and (best is None or str(row[2])[:19] > best[2]):
                best = (normalize_email(row[0]), row[1], str(row[2])[:19])
    return best


def hold_duplicate(appid, *, expected_email, previous, from_statuses):
    """A game whose address was already mailed goes back to Triaged (or Pending) with its
    email kept and email_issue saying where it was mailed, so it is never mailed again.
    Returns True when the row moved."""
    statuses = tuple(from_statuses)
    placeholders = ",".join("?" * len(statuses))
    issue = _issue(normalize_email(expected_email), f"already mailed: {previous}", "duplicate",
                   duplicate=True)
    _ensure()
    with closing(_rw()) as conn:
        row = conn.execute(
            f"UPDATE scrape_tracker SET Mail_status={UNACCEPTED_SQL}, email_issue=? "
            f"WHERE appid=? AND emails=? AND Mail_status IN ({placeholders}) RETURNING appid",
            (issue, int(appid), expected_email, *statuses)).fetchone()
        conn.commit()
    return row is not None


def sent_rows():
    """(appid, emails, scrape_status) for every Sent game; used to match bounces."""
    _ensure()
    with closing(_ro()) as conn:
        return [(r[0], r[1] or "", r[2]) for r in conn.execute(
            "SELECT appid, emails, scrape_status FROM scrape_tracker WHERE Mail_status='Sent'")]


def bounce_since():
    """The bounce watermark (UTC ISO). The first call sets it to now, so only bounces
    that arrive after bounce handling was switched on are ever processed."""
    _ensure()
    with closing(_rw()) as conn:
        conn.execute("INSERT INTO mail_bounce_state (id, since) VALUES "
                     "(1, strftime('%Y-%m-%dT%H:%M:%SZ','now')) ON CONFLICT(id) DO NOTHING")
        conn.commit()
        return conn.execute("SELECT since FROM mail_bounce_state WHERE id=1").fetchone()[0]


def bounce_seen(message_id):
    _ensure()
    with closing(_ro()) as conn:
        return conn.execute("SELECT 1 FROM mail_bounce_log WHERE message_id=?",
                            (message_id,)).fetchone() is not None


def record_bounce(message_id, *, recipient, appids, outcome, detail=""):
    _ensure()
    with closing(_rw()) as conn:
        conn.execute(
            "INSERT INTO mail_bounce_log (message_id, recipient, appids, outcome, detail) "
            "VALUES (?,?,?,?,?) ON CONFLICT(message_id) DO NOTHING",
            (message_id, recipient, ",".join(map(str, appids)), outcome, str(detail)[:500]))
        conn.commit()


def reset_sending(appid, status, *, token=None):
    """Resolve a definitely-unsent claim without touching any other state."""
    if status not in ("Scheduled", "Drafted"):
        raise ValueError("Sending can only be reset to Scheduled or Drafted")
    _ensure()
    with closing(_rw()) as conn:
        guard = (" AND EXISTS (SELECT 1 FROM mail_send_attempt a "
                 "WHERE a.appid=scrape_tracker.appid AND a.token=?)") if token else ""
        conn.execute("UPDATE scrape_tracker SET Mail_status=? "
                     f"WHERE appid=? AND Mail_status='Sending'{guard}",
                     (status, int(appid), token) if token else (status, int(appid)))
        conn.execute("DELETE FROM mail_send_attempt WHERE appid=?" +
                     (" AND token=?" if token else "") +
                     " AND EXISTS (SELECT 1 FROM scrape_tracker s "
                     "WHERE s.appid=mail_send_attempt.appid "
                     "AND s.Mail_status IN ('Scheduled','Drafted'))",
                     (int(appid), token) if token else (int(appid),))
        conn.commit()


def mark_sent(appid, *, token=None):
    """Mail was sent: Mail_status -> 'Sent', stamp sent_at (UTC) for audit,
    and drop the newly_added row. Preserve the tracker and MCP-owned social state."""
    _ensure()
    with closing(_rw()) as conn:
        guard = (" AND EXISTS (SELECT 1 FROM mail_send_attempt a "
                 "WHERE a.appid=scrape_tracker.appid AND a.token=?)") if token else ""
        row = conn.execute(
            "UPDATE scrape_tracker SET Mail_status='Sent', "
            "sent_at=COALESCE(sent_at,CURRENT_TIMESTAMP) "
            f"WHERE appid=? AND Mail_status='Sending'{guard} RETURNING appid",
            (int(appid), token) if token else (int(appid),)).fetchone()
        if row is None:
            current = conn.execute("SELECT Mail_status FROM scrape_tracker WHERE appid=?",
                                   (int(appid),)).fetchone()
            if not current or current[0] != "Sent":
                raise RuntimeError(f"cannot mark {appid} Sent from {current[0] if current else 'missing'}")
        else:
            conn.execute("INSERT INTO mail_send_log (appid, sender) SELECT appid, sender "
                         "FROM mail_send_attempt WHERE appid=? AND sender IS NOT NULL",
                         (int(appid),))
        conn.execute("DELETE FROM newly_added WHERE appid=?", (int(appid),))
        # Retain Message-ID and attempt time for thread-specific reply attribution.
        conn.commit()


def delete_lead(appid):
    """Permanently remove a rejected lead from BOTH tables — scrape_tracker and
    the canonical newly_added cache — so it won't reappear (a re-fetch would
    otherwise re-insert newly_added and the trigger would re-create the row).

    A game that was mailed (or is being mailed) is never deleted: its row is what the reply scan
    attaches a studio's answer to. Raises RuntimeError for one."""
    _ensure()
    with closing(_rw()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT Mail_status FROM scrape_tracker WHERE appid=?",
                               (int(appid),)).fetchone()
            if row and row[0] in ("Sending", "Sent", "Replied"):
                raise RuntimeError(f"cannot delete {appid}: its mail is {row[0]}")
            conn.execute("DELETE FROM pending_discovery WHERE appid=?", (int(appid),))
            conn.execute("DELETE FROM mail_send_attempt WHERE appid=?", (int(appid),))
            conn.execute("DELETE FROM scrape_tracker WHERE appid=?", (int(appid),))
            conn.execute("DELETE FROM newly_added WHERE appid=?", (int(appid),))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


if __name__ == "__main__":
    added = seed_pending()
    print(f"seeded {added} new pending; {len(get_pending())} leads in the queue")
