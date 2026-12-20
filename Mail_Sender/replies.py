"""Collect studio replies for the dashboard's Replies view (table mail_replies).

Called by the reply check (reply_watch.py: every 10 minutes for new mail, nightly for the
whole scan window, and from the dashboard's Refresh button). For every conversation the check
found a reply in, it reads the sending mailbox and stores each reply in the thread (sender,
date, subject, text), its status and the outreach mail it answers:
  unread / read  the mailbox's own read flag on the reply (read with PEEK, never changed)
  replied        a mail to the studio's address in Sent after that reply
Matching uses the same rule as reply detection (mailer._matches_reply): our Message-ID (or a
later message of the same conversation) in In-Reply-To/References, dated after the send, from
any address other than our own mailbox or a delivery system; a reply without any thread headers
counts when it comes from the address we wrote to (mailer._unthreaded_reply). INBOX and
Spam/Junk are read.
Read-only on the mailboxes.
"""
import email
import hashlib
import html
import re
from datetime import timezone
from email import policy
from email.utils import getaddresses, parsedate_to_datetime

import pipeline

BODY_LIMIT = 8000
# Lines where a mail client starts quoting the previous message (several languages).
_QUOTE = re.compile(
    r"^\s*(On .{3,200}(wrote|écrit|escribió|schrieb|scritto):?\s*$"
    r"|>.*$"
    r"|-{2,}\s*Original Message\s*-{2,}"
    r"|_{10,}\s*$"
    r"|From:\s.+$"
    r"|.{0,120}(napisał\(a\)|yazdı|napsal|пише|пишет|έγραψε|작성|写道|wrote):?\s*$"
    r"|\d{4}年.{0,60}$"
    r"|Στις .{0,80}$)", re.I)


def text_of(msg):
    """Plain text of a mail: the text part, else the HTML part without tags."""
    part = msg.get_body(preferencelist=("plain", "html")) if msg.is_multipart() else msg
    try:
        content = part.get_content() if part is not None else ""
    except Exception:
        payload = part.get_payload(decode=True) if part is not None else b""
        content = (payload or b"").decode("utf-8", "replace")
    if part is not None and part.get_content_subtype() == "html":
        content = re.sub(r"(?is)<(script|style).*?</\1>", " ", content)
        content = re.sub(r"(?i)<br\s*/?>|</p>|</div>", "\n", content)
        content = html.unescape(re.sub(r"<[^>]+>", " ", content))
    # Some clients put escaped markup in the text (e.g. "&lt;br/&gt;" or a literal "<br/>").
    content = re.sub(r"(?i)<br\s*/?>", "\n", html.unescape(content) if "&lt;br" in content.lower() else content)
    return content.replace("\r", "")


def reply_text(msg):
    """The new part of a reply: everything above the quoted earlier message."""
    lines, all_lines = [], text_of(msg).split("\n")
    for i, line in enumerate(all_lines):
        # Gmail and others wrap a long "On <date>, <name> <addr> wrote:" over two lines.
        joined = line.rstrip() + " " + all_lines[i + 1].strip() if i + 1 < len(all_lines) else line
        if _QUOTE.match(line) or (line.lstrip().startswith(("On ", "Le ", "Am ", "El ")) and _QUOTE.match(joined)):
            break
        lines.append(line.rstrip())
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return (text or text_of(msg).strip())[:BODY_LIMIT]


def _when(msg):
    try:
        return parsedate_to_datetime(str(msg["Date"]))
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


def _iso(when):
    if not when:
        return None
    if when.tzinfo is not None:
        when = when.astimezone(timezone.utc)
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def _thread_replies(candidates, sent_ids, addr, message_id, started_at, matches, known_ids=()):
    """Replies in the conversation: mail from the studio that answers our outreach mail, a
    later mail of ours to them, or one of their earlier replies (a follow-up). known_ids:
    Message-IDs already known to belong to the conversation (stored earlier)."""
    known, picked = {message_id, *sent_ids, *known_ids}, []
    changed = True
    while changed:
        changed = False
        for raw, read in candidates:
            if any(raw is p for p, _ in picked):
                continue
            if any(matches(raw, addr, ref, started_at) for ref in known):
                picked.append((raw, read))
                mid = str(email.message_from_bytes(raw, policy=policy.default).get("Message-ID") or "").strip()
                if mid:
                    known.add(mid)
                changed = True
    return picked


