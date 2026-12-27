"""The reply check (reply_watch.py) on synthetic mailboxes. No network.

IMAP mailboxes are the in-memory fake_imap server (with real UIDs), Gmail API mailboxes the
FakeGmail below, the database a temp SQLite file with the real schema. Each test is a small
story: mail arrives, the check runs, and the database must hold exactly what a person reading
the mailbox would expect.
"""
import email
import os
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from email import policy
from email.utils import parsedate_to_datetime
from unittest.mock import patch

import gmail_api
import mailer
import replies
import reply_watch
from fake_imap import OUTLOOK_FOLDERS, FakeImap, mail

BOX = "box@studio.test"            # an app-password mailbox (IMAP)
MS = "ms@studio.test"              # a Microsoft-style mailbox (IMAP, Exchange folder names)
WS = "meshak@thaswin.com"          # a Workspace mailbox (Gmail API)
STARTED = "2026-12-01 10:00:00"
SENT_DAY = "Tue, 01 Dec 2026 10:00:05 +0000"
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
SPAM, SENT = '"[Gmail]/Spam"', '"[Gmail]/Sent Mail"'


def ours(n, to, box=BOX):
    return mail(f"Meshak <{box}>", to, f"question about game {n}", SENT_DAY, f"hey studio {n}", f"<out{n}@studio.test>")


def reply(n, sender, mid, date="Wed, 02 Dec 2026 09:00:00 +0000", ref=None, body="Sure, send it over.",
          subject=None, box=BOX, **more):
    return mail(sender, box, subject or f"Re: question about game {n}", date, body, mid,
                in_reply_to=ref or f"<out{n}@studio.test>", **more)


class FakeGmail:
    """One Workspace mailbox as the Gmail API shows it: messages with labels and a thread id,
    and a numbered history of what was added or relabelled."""

    def __init__(self):
        self.messages, self.events, self.clock, self.oldest_kept = {}, [], 100, 0
        self.calls = []

    # -- test controls ---------------------------------------------------------------
    def add(self, gmail_id, raw, labels=("INBOX", "UNREAD"), thread=None):
        self.clock += 1
        self.messages[gmail_id] = dict(raw=raw, labels=list(labels), thread=thread or f"t-{gmail_id}")
        self.events.append((self.clock, "added", gmail_id))

    def relabel(self, gmail_id, remove=(), add=()):
        self.clock += 1
        labels = self.messages[gmail_id]["labels"]
        self.messages[gmail_id]["labels"] = [l for l in labels if l not in remove] + list(add)
        self.events.append((self.clock, "unread", gmail_id))

    def delete(self, gmail_id):
        del self.messages[gmail_id]

    def count(self, name):
        return sum(1 for call in self.calls if call[0] == name)

    # -- the gmail_api functions the check uses ----------------------------------------
    def history_id(self, box):
        self.calls.append(("history_id",))
        return str(self.clock)

    def history(self, box, start):
        self.calls.append(("history", str(start)))
        if int(start) < self.oldest_kept:
            raise gmail_api.HistoryExpired("too old")
        added = [i for n, kind, i in self.events if n > int(start) and kind == "added"]
        unread = [i for n, kind, i in self.events if n > int(start) and kind == "unread" and i not in added]
        return list(dict.fromkeys(added)), list(dict.fromkeys(unread)), str(self.clock)

    def messages_metadata(self, box, ids, names=gmail_api.HEADER_NAMES):
        self.calls.append(("metadata", tuple(ids)))
        out = {}
        for gmail_id in ids:
            if gmail_id in self.messages:
                m = self.messages[gmail_id]
                out[gmail_id] = (m["raw"].split(b"\r\n\r\n", 1)[0] + b"\r\n", list(m["labels"]))
        return out

    def list_ids(self, box, q, *, limit=500, spam=False):
        self.calls.append(("list", q, spam))
        hits = []
        if q.startswith("rfc822msgid:"):
            wanted = "<" + q.split(":", 1)[1] + ">"
            hits = [i for i, m in self.messages.items() if self._header(m, "Message-ID") == wanted]
        else:
            assert "-in:drafts" in q and spam, "the window read must include spam and skip drafts"
            after = int(q.split("after:")[1].split()[0])
            for i, m in self.messages.items():
                if "DRAFT" not in m["labels"] and parsedate_to_datetime(self._header(m, "Date")).timestamp() >= after:
                    hits.append(i)
        return [{"id": i, "threadId": self.messages[i]["thread"]} for i in hits][:limit]

    def find_message_id(self, box, rfc_id):
        hits = self.list_ids(box, "rfc822msgid:" + rfc_id.strip("<>"), limit=1)
        return hits[0] if hits else None

    def thread_messages(self, box, thread):
        self.calls.append(("thread", thread))
        return [{"id": i, "labelIds": list(m["labels"])} for i, m in self.messages.items() if m["thread"] == thread]

    def get_raw(self, box, gmail_id):
        self.calls.append(("raw", gmail_id))
        return self.messages[gmail_id]["raw"]

    def get_full(self, box, gmail_id):
        self.calls.append(("full", gmail_id))
        m = self.messages.get(gmail_id)
        return (m["raw"], list(m["labels"])) if m else None

    @staticmethod
    def _header(m, name):
        return str(email.message_from_bytes(m["raw"], policy=policy.default).get(name) or "").strip()


class WatchCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = os.path.join(temp.name, "t.sqlite")
        stack = ExitStack()
        self.addCleanup(stack.close)
        enter = stack.enter_context
        for target, value in (("TURSO_URL", ""), ("DB_PATH", self.db), ("_ensured", False)):
            enter(patch.object(mailer.pipeline, target, value))
        self.sql("CREATE TABLE newly_added (appid INTEGER PRIMARY KEY, success INTEGER, fetched_at TEXT)")
        mailer.pipeline.init_tracker()
        self.servers = {BOX: FakeImap(), MS: FakeImap(layout=OUTLOOK_FOLDERS, uid_after_body=True)}
        self.gmail = FakeGmail()
        for name in ("history_id", "history", "messages_metadata", "list_ids", "find_message_id",
                     "thread_messages", "get_raw", "get_full"):
            enter(patch.object(gmail_api, name, getattr(self.gmail, name)))
        self.accounts = [mailer.Account(BOX, "pw"), mailer.Account(MS, "pw"), mailer.Account(WS, "")]
        self.accounts[0].imap, self.accounts[1].imap = BOX, MS
        enter(patch.object(mailer, "load_accounts", return_value=([], self.accounts)))
        enter(patch.object(mailer, "_imap_connect", side_effect=lambda host: self.servers[host]))
        # The scan window is measured from a fixed "today", so the stories never age.
        earliest, window = replies.earliest, reply_watch.window_start
        enter(patch.object(replies, "earliest", lambda started, since, today=None: earliest(started, since, NOW)))
        enter(patch.object(reply_watch, "window_start", lambda threads, today=None: window(threads, NOW)))
        enter(patch.dict(os.environ, {"GMAIL_USER": BOX}))
        self.lines = []

    # -- database --------------------------------------------------------------------
    def sql(self, query, args=()):
        with closing(sqlite3.connect(self.db)) as conn:
            rows = conn.execute(query, args).fetchall()
            conn.commit()
            return rows

    def lead(self, n, addr, box=BOX, state="Sent", started=STARTED):
        """A Steam lead we mailed from `box`; our mail's Message-ID is <out{n}@studio.test>."""
        self.sql("INSERT INTO scrape_tracker (appid,emails,scrape_status,Mail_status) VALUES (?,?,'seeded',?)",
                 (n, addr, state))
        self.sql("INSERT INTO mail_send_attempt (appid,token,message_id,started_at,sender) VALUES (?,?,?,?,?)",
                 (n, f"tok{n}", f"<out{n}@studio.test>", started, box))
        self.sql("INSERT INTO mail_send_log (appid, sender) VALUES (?,?)", (n, box))

    def direct(self, n, addr, box=BOX, sent_at="2026-12-01T10:00:00Z"):
        """A campaign / direct outreach mail; its conversation key is -id."""
        self.sql("INSERT INTO direct_outreach (id,campaign,studio,email,mailbox,subject,message_id,sent_at) "
                 "VALUES (?,?,?,?,?,?,?,?)", (n, "strategy19", f"Studio {n}", addr, box, "hi",
                                              f"<out{n}@studio.test>", sent_at))
        self.sql("INSERT INTO mail_send_log (appid, sender) VALUES (?,?)", (-n, box))

    def state(self, appid):
        return self.sql("SELECT Mail_status FROM scrape_tracker WHERE appid=?", (appid,))[0][0]

    def stored(self, where="1=1"):
        return self.sql(f"SELECT appid, reply_id, direction, status FROM mail_replies WHERE {where} "
                        "ORDER BY received_at, reply_id")

    def cursor(self, box=BOX):
        return mailer.pipeline.mailbox_cursor(box)

    # -- running ---------------------------------------------------------------------
    def check(self, full=False):
        self.lines = []
        failed = reply_watch.run(mailer, full=full, log=self.lines.append, sleep=lambda s: None)
        for server in self.servers.values():
            self.assertTrue(server.peeked_only, "reading must not mark mail as read")
            self.assertEqual(server.rw_selects, [], "a mailbox must never be opened read-write")
            self.assertEqual(server.writes, [])
        return failed

    def quiet(self, server):
        """Forget the reads so far, to count what the next check does."""
        server.fetches.clear()
        server.uid_fetches.clear()
        server.searches.clear()


