"""Background export of SEEDED leads for human approval.

When a lead is seeded (Steam already gave us an email), we stage it for review:
a folder per game under Approval_Pending_Games/, containing the full newly_added
row as JSON plus its screenshot thumbnails. This is pure I/O (mkdir + downloads),
so it runs on a thread pool and never blocks the fetch loop that submits to it.

Usage (from the fetch loop):
    exp = ApprovalExporter()
    ...
    exp.submit(appid)        # fire-and-forget, returns immediately
    ...
    exp.close()              # drain + log at end of run

Standalone (export one appid, e.g. to test):
    python approval_export.py 1515540
"""
import json
import os
import re
import shutil
import sys
import threading
import time
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor

import pipeline  # same folder; the DB contract (read_lead + connections)

HERE = os.path.dirname(os.path.abspath(__file__))
# media stores live under the reviewer: repo-root/Leads_Reviewer/<store>
DEFAULT_BASE = os.path.join(os.path.dirname(HERE), "Leads_Reviewer", "Studios_To_Review", "Approval_Pending_Games")
NOMAIL_BASE = os.path.join(os.path.dirname(HERE), "Leads_Reviewer", "Studios_To_Review", "No_Mail_Games")
UA = "claude-lead-discovery/1.0 (approval-export)"

# sprite_sheet.py lives in the reviewer folder; reuse its 2x2 contact-sheet builder
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "Leads_Reviewer"))
from sprite_sheet import build_sheet  # noqa: E402
from media_readiness import validate_export
from PIL import Image

_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _safe(name):
    """A filesystem-safe folder segment from a game name."""
    cleaned = _ILLEGAL.sub("_", (name or "").strip()).rstrip(". ")
    return cleaned[:80] or "game"


def _jload(v):
    try:
        return json.loads(v) if isinstance(v, str) else v
    except json.JSONDecodeError:
        return None


def _curate(lead, appid):
    """The fields wanted in the approval JSON. JSON columns are parsed back to
    real nested JSON; steampage_url is built from the appid."""
    return {
        "gameName": lead.get("name"),
        "detailed": lead.get("detailed_description"),
        "about": lead.get("about_the_game"),
        "short_description": lead.get("short_description"),
        "supported_languages": lead.get("supported_languages"),
        "developers": _jload(lead.get("developers")),
        "publishers": _jload(lead.get("publishers")),
        "steampage_url": f"https://store.steampowered.com/app/{appid}/",
        "genres": _jload(lead.get("genres")),
        "release_date": _jload(lead.get("release_date")),
    }