def _sender(msg):
    pairs = getaddresses([str(msg.get("From") or "")])
    return pairs[0] if pairs else ("", "")


def reply_row(appid, mailbox, raw, read, replied, ours):
    msg = email.message_from_bytes(raw, policy=policy.default)
    name, addr = _sender(msg)
    reply_id = str(msg.get("Message-ID") or "").strip() or "sha256:" + hashlib.sha256(raw).hexdigest()
    return dict(reply_id=reply_id, appid=int(appid), mailbox=mailbox, from_name=name or None,
                from_addr=addr.lower() or None, subject=str(msg.get("Subject") or ""),
                received_at=_iso(_when(msg)), body=reply_text(msg),
                status="replied" if replied else "read" if read else "unread",
                our_subject=ours[0] if ours else None, our_body=ours[1] if ours else None,
                our_sent_at=ours[2] if ours else None)


def our_message(raw):
    msg = email.message_from_bytes(raw, policy=policy.default)
    return (str(msg.get("Subject") or ""), text_of(msg).strip()[:BODY_LIMIT], _iso(_when(msg)))


# -- IMAP mailboxes (app passwords, Microsoft) -----------------------------------------
# Header fields read for matching. Fetched in bulk with PEEK, so nothing is marked read.
HEADER_FIELDS = "FROM DATE IN-REPLY-TO REFERENCES MESSAGE-ID CONTENT-TYPE SUBJECT AUTO-SUBMITTED PRECEDENCE"
FETCH_CHUNK = 200
# Studios answer late, but a reply to a months-old mail is not worth scanning every mailbox for.
SCAN_WINDOW_DAYS = 90
_LIST_LINE = re.compile(rb'\((?P<flags>[^)]*)\)\s+(?:"[^"]*"|NIL)\s+(?P<name>.+)', re.I)


def _folders(imap):
    """[(flags, name)] from LIST; name is as the server wrote it (quoted if needed)."""
    typ, folders = imap.list()
    out = []
    for folder in (folders or []) if typ == "OK" else []:
        match = _LIST_LINE.match(folder or b"")
        if match:
            out.append((match.group("flags").decode("ascii", "replace"),
                        match.group("name").decode("ascii", "replace").strip()))
    return out


def _sent_folder(imap):
    for flags, name in _folders(imap):
        if re.search(r"\\Sent\b", flags, re.I):
            return name
    return '"[Gmail]/Sent Mail"'


def reply_folders(imap):
    """Where replies can land: INBOX plus the spam folder (Gmail [Gmail]/Spam, Outlook
    Junk Email), found by its \\Junk flag or, on servers without flags, by its name."""
    junk = [name for flags, name in _folders(imap)
            if re.search(r"\\Junk\b", flags, re.I)
            or re.fullmatch(r'"?(\[Gmail\]/)?(Spam|Junk|Junk E-?mail|Bulk Mail)"?', name, re.I)]
    return ["INBOX"] + [name for name in dict.fromkeys(junk) if name.strip('"').upper() != "INBOX"]


def _numbers(data):
    return data[0].split() if data and data[0] else []


def header_index(imap, folders, since, strict=False):
    """[(folder, number, header bytes)] for every message on or after `since` (an IMAP date)
    in each folder that opens. One SEARCH and a few bulk FETCHes per folder, read-only.
    strict: a refused SEARCH or FETCH raises, so a partly read mailbox is never taken for a
    fully read one (the reply check stores how far it read)."""
    rows = []
    for folder in folders:
        if imap.select(folder, readonly=True)[0] != "OK":
            continue
        typ, data = imap.search(None, "SINCE", since)
        if typ != "OK" and strict:
            raise RuntimeError(f"cannot search {folder}")
        numbers = _numbers(data) if typ == "OK" else []
        for start in range(0, len(numbers), FETCH_CHUNK):
            chunk = numbers[start:start + FETCH_CHUNK]
            typ, parts = imap.fetch(b",".join(chunk).decode("ascii"),
                                    f"(BODY.PEEK[HEADER.FIELDS ({HEADER_FIELDS})])")
            if typ != "OK":
                if strict:
                    raise RuntimeError(f"cannot read message headers in {folder}")
                continue
            for item in parts or []:
                if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
                    number = (item[0] or b"").split(b" ", 1)[0]
                    if number.isdigit():
                        rows.append((folder, number, item[1]))
    return rows