class ImapTest(WatchCase):
    def setUp(self):
        super().setUp()
        self.box = self.servers[BOX]
        self.lead(1, "dev@game1.test")
        self.box.deliver(SENT, ours(1, "dev@game1.test"), True)

    def test_first_run_reads_the_window_and_stores_the_position(self):
        self.box.deliver("INBOX", reply(1, "Dev <dev@game1.test>", "<r1@game1.test>"))
        self.assertEqual(self.check(), [])
        self.assertEqual(self.state(1), "Replied")
        self.assertEqual(self.stored(), [(1, "<r1@game1.test>", "in", "unread")])
        folders = self.cursor()["folders"]
        self.assertEqual(folders["INBOX"], {"validity": 1, "next": 1002})
        self.assertEqual(set(folders), {"INBOX", SPAM, SENT})
        self.assertEqual(self.box.uid_fetches, [])            # the first run is a window read
        row = self.sql("SELECT our_subject, body, from_addr FROM mail_replies")[0]
        self.assertEqual(row, ("question about game 1", "Sure, send it over.", "dev@game1.test"))

    def test_nothing_new_reads_no_mail_at_all(self):
        self.check()
        self.quiet(self.box)
        self.assertEqual(self.check(), [])
        self.assertEqual((self.box.fetches, self.box.uid_fetches, self.box.searches), ([], [], []))
        self.assertEqual(self.state(1), "Sent")

    def loads(self):
        """How often a check reads the list of mails we follow (every row it scans is billed)."""
        return patch.object(reply_watch, "load_threads", wraps=reply_watch.load_threads)

    def test_the_followed_mails_are_loaded_only_when_a_mailbox_holds_something_new(self):
        self.check()
        with self.loads() as load:
            self.check()
            self.assertEqual(load.call_count, 0)
            # a new pitch of ours answers nothing: still nothing to look up
            self.lead(2, "dev@game2.test")
            self.box.deliver(SENT, ours(2, "dev@game2.test"), True)
            before = self.cursor()["folders"][SENT]["next"]
            self.check()
            self.assertEqual(load.call_count, 0)
            self.assertEqual(self.cursor()["folders"][SENT]["next"], before + 1)
            self.box.deliver("INBOX", reply(2, "Dev <dev@game2.test>", "<r2@game2.test>"))
            self.assertEqual(self.check(), [])
            self.assertEqual(load.call_count, 1)
        self.assertEqual(self.state(2), "Replied")

    def test_a_quiet_check_keeps_the_follow_ups_it_remembers(self):
        self.check()
        self.box.deliver(SENT, mail(BOX, "dev@game1.test", "bump", "Wed, 02 Dec 2026 08:00:00 +0000", "any thoughts?",
                                    "<bump@studio.test>", "<out1@studio.test>"), True)
        self.check()
        self.assertEqual(self.cursor()["followups"], {"<bump@studio.test>": 1})
        self.check()
        self.check()        # the position trails one run behind: by now nothing is left to read
        self.assertEqual(self.cursor()["followups"], {"<bump@studio.test>": 1})
        self.box.deliver("INBOX", reply(1, "Dev <dev@game1.test>", "<r1@game1.test>", ref="<bump@studio.test>"))
        self.check()
        self.assertEqual(self.state(1), "Replied")

    def test_a_new_reply_is_found_by_reading_only_the_new_mail(self):
        for i in range(40):          # old traffic the quick check must never read again
            self.box.deliver("INBOX", mail(f"w{i}@pool.test", BOX, "warmup", "Wed, 02 Dec 2026 08:00:00 +0000",
                                           message_id=f"<w{i}@pool.test>"))
        self.check()
        self.assertEqual(self.state(1), "Sent")
        self.quiet(self.box)
        self.box.deliver("INBOX", reply(1, "Dev <dev@game1.test>", "<r1@game1.test>"))
        self.assertEqual(self.check(), [])
        self.assertEqual(self.state(1), "Replied")
        self.assertEqual(self.stored(), [(1, "<r1@game1.test>", "in", "unread")])
        self.assertEqual(self.box.uid_fetches, [("INBOX", "1041:*")])    # from the stored UID on
        self.assertEqual(self.cursor()["folders"]["INBOX"]["next"], 1042)

    def test_reply_in_spam_from_another_address_is_found(self):
        self.check()
        self.box.deliver(SPAM, reply(1, "Carl <carl@personal.test>", "<r1@personal.test>"))
        self.check()
        self.assertEqual(self.state(1), "Replied")
        self.assertEqual(self.stored(), [(1, "<r1@personal.test>", "in", "unread")])
        self.assertIn("in \"[Gmail]/Spam\"", " ".join(self.lines))

    def test_reply_without_thread_headers_from_the_address_we_wrote_to(self):
        self.check()
        self.box.deliver("INBOX", mail("help <dev@game1.test>", BOX, "RE: question about game 1",
                                       "Wed, 02 Dec 2026 09:00:00 +0000", "ok", "<bare@game1.test>"))
        self.check()
        self.assertEqual(self.state(1), "Replied")
        self.assertEqual(self.stored(), [(1, "<bare@game1.test>", "in", "unread")])

    def test_noise_changes_nothing_but_the_position_still_moves(self):
        self.check()
        noise = [reply(1, "Dev <dev@game1.test>", "<early@x>", date="Mon, 30 Nov 2026 09:00:00 +0000"),   # before the send
                 reply(1, "Dev <dev@game1.test>", "<other@x>", ref="<someone-else@x.test>"),              # another thread
                 reply(1, f"Meshak <{BOX}>", "<own@x>"),                                                 # our own copy
                 reply(1, "Mail Delivery Subsystem <mailer-daemon@googlemail.com>", "<dsn@x>"),           # a bounce
                 mail("news <dev@game1.test>", BOX, "Our trailer is out", "Wed, 02 Dec 2026 09:00:00 +0000"),
                 mail("auto <dev@game1.test>", BOX, "Re: question", "Wed, 02 Dec 2026 09:00:00 +0000",
                      extra="Auto-Submitted: auto-replied\r\n")]
        for raw in noise:
            self.box.deliver("INBOX", raw)
        self.assertEqual(self.check(), [])
        self.assertEqual(self.state(1), "Sent")
        self.assertEqual(self.stored(), [])
        self.assertEqual(self.cursor()["folders"]["INBOX"]["next"], 1001 + len(noise))

    def test_only_the_answered_thread_changes(self):
        self.lead(2, "dev@game1.test")           # the same studio, another game
        self.lead(3, "dev@game3.test")
        self.check()
        self.box.deliver("INBOX", reply(2, "Dev <dev@game1.test>", "<r2@game1.test>"))
        self.check()
        self.assertEqual([self.state(n) for n in (1, 2, 3)], ["Sent", "Replied", "Sent"])

    def test_our_answer_marks_their_reply_replied_and_is_stored(self):
        self.check()
        self.box.deliver("INBOX", reply(1, "Dev <dev@game1.test>", "<r1@game1.test>"))
        self.check()
        self.box.deliver(SENT, mail(f"Meshak <{BOX}>", "dev@game1.test", "Re: question about game 1",
                                    "Wed, 02 Dec 2026 11:00:00 +0000", "here it is", "<a1@studio.test>",
                                    "<r1@game1.test>"), True)
        self.check()
        self.assertEqual(self.stored(), [(1, "<r1@game1.test>", "in", "replied"),
                                         (1, "<a1@studio.test>", "out", "sent")])

    def test_an_answer_to_our_follow_up_is_recognised_in_a_later_run(self):
        """We nudge before they ever replied; their answer names only the nudge."""
        self.check()
        self.box.deliver(SENT, mail(f"Meshak <{BOX}>", "dev@game1.test", "Re: question about game 1",
                                    "Thu, 03 Dec 2026 10:00:00 +0000", "any thoughts?", "<nudge@studio.test>",
                                    "<out1@studio.test>"), True)
        self.check()
        self.assertEqual(self.cursor()["followups"], {"<nudge@studio.test>": 1})
        self.assertEqual(self.stored(), [])
        self.box.deliver("INBOX", reply(1, "Dev <dev@game1.test>", "<r1@game1.test>", ref="<nudge@studio.test>",
                                        date="Fri, 04 Dec 2026 10:00:00 +0000"))
        self.check()
        self.assertEqual(self.state(1), "Replied")
        self.assertEqual([r[1] for r in self.stored("direction='in'")], ["<r1@game1.test>"])

    def test_a_second_message_that_names_only_their_first(self):
        self.check()
        self.box.deliver("INBOX", reply(1, "Dev <dev@game1.test>", "<r1@game1.test>"))
        self.check()
        self.box.deliver("INBOX", reply(1, "Dev <dev@game1.test>", "<r2@game1.test>", ref="<r1@game1.test>",
                                        date="Thu, 03 Dec 2026 09:00:00 +0000", body="one more thing"))
        self.check()
        self.assertEqual([r[1] for r in self.stored()], ["<r1@game1.test>", "<r2@game1.test>"])

    def test_two_new_messages_in_one_run_where_the_later_names_only_the_earlier(self):
        self.check()
        # delivered out of order: the follow-up sits before the message it answers
        self.box.deliver("INBOX", reply(1, "Dev <dev@game1.test>", "<r2@game1.test>", ref="<r1@game1.test>",
                                        date="Thu, 03 Dec 2026 09:00:00 +0000"))
        self.box.deliver("INBOX", reply(1, "Dev <dev@game1.test>", "<r1@game1.test>"))
        self.check()
        self.assertEqual([r[1] for r in self.stored()], ["<r1@game1.test>", "<r2@game1.test>"])

    def test_direct_outreach_reply_is_stored_under_its_negative_key(self):
        self.direct(7, "jobs@studio7.test")
        self.check()
        self.box.deliver("INBOX", reply(7, "Hiring <jobs@studio7.test>", "<r7@studio7.test>"))
        self.check()
        self.assertEqual(self.stored(), [(-7, "<r7@studio7.test>", "in", "unread")])
        self.assertEqual(self.state(1), "Sent")

    def test_deleted_old_mail_shifts_sequence_numbers_but_not_the_position(self):
        for i in range(5):
            self.box.deliver("INBOX", mail(f"w{i}@pool.test", BOX, "warmup", "Wed, 02 Dec 2026 08:00:00 +0000"))
        self.check()
        self.box.expunge_first("INBOX", 3)                # someone tidied the inbox
        self.box.deliver("INBOX", reply(1, "Dev <dev@game1.test>", "<r1@game1.test>"))
        self.assertEqual(self.check(), [])
        self.assertEqual(self.state(1), "Replied")
        self.assertEqual(self.stored(), [(1, "<r1@game1.test>", "in", "unread")])

    def test_new_mail_that_was_deleted_again_leaves_an_empty_folder_and_no_failure(self):
        self.check()
        self.box.deliver(SPAM, mail("x@spam.test", BOX, "win a prize", "Wed, 02 Dec 2026 09:00:00 +0000"))
        self.box.expunge_first(SPAM, 1)                   # the spam folder was emptied
        self.assertEqual(self.check(), [])
        self.assertEqual(self.cursor()["folders"][SPAM]["next"], 1002)
        self.box.deliver(SPAM, reply(1, "Dev <dev@game1.test>", "<r1@game1.test>"))
        self.assertEqual(self.check(), [])
        self.assertEqual(self.state(1), "Replied")

    def test_renumbered_folder_falls_back_to_the_window_without_duplicates(self):
        self.box.deliver("INBOX", reply(1, "Dev <dev@game1.test>", "<r1@game1.test>"))
        self.check()
        self.box.validity["INBOX"] = 2                    # the server renumbered the folder
        self.box.deliver("INBOX", reply(1, "Dev <dev@game1.test>", "<r2@game1.test>", ref="<r1@game1.test>",
                                        date="Thu, 03 Dec 2026 09:00:00 +0000"))
        self.assertEqual(self.check(), [])
        self.assertEqual(self.box.uid_fetches, [])        # no UID read against stale numbers
        self.assertEqual([r[1] for r in self.stored()], ["<r1@game1.test>", "<r2@game1.test>"])
        self.assertEqual(self.cursor()["folders"]["INBOX"]["validity"], 2)

    def test_mail_that_arrives_while_the_check_runs_is_stored_once(self):
        self.check()
        real = self.box.status
        late = reply(1, "Dev <dev@game1.test>", "<late@game1.test>")

        def status(name, what):
            result = real(name, what)
            if name == SENT and late is not None:         # after the positions were read
                self.box.deliver("INBOX", late)
            return result
        self.box.status = status
        self.check()
        late = None
        self.check()                                      # it is above the stored position
        self.assertEqual(self.state(1), "Replied")
        self.check()
        self.assertEqual(self.stored(), [(1, "<late@game1.test>", "in", "unread")])

    def test_a_failed_write_keeps_the_position_and_the_next_run_catches_up(self):
        self.check()
        before = self.cursor()
        self.box.deliver("INBOX", reply(1, "Dev <dev@game1.test>", "<r1@game1.test>"))
        with patch.object(mailer.pipeline, "save_reply", side_effect=RuntimeError("disk full")):
            failed = self.check()
        self.assertEqual(failed, [(BOX, "reply scan")])
        self.assertEqual(self.cursor(), before)
        self.assertEqual(self.stored(), [])
        self.assertEqual(self.check(), [])
        self.assertEqual(self.stored(), [(1, "<r1@game1.test>", "in", "unread")])
        self.assertEqual(self.state(1), "Replied")

    def test_a_dropped_database_connection_is_retried_in_the_same_run(self):
        self.check()
        self.box.deliver("INBOX", reply(1, "Dev <dev@game1.test>", "<r1@game1.test>"))
        real, calls = mailer.pipeline.save_reply, []

        def flaky(row):
            calls.append(row["reply_id"])
            if len(calls) == 1:
                raise ValueError("Hrana: `http error: `connection closed before message completed``")
            return real(row)
        with patch.object(mailer.pipeline, "save_reply", side_effect=flaky):
            failed = self.check()
        self.assertEqual(failed, [], self.lines)
        self.assertEqual(self.stored(), [(1, "<r1@game1.test>", "in", "unread")])
        self.assertIn("RETRY reply check", " ".join(self.lines))

    def test_headers_that_cannot_be_read_fail_the_mailbox_and_keep_the_position(self):
        self.check()
        before = self.cursor()
        self.box.deliver("INBOX", reply(1, "Dev <dev@game1.test>", "<r1@game1.test>"))
        self.box.fail_fetch = True
        self.assertEqual(self.check(), [(BOX, "reply scan")])
        self.assertEqual(self.cursor(), before)
        self.box.fail_fetch = False
        self.check()
        self.assertEqual(self.state(1), "Replied")

    def test_a_mail_registered_just_after_its_reply_arrived_is_caught_by_the_next_quick_check(self):
        """An out-of-office answer lands seconds after the send, before the mail is recorded.
        Each quick check reads the previous check's mail once more, so the next one finds it."""
        self.check()
        self.box.deliver("INBOX", reply(9, "Jobs <jobs@studio9.test>", "<r9@studio9.test>"))
        self.check()                                      # read, but nothing to attach it to yet
        self.assertEqual(self.stored(), [])
        self.direct(9, "jobs@studio9.test")
        self.quiet(self.box)
        self.assertEqual(self.check(), [])
        self.assertEqual(self.stored(), [(-9, "<r9@studio9.test>", "in", "unread")])
        self.assertEqual(self.box.uid_fetches, [("INBOX", "1001:*")])     # the same mail, once more
        self.quiet(self.box)
        self.check()                                      # and then the mailbox is quiet again
        self.check()
        self.assertEqual((self.box.uid_fetches, self.box.fetches), ([], []))
        self.assertEqual(self.sql("SELECT count(*) FROM mail_replies"), [(1,)])

    def test_full_check_finds_a_reply_to_a_mail_registered_after_it_arrived(self):
        """A hand-sent mail is registered a day later; its reply is already below the position."""
        self.box.deliver("INBOX", reply(9, "Jobs <jobs@studio9.test>", "<r9@studio9.test>"))
        self.check()
        self.direct(9, "jobs@studio9.test")
        self.check()
        self.assertEqual(self.stored(), [])               # the quick check cannot see it
        self.check(full=True)
        self.assertEqual(self.stored(), [(-9, "<r9@studio9.test>", "in", "unread")])

    def test_full_check_refreshes_a_read_flag_and_never_duplicates(self):
        self.box.deliver("INBOX", reply(1, "Dev <dev@game1.test>", "<r1@game1.test>"))
        self.check()
        self.box.boxes["INBOX"][0][1] = True              # read in the mail client
        self.check()
        self.assertEqual(self.stored(), [(1, "<r1@game1.test>", "in", "unread")])
        self.check(full=True)
        self.check(full=True)
        self.assertEqual(self.stored(), [(1, "<r1@game1.test>", "in", "read")])
        self.assertEqual(self.sql("SELECT count(*) FROM mail_replies"), [(1,)])

    def test_exchange_folder_names_and_uid_after_the_headers(self):
        ms = self.servers[MS]
        self.lead(5, "dev@game5.test", box=MS)
        ms.deliver('"Sent Items"', ours(5, "dev@game5.test", MS), True)
        self.check()
        self.assertEqual(set(self.cursor(MS)["folders"]), {"INBOX", '"Junk Email"', '"Sent Items"'})
        ms.deliver('"Junk Email"', reply(5, "Yurii <yurii@other.test>", "<r5@other.test>", box=MS))
        self.assertEqual(self.check(), [])
        self.assertEqual(self.state(5), "Replied")
        self.assertEqual(ms.uid_fetches, [('"Junk Email"', "1001:*")])
        self.assertFalse(any("HEADER" in c for _f, c in ms.searches))

    def test_one_broken_mailbox_does_not_stop_the_others(self):
        self.lead(5, "dev@game5.test", box=MS)
        self.check()
        self.servers[MS].broken_select = {"INBOX"}
        self.box.deliver("INBOX", reply(1, "Dev <dev@game1.test>", "<r1@game1.test>"))
        self.assertEqual(self.check(), [(MS, "reply scan")])
        self.assertEqual(self.state(1), "Replied")

    def test_a_mailbox_without_followed_mail_is_not_opened(self):
        with patch.object(mailer, "_imap_connect", side_effect=AssertionError("must not connect")) as connect:
            self.sql("DELETE FROM mail_send_attempt")
            self.assertEqual(self.check(), [])
        connect.assert_not_called()


