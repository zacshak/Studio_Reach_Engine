"""Test helper: a small in-memory IMAP server close enough to Gmail and Exchange Online for the
reply scan. Folders hold [raw bytes, seen] pairs. Not used outside tests."""
import email
import re
from datetime import datetime
from email import policy
from email.utils import parsedate_to_datetime

GMAIL_FOLDERS = {"INBOX": "\\HasNoChildren", '"[Gmail]/Sent Mail"': "\\HasNoChildren \\Sent",
                 '"[Gmail]/Spam"': "\\HasNoChildren \\Junk"}
OUTLOOK_FOLDERS = {"INBOX": "\\HasNoChildren", '"Sent Items"': "\\HasNoChildren \\Sent",
                   '"Junk Email"': "\\HasNoChildren \\Junk"}


def mail(sender, to, subject, date, body="Hello", message_id=None, in_reply_to=None,
         references=None, content_type="text/plain; charset=utf-8", extra=""):
    head = f"From: {sender}\r\nTo: {to}\r\nSubject: {subject}\r\nDate: {date}\r\n"
    if message_id:
        head += f"Message-ID: {message_id}\r\n"
    if in_reply_to:
        head += f"In-Reply-To: {in_reply_to}\r\n"
    if references or in_reply_to:
        head += f"References: {references or in_reply_to}\r\n"
    return (head + extra + f"Content-Type: {content_type}\r\n\r\n" + body).encode()


class FakeImap:
    def __init__(self, folders=None, layout=GMAIL_FOLDERS, ignore_header_search=True,
                 broken_select=(), fail_fetch=False):
        self.layout = dict(layout)
        self.boxes = {name: [list(m) for m in (folders or {}).get(name, [])] for name in self.layout}
        for name, msgs in (folders or {}).items():       # folders outside the layout
            self.boxes.setdefault(name, [list(m) for m in msgs])
            self.layout.setdefault(name, "\\HasNoChildren")
        self.ignore_header_search = ignore_header_search
        self.broken_select = set(broken_select)
        self.fail_fetch = fail_fetch
        self.current = None
        self.readonly = True
        self.peeked_only = True
        self.writes = []
        self.logged_out = False
        self.searches = []
        self.rw_selects = []

    # -- session ---------------------------------------------------------------------
    def login(self, user, password):
        return "OK", [b"logged in"]

    def logout(self):
        self.logged_out = True
        return "BYE", [b""]

    def list(self):
        return "OK", [f'({flags}) "/" {name}'.encode() for name, flags in self.layout.items()]

    def select(self, name, readonly=False):
        if name in self.broken_select or name not in self.boxes:
            return "NO", [b"no such folder"]
        self.current, self.readonly = name, readonly
        if not readonly:
            self.rw_selects.append(name)
        return "OK", [str(len(self.boxes[name])).encode()]

    # -- search ----------------------------------------------------------------------
    @staticmethod
    def _header(raw, name):
        return str(email.message_from_bytes(raw, policy=policy.default).get(name) or "")

    def search(self, charset, *criteria):
        self.searches.append((self.current, criteria))
        msgs = self.boxes[self.current]
        if "HEADER" in criteria and self.ignore_header_search:
            return "OK", [b""]
        hits = []
        for i, (raw, _seen) in enumerate(msgs, 1):
            ok, args = True, list(criteria)
            while args:
                key = args.pop(0)
                if key == "SINCE":
                    day = datetime.strptime(args.pop(0), "%d-%b-%Y").date()
                    try:
                        ok &= parsedate_to_datetime(self._header(raw, "Date")).date() >= day
                    except (TypeError, ValueError):
                        ok = False
                elif key in ("FROM", "TO"):
                    value = args.pop(0).strip('"').lower()
                    ok &= value in self._header(raw, "From" if key == "FROM" else "To").lower()
            if ok:
                hits.append(str(i).encode())
        return "OK", [b" ".join(hits)]

    # -- fetch / store ---------------------------------------------------------------
    def fetch(self, numbers, what):
        if self.fail_fetch:
            return "NO", [b"fetch failed"]
        if "PEEK" not in what:
            self.peeked_only = False
        if isinstance(numbers, bytes):
            numbers = numbers.decode()
        out = []
        for number in str(numbers).split(","):
            raw, seen = self.boxes[self.current][int(number) - 1]
            fields = re.search(r"HEADER\.FIELDS \(([^)]*)\)", what)
            if fields:
                wanted = {f.lower() for f in fields.group(1).split()}
                head = raw.split(b"\r\n\r\n", 1)[0].decode("utf-8", "replace")
                lines, keep = [], False
                for line in head.split("\r\n"):
                    if line[:1] in (" ", "\t"):
                        if keep:
                            lines.append(line)
                        continue
                    keep = line.split(":", 1)[0].lower() in wanted
                    if keep:
                        lines.append(line)
                data = ("\r\n".join(lines) + "\r\n\r\n").encode()
            else:
                data = raw
            flags = b"(\\Seen)" if seen else b"()"
            out += [(number.encode() + b" (FLAGS " + flags + b" BODY[] {%d}" % len(data), data), b")"]
        return "OK", out

    def store(self, number, op, flags):
        assert not self.readonly, "store needs a read-write select"
        self.writes.append((self.current, number, op, flags))
        self.boxes[self.current][int(number) - 1][1] = True
        return "OK", [b""]
