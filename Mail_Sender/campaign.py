"""Research campaign outreach: studios found by research (table research_campaign), not Steam games.

A campaign lead moves through the same states as a game, kept on its own row:

    New -> Verifying -> Accepted -> Drafted -> Scheduled -> Sending -> Sent   (or Bounced)

  verify   Every address of a Verifying lead is checked (cache, own SMTP check, then the
           paid verifier), one by one. Addresses that fail are dropped; the lead goes on
           with the ones that passed. To = the first valid address in research order,
           Cc = at most one other valid address of an allowed type. A chosen address the
           checkers cannot settle gets a test mail first (address_probe.py) and the lead
           waits in Verifying. No valid address: the lead returns to New with email_issue
           set, or becomes Bounced when a test mail showed the address is dead.
  send     Runs after the Steam send in the same job, so Steam mails go first and campaign
           mails use the room left in the shared 24h account caps (both are counted in
           mail_send_log). Each sent mail is registered in direct_outreach, which is what
           the reply scan follows, so replies appear in the Replies view.
  bounces  A dead To address marks the lead Bounced. A dead Cc address is only noted.

    python Mail_Sender/campaign.py --verify
    python Mail_Sender/campaign.py --send [--dry-run] [--limit N]
    python Mail_Sender/campaign.py --resolve-sending STRATEGY ID sent|retry
"""
import faulthandler
import json
import math
import os
import random
import re
import smtplib
import sys
import time
import traceback
import uuid
from contextlib import closing, suppress
from datetime import datetime, timezone
from email.utils import make_msgid

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "Claude_Lead_Discovery_Engine"))
sys.path.insert(0, os.path.join(ROOT, "Leads_Reviewer"))
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)
import pipeline  # noqa: E402
import address_probe  # noqa: E402

# A Cc must be an address a pitch belongs in. Support inboxes open tickets, and a pitch
# to a legal or press address reads as a blast.
CC_TYPES = ("Company", "Personal/named", "Careers")

LEAD_SCHEMA = """CREATE TABLE IF NOT EXISTS research_campaign (
  strategy TEXT NOT NULL, id INTEGER NOT NULL, studio TEXT NOT NULL, best_email TEXT, email_type TEXT,
  emails_found INTEGER, website TEXT, what_they_make TEXT, platforms TEXT, state TEXT, registered TEXT,
  registered_date TEXT, steam_game TEXT, linkedin TEXT, founders TEXT, status TEXT, flags TEXT,
  details_key TEXT, details_url TEXT, PRIMARY KEY (strategy, id))"""
EMAIL_SCHEMA = """CREATE TABLE IF NOT EXISTS research_campaign_email (
  strategy TEXT NOT NULL, id INTEGER NOT NULL, position INTEGER NOT NULL, email TEXT NOT NULL,
  email_type TEXT, found_at TEXT, PRIMARY KEY (strategy, id, email))"""
# Columns added after the first import. Order here is the order they are added in.
LEAD_COLUMNS = (
    ("tracker_match", "TEXT"),          # this studio is already in the Steam tracker (why)
    ("mail_status", "TEXT NOT NULL DEFAULT 'New'"),
    ("to_email", "TEXT"), ("cc_email", "TEXT"),
    ("email_issue", "TEXT"),            # why the lead has no usable address, or which were dropped
    ("mail_subject", "TEXT"), ("mail_body", "TEXT"),
    ("sender", "TEXT"), ("message_id", "TEXT"), ("send_token", "TEXT"), ("send_started_at", "TEXT"),
    ("sent_at", "TEXT"),
    ("direct_id", "INTEGER"),           # direct_outreach.id of the sent mail (reply tracking)
    ("status_at", "TEXT"),
    # research before drafting (webapp/campaign-work.js)
    ("researched_at", "TEXT"), ("research_verdict", "TEXT"), ("research_note", "TEXT"),
    ("template_fits", "TEXT"), ("mail_template", "INTEGER"),
    ("reject_reason", "TEXT"),          # why the owner rejected the studio
    ("custom", "TEXT"),                 # JSON object: the campaign's own per-lead fields
)
# The campaign a lead belongs to, keyed by research_campaign.strategy (webapp/campaigns.js keeps
# the same schema). A strategy with no row here is an Active campaign named by campaign_label.
CAMPAIGNS_SCHEMA = """CREATE TABLE IF NOT EXISTS campaigns (
  strategy TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT, status TEXT NOT NULL DEFAULT 'Active',
  templates_key TEXT, brief TEXT, config TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT)"""
EMAIL_COLUMNS = (("verify_result", "TEXT"), ("verify_reason", "TEXT"), ("verified_at", "TEXT"))

LEAD_INDEXES = (
    ("research_campaign_status", "research_campaign(mail_status, strategy, id)"),
    ("research_campaign_to", "research_campaign(lower(trim(to_email)))"),
    ("research_campaign_cc", "research_campaign(lower(trim(cc_email)))"),
    ("research_campaign_email_address", "research_campaign_email(lower(trim(email)))"),
)

