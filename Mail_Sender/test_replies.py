"""Replies view sync: the in-memory fake_imap server and a temp SQLite database. No network."""
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch

import mailer
import replies
from fake_imap import OUTLOOK_FOLDERS, FakeImap, mail

OURS = "<ours.sre.1@studio.test>"
STARTED = "2026-11-12 12:30:00"
ME = "me@studio.test"

OUR_MAIL = mail(f"Meshak <{ME}>", "dev@game.test", "FixIt: chain bonuses?",
                "Thu, 12 Nov 2026 12:30:34 +0000", "hey WilDanger Studio,\r\nwhat if mods chained?", OURS)
REPLY = mail("Michal <dev@game.test>", ME, "Re: FixIt: chain bonuses?", "Thu, 19 Nov 2026 14:32:54 +0000",
             "Hey Meshak,\r\n\r\nSend me your portfolio.\r\n\r\nOn Thu, 12 Nov 2026, Meshak wrote:\r\n> hey WilDanger Studio,\r\n",
             "<reply.1@game.test>", OURS)
UNRELATED = mail("Michal <dev@game.test>", ME, "Hello", "Fri, 20 Nov 2026 10:00:00 +0000",
                 "Different thread", "<other@game.test>")
FOLLOW_UP = mail(f"Meshak <{ME}>", "dev@game.test", "Re: FixIt", "Fri, 20 Nov 2026 09:00:00 +0000",
                 "Here it is", "<followup@studio.test>", "<reply.1@game.test>")
SECOND = mail("Michal <dev@game.test>", ME, "Re: Re: FixIt", "Sat, 21 Nov 2026 10:00:00 +0100",
              "Thanks, looking at it now.", "<reply.2@game.test>", "<followup@studio.test>")
# The studio's lead answers from his own address, not the one we wrote to.
OTHER_ADDR = mail("Carl <carl@game.test>", ME, "Re: FixIt: chain bonuses?", "Fri, 20 Nov 2026 03:23:23 +0000",
                  "Hi, I'm the lead here. Happy to chat.", "<carl.1@game.test>", OURS)
OUR_ANSWER_TO_CARL = mail(f"Meshak <{ME}>", "carl@game.test", "Re: FixIt", "Fri, 20 Nov 2026 08:00:00 +0000",
                          "Thanks Carl", "<tocarl@studio.test>", "<carl.1@game.test>")
QQ = mail('"=?utf-8?B?5Zyw55CD5pyA5by66LaF57qn5peg5pWM55qE54yr56We?=" <125909528@qq.com>', ME,
          "=?utf-8?B?5Zue5aSN77yaRml4SXQ=?=", "Sat, 28 Nov 2026 12:49:25 +0800",
          "Thank you very much", "<tencent_A7@qq.com>", OURS)
OWN_COPY = mail(f"Meshak <{ME}>", "dev@game.test", "Re: FixIt", "Sat, 21 Nov 2026 12:00:00 +0000",
                "my own message", "<own@studio.test>", "<reply.1@game.test>")
BOUNCE = mail("Mail Delivery Subsystem <mailer-daemon@googlemail.com>", ME, "Delivery Status Notification",
              "Fri, 13 Nov 2026 10:00:00 +0000", "could not deliver", "<dsn@google.com>", OURS)


class Account:
    gmail, email, imap = False, ME, "imap.studio.test"

    def imap_login(self, imap):
        pass


class RepliesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = os.path.join(temp.name, "t.sqlite")
        for target, value in (("TURSO_URL", ""), ("DB_PATH", self.db), ("_ensured", False)):
            p = patch.object(mailer.pipeline, target, value)
            p.start()
            self.addCleanup(p.stop)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TABLE newly_added (appid INTEGER PRIMARY KEY, success INTEGER, fetched_at TEXT)")
        mailer.pipeline.init_tracker()

    def server(self, inbox=(), sent=(), spam=(), layout=None):
        sent_name = '"Sent Items"' if layout is OUTLOOK_FOLDERS else '"[Gmail]/Sent Mail"'
        spam_name = '"Junk Email"' if layout is OUTLOOK_FOLDERS else '"[Gmail]/Spam"'
        folders = {"INBOX": list(inbox), sent_name: list(sent), spam_name: list(spam)}
        return FakeImap(folders, layout=layout) if layout else FakeImap(folders)

    def sync(self, imap, addr="dev@game.test"):
        own = (ME,)
        matches = lambda raw, a, ref, started: mailer._matches_reply(raw, a, ref, started, own=own)
        n = replies.sync_account(Account(), [(7, addr, OURS, STARTED)], matches=matches,
                                 since=mailer._imap_since, recipient=mailer._recipient,
                                 connect=lambda host: imap)
        self.assertTrue(imap.peeked_only, "reading must not mark mail as read")
        self.assertEqual(imap.rw_selects, [], "the sync must never open a mailbox read-write")
        self.assertTrue(imap.logged_out)
        return n

    def rows(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.row_factory = sqlite3.Row
            return {r["reply_id"]: dict(r) for r in conn.execute("SELECT * FROM mail_replies")}

    def test_stores_reply_text_without_quotes_and_our_mail(self):
        self.assertEqual(self.sync(self.server([(REPLY, False), (UNRELATED, False)], [(OUR_MAIL, True)])), 1)
        row = self.rows()["<reply.1@game.test>"]
        self.assertEqual((row["appid"], row["from_name"], row["from_addr"]), (7, "Michal", "dev@game.test"))
        self.assertEqual(row["received_at"], "2026-11-19T14:32:54Z")
        self.assertEqual(row["body"], "Hey Meshak,\n\nSend me your portfolio.")
        self.assertEqual(row["status"], "unread")
        self.assertEqual(row["our_subject"], "FixIt: chain bonuses?")
        self.assertIn("what if mods chained?", row["our_body"])
        self.assertEqual(row["mailbox"], ME)

    def test_status_follows_the_read_flag_then_a_later_mail_from_us(self):
        self.sync(self.server([(REPLY, True)], [(OUR_MAIL, True)]))
        self.assertEqual(self.rows()["<reply.1@game.test>"]["status"], "read")
        self.sync(self.server([(REPLY, True)], [(OUR_MAIL, True), (FOLLOW_UP, True)]))
        rows = self.rows()
        self.assertEqual(len(rows), 1)                           # same reply updated, not duplicated
        self.assertEqual(rows["<reply.1@game.test>"]["status"], "replied")

    def test_a_follow_up_reply_in_the_conversation_is_stored_too(self):
        n = self.sync(self.server([(REPLY, True), (SECOND, False), (UNRELATED, False)],
                                  [(OUR_MAIL, True), (FOLLOW_UP, True)]))
        self.assertEqual(n, 2)
        rows = self.rows()
        self.assertEqual(set(rows), {"<reply.1@game.test>", "<reply.2@game.test>"})
        self.assertEqual(rows["<reply.2@game.test>"]["received_at"], "2026-11-21T09:00:00Z")   # UTC
        self.assertEqual(rows["<reply.2@game.test>"]["status"], "unread")
        self.assertEqual(rows["<reply.1@game.test>"]["status"], "replied")

    def test_reply_from_a_different_address_is_stored_and_our_answer_to_it_counts(self):
        self.sync(self.server([(OTHER_ADDR, False)], [(OUR_MAIL, True), (OUR_ANSWER_TO_CARL, True)]))
        row = self.rows()["<carl.1@game.test>"]
        self.assertEqual(row["from_addr"], "carl@game.test")
        self.assertEqual(row["status"], "replied")

    def test_reply_in_spam_is_stored(self):
        self.sync(self.server(spam=[(REPLY, False)], sent=[(OUR_MAIL, True)]))
        self.assertIn("<reply.1@game.test>", self.rows())

    def test_outlook_junk_folder_and_qq_sender(self):
        self.sync(self.server(spam=[(QQ, False)], sent=[(OUR_MAIL, True)], layout=OUTLOOK_FOLDERS),
                  addr="125909528@qq.com")
        row = self.rows()["<tencent_A7@qq.com>"]
        self.assertEqual(row["from_addr"], "125909528@qq.com")
        self.assertEqual(row["body"], "Thank you very much")

    def test_never_stores_noise(self):
        n = self.sync(self.server([(UNRELATED, False), (OWN_COPY, True), (BOUNCE, False)], [(OUR_MAIL, True)]))
        self.assertEqual(n, 0)
        self.assertEqual(self.rows(), {})

    def test_mark_read_sets_the_flag_on_exactly_that_reply_and_the_sync_keeps_it_read(self):
        self.sync(self.server([(REPLY, False), (SECOND, False)], [(OUR_MAIL, True), (FOLLOW_UP, True)]))
        with closing(sqlite3.connect(self.db)) as conn:   # what the dashboard button does
            conn.execute("UPDATE mail_replies SET status='read', mark_read_pending=1 WHERE reply_id=?",
                         ("<reply.2@game.test>",))
            conn.commit()
        self.sync(self.server([(REPLY, False), (SECOND, False)], [(OUR_MAIL, True), (FOLLOW_UP, True)]))
        self.assertEqual(self.rows()["<reply.2@game.test>"]["status"], "read")   # not flipped back
        imap = self.server([(REPLY, False), (SECOND, False), (UNRELATED, False)])
        items = [(rid, addr) for rid, _box, addr in mailer.pipeline.replies_to_mark_read()]
        done = replies.mark_read(Account(), items, connect=lambda host: imap)
        self.assertEqual(done, ["<reply.2@game.test>"])
        self.assertEqual([seen for _raw, seen in imap.boxes["INBOX"]], [False, True, False])
        mailer.pipeline.reply_marked_read("<reply.2@game.test>")
        self.assertEqual(mailer.pipeline.replies_to_mark_read(), [])

    def test_mark_read_finds_a_reply_that_sits_in_spam(self):
        imap = self.server(inbox=[(UNRELATED, False)], spam=[(REPLY, False)])
        done = replies.mark_read(Account(), [("<reply.1@game.test>", "dev@game.test")], connect=lambda h: imap)
        self.assertEqual(done, ["<reply.1@game.test>"])
        self.assertEqual(imap.boxes['"[Gmail]/Spam"'][0][1], True)
        self.assertEqual(imap.boxes["INBOX"][0][1], False)

    def test_mark_read_reports_a_reply_that_is_gone(self):
        logged = []
        imap = self.server(inbox=[(UNRELATED, False)])
        done = replies.mark_read(Account(), [("<reply.1@game.test>", "dev@game.test")],
                                 connect=lambda h: imap, log=logged.append)
        self.assertEqual(done, [])
        self.assertEqual(len(logged), 1)

    def test_html_only_reply_becomes_text(self):
        msg = REPLY.replace(b"Content-Type: text/plain", b"Content-Type: text/html").replace(
            b"Send me your portfolio.", b"<p>Send me your <b>portfolio</b>.</p>")
        self.sync(self.server([(msg, False)], [(OUR_MAIL, True)]))
        self.assertIn("Send me your  portfolio .", self.rows()["<reply.1@game.test>"]["body"].replace("\n", " "))


if __name__ == "__main__":
    unittest.main()
