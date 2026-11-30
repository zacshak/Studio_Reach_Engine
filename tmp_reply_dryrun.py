"""TEMPORARY dry run of reply detection + conversation sync against the real mailboxes.
Every database write is captured in memory, nothing is written. Removed before merge."""
import email
import email.utils
import json
import os
import sys
from email import policy

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "Mail_Sender"))
import mailer  # noqa: E402
import replies  # noqa: E402

pipeline = mailer.pipeline
TAG = os.environ["CHAIN_TAG"]
status_calls, saved = [], []
pipeline.set_mail_status = lambda appid, status: status_calls.append((int(appid), status))
pipeline.save_reply = lambda row: saved.append(dict(row))
pipeline.reply_marked_read = lambda *a, **k: None

mailer._load_env()
_senders, mailboxes = mailer.load_accounts()
by = {m.email.lower(): m for m in mailboxes}


def matches_for(account):
    own = (account.email,)
    return lambda raw, a, ref, started, own=own: mailer._matches_reply(raw, a, ref, started, own=own)


def sync(account, threads):
    return replies.sync_account(account, threads, matches=matches_for(account), since=mailer._imap_since,
                                recipient=mailer._recipient, connect=mailer._imap_connect)


report = {}
# 1) Regression: every Replied game must be re-detected and its stored replies reproduced.
replied = pipeline.replied_threads()
groups = {}
for appid, raw_email, message_id, started_at, sender in replied:
    groups.setdefault((sender or "").lower(), []).append((appid, raw_email, message_id, started_at))
redetected, errors = set(), []
for sender, rows in groups.items():
    account = by.get(sender)
    if account is None:
        errors.append(f"no access to {sender} ({len(rows)} threads)")
        continue
    before = len(status_calls)
    try:
        mailer._review_mailbox(account, rows)
        redetected |= {a for a, s in status_calls[before:] if s == "Replied"}
        sync(account, rows)
    except Exception as exc:
        errors.append(f"{sender}: {type(exc).__name__}: {exc}")
prod = {r[0]: r for r in pipeline._ro().execute(
    "SELECT reply_id, appid, from_addr, status, body FROM mail_replies").fetchall()} if hasattr(pipeline, "_ro") else {}
got_in = {r["reply_id"] for r in saved if r.get("direction", "in") == "in"}
report["regression"] = {
    "replied_games": len({r[0] for r in replied}),
    "redetected": len(redetected),
    "not_redetected": sorted({int(r[0]) for r in replied} - redetected),
    "stored_replies_in_prod": len(prod),
    "reproduced": len(set(prod) & got_in),
    "missing_from_new_sync": sorted(set(prod) - got_in),
    "new_inbound": sorted(got_in - set(prod)),
    "out_rows_added": sum(1 for r in saved if r.get("direction") == "out"),
    "status_changes": sorted({(r["reply_id"], prod[r["reply_id"]][3], r["status"]) for r in saved
                              if r["reply_id"] in prod and r.get("direction", "in") == "in" and prod[r["reply_id"]][3] != r["status"]}),
    "errors": errors,
    "body_changed": [[r["reply_id"][:30], len(prod[r["reply_id"]][4] or ""), len(r["body"] or ""),
                      (prod[r["reply_id"]][4] or "")[-90:], (r["body"] or "")[-90:]]
                     for r in saved if r["reply_id"] in prod and (prod[r["reply_id"]][4] or "") != (r["body"] or "")],
}

# 2) Synthetic chains: find each pitch in the sending mailbox's Sent folder by the run tag.
def pitches(account):
    imap = mailer._imap_connect(account.imap)
    out = []
    try:
        account.imap_login(imap)
        sent = replies._sent_folder(imap)
        imap.select(sent, readonly=True)
        typ, data = imap.search(None, "SINCE", "29-Nov-2026")
        nums = data[0].split() if typ == "OK" and data and data[0] else []
        for start in range(0, len(nums), 200):
            typ, parts = imap.fetch(b",".join(nums[start:start + 200]).decode(),
                                    "(BODY.PEEK[HEADER.FIELDS (SUBJECT TO DATE MESSAGE-ID IN-REPLY-TO)])")
            for item in parts or []:
                if isinstance(item, tuple):
                    m = email.message_from_bytes(item[1], policy=policy.default)
                    subj = str(m.get("Subject") or "")
                    if TAG in subj and not subj.lower().startswith("re") and not m.get("In-Reply-To"):
                        to = email.utils.getaddresses([str(m.get("To") or "")])[0][1]
                        out.append((subj, to, str(m.get("Message-ID")).strip(), m["Date"].datetime))
    finally:
        imap.logout()
    return out


synthetic = {}
fake = 900000000
for box in json.loads(os.environ["CHAIN_BOXES"]):
    account = by.get(box)
    if account is None:
        synthetic[box] = "no access"
        continue
    rows, names = [], {}
    for subj, to, mid, when in pitches(account):
        fake += 1
        started = when.astimezone(mailer.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        rows.append((fake, to, mid, started))
        names[fake] = subj.replace(TAG, "").strip()
    status_calls.clear()
    saved.clear()
    mailer._review_mailbox(account, rows)
    detected = {a for a, s in status_calls if s == "Replied"}
    sync(account, rows)
    for appid, name in names.items():
        msgs = sorted([r for r in saved if r["appid"] == appid], key=lambda r: r["received_at"] or "")
        synthetic[f"{box.split('@')[1]} {name}"] = {
            "detected": appid in detected,
            "thread": [f"{r.get('direction', 'in')}:{r['status']}:{(r['body'] or '')[:45]}" for r in msgs],
        }
report["synthetic"] = synthetic

# 3) Diagnostics for the Outlook chain: what the scan sees for the tagged messages.
diag = []
account = by.get("meshak@xrevise.cc")
if account is not None:
    imap = mailer._imap_connect(account.imap)
    try:
        account.imap_login(imap)
        diag.append(["folders", replies._folders(imap)[:12], "reply_folders", replies.reply_folders(imap)])
        sent_folder = replies._sent_folder(imap)
        for folder in replies.reply_folders(imap) + [sent_folder]:
            idx = replies.header_index(imap, [folder], "29-Nov-2026")
            for f, n, raw in idx:
                m = email.message_from_bytes(raw, policy=policy.default)
                imap.select(f, readonly=True)
                typ, parts = imap.fetch(n.decode() if isinstance(n, bytes) else n, "(BODY.PEEK[HEADER.FIELDS (SUBJECT)])")
                subj = next((p[1] for p in parts or [] if isinstance(p, tuple)), b"").decode(errors="replace")
                if TAG in subj and "S4" in subj:
                    diag.append([f, subj.strip()[:60], str(m.get("From")), str(m.get("Date")), str(m.get("Message-ID")),
                                 str(m.get("In-Reply-To")), str(m.get("References"))[:300]])
    finally:
        imap.logout()
report["diag_s4"] = diag
print("DRYRUN_REPORT " + json.dumps(report, default=str))
