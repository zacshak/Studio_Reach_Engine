"""The reply check: find studio replies in every sending mailbox and store them.

Two ways to read a mailbox, one way to decide what is a reply:

  new mail only (the default, every few minutes, reply-watch.yml)
      Each mailbox has a stored position (table mailbox_cursor). The check reads only the mail
      that arrived after it: Gmail API mailboxes through the mailbox history (historyId), IMAP
      mailboxes (app passwords, Microsoft) through the UIDs of INBOX, Spam/Junk and Sent.
      A mailbox without a usable position (first run, expired history, renumbered folder) is
      read like the full check, once.
      The list of mails we follow is large, and the database bills every row read, so it is
      loaded only once a mailbox turns out to hold something that could belong to one.

  full (--full, nightly, review-mails.yml after the bounce scan)
      Every message of the scan window (replies.SCAN_WINDOW_DAYS) is read again, whatever the
      stored position. It finds what the quick check cannot: a reply to a mail registered after
      the reply arrived, a read flag changed in an IMAP mailbox.

Either way each message's headers go through mailer._matches_reply, the same rule as before:
our Message-ID (or a later message of that conversation) in In-Reply-To/References, dated after
the send, not from our own mailbox or a delivery system; or, without any thread headers, a reply
subject from exactly the address we wrote to. A Steam lead that was answered becomes 'Replied',
and the conversation is stored for the Replies view (replies.sync_account).

Nothing is lost when a run fails: the position moves only after a mailbox was read and stored
completely, every write is safe to repeat, and the next run reads the same mail again.
Each quick check also reads the previous check's mail a second time (the position trails one
run behind): a mail that is registered in the database a few minutes after its reply arrived,
e.g. an out-of-office answer to a mail still being recorded, is caught by the next check.
Read-only on the mailboxes. Sends nothing.

    python reply_watch.py            # new mail only
    python reply_watch.py --full     # the whole scan window
"""
import imaplib
import os
import re
import sys
import time
from collections import namedtuple
from contextlib import suppress
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "Claude_Lead_Discovery_Engine"))
import pipeline      # noqa: E402
import gmail_api     # noqa: E402
import replies       # noqa: E402

# One outreach mail we follow. key: the Steam appid, or -id of a direct_outreach mail.
# kind: 'sent' (a Steam lead still marked Sent), 'replied' (already Replied) or 'direct'.
Thread = namedtuple("Thread", "key addr message_id started_at kind")
# What one read of a mailbox found. inbound/sent: [(locator, header bytes)]; the locator is a
# Gmail id or an IMAP (folder, number, headers) entry. changed: headers of messages whose read
# flag changed. position: what to store so the next check starts after this one.
# index/sent_index: the IMAP header entries of a full read, reused when storing.
Batch = namedtuple("Batch", "inbound sent changed position mode index sent_index")

def _say(text):
    print(text)      # looked up when called, so a test that replaces print sees the lines


class Unreachable(RuntimeError):
    """The mail server could not be reached after the connection retries."""


MESSAGE_ID = re.compile(r'<[^<>\s"\\]+>')
FOLLOWUPS_KEPT = 3000        # our own later messages remembered per mailbox
RETRY_SECONDS = 5


def load_threads(mailer, mailboxes, legacy):
    """{mailbox (lower case): [Thread]} for every mail whose replies we follow: Steam leads
    marked Sent or Replied, and direct outreach mails (campaign mails are among them)."""
    sent = pipeline.reply_evidence()
    if len(mailboxes) == 1:
        senders = {row[0]: mailboxes[0].email for row in sent}
    else:
        senders = pipeline.attempt_senders([row[0] for row in sent]) if sent else {}
    rows = [(senders.get(appid) or legacy, appid, raw_email, message_id, started_at, "sent")
            for appid, raw_email, message_id, started_at in sent]
    rows += [(sender or legacy, appid, raw_email, message_id, started_at, "replied")
             for appid, raw_email, message_id, started_at, sender in pipeline.replied_threads()]
    rows += [(sender or legacy, key, raw_email, message_id, started_at, "direct")
             for key, raw_email, message_id, started_at, sender in pipeline.direct_threads()]
    groups, seen = {}, set()
    for mailbox, key, raw_email, message_id, started_at, kind in rows:
        addr = mailer._recipient(raw_email)
        if not (addr and started_at and isinstance(message_id, str) and MESSAGE_ID.fullmatch(message_id)):
            continue
        if key in seen:      # a lead that changed state between the reads is followed once
            continue
        seen.add(key)
        groups.setdefault((mailbox or "").lower(), []).append(
            Thread(int(key), addr, message_id, str(started_at), kind))
    return groups


