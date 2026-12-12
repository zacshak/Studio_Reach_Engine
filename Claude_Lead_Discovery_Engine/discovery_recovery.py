"""Durable Steam discovery outbox. No network or implicit database connections.

Deploy SCHEMA before rejection writers delete these jobs. Rejection must delete
the job atomically with the lead. Publication callers acknowledge only IDs whose
validated media AND remote index entry have been successfully published.
"""
import json

BULK_ROWS = 300   # rows per bulk statement

SCHEMA = """CREATE TABLE IF NOT EXISTS pending_discovery (
    appid INTEGER PRIMARY KEY,
    name TEXT,
    discovered_on TEXT NOT NULL
)"""


# The first day Steam answered "no such game" for a queued game. A game it still denies on a
# later day is retired; without this a delisted game stayed queued forever and every nightly
# run ended as failed.
GONE_SCHEMA = """CREATE TABLE IF NOT EXISTS discovery_gone (
    appid INTEGER PRIMARY KEY,
    first_on TEXT NOT NULL
)"""


def init_db(conn):
    conn.execute(SCHEMA)
    conn.execute(GONE_SCHEMA)
    conn.commit()


def _denied(appid, raw):
    """True only for Steam's own explicit answer that the game does not exist."""
    try:
        entry = json.loads(raw).get(str(appid))
    except (ValueError, AttributeError, TypeError):
        return False
    return isinstance(entry, dict) and entry.get("success") is False


def source_gone(conn, appid, raw, today):
    """Track Steam's "no such game" answer for a queued game.

    Returns "retire" when Steam also said so on an earlier day, "waiting" the first day, and
    None for any other answer (a failed request or unreadable reply proves nothing). A real
    answer in between clears the record, so the two days must be consecutive attempts.
    """
    if not _denied(appid, raw):
        if raw:  # Steam answered with something else, so the game is not gone
            conn.execute("DELETE FROM discovery_gone WHERE appid=?", (appid,))
            conn.commit()
        return None
    conn.execute("INSERT OR IGNORE INTO discovery_gone(appid,first_on) VALUES (?,?)", (appid, today))
    conn.commit()
    first = conn.execute("SELECT first_on FROM discovery_gone WHERE appid=?", (appid,)).fetchone()[0]
    return "retire" if first < today else "waiting"


def retire_gone(conn, appid):
    """Drop a retired game's queue entry and its record. Caller removes the lead itself."""
    conn.execute("DELETE FROM pending_discovery WHERE appid=?", (appid,))
    conn.execute("DELETE FROM discovery_gone WHERE appid=?", (appid,))
    conn.commit()


def gone_appids(conn):
    """Queued games Steam currently denies; they wait one more day, they did not fail."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='discovery_gone'").fetchone():
        return set()
    return {int(r[0]) for r in conn.execute(
        "SELECT appid FROM discovery_gone WHERE appid IN (SELECT appid FROM pending_discovery)")}


def record_snapshot(conn, total, items, today, now_iso, bootstrap=False):
    """Commit the snapshot and its work together, never enqueue the baseline."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = {r[0] for r in conn.execute("SELECT appid FROM known_comingsoon")}
        bootstrap = bootstrap or not existing
        new_apps = [(appid, name) for appid, name in items if appid not in existing]
        # In bulk: a statement per page (two for each of ~470 new pages a day) held the
        # database's single write lock for 7 minutes and stalled every dashboard write.
        for start in range(0, len(new_apps), BULK_ROWS):
            chunk = json.dumps(new_apps[start:start + BULK_ROWS])
            for table, column in (("known_comingsoon", "first_seen"),
                                  *(() if bootstrap else (("pending_discovery", "discovered_on"),))):
                conn.execute(
                    f"INSERT OR IGNORE INTO {table}(appid,name,{column}) "
                    "SELECT json_extract(value,'$[0]'), json_extract(value,'$[1]'), ? FROM json_each(?)",
                    (today, chunk))
        conn.execute(
            "INSERT INTO snapshot_runs(run_at,total_apps,new_apps,mode) VALUES (?,?,?,?)",
            (now_iso, total, len(new_apps), "bootstrap" if bootstrap else "diff"))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return bootstrap, new_apps


def pending_appids(conn):
    return [r[0] for r in conn.execute(
        "SELECT appid FROM pending_discovery ORDER BY discovered_on,appid")]


def finish_ineligible(conn, appid, success, raw):
    """Retire only explicit successful source evidence, never missing/bad data."""
    if not success or not raw:
        return False
    try:
        entry = json.loads(raw).get(str(appid)) or {}
        data = entry.get("data") or {}
        kind = data.get("type")
        released = (data.get("release_date") or {}).get("coming_soon") is False
        # Match cache_put's existing admission rules. A successful source response
        # rejected for missing name/media is not an unfinished upload to retry.
        unreviewable = kind in ('game', 'demo') and (
            not (data.get('name') or '').strip() or not data.get('screenshots'))
        ineligible = (isinstance(kind, str) and bool(kind) and kind not in ("game", "demo")) or released or unreviewable
        if not entry.get("success") or not ineligible:
            return False
    except (ValueError, AttributeError, TypeError):
        return False
    conn.execute("DELETE FROM pending_discovery WHERE appid=?", (appid,))
    conn.commit()
    return True


def finish_invalid(conn, appid):
    """Quarantined canonical rows need no review media, but must exist durably."""
    conn.execute(
        "DELETE FROM pending_discovery WHERE appid=? AND EXISTS "
        "(SELECT 1 FROM scrape_tracker WHERE appid=? AND scrape_status='invalid')",
        (appid, appid))
    conn.commit()


def cache_if_pending(conn, appid, success, raw, cache_put):
    """Prevent an in-flight fetch from recreating a concurrently rejected lead.

    cache_put commits its own write. Hold the write lock from the ownership check
    through that commit, but never across the network fetch.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT discovered_on FROM pending_discovery WHERE appid=?", (appid,)).fetchone()
        saved = bool(row and cache_put(conn, appid, success, raw, discovered_on=row[0]))
        conn.commit()
        return saved
    except BaseException:
        conn.rollback()
        raise


def ack_published(conn, appids):
    """Delete ONLY confirmed published IDs. Caller owns the commit.

    Call after upload_dir validation/upload and successful index publication.
    A local .complete file or sync exit code zero is not publication evidence.
    Repeating this after an ambiguous commit is safe.
    """
    ids = [int(appid) for appid in appids]
    for start in range(0, len(ids), BULK_ROWS):       # in bulk: one round trip, not one per game
        conn.execute("DELETE FROM pending_discovery WHERE appid IN (SELECT value FROM json_each(?))",
                     (json.dumps(ids[start:start + BULK_ROWS]),))
