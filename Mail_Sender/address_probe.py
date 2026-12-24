"""Test mails: prove an address takes mail when no checker can.

A catch-all server says yes to every address, and some servers refuse the checker outright.
Such an address gets one short mail from a separate test mailbox. That mailbox is never a row
of sender_accounts, so no outreach goes out from it; its login is the encrypted oauth_tokens
row ROW. One row per address in address_tests, and every step in address_test_log:

  queued   -> waiting   the test mail was sent ('sending' while the server is being asked)
  waiting  -> ok        no bounce WAIT_MINUTES after sending: the lead may go on
  *        -> bounced   the address is dead, or its server never answered: the lead stops
  *        -> blocked   refused as spam or by policy: says nothing about the address, so held
  waiting/ok -> delayed Gmail is still trying: mail to this address is held until it is settled
  delayed  -> ok        nothing more heard WATCH_DAYS after sending

An address is written to once, ever. Bounces keep being read for WATCH_DAYS, because a server
that is down only bounces after about three days. Nothing is sent to an address whose test is
in any state but ok (pipeline.address_hold).

    python Mail_Sender/address_probe.py --run     # verify.yml: send, wait, finish the leads
    python Mail_Sender/address_probe.py --watch   # reply-watch.yml: read the bounces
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
from contextlib import closing, suppress
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for path in (ROOT, os.path.join(ROOT, "Claude_Lead_Discovery_Engine"), HERE):
    if path not in sys.path:
        sys.path.insert(0, path)
import pipeline  # noqa: E402

ROW = "bounce-probe"
SUBJECT = "quick question"
BODY = "Hi, is this the right address to reach the team?\n\nThanks\n"
WAIT_MINUTES = 5
WATCH_DAYS = 5
SPACING_SECONDS = (2, 4)
PENDING = ("queued", "sending", "waiting", "delayed")
UNSENT = ("Accepted", "Drafted", "Scheduled")

_SYSTEM = re.compile(r"^(mailer-daemon|postmaster|microsoftexchange[0-9a-f]*)@", re.I)
_POLICY = re.compile(r"spam|policy|block|reputation|blacklist|\brbl\b|unsolicited|denied|not authori[sz]ed|"
                     r"\b5\.7\.\d", re.I)
_LIMIT = re.compile(r"5\.4\.5|sending limit|limit for sending|rate limit|too many login", re.I)
_AUTO_SUBJECT = re.compile(r"received your|auto(matic|mated)?[ -]?(reply|response)|out of (the )?office|ticket|"
                           r"thank(s| you) for (contacting|reaching|your)", re.I)


def _now():
    return datetime.now(timezone.utc)


def _text(when):
    return when.strftime("%Y-%m-%d %H:%M:%S")


def _time(text):
    return datetime.strptime(str(text)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def _key(address):
    return pipeline.normalize_email(address or "").casefold()


# -- the login --------------------------------------------------------------------
def enabled():
    """Whether a test mailbox is set up. Without one the old rules apply (catch-all = valid)."""
    return pipeline.get_oauth_token(ROW) is not None


def login():
    from ms_oauth import _fernet
    job = json.loads(_fernet().decrypt(pipeline.get_oauth_token(ROW).encode()))
    user, password = job["user"], job["password"].replace(" ", "")
    if os.environ.get("GITHUB_ACTIONS"):       # the run log is public
        for secret in (user, user.split("@")[0], password):
            print(f"::add-mask::{secret}")
    return user, password


# -- the record -------------------------------------------------------------------
FIELDS = ("email", "status", "why", "batch", "message_id", "sent_at", "status_at", "detail", "reply")


def _rows(where, *args):
    pipeline._ensure()
    with closing(pipeline._ro()) as conn:
        return [dict(zip(FIELDS, r)) for r in conn.execute(
            f"SELECT {', '.join(FIELDS)} FROM address_tests WHERE {where} ORDER BY queued_at, rowid", args).fetchall()]


def get(address):
    rows = _rows("email=?", _key(address))
    return rows[0] if rows else None


def note(address, event, detail="", notice=None):
    pipeline._ensure()
    with closing(pipeline._rw()) as conn:
        conn.execute("INSERT INTO address_test_log (email, event, detail, notice) VALUES (?,?,?,?)",
                     (address, event, str(detail or "")[:500], notice))
        conn.commit()


def queue(address, why, batch=None):
    """Ask for a test mail. An address that already has a row is never queued again."""
    key = _key(address)
    if not key:
        return False
    pipeline._ensure()
    with closing(pipeline._rw()) as conn:
        row = conn.execute("INSERT INTO address_tests (email, status, why, batch) VALUES (?,'queued',?,?) "
                           "ON CONFLICT(email) DO NOTHING RETURNING email", (key, why[:200], batch)).fetchone()
        if row:
            conn.execute("INSERT INTO address_test_log (email, event, detail) VALUES (?,'queued',?)",
                         (key, f"{why}; for {batch}" if batch else why))
        conn.commit()
    return row is not None


def move(address, to, *, frm, event, detail="", notice=None, **columns):
    """One state change and its log line, together. False when the row was not in `frm`."""
    sets = "".join(f", {name}=?" for name in columns)
    marks = ",".join("?" * len(frm))
    with closing(pipeline._rw()) as conn:
        row = conn.execute(
            f"UPDATE address_tests SET status=?, detail=?, status_at=CURRENT_TIMESTAMP{sets} "
            f"WHERE email=? AND status IN ({marks}) RETURNING email",
            (to, str(detail or "")[:500], *columns.values(), address, *frm)).fetchone()
        if row:
            conn.execute("INSERT INTO address_test_log (email, event, detail, notice) VALUES (?,?,?,?)",
                         (address, event, str(detail or "")[:500], notice))
        conn.commit()
    if row:
        print(f"  {address}: {event}{f' ({detail})' if detail else ''}"[:300], flush=True)
    return row is not None


def pause(minutes, reason):
    """Stop sending test mails for a while: Google refused, not the studio."""
    until = _text(_now() + timedelta(minutes=minutes))
    print(f"::warning::Test mails paused until {until} UTC: {reason}"[:300])
    with closing(pipeline._rw()) as conn:
        conn.execute("INSERT INTO address_test_state (id, paused_until, reason) VALUES (1,?,?) ON CONFLICT(id) "
                     "DO UPDATE SET paused_until=excluded.paused_until, reason=excluded.reason",
                     (until, str(reason)[:300]))
        conn.commit()


def paused():
    pipeline._ensure()
    with closing(pipeline._ro()) as conn:
        row = conn.execute("SELECT paused_until FROM address_test_state WHERE id=1").fetchone()
    return bool(row and row[0] and _time(row[0]) > _now())


# -- what the verify step asks ------------------------------------------------------
def reason_to_test(result):
    """Why a checker's answer needs a test mail, or None when it settles the address."""
    if not isinstance(result, dict):
        return None
    verdict = str(result.get("result", "")).lower()
    if verdict == "valid" and (str(result.get("accept_all", "")).lower() == "true"
                               or result.get("reason") == "accept_all"):
        return "catch-all"
    if verdict == "unknown":
        return f"could not be checked: {result.get('reason') or 'no answer'}"
    return None