class GmailTest(WatchCase):
    def setUp(self):
        super().setUp()
        self.lead(1, "dev@game1.test", box=WS)
        self.gmail.add("s1", ours(1, "dev@game1.test", WS), ("SENT",), thread="T1")

    def r(self, mid, ref=None, date="Wed, 02 Dec 2026 09:00:00 +0000", sender="Dev <dev@game1.test>", **more):
        return reply(1, sender, mid, date=date, ref=ref, box=WS, **more)

    def test_first_run_reads_the_window_with_spam_and_stores_the_history_position(self):
        self.gmail.add("m1", self.r("<r1@game1.test>"), thread="T1")
        self.assertEqual(self.check(), [])
        self.assertEqual(self.state(1), "Replied")
        self.assertEqual(self.stored(), [(1, "<r1@game1.test>", "in", "unread")])
        self.assertEqual(self.cursor(WS)["history"], "102")
        self.assertEqual(self.gmail.count("history"), 0)
        self.assertIn("[gmail_api]", " ".join(self.lines))

    def test_nothing_new_costs_one_history_call(self):
        self.check()
        self.gmail.calls.clear()
        self.assertEqual(self.check(), [])
        self.assertEqual([c[0] for c in self.gmail.calls], ["history", "metadata"])
        self.assertEqual(self.gmail.calls[1][1], ())

    def test_new_reply_is_found_from_history(self):
        self.check()
        self.gmail.calls.clear()
        self.gmail.add("m1", self.r("<r1@game1.test>"), thread="T1")
        self.assertEqual(self.check(), [])
        self.assertEqual(self.state(1), "Replied")
        self.assertEqual(self.stored(), [(1, "<r1@game1.test>", "in", "unread")])
        self.assertEqual(self.gmail.count("list"), 1)      # only the lookup of our own mail
        self.assertEqual(self.cursor(WS)["history"], "102")

    def test_reply_gmail_filed_outside_our_thread_is_stored(self):
        """No thread headers: Gmail starts a new thread, the old per-thread scan never saw it."""
        self.check()
        self.gmail.add("m1", mail("help <dev@game1.test>", WS, "RE: question about game 1",
                                  "Wed, 02 Dec 2026 09:00:00 +0000", "sure", "<bare@game1.test>"), thread="ELSEWHERE")
        self.check()
        self.assertEqual(self.state(1), "Replied")
        self.assertEqual(self.stored(), [(1, "<bare@game1.test>", "in", "unread")])

    def test_a_later_message_in_that_outside_thread_is_stored_too(self):
        """It names only their first message, and Gmail keeps both away from our thread."""
        self.check()
        self.gmail.add("m1", mail("help <dev@game1.test>", WS, "RE: question about game 1",
                                  "Wed, 02 Dec 2026 09:00:00 +0000", "sure", "<bare@game1.test>"), thread="ELSEWHERE")
        self.check()
        self.check()                                      # days pass: the first one is not read again
        self.gmail.calls.clear()
        self.gmail.add("m2", mail("help <dev@game1.test>", WS, "RE: question about game 1",
                                  "Thu, 03 Dec 2026 09:00:00 +0000", "one more thing", "<bare2@game1.test>",
                                  "<bare@game1.test>"), thread="ELSEWHERE")
        self.check()
        self.assertEqual([r[1] for r in self.stored()], ["<bare@game1.test>", "<bare2@game1.test>"])
        self.assertNotIn(("full", "m1"), self.gmail.calls)

    def test_a_mail_registered_just_after_its_reply_arrived_is_caught_by_the_next_quick_check(self):
        self.check()
        self.gmail.add("m9", reply(9, "Jobs <jobs@studio9.test>", "<r9@studio9.test>", box=WS), thread="T9")
        self.check()
        self.assertEqual(self.stored(), [])
        self.direct(9, "jobs@studio9.test", box=WS)
        self.gmail.add("s9", ours(9, "jobs@studio9.test", WS), ("SENT",), thread="T9")
        self.check()
        self.assertEqual(self.stored(), [(-9, "<r9@studio9.test>", "in", "unread")])
        self.check()
        self.check()
        self.assertEqual(self.sql("SELECT count(*) FROM mail_replies"), [(1,)])
        self.assertEqual(self.cursor(WS)["from"], self.cursor(WS)["history"])     # caught up

    def test_reply_in_spam_is_found(self):
        self.check()
        self.gmail.add("m1", self.r("<r1@game1.test>"), ("SPAM", "UNREAD"), thread="T1")
        self.check()
        self.assertEqual(self.state(1), "Replied")

    def test_expired_history_falls_back_to_the_window(self):
        self.check()
        self.gmail.add("m1", self.r("<r1@game1.test>"), thread="T1")
        self.gmail.oldest_kept = 10 ** 6
        self.assertEqual(self.check(), [])
        self.assertEqual(self.state(1), "Replied")
        self.assertEqual(self.cursor(WS)["history"], "102")
        self.assertIn("too old", " ".join(self.lines))

    def test_reading_a_stored_reply_in_gmail_updates_its_status(self):
        self.gmail.add("m1", self.r("<r1@game1.test>"), thread="T1")
        self.check()
        self.gmail.relabel("m1", remove=("UNREAD",))
        self.check()
        self.assertEqual(self.stored(), [(1, "<r1@game1.test>", "in", "read")])

    def test_our_answer_marks_their_reply_replied(self):
        self.gmail.add("m1", self.r("<r1@game1.test>"), thread="T1")
        self.check()
        self.gmail.add("s2", mail(f"Meshak <{WS}>", "dev@game1.test", "Re: question about game 1",
                                  "Wed, 02 Dec 2026 11:00:00 +0000", "here", "<a1@thaswin.com>",
                                  "<r1@game1.test>"), ("SENT",), thread="T1")
        self.check()
        self.assertEqual(self.stored(), [(1, "<r1@game1.test>", "in", "replied"),
                                         (1, "<a1@thaswin.com>", "out", "sent")])

    def test_drafts_and_mail_deleted_meanwhile_are_skipped(self):
        self.check()
        self.gmail.add("d1", self.r("<draft@game1.test>"), ("DRAFT",), thread="T1")
        self.gmail.add("gone", self.r("<gone@game1.test>"), thread="T1")
        self.gmail.delete("gone")
        self.assertEqual(self.check(), [])
        self.assertEqual(self.state(1), "Sent")
        self.assertEqual(self.stored(), [])

    def test_noise_changes_nothing(self):
        self.check()
        self.gmail.add("n1", self.r("<other@x>", ref="<someone-else@x.test>"))
        self.gmail.add("n2", self.r("<own@x>", sender=f"Meshak <{WS}>"), thread="T1")
        self.gmail.add("n3", self.r("<dsn@x>", sender="Mail Delivery Subsystem <mailer-daemon@googlemail.com>"), thread="T1")
        self.gmail.add("n4", mail("w@pool.test", WS, "warmup | XQ", "Wed, 02 Dec 2026 09:00:00 +0000"))
        self.assertEqual(self.check(), [])
        self.assertEqual((self.state(1), self.stored()), ("Sent", []))

    def test_a_gmail_failure_keeps_the_position(self):
        self.check()
        before = self.cursor(WS)
        self.gmail.add("m1", self.r("<r1@game1.test>"), thread="T1")
        with patch.object(gmail_api, "messages_metadata", side_effect=gmail_api.GmailAuthError("no access")):
            self.assertEqual(self.check(), [(WS, "reply scan")])
        self.assertEqual(self.cursor(WS), before)
        self.check()
        self.assertEqual(self.state(1), "Replied")

    def test_full_and_quick_checks_agree_and_repeat_safely(self):
        self.gmail.add("m1", self.r("<r1@game1.test>"), thread="T1")
        self.gmail.add("m2", self.r("<r2@game1.test>", ref="<r1@game1.test>", date="Thu, 03 Dec 2026 09:00:00 +0000"),
                       thread="T1")
        self.check()
        first = self.stored()
        self.check(full=True)
        self.check()
        self.assertEqual(self.stored(), first)
        self.assertEqual([r[1] for r in first], ["<r1@game1.test>", "<r2@game1.test>"])