class Book:
    """What is known about the mail we sent, read from the database when first needed and once
    per run. threads: load_threads; starts: pipeline.send_starts; stored: {key: {reply ids}}."""

    def __init__(self, mailer, mailboxes, legacy):
        self._mailer, self._mailboxes, self._legacy = mailer, mailboxes, legacy
        self._loaded = None

    @property
    def loaded(self):
        return self._loaded is not None

    def _load(self):
        if self._loaded is None:
            groups = load_threads(self._mailer, self._mailboxes, self._legacy)
            starts, stored = {}, {}
            if groups:
                starts = pipeline.send_starts()
                for reply_id, key in pipeline.stored_reply_ids():
                    stored.setdefault(int(key), set()).add(reply_id)
            self._loaded = groups, starts, stored
        return self._loaded

    groups = property(lambda self: self._load()[0])
    starts = property(lambda self: self._load()[1])
    stored = property(lambda self: self._load()[2])

    def threads(self, mailbox):
        return self.groups.get(mailbox.lower(), [])


def window_start(threads, today=None):
    """The moment the scan window opens: a day before the oldest send, but no further back
    than replies.SCAN_WINDOW_DAYS. The same window replies.earliest gives IMAP."""
    today = today or datetime.now(timezone.utc)
    floor = today.replace(tzinfo=None) - timedelta(days=replies.SCAN_WINDOW_DAYS)
    oldest = datetime.strptime(min(t.started_at for t in threads)[:19].replace("T", " "),
                               "%Y-%m-%d %H:%M:%S")
    return (max(oldest, floor) - timedelta(days=1)).replace(tzinfo=timezone.utc)


# -- reading a mailbox ---------------------------------------------------------------------
def _gmail_batch(account, cursor, full, book, log):
    box = account.email
    if not full and cursor and cursor.get("history"):
        try:      # from the position before last: the previous check's mail is read once more
            added, relabelled, latest = gmail_api.history(box, cursor.get("from") or cursor["history"])
        except gmail_api.HistoryExpired:
            log(f"  {box}: the stored position is too old for Gmail; reading the whole window")
        else:
            meta = gmail_api.messages_metadata(box, added + relabelled)
            inbound, sent = _split_gmail(added, meta)
            changed = [meta[i][0] for i in relabelled if i in meta]
            position = {"history": latest, "from": cursor["history"]}
            return Batch(inbound, sent, changed, position, "new", None, None)
    threads = book.threads(box)
    if not threads:
        return None
    position = {"history": gmail_api.history_id(box)}     # taken before the mail is listed
    since = int(window_start(threads).timestamp())
    ids = [m["id"] for m in gmail_api.list_ids(box, f"-in:drafts after:{since}", limit=100000, spam=True)]
    inbound, sent = _split_gmail(ids, gmail_api.messages_metadata(box, ids))
    return Batch(inbound, sent, [], position, "window", None, None)


def _split_gmail(ids, meta):
    inbound, sent = [], []
    for gmail_id in ids:
        if gmail_id not in meta:          # deleted since it was listed
            continue
        headers, labels = meta[gmail_id]
        if "DRAFT" in labels:
            continue
        (sent if "SENT" in labels else inbound).append((gmail_id, headers))
    return inbound, sent