_ready = None   # the store whose schema was checked


def ensure_schema():
    global _ready
    store = (pipeline.TURSO_URL, pipeline.DB_PATH)
    if _ready == store:
        return
    pipeline._ensure()
    with closing(pipeline._rw()) as conn:
        conn.execute(LEAD_SCHEMA)
        conn.execute(EMAIL_SCHEMA)
        conn.execute(CAMPAIGNS_SCHEMA)
        for table, columns in (("research_campaign", LEAD_COLUMNS), ("research_campaign_email", EMAIL_COLUMNS)):
            have = {c[1] for c in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            for name, kind in columns:
                if name not in have:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
        # Every row a query scans is billed, and the send loop repeats these lookups for each mail.
        # A query uses the address indexes only if it is written with the same lower(trim(...)).
        have = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
        for name, on in LEAD_INDEXES:
            if name not in have:
                conn.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {on}")
        conn.commit()
    _ready = store


def campaign_label(strategy):
    """'strategy18' -> 'Strategy 18' (the campaign name shown in the Replies view)."""
    text = str(strategy)
    head = text.rstrip("0123456789")
    return f"{head.capitalize()} {text[len(head):]}".strip() if head != text else text


def campaign_name(conn, strategy):
    """The campaign's own name when it has one, else campaign_label."""
    row = conn.execute("SELECT name FROM campaigns WHERE strategy=?", (strategy,)).fetchone()
    return (row[0] or "").strip() if row and (row[0] or "").strip() else campaign_label(strategy)


# -- verification ---------------------------------------------------------------
# Template and placeholder addresses that turn up when a site is scraped ("you@somewhere.com",
# "name@example.com"). A catch-all mail server says any of these "exists", so the verifier
# passes them; they are dropped before verification and never picked as To or Cc.
_PLACEHOLDER_LOCAL = re.compile(
    r"^(you|your|yours|yourname|your[._-]?name|your[._-]?email|youremail|name|first[._-]?name|"
    r"first[._-]?last|firstname[._-]?lastname|john[._-]?doe|jane[._-]?doe|johndoe|janedoe|"
    r"user|username|someone|somebody|email|example|test|sample|placeholder)$", re.I)
_PLACEHOLDER_DOMAIN = re.compile(
    r"(^|\.)(example\.(com|org|net|edu)|domain\.com|somewhere\.com|yourdomain\.[a-z]+|"
    r"yoursite\.[a-z]+|yourcompany\.[a-z]+|mysite\.[a-z]+|website\.com|company\.com|email\.tld|"
    r"sentry\.io|sentry\.wixpress\.com|wixpress\.com)$"
    r"|\.(example|test|invalid|localhost|local|png|jpe?g|gif|svg|webp|css|js)$", re.I)


def placeholder_email(email):
    """True for a template/placeholder or scraping-artifact address that must never be mailed."""
    addr = (email or "").strip()
    local, at, domain = addr.rpartition("@")
    if not at:
        return False
    return bool(_PLACEHOLDER_LOCAL.match(local) or _PLACEHOLDER_DOMAIN.search(domain))


def choose_recipients(addresses):
    """(to, cc) from [(email, type, result)] in research order. Only 'valid' addresses are
    used, never a placeholder. To is the first one. Cc is the first other one of an allowed
    type, or None."""
    valid = [(email, kind) for email, kind, result in addresses
             if result == "valid" and not placeholder_email(email)]
    if not valid:
        return None, None
    to = valid[0][0]
    cc = next((email for email, kind in valid[1:]
               if kind in CC_TYPES and email.casefold() != to.casefold()), None)
    return to, cc


def verifying_leads():
    ensure_schema()
    with closing(pipeline._ro()) as conn:
        return [(r[0], int(r[1]), r[2]) for r in conn.execute(
            "SELECT strategy, id, studio FROM research_campaign WHERE mail_status='Verifying' "
            "ORDER BY strategy, id").fetchall()]


def lead_addresses(strategy, lead_id):
    with closing(pipeline._ro()) as conn:
        return [(r[0], r[1]) for r in conn.execute(
            "SELECT email, email_type FROM research_campaign_email WHERE strategy=? AND id=? "
            "ORDER BY position", (strategy, int(lead_id))).fetchall()]


def _check(verifier, email, verify_one):
    """'valid' / 'invalid' / 'unknown' and the reason, for one address; 'untested' when only a
    test mail can tell, 'testing' while one is out."""
    if not pipeline.normalize_email(email):
        return "invalid", "not an email address"
    if placeholder_email(email):
        return "invalid", "placeholder address"
    test = address_probe.get(email)
    if test:
        return address_probe.verdict(test)
    result, _cached = verify_one(verifier, email)
    why = address_probe.reason_to_test(result) if address_probe.enabled() else None
    if why:
        return "untested", why
    verdict = str(result.get("result", "")).lower() if isinstance(result, dict) else ""
    reason = (result.get("reason", "") if isinstance(result, dict) else "") or ""
    return (verdict if verdict in ("valid", "invalid") else "unknown"), str(reason)[:200]


def _choose(checked):
    """(to, cc) from the checked addresses, where an address waiting for a test mail counts as
    usable. An address no checker could reach, then one whose mail server is not answering, is
    only taken when nothing better is left, and never as Cc."""
    def rank(result, why):
        if result == "valid" or (result == "untested" and why == "catch-all"):
            return 1
        if result == "testing":
            return 3 if why.startswith("test mail not delivered") else 1
        return 2 if result == "untested" else 0
    for level in (1, 2, 3):
        to, cc = choose_recipients([(e, k, "valid" if rank(r, w) == level else "no") for e, k, r, w in checked])
        if to:
            return to, cc if level == 1 else None
    return None, None


def verify_lead(strategy, lead_id, verifier, verify_one):
    """Check every address of one Verifying lead and move it on. Returns the outcome name."""
    checked = []
    for email, kind in lead_addresses(strategy, lead_id):
        result, reason = _check(verifier, email, verify_one)
        checked.append((email, kind, result, reason))
        print(f"  {strategy}:{lead_id} {email}: {result} ({reason})")
    to, cc = _choose(checked)
    state = {e: (r, why) for e, _k, r, why in checked}
    waiting = [e for e in (to, cc) if e and state[e][0] in ("untested", "testing")]
    if waiting:
        for email in waiting:
            if state[email][0] == "untested":
                address_probe.queue(email, state[email][1], f"{strategy}:{lead_id}")
        return "testing"
    dropped = [f"{e} ({r}: {why})" if why else f"{e} ({r})" for e, _k, r, why in checked
               if r not in ("valid", "untested", "testing")]
    if not to and checked and all(r == "invalid" for _e, _k, r, _w in checked) and any(
            why.startswith("test mail bounced") for _e, _k, _r, why in checked):
        status, outcome, issue = "Bounced", "bounced", ("No working address: " + "; ".join(dropped))[:500]
    elif to:
        status, outcome = "Accepted", "accepted"
        issue = ("Dropped: " + "; ".join(dropped))[:500] if dropped else None
    else:
        status = "New"
        outcome = "unverified" if any(r == "unknown" for _e, _k, r, _w in checked) else "no_mail"
        issue = (("Could not verify: " if outcome == "unverified" else "No working address: ")
                 + ("; ".join(dropped) or "no address on record"))[:500]
    with closing(pipeline._rw()) as conn:
        for email, _kind, result, reason in checked:
            if result in ("untested", "testing"):
                result, reason = "unknown", f"not needed, so not tested ({reason})"[:200]
            conn.execute("UPDATE research_campaign_email SET verify_result=?, verify_reason=?, "
                         "verified_at=CURRENT_TIMESTAMP WHERE strategy=? AND id=? AND email=?",
                         (result, reason, strategy, int(lead_id), email))
        moved = conn.execute(
            "UPDATE research_campaign SET mail_status=?, to_email=?, cc_email=?, email_issue=?, "
            "status_at=CURRENT_TIMESTAMP WHERE strategy=? AND id=? AND mail_status='Verifying' RETURNING id",
            (status, to, cc, issue, strategy, int(lead_id))).fetchone()
        conn.commit()
    return outcome if moved else "skipped"


def verify(verifier=None, verify_one=None):
    leads = verifying_leads()
    print(f"{len(leads)} campaign lead(s) waiting in Verifying")
    stats = dict(accepted=0, no_mail=0, unverified=0, testing=0, bounced=0, skipped=0, errors=0)
    if not leads:
        return stats
    if verify_one is None:
        import verify_accepted
        verify_one = verify_accepted._verify
    if verifier is None:
        from Email_Verifier import EmailVerifier
        verifier = EmailVerifier.from_env()
    budget = float(os.environ.get("VERIFY_TIME_BUDGET_SECONDS", "0") or 0)
    started, seen = time.monotonic(), set()
    while leads:
        for strategy, lead_id, studio in leads:
            if budget and time.monotonic() - started > budget:
                print("Run time budget reached; remaining leads stay Verifying for the next run.")
                return stats
            seen.add((strategy, lead_id))
            try:
                outcome = verify_lead(strategy, lead_id, verifier, verify_one)
            except Exception:
                traceback.print_exc()
                pipeline.reconnect()
                outcome = "errors"
            stats[outcome] += 1
            print(f"{outcome.upper()} {strategy}:{lead_id} {studio}")
        leads = [lead for lead in verifying_leads() if (lead[0], lead[1]) not in seen]
    return stats


# -- sending --------------------------------------------------------------------
def scheduled_leads():
    """Approved campaign mails, oldest approval first. Mails of a campaign that is not Active
    (Paused or Completed) stay Scheduled and are not returned."""
    ensure_schema()
    with closing(pipeline._ro()) as conn:
        return [dict(strategy=r[0], id=int(r[1]), studio=r[2], to=r[3], cc=r[4], subject=r[5], body=r[6])
                for r in conn.execute(
                    "SELECT strategy, id, studio, to_email, cc_email, mail_subject, mail_body "
                    "FROM research_campaign WHERE mail_status='Scheduled' "
                    "AND strategy NOT IN (SELECT strategy FROM campaigns WHERE status <> 'Active') "
                    "ORDER BY status_at, strategy, id").fetchall()]


def sending_now():
    """{sender: campaign mails it is sending right now} (counted against its cap)."""
    ensure_schema()
    with closing(pipeline._ro()) as conn:
        return {r[0]: int(r[1]) for r in conn.execute(
            "SELECT sender, count(*) FROM research_campaign WHERE mail_status='Sending' "
            "AND sender IS NOT NULL GROUP BY sender").fetchall()}


def sent_counts():
    """Mails per account in the last 24h, Steam and campaign together."""
    counts = dict(pipeline.sent_last_24h())
    for sender, n in sending_now().items():
        counts[sender] = counts.get(sender, 0) + n
    return counts


def claim(lead, *, token, message_id, sender):
    with closing(pipeline._rw()) as conn:
        row = conn.execute(
            "UPDATE research_campaign SET mail_status='Sending', send_token=?, message_id=?, sender=?, "
            "send_started_at=CURRENT_TIMESTAMP, status_at=CURRENT_TIMESTAMP "
            "WHERE strategy=? AND id=? AND mail_status='Scheduled' AND to_email=? "
            "AND coalesce(cc_email,'')=? AND mail_subject=? AND mail_body=? RETURNING id",
            (token, message_id, sender, lead["strategy"], lead["id"], lead["to"], lead["cc"] or "",
             lead["subject"], lead["body"])).fetchone()
        conn.commit()
    return row is not None


def release(lead, status, *, token=None):
    """A claim that was definitely not sent goes back to Scheduled or Drafted."""
    if status not in ("Scheduled", "Drafted"):
        raise ValueError("Sending can only be reset to Scheduled or Drafted")
    with closing(pipeline._rw()) as conn:
        conn.execute(
            "UPDATE research_campaign SET mail_status=?, send_token=NULL, sender=NULL, message_id=NULL, "
            "send_started_at=NULL, status_at=CURRENT_TIMESTAMP WHERE strategy=? AND id=? "
            "AND mail_status='Sending'" + (" AND send_token=?" if token else ""),
            (status, lead["strategy"], lead["id"]) + ((token,) if token else ()))
        conn.commit()


def set_message_id(lead, message_id, *, token):
    with closing(pipeline._rw()) as conn:
        conn.execute("UPDATE research_campaign SET message_id=? WHERE strategy=? AND id=? AND send_token=?",
                     (message_id, lead["strategy"], lead["id"], token))
        conn.commit()


def mark_sent(strategy, lead_id, *, token=None, note=None):
    """Sending -> Sent, in one transaction with its bookkeeping: the mail is registered in
    direct_outreach (reply tracking) and counted in mail_send_log (the account's 24h cap).
    Safe to repeat: a repeat finishes bookkeeping an interrupted earlier call left undone."""
    ensure_schema()
    fields = "studio, to_email, sender, message_id, mail_subject, sent_at, cc_email, direct_id"
    with closing(pipeline._rw()) as conn:
        row = conn.execute(
            "UPDATE research_campaign SET mail_status='Sent', sent_at=COALESCE(sent_at,CURRENT_TIMESTAMP), "
            "status_at=CURRENT_TIMESTAMP, email_issue=CASE WHEN ? IS NULL THEN email_issue "
            "WHEN email_issue IS NULL THEN ? ELSE email_issue || '; ' || ? END "
            "WHERE strategy=? AND id=? AND mail_status='Sending'"
            + (" AND send_token=?" if token else "") + f" RETURNING {fields}",
            (note, note, note, strategy, int(lead_id)) + ((token,) if token else ())).fetchone()
        if row is None:
            row = conn.execute(f"SELECT {fields}, mail_status FROM research_campaign WHERE strategy=? AND id=?",
                               (strategy, int(lead_id))).fetchone()
            if not row or row[-1] != "Sent":
                conn.rollback()
                raise RuntimeError(f"cannot mark {strategy}:{lead_id} Sent from {row[-1] if row else 'missing'}")
            if row[7] is not None:      # already Sent with its bookkeeping done
                conn.commit()
                return
        studio, to, sender, message_id, subject, sent_at, cc = row[:7]
        mid = (message_id or "").strip()
        if not (mid.startswith("<") and mid.endswith(">")):
            mid = f"<{mid.strip('<>')}>"
        conn.execute(
            "INSERT INTO direct_outreach (campaign, studio, email, mailbox, subject, message_id, sent_at, note) "
            "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(message_id) DO NOTHING",
            (campaign_name(conn, strategy), studio, to.strip().lower(), sender.strip().lower(), subject, mid,
             pipeline._utc_seconds(sent_at), f"cc {cc}" if cc else None))
        direct_id = int(conn.execute("SELECT id FROM direct_outreach WHERE message_id=?", (mid,)).fetchone()[0])
        conn.execute("UPDATE research_campaign SET direct_id=? WHERE strategy=? AND id=?",
                     (direct_id, strategy, int(lead_id)))
        # the conversation key (negative) stands in for the appid of a Steam mail
        if conn.execute("SELECT 1 FROM mail_send_log WHERE appid=?", (-direct_id,)).fetchone() is None:
            conn.execute("INSERT INTO mail_send_log (appid, sender) VALUES (?, ?)", (-direct_id, sender))
        conn.commit()


def _persist(operation, *args, **kwargs):
    for attempt in range(4):
        try:
            operation(*args, **kwargs)
            return True
        except Exception as exc:
            if not pipeline.retryable_db_error(exc) or attempt == 3:
                print(f"WARN campaign delivery state write failed: {exc}")
                return False
            pipeline.reconnect()
            time.sleep(2 ** attempt)


def deliver(lead, account, mailer):
    """Send one claimed-on-the-spot campaign mail. Returns an outcome name:
    sent / skipped / rejected / deferred / halted / uncertain / accepted_unrecorded."""
    name = f"{lead['strategy']}:{lead['id']}"
    token = uuid.uuid4().hex
    message_id = make_msgid(idstring=f"sre.c{lead['id']}", domain=account.email.rsplit("@", 1)[-1])
    if not claim(lead, token=token, message_id=message_id, sender=account.email):
        print(f"SKIP {name}: state or recipients changed before the send claim")
        return "skipped"
    try:
        if account.gmail:
            result = mailer._send_gmail(account, lead["to"], lead["subject"], lead["body"],
                                        message_id=message_id, cc=lead["cc"])
            real_id = (result or {}).get("messageId")
            if real_id and real_id != message_id:
                _persist(set_message_id, lead, real_id, token=token)
        else:
            extra = dict(smtp=account.smtp, name=account.name)
            if account.oauth:
                extra["login"] = account.smtp_login
            mailer._send(account.email, account.password, lead["to"], lead["subject"], lead["body"],
                         message_id=message_id, cc=lead["cc"], **extra)
    except (mailer.MailNotSubmittedError, smtplib.SMTPResponseException, smtplib.SMTPRecipientsRefused,
            smtplib.SMTPNotSupportedError, ValueError, TypeError, UnicodeError) as exc:
        cause = exc.__cause__ if isinstance(exc, mailer.MailNotSubmittedError) and exc.__cause__ else exc
        if isinstance(cause, (KeyboardInterrupt, SystemExit)):
            _persist(release, lead, "Scheduled", token=token)
            raise KeyboardInterrupt from cause
        if isinstance(cause, smtplib.SMTPRecipientsRefused):
            refused = {str(r).strip().strip("<>").casefold() for r in cause.recipients}
            wanted = {a.casefold() for a in (lead["to"], lead["cc"]) if a}
            if wanted - refused:
                # Some recipients were accepted, so the mail has gone out. Sending it again
                # would mail them twice: it is Sent, with the refused address noted.
                note = "Refused at send: " + ", ".join(sorted(wanted & refused))
                if not _persist(mark_sent, lead["strategy"], lead["id"], token=token, note=note):
                    print(f"ACCEPTED {name}: delivered to some recipients, Message-ID {message_id}. "
                          "Its Sent state is unconfirmed. Do not resend.")
                    return "accepted_unrecorded"
                print(f"  sent {name} {lead['studio']} from {account.email}, but {note}")
                return "sent"
        codes = ([code for code, _ in cause.recipients.values()]
                 if isinstance(cause, smtplib.SMTPRecipientsRefused) else [getattr(cause, "smtp_code", 0)])
        setup = isinstance(exc, mailer.MailNotSubmittedError)
        draft = isinstance(cause, (ValueError, TypeError, UnicodeError))
        account_failure = isinstance(cause, (
            smtplib.SMTPAuthenticationError, smtplib.SMTPHeloError, smtplib.SMTPSenderRefused,
            mailer.gmail_api.GmailAuthError)) or (setup and isinstance(cause, smtplib.SMTPNotSupportedError))
        temporary = any(400 <= code < 500 for code in codes) or (setup and not draft and not account_failure)
        target = "Scheduled" if temporary or account_failure else "Drafted"
        if not _persist(release, lead, target, token=token):
            print(f"UNRECORDED {name}: the mail was not accepted. Check its state.")
            return "uncertain"
        print(f"REJECTED {name}: {account.email} [{account.backend}]: {cause}. Returned to {target}.")
        return "halted" if account_failure else "deferred" if temporary else "rejected"
    except BaseException as exc:
        print(f"UNCERTAIN {name}: {account.email}: no acceptance or rejection could be established: "
              f"{exc}. Left Sending, Message-ID {message_id}.")
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        return "uncertain"
    if not _persist(mark_sent, lead["strategy"], lead["id"], token=token):
        print(f"ACCEPTED {name}: the mail was accepted with Message-ID {message_id}. "
              "Its Sent state is unconfirmed. Do not resend.")
        return "accepted_unrecorded"
    print(f"  sent {name} {lead['studio']} -> {lead['to']}"
          f"{' cc ' + lead['cc'] if lead['cc'] else ''} from {account.email} | {lead['subject']!r}")
    return "sent"


def _stuck_rows():
    with closing(pipeline._ro()) as conn:
        return conn.execute(
            "SELECT strategy, id, to_email, sender, message_id, send_token, send_started_at, mail_subject "
            "FROM research_campaign WHERE mail_status='Sending' ORDER BY strategy, id").fetchall()


# A mail still missing from its sender's Sent folder this long after the send started was
# never sent: Gmail (API and SMTP) and Outlook file every accepted mail in Sent at once.
RETRY_AFTER_MINUTES = 60


def _sent_state(mailer, account, to, message_id, started, subject):
    """'found' on proof the mail is in the sender's Sent folder; 'absent' only when every
    search ran, found nothing, and the same search did find a mail this mailbox is known to
    have sent (so an empty result is trustworthy); otherwise 'unknown'."""
    if account.gmail:
        gmail = mailer.gmail_api
        if message_id and gmail.find_message_id(account.email, message_id):
            return "found"
        if not (to and started):
            return "unknown"
        since = datetime.strptime(started[:19], "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc).timestamp() - 60
        if gmail.find_sent(account.email, to, since, subject=subject):
            return "found"
        return "absent" if message_id and mailer._gmail_control_ok(account) else "unknown"
    if not (to and message_id and started):
        return "unknown"
    imap = mailer._open_sent(account)
    try:
        typ, data = imap.search(None, "TO", f'"{to}"', "SINCE", mailer._imap_since(started))
        if typ != "OK":
            return "unknown"
        numbers = data[0].split() if data and data[0] else []
        if numbers and mailer._has_message_id(imap, numbers, message_id):
            return "found"
        return "absent" if mailer._imap_control_ok(imap, account) else "unknown"
    finally:
        with suppress(Exception):
            imap.logout()


def _minutes_since(started, now=None):
    try:
        then = datetime.strptime(str(started)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return 0.0
    return ((now or datetime.now(timezone.utc)) - then).total_seconds() / 60


def reconcile_sending(mailer, mailboxes, *, now=None):
    """Campaign mails left in Sending by an earlier run (the connection dropped before the
    send was confirmed). Found in the sender's Sent folder: marked Sent. Proven absent from
    Sent RETRY_AFTER_MINUTES after the attempt: never sent, so back to Scheduled to go out
    again. Anything else (Sent folder could not be searched, too recent, mailbox gone) stays
    in Sending: a mail is never marked Sent without proof, nor resent on a guess.
    Returns how many still need review."""
    rows = _stuck_rows()
    if not rows:
        return 0
    by_email = {m.email.lower(): m for m in mailboxes}
    remaining = 0
    for strategy, lead_id, to, sender, message_id, token, started, subject in rows:
        name = f"{strategy}:{lead_id}"
        account = by_email.get((sender or "").lower())
        state = "unknown"
        if account is not None:
            try:
                state = _sent_state(mailer, account, to, message_id, started, subject)
            except Exception as exc:
                print(f"WARN {name}: Sent check failed for {account.email}: {exc}")
        if state == "found" and _persist(mark_sent, strategy, lead_id, token=token):
            print(f"RECOVERED {name}: found in {account.email} Sent, marked Sent")
            continue
        age = _minutes_since(started, now)
        if state == "absent" and age >= RETRY_AFTER_MINUTES:
            _persist(release, dict(strategy=strategy, id=lead_id), "Scheduled", token=token)
            print(f"RETRY {name}: not in {account.email} Sent {int(age)} min after the attempt, "
                  "so it was never sent. Back to Scheduled.")
            continue
        remaining += 1
        why = ("not in Sent yet; retried automatically once it is "
               f"{RETRY_AFTER_MINUTES} min old" if state == "absent"
               else "its Sent folder could not be checked")
        print(f"::warning::{name} is still in Sending (sender {sender or 'unknown'}): {why}. "
              f"To settle it by hand: campaign.py --resolve-sending {strategy} {lead_id} sent|retry.")
    return remaining


def _pace(account, last_used, mailer, now):
    """Seconds to wait before this account sends. Each mailbox keeps MIN_GAP..MAX_GAP
    (2-4 min) between its own mails, and any two mails are at least SPACING_MIN..SPACING_MAX
    apart, so rotating across many mailboxes no longer waits 2-4 min per mail overall."""
    spacing = random.randint(getattr(mailer, "SPACING_MIN", mailer.MIN_GAP),
                             getattr(mailer, "SPACING_MAX", mailer.MAX_GAP))
    last = last_used.get(account.email)
    if last is None:
        return spacing
    own = random.randint(mailer.MIN_GAP, mailer.MAX_GAP) - (now - last)
    return max(spacing, int(math.ceil(own)))


def _pick_ready(mailer, senders, counts, last_used, now):
    """Prefer a mailbox whose own 2-4 min gap has passed; else any with room."""
    ready = [a for a in senders
             if a.email not in last_used or now - last_used[a.email] >= mailer.MIN_GAP]
    return mailer._pick_sender(ready, counts) or mailer._pick_sender(senders, counts)


MAX_UNCERTAIN_PER_RUN = 3     # repeated dropped connections end the run


def send(*, dry_run=False, limit=None, deadline=float("inf"), wait_first=False, mailer=None,
         sleep=time.sleep):
    """Send approved campaign mails with the room the Steam send left in the account caps."""
    if mailer is None:
        import mailer
    stats = dict(sent=0, skipped=0, rejected=0, deferred=0, uncertain=0, accepted_unrecorded=0,
                 needs_review=0)
    leads = scheduled_leads()
    accounts = None
    if _stuck_rows():
        # Left in Sending by an earlier run. Checked against Sent instead of failing every run;
        # only a mail that is still unproven is reported (as a warning), and it is never resent.
        if dry_run:
            stats["needs_review"] = len(_stuck_rows())
        else:
            accounts = mailer.load_accounts(record=False)
            stats["needs_review"] = reconcile_sending(mailer, accounts[1])
    print(f"campaign scheduled: {len(leads)}{' (DRY RUN)' if dry_run else ''}")
    if not leads or limit == 0:
        return stats
    senders, _mailboxes = accounts or mailer.load_accounts(record=False)
    if not senders:
        print("No sending account is ready; campaign mails stay Scheduled.")
        return stats
    attempted = wait_first
    last_used = {}
    for lead in leads:
        if limit is not None and stats["sent"] >= limit:
            break
        no_recipient = not pipeline.normalize_email(lead["to"])
        if no_recipient or not (lead["subject"] or "").strip() or not (lead["body"] or "").strip():
            target = "New" if no_recipient else "Accepted"
            print(f"SKIP {lead['strategy']}:{lead['id']}: "
                  f"{'no usable recipient' if no_recipient else 'empty draft'} -> back to {target}")
            if not dry_run:
                with closing(pipeline._rw()) as conn:
                    conn.execute(
                        "UPDATE research_campaign SET mail_status=?, status_at=CURRENT_TIMESTAMP, "
                        "email_issue=CASE WHEN ? THEN 'No usable recipient at send time' ELSE email_issue END "
                        "WHERE strategy=? AND id=? AND mail_status='Scheduled'",
                        (target, 1 if no_recipient else 0, lead["strategy"], lead["id"]))
                    conn.commit()
            stats["rejected"] += 1
            continue
        held = pipeline.address_hold(lead["to"], lead["cc"])
        if held:
            print(f"HOLD {lead['strategy']}:{lead['id']}: {held}. Left Scheduled.")
            stats["deferred"] += 1
            continue
        if dry_run:
            print(f"  [dry] {lead['strategy']}:{lead['id']} -> {lead['to']} cc {lead['cc']} | {lead['subject']!r}")
            stats["sent"] += 1
            continue
        if time.monotonic() + 120 >= deadline:
            print("Runner time budget reached. Remaining campaign mails stay Scheduled.")
            break
        account = _pick_ready(mailer, senders, sent_counts(), last_used, time.monotonic())
        if account is None:
            print("All sending accounts reached their 24h caps. Remaining campaign mails stay Scheduled.")
            break
        if attempted:
            # The first campaign mail after the Steam send keeps the full 2-4 min gap: the
            # mailboxes the Steam send just used are not tracked here.
            gap = (_pace(account, last_used, mailer, time.monotonic()) if last_used
                   else random.randint(mailer.MIN_GAP, mailer.MAX_GAP))
            if time.monotonic() + gap + 120 >= deadline:
                break
            print(f"    waiting {gap}s before next…")
            sleep(gap)
        attempted = True
        last_used[account.email] = time.monotonic()
        watchdog = getattr(mailer, "MAIL_WATCHDOG_SECONDS", 0)
        if watchdog:      # a hung database call ends the run instead of freezing it for hours
            faulthandler.dump_traceback_later(watchdog, exit=True)
        try:
            outcome = deliver(lead, account, mailer)
        finally:
            faulthandler.cancel_dump_traceback_later()
        stats[outcome if outcome in stats else "deferred"] += 1
        if outcome == "halted":
            with suppress(Exception):
                pipeline.set_sender_status(account.email, "login or sender rejected by SMTP")
            senders = [a for a in senders if a is not account]
            if not senders:
                print("No sending account left for this run. Remaining campaign mails stay Scheduled.")
                break
        if outcome == "uncertain":
            # The mail stays in Sending and is never resent; the next run checks Sent for it.
            # Its mailbox sits out the rest of this run and the other mailboxes carry on.
            if stats["uncertain"] >= MAX_UNCERTAIN_PER_RUN:
                print("Too many unconfirmed sends this run. Remaining campaign mails stay Scheduled.")
                break
            senders = [a for a in senders if a is not account]
            if not senders:
                print("No sending account left for this run. Remaining campaign mails stay Scheduled.")
                break
            print(f"Dropped {account.email} for this run; continuing with the other accounts.")
    return stats


def resolve_sending(strategy, lead_id, outcome):
    """Operator resolution for a campaign mail left in Sending."""
    ensure_schema()
    if outcome == "sent":
        mark_sent(strategy, int(lead_id))
    elif outcome == "retry":
        release(dict(strategy=strategy, id=int(lead_id)), "Scheduled")
    else:
        sys.exit("resolution must be 'sent' or 'retry'")
    print(f"resolved {strategy}:{lead_id}: {'Sent' if outcome == 'sent' else 'Scheduled for retry'}")


# -- bounces --------------------------------------------------------------------
def apply_bounce(address, reason, *, apply=True):
    """A dead address bounced. Mark campaign leads that were sent to it. Returns the list
    of 'strategy:id' it touched (To: lead becomes Bounced; Cc: noted on the lead)."""
    ensure_schema()
    key = address.strip().casefold()
    if not key:
        return []
    with closing(pipeline._rw()) as conn:
        rows = conn.execute(
            "SELECT strategy, id, lower(trim(to_email))=?, email_issue FROM research_campaign "
            # the + keeps the status index out of it: one address is a few rows, one status is most of them
            "WHERE +mail_status IN ('Sent','Bounced') AND (lower(trim(to_email))=? OR lower(trim(cc_email))=?)",
            (key, key, key)).fetchall()
        touched = []
        for strategy, lead_id, is_to, issue in rows:
            touched.append(f"{strategy}:{lead_id}")
            if not apply:
                continue
            note = f"{'Bounced' if is_to else 'Cc bounced'}: {address} ({reason})"[:300]
            merged = note if not issue or note in issue else f"{issue}; {note}"[:500]
            conn.execute(
                "UPDATE research_campaign SET email_issue=?, mail_status=CASE WHEN ? THEN 'Bounced' "
                "ELSE mail_status END, status_at=CURRENT_TIMESTAMP WHERE strategy=? AND id=?",
                (merged, 1 if is_to else 0, strategy, int(lead_id)))
            conn.execute("UPDATE research_campaign_email SET verify_result='invalid', verify_reason=?, "
                         "verified_at=CURRENT_TIMESTAMP WHERE strategy=? AND id=? AND lower(email)=?",
                         (str(reason)[:200], strategy, int(lead_id), key))
        if apply:
            conn.commit()
    return touched


def _summary(title, stats):
    print("done: " + json.dumps(stats), flush=True)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as out:
            out.write(f"### {title}\n\n| Outcome | Count |\n| --- | ---: |\n")
            for name, count in stats.items():
                out.write(f"| {name} | {count} |\n")


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--verify" in args:
        result = verify()
        _summary("Verify campaign leads", result)
        raise SystemExit(1 if result["errors"] else 0)
    if "--resolve-sending" in args:
        i = args.index("--resolve-sending")
        if len(args) <= i + 3:
            sys.exit("usage: --resolve-sending STRATEGY ID sent|retry")
        resolve_sending(args[i + 1], int(args[i + 2]), args[i + 3].lower())
        raise SystemExit(0)
    if "--send" in args:
        import mailer as _mailer
        _mailer._load_env()
        budget = float(os.environ.get("SEND_TIME_BUDGET_SECONDS", "0") or 0)
        result = send(dry_run="--dry-run" in args,
                      limit=int(args[args.index("--limit") + 1]) if "--limit" in args else None,
                      deadline=time.monotonic() + budget if budget else float("inf"),
                      wait_first="--after-steam" in args)
        _summary("Send campaign mails", result)
        raise SystemExit(1 if result["uncertain"] or result["accepted_unrecorded"] else 0)
    sys.exit(__doc__)