def verdict(test):
    """(result, reason) for the verify step: valid, invalid, unknown (held) or testing."""
    detail = test["detail"] or ""
    if test["status"] == "ok":
        # A real mail that bounced after the test passed is the newer answer.
        known = pipeline.get_email_verification(test["email"])
        if known and known.get("result") == "invalid":
            return "invalid", known.get("reason") or "bounced"
    return {"ok": ("valid", "test mail did not bounce"),
            "bounced": ("invalid", f"test mail bounced: {detail}"),
            "blocked": ("unknown", f"test mail was refused: {detail}"),
            "delayed": ("testing", f"test mail not delivered yet: {detail}"),
            }.get(test["status"], ("testing", "waiting for the test mail"))


# -- sending ------------------------------------------------------------------------
def _wanted(batch):
    """False once the owner rejected or removed the lead a queued test mail was for."""
    if not batch:
        return True
    strategy, _, lead = str(batch).rpartition(":")
    with closing(pipeline._ro()) as conn:
        if strategy:
            row = conn.execute("SELECT mail_status FROM research_campaign WHERE strategy=? AND id=?",
                               (strategy, int(lead))).fetchone()
        else:
            row = conn.execute("SELECT Mail_status FROM scrape_tracker WHERE appid=?", (int(lead),)).fetchone()
    return bool(row) and row[0] in ("Verifying", *UNSENT)


