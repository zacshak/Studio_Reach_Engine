"""Send the approved outreach mails from your Gmail, paced to dodge spam/soft-ban.

Picks up every lead the Leads Reviewer approved (Mail_status == 'Scheduled'),
reads its drafted mail (mail_<appid>_<template>.txt in the game's media folder),
sends it to the lead's email via Gmail SMTP, then flips Mail_status -> 'Sent'.

Spam / soft-ban guards:
  - a randomized gap between each send (MIN_GAP..MAX_GAP seconds)
  - plain-text mail, one recipient per message, real From name

Setup (one time):
  1. Google account -> Security -> 2-Step Verification ON -> App passwords ->
     generate one for "Mail". You get a 16-char password.
  2. Put it in a .env at the repo root (gitignored):
         GMAIL_USER=you@example.com
         GMAIL_APP_PASSWORD=xxxxxxxxxxxxxxxx
Run:
    python mailer.py --dry-run     # preview what WOULD send, send nothing
    python mailer.py               # actually send all scheduled mails, paced by gaps
    python mailer.py --limit 5     # send at most 5 this run
    python mailer.py --review      # check Sent leads for replies, flip -> 'Replied'
"""
import faulthandler
import glob
import imaplib
import json
import math
import os
import random
import re
import shutil
import smtplib
import ssl
import sys
import time
import traceback
import uuid
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses, make_msgid, parsedate_to_datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "Claude_Lead_Discovery_Engine"))
sys.path.insert(0, os.path.join(ROOT, "Leads_Reviewer"))
sys.path.insert(0, ROOT)
import pipeline      # noqa: E402
import media_store   # noqa: E402  (cloud send: draft from R2 manifest, media purge in R2)
import gmail_api     # noqa: E402  (Workspace inboxes: Gmail API via domain-wide delegation)

MEDIA_DIR = os.path.join(ROOT, "Leads_Reviewer", "Studios_To_Review", "Approval_Pending_Games")
# Cloud (GHA send job): no local media folders — drafts + media live in R2. Same test
# the reviewer uses: R2 readable AND the staged dir absent.
_CLOUD = media_store.read_enabled() and not os.path.isdir(MEDIA_DIR)

SENDER_NAME = "Meshak"              # the From display name
SMTP_HOST, SMTP_PORT = "smtp.gmail.com", 587
IMAP_HOST = "imap.gmail.com"
MIN_GAP, MAX_GAP = 120, 240        # 2–4 min between sends, randomized
# Campaign send: MIN_GAP..MAX_GAP is kept per mailbox; across the rotation of mailboxes any
# two mails are at least SPACING_MIN..SPACING_MAX seconds apart.
SPACING_MIN, SPACING_MAX = 20, 45
SMTP_RETRY_DELAYS = (300, 900)     # explicit temporary rejections only, not a send-count cap
# libsql (0.1.11, latest) has no network timeout and holds the GIL while it waits, so an
# unanswered Turso request froze a send run for hours (2026-12-10, inside claim_mail).
# No Python-level timeout can interrupt that. faulthandler's watchdog is a C thread that
# needs no GIL: if one mail (gap + claim + SMTP + retries) runs past this, it logs every
# thread's stack and exits, so the run ends and auto-send starts a fresh one.
MAIL_WATCHDOG_SECONDS = MAX_GAP + sum(SMTP_RETRY_DELAYS) + 960


# Google: app password. Microsoft 365: OAuth (XOAUTH2) via ms_oauth, token stored encrypted.
PROVIDERS = {"google": dict(smtp=("smtp.gmail.com", 587), imap="imap.gmail.com"),
             "microsoft": dict(smtp=("smtp.office365.com", 587), imap="outlook.office365.com")}


class Account:
    """One sending mailbox. cap=None means no cap (single legacy GMAIL_USER account).

    backend (mail_backends.json): "gmail_api" for Workspace inboxes by default, else
    "app_password" (SMTP/IMAP; XOAUTH2 for Microsoft). password stays the app password."""

    def __init__(self, email, password, provider="google", cap=None, name=None, backend=None):
        self.email, self.password, self.provider = email, password, provider
        self.cap, self.name = cap, name or SENDER_NAME
        hosts = PROVIDERS.get(provider) or {}
        self.smtp, self.imap = hosts.get("smtp"), hosts.get("imap")
        self.backend = backend or gmail_api.backend_for(email)
        self.failed_over = False

    @property
    def oauth(self):
        return self.provider == "microsoft"

    @property
    def gmail(self):
        return self.backend == gmail_api.GMAIL_API

    def backend_ready(self, backend):
        if backend == gmail_api.GMAIL_API:
            return gmail_api.workspace(self.email) and bool(gmail_api.key_file())
        return bool(self.password) and self.smtp is not None

    @property
    def ready(self):
        return self.backend_ready(self.backend)

    def failover(self, error):
        """Switch to the other backend once, only when mail_backends.json enables failover.
        Returns True if it switched."""
        other = gmail_api.APP_PASSWORD if self.gmail else gmail_api.GMAIL_API
        if self.failed_over or not gmail_api.failover_enabled() or not self.backend_ready(other):
            return False
        print(f"FAILOVER {self.email}: [{self.backend}] failed ({error}); "
              f"switching to [{other}] for this run (failover is enabled in mail_backends.json)")
        self.backend, self.failed_over = other, True
        return True

    def smtp_login(self, smtp):
        if self.oauth:
            import ms_oauth
            ms_oauth.smtp_login(smtp, self.email)
        else:
            smtp.login(self.email, self.password)

    def imap_login(self, imap):
        if self.oauth:
            import ms_oauth
            ms_oauth.imap_login(imap, self.email)
        else:
            imap.login(self.email, self.password)

    def __repr__(self):  # never print the password
        return f"Account({self.email}, {self.provider}, {self.backend}, cap={self.cap})"


def _ms_connected(email):
    try:
        import ms_oauth
        return ms_oauth.connected(email)
    except Exception:
        return False


def _passwords():
    """{email(lower): app password} from SENDER_ACCOUNTS (JSON object) + GMAIL_USER."""
    out = {}
    raw = os.environ.get("SENDER_ACCOUNTS", "").strip()
    if raw:
        try:
            data = json.loads(raw)
        except ValueError:
            sys.exit("SENDER_ACCOUNTS is not valid JSON: expected {\"email\": \"app password\"}")
        if not isinstance(data, dict):
            sys.exit("SENDER_ACCOUNTS must be a JSON object: {\"email\": \"app password\"}")
        out = {str(k).strip().lower(): str(v).replace(" ", "") for k, v in data.items() if v}
    user, password = os.environ.get("GMAIL_USER", "").strip(), os.environ.get("GMAIL_APP_PASSWORD", "")
    if user and password:
        out.setdefault(user.lower(), password)
    return out