def folder_state(imap, folder):
    """(UIDVALIDITY, UIDNEXT) of a folder, or None when the server does not report them.
    A message that arrives later gets a UID of at least UIDNEXT; a changed UIDVALIDITY means
    the server renumbered the folder and stored UIDs mean nothing any more."""
    try:
        typ, data = imap.status(folder, "(UIDNEXT UIDVALIDITY)")
    except Exception:
        return None
    text = b" ".join(d for d in data or [] if isinstance(d, bytes)) if typ == "OK" else b""
    validity = re.search(rb"UIDVALIDITY (\d+)", text)
    following = re.search(rb"UIDNEXT (\d+)", text)
    if not (validity and following):
        return None
    return int(validity.group(1)), int(following.group(1))


def headers_from_uid(imap, folder, first_uid):
    """[(folder, number, header bytes)] for every message in `folder` whose UID is at least
    `first_uid`: the mail that arrived since a check that stopped there. Read-only (PEEK).
    Raises when the folder cannot be read, so the caller keeps its old position."""
    typ, data = imap.select(folder, readonly=True)
    if typ != "OK":
        raise RuntimeError(f"cannot open {folder}")
    if _numbers(data) == [b"0"]:      # empty (new mail was deleted again): some servers refuse
        return []                     # a FETCH on an empty folder
    typ, parts = imap.uid("FETCH", f"{int(first_uid)}:*",
                          f"(UID BODY.PEEK[HEADER.FIELDS ({HEADER_FIELDS})])")
    if typ != "OK":
        raise RuntimeError(f"cannot read new message headers in {folder}")
    rows, parts = [], list(parts or [])
    for i, item in enumerate(parts):
        if not (isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes)):
            continue
        # The UID is in the item's prefix, or (Exchange) in the piece after the header block.
        tail = parts[i + 1] if i + 1 < len(parts) and isinstance(parts[i + 1], bytes) else b""
        uid = re.search(rb"\bUID (\d+)", (item[0] or b"") + b" " + tail)
        number = (item[0] or b"").split(b" ", 1)[0]
        # "N:*" always returns the newest message, even when its UID is below N.
        if number.isdigit() and (uid is None or int(uid.group(1)) >= int(first_uid)):
            rows.append((folder, number, item[1]))
    return rows


def earliest(started_ats, since, today=None):
    """IMAP SINCE date covering every thread, but no further back than SCAN_WINDOW_DAYS."""
    from datetime import datetime, timedelta
    oldest = min(started_ats)
    floor = (today or datetime.now(timezone.utc)).replace(tzinfo=None) - timedelta(days=SCAN_WINDOW_DAYS)
    return since(max(oldest[:19], floor.strftime("%Y-%m-%d %H:%M:%S")))


def _fetch(imap, number):
    """(raw bytes, read flag) without marking the message read."""
    typ, parts = imap.fetch(number, "(FLAGS BODY.PEEK[])")
    if typ != "OK":
        return None, False
    raw, flags = None, b""
    for item in parts or []:
        if isinstance(item, tuple):
            flags += item[0] or b""
            raw = item[1]
        elif isinstance(item, bytes):
            flags += item
    return raw, b"\\Seen" in flags


def _header(raw):
    return email.message_from_bytes(raw or b"", policy=policy.default)


def _mid(msg):
    return str(msg.get("Message-ID") or "").strip()


def _refs(msg):
    return set(re.findall(r"<[^<>\s]+>", " ".join(
        str(value) for name in ("In-Reply-To", "References") for value in msg.get_all(name, []))))