def _cancel(address):
    with closing(pipeline._rw()) as conn:
        gone = conn.execute("DELETE FROM address_tests WHERE email=? AND status='queued' RETURNING email",
                            (address,)).fetchone()
        if gone:
            conn.execute("INSERT INTO address_test_log (email, event, detail) VALUES (?,'cancelled',?)",
                         (address, "the lead was taken out before the test mail was sent"))
        conn.commit()


def _smtp(user, password):
    smtp = smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60)
    smtp.login(user, password)
    return smtp


def _reply_text(code, reply):
    return f"{code} {reply.decode('utf-8', 'replace') if isinstance(reply, bytes) else reply}"


def send_queued(user, password, *, connect=_smtp, sleep=time.sleep, deadline=float("inf")):
    """Send every queued test mail. A lead gets one mail, addressed like the real one: its To
    (queued first) in To, its Cc in Cc. Returns how many mails were sent."""
    groups = {}
    for row in _rows("status='queued'"):
        if _wanted(row["batch"]):
            groups.setdefault(row["batch"] or row["email"], []).append(row["email"])
        else:
            _cancel(row["email"])
    if not groups:
        return 0
    if paused():
        print(f"{len(groups)} test mail(s) wait: sending is paused.")
        return 0
    smtp, sent = None, 0
    try:
        for addresses in groups.values():
            if time.monotonic() > deadline:
                print("Time budget reached; the remaining test mails wait for the next run.")
                break
            if sent:
                sleep(random.uniform(*SPACING_SECONDS))
            try:
                if smtp is None:
                    smtp = connect(user, password)
            except smtplib.SMTPAuthenticationError as exc:
                pause(60, f"the test mailbox login was refused: {_reply_text(exc.smtp_code, exc.smtp_error)}")
                break
            except (OSError, smtplib.SMTPException) as exc:
                pause(10, f"cannot reach Gmail: {exc}")
                break
            message = EmailMessage()
            message["From"], message["To"], message["Subject"] = user, addresses[0], SUBJECT
            if addresses[1:]:
                message["Cc"] = ", ".join(addresses[1:])
            message["Date"], message["Message-ID"] = formatdate(), make_msgid(domain=user.split("@")[1])
            message.set_content(BODY)
            for address in addresses:       # recorded first: a crash must never cause a second mail
                move(address, "sending", frm=("queued",), event="sending", message_id=message["Message-ID"])
            try:
                refused = smtp.send_message(message) or {}
            except smtplib.SMTPRecipientsRefused as exc:
                refused = exc.recipients
            except (smtplib.SMTPSenderRefused, smtplib.SMTPDataError) as exc:
                refused = {address: (exc.smtp_code, exc.smtp_error) for address in addresses}
                why = _reply_text(exc.smtp_code, exc.smtp_error)
                for address in addresses:
                    move(address, "queued", frm=("sending",), event="not sent", detail=why)
                pause(180 if _LIMIT.search(why) else 60, f"Gmail refused to send: {why}")
                break
            except (OSError, smtplib.SMTPException) as exc:
                # Unknown whether it left: stays 'sending' until the Sent folder is checked.
                print(f"  connection lost while sending: {exc}")
                smtp = None
                continue
            limited = None
            for address in addresses:
                if address not in refused:
                    move(address, "waiting", frm=("sending",), event="sent", sent_at=_text(_now()))
                    continue
                code, reply = refused[address]
                why = _reply_text(code, reply)
                if code < 500 or _LIMIT.search(why):
                    move(address, "queued", frm=("sending",), event="not sent", detail=why)
                    limited = why
                else:
                    status = re.search(r"\b5\.\d{1,3}\.\d{1,3}\b", why)
                    settle_failure(address, status.group() if status else "", why, "")
            sent += 1
            if limited:
                pause(180, f"Gmail refused to send: {limited}")
                break
    finally:
        if smtp is not None:
            with suppress(Exception):
                smtp.quit()
    return sent


