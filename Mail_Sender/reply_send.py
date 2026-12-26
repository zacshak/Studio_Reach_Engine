"""Send the replies the owner approved (table reply_outbox), each from the mailbox that received
the studio's mail, as an answer in the same thread.

A row is queued only on the owner's explicit approval (pipeline.queue_reply). This job sends
every queued row once:
  - the row is claimed (queued -> sending) before anything is sent, so two runs never send the
    same reply;
  - a mail the server refused before accepting it is marked failed, with the reason;
  - a row whose outcome is unknown (the connection died after the mail was handed over) stays
    'sending' and is never sent again on its own.
Gmail API mailboxes send through the API in the studio's thread; every other mailbox through
SMTP (XOAUTH2 for Microsoft). The log names the conversation and the mailbox, never the text.

    python reply_send.py
"""
import os
import smtplib
import ssl
import sys
from contextlib import suppress
from email.utils import make_msgid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "Claude_Lead_Discovery_Engine"))
import pipeline      # noqa: E402
import gmail_api     # noqa: E402


def _say(text):
    print(text)


def _smtp_send(account, msg):
    """Hand the message to the mailbox's SMTP server. Raises NotSubmitted when the server never
    accepted it; any other error means the outcome is unknown."""
    smtp = None
    try:
        smtp = smtplib.SMTP(*account.smtp, timeout=30)
        smtp.starttls(context=ssl.create_default_context())
        account.smtp_login(smtp)
    except BaseException as exc:
        if smtp is not None:
            with suppress(Exception):
                smtp.close()
        raise NotSubmitted(str(exc)) from exc
    try:
        try:
            refused = smtp.send_message(msg)
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError) as exc:
            raise NotSubmitted(str(exc)) from exc
        if refused:
            raise NotSubmitted(f"recipient refused: {refused}")
    finally:
        try:
            smtp.quit()
        except Exception:
            with suppress(Exception):
                smtp.close()


class NotSubmitted(RuntimeError):
    """The mail server did not accept the message: it was not sent."""


def send_one(mailer, account, row, log=None):
    """Send one queued row. Returns 'sent', 'failed', 'uncertain' or 'skipped'."""
    log = log or _say
    reply_id, appid, mailbox, to_addr, subject, body, in_reply_to = row
    message_id = make_msgid(idstring=f"sre.reply.{reply_id}", domain=mailbox.rsplit("@", 1)[-1])
    msg = gmail_api.build_message(account.email, to_addr, subject, body,
                                  name=account.name or mailer.SENDER_NAME, message_id=message_id,
                                  in_reply_to=in_reply_to)
    if not pipeline.claim_reply(reply_id, message_id):
        log(f"SKIP reply {reply_id}: no longer queued")
        return "skipped"
    try:
        if account.gmail:
            hit = gmail_api.find_message_id(account.email, in_reply_to)
            try:
                gmail_api.send(account.email, msg, thread_id=hit["threadId"] if hit else None)
            except (gmail_api.GmailAuthError, gmail_api.GmailNotSent) as exc:
                raise NotSubmitted(str(exc)) from exc
        else:
            _smtp_send(account, msg)
    except NotSubmitted as exc:
        pipeline.finish_reply(reply_id, "failed", exc)
        log(f"FAILED reply {reply_id} (conversation {appid}) from {mailbox}: not sent: {str(exc)[:200]}")
        return "failed"
    except Exception as exc:
        log(f"UNCERTAIN reply {reply_id} (conversation {appid}) from {mailbox}: {type(exc).__name__}: "
            f"{str(exc)[:200]}. Left 'sending'; check the mailbox's Sent folder before queueing it again.")
        return "uncertain"
    try:
        pipeline.finish_reply(reply_id, "sent")
    except Exception as exc:
        log(f"UNCERTAIN reply {reply_id} (conversation {appid}) from {mailbox}: the mail server accepted it, but "
            f"saving that failed: {type(exc).__name__}: {str(exc)[:200]}. Left 'sending'; do not queue it again.")
        return "uncertain"
    log(f"sent reply {reply_id} (conversation {appid}) from {mailbox}")
    return "sent"


def run(mailer, log=None):
    log = log or _say
    rows = pipeline.queued_replies()
    if not rows:
        log("no approved replies waiting.")
        return 0
    _senders, mailboxes = mailer.load_accounts()
    by_email = {m.email.lower(): m for m in mailboxes}
    counts = dict(sent=0, failed=0, uncertain=0, skipped=0)
    for row in rows:
        account = by_email.get(row[2])
        if account is None or not (account.gmail or account.smtp):
            log(f"WAIT reply {row[0]}: no access to {row[2]}; left queued")
            counts["failed"] += 1
            continue
        counts[send_one(mailer, account, row, log)] += 1
    log(f"replies: {counts['sent']} sent, {counts['failed']} not sent, {counts['uncertain']} uncertain, "
        f"{counts['skipped']} skipped")
    return 1 if counts["failed"] or counts["uncertain"] else 0


def main():
    import mailer
    mailer._load_env()
    return run(mailer)


if __name__ == "__main__":
    raise SystemExit(main())
