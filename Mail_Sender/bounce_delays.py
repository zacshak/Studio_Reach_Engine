"""How long after sending does a bounce arrive? Read-only report over every sending mailbox.

The send time is the Date of our own mail, which the notice quotes; the arrival is the Date of
the notice. Spam is read too, because Gmail sometimes files bounces there. The log is public,
so mailboxes are numbered and recipients shown by domain only.
"""
import email
import os
import re
import sys
from email import policy
from email.utils import parsedate_to_datetime
from datetime import timezone

sys.path[:0] = [os.path.dirname(os.path.abspath(__file__)),
                os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "Claude_Lead_Discovery_Engine")]
import bounces  # noqa: E402

SEARCH = ('OR', 'OR', 'FROM', '"mailer-daemon"', 'FROM', '"postmaster"', 'FROM', '"MicrosoftExchange"')


def when(value):
    try:
        stamp = parsedate_to_datetime(str(value))
        return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def sent_time(msg):
    """Date of our own mail quoted in the notice, or None."""
    for part in msg.walk():
        kind = part.get_content_type()
        if kind == "message/rfc822":
            inner = part.get_payload()
            inner = inner[0] if isinstance(inner, list) and inner else None
            if inner is not None and inner.get("Date"):
                return when(inner.get("Date"))
        elif kind == "text/rfc822-headers":
            inner = email.message_from_string(bounces._text(part), policy=policy.default)
            if inner.get("Date"):
                return when(inner.get("Date"))
    return None


def report(msg):
    """[(recipient, action, status, dead, hours or None)] for one notice."""
    start, arrived, body = sent_time(msg), when(msg.get("Date")), bounces._body(msg)
    hours = (arrived - start).total_seconds() / 3600 if start and arrived else None
    return [(r.strip("<> ").lower(), a, s, bounces.is_dead(s, d, a, body), hours, d)
            for r, s, d, a in bounces.failures(msg)]


def notices(account):
    """(folder, message) for every notice in the mailbox, spam included."""
    if account.gmail:
        import gmail_api
        for spam in (False, True):
            query = "from:(mailer-daemon OR postmaster OR MicrosoftExchange)" + (" in:spam" if spam else "")
            for hit in gmail_api.list_ids(account.email, query, limit=5000, spam=spam):
                yield ("spam" if spam else "mail",
                       email.message_from_bytes(gmail_api.get_raw(account.email, hit["id"]), policy=policy.default))
        return
    imap = bounces._imap_connect(account.imap)
    try:
        account.imap_login(imap)
        junk = next((m.group(1).decode() for line in imap.list()[1] or []
                     if (m := re.match(rb'\([^)]*\\Junk\b[^)]*\)\s+(?:"[^"]*"|NIL)\s+(.+)', line or b"", re.I))), None)
        for label, folder in (("mail", bounces._all_mail(imap)), ("spam", junk)):
            if not folder:
                print(f"  no {label} folder found")
                continue
            if imap.select(folder, readonly=True)[0] != "OK":
                raise RuntimeError(f"cannot open {label}")
            typ, data = imap.search(None, *SEARCH)
            if typ != "OK":
                raise RuntimeError(f"cannot search {label}")
            for number in data[0].split():
                parts = imap.fetch(number, "(BODY.PEEK[])")[1]
                raw = next((p[1] for p in parts or [] if isinstance(p, tuple)), None)
                if raw:
                    yield label, email.message_from_bytes(raw, policy=policy.default)
    finally:
        imap.logout()


def main():
    import mailer
    failed = 0
    for index, account in enumerate(mailer.load_accounts()[1], 1):
        count = 0
        try:
            for folder, msg in notices(account):
                rows = report(msg)
                if not rows:
                    print(f"ROW|{index}|{folder}|?|unreadable||False||")
                for who, action, status, dead, hours, detail in rows:
                    count += 1
                    detail = re.sub(r"\S+@\S+", "<addr>", detail)[:110].replace("|", "/")
                    print(f"ROW|{index}|{folder}|{who.rsplit('@', 1)[-1]}|{action}|{status}|{dead}|"
                          f"{'' if hours is None else f'{hours:.3f}'}|{detail}")
            print(f"BOX|{index}|{account.provider}|{account.email.rsplit('@', 1)[-1]}|{count}", flush=True)
        except Exception as exc:
            failed += 1
            print(f"BOXFAIL|{index}|{account.provider}|{type(exc).__name__}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