# -- reading the mailbox --------------------------------------------------------------
def _imap(user, password):
    imap = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=60)
    imap.login(user, password)
    return imap


def _folders(imap):
    """The mailbox's Sent and Spam folders, found by their IMAP flag."""
    names = {}
    for line in imap.list()[1] or []:
        text = line.decode(errors="replace")
        for flag in ("\\Sent", "\\Junk"):
            if flag in text:
                names[flag] = text.split(' "/" ')[-1]
    return names


def _search(imap, folder, *criteria):
    if imap.select(folder, readonly=True)[0] != "OK":
        raise RuntimeError(f"cannot open {folder}")
    status, data = imap.search(None, *criteria)
    if status != "OK":
        raise RuntimeError(f"cannot search {folder}")
    return data[0].split() if data and data[0] else []


def _fetch(imap, number, what):
    parts = imap.fetch(number, what)[1]
    raw = next((p[1] for p in parts or [] if isinstance(p, tuple)), None)
    if not raw:
        return None
    message = email.message_from_bytes(raw, policy=policy.default)
    message.raw = raw.decode("utf-8", "replace")
    return message


def classify(status, diagnostic, body=""):
    """A final refusal: 'bounced' (dead, or its server never answered) or 'blocked' (refused by
    a filter or for another reason, which says nothing certain about the address)."""
    import bounces
    if bounces.is_dead(status, diagnostic, "failed", body):
        return "bounced"
    if _POLICY.search(diagnostic or ""):
        return "blocked"
    return "bounced" if status.startswith("4.") else "blocked"


def settle_failure(address, status, diagnostic, body, notice=None, *, forwarded=False):
    outcome = "blocked" if forwarded else classify(status, diagnostic, body)
    detail = " ".join(f"{status} {diagnostic}".split())[:300] or "no reason given"
    if forwarded:
        detail = f"it forwards to an address that refused the mail: {detail}"
    elif status.startswith("4.") and outcome == "bounced":
        detail = f"their mail server could not be reached for days: {detail}"
    if move(address, outcome, frm=("sending", "waiting", "ok", "delayed"), event=outcome, detail=detail,
            notice=notice) and outcome == "bounced":
        pipeline.cache_email_verification(address, {"email": address, "result": "invalid",
                                                    "reason": f"test mail bounced: {detail}", "source": "test mail"})
        stop_leads(address, detail)