def _imap_batch(imap, account, cursor, full, book, mailer, log):
    folders = replies.reply_folders(imap)
    if imap.select(folders[0], readonly=True)[0] != "OK":
        raise RuntimeError(f"cannot open {folders[0]} of {account.email}")
    sent_folder = replies._sent_folder(imap)
    # Folder states are read before the mail: what arrives while this check runs is above
    # the stored position and is read by the next one.
    states = {name: replies.folder_state(imap, name) for name in [*folders, sent_folder]}
    position = {"folders": {name: {"validity": state[0], "next": state[1]}
                            for name, state in states.items() if state}}
    old = (cursor or {}).get("folders") or {}
    usable = bool(position["folders"]) and "INBOX" in position["folders"] and all(
        isinstance(old.get(name), dict) and old[name].get("validity") == state["validity"]
        and isinstance(old[name].get("next"), int) and old[name]["next"] <= state["next"]
        for name, state in position["folders"].items())
    if not full and usable:
        def start(name):      # the position before last: the previous check's mail is read once more
            first = old[name].get("from")
            return first if isinstance(first, int) and first <= old[name]["next"] else old[name]["next"]

        def fresh(names):
            entries = []
            for name in names:
                state = position["folders"].get(name)
                if state and state["next"] > start(name):
                    entries += replies.headers_from_uid(imap, name, start(name))
            return [(entry, entry[2]) for entry in entries]
        inbound, sent = fresh(folders), fresh([sent_folder])
        for name, state in position["folders"].items():
            state["from"] = old[name]["next"]
        return Batch(inbound, sent, [], position, "new", None, None)
    if not full and cursor and old:
        log(f"  {account.email}: a folder was renumbered or added; reading the whole window")
    threads = book.threads(account.email)
    if not threads:
        return None
    window = replies.earliest([t.started_at for t in threads], mailer._imap_since)
    index = replies.header_index(imap, folders, window, strict=True)
    sent_index = replies.header_index(imap, [sent_folder], window, strict=True)
    return Batch([(entry, entry[2]) for entry in index], [(entry, entry[2]) for entry in sent_index],
                 [], position, "window", index, sent_index)


# -- deciding and storing ------------------------------------------------------------------
def _quiet(batch):
    """True if nothing in this batch can belong to a conversation: no mail came in, no read flag
    changed, and what we sent answers nothing (a new pitch names no earlier message)."""
    return (batch.mode == "new" and not batch.inbound and not batch.changed
            and not any(replies._refs(replies._header(headers)) for _locator, headers in batch.sent))