def conversation(inbound, sent, addr, message_id, started_at, matches, known_ids=()):
    """Follow one outreach thread through pre-read headers.
    inbound/sent: [(folder, number, header bytes)]. Returns (replies, ours, later): the inbound
    entries that answer the thread (directly or as a follow-up, from any studio address), our
    original message's entry, and our later messages in the thread (for the 'replied' status).
    known_ids: Message-IDs already known to belong to the conversation (stored earlier)."""
    known = {message_id, *known_ids}
    picked, later, ours = [], [], None
    sent_parsed = [(entry, _header(entry[2])) for entry in sent]
    for entry, msg in sent_parsed:
        if _mid(msg) == message_id:
            ours = entry
    changed = True
    while changed:
        changed = False
        for entry in inbound:
            if any(entry is p for p in picked):
                continue
            if any(matches(entry[2], addr, ref, started_at) for ref in known):
                picked.append(entry)
                mid = _mid(_header(entry[2]))
                if mid and mid not in known:
                    known.add(mid)
                changed = True
        for entry, msg in sent_parsed:
            mid = _mid(msg)
            if entry is ours or any(entry is s for s in later):
                continue
            if _refs(msg) & known:
                later.append(entry)
                if mid:
                    known.add(mid)
                changed = True
    return picked, ours, later


def _imap_threads(imap, sent_folder, threads, matches, since, inbound=None, sent=None, known=None):
    """Replies of every thread in one mailbox, reading headers once per folder. inbound/sent:
    header entries the caller already read for at least this window (read here when None)."""
    started = [t[3] for t in threads if t[3]]
    if not started:
        return {}
    window = earliest(started, since)
    if inbound is None:
        inbound = header_index(imap, reply_folders(imap), window)
    if sent is None:
        sent = header_index(imap, [sent_folder], window)
    found = {}
    for appid, addr, message_id, started_at in threads:
        replies, ours, later = conversation(inbound, sent, addr, message_id, started_at, matches,
                                            (known or {}).get(appid, ()))
        if not replies:
            continue
        full = []
        for folder, number, _headers in replies:
            if imap.select(folder, readonly=True)[0] != "OK":
                continue
            raw, read = _fetch(imap, number)
            if raw:
                full.append((raw, read))
        ours_msg = None
        if ours is not None and not pipeline.stored_our_message(appid):
            if imap.select(ours[0], readonly=True)[0] == "OK":
                raw, _ = _fetch(imap, ours[1])
                ours_msg = email.message_from_bytes(raw, policy=policy.default) if raw else None
        later_dates = [_when(_header(entry[2])) for entry in later]
        later_raws = []
        for folder, number, _headers in later:
            if imap.select(folder, readonly=True)[0] == "OK":
                raw, _ = _fetch(imap, number)
                if raw:
                    later_raws.append(raw)
        found[appid] = (full, ours_msg, [d for d in later_dates if d], later_raws)
    return found


# -- shared ---------------------------------------------------------------------------
def sent_row(appid, mailbox, raw):
    """One of our own later messages in the conversation (direction 'out')."""
    msg = email.message_from_bytes(raw, policy=policy.default)
    name, addr = _sender(msg)
    reply_id = _mid(msg) or "sha256:" + hashlib.sha256(raw).hexdigest()
    return dict(reply_id=reply_id, appid=int(appid), mailbox=mailbox, from_name=name or None,
                from_addr=(addr or mailbox).lower(), subject=str(msg.get("Subject") or ""),
                received_at=_iso(_when(msg)), body=reply_text(msg), status="sent",
                our_subject=None, our_body=None, our_sent_at=None, direction="out")


def _rows_for(appid, mailbox, replies, ours_msg, later_sends, later_raws=()):
    """Rows for one conversation: the studio's messages, then our own later messages."""
    stored = pipeline.stored_our_message(appid)
    ours = stored or (our_message(ours_msg.as_bytes()) if ours_msg is not None else None)
    rows = []
    for raw, read in replies:
        when = _when(email.message_from_bytes(raw, policy=policy.default))
        replied = bool(when and any(sent > when for sent in later_sends))
        rows.append(reply_row(appid, mailbox, raw, read, replied, ours))
    if rows:   # our follow-ups only matter once the studio has answered
        rows += [sent_row(appid, mailbox, raw) for raw in later_raws]
    return rows


