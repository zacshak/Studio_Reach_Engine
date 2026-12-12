"""Push local review media (curated JSON + screenshots + sprite sheet + mail draft) to
R2 so the cloud review app can show game art it can't get from the gitignored folders.
Run it after a local discovery/triage batch (run_daily does this automatically).

    pip install boto3            # one-time, local only
    python sync_media.py         # push every staged lead
    python sync_media.py 12345   # push just these appids
    python sync_media.py --cleanup [--apply]  # audit/apply cleanup only

Local media is uploaded, then R2 is reconciled against active scrape_tracker rows.
Objects are keyed by "<GameName>_<appid>/"; index.json maps appid -> folder.
"""
import json
import argparse
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")   # Windows console is cp1252; game names aren't

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, "Leads_Reviewer"))
sys.path.insert(0, os.path.join(ROOT, "Claude_Lead_Discovery_Engine"))
import media_store  # noqa: E402
import pipeline  # noqa: E402
import discovery_recovery  # noqa: E402

BASES = [os.path.join(ROOT, "Leads_Reviewer", "Studios_To_Review", "Approval_Pending_Games"),
         os.path.join(ROOT, "Leads_Reviewer", "Studios_To_Review", "No_Mail_Games")]
ACTIVE_MAIL = {"Pending", "Triaged", "Verifying", "Accepted", "Drafted", "Scheduled", "Sending"}
# One game is about 30 small R2 uploads (each image, its preview and thumbnail, the manifest):
# 17 seconds one after another. Eight games at a time keeps a night's work inside the run.
UPLOAD_WORKERS = 8
# Publish (index entry + acknowledgement) after this many uploads, not once at the very end:
# a run that is cut short keeps everything it already uploaded instead of redoing it all.
PUBLISH_EVERY = 40


def _card(data, appid):
    """Precomputed card strings — identical to Reviewer_Interface._load_folder so the
    cloud card matches the desktop one exactly."""
    devs = ", ".join(data.get("developers") or [])
    genres = ", ".join(g.get("description", "") for g in (data.get("genres") or [])
                       if isinstance(g, dict))
    return {
        "name": data.get("gameName") or str(appid),
        "desc": (data.get("short_description") or "").strip() or "(no short description)",
        "meta": "  ·  ".join(p for p in (devs, genres) if p) or "—",
    }


def _lead_folders(only=None):
    """Yield (appid, folder) for every staged lead, optionally filtered to `only`."""
    for base in BASES:
        if not os.path.isdir(base):
            continue
        for entry in os.listdir(base):
            folder = os.path.join(base, entry)
            if not os.path.isdir(folder) or "_" not in entry:
                continue
            try:
                appid = int(entry.rsplit("_", 1)[1])
            except ValueError:
                continue
            if only and appid not in only:
                continue
            yield appid, folder


def _active_appids():
    if not pipeline.TURSO_URL or not pipeline.TURSO_TOKEN:
        raise RuntimeError("R2 cleanup requires the remote Turso configuration")
    with closing(pipeline._ro()) as conn:
        rows = conn.execute(
            "SELECT appid, Mail_status, scrape_status FROM scrape_tracker").fetchall()
    if not rows:
        raise RuntimeError("refusing R2 cleanup against an empty scrape_tracker")
    return {int(appid) for appid, mail, scrape in rows
            if mail in ACTIVE_MAIL and scrape != "invalid"}


def _queue_cleanup(candidates):
    """Claim inactive media atomically. The Worker owns all destructive cleanup."""
    with closing(pipeline._rw()) as conn:
        guards = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger'")}
        required = {'cleanup_blocks_scrape_tracker_insert',
                    'cleanup_blocks_newly_added_insert', 'cleanup_blocks_reactivation'}
        if not required <= guards:
            raise RuntimeError('Run webapp/migrate-cleanup.mjs before queuing media cleanup')
        # One statement for all candidates (a statement each held the database's single
        # write lock for as long as the loop ran).
        queued = 0
        rows = [[appid, folder] for appid, folder in candidates]
        for start in range(0, len(rows), 300):
            queued += len(conn.execute(
                "INSERT INTO media_cleanup_jobs(appid,folder) "
                "SELECT json_extract(value,'$[0]'), json_extract(value,'$[1]') FROM json_each(?) "
                "WHERE NOT EXISTS (SELECT 1 FROM scrape_tracker WHERE appid=json_extract(value,'$[0]') "
                "AND Mail_status IN ('Pending','Triaged','Verifying','Accepted','Drafted','Scheduled','Sending')) "
                "ON CONFLICT(appid) DO NOTHING RETURNING appid",
                (json.dumps(rows[start:start + 300]),)).fetchall())
        conn.commit()
    return queued


