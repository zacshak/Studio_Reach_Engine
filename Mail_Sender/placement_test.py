"""Spam-placement test: every sending mailbox mails two of our own inboxes (one Gmail, one
Outlook), then the folder each mail landed in is read back.

    python Mail_Sender/placement_test.py            # send, wait, report
    python Mail_Sender/placement_test.py --dry-run  # only list what would be sent

Mail goes only to our own sender mailboxes, never to a lead, and nothing is written to the
database. A failed send is reported, never retried. Mail between our own mailboxes is a weak
"good" signal (they may already trust each other); landing in spam is a real warning.
"""
import email
import random
import sys
import time
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from email import policy
from email.utils import make_msgid

import mailer
import replies

GMAIL_INBOXES = ("meshakzac@gmail.com", "meshakzig@gmail.com")
OUTLOOK_INBOXES = ("meshak@xrevise.cc", "meshakzac@xrevise.cc")
GAP_SECONDS = (20, 40)
SETTLE_SECONDS = 180
GAMES = ("Copper Lantern", "Moss and Marrow", "Tidewreck", "Paper Foxes", "Night Orchard",
         "Little Foundry", "Saltglass", "Hollow Kites", "Ember Post", "Quiet Harbor",
         "Rust Garden", "Snowbound Inn", "Velvet Mines", "Clockwork Pond")
QUESTIONS = (
    "do people work out the first puzzle on their own, or did you have to add a hint?",
    "which level took the longest to get right?",
    "how do you decide which player ideas make it in and which ones don't?",
    "did the co-op change much about how you build the maps?",
)


def mail_for(index):
    game, question = GAMES[index % len(GAMES)], QUESTIONS[index % len(QUESTIONS)]
    return f"question about {game}", (
        f"Hey,\n\nbeen reading about {game} and how much of it changes between runs.\n\n{question}\n\n"
        "Best\nMeshak\n\nps. I'm a gameplay programmer, so i was just curious\n")


def plan(senders):
    """[(sender, recipient, subject, body)], one Gmail and one Outlook inbox per sender,
    never the sender itself. Round by round, so a mailbox never sends twice in a row."""
    rows = []
    for inboxes in (GMAIL_INBOXES, OUTLOOK_INBOXES):
        for index, acct in enumerate(senders):
            to = next(box for box in inboxes if box != acct.email.lower())
            rows.append((acct, to, *mail_for(index)))
    return rows


def send_one(acct, to, subject, body):
    message_id = make_msgid(domain=acct.email.rsplit("@", 1)[-1])
    if acct.gmail:
        mailer._send_gmail(acct, to, subject, body, message_id=message_id)
    else:
        mailer._send(acct.email, acct.password, to, subject, body, message_id=message_id,
                     smtp=acct.smtp, name=acct.name, login=acct.smtp_login if acct.oauth else None)


def auth_results(message):
    """'spf=pass dkim=pass dmarc=pass' from the receiving server's Authentication-Results."""
    text = " ".join(str(v) for v in message.get_all("Authentication-Results") or []).lower()
    out = []
    for check in ("spf", "dkim", "dmarc"):
        found = text.split(f"{check}=", 1)
        out.append(f"{check}={found[1].split()[0].strip(';()') if len(found) == 2 else '?'}")
    return " ".join(out)


def find(imap, rows, since):
    """{(sender, subject): (folder, auth)} for the test mails in the inbox and spam folder."""
    out, wanted = {}, {(acct.email.lower(), subject) for acct, _to, subject, _body in rows}
    for folder in replies.reply_folders(imap):
        if imap.select(folder, readonly=True)[0] != "OK":
            continue
        for sender, subject in wanted:
            typ, data = imap.search(None, "SINCE", since, "FROM", f'"{sender}"', "SUBJECT", f'"{subject}"')
            numbers = data[0].split() if typ == "OK" and data and data[0] else []
            if not numbers:
                continue
            typ, parts = imap.fetch(numbers[-1].decode("ascii"), "(BODY.PEEK[HEADER])")
            raw = next((p[1] for p in parts or [] if isinstance(p, tuple)), b"")
            where = folder.strip('"')
            if where == "INBOX" and "gmail" in str(imap.host):
                for tab in ("promotions", "social", "updates", "forums"):
                    query = f'"category:{tab} from:{sender} subject:\\"{subject}\\" newer_than:1d"'
                    typ, hit = imap.search(None, "X-GM-RAW", query)
                    if typ == "OK" and hit and hit[0]:
                        where = f"INBOX ({tab} tab)"
            out[sender, subject] = where, auth_results(email.message_from_bytes(raw, policy=policy.default))
    return out


def report(rows, failed, mailboxes, log=print):
    since = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%d-%b-%Y")
    bad = 0
    for inbox in dict.fromkeys(row[1] for row in rows):
        mine = [row for row in rows if row[1] == inbox]
        acct, found = mailboxes[inbox], {}
        imap = mailer._imap_connect(acct.imap)
        try:
            acct.imap_login(imap)
            found = find(imap, mine, since)
        finally:
            with suppress(Exception):
                imap.logout()
        for sender, _to, subject, _body in mine:
            key = sender.email.lower(), subject
            where, auth = found.get(key, ("NOT FOUND", ""))
            if (sender.email, inbox) in failed:
                where, auth = "NOT SENT", failed[sender.email, inbox]
            bad += not where.startswith("INBOX")
            log(f"RESULT {sender.email} -> {inbox}: {where} {auth}")
    return bad


def main(argv):
    mailer._load_env()
    senders, boxes = mailer.load_accounts()
    mailboxes = {acct.email.lower(): acct for acct in boxes}
    rows = plan(senders)
    missing = sorted({to for _a, to, _s, _b in rows} - set(mailboxes))
    if not rows or missing:
        sys.exit(f"cannot run: no senders or unreadable inboxes {missing}")
    print(f"{len(rows)} test mail(s) from {len(senders)} mailbox(es)")
    failed = {}
    for index, (acct, to, subject, body) in enumerate(rows):
        if "--dry-run" in argv:
            print(f"would send {acct.email} -> {to}: {subject}")
            continue
        try:
            send_one(acct, to, subject, body)
            print(f"sent {acct.email} -> {to}: {subject}")
        except Exception as exc:
            failed[acct.email, to] = f"{type(exc).__name__}: {str(exc)[:200]}"
            print(f"FAILED {acct.email} -> {to}: {failed[acct.email, to]}")
        if index < len(rows) - 1:
            time.sleep(random.uniform(*GAP_SECONDS))
    if "--dry-run" in argv:
        return 0
    time.sleep(SETTLE_SECONDS)
    bad = report(rows, failed, mailboxes)
    print(f"done: {len(rows) - bad} in the inbox, {bad} not")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
