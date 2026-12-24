"""Find out whether addresses accept mail by writing to them from a separate test mailbox.

For addresses the normal checker cannot settle because their mail server refuses it. The
mailbox is not a row of sender_accounts, so campaign mail is never sent from it. Its login and
the addresses are one encrypted oauth_tokens row (ROW), written with ms_oauth's key.

Each address is written to once, ever: an address already in the mailbox's Sent folder is
skipped, so a second run only reads the bounces again.
"""
import email
import imaplib
import json
import os
import random
import re
import smtplib
import sys
import time
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

sys.path[:0] = [os.path.dirname(os.path.abspath(__file__)),
                os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "Claude_Lead_Discovery_Engine")]

ROW = "bounce-probe"
SUBJECT = "quick question"
BODY = "Hi, is this the right address to reach the team?\n\nThanks\n"


def parse_bounce(raw):
    """[(address, action, status, reason)] from one delivery notice, [] for any other mail."""
    message = email.message_from_bytes(raw)
    found = []
    for part in message.walk():
        if part.get_content_type() != "message/delivery-status":
            continue
        for block in part.get_payload():
            who = block.get("Final-Recipient") or block.get("Original-Recipient")
            if who:
                found.append((who.split(";")[-1].strip().lower(), (block.get("Action") or "").strip().lower(),
                              (block.get("Status") or "").strip(),
                              re.sub(r"\s+", " ", block.get("Diagnostic-Code") or "").strip()[:220]))
    return found


def folders(imap):
    """The mailbox's Sent and Spam folders, found by their IMAP flag."""
    names = {}
    for line in imap.list()[1]:
        text = line.decode(errors="replace")
        for flag in ("\\Sent", "\\Junk"):
            if flag in text:
                names[flag] = text.split(' "/" ')[-1]
    return names


def search(imap, folder, *criteria):
    if imap.select(folder, readonly=True)[0] != "OK":
        raise RuntimeError(f"cannot open {folder}")
    status, data = imap.search(None, *criteria)
    if status != "OK":
        raise RuntimeError(f"cannot search {folder}")
    return data[0].split()


def sign_in(user, password):
    imap = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=60)
    imap.login(user, password)
    return imap


def read_bounces(user, password, targets):
    imap = sign_in(user, password)
    try:
        results = {}
        for folder in ("INBOX", folders(imap).get("\\Junk")):
            if not folder:
                continue
            for number in search(imap, folder, "FROM", '"mailer-daemon"'):
                data = imap.fetch(number, "(BODY.PEEK[])")[1]
                for who, action, status, reason in parse_bounce(data[0][1]):
                    # a final failure is never replaced by an earlier "still trying" notice
                    if who in targets and results.get(who, ("",))[0] != "failed":
                        results[who] = (action, status, reason)
        return results
    finally:
        imap.logout()


def send_new(user, password, targets):
    imap = sign_in(user, password)
    try:
        sent_folder = folders(imap)["\\Sent"]
        waiting = [t for t in targets if not search(imap, sent_folder, "TO", f'"{t}"')]
    finally:
        imap.logout()
    print(f"{len(targets) - len(waiting)} already written to, {len(waiting)} to send", flush=True)
    for index, target in enumerate(waiting):
        if index:
            time.sleep(random.uniform(12, 25))
        message = EmailMessage()
        message["From"], message["To"], message["Subject"] = user, target, SUBJECT
        message["Date"], message["Message-ID"] = formatdate(), make_msgid(domain=user.split("@")[1])
        message.set_content(BODY)
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as smtp:
            smtp.login(user, password)
            smtp.send_message(message)
        print(f"sent {target}", flush=True)


def main():
    import pipeline
    from ms_oauth import _fernet
    job = json.loads(_fernet().decrypt(pipeline.get_oauth_token(ROW).encode()))
    user, password = job["user"], job["password"].replace(" ", "")
    targets = [t.lower() for t in job["targets"]]
    for secret in (user, password, user.split("@")[0]):
        print(f"::add-mask::{secret}")
    send_new(user, password, targets)
    deadline = time.monotonic() + 60 * float(os.environ.get("WAIT_MINUTES", "60"))
    results = {}
    while True:
        found = read_bounces(user, password, targets)
        for target, result in found.items():
            if results.get(target) != result:
                print(time.strftime("%H:%M:%S"), target, *result, sep=" | ", flush=True)
        results = found
        if len([r for r in results.values() if r[0] == "failed"]) == len(targets) or time.monotonic() > deadline:
            break
        time.sleep(60)
    print("\nRESULT")
    for target in targets:
        print(target, *(results.get(target) or ("no bounce",)), sep=" | ")


if __name__ == "__main__":
    main()