def stop_leads(address, detail):
    """Take a bounced address out of the pipeline. A mail already sent cannot be taken back, so
    there only the campaign lead's status is corrected. Leads still in Verifying are decided by
    the verify step, which may have another address to try."""
    reason = f"Test mail bounced: {address} ({detail})"[:400]
    done = []
    with closing(pipeline._rw()) as conn:
        if pipeline._table_exists(conn, "research_campaign"):
            for strategy, lead, stage, is_to, replied in conn.execute(
                    "SELECT strategy, id, mail_status, lower(coalesce(to_email,''))=?, "
                    "EXISTS (SELECT 1 FROM mail_replies r WHERE direct_id IS NOT NULL AND r.appid=-direct_id) "
                    "FROM research_campaign WHERE (lower(to_email)=? OR lower(cc_email)=?) "
                    "AND mail_status IN ('Accepted','Drafted','Scheduled','Sent')",
                    (address, address, address)).fetchall():
                if stage == "Sent" and (replied or not is_to):
                    continue
                if is_to:
                    sql, what = "mail_status='Bounced', status_at=CURRENT_TIMESTAMP", f"{stage} -> Bounced"
                else:
                    sql, what = "cc_email=NULL", f"{stage}, Cc removed"
                if conn.execute(
                        f"UPDATE research_campaign SET {sql}, email_issue=CASE WHEN coalesce(email_issue,'')='' "
                        "THEN ? ELSE substr(? || '; ' || email_issue, 1, 500) END "
                        "WHERE strategy=? AND id=? AND mail_status=? RETURNING id",
                        (reason, reason, strategy, int(lead), stage)).fetchone():
                    done.append(f"{strategy}:{lead} {what}")
            conn.execute("UPDATE research_campaign_email SET verify_result='invalid', verify_reason=?, "
                         "verified_at=CURRENT_TIMESTAMP WHERE lower(email)=?", (reason[:200], address))
        games = [(r[0], r[1], r[2]) for r in conn.execute(
            "SELECT appid, emails, Mail_status FROM scrape_tracker WHERE Mail_status IN "
            "('Accepted','Drafted','Scheduled') AND instr(lower(emails), ?) > 0", (address,)).fetchall()]
        conn.commit()
    for appid, raw, stage in games:
        if _key(raw) == address and pipeline.reject_email(
                appid, expected_email=raw, reason=f"test mail bounced: {detail}", source="test",
                from_statuses=UNSENT, researched_to_invalid=False):
            done.append(f"game {appid} {stage} -> no email")
    for line in done:
        note(address, "lead", line)
        print(f"  {address}: {line}")


def _notice(message, active, by_id):
    """Apply one delivery notice. Returns the addresses it was about."""
    import bounces
    key, body = str(message.get("Message-ID") or "").strip(), bounces._body(message)
    about = []
    # Our own mail this notice quotes, for a notice that names a forwarding target instead.
    quoted = {address for message_id, address in by_id.items() if message_id in message.raw}
    for who, status, diagnostic, action in bounces.failures(message):
        who = who.strip("<> ").casefold()
        forwarded = who not in active
        if forwarded:
            if len(quoted) != 1:
                continue
            who = next(iter(quoted))
        about.append(who)
        if _LIMIT.search(f"{status} {diagnostic} {body[:600]}"):
            # Gmail itself did not send it: our limit, nothing to do with the address.
            if move(who, "queued", frm=("waiting", "ok"), event="not sent", detail=diagnostic or body[:200], notice=key):
                pause(180, "Gmail's daily sending limit was reached")
        elif action == "delayed":
            move(who, "delayed", frm=("waiting", "ok"), event="delayed", notice=key,
                 detail=f"Gmail is still trying: {' '.join(f'{status} {diagnostic}'.split())[:250]}")
        elif action in ("", "failed"):
            settle_failure(who, status, diagnostic, body, key, forwarded=forwarded)
    return about


def _reply(message, address, notice):
    """Somebody (or an autoresponder) answered the test mail: the address takes mail."""
    auto = (str(message.get("Auto-Submitted") or "no").lower() != "no" or message.get("X-Autoreply")
            or str(message.get("Precedence") or "").lower() in ("bulk", "auto_reply", "junk")
            or _AUTO_SUBJECT.search(str(message.get("Subject") or "")))
    import bounces
    text = f"{str(message.get('Subject') or '')[:120]} | {bounces._body(message)[:300]}"
    kind = "auto-reply" if auto else "reply"
    with closing(pipeline._rw()) as conn:
        conn.execute("UPDATE address_tests SET reply=coalesce(reply, ?) WHERE email=?", (f"{kind}: {text}", address))
        conn.commit()
    note(address, kind, text, notice)
    print(f"  {address}: {kind}")
    move(address, "ok", frm=("delayed",), event="delivered", detail=f"{kind} received")