def load_accounts(*, record=False):
    """(senders, mailboxes): accounts that may send now, and every mailbox we can read.

    With no rows in sender_accounts this is the single legacy GMAIL_USER account with no
    cap. Otherwise each configured account sends up to its daily_cap per rolling 24h if
    its provider is supported and SENDER_ACCOUNTS has its app password."""
    passwords = _passwords()
    legacy = os.environ.get("GMAIL_USER", "").strip()
    configured = pipeline.sender_accounts()
    if not configured:
        if not legacy:
            return [], []
        acct = Account(legacy, passwords.get(legacy.lower(), ""))
        return [acct], [acct] if acct.ready else []
    senders, mailboxes, seen = [], [], set()
    for row in configured:
        email = row["email"].strip()
        acct = Account(email, passwords.get(email.lower(), ""), row["provider"],
                       row["daily_cap"], row.get("display_name"))
        seen.add(email.lower())
        if acct.oauth:
            acct.password = "oauth" if _ms_connected(email) else ""
        if acct.ready and (acct.gmail or acct.imap):
            mailboxes.append(acct)
        problem = _account_problem(acct)
        if problem:
            if record:
                pipeline.set_sender_status(email, problem)
            continue
        if not acct.cap:
            # Paused (daily cap 0): not a sign-in problem, so the last sign-in result is kept.
            # Overwriting it made the dashboard ask to connect a Microsoft mailbox again
            # after every send run, although its sign-in was still valid.
            continue
        senders.append(acct)
    # The legacy inbox still receives replies to mails sent before rotation.
    if legacy and legacy.lower() not in seen and passwords.get(legacy.lower()):
        mailboxes.append(Account(legacy, passwords[legacy.lower()]))
    return senders, mailboxes


def _account_problem(acct):
    """Why the account cannot be used on its configured backend, or ''."""
    if acct.gmail:
        if not gmail_api.workspace(acct.email):
            return "gmail_api backend set for a non-Workspace mailbox"
        return "" if gmail_api.key_file() else "gmail_api: GOOGLE_SA_KEY_FILE not set"
    return ("unknown provider" if acct.smtp is None
            else "Microsoft not connected yet" if acct.oauth and not acct.password
            else "no app password in SENDER_ACCOUNTS" if not acct.password else "")


def _pick_sender(senders, counts):
    """The account with the most room left in its rolling 24h cap (ties: the one that sent
    least, so mail spreads across accounts), or None when every account is full."""
    best, best_key = None, None
    for acct in senders:
        sent = counts.get(acct.email, 0)
        room = float("inf") if acct.cap is None else acct.cap - sent
        if room <= 0:
            continue
        key = (room, -sent)
        if best_key is None or key > best_key:
            best, best_key = acct, key
    return best