def _process(mailer, account, book, cursor, batch, imap, log):
    if batch is None:         # never read before, and no mail of ours to follow in it
        return dict(mode="none", read=0, replied=0, conversations=0, saved=0)
    if _quiet(batch):
        state = dict(batch.position)
        state["followups"] = (cursor or {}).get("followups") or {}
        pipeline.set_mailbox_cursor(account.email, state)
        return dict(mode=batch.mode, read=len(batch.sent), replied=0, conversations=0, saved=0)
    threads, starts, stored = book.threads(account.email), book.starts, book.stored
    by_key = {t.key: t for t in threads}
    by_addr = {}
    for t in threads:
        by_addr.setdefault(t.addr.strip().casefold(), []).append(t)
    # Every Message-ID that belongs to a conversation: our outreach mail, the stored messages
    # of both sides, and our later messages seen by earlier checks.
    known = {t.message_id: t.key for t in threads}
    for key in by_key:
        for reply_id in stored.get(key, ()):
            known.setdefault(reply_id, key)
    followups = {mid: int(key) for mid, key in ((cursor or {}).get("followups") or {}).items()
                 if isinstance(mid, str) and str(key).lstrip("-").isdigit() and int(key) in by_key}
    for mid, key in followups.items():
        known.setdefault(mid, key)
    own = (account.email,)

    def matches(raw, addr, ref, started):
        return mailer._matches_reply(raw, addr, ref, started, own=own,
                                     other_sends=mailer._sends_to(starts, addr))

    touched, refresh, matched = {}, set(), set()
    sent = [replies._header(headers) for _locator, headers in batch.sent]
    changed = True
    while changed:       # until nothing new joins a conversation (answers to answers)
        changed = False
        for msg in sent:
            key = next((known[ref] for ref in replies._refs(msg) if ref in known), None)
            if key is None:
                continue
            mid = replies._mid(msg)
            if mid and mid not in known:
                known[mid] = followups[mid] = key
                changed = True
            if stored.get(key) or key in touched:
                refresh.add(key)      # we answered: the stored reply becomes 'replied'
        for position, (locator, headers) in enumerate(batch.inbound):
            if position in matched:
                continue
            for t in _answered(headers, known, by_key, by_addr, matches, mailer):
                matched.add(position)
                touched.setdefault(t.key, []).append((locator, headers))
                mid = replies._mid(replies._header(headers))
                if mid and mid not in known:
                    known[mid] = t.key
                changed = True
    for headers in batch.changed:     # a stored reply was read or marked unread in the mailbox
        mid = replies._mid(replies._header(headers))
        key = known.get(mid)
        if key in by_key and mid in stored.get(key, ()):
            refresh.add(key)

    replied = 0
    for key, hits in touched.items():
        t = by_key[key]
        if t.kind != "sent":
            continue
        locator, headers = hits[0]
        try:
            pipeline.set_mail_status(key, "Replied")
        except ValueError:
            # Not 'Sent' any more: marked Replied by a run that failed later, or moved since
            # the leads were read (a bounce, a manual change). The state is left as it is;
            # the conversation is still stored.
            log(f"  NOTE {key}: a reply arrived, but the lead is no longer 'Sent'; its state is unchanged")
            continue
        replied += 1
        sender = replies._sender(replies._header(headers))[1] or "?"
        where = ("" if account.gmail or locator[0] == "INBOX" else f", in {locator[0]}")
        backend = " [gmail_api]" if account.gmail else ""
        log(f"  REPLIED {key} <- {sender} (wrote to {t.addr}; to {account.email}{backend}{where})")

    keys = list(touched) + sorted(refresh - set(touched))
    saved = 0
    if keys:
        rows = [(key, by_key[key].addr, by_key[key].message_id, by_key[key].started_at) for key in keys]
        extra = ({key: [locator for locator, _headers in hits] for key, hits in touched.items()}
                 if account.gmail else None)
        belongs = {}
        for mid, key in known.items():
            belongs.setdefault(key, set()).add(mid)
        saved = replies.sync_account(account, rows, matches=matches, since=mailer._imap_since,
                                     recipient=lambda addr: addr, connect=None, extra=extra,
                                     known={key: belongs.get(key, set()) for key in keys},
                                     imap=imap, inbound=batch.index, sent=batch.sent_index)
    state = dict(batch.position)
    state["followups"] = dict(list(followups.items())[-FOLLOWUPS_KEPT:])
    pipeline.set_mailbox_cursor(account.email, state)
    return dict(mode=batch.mode, read=len(batch.inbound) + len(batch.sent), replied=replied,
                conversations=len(keys), saved=saved)


def _answered(headers, known, by_key, by_addr, matches, mailer):
    """The threads this inbound message answers (normally none or one)."""
    msg = replies._header(headers)
    named = replies._refs(msg)
    hits, seen = [], set()
    for ref in named:
        key = known.get(ref)
        if key is None or key in seen or key not in by_key:
            continue
        t = by_key[key]
        if matches(headers, t.addr, ref, t.started_at):
            hits.append(t)
            seen.add(key)
    if not named:        # no thread headers at all: mailer._unthreaded_reply decides
        sender = mailer._sender_address(msg)
        for t in by_addr.get(sender or "", ()):
            if matches(headers, t.addr, t.message_id, t.started_at):
                hits.append(t)
    return hits