def sync_account(account, threads, *, matches, since, recipient, connect, log=print,
                 extra=None, known=None, imap=None, inbound=None, sent=None):
    """Store replies for one mailbox. threads: [(appid, emails, message_id, started_at)].
    extra (Gmail API): {appid: [gmail ids]} of replies Gmail filed outside our thread.
    known: {appid: Message-IDs} already known to belong to the conversation.
    imap: an open, signed-in connection to use (it is left open); inbound/sent: header
    entries already read on it, see _imap_threads."""
    saved = 0
    if account.gmail:
        import gmail_api
        for appid, raw_email, message_id, started_at in threads:
            addr = recipient(raw_email)
            outside = list((extra or {}).get(appid) or [])
            ours = gmail_api.find_message_id(account.email, message_id) if addr else None
            if not ours and not (addr and outside):
                continue
            candidates, later, sent_ids, ours_msg, later_raws, seen = [], [], set(), None, [], set()
            for m in gmail_api.thread_messages(account.email, ours["threadId"]) if ours else []:
                seen.add(m["id"])
                raw = gmail_api.get_raw(account.email, m["id"])
                parsed = email.message_from_bytes(raw, policy=policy.default)
                if m["id"] == ours["id"]:
                    ours_msg = parsed
                elif "SENT" in m["labelIds"]:
                    sent_ids.add(str(parsed.get("Message-ID") or "").strip())
                    later_raws.append(raw)
                    if _when(parsed):
                        later.append(_when(parsed))
                else:
                    candidates.append((raw, "UNREAD" not in m["labelIds"]))
            for gmail_id in outside:
                full = None if gmail_id in seen else gmail_api.get_full(account.email, gmail_id)
                if full and not {"SENT", "DRAFT"} & set(full[1]):
                    candidates.append((full[0], "UNREAD" not in full[1]))
            replies = _thread_replies(candidates, sent_ids - {""}, addr, message_id, started_at, matches,
                                      (known or {}).get(appid, ()))
            for row in _rows_for(appid, account.email, replies, ours_msg, later, later_raws):
                pipeline.save_reply(row)
                saved += 1
        return saved
    own_connection = imap is None
    if own_connection:
        imap = connect(account.imap)
    try:
        if own_connection:
            account.imap_login(imap)
        sent_folder = _sent_folder(imap)
        wanted = [(appid, recipient(raw_email), message_id, started_at)
                  for appid, raw_email, message_id, started_at in threads]
        wanted = [t for t in wanted if t[1]]
        for appid, (replies, ours_msg, later, later_raws) in _imap_threads(
                imap, sent_folder, wanted, matches, since, inbound, sent, known).items():
            for row in _rows_for(appid, account.email, replies, ours_msg, later, later_raws):
                pipeline.save_reply(row)
                saved += 1
    finally:
        if own_connection:
            try:
                imap.logout()
            except Exception:
                pass
    return saved


# -- dashboard "Mark as read" -> the mailbox's read flag ------------------------------------
def mark_read(account, items, *, connect, log=print):
    """Set the read flag on each (reply_id, from_addr) in this mailbox. Returns reply_ids done."""
    done = []
    if account.gmail:
        import gmail_api
        for reply_id, _addr in items:
            hit = gmail_api.find_message_id(account.email, reply_id)
            if hit:
                gmail_api.mark_read(account.email, hit["id"])
                done.append(reply_id)
            else:
                log(f"  not found in {account.email}: {reply_id}")
        return done
    imap = connect(account.imap)
    try:
        account.imap_login(imap)
        folders = reply_folders(imap)     # the reply may sit in Spam/Junk
        if imap.select(folders[0])[0] != "OK":    # read-write: this is the one write we make
            raise RuntimeError("cannot open INBOX")
        pending = list(items)
        for folder in folders:
            if not pending:
                break
            if folder != folders[0] and imap.select(folder)[0] != "OK":
                continue
            left = []
            for reply_id, addr in pending:
                # Outlook ignores HEADER searches: find by sender, then match the Message-ID.
                typ, data = imap.search(None, "FROM", f'"{addr}"')
                found = False
                for number in (data[0].split() if typ == "OK" and data and data[0] else []):
                    typ, parts = imap.fetch(number, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
                    header = next((p[1] for p in parts or [] if isinstance(p, tuple)), b"")
                    msg = email.message_from_bytes(header or b"", policy=policy.default)
                    if str(msg.get("Message-ID") or "").strip() == reply_id:
                        imap.store(number, "+FLAGS", "(\\Seen)")
                        found = True
                if found:
                    done.append(reply_id)
                else:
                    left.append((reply_id, addr))
            pending = left
        for reply_id, _addr in pending:
            log(f"  not found in {account.email}: {reply_id}")
    finally:
        try:
            imap.logout()
        except Exception:
            pass
    return done