# -- env -------------------------------------------------------------------
def _load_env():
    """Read KEY=VALUE lines from the repo-root .env into the environment."""
    path = os.path.join(ROOT, ".env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


# -- mail loading ----------------------------------------------------------
def _folder_for(appid):
    suffix = f"_{appid}"
    for entry in os.listdir(MEDIA_DIR) if os.path.isdir(MEDIA_DIR) else []:
        full = os.path.join(MEDIA_DIR, entry)
        if entry.endswith(suffix) and os.path.isdir(full):
            return full
    return None


def _delete_media(appid):
    """Remove a lead's media (mail + screenshots + json) after a send. The DB row stays
    (it tracks Sent status + sent_at). Cloud: purge from R2; local: rmtree the folder.
    Returns True if something was removed."""
    if _CLOUD:
        return bool(media_store.delete_lead_media(appid))
    folder = _folder_for(appid)
    if folder:
        shutil.rmtree(folder, ignore_errors=True)
        return True
    return False


def _split_subject(text):
    """First 'Subject: ...' line -> (subject, body). Falls back gracefully."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        if line.strip().lower().startswith("subject"):
            subject = line.split(":", 1)[1].strip() if ":" in line else ""
            body = "\n".join(lines[i + 1:]).strip()
            return (subject or "Hello"), body
        break                                   # first real line isn't a subject
    return "Hello", text.strip()


def _load_mail(appid):
    """(subject, body, path) for a lead, using its approved template, else the
    first variant. Returns (None, None, None) if no mail file exists.

    Cloud: the chosen draft already lives in the lead's R2 manifest ('mail'), written at
    sync time — no local folder to read, so pull it from there."""
    if _CLOUD:
        index = media_store.fetch_index(strict=True)
        if not isinstance(index, dict):
            raise media_store.MediaStoreError("R2 index is not an object")
        folder = index.get(str(appid))
        man = media_store.fetch_manifest(folder, strict=True) if folder else None
        if man is not None and not isinstance(man, dict):
            raise media_store.MediaStoreError(f"R2 manifest for {appid} is not an object")
        text = (man or {}).get("mail")
        if text is not None and not isinstance(text, str):
            raise media_store.MediaStoreError(f"R2 draft for {appid} is not text")
        if not text:
            return None, None, None
        subject, body = _split_subject(text)
        return subject, body, f"R2:{folder}"
    folder = _folder_for(appid)
    if not folder:
        return None, None, None
    tpl = pipeline.get_mail_template(appid)
    path = os.path.join(folder, f"mail_{appid}_{tpl}.txt") if tpl else None
    if tpl and not os.path.exists(path):
        return None, None, None
    if not path or not os.path.exists(path):
        hits = sorted(glob.glob(os.path.join(folder, f"mail_{appid}_*.txt")))
        path = hits[0] if hits else None
    if not path:
        return None, None, None
    with open(path, encoding="utf-8") as f:
        subject, body = _split_subject(f.read())
    return subject, body, path


# -- sending ---------------------------------------------------------------
class MailNotSubmittedError(RuntimeError):
    """A failure before submitting DATA, so retry cannot duplicate a delivery."""


def _send(user, password, to, subject, body, *, message_id=None, smtp=None, name=None, login=None,
          cc=None):
    s = None
    try:
        msg = gmail_api.build_message(user, to, subject, body, name=name or SENDER_NAME,
                                      message_id=message_id, cc=cc)
        host, port = smtp or (SMTP_HOST, SMTP_PORT)
        s = smtplib.SMTP(host, port, timeout=30)
        s.starttls(context=ssl.create_default_context())
        if login is not None:
            login(s)
        else:
            s.login(user, password)
    except BaseException as exc:
        if s is not None:
            with suppress(Exception):
                s.close()
        raise MailNotSubmittedError(str(exc)) from exc
    try:
        refused = s.send_message(msg)
        if refused:
            raise smtplib.SMTPRecipientsRefused(refused)
    finally:
        # DATA's reply determines delivery. A failed QUIT must not mask that reply.
        try:
            s.quit()
        except Exception:
            with suppress(Exception):
                s.close()


def _send_gmail(account, to, subject, body, *, message_id, cc=None):
    """Same message as _send, through users.messages.send as the impersonated mailbox."""
    msg = gmail_api.build_message(account.email, to, subject, body, name=account.name,
                                  message_id=message_id, cc=cc)
    try:
        return gmail_api.send(account.email, msg)
    except (gmail_api.GmailAuthError, gmail_api.GmailNotSent) as exc:
        raise MailNotSubmittedError(str(exc)) from exc


def _persist_delivery(operation, *args, **kwargs):
    """Only ownership-guarded resets and idempotent Sent completion use this retry."""
    for attempt in range(4):
        try:
            operation(*args, **kwargs)
            return True
        except Exception as exc:
            if not pipeline.retryable_db_error(exc) or attempt == 3:
                print(f"WARN {args[0]}: delivery state write failed: {exc}")
                return False
            pipeline.reconnect()
            time.sleep(2 ** attempt)


def _deliver(appid, to, subject, body, raw_email, account, deadline):
    user, password = account.email, account.password
    extra = {} if (account.smtp in (None, (SMTP_HOST, SMTP_PORT)) and account.name == SENDER_NAME) \
        else dict(smtp=account.smtp, name=account.name)
    if account.oauth:
        extra["login"] = account.smtp_login
    token = uuid.uuid4().hex
    message_id = make_msgid(idstring=f"sre.{appid}", domain=user.rsplit("@", 1)[-1])
    for attempt in range(len(SMTP_RETRY_DELAYS) + 1):
        if time.monotonic() + 120 >= deadline:
            print(f"DEFER {appid}: runner time budget reached. Left Scheduled.")
            return "deferred"
        if not pipeline.claim_mail(appid, token=token, message_id=message_id,
                                   expected_email=raw_email, sender=user):
            print(f"SKIP {appid}: state or recipient changed before the send claim")
            return "skipped"
        try:
            if account.gmail:
                result = _send_gmail(account, to, subject, body, message_id=message_id)
                real_id = (result or {}).get("messageId")
                if real_id and real_id != message_id:   # Gmail replaced ours: keep the real one
                    _persist_delivery(pipeline.set_attempt_message_id, appid, real_id, token=token)
            else:
                _send(user, password, to, subject, body, message_id=message_id, **extra)
        except (MailNotSubmittedError, smtplib.SMTPResponseException,
                smtplib.SMTPRecipientsRefused, smtplib.SMTPNotSupportedError,
                ValueError, TypeError, UnicodeError) as exc:
            cause = exc.__cause__ if isinstance(exc, MailNotSubmittedError) else exc
            if isinstance(cause, (KeyboardInterrupt, SystemExit)):
                _persist_delivery(pipeline.reset_sending, appid, "Scheduled", token=token)
                raise KeyboardInterrupt from cause
            codes = ([code for code, _ in cause.recipients.values()]
                     if isinstance(cause, smtplib.SMTPRecipientsRefused)
                     else [getattr(cause, "smtp_code", 0)])
            setup_failure = isinstance(exc, MailNotSubmittedError)
            draft_failure = isinstance(cause, (ValueError, TypeError, UnicodeError))
            account_failure = isinstance(cause, (
                smtplib.SMTPAuthenticationError, smtplib.SMTPHeloError,
                smtplib.SMTPSenderRefused, gmail_api.GmailAuthError)) or (
                    setup_failure and isinstance(cause, smtplib.SMTPNotSupportedError))
            temporary = any(400 <= code < 500 for code in codes) or (
                setup_failure and not draft_failure and not account_failure)
            target = "Scheduled" if temporary or account_failure else "Drafted"
            if not _persist_delivery(pipeline.reset_sending, appid, target, token=token):
                print(f"UNRECORDED {appid}: SMTP did not accept the mail. Check its DB state.")
                return "uncertain"
            print(f"REJECTED {appid}: {user} [{account.backend}]: {cause}. Returned to {target}.")
            if account_failure:
                if account.failover(cause):
                    return _deliver(appid, to, subject, body, raw_email, account, deadline)
                return "halted"
            if not temporary:
                return "rejected"
            if attempt == len(SMTP_RETRY_DELAYS):
                return "deferred"
            delay = SMTP_RETRY_DELAYS[attempt]
            if time.monotonic() + delay + 120 >= deadline:
                return "deferred"
            print(f"RETRY {appid}: retrying known-unsent mail in {delay}s")
            time.sleep(delay)
        except BaseException as exc:
            print(f"UNCERTAIN {appid}: {user} [{account.backend}]: no acceptance/rejection could be "
                  f"established: {exc}. "
                  f"Left Sending, Message-ID {message_id}.")
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                return "interrupted"
            return "uncertain"
        else:
            if not _persist_delivery(pipeline.mark_sent, appid, token=token):
                print(f"ACCEPTED {appid}: SMTP accepted Message-ID {message_id}. "
                      "DB completion is unconfirmed. Do not resend.")
                return "accepted_unrecorded"
            try:
                _delete_media(appid)
            except Exception as exc:
                print(f"WARN {appid}: Sent recorded, but media cleanup failed: {exc}")
            print(f"  sent {appid} -> {to} from {user} | {subject!r}")
            return "sent"


def _reconcile_sending(mailboxes, legacy=None):
    """A positive exact Message-ID match in the sender's Sent folder is proof of Sent. A complete
    Sent search that still finds nothing RETRY_AFTER_MINUTES after the attempt proves it was never
    sent (back to Scheduled). Anything less stays in Sending for review."""
    pending = pipeline.mail_status_appids("Sending")
    if not pending:
        return 0
    remaining = set(pending)
    by_email = {m.email.lower(): m for m in mailboxes}
    if len(mailboxes) == 1:
        groups = {mailboxes[0].email.lower(): list(pending)}
    else:
        senders = pipeline.attempt_senders(pending)
        groups = {}
        for appid in pending:
            sender = (senders.get(appid) or legacy or "").lower()
            groups.setdefault(sender, []).append(appid)
    for sender, appids in groups.items():
        account = by_email.get(sender)
        if account is None:
            print(f"WARN: cannot check Sent for {', '.join(map(str, appids))}: "
                  f"no password for sending account {sender or '(unknown)'}")
            continue
        _reconcile_mailbox(account, appids, remaining)
    if remaining:
        print("WARN: unresolved Sending rows require review: " +
              ", ".join(map(str, sorted(remaining))) + ". Other Scheduled mails can proceed.")
    return len(remaining)


# A mail still missing from its sender's Sent folder this long after the attempt started was
# never sent (Gmail and Outlook file every accepted mail in Sent at once), so it goes out again.
RETRY_AFTER_MINUTES = 60


def _epoch(started):
    return datetime.strptime(str(started)[:19], "%Y-%m-%d %H:%M:%S").replace(
        tzinfo=timezone.utc).timestamp()


def _gmail_control_ok(account):
    """True when a mail this mailbox is known to have sent shows up in its Sent search, so an
    empty search for another mail can be trusted. No known mail or no hit: False."""
    control = pipeline.sent_control(account.email)
    if not control:
        return False
    to, message_id, started = control
    return bool(gmail_api.find_message_id(account.email, message_id)
                or gmail_api.find_sent(account.email, to, _epoch(started) - 60))


def _imap_control_ok(imap, account):
    """IMAP twin of _gmail_control_ok, on an open Sent folder."""
    control = pipeline.sent_control(account.email)
    if not control:
        return False
    to, message_id, started = control
    typ, data = imap.search(None, "TO", f'"{to}"', "SINCE", _imap_since(started))
    numbers = data[0].split() if typ == "OK" and data and data[0] else []
    return bool(numbers) and _has_message_id(imap, numbers, message_id)


def _retry_if_unsent(appid, token, started, account, remaining, now=None):
    """Called only after a complete Sent search found nothing and the same search found a
    mail this mailbox is known to have sent. Old enough: back to Scheduled."""
    try:
        then = datetime.strptime(started[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return
    age = ((now or datetime.now(timezone.utc)) - then).total_seconds() / 60
    if age < RETRY_AFTER_MINUTES:
        return
    if _persist_delivery(pipeline.reset_sending, appid, "Scheduled", token=token):
        remaining.discard(appid)
        print(f"RETRY {appid}: not in {account.email} Sent {int(age)} min after the attempt, "
              "so it was never sent. Back to Scheduled.")


def _reconcile_gmail(account, pending, remaining):
    """Gmail API: Gmail replaces our Message-ID, so the proof is a mail in Sent to the game's
    address since the claim started (one outreach mail per game), or an exact Message-ID hit."""
    recipients = dict(pipeline.mail_status_emails("Sending"))
    for appid in pending:
        stored = pipeline.get_send_attempt(appid)
        if not stored:
            continue
        token, message_id = stored[0], stored[1]
        to, started = _recipient(recipients.get(appid)), pipeline.attempt_started_at(appid)
        since = (datetime.strptime(started, "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc).timestamp() - 60) if started else None
        if ((message_id and gmail_api.find_message_id(account.email, message_id)) or
                (to and since and gmail_api.find_sent(account.email, to, since))):
            if _persist_delivery(pipeline.mark_sent, appid, token=token):
                remaining.discard(appid)
                print(f"RECOVERED {appid}: found its exact Message-ID in {account.email} [gmail_api]")
                try:
                    _delete_media(appid)
                except Exception as exc:
                    print(f"WARN {appid}: recovered Sent, but media cleanup failed: {exc}")
        elif to and since and _gmail_control_ok(account):
            _retry_if_unsent(appid, token, started, account, remaining)


def _open_sent(account):
    """Log in to the account's IMAP and select its Sent folder read-only. Caller logs out."""
    imap = imaplib.IMAP4_SSL(account.imap or IMAP_HOST, timeout=30)
    try:
        account.imap_login(imap)
        typ, folders = imap.list()
        if typ != "OK":
            raise RuntimeError("cannot list Gmail mailboxes")
        sent_folder = '"[Gmail]/Sent Mail"'
        for folder in folders or []:
            match = re.match(rb'\([^)]*\\Sent\b[^)]*\)\s+(?:"[^"]*"|NIL)\s+(.+)',
                             folder or b"", re.IGNORECASE)
            if match:
                sent_folder = match.group(1).decode("ascii")
                break
        if imap.select(sent_folder, readonly=True)[0] != "OK":
            raise RuntimeError("cannot open Gmail Sent")
    except BaseException:
        with suppress(Exception):
            imap.logout()
        raise
    return imap


def _imap_since(started_at):
    """IMAP SINCE date (a day early, so time zones never cut off the right message)."""
    started = datetime.strptime(started_at[:19], "%Y-%m-%d %H:%M:%S")
    return (started - timedelta(days=1)).strftime("%d-%b-%Y")


def _has_message_id(imap, numbers, message_id):
    """True when one of these messages carries exactly this Message-ID header."""
    for number in numbers:
        typ, parts = imap.fetch(number, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
        if typ != "OK":
            continue
        for item in parts or []:
            if isinstance(item, tuple) and isinstance(item[1], bytes):
                header = BytesParser(policy=policy.default).parsebytes(item[1])
                if str(header.get("Message-ID") or "").strip() == message_id:
                    return True
    return False


def _reconcile_mailbox(account, pending, remaining):
    if account.gmail:
        try:
            _reconcile_gmail(account, pending, remaining)
        except Exception as exc:
            print(f"WARN: Sent reconciliation failed for {account.email} [gmail_api]: {exc}")
        return
    imap = None
    try:
        imap = _open_sent(account)
        recipients = dict(pipeline.mail_status_emails("Sending"))
        for appid in pending:
            stored = pipeline.get_send_attempt(appid)
            to, started = _recipient(recipients.get(appid)), pipeline.attempt_started_at(appid)
            if not stored or not stored[1] or not to or not started:
                continue
            token, message_id = stored[0], stored[1]
            # Outlook's IMAP ignores HEADER searches, so find candidates by recipient and
            # date, then require the exact Message-ID header.
            typ, data = imap.search(None, "TO", f'"{to}"', "SINCE", _imap_since(started))
            if typ != "OK":
                continue
            numbers = data[0].split() if data and data[0] else []
            if numbers and _has_message_id(imap, numbers, message_id):
                if _persist_delivery(pipeline.mark_sent, appid, token=token):
                    remaining.discard(appid)
                    print(f"RECOVERED {appid}: found its exact Message-ID in {account.email} Sent")
                    try:
                        _delete_media(appid)
                    except Exception as exc:
                        print(f"WARN {appid}: recovered Sent, but media cleanup failed: {exc}")
            elif _imap_control_ok(imap, account):
                _retry_if_unsent(appid, token, started, account, remaining)
    except Exception as exc:
        print(f"WARN: Sent reconciliation failed for {account.email} [{account.backend}]: {exc}")
    finally:
        if imap is not None:
            try:
                imap.logout()
            except Exception:
                pass


def _recipient(raw):
    """First stored address, normalized; empty means it is not deliverable."""
    return pipeline.normalize_email(raw)


def _summary(stats, unprocessed, error):
    text = "done: " + json.dumps({**stats, "unprocessed": unprocessed, "error": error})
    print(text, flush=True)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        try:
            with open(path, "a", encoding="utf-8") as output:
                output.write("### Send results\n\n| Outcome | Count |\n| --- | ---: |\n")
                for name, count in {**stats, "unprocessed": unprocessed}.items():
                    output.write(f"| {name} | {count} |\n")
                if error:
                    output.write(f"\nStopped: {error}\n")
        except OSError as exc:
            print(f"WARN: could not write the Actions summary: {exc}")


def _scan_bounces(user, password, account=None):
    """Act on new bounce notices (nightly reply check); a failure never blocks the reply scan.
    Returns True when the mailbox was scanned."""
    import bounces
    backend = account.backend if account is not None else gmail_api.APP_PASSWORD
    for attempt in range(2):
        try:
            stats = (bounces.process(user, password)
                     if account is None or not (account.oauth or account.gmail)
                     else bounces.process(user, password, account=account))
            print(f"bounces ({user}): " + json.dumps(stats))
            return True
        except Exception as exc:
            with suppress(Exception):   # a dropped database connection is reset either way
                pipeline.reconnect()
            if attempt == 0 and pipeline.retryable_db_error(exc):
                # Safe to rerun: each bounce is recorded once (mail_bounce_log).
                print(f"RETRY bounce scan for {user} [{backend}]: {exc}")
                time.sleep(5)
                continue
            print(f"WARN: bounce scan failed for {user} [{backend}]: {exc}")
            return False


def main(dry_run=False, limit=None):
    _load_env()
    legacy = os.environ.get("GMAIL_USER", "").strip()
    senders, mailboxes = load_accounts(record=not dry_run)
    if not senders:
        sys.exit("No sending account is ready. Set GMAIL_USER, or add rows to sender_accounts "
                 "with a daily_cap and their app passwords in SENDER_ACCOUNTS.")
    if not dry_run and not all(a.ready for a in senders):
        sys.exit("GMAIL_APP_PASSWORD not set. Add it to the repo-root .env "
                 "(see this file's header). Or use --dry-run.")
    print("sending accounts: " + ", ".join(
        f"{a.email} (cap {'none' if a.cap is None else a.cap}/24h)" for a in senders))
    if limit is not None and (not isinstance(limit, int) or limit < 0):
        raise ValueError("limit must be a nonnegative integer")
    budget = float(os.environ.get("SEND_TIME_BUDGET_SECONDS", "0"))
    if budget < 0 or not math.isfinite(budget):
        raise ValueError("SEND_TIME_BUDGET_SECONDS must be finite and nonnegative")
    deadline = time.monotonic() + budget if budget else float("inf")
    uncertain = 0 if dry_run else _reconcile_sending(mailboxes, legacy)

    scheduled = pipeline.mail_status_emails("Scheduled")
    valid = []
    invalid = []
    for appid, raw in scheduled:
        to = _recipient(raw)
        if to:
            valid.append((appid, to, raw))
            continue
        invalid.append((appid, raw))
    for appid, raw in invalid:
        state = pipeline.email_state(raw).upper()
        print(f"  {state} {appid}: {raw!r} -> removed from outreach")
        if not dry_run:
            pipeline.quarantine_unusable(appid)
            if state == "INVALID":
                try:
                    _delete_media(appid)
                except Exception as e:
                    print(f"  WARN {appid}: quarantined, but media cleanup failed: {e}")
    room = limit
    sending = len(valid) if room is None else min(len(valid), room)
    malformed = sum(pipeline.email_state(raw) == "invalid" for _, raw in invalid)
    stats = dict(sent=0, accepted_unrecorded=0, deferred=0, invalid=malformed,
                 missing_email=len(invalid) - malformed,
                 rejected=0, uncertain=uncertain, skipped=0, duplicate=0)
    print(f"scheduled: {len(scheduled)} ({len(valid)} syntactically valid) | "
          f"sending up to: {sending}{' (DRY RUN)' if dry_run else ''}")
    if not valid or room == 0:
        if scheduled and room == 0 and limit is not None:
            print("per-run limit reached.")
        _summary(stats, len(valid), "")
        return int(bool(uncertain))

    processed, attempted, error = 0, False, ""
    confirmed = set()
    try:
        for appid, to, raw in valid:
            if room is not None and stats["sent"] + stats["accepted_unrecorded"] >= room:
                break
            if time.monotonic() + 120 >= deadline:
                print("Runner time budget reached. Unprocessed mails stay Scheduled.")
                break
            processed += 1
            # One mail per address: a developer with several games gets one mail, not one
            # per game. Checked right before sending, so a mail sent earlier in this same
            # run counts too.
            try:
                previous = pipeline.previous_mail_to(to, appid=appid)
            except Exception as exc:
                # Unchecked means unsent: never mail on a failed duplicate check.
                print(f"DEFER {appid}: could not check earlier mails to {to}: {exc}. Left Scheduled.")
                stats["deferred"] += 1
                continue
            if previous:
                print(f"SKIP {appid}: {to} was already mailed ({previous}) -> back to Triaged, not sent")
                if not dry_run:
                    pipeline.hold_duplicate(appid, expected_email=raw, previous=previous,
                                            from_statuses=("Scheduled",))
                stats["duplicate"] += 1
                continue
            if not dry_run:
                faulthandler.dump_traceback_later(MAIL_WATCHDOG_SECONDS, exit=True)
            try:
                subject, body, path = _load_mail(appid)
            except media_store.MediaStoreError as exc:
                print(f"DEFER {appid}: draft storage unavailable: {exc}")
                stats["deferred"] += 1
                continue
            if not isinstance(body, str) or not body.strip():
                print(f"SKIP {appid}: missing or empty draft -> back to Accepted for drafting")
                if not dry_run:
                    if not pipeline.requeue_missing_draft(appid):
                        stats["skipped"] += 1
                        continue
                stats["rejected"] += 1
                continue
            if dry_run:
                print(f"  [dry] {appid} -> {to} | {subject!r} | {os.path.basename(path)}")
                stats["sent"] += 1
                continue
            # No mailbox check here: addresses are verified once, when the game is accepted
            # (verify.yml). A dead address found later is caught by the nightly bounce scan.
            account = _pick_sender(senders, pipeline.sent_last_24h())
            if account is None:
                print("All sending accounts reached their 24h caps. "
                      "Remaining mails stay Scheduled for the next Send.")
                processed -= 1
                break
            if attempted:
                gap = random.randint(MIN_GAP, MAX_GAP)
                if time.monotonic() + gap + 120 >= deadline:
                    stats["deferred"] += 1
                    break
                print(f"    waiting {gap}s before next…")
                time.sleep(gap)
            attempted = True
            outcome = _deliver(appid, to, subject, body, raw, account, deadline)
            if outcome == "interrupted":
                stats["uncertain"] += 1
                error = "interrupted during submission. Review its Sending row."
                break
            if outcome == "halted":
                stats["deferred"] += 1
                with suppress(Exception):
                    pipeline.set_sender_status(account.email, "login or sender rejected by SMTP")
                senders = [a for a in senders if a is not account]
                if not senders:
                    error = "SMTP account/setup error. Remaining mails stay Scheduled."
                    break
                print(f"Dropped {account.email} for this run; continuing with the other accounts.")
                continue
            if outcome == "sent" and account.email not in confirmed:
                confirmed.add(account.email)
                with suppress(Exception):
                    pipeline.set_sender_status(account.email, "ok")
            stats[outcome] += 1
    except KeyboardInterrupt:
        error = "interrupted. Review any Sending rows before resolving them."
        print(f"STOP: {error}")
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        print(f"STOP: {error}. No further sends attempted.")
        traceback.print_exc()
    finally:
        faulthandler.cancel_dump_traceback_later()
        _summary(stats, len(valid) - processed, error)
    return int(bool(error or stats["uncertain"] or stats["accepted_unrecorded"]))


def purge_sent():
    """Sync: for every already-sent lead, remove its media folder and its
    newly_added row (the scrape_tracker row is kept)."""
    sent = pipeline.mail_status_appids("Sent")
    removed = 0
    for appid in sent:
        if _delete_media(appid):
            removed += 1
        pipeline.delete_newly_added(appid)
    print(f"purged {len(sent)} sent lead(s): {removed} media folder(s) removed, "
          f"newly_added rows dropped (scrape_tracker kept)")


# Senders that are never a studio's reply: delivery reports and Exchange system mail.
_SYSTEM_SENDER = re.compile(r"^(mailer-daemon|postmaster|microsoftexchange[0-9a-f]*)@", re.I)


def _sender_address(message):
    """The single From address, or None. Tolerates header defects (e.g. QQ Mail's encoded-word
    inside a quoted display name) as long as exactly one real address can be read."""
    values = message.get_all("From", [])
    if len(values) != 1:
        return None
    try:
        addresses = [a.addr_spec for a in values[0].addresses]
    except (AttributeError, TypeError, IndexError):
        addresses = []
    if not addresses:   # unparsable by the modern parser: fall back to the lenient one
        addresses = [addr for _name, addr in getaddresses([str(values[0])]) if addr]
    if len(addresses) != 1 or "@" not in addresses[0]:
        return None
    return addresses[0].strip().casefold()


# Subject prefixes mail clients put on a reply (English, German, Nordic, Dutch, Polish,
# Portuguese, Spanish, Turkish, Chinese, Japanese).
_REPLY_SUBJECT = re.compile(r"^\s*(re|aw|sv|vs|antw|odp|res|rv|ynt|回复|回覆|答复|答覆|返信)\s*[:：]", re.I)
_BULK_PRECEDENCE = {"bulk", "junk", "list", "auto_reply"}


def _unthreaded_reply(message, sender, addr, received, started_at, other_sends):
    """A reply whose mail client left out In-Reply-To and References (some webmail and help-desk
    systems do, e.g. Kakao/Hanmail), so nothing names our Message-ID. It counts only when every
    one of these holds, so it cannot be confused with unrelated mail:
      - it comes from exactly the address we wrote to;
      - its subject is a reply ("Re:", "RE:", "AW:", ...);
      - it is not an automatic message (Auto-Submitted, bulk/list Precedence);
      - this send is the most recent mail we sent to that address before it arrived, so a
        studio we wrote to about two games gets the reply on the later one only."""
    if not addr or sender != addr.strip().casefold():
        return False
    if not _REPLY_SUBJECT.match(str(message.get("Subject") or "")):
        return False
    if str(message.get("Auto-Submitted") or "no").strip().lower() != "no":
        return False
    if str(message.get("Precedence") or "").strip().lower() in _BULK_PRECEDENCE:
        return False
    for other in other_sends:
        try:
            sent = datetime.fromisoformat(str(other)[:19]).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if datetime.fromisoformat(started_at).replace(tzinfo=timezone.utc) < sent <= received:
            return False
    return True


def _matches_reply(raw_headers, addr, message_id, started_at, own=(), other_sends=None):
    """A reply to our outreach mail: it names our Message-ID in In-Reply-To/References (our IDs
    are unique, so that proves the thread), is dated after this send attempt, and is not from
    our own mailbox or a delivery system. The sender may be any address: studios often answer
    from a personal or different address than the one we wrote to.

    other_sends (the start times of every mail we sent to `addr`) switches on one more case: a
    reply with no In-Reply-To/References at all, see _unthreaded_reply. Without it only the
    Message-ID rule applies."""
    try:
        message = BytesParser(policy=policy.default).parsebytes(raw_headers)
        sender = _sender_address(message)
        if not sender or _SYSTEM_SENDER.match(sender):
            return False
        if sender in {o.strip().casefold() for o in own if o}:
            return False
        if message.get_content_type() == "multipart/report":   # bounce / delivery report
            return False
        if len(message.get_all("Date", [])) != 1:
            return False
        received = parsedate_to_datetime(str(message["Date"]))
        if received.tzinfo is None:          # "-0000": time zone unknown, read as UTC
            received = received.replace(tzinfo=timezone.utc)
        started = datetime.fromisoformat(started_at).replace(tzinfo=timezone.utc)
        if received < started:
            return False
        references = " ".join(str(value) for name in ("In-Reply-To", "References")
                              for value in message.get_all(name, []))
        named = re.findall(r"<[^<>\s]+>", references)
        if message_id in named:
            return True
        if named or other_sends is None:     # it answers some other message, or the case is off
            return False
        return _unthreaded_reply(message, sender, addr, received, started_at, other_sends)
    except (ValueError, TypeError, AttributeError, IndexError, OverflowError):
        return False


def _sends_to(starts, addr):
    """Start times of every mail we sent to this address (for _unthreaded_reply)."""
    return starts.get((addr or "").strip().casefold(), ())


def review():
    """Nightly inbox scan of every sending mailbox: first bounce notices (dead addresses leave
    Sent, see bounces.py), then replies to retained outgoing Message-IDs (read-only)."""
    _load_env()
    legacy = os.environ.get("GMAIL_USER", "").strip()
    _senders, mailboxes = load_accounts()
    if not mailboxes:
        if not legacy:
            sys.exit("GMAIL_USER not set. Add it to the repo-root .env or GHA secret.")
        sys.exit("GMAIL_APP_PASSWORD not set. Add it to the repo-root .env "
                 "(see this file's header).")
    failed = []   # (mailbox, what) that could not be checked; the others still are
    for account in mailboxes:
        ok = (_scan_bounces(account.email, account.password, account)
              if account.oauth or account.gmail
              else _scan_bounces(account.email, account.password))
        if not ok and account.failover("bounce scan failed"):
            ok = _scan_bounces(account.email, account.password, account)
        if not ok:
            failed.append((account.email, "bounce scan"))
    by_email = {m.email.lower(): m for m in mailboxes}
    sent = pipeline.reply_evidence()
    starts = pipeline.send_starts()
    if not sent:
        print("no Sent leads with retained reply evidence to review.")
        _sync_replies(by_email, legacy, failed, starts)
        return _review_summary(failed)
    if len(mailboxes) == 1:
        groups = {mailboxes[0].email.lower(): sent}
    else:
        senders = pipeline.attempt_senders([row[0] for row in sent])
        groups = {}
        for row in sent:
            groups.setdefault((senders.get(row[0]) or legacy).lower(), []).append(row)
    replied = 0
    for sender, rows in groups.items():
        account = by_email.get(sender)
        if account is None:
            print(f"WARN: {len(rows)} sent lead(s) from {sender or '(unknown)'} not checked: "
                  "no password for that mailbox")
            continue
        try:
            try:
                replied += _review_mailbox(account, rows, starts)
            except Exception as exc:
                if not account.failover(exc):
                    raise
                replied += _review_mailbox(account, rows, starts)
        except Exception as exc:  # one unreachable inbox must not stop the others
            print(f"WARN: reply scan failed for {account.email} [{account.backend}] "
                  f"({len(rows)} lead(s) not checked): {exc}")
            failed.append((account.email, "reply scan"))
    print(f"reviewed {len(sent)} sent lead(s): {replied} replied -> marked 'Replied'.")
    _sync_replies(by_email, legacy, failed, starts)
    return _review_summary(failed)


def _sync_replies(by_email, legacy, failed, starts=None):
    """Store every reply to a Replied game (text, status, our mail) for the Replies view, and to
    every hand-sent direct outreach mail (pipeline.direct_threads, keyed by a negative id)."""
    import replies
    groups = {}
    for appid, raw_email, message_id, started_at, sender in (
            list(pipeline.replied_threads()) + list(pipeline.direct_threads())):
        groups.setdefault((sender or legacy or "").lower(), []).append(
            (appid, raw_email, message_id, started_at))
    stored = 0
    for sender, rows in groups.items():
        account = by_email.get(sender)
        if account is None:
            print(f"WARN: replies of {len(rows)} game(s) not stored: no access to {sender or '(unknown)'}")
            continue
        try:
            own = (account.email,)
            matches = lambda raw, addr, ref, started, own=own: _matches_reply(
                raw, addr, ref, started, own=own,
                other_sends=None if starts is None else _sends_to(starts, addr))
            stored += replies.sync_account(account, rows, matches=matches, since=_imap_since,
                                           recipient=_recipient, connect=_imap_connect)
        except Exception as exc:  # one unreachable inbox must not stop the others
            print(f"WARN: replies sync failed for {account.email} [{account.backend}]: {exc}")
            failed.append((account.email, "replies sync"))
    print(f"replies view: {stored} reply message(s) stored")


def _review_summary(failed):
    """Report mailboxes that could not be checked. Returns 1 if any, so the run shows red."""
    if not failed:
        return 0
    lines = [f"{email}: {what} failed" for email, what in failed]
    print("NOT CHECKED: " + "; ".join(lines))
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with suppress(OSError), open(path, "a", encoding="utf-8") as out:
            out.write("### Mailboxes not checked\n\n" + "".join(f"- {line}\n" for line in lines))
    return 1


IMAP_CONNECT_TRIES = 3
IMAP_RETRY_SECONDS = (5, 15)


def _imap_connect(host):
    """Open an IMAP SSL connection, retrying brief network failures (reset, TLS timeout)."""
    for attempt in range(IMAP_CONNECT_TRIES):
        try:
            return imaplib.IMAP4_SSL(host, timeout=30)
        except OSError:  # includes TimeoutError and connection resets
            if attempt == IMAP_CONNECT_TRIES - 1:
                raise
            time.sleep(IMAP_RETRY_SECONDS[min(attempt, len(IMAP_RETRY_SECONDS) - 1)])


def _review_gmail(account, sent, starts=None):
    """Gmail API: find the sent mail by Message-ID, then check every message in its thread
    with the same header rules as the IMAP scan (read-only)."""
    replied = 0
    for appid, raw_email, message_id, started_at in sent:
        addr = _recipient(raw_email)
        if not addr or not re.fullmatch(r'<[^<>\s"\\]+>', message_id):
            continue
        ours = gmail_api.find_message_id(account.email, message_id)
        if not ours:
            continue
        others = None if starts is None else _sends_to(starts, addr)
        if any(_matches_reply(headers, addr, message_id, started_at, own=(account.email,), other_sends=others)
               for headers in gmail_api.thread_headers(account.email, ours["threadId"])):
            pipeline.set_mail_status(appid, "Replied")
            replied += 1
            print(f"  REPLIED {appid} <- {addr} (to {account.email} [gmail_api])")
    return replied


def _review_mailbox(account, sent, starts=None):
    if account.gmail:
        return _review_gmail(account, sent, starts)
    import replies
    imap = _imap_connect(account.imap or IMAP_HOST)
    replied = 0
    try:
        account.imap_login(imap)
        rows = [(appid, _recipient(raw_email), message_id, started_at)
                for appid, raw_email, message_id, started_at in sent]
        rows = [r for r in rows if r[1] and r[3] and re.fullmatch(r'<[^<>\s"\\]+>', r[2])]
        if not rows:
            return 0
        # Read the headers of everything since the oldest send, in INBOX and Spam/Junk, once.
        # (Searching by sender misses replies from another address; Outlook ignores HEADER
        # searches.) _matches_reply then requires our Message-ID in In-Reply-To/References
        # (or, for a reply with no thread headers at all, the address we wrote to and a reply
        # subject), a later date, and a sender that is not this mailbox or a delivery system.
        folders = replies.reply_folders(imap)
        if imap.select(folders[0], readonly=True)[0] != "OK":
            raise RuntimeError(f"cannot open {folders[0]} of {account.email}")
        index = replies.header_index(imap, folders, replies.earliest([r[3] for r in rows], _imap_since))
        own = (account.email,)
        for appid, addr, message_id, started_at in rows:
            others = None if starts is None else _sends_to(starts, addr)
            hit = next((entry for entry in index
                        if _matches_reply(entry[2], addr, message_id, started_at, own=own,
                                          other_sends=others)), None)
            if hit:
                pipeline.set_mail_status(appid, "Replied")
                replied += 1
                sender = replies._sender(replies._header(hit[2]))[1] or "?"
                where = "" if hit[0] == "INBOX" else f", in {hit[0]}"
                print(f"  REPLIED {appid} <- {sender} (wrote to {addr}; to {account.email}{where})")
    finally:
        with suppress(Exception):
            imap.logout()
    return replied


def _check_login(acct):
    """Sign in on the account's configured backend without sending. Returns a status line."""
    if acct.oauth:
        acct.password = "oauth" if _ms_connected(acct.email) else ""
    if acct.gmail:
        status = _account_problem(acct)
        if not status:
            try:
                gmail_api.profile(acct.email)
                status = "ok (gmail_api profile checked)"
            except Exception as exc:
                status = f"gmail_api failed: {type(exc).__name__}: {str(exc)[:200]}"
    elif acct.smtp is None:
        status = "unknown provider"
    elif acct.oauth and not acct.password:
        status = "Microsoft not connected yet"
    elif not acct.password:
        status = "no app password in SENDER_ACCOUNTS"
    else:
        status = "ok (login checked)"
        try:
            smtp = smtplib.SMTP(*acct.smtp, timeout=30)
            try:
                smtp.starttls(context=ssl.create_default_context())
                acct.smtp_login(smtp)
            finally:
                with suppress(Exception):
                    smtp.quit()
            imap = imaplib.IMAP4_SSL(acct.imap, timeout=30)
            try:
                acct.imap_login(imap)
            finally:
                with suppress(Exception):
                    imap.logout()
        except Exception as exc:
            status = f"login failed: {type(exc).__name__}: {str(exc)[:120]}"
    return status


def check_mailbox(email):
    """Check one mailbox on its configured backend (mail_backends.json); writes nothing.
    Returns 0 when it signed in."""
    _load_env()
    email = email.strip().lower()
    row = next((r for r in pipeline.sender_accounts() if r["email"].lower() == email), {})
    acct = Account(email, _passwords().get(email, ""), row.get("provider", "google"))
    status = _check_login(acct)
    print(f"  {email} [{acct.backend}]: {status}")
    return 0 if status.startswith("ok") else 1


def mark_replies_read():
    """Apply the dashboard's Mark as read to the mailboxes (read flag), then clear the request."""
    import replies
    _load_env()
    _senders, mailboxes = load_accounts()
    by_email = {m.email.lower(): m for m in mailboxes}
    groups = {}
    for reply_id, mailbox, addr in pipeline.replies_to_mark_read():
        groups.setdefault((mailbox or "").lower(), []).append((reply_id, addr))
    failed = 0
    for mailbox, items in groups.items():
        account = by_email.get(mailbox)
        if account is None:
            print(f"WARN: cannot mark {len(items)} repl(ies) read: no access to {mailbox}")
            failed += 1
            continue
        try:
            for reply_id in replies.mark_read(account, items, connect=_imap_connect):
                pipeline.reply_marked_read(reply_id)
                print(f"  marked read in {account.email}: {reply_id}")
        except Exception as exc:
            print(f"WARN: mark read failed for {account.email} [{account.backend}]: {exc}")
            failed += 1
    return 1 if failed else 0


def check_accounts():
    """Log in to every configured account's SMTP and IMAP without sending anything, and
    record the result for the dashboard. Returns 1 if any account that should send failed."""
    _load_env()
    passwords = _passwords()
    configured = pipeline.sender_accounts()
    if not configured:
        sys.exit("No rows in sender_accounts to check.")
    failed = 0
    for row in configured:
        email = row["email"].strip()
        acct = Account(email, passwords.get(email.lower(), ""), row["provider"], row["daily_cap"])
        status = _check_login(acct)
        if acct.cap and not status.startswith("ok") and acct.ready:
            failed += 1
        pipeline.set_sender_status(email, status)
        print(f"  {email} [{acct.backend}] (cap {acct.cap}): {status}")
    return 1 if failed else 0


def _selftest():
    s, b = _split_subject("Subject : Hi there\n\nhey,\nbody line")
    assert s == "Hi there" and b == "hey,\nbody line", (s, b)
    s, b = _split_subject("no subject here\njust body")
    assert s == "Hello" and b.startswith("no subject"), (s, b)
    assert _recipient("hello@example.com, other@example.com") == "hello@example.com"
    assert not _recipient(None)
    assert not _recipient("")
    assert not _recipient("*")
    assert not _recipient("https://goodgamesnh.com/")
    assert not _recipient("nordvader email")
    assert not _recipient("cauchemargames.com")
    print("selftest ok")


def _campaign_send(code, started, *, dry_run=False, limit=None):
    """After the Steam send: research campaign mails use the room left in the account caps.
    Skipped when the Steam send ended with an error, so a broken run sends nothing more."""
    if code:
        print("Steam send did not end cleanly; campaign mails are left for the next run.")
        return code
    import campaign
    budget = float(os.environ.get("SEND_TIME_BUDGET_SECONDS", "0"))
    try:
        stats = campaign.send(dry_run=dry_run, limit=limit, wait_first=not dry_run, mailer=sys.modules[__name__],
                              deadline=started + budget if budget else float("inf"))
    except Exception as exc:
        print(f"STOP campaign send: {type(exc).__name__}: {exc}")
        traceback.print_exc()
        return 1
    campaign._summary("Send campaign mails", stats)
    return int(bool(stats["uncertain"] or stats["accepted_unrecorded"]))


def resolve_sending(appid, outcome):
    """Operator resolution for an SMTP result that could not be proven automatically."""
    if outcome == "sent":
        pipeline.mark_sent(appid)
    elif outcome == "retry":
        pipeline.reset_sending(appid, "Scheduled")
    else:
        sys.exit("resolution must be 'sent' or 'retry'")
    print(f"resolved {appid}: {'Sent' if outcome == 'sent' else 'Scheduled for retry'}")


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--selftest" in args:
        _selftest()
    elif "--resolve-sending" in args:
        i = args.index("--resolve-sending")
        if len(args) <= i + 2:
            sys.exit("usage: --resolve-sending APPID sent|retry")
        resolve_sending(int(args[i + 1]), args[i + 2].lower())
    elif "--review" in args:
        raise SystemExit(review())
    elif "--check-accounts" in args:
        raise SystemExit(check_accounts())
    elif "--mark-replies-read" in args:
        raise SystemExit(mark_replies_read())
    elif "--check-mailbox" in args:
        raise SystemExit(check_mailbox(args[args.index("--check-mailbox") + 1]))
    elif "--purge-sent" in args:
        purge_sent()
    else:
        lim = None
        if "--limit" in args:
            lim = int(args[args.index("--limit") + 1])
        started = time.monotonic()
        code = main(dry_run="--dry-run" in args, limit=lim)
        raise SystemExit(_campaign_send(code, started, dry_run="--dry-run" in args, limit=lim))