def cleanup_r2(client, apply=False):
    """Audit unowned media and optionally enqueue guarded, durable cleanup."""
    active = _active_appids()
    obj = client.get_object(Bucket=media_store.BUCKET, Key=media_store.INDEX_KEY)
    index = json.loads(obj["Body"].read())
    objects = [item for page in client.get_paginator("list_objects_v2").paginate(
        Bucket=media_store.BUCKET) for item in page.get("Contents", [])]
    prefixes = {item["Key"].split("/", 1)[0] for item in objects if "/" in item["Key"]}
    # Listing can take time. Preserve leads activated while that listing ran,
    # including uploads whose index entry has not been published yet.
    if apply:
        active |= _active_appids()
    keep = {folder for appid, folder in index.items()
            if appid.isdigit() and int(appid) in active and folder in prefixes}
    keep.update(folder for folder in prefixes
                if folder.rsplit("_", 1)[-1].isdigit()
                and int(folder.rsplit("_", 1)[-1]) in active)
    doomed_prefixes = prefixes - keep
    doomed = [item for item in objects
              if "/" in item["Key"] and item["Key"].split("/", 1)[0] in doomed_prefixes]
    missing_prefixes = set(index.values()) - prefixes
    print(f"R2 cleanup: {len(doomed_prefixes)} folder(s), {len(doomed)} object(s), "
          f"{sum(item['Size'] for item in doomed) / 1024 / 1024:.2f} MiB "
          f"{'to delete' if apply else 'would be deleted'}; "
          f"{len(missing_prefixes)} stale index entry/entries")
    if not apply:
        return len(doomed)
    candidates = []
    for folder in sorted(doomed_prefixes | missing_prefixes):
        suffix = folder.rsplit('_', 1)[-1]
        if suffix.isdigit() and int(suffix) not in active:
            candidates.append((int(suffix), folder))
    queued = _queue_cleanup(candidates)
    print(f'Queued {queued} durable cleanup job(s). No R2 objects deleted by sync.')
    return len(doomed)


def main(argv):
    if not media_store.write_enabled():
        # Quiet skip so it's safe to auto-call (run_daily) on a machine with no creds.
        print("R2 not configured — media sync skipped.")
        return 0
    client = media_store._client()        # reuse one client for the whole run
    if argv and argv[0] == "--cleanup":
        cleanup_r2(client, apply="--apply" in argv[1:])
        return 0
    parser = argparse.ArgumentParser()
    parser.add_argument("--report")
    parser.add_argument("--deadline", type=float,
                        help="epoch seconds: start no upload after this; what is left stays queued")
    parser.add_argument("appids", nargs="*", type=int)
    args = parser.parse_args(argv)
    only = set(args.appids) or None
    done = failed = late = 0
    deferred = []
    batch, index, acked = {}, {}, False

    def publish():
        """Make a batch of finished uploads visible and acknowledge them: index first, then
        the queue, so a game is never acknowledged before the dashboard can show it."""
        nonlocal batch, index, acked
        ready, batch = batch, {}
        index = media_store.update_index(lambda current: {**current, **ready}, client=client)
        if ready:
            with closing(pipeline._rw()) as conn:
                if not acked:
                    discovery_recovery.init_db(conn)
                    acked = True
                discovery_recovery.ack_published(conn, ready.keys())
                conn.commit()

    def sync_one(appid, folder):
        """Upload one staged game. Returns (outcome, detail); never raises."""
        jpath = os.path.join(folder, f"{appid}.json")
        if not os.path.exists(jpath):
            return "absent", None
        try:
            unavailable = os.path.join(folder, ".media-unavailable.json")
            if os.path.isfile(unavailable) and not os.path.isfile(os.path.join(folder, ".complete")):
                with open(unavailable, encoding="utf-8") as f:
                    evidence = json.load(f)
                if evidence.get("appid") != appid or evidence.get("http_status") not in (404, 410):
                    raise ValueError("invalid unavailable-media evidence")
                return "deferred", evidence["http_status"]
            if args.deadline and time.time() >= args.deadline:
                return "late", None
            with open(jpath, encoding="utf-8") as f:
                data = json.load(f)
            media_store.upload_dir(folder, appid, _card(data, appid), client=client)
            return "synced", data.get("gameName", "")
        except Exception as e:               # one bad lead shouldn't stop the mirror
            return "failed", repr(e)

    with ThreadPoolExecutor(max_workers=UPLOAD_WORKERS) as pool:
        jobs = {pool.submit(sync_one, appid, folder): (appid, folder)
                for appid, folder in _lead_folders(only)}
        for job in as_completed(jobs):       # results are handled here, on the main thread
            appid, folder = jobs[job]
            outcome, detail = job.result()
            if outcome == "synced":
                batch[str(appid)] = os.path.basename(folder)
                done += 1
                print(f"  synced {appid}  {detail[:48]}", flush=True)
                if len(batch) >= PUBLISH_EVERY:
                    publish()
            elif outcome == "deferred":
                deferred.append(appid)
                print(f"::warning::Deferred {appid}: Steam image HTTP {detail}; retained for retry.", flush=True)
            elif outcome == "failed":
                failed += 1
                print(f"  FAILED {appid}: {detail}", flush=True)
            elif outcome == "late":
                late += 1
    # Merge only successful uploads; a failed folder must never enter the remote index.
    publish()
    if late:
        print(f"::warning::Out of time: {late} game(s) not uploaded in this run. They stay queued "
              "and the next discovery run finishes them.", flush=True)
    cleanup_r2(client, apply=True)
    print(f"\ndone: {done} lead(s) -> R2 bucket '{media_store.BUCKET}'; "
          f"index {len(index)}"
          + (f", {failed} failed" if failed else "")
          + (f", {len(deferred)} deferred (unavailable Steam media)" if deferred else "")
          + (f", {late} left for the next run (out of time)" if late else ""))
    if args.report:
        with open(args.report, "w", encoding="utf-8") as f:
            json.dump({"uploaded": done, "failed": failed, "deferred": deferred, "out_of_time": late}, f)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