def check_mailbox(mailer, account, book, full=False, log=None):
    """Read one mailbox and store what it holds. Returns the counts for the log."""
    log = log or _say
    cursor = pipeline.mailbox_cursor(account.email)
    if cursor is None and not book.threads(account.email):      # nothing to look for: not opened
        return _process(mailer, account, book, cursor, None, None, log)
    if account.gmail:
        batch = _gmail_batch(account, cursor, full, book, log)
        return _process(mailer, account, book, cursor, batch, None, log)
    try:
        imap = mailer._imap_connect(account.imap or mailer.IMAP_HOST)
    except OSError as exc:      # already retried by _imap_connect; not tried a second round
        raise Unreachable(f"cannot connect: {exc}") from None
    try:
        account.imap_login(imap)
        batch = _imap_batch(imap, account, cursor, full, book, mailer, log)
        return _process(mailer, account, book, cursor, batch, imap, log)
    finally:
        with suppress(Exception):
            imap.logout()


def _transient(exc):
    """A failure worth one more try: a dropped database or mail connection, a timeout."""
    if isinstance(exc, Unreachable):
        return False
    return (pipeline.retryable_db_error(exc)
            or isinstance(exc, (OSError, imaplib.IMAP4.abort)))


def run(mailer, full=False, failed=None, log=None, sleep=time.sleep):
    """Check every sending mailbox. failed: [(mailbox, what)], appended to for each mailbox
    that could not be checked (its position stays where it was). Returns that list."""
    failed = [] if failed is None else failed
    log = log or _say
    legacy = os.environ.get("GMAIL_USER", "").strip()
    _senders, mailboxes = mailer.load_accounts()
    by_email = {m.email.lower(): m for m in mailboxes}
    book = Book(mailer, mailboxes, legacy)
    if full:
        boxes = list(book.groups)
    else:      # the mailboxes read before, and those that have sent a mail since
        used = pipeline.used_mailboxes([m.email for m in mailboxes])
        boxes = [box for box in by_email if box in used]
    if not boxes:
        log("no sent mail with retained reply evidence to check.")
        return failed
    totals = dict(read=0, replied=0, conversations=0, saved=0)
    for mailbox in boxes:
        account = by_email.get(mailbox)
        if account is None:
            log(f"WARN: {len(book.threads(mailbox))} sent mail(s) from {mailbox or '(unknown)'} not checked: "
                "no access to that mailbox")
            continue
        for attempt in range(2):
            try:
                stats = check_mailbox(mailer, account, book, full, log)
            except Exception as exc:
                with suppress(Exception):      # a dropped database connection is reset either way
                    pipeline.reconnect()
                if attempt == 0 and account.failover(exc):
                    continue
                if attempt == 0 and _transient(exc):
                    # Safe to repeat: the position has not moved and every write is an upsert.
                    log(f"RETRY reply check for {account.email} [{account.backend}]: {exc}")
                    sleep(RETRY_SECONDS)
                    continue
                left = f" ({len(book.threads(mailbox))} lead(s) not checked)" if book.loaded else ""
                log(f"WARN: reply scan failed for {account.email} [{account.backend}]{left}: {exc}")
                failed.append((account.email, "reply scan"))
                break
            else:
                for name in totals:
                    totals[name] += stats[name]
                if stats["read"] or stats["mode"] == "window":
                    what = "whole window" if stats["mode"] == "window" else "new mail"
                    log(f"  {account.email} [{account.backend}]: {what}, {stats['read']} message(s) "
                        f"read, {stats['conversations']} conversation(s) updated")
                break
    count = f"{sum(map(len, book.groups.values()))} sent mail(s) in " if book.loaded else ""
    log(f"checked {count}{len(boxes)} mailbox(es), {totals['read']} message(s) read: "
        f"{totals['replied']} replied -> marked 'Replied'.")
    log(f"replies view: {totals['saved']} reply message(s) stored")
    return failed


def main(argv=None):
    import mailer
    args = sys.argv[1:] if argv is None else argv
    mailer._load_env()
    if not mailer.load_accounts()[1]:
        # No mailbox can be read (secrets missing): fail loudly, never report a clean check.
        sys.exit("No readable mailbox: GMAIL_USER / GMAIL_APP_PASSWORD / SENDER_ACCOUNTS are not set.")
    failed = run(mailer, full="--full" in args)
    return mailer._review_summary(failed)


if __name__ == "__main__":
    raise SystemExit(main())
