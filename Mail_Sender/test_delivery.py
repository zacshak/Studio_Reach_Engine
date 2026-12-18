import json
"""Failure-injection tests. All state is SQLite in a temp directory, all mail is mocked."""
import os
import smtplib
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack, closing
from unittest.mock import Mock, patch

import mailer
import draft_cloud

REAL_SEND = mailer._send
REAL_LOAD = mailer._load_mail


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        enter = self.stack.enter_context
        enter(patch.dict(os.environ, {"GMAIL_USER": "sender@example.com",
                                     "GMAIL_APP_PASSWORD": "secret"}, clear=True))
        self.db = os.path.join(self.temp.name, "test.sqlite")
        enter(patch.object(mailer.pipeline, "TURSO_URL", ""))
        enter(patch.object(mailer.pipeline, "DB_PATH", self.db))
        enter(patch.object(mailer.pipeline, "_ensured", False))
        self.sql("CREATE TABLE newly_added (appid INTEGER PRIMARY KEY, success INTEGER, fetched_at TEXT)")
        mailer.pipeline.init_tracker()
        self.send = enter(patch.object(mailer, "_send"))
        self.cleanup = enter(patch.object(mailer, "_delete_media"))
        self.drafts = enter(patch.object(mailer, "_load_mail", return_value=("Subject", "Body", "draft.txt")))
        self.sleep = enter(patch.object(mailer.time, "sleep"))
        enter(patch.object(mailer.time, "monotonic", return_value=1000))
        enter(patch.object(mailer.random, "randint", return_value=120))
        self.output = enter(patch("builtins.print"))
        enter(patch.object(mailer.ssl, "create_default_context", return_value=Mock()))

    def sql(self, query, args=()):
        with closing(sqlite3.connect(self.db)) as conn:
            result = conn.execute(query, args).fetchall()
            conn.commit()
            return result

    def seed(self, appid, email=None):
        email = email or f"studio{appid}@example.com"
        self.sql("INSERT INTO scrape_tracker (appid,emails,scrape_status,Mail_status) "
                 "VALUES (?,?,'seeded','Scheduled')", (appid, email))
        return email

    def state(self, appid):
        return self.sql("SELECT Mail_status FROM scrape_tracker WHERE appid=?", (appid,))[0][0]

    def deliver(self, appid, email):
        return mailer._deliver(appid, email, "Subject", "Body", email,
                               mailer.Account("sender@example.com", "secret"), float("inf"))

    def test_temporary_smtp_codes_retry_known_unsent_and_reuse_message_id(self):
        for code in (421, 450, 451, 452):
            with self.subTest(code=code):
                email = self.seed(code)
                self.send.reset_mock()
                self.send.side_effect = [smtplib.SMTPDataError(code, b"temporary"), None]
                self.assertEqual(self.deliver(code, email), "sent")
                self.assertEqual(self.state(code), "Sent")
                self.assertEqual(self.send.call_count, 2)
                ids = [c.kwargs["message_id"] for c in self.send.call_args_list]
                self.assertEqual(ids[0], ids[1])
                self.assertIsNone(mailer.pipeline.get_send_attempt(code))

    def test_mcp_recovery_requires_original_recipient_and_writing_state(self):
        self.seed(1)
        self.sql("UPDATE scrape_tracker SET Mail_status='Accepted' WHERE appid=1")
        with self.assertRaises(ValueError):
            mailer.pipeline.complete_mcp_draft(1, 2, 'other@example.com', 'seeded')
        self.assertEqual(self.state(1), 'Accepted')
        mailer.pipeline.complete_mcp_draft(1, 2, 'studio1@example.com', 'seeded')
        self.assertEqual(self.state(1), 'Drafted')
        with self.assertRaises(ValueError):
            mailer.pipeline.complete_mcp_draft(1, 3, 'studio1@example.com', 'seeded')

    def test_exhausted_temporary_rejection_defers_and_other_rows_continue(self):
        self.seed(1)
        self.seed(2)
        self.send.side_effect = [smtplib.SMTPDataError(451, b"temporary")] * 3 + [None]
        self.assertEqual(mailer.main(), 0)
        self.assertEqual((self.state(1), self.state(2)), ("Scheduled", "Sent"))
        self.assertEqual(self.send.call_count, 4)
        self.assertIsNone(mailer.pipeline.get_send_attempt(1))

    def test_permanent_data_rejection_returns_to_drafted_not_invalid(self):
        self.seed(1)
        self.seed(2)
        self.send.side_effect = [smtplib.SMTPDataError(554, b"policy rejection"), None]
        self.assertEqual(mailer.main(), 0)
        self.assertEqual((self.state(1), self.state(2)), ("Drafted", "Sent"))
        self.assertEqual(self.send.call_count, 2)

    def test_temporary_recipient_rejection_is_retryable(self):
        email = self.seed(1)
        self.send.side_effect = [smtplib.SMTPRecipientsRefused({email: (450, b"try later")}), None]
        self.assertEqual(self.deliver(1, email), "sent")

    def test_authentication_error_stops_without_stranding_or_trying_other_rows(self):
        self.seed(1)
        self.seed(2)
        self.send.side_effect = smtplib.SMTPAuthenticationError(535, b"bad password")
        self.assertEqual(mailer.main(), 1)
        self.assertEqual((self.state(1), self.state(2)), ("Scheduled", "Scheduled"))
        self.send.assert_called_once()

    def test_setup_disconnect_is_provably_unsent_and_retryable(self):
        email = self.seed(1)
        failure = mailer.MailNotSubmittedError("setup timeout")
        failure.__cause__ = TimeoutError("connection timed out")
        self.send.side_effect = [failure, None]
        self.assertEqual(self.deliver(1, email), "sent")

    def test_data_disconnect_stays_sending_and_does_not_block_other_rows(self):
        self.seed(1)
        self.seed(2)
        self.send.side_effect = [smtplib.SMTPServerDisconnected("lost reply after DATA"), None]
        self.assertEqual(mailer.main(), 1)
        self.assertEqual((self.state(1), self.state(2)), ("Sending", "Sent"))
        self.assertTrue(mailer.pipeline.get_send_attempt(1)[1].startswith("<"))
        self.assertEqual(self.send.call_count, 2)

    def test_failed_quit_after_acceptance_does_not_change_sent_outcome(self):
        self.seed(1)
        smtp = Mock()
        smtp.send_message.return_value = {}
        smtp.quit.side_effect = smtplib.SMTPServerDisconnected("lost QUIT reply")
        smtp.close.side_effect = OSError("cleanup failure")
        self.send.side_effect = REAL_SEND
        with patch.object(mailer.smtplib, "SMTP", return_value=smtp):
            self.assertEqual(mailer.main(), 0)
        self.assertEqual(self.state(1), "Sent", self.output.call_args_list)
        smtp.send_message.assert_called_once()
        message = smtp.send_message.call_args.args[0]
        self.assertTrue(str(message["Message-ID"]).endswith("@example.com>"))
        self.assertTrue(message["Date"])

    def test_setup_error_never_submits_data(self):
        smtp = Mock()
        smtp.login.side_effect = TimeoutError("login response lost")
        with patch.object(mailer.smtplib, "SMTP", return_value=smtp):
            with self.assertRaises(mailer.MailNotSubmittedError) as raised:
                REAL_SEND("sender@example.com", "secret", "studio@example.com", "Subject", "Body")
        self.assertIsInstance(raised.exception.__cause__, TimeoutError)
        smtp.send_message.assert_not_called()

    def test_header_injection_never_opens_smtp(self):
        with patch.object(mailer.smtplib, "SMTP") as smtp:
            with self.assertRaises(mailer.MailNotSubmittedError):
                REAL_SEND("sender@example.com", "secret", "studio@example.com", "Hello\nBcc: other@example.com", "Body")
        smtp.assert_not_called()

    def test_completion_write_retry_does_not_resend_smtp(self):
        email = self.seed(1)
        complete = mailer.pipeline.mark_sent
        with patch.object(mailer.pipeline, "mark_sent", side_effect=[
                ValueError("connection closed"), None]) as saved, \
                patch.object(mailer.pipeline, "reconnect"):
            self.assertEqual(self.deliver(1, email), "sent")
        self.send.assert_called_once()
        self.assertEqual(saved.call_count, 2)
        complete(1)  # the second mocked completion above stands in for this actual operation

    def test_accepted_but_unrecorded_mail_recovers_from_gmail_without_resending(self):
        self.seed(1)
        with patch.object(mailer.pipeline, "mark_sent", side_effect=ValueError("connection closed")), \
                patch.object(mailer.pipeline, "reconnect"):
            self.assertEqual(mailer.main(), 1)
        self.assertEqual(self.state(1), "Sending")
        message_id = mailer.pipeline.get_send_attempt(1)[1]
        started_at = self.sql("SELECT started_at FROM mail_send_attempt WHERE appid=1")[0][0]
        self.cleanup.assert_not_called()
        imap = self.sent_mailbox(b"7", message_id)
        with patch.object(mailer.imaplib, "IMAP4_SSL", return_value=imap):
            self.assertEqual(mailer.main(), 0)  # only reconciliation work remains
        imap.search.assert_called_once_with(None, "TO", '"studio1@example.com"', "SINCE",
                                            mailer._imap_since(started_at))
        imap.fetch.assert_called_once_with(b"7", "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
        self.assertEqual(self.state(1), "Sent")
        self.assertIsNone(mailer.pipeline.get_send_attempt(1))
        self.assertEqual(mailer.pipeline.reply_evidence()[0][2:], (message_id, started_at))
        self.send.assert_called_once()

    def sent_mailbox(self, ids, message_id="<not-ours@example.com>"):
        imap = Mock()
        imap.list.return_value = ("OK", [b'(\\HasNoChildren \\Sent) "/" "[Gmail]/Sent Mail"'])
        imap.select.return_value = ("OK", [b"1"])
        imap.search.return_value = ("OK", [ids])
        imap.fetch.return_value = ("OK", [(b"7 (BODY[HEADER.FIELDS (MESSAGE-ID)] {60}",
                                           f"Message-ID: {message_id}\r\n\r\n".encode()), b")"])
        return imap

    def test_sent_match_needs_the_exact_message_id_not_just_the_recipient(self):
        self.seed(1)
        with patch.object(mailer.pipeline, "mark_sent", side_effect=ValueError("connection closed")), \
                patch.object(mailer.pipeline, "reconnect"):
            mailer.main()
        message_id = mailer.pipeline.get_send_attempt(1)[1]
        for other in ("<different@example.com>", message_id[:-1] + "x>"):
            with self.subTest(other=other), \
                    patch.object(mailer.imaplib, "IMAP4_SSL", return_value=self.sent_mailbox(b"7", other)):
                mailer._reconcile_sending(mailer.load_accounts()[1])
            self.assertEqual(self.state(1), "Sending")

    def test_absence_in_gmail_sent_never_automatically_resends(self):
        email = self.seed(1)
        mailer.pipeline.claim_mail(1, token="owner", message_id="<unknown@example.com>", expected_email=email)
        self.seed(2)
        with patch.object(mailer.imaplib, "IMAP4_SSL", return_value=self.sent_mailbox(b"")):
            self.assertEqual(mailer.main(), 1)
        self.assertEqual((self.state(1), self.state(2)), ("Sending", "Sent"))
        self.send.assert_called_once()

    def control_mailbox(self):
        """Sent folder holding only a known earlier mail (ctrl@studio.com, <ctrl@example.com>)."""
        imap = self.sent_mailbox(b"9", "<ctrl@example.com>")
        imap.search.side_effect = lambda *a: ("OK", [b"9" if '"ctrl@studio.com"' in a else b""])
        return imap

    def seed_control(self):
        self.seed(50, "ctrl@studio.com")
        self.sql("UPDATE scrape_tracker SET Mail_status='Sent' WHERE appid=50")
        self.sql("INSERT INTO mail_send_attempt (appid, token, message_id, started_at, sender) "
                 "VALUES (50, 't', '<ctrl@example.com>', datetime('now','-1 day'), 'sender@example.com')")

    def test_an_old_claim_proven_absent_from_sent_goes_back_to_scheduled_and_is_sent(self):
        self.seed_control()
        email = self.seed(1)
        mailer.pipeline.claim_mail(1, token="owner", message_id="<lost@example.com>", expected_email=email)
        self.sql("UPDATE mail_send_attempt SET started_at=datetime('now','-2 hours'), "
                 "sender='sender@example.com' WHERE appid=1")
        with patch.object(mailer.imaplib, "IMAP4_SSL", return_value=self.control_mailbox()):
            self.assertEqual(mailer.main(), 0)
        self.assertEqual(self.state(1), "Sent")
        self.send.assert_called_once()
        self.assertTrue(any("RETRY 1" in str(c) for c in self.output.call_args_list))

    def test_no_retry_when_the_search_cannot_find_a_known_sent_mail(self):
        email = self.seed(1)
        mailer.pipeline.claim_mail(1, token="owner", message_id="<lost@example.com>", expected_email=email)
        self.sql("UPDATE mail_send_attempt SET started_at=datetime('now','-2 hours'), "
                 "sender='sender@example.com' WHERE appid=1")
        # No known earlier mail at all: an empty search proves nothing.
        with patch.object(mailer.imaplib, "IMAP4_SSL", return_value=self.control_mailbox()):
            self.assertEqual(mailer.main(), 1)
        self.assertEqual(self.state(1), "Sending")
        # A known earlier mail the search fails to find: the search is broken, still no retry.
        self.seed_control()
        with patch.object(mailer.imaplib, "IMAP4_SSL", return_value=self.sent_mailbox(b"")):
            self.assertEqual(mailer.main(), 1)
        self.assertEqual(self.state(1), "Sending")
        self.send.assert_not_called()

    def test_sent_control_picks_the_latest_known_mail_of_that_mailbox(self):
        self.seed_control()
        self.sql("INSERT INTO direct_outreach (campaign, studio, email, mailbox, message_id, sent_at) "
                 "VALUES ('Strategy 18','S','camp@studio.com','Sender@Example.com','<c@x>', datetime('now'))")
        self.assertEqual(mailer.pipeline.sent_control("sender@example.com")[:2], ("camp@studio.com", "<c@x>"))
        self.assertIsNone(mailer.pipeline.sent_control("other@example.com"))
        self.assertIsNone(mailer.pipeline.sent_control(""))

    def test_an_old_claim_stays_sending_when_sent_cannot_be_searched(self):
        email = self.seed(1)
        mailer.pipeline.claim_mail(1, token="owner", message_id="<lost@example.com>", expected_email=email)
        self.sql("UPDATE mail_send_attempt SET started_at=datetime('now','-2 hours') WHERE appid=1")
        broken = self.sent_mailbox(b"")
        broken.search.return_value = ("NO", [b"server busy"])
        with patch.object(mailer.imaplib, "IMAP4_SSL", return_value=broken):
            self.assertEqual(mailer.main(), 1)
        self.assertEqual(self.state(1), "Sending")
        self.send.assert_not_called()
        with patch.object(mailer.imaplib, "IMAP4_SSL", side_effect=OSError("refused")):
            self.assertEqual(mailer.main(), 1)
        self.assertEqual(self.state(1), "Sending")
        self.send.assert_not_called()

    def test_one_mail_per_address_two_games_same_address_in_one_run(self):
        self.seed(1, "dev@studio.com")
        self.seed(2, "Dev@Studio.com")
        self.sql("UPDATE scrape_tracker SET triage_decision='pass', game_name='Game ' || appid")
        self.assertEqual(mailer.main(), 0)
        self.assertEqual((self.state(1), self.state(2)), ("Sent", "Triaged"))
        self.send.assert_called_once()
        issue = json.loads(self.sql("SELECT email_issue FROM scrape_tracker WHERE appid=2")[0][0])
        self.assertTrue(issue["duplicate"])
        self.assertEqual(issue["source"], "duplicate")
        self.assertIn("Game 1 (appid 1, Sent", issue["reason"])
        self.assertEqual(self.sql("SELECT emails FROM scrape_tracker WHERE appid=2")[0][0], "Dev@Studio.com")

    def test_one_mail_per_address_earlier_sends_and_other_outreach_count(self):
        self.seed(1, "old@studio.com")
        self.sql("UPDATE scrape_tracker SET Mail_status='Replied' WHERE appid=1")
        self.seed(2, "old@studio.com")
        self.seed(3, "camp@studio.com")
        self.seed(4, "direct@studio.com")
        self.seed(5, "fresh@studio.com")
        self.sql("CREATE TABLE research_campaign (strategy TEXT, id INTEGER, studio TEXT, mail_status TEXT, "
                 "to_email TEXT, cc_email TEXT, sent_at TEXT)")
        self.sql("INSERT INTO research_campaign VALUES ('s',1,'Camp','Sent','x@y.co','camp@studio.com','2026-12-17')")
        self.sql("INSERT INTO direct_outreach (campaign, studio, email, mailbox, message_id, sent_at) "
                 "VALUES ('Strategy 12','Direct','direct@studio.com','me@x.co','<d@x.co>','2026-12-01')")
        self.assertEqual(mailer.main(), 0)
        self.assertEqual([self.state(i) for i in (2, 3, 4, 5)], ["Pending", "Pending", "Pending", "Sent"])
        self.assertEqual(self.send.call_args.args[2], "fresh@studio.com")

    def test_a_failed_duplicate_check_defers_that_mail_and_the_run_goes_on(self):
        self.seed(1)
        self.seed(2)
        real = mailer.pipeline.previous_mail_to
        calls = []

        def flaky(email, appid=None):
            calls.append(appid)
            if appid == 1:
                raise ValueError("connection closed")
            return real(email, appid=appid)

        with patch.object(mailer.pipeline, "previous_mail_to", side_effect=flaky):
            self.assertEqual(mailer.main(), 0)
        self.assertEqual((self.state(1), self.state(2)), ("Scheduled", "Sent"))
        self.send.assert_called_once()

    def test_dry_run_reports_a_duplicate_but_changes_nothing(self):
        self.seed(1, "old@studio.com")
        self.sql("UPDATE scrape_tracker SET Mail_status='Sent' WHERE appid=1")
        self.seed(2, "old@studio.com")
        self.assertEqual(mailer.main(dry_run=True), 0)
        self.assertEqual(self.state(2), "Scheduled")
        self.send.assert_not_called()

    def test_a_game_never_matches_itself_and_unsent_states_do_not_count(self):
        self.seed(1, "a@studio.com")
        self.sql("UPDATE scrape_tracker SET Mail_status='Sent' WHERE appid=1")
        self.assertIsNone(mailer.pipeline.previous_mail_to("a@studio.com", appid=1))
        self.assertIsNotNone(mailer.pipeline.previous_mail_to("A@Studio.com", appid=9))
        self.seed(2, "b@studio.com")
        self.sql("UPDATE scrape_tracker SET Mail_status='Drafted' WHERE appid=2")
        self.assertIsNone(mailer.pipeline.previous_mail_to("b@studio.com", appid=9))
        self.assertIsNone(mailer.pipeline.previous_mail_to("xa@studio.com", appid=9))
        self.assertIsNone(mailer.pipeline.previous_mail_to("", appid=9))

    def test_claim_response_loss_never_sends_without_confirmed_ownership(self):
        email = self.seed(1)
        claim = mailer.pipeline.claim_mail

        def claim_then_disconnect(*args, **kwargs):
            claim(*args, **kwargs)
            raise ValueError("connection closed")

        with patch.object(mailer.pipeline, "claim_mail", side_effect=claim_then_disconnect):
            self.assertEqual(mailer.main(), 1)
        self.assertEqual(self.state(1), "Sending")
        self.send.assert_not_called()

    def test_stale_owner_and_changed_recipient_cannot_modify_or_send_another_claim(self):
        email = self.seed(1)
        self.assertFalse(mailer.pipeline.claim_mail(1, expected_email="changed@example.com"))
        self.assertTrue(mailer.pipeline.claim_mail(1, token="old", expected_email=email))
        mailer.pipeline.reset_sending(1, "Scheduled", token="wrong")
        self.assertEqual(self.state(1), "Sending")
        mailer.pipeline.reset_sending(1, "Scheduled", token="old")
        self.assertTrue(mailer.pipeline.claim_mail(1, token="new", expected_email=email))
        mailer.pipeline.reset_sending(1, "Scheduled", token="old")
        with self.assertRaises(RuntimeError):
            mailer.pipeline.mark_sent(1, token="old")
        self.assertEqual(self.state(1), "Sending")
        self.assertEqual(mailer.pipeline.get_send_attempt(1)[0], "new")

    def test_missing_draft_and_r2_failure_do_not_affect_other_rows(self):
        for appid in (1, 2, 3):
            self.seed(appid)
        self.drafts.side_effect = [(None, None, None), mailer.media_store.MediaStoreError("R2 down"),
                                   ("Subject", "Body", "draft.txt")]
        self.assertEqual(mailer.main(), 0)
        self.assertEqual([self.state(i) for i in (1, 2, 3)], ["Accepted", "Scheduled", "Sent"])
        self.assertIn(1, mailer.pipeline.mail_status_appids("Accepted"))
        mailer.pipeline.set_mail_template(1, 1)
        mailer.pipeline.set_mail_status(1, "Drafted")
        mailer.pipeline.set_mail_status(1, "Scheduled")
        self.drafts.side_effect = None
        self.assertEqual(mailer.main(), 0)
        self.assertEqual(self.state(1), "Sent")

    def test_missing_draft_requeue_cannot_rewind_a_send_claim(self):
        self.seed(1)
        mailer.pipeline.claim_mail(1, token="owner", message_id="<active@example.com>")
        self.assertFalse(mailer.pipeline.requeue_missing_draft(1))
        self.assertEqual(self.state(1), "Sending")
        self.assertEqual(mailer.pipeline.get_send_attempt(1)[0], "owner")

    def test_missing_draft_is_regenerated_by_cloud_queue_before_reapproval(self):
        self.seed(1)
        self.drafts.return_value = (None, None, None)
        self.assertEqual(mailer.main(), 0)
        self.assertEqual(self.state(1), "Accepted")
        self.send.assert_not_called()
        with patch.object(draft_cloud, "_load_templates", return_value=[(1, "template")]), \
                patch.object(draft_cloud.media_store, "fetch_index", return_value={"1": "folder"}), \
                patch.object(draft_cloud.media_store, "fetch_manifest", return_value={"name": "Game", "mail": ""}), \
                patch.object(draft_cloud, "_draft", return_value="Subject: New\n\nRegenerated"), \
                patch.object(draft_cloud.media_store, "write_manifest") as write:
            self.assertEqual(draft_cloud.run_queue(None, "fake"), 0)
        self.assertEqual(self.state(1), "Drafted")
        self.assertEqual(write.call_args.args[1]["mail"], "Subject: New\n\nRegenerated")
        self.send.assert_not_called()
        mailer.pipeline.set_mail_status(1, "Scheduled")
        self.drafts.return_value = ("New", "Regenerated", "R2:folder")
        self.assertEqual(mailer.main(), 0)
        self.assertEqual(self.state(1), "Sent")

    def test_completed_send_retains_reply_evidence_without_exposing_an_active_claim(self):
        email = self.seed(1)
        self.assertEqual(self.deliver(1, email), "sent")
        self.assertIsNone(mailer.pipeline.get_send_attempt(1))
        evidence = mailer.pipeline.reply_evidence()
        self.assertEqual(evidence[0][:2], (1, email))
        self.assertEqual(evidence[0][2], self.send.call_args.kwargs["message_id"])
        self.assertTrue(evidence[0][3])
        mailer.pipeline.init_tracker()
        self.assertEqual(mailer.pipeline.reply_evidence(), evidence)
        mailer.pipeline.mark_sent(1)
        mailer.pipeline.reset_sending(1, "Scheduled")  # late reset cannot erase evidence
        self.assertEqual(mailer.pipeline.reply_evidence(), evidence)
        mailer.pipeline.set_mail_status(1, "Replied")
        self.assertEqual(mailer.pipeline.reply_evidence(), [])
        with self.assertRaises(RuntimeError):      # a mailed game is never deleted: replies attach to it
            mailer.pipeline.delete_lead(1)
        self.assertEqual(len(self.sql("SELECT * FROM mail_send_attempt")), 1)

    def test_legacy_sent_without_message_id_has_no_reply_evidence(self):
        self.seed(1)
        mailer.pipeline.claim_mail(1)
        mailer.pipeline.mark_sent(1)
        self.seed(2)
        self.sql("UPDATE scrape_tracker SET Mail_status='Sent' WHERE appid=2")
        self.assertEqual(mailer.pipeline.reply_evidence(), [])

    def test_cleanup_failure_cannot_undo_sent_or_stop_other_rows(self):
        self.seed(1)
        self.seed(2)
        self.cleanup.side_effect = RuntimeError("R2 down")
        self.assertEqual(mailer.main(), 0)
        self.assertEqual((self.state(1), self.state(2)), ("Sent", "Sent"))

    def test_runner_deadline_stops_before_claim_and_preserves_remaining_rows(self):
        self.seed(1)
        self.seed(2)
        with patch.dict(os.environ, {"SEND_TIME_BUDGET_SECONDS": "121"}):
            self.assertEqual(mailer.main(), 0)
        self.assertEqual((self.state(1), self.state(2)), ("Sent", "Scheduled"))
        self.send.assert_called_once()

    def test_there_is_no_50_or_100_daily_send_cap(self):
        for appid in range(1, 102):
            self.seed(appid)
        self.assertEqual(mailer.main(), 0)
        self.assertEqual(self.send.call_count, 101)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM scrape_tracker WHERE Mail_status='Sent'"), [(101,)])

    def test_interrupt_during_submission_keeps_sending_and_stops_other_sends(self):
        self.seed(1)
        self.seed(2)
        self.send.side_effect = KeyboardInterrupt()
        self.assertEqual(mailer.main(), 1)
        self.assertEqual((self.state(1), self.state(2)), ("Sending", "Scheduled"))
        self.send.assert_called_once()

    def test_interrupt_during_retry_delay_leaves_known_unsent_row_scheduled(self):
        self.seed(1)
        self.seed(2)
        self.send.side_effect = smtplib.SMTPDataError(451, b"temporary")
        self.sleep.side_effect = KeyboardInterrupt()
        self.assertEqual(mailer.main(), 1)
        self.assertEqual((self.state(1), self.state(2)), ("Scheduled", "Scheduled"))

    def test_failed_gmail_reconciliation_does_not_block_unrelated_mail(self):
        self.seed(1)
        mailer.pipeline.claim_mail(1, token="owner", message_id="<unknown@example.com>")
        self.seed(2)
        with patch.object(mailer.imaplib, "IMAP4_SSL", side_effect=TimeoutError("IMAP down")):
            self.assertEqual(mailer.main(), 1)
        self.assertEqual((self.state(1), self.state(2)), ("Sending", "Sent"))
        self.send.assert_called_once()

    def test_additive_metadata_migration_preserves_existing_rows_and_claims(self):
        email = self.seed(1)
        mailer.pipeline.claim_mail(1, token="owner", message_id="<mail@example.com>", expected_email=email)
        before = self.sql("SELECT * FROM scrape_tracker")
        mailer.pipeline.init_tracker()
        self.assertEqual(self.sql("SELECT * FROM scrape_tracker"), before)
        self.assertEqual(mailer.pipeline.get_send_attempt(1), ("owner", "<mail@example.com>"))
        with self.assertRaises(RuntimeError):      # not while its mail is being sent
            mailer.pipeline.delete_lead(1)
        mailer.pipeline.reset_sending(1, "Scheduled", token="owner")
        mailer.pipeline.delete_lead(1)             # deleting the game drops its attempt too
        self.assertIsNone(mailer.pipeline.get_send_attempt(1))

    def test_bad_verification_cache_is_ignored_instead_of_authorizing_a_send(self):
        email = self.seed(1)
        self.sql("INSERT INTO email_verification_cache (email,result_json) VALUES (?,?)",
                 (email, '{"result":"valid","email":123}'))
        self.assertIsNone(mailer.pipeline.get_email_verification(email))
        self.assertFalse(mailer.pipeline.cache_email_verification(email, {"result": "valid", "email": 123}))

    def test_dry_run_never_claims_sends_or_deletes_media(self):
        self.seed(1)
        self.assertEqual(mailer.main(dry_run=True), 0)
        self.assertEqual(self.state(1), "Scheduled")
        self.assertIsNone(mailer.pipeline.get_send_attempt(1))
        self.send.assert_not_called()
        self.cleanup.assert_not_called()

    def test_missing_email_returns_to_pending_without_deleting_review_media(self):
        self.seed(1)
        self.sql("UPDATE scrape_tracker SET emails=NULL WHERE appid=1")
        self.assertEqual(mailer.main(), 0)
        self.assertEqual(self.state(1), "Pending")
        self.cleanup.assert_not_called()

    def test_missing_email_on_a_triaged_game_returns_to_triaged(self):
        self.seed(1)
        self.sql("UPDATE scrape_tracker SET emails=NULL, triage_decision='pass' WHERE appid=1")
        self.assertEqual(mailer.main(), 0)
        self.assertEqual(self.state(1), "Triaged")
        self.cleanup.assert_not_called()

    def test_scrapers_and_repair_cannot_rewind_an_inflight_send(self):
        self.seed(1)
        mailer.pipeline.claim_mail(1, token="owner", message_id="<pending@example.com>")
        self.sql("UPDATE scrape_tracker SET emails='invalid contact' WHERE appid=1")
        with self.assertRaises(ValueError):
            mailer.pipeline.write_result(1, scrape_status="scraped", emails="other@example.com")
        self.assertEqual(mailer.pipeline.repair_invalid_rows(), [])
        mailer.pipeline.quarantine_unusable(1)
        self.assertEqual(self.state(1), "Sending")
        self.assertEqual(mailer.pipeline.get_send_attempt(1)[0], "owner")

    def test_malformed_r2_records_cannot_be_sent(self):
        for index, manifest in ((["bad"], {}), ({"1": "folder"}, ["bad"]),
                                ({"1": "folder"}, {"mail": 123})):
            with self.subTest(index=index, manifest=manifest), \
                    patch.object(mailer, "_CLOUD", True), \
                    patch.object(mailer.media_store, "fetch_index", return_value=index), \
                    patch.object(mailer.media_store, "fetch_manifest", return_value=manifest):
                with self.assertRaises(mailer.media_store.MediaStoreError):
                    REAL_LOAD(1)
        self.send.assert_not_called()

    def test_non_text_email_values_are_invalid_but_null_is_missing(self):
        for value in (123, b"studio@example.com", {"email": "studio@example.com"}):
            with self.subTest(value=value):
                self.assertEqual(mailer.pipeline.normalize_email(value), "")
                self.assertEqual(mailer.pipeline.email_state(value), "invalid")
        self.assertEqual(mailer.pipeline.email_state(None), "missing")


if __name__ == "__main__":
    unittest.main()


class GmailControlTest(unittest.TestCase):
    def test_gmail_control_needs_a_known_mail_found_by_id_or_recipient(self):
        acct = mailer.Account("me@thaswin.com", "", "google", 20, backend=mailer.gmail_api.GMAIL_API)
        cases = [(None, None, None, False),
                 (("c@x.co", "<c@x>", "2026-12-17 10:00:00"), {"id": "1"}, None, True),
                 (("c@x.co", "<c@x>", "2026-12-17 10:00:00"), None, {"id": "2"}, True),
                 (("c@x.co", "<c@x>", "2026-12-17 10:00:00"), None, None, False)]
        for control, by_id, by_to, expected in cases:
            with self.subTest(control=control, by_id=by_id, by_to=by_to), \
                    patch.object(mailer.pipeline, "sent_control", return_value=control), \
                    patch.object(mailer.gmail_api, "find_message_id", return_value=by_id), \
                    patch.object(mailer.gmail_api, "find_sent", return_value=by_to) as find_sent:
                self.assertEqual(mailer._gmail_control_ok(acct), expected)
                if control and not by_id:
                    self.assertEqual(find_sent.call_args.args[:2], ("me@thaswin.com", "c@x.co"))