def read_mailbox(user, password, *, connect=_imap):
    """Read bounces and replies to the test mails still being watched (inbox and Spam)."""
    since = _text(_now() - timedelta(days=WATCH_DAYS + 1))
    active = {r["email"]: r for r in _rows("status IN ('sending','waiting','delayed') OR (status='ok' AND sent_at>=?)", since)}
    if not active:
        return
    # a mail to two addresses is no use for telling them apart
    ids = {}
    for row in active.values():
        if row["message_id"]:
            ids.setdefault(row["message_id"], []).append(row["email"])
    by_id = {m: who[0] for m, who in ids.items() if len(who) == 1}
    with closing(pipeline._ro()) as conn:
        seen = {r[0] for r in conn.execute(
            "SELECT notice FROM address_test_log WHERE notice IS NOT NULL AND at>=?", (since,)).fetchall()}
    first = min((_time(r["sent_at"]) for r in active.values() if r["sent_at"]), default=_now())
    imap = connect(user, password)
    try:
        folders = _folders(imap)
        for address in [a for a, r in active.items() if r["status"] == "sending"]:
            # An earlier run stopped mid-send. Sent on Gmail means it left; otherwise send it again.
            if _now() - _time(active[address]["status_at"]) < timedelta(minutes=10):
                continue
            left = _search(imap, folders["\\Sent"], "HEADER", "Message-ID", f'"{active[address]["message_id"]}"')
            if left:
                move(address, "waiting", frm=("sending",), event="sent", detail="found in the Sent folder",
                     sent_at=active[address]["status_at"])
            else:
                move(address, "queued", frm=("sending",), event="not sent", detail="not in the Sent folder")
        day = (first - timedelta(days=1)).strftime("%d-%b-%Y")
        for folder in ("INBOX", folders.get("\\Junk")):
            if not folder:
                continue
            for number in _search(imap, folder, "SINCE", day):
                head = _fetch(imap, number, "(BODY.PEEK[HEADER])")
                if head is None:
                    continue
                key = str(head.get("Message-ID") or "").strip()
                if key and key in seen:
                    continue
                sender = parseaddr(str(head.get("From") or ""))[1].casefold()
                if _SYSTEM.match(sender):
                    message = _fetch(imap, number, "(BODY.PEEK[])")
                    try:
                        about = _notice(message, active, by_id) if message is not None else None
                    except (LookupError, ValueError, TypeError, AttributeError) as exc:
                        # one malformed notice must not stop the others from being read
                        print(f"::warning::A bounce notice could not be read: {type(exc).__name__}: {exc}"[:300])
                        continue
                    if about == []:
                        note("", "unmatched notice", str(head.get("Subject") or "")[:200], key)
                    # a notice that changed nothing is logged too, so it is read only once
                    elif key:
                        note("", "read", "", key)
                    continue
                thread = f"{head.get('In-Reply-To') or ''} {head.get('References') or ''}"
                about = next((who[0] for m, who in ids.items() if m in thread), None) or (
                    sender if sender in active else None)
                if about:
                    _reply(_fetch(imap, number, "(BODY.PEEK[])") or head, about, key or None)
    finally:
        with suppress(Exception):
            imap.logout()


def settle(started):
    """Tests whose time is up. `started`: when the mailbox was last read, so a bounce that
    arrived after that reading can never be missed."""
    for row in _rows("status='waiting' AND sent_at<=?", _text(started - timedelta(minutes=WAIT_MINUTES))):
        move(row["email"], "ok", frm=("waiting",), event="passed", detail=f"no bounce after {WAIT_MINUTES} minutes")
    for row in _rows("status='delayed' AND sent_at<=?", _text(started - timedelta(days=WATCH_DAYS))):
        move(row["email"], "ok", frm=("delayed",), event="cleared", detail=f"no bounce after {WATCH_DAYS} days")