class ApprovalExporter:
    """Thread-pool exporter. Thread-safe to submit() from the main loop.

    One task per appid; tasks run concurrently across the pool. A task is a no-op
    if the lead isn't seeded or was already exported (so re-runs are cheap and
    safe). A failing task is recorded, never raised — one bad lead can't stall
    the others or the run.
    """

    # Waits (seconds) before each end-of-run retry pass over leads whose export hit a
    # transient network error (dropped connection, timeout, 5xx). One flaky download
    # should not leave a lead without media and mark the whole nightly run failed.
    RETRY_PASS_DELAYS = (15, 60)

    def __init__(self, base_dir=DEFAULT_BASE, status="seeded", max_workers=8,
                 timeout=20, retries=5, retry_delays=RETRY_PASS_DELAYS):
        self.base_dir = base_dir
        self.status = status        # only leads with this scrape_status get staged
        self.timeout = timeout
        self.retries = retries
        self.retry_delays = tuple(retry_delays)
        self._lock = threading.Lock()
        self._transient = {}    # appid -> lead whose export failed on a retryable error
        self._pool = ThreadPoolExecutor(max_workers=max_workers,
                                        thread_name_prefix="approval")
        self._futures = []
        self.errors = []        # (appid, repr(exception))

    # -- public ----------------------------------------------------------
    def submit(self, appid):
        """Queue one appid for export. Returns immediately (non-blocking)."""
        self._futures.append(self._pool.submit(self._export_one, appid))

    def close(self, wait=True):
        """Drain the pool. Returns (exported, errors). Call once at run end.
        The count is derived from task results, so it can't race."""
        self._pool.shutdown(wait=wait)
        exported = sum(1 for f in self._futures if f.result() is True)
        if wait:
            exported += self._retry_transient()
        return exported, self.errors

    def _retry_transient(self):
        """Re-export leads that failed on a transient error, after a pause, so a
        brief network drop heals within the same run. Returns how many now staged."""
        recovered = 0
        for delay in self.retry_delays:
            with self._lock:
                pending, self._transient = self._transient, {}
            if not pending:
                break
            print(f"  Retrying media export for {len(pending)} lead(s) in {delay}s "
                  f"after transient errors ...", flush=True)
            time.sleep(delay)
            with self._lock:
                self.errors = [e for e in self.errors if e[0] not in pending]
            for appid, lead in pending.items():
                if self.export_lead(appid, lead):
                    recovered += 1
        return recovered

    # -- worker ----------------------------------------------------------
    def _export_one(self, appid):
        """Returns True if it staged a folder, False if skipped/failed."""
        try:
            if _scrape_status(appid) != self.status:
                return False                # only the chosen status gets staged
            lead = pipeline.read_lead(appid)
        except Exception as e:              # never let one lead kill the pool
            self.errors.append((appid, repr(e)))
            return False
        if not lead:
            return False
        return self.export_lead(appid, lead)

    def export_lead(self, appid, lead):
        """Stage one lead folder from a newly_added-shaped dict (Steam appdetails keys).
        Returns True when staged; failures are recorded in self.errors, never raised."""
        unavailable = None
        try:
            folder = os.path.join(self.base_dir, f"{_safe(lead.get('name'))}_{appid}")
            marker = os.path.join(folder, ".complete")
            unavailable = os.path.join(folder, ".media-unavailable.json")
            if os.path.exists(unavailable):
                os.remove(unavailable)
            if os.path.exists(marker):
                try:
                    validate_export(folder, appid=appid)
                    return False
                except (OSError, ValueError):
                    os.remove(marker)  # Invalid old exports must be rebuilt, not skipped forever.
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, f"{appid}.json"), "w", encoding="utf-8") as f:
                json.dump(_curate(lead, appid), f, ensure_ascii=False, indent=2)
            for i, shot in enumerate(_jload(lead.get("screenshots")) or []):
                url = shot.get("path_thumbnail") or shot.get("path_full")
                if url:
                    self._download(url, os.path.join(folder, f"screenshot_{i:02d}.jpg"))
            build_sheet(folder, force=True)
            validate_export(folder, require_marker=False, appid=appid)
            open(marker, "w").close()       # write LAST: marks the folder complete
            return True
        except Exception as e:              # never let one lead kill the pool
            if unavailable and isinstance(e, urllib.error.HTTPError) and e.code in (404, 410):
                with open(unavailable, "w", encoding="utf-8") as f:
                    json.dump({"appid": appid, "http_status": e.code}, f)
            with self._lock:
                self.errors.append((appid, repr(e)))
                if _is_transient(e):
                    self._transient[appid] = lead
            return False

    def _download(self, url, dest):
        if os.path.exists(dest):
            try:
                with Image.open(dest) as image:
                    image.load()
                return
            except (OSError, ValueError):
                os.remove(dest)
        temporary = dest + '.part'
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        for attempt in range(self.retries):  # backoff 2, 4, 8, 16s (about 30s in all)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r, \
                        open(temporary, "wb") as f:
                    shutil.copyfileobj(r, f)
                with Image.open(temporary) as image:
                    image.verify()
                with Image.open(temporary) as image:
                    image.load()
                os.replace(temporary, dest)
                return
            except Exception:
                if os.path.exists(temporary):
                    os.remove(temporary)
                if attempt == self.retries - 1:
                    if os.path.exists(dest):
                        os.remove(dest)     # don't leave a half-written file
                    raise
                time.sleep(2 ** (attempt + 1))


def _is_transient(error):
    """Network-level failures worth retrying later. A 4xx (except 408/429) means
    the image is really missing or refused, so retrying would not help."""
    if isinstance(error, urllib.error.HTTPError):
        return error.code in (408, 429) or error.code >= 500
    return isinstance(error, (urllib.error.URLError, TimeoutError, ConnectionError, OSError))


def _scrape_status(appid):
    """Read scrape_status for one appid via pipeline's read-only handle."""
    from contextlib import closing
    with closing(pipeline._ro()) as conn:
        row = conn.execute(
            "SELECT scrape_status FROM scrape_tracker WHERE appid=?", (appid,)).fetchone()
    return row[0] if row else None


def _with_status(status):
    from contextlib import closing
    with closing(pipeline._ro()) as conn:
        return [r[0] for r in conn.execute(
            "SELECT appid FROM scrape_tracker WHERE scrape_status=? ORDER BY appid",
            (status,))]


if __name__ == "__main__":
    # Manual run:
    #   python approval_export.py --all        # all SEEDED -> Approval_Pending_Games
    #   python approval_export.py --nomail      # all PENDING (no email) -> No_Mail_Games
    #   python approval_export.py 1515540 1778510   # specific seeded appids
    args = sys.argv[1:]
    if not args:
        sys.exit("usage: python approval_export.py --all | --nomail | <appid> ...")
    if args[0] == "--nomail":
        status, base = "pending", NOMAIL_BASE
        appids = _with_status("pending")
    else:
        status, base = "seeded", DEFAULT_BASE
        appids = _with_status("seeded") if args[0] == "--all" else [int(a) for a in args]
    print(f"exporting {len(appids)} {status} lead(s) to {base} ...")
    exp = ApprovalExporter(base_dir=base, status=status)
    for a in appids:
        exp.submit(a)
    done, errs = exp.close()
    print(f"staged {done} new lead(s) "
          f"({len(appids) - done - len(errs)} already done, {len(errs)} error(s))")
    for appid, err in errs:
        print(f"  ERROR {appid}: {err}")