class EntryPointTest(WatchCase):
    def test_command_line_runs_the_quick_check_and_reports_a_failed_mailbox(self):
        self.lead(1, "dev@game1.test")
        self.servers[BOX].deliver("INBOX", reply(1, "Dev <dev@game1.test>", "<r1@game1.test>"))
        with patch.object(mailer, "_load_env"), patch("builtins.print") as out:
            self.assertEqual(reply_watch.main([]), 0)
            self.assertEqual(self.state(1), "Replied")
            self.servers[BOX].broken_select = {"INBOX"}
            self.assertEqual(reply_watch.main(["--full"]), 1)
        printed = " ".join(str(c.args[0]) for c in out.call_args_list if c.args)
        self.assertIn(f"NOT CHECKED: {BOX}: reply scan failed", printed)

    def test_command_line_refuses_to_run_without_any_readable_mailbox(self):
        with patch.object(mailer, "_load_env"), patch.object(mailer, "load_accounts", return_value=([], [])):
            with self.assertRaises(SystemExit) as stop:
                reply_watch.main([])
        self.assertIn("No readable mailbox", str(stop.exception))


class SideEffectTest(WatchCase):
    def test_the_check_touches_only_reply_tables_and_the_replied_state(self):
        """Everything else in the database is byte-for-byte what it was."""
        box = self.servers[BOX]
        self.lead(1, "dev@game1.test")
        self.lead(2, "dev@game2.test")
        self.lead(3, "dev@game3.test", state="Replied")
        self.direct(7, "jobs@studio7.test")
        self.sql("INSERT INTO scrape_tracker (appid,emails,scrape_status,Mail_status) VALUES (50,'x@y.test','seeded','Scheduled')")
        box.deliver(SENT, ours(1, "dev@game1.test"), True)
        self.check()
        tables = [r[0] for r in self.sql("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        untouched = [t for t in tables if t not in ("mail_replies", "mailbox_cursor", "scrape_tracker")]

        def snapshot():
            return {t: self.sql(f"SELECT * FROM {t} ORDER BY 1") for t in untouched}
        before, others = snapshot(), self.sql("SELECT * FROM scrape_tracker WHERE appid != 1 ORDER BY appid")
        box.deliver("INBOX", reply(1, "Dev <dev@game1.test>", "<r1@game1.test>"))
        box.deliver("INBOX", reply(7, "Jobs <jobs@studio7.test>", "<r7@studio7.test>"))
        self.check()
        self.check(full=True)
        self.assertEqual(snapshot(), before)
        self.assertEqual(self.sql("SELECT * FROM scrape_tracker WHERE appid != 1 ORDER BY appid"), others)
        self.assertEqual(self.state(1), "Replied")
        self.assertEqual({r[0] for r in self.stored()}, {1, -7})

    def test_a_lead_that_is_no_longer_sent_is_not_marked_replied(self):
        """A bounce moved the lead out of Sent between the reads: the guarded transition refuses."""
        self.lead(1, "dev@game1.test")
        self.check()
        self.servers[BOX].deliver("INBOX", reply(1, "Dev <dev@game1.test>", "<r1@game1.test>"))
        real = mailer.pipeline.reply_evidence

        def stale():
            rows = real()
            self.sql("UPDATE scrape_tracker SET Mail_status='Invalid' WHERE appid=1")
            return rows
        with patch.object(mailer.pipeline, "reply_evidence", side_effect=stale):
            self.assertEqual(self.check(), [])            # and the mailbox is not stuck on it
        self.assertEqual(self.state(1), "Invalid")
        self.assertEqual(self.stored(), [(1, "<r1@game1.test>", "in", "unread")])
        self.assertIn("no longer 'Sent'", " ".join(self.lines))


if __name__ == "__main__":
    unittest.main()