def check(user, password, **kwargs):
    started = _now()
    read_mailbox(user, password, **kwargs)
    settle(started)


# -- entry points ----------------------------------------------------------------------
def _finish_leads():
    """Run both verify steps again: they take the finished tests into account."""
    import campaign
    import verify_accepted
    failed = verify_accepted.main()
    stats = campaign.verify()
    print("campaign verify: " + json.dumps(stats))
    return bool(failed) or bool(stats["errors"])


def run(budget=3600, *, sleep=time.sleep, finish=_finish_leads):
    """Send what is queued, wait for the bounces, finish the leads; again while a lead that
    lost its first address needs another one tested."""
    if not enabled():
        print("No test mailbox is set up; nothing to do.")
        return 0
    if not _rows("status IN ('queued','sending','waiting')"):
        print("No test mails to send or wait for.")
        return 0
    user, password = login()
    deadline, failed = time.monotonic() + budget, False
    while time.monotonic() < deadline:
        sent = send_queued(user, password, deadline=deadline - 60 * (WAIT_MINUTES + 2))
        if sent:
            print(f"{sent} test mail(s) sent", flush=True)
        waiting = _rows("status IN ('sending','waiting')")
        if not waiting:
            break
        while waiting and time.monotonic() < deadline:
            sleep(30)
            try:
                check(user, password)
            except (OSError, imaplib.IMAP4.error) as exc:
                print(f"::warning::The test mailbox could not be read, trying again: {exc}"[:300])
            waiting = _rows("status IN ('sending','waiting')")
        failed = finish() or failed
        if not _rows("status='queued'") or paused():
            break
    return int(failed)


def needs_run():
    """True when verify.yml has work nobody started: test mails held back by a pause, or a lead
    in Verifying with no test pending for any of its addresses (two leads can share one test,
    so the addresses are compared, not the lead the test was queued for)."""
    if _rows("status='queued'") and not paused():
        return True
    if _rows("status='sending' AND status_at<=?", _text(_now() - timedelta(minutes=30))):
        return True
    leads = {}
    with closing(pipeline._ro()) as conn:
        for appid, raw in conn.execute(
                "SELECT appid, emails FROM scrape_tracker WHERE Mail_status='Verifying'").fetchall():
            leads[str(appid)] = {_key(raw)}
        if pipeline._table_exists(conn, "research_campaign_email"):
            for strategy, lead, address in conn.execute(
                    "SELECT c.strategy, c.id, e.email FROM research_campaign c JOIN research_campaign_email e "
                    "ON e.strategy=c.strategy AND e.id=c.id WHERE c.mail_status='Verifying'").fetchall():
                leads.setdefault(f"{strategy}:{lead}", set()).add(_key(address))
    pending = {r["email"] for r in _rows(f"status IN ({','.join('?' * len(PENDING))})", *PENDING)} if leads else set()
    return any(not addresses & pending for addresses in leads.values())


def watch():
    if not enabled():
        print("No test mailbox is set up; nothing to read.")
        return 0
    if _rows("status IN ('sending','waiting','delayed') OR (status='ok' AND sent_at>=?)",
             _text(_now() - timedelta(days=WATCH_DAYS + 1))):
        try:
            check(*login())
        except (OSError, imaplib.IMAP4.error) as exc:
            # The mailbox is down, not the reply watch: nothing is settled, the next check reads on.
            pause(10, f"the test mailbox could not be read: {exc}")
    counts = {}
    for row in _rows(f"status IN ({','.join('?' * len(PENDING))})", *PENDING):
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    print("test mails still open: " + json.dumps(counts))
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"verify={'yes' if needs_run() else 'no'}\n")
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--run"]:
        raise SystemExit(run(float(os.environ.get("TEST_MAIL_BUDGET_SECONDS", "3600"))))
    if sys.argv[1:] == ["--watch"]:
        raise SystemExit(watch())
    sys.exit(__doc__)
