"""Sending approved replies (reply_send.py): a temp SQLite database, fake SMTP and Gmail. No network."""
import os
import smtplib
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack, closing
from unittest.mock import MagicMock, patch

import gmail_api
import mailer
import reply_send

BOX, WS = "box@studio.test", "meshak@thaswin.com"
THEIRS = "<their.reply@game.test>"


class ReplySendTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = os.path.join(temp.name, "t.sqlite")
        stack = ExitStack()
        self.addCleanup(stack.close)
        enter = stack.enter_context
        for target, value in (("TURSO_URL", ""), ("DB_PATH", self.db), ("_ensured", False)):
            enter(patch.object(mailer.pipeline, target, value))
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TABLE newly_added (appid INTEGER PRIMARY KEY, success INTEGER, fetched_at TEXT)")
        mailer.pipeline.init_tracker()
        self.accounts = [mailer.Account(BOX, "pw", name="Thaswin Meshak"), mailer.Account(WS, "")]
        enter(patch.object(mailer, "load_accounts", return_value=([], self.accounts)))
        self.smtp = MagicMock()
        self.smtp.send_message.return_value = {}
        self.SMTP = enter(patch.object(reply_send.smtplib, "SMTP", return_value=self.smtp))
        self.gmail_send = enter(patch.object(gmail_api, "send", return_value={"id": "1"}))
        enter(patch.object(gmail_api, "find_message_id", return_value={"id": "m", "threadId": "T"}))
        self.lines = []

    def rows(self):
        with closing(sqlite3.connect(self.db)) as conn:
            return conn.execute("SELECT id, status, error FROM reply_outbox ORDER BY id").fetchall()

    def queue(self, box=BOX, ref=THEIRS):
        return mailer.pipeline.queue_reply(5, box, "dev@game.test", "Re: question about X", "thanks!\n\nMeshak", ref)

    def run_job(self):
        return reply_send.run(mailer, log=self.lines.append)

    def test_smtp_reply_goes_out_once_in_the_thread_from_the_receiving_mailbox(self):
        self.queue()
        self.assertEqual(self.run_job(), 0)
        msg = self.smtp.send_message.call_args.args[0]
        self.assertEqual((msg["To"], msg["Subject"], msg["In-Reply-To"], msg["References"]),
                         ("dev@game.test", "Re: question about X", THEIRS, THEIRS))
        self.assertEqual(str(msg["From"]), f"Thaswin Meshak <{BOX}>")
        self.assertIn("thanks!", msg.get_content())
        self.smtp.login.assert_called_once_with(BOX, "pw")
        self.assertEqual(self.rows(), [(1, "sent", None)])
        self.assertEqual(self.run_job(), 0)                    # a second run sends nothing
        self.assertEqual(self.smtp.send_message.call_count, 1)
        self.assertNotIn("thanks!", " ".join(self.lines))       # the text never reaches the log

    def test_the_same_studio_mail_cannot_be_answered_twice(self):
        self.assertEqual(self.queue(), 1)
        self.assertIsNone(self.queue())
        self.run_job()
        self.assertIsNone(self.queue())
        self.assertEqual(self.smtp.send_message.call_count, 1)

    def test_workspace_mailbox_sends_through_gmail_in_the_studios_thread(self):
        self.queue(box=WS)
        self.assertEqual(self.run_job(), 0)
        self.SMTP.assert_not_called()
        self.assertEqual(self.gmail_send.call_args.kwargs["thread_id"], "T")
        self.assertEqual(self.gmail_send.call_args.args[0], WS)

    def test_a_refused_sign_in_or_recipient_is_failed_and_not_retried(self):
        self.queue()
        self.smtp.login.side_effect = smtplib.SMTPAuthenticationError(535, b"bad")
        self.assertEqual(self.run_job(), 1)
        self.assertEqual(self.rows()[0][1], "failed")
        self.smtp.send_message.assert_not_called()
        self.smtp.login.side_effect = None
        self.assertEqual(self.run_job(), 0)                    # failed rows are not picked up again
        self.smtp.send_message.assert_not_called()

    def test_an_unknown_outcome_stays_sending_and_is_never_sent_again(self):
        self.queue()
        self.smtp.send_message.side_effect = TimeoutError("read timed out")
        self.assertEqual(self.run_job(), 1)
        self.assertEqual(self.rows()[0][1], "sending")
        self.smtp.send_message.side_effect = None
        self.run_job()
        self.assertEqual(self.smtp.send_message.call_count, 1)
        self.assertIn("UNCERTAIN", " ".join(self.lines))

    def test_a_reply_for_a_mailbox_we_cannot_use_stays_queued(self):
        self.queue(box="gone@studio.test")
        self.assertEqual(self.run_job(), 1)
        self.assertEqual(self.rows()[0][1], "queued")
        self.SMTP.assert_not_called()

    def test_nothing_queued_sends_nothing(self):
        self.assertEqual(self.run_job(), 0)
        self.SMTP.assert_not_called()
        self.gmail_send.assert_not_called()

    def test_incomplete_replies_are_refused_when_queued(self):
        with self.assertRaises(ValueError):
            mailer.pipeline.queue_reply(5, BOX, "dev@game.test", "Re: x", "  ", THEIRS)


if __name__ == "__main__":
    unittest.main()
