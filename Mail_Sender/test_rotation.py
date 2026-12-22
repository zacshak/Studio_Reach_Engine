import json
import os
import smtplib
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack, closing
from unittest.mock import patch

import mailer


class RotationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        enter = self.stack.enter_context
        enter(patch.dict(os.environ, {
            "GMAIL_USER": "old@gmail.test", "GMAIL_APP_PASSWORD": "oldpw",
            "SENDER_ACCOUNTS": json.dumps({"a@studio.test": "pw a", "b@studio.test": "pwb",
                                           "p@gmail.test": "pwp", "m@ms.test": "pwm"})}, clear=True))
        self.db = os.path.join(self.temp.name, "t.sqlite")
        enter(patch.object(mailer.pipeline, "TURSO_URL", ""))
        enter(patch.object(mailer.pipeline, "DB_PATH", self.db))
        enter(patch.object(mailer.pipeline, "_ensured", False))
        self.sql("CREATE TABLE newly_added (appid INTEGER PRIMARY KEY, success INTEGER, fetched_at TEXT)")
        mailer.pipeline.init_tracker()
        for email, provider, cap in (("a@studio.test", "google", 2), ("b@studio.test", "google", 1),
                                     ("p@gmail.test", "google", 0), ("m@ms.test", "microsoft", 10),
                                     ("nopw@studio.test", "google", 5)):
            self.sql("INSERT INTO sender_accounts (email, provider, daily_cap) VALUES (?,?,?)",
                     (email, provider, cap))
        self.send = enter(patch.object(mailer, "_send"))
        enter(patch.object(mailer, "_delete_media"))
        enter(patch.object(mailer, "_load_mail", return_value=("Subject", "Body", "draft.txt")))
        enter(patch.object(mailer.time, "sleep"))
        enter(patch.object(mailer.time, "monotonic", return_value=1000))
        enter(patch("builtins.print"))

    def sql(self, query, args=()):
        with closing(sqlite3.connect(self.db)) as conn:
            rows = conn.execute(query, args).fetchall()
            conn.commit()
            return rows

    def seed(self, n):
        for appid in range(1, n + 1):
            self.sql("INSERT INTO scrape_tracker (appid,emails,scrape_status,Mail_status) "
                     "VALUES (?,?,'seeded','Scheduled')", (appid, f"s{appid}@example.com"))

    def senders(self):
        return [c.args[0] for c in self.send.call_args_list]

    def test_rotates_within_caps_and_leaves_the_rest_scheduled(self):
        self.seed(5)
        self.assertEqual(mailer.main(), 0)
        self.assertEqual(sorted(self.senders()), ["a@studio.test", "a@studio.test", "b@studio.test"])
        self.assertEqual(self.senders(), ["a@studio.test", "b@studio.test", "a@studio.test"])
        states = [r[0] for r in self.sql("SELECT Mail_status FROM scrape_tracker ORDER BY appid")]
        self.assertEqual(states, ["Sent", "Sent", "Sent", "Scheduled", "Scheduled"])
        log = self.sql("SELECT sender, count(*) FROM mail_send_log GROUP BY sender ORDER BY sender")
        self.assertEqual(log, [("a@studio.test", 2), ("b@studio.test", 1)])
        # Passwords are passed without spaces (Google shows app passwords in groups of 4).
        self.assertEqual(self.send.call_args_list[0].args[1], "pwa")
        # The next run within 24h sends nothing more.
        self.send.reset_mock()
        self.assertEqual(mailer.main(), 0)
        self.send.assert_not_called()

    def test_each_mailbox_keeps_its_own_gap_and_mails_rotate_with_a_short_spacing(self):
        self.seed(3)
        clock = [1000.0]
        waits, sent = [], []

        def sleep(seconds):
            waits.append(seconds)
            clock[0] += seconds
        mailer.time.sleep.side_effect = sleep
        mailer.time.monotonic.side_effect = lambda: clock[0]
        self.send.side_effect = lambda user, *a, **k: sent.append((user, clock[0]))
        with patch.object(mailer, "MIN_GAP", 100), patch.object(mailer, "MAX_GAP", 100), \
                patch.object(mailer, "SPACING_MIN", 10), patch.object(mailer, "SPACING_MAX", 10):
            self.assertEqual(mailer.main(), 0)
        # b follows a after the short spacing; a then waits out the rest of its own gap
        self.assertEqual(waits, [10, 90])
        self.assertEqual(sent, [("a@studio.test", 1000), ("b@studio.test", 1010), ("a@studio.test", 1100)])

    def test_status_shows_why_an_account_is_not_sending(self):
        self.seed(1)
        mailer.main()
        status = dict(self.sql("SELECT email, last_status FROM sender_accounts"))
        # a paused account keeps its last sign-in result; the dashboard shows "paused" from its cap
        self.assertIsNone(status["p@gmail.test"])
        self.assertEqual(status["m@ms.test"], "Microsoft not connected yet")
        self.assertEqual(status["nopw@studio.test"], "no app password in SENDER_ACCOUNTS")
        self.assertEqual(status["a@studio.test"], "ok")

    def test_login_failure_drops_only_that_account(self):
        self.seed(3)
        def send(user, *a, **k):
            if user == "a@studio.test":
                raise mailer.MailNotSubmittedError("auth") from smtplib.SMTPAuthenticationError(535, b"bad")
        self.send.side_effect = send
        self.assertEqual(mailer.main(), 0)
        self.assertEqual(self.senders(), ["a@studio.test", "b@studio.test"])
        states = [r[0] for r in self.sql("SELECT Mail_status FROM scrape_tracker ORDER BY appid")]
        # a's mail went back to Scheduled; b sent the next one and is then at its cap of 1.
        self.assertEqual(states, ["Scheduled", "Sent", "Scheduled"])
        status = dict(self.sql("SELECT email, last_status FROM sender_accounts"))
        self.assertIn("rejected", status["a@studio.test"])

    def test_review_reads_each_senders_inbox_for_its_own_mails(self):
        self.seed(2)
        mailer.main()
        opened = []
        class Imap:
            def __init__(self, host, timeout):
                self.host = host
            def login(self, user, pw):
                opened.append(user)
            def select(self, *a, **k):
                return ("OK", [b"0"])
            def search(self, *a):
                return ("OK", [b""])
            def list(self):
                return ("OK", [b'(\\HasNoChildren) "/" INBOX'])
            def logout(self):
                pass
        with patch.object(mailer.imaplib, "IMAP4_SSL", Imap), \
                patch.object(mailer, "_scan_bounces") as bounces:
            mailer.review()
        scanned = sorted(c.args[0] for c in bounces.call_args_list)
        self.assertEqual(scanned, ["a@studio.test", "b@studio.test", "old@gmail.test", "p@gmail.test"])
        self.assertEqual(sorted(opened), ["a@studio.test", "b@studio.test"])

    def _imap(self, opened, broken=(), flaky=None, replies=()):
        """Fake IMAP: hosts in `broken` always time out; `flaky` fails once with a reset.
        Every login records the user; searches return a reply for appids in `replies`."""
        calls = {"connects": []}
        class Imap:
            def __init__(self, host, timeout):
                calls["connects"].append(host)
                if host in broken:
                    raise TimeoutError("_ssl.c:994: The handshake operation timed out")
                if flaky and host == flaky and calls["connects"].count(host) == 1:
                    raise ConnectionResetError(104, "Connection reset by peer")
                self.host = host
            def login(self, user, pw):
                opened.append(user)
            def select(self, *a, **k):
                return ("OK", [b"0"])
            def search(self, *a):
                return ("OK", [b""])
            def list(self):
                return ("OK", [b'(\\HasNoChildren) "/" INBOX'])
            def logout(self):
                pass
        return Imap, calls

    def _two_inboxes(self):
        # a@ uses imap.gmail.com, the Microsoft account would use outlook; give b@ its own host
        self.seed(2)
        mailer.main()
        hosts = {"a@studio.test": "imap.a.test", "b@studio.test": "imap.b.test"}
        real = mailer.load_accounts
        def load(**kw):
            senders, boxes = real(**kw)
            for box in boxes:
                box.imap = hosts.get(box.email, box.imap)
            return senders, boxes
        return load

    def test_one_unreachable_inbox_does_not_stop_the_others(self):
        load = self._two_inboxes()
        opened = []
        Imap, calls = self._imap(opened, broken={"imap.a.test"})
        with patch.object(mailer, "load_accounts", side_effect=load), \
                patch.object(mailer.imaplib, "IMAP4_SSL", Imap), \
                patch.object(mailer, "_scan_bounces", return_value=True):
            code = mailer.review()
        self.assertEqual(code, 1)                      # the run still shows the failure
        self.assertEqual(opened, ["b@studio.test"])    # b's inbox was checked anyway
        self.assertEqual(calls["connects"].count("imap.a.test"), mailer.IMAP_CONNECT_TRIES)
        printed = " ".join(str(c.args[0]) for c in print.call_args_list if c.args)
        self.assertIn("reply scan failed for a@studio.test", printed)
        self.assertIn("NOT CHECKED: a@studio.test: reply scan failed", printed)

    def test_a_brief_network_drop_is_retried_and_succeeds(self):
        load = self._two_inboxes()
        opened = []
        Imap, calls = self._imap(opened, flaky="imap.a.test")
        with patch.object(mailer, "load_accounts", side_effect=load), \
                patch.object(mailer.imaplib, "IMAP4_SSL", Imap), \
                patch.object(mailer, "_scan_bounces", return_value=True):
            code = mailer.review()
        self.assertEqual(code, 0)
        self.assertEqual(sorted(opened), ["a@studio.test", "b@studio.test"])
        self.assertEqual(calls["connects"].count("imap.a.test"), 2)
        mailer.time.sleep.assert_any_call(mailer.IMAP_RETRY_SECONDS[0])

    def test_failed_bounce_scan_is_reported_but_replies_are_still_checked(self):
        load = self._two_inboxes()
        opened = []
        Imap, _ = self._imap(opened)
        with patch.object(mailer, "load_accounts", side_effect=load), \
                patch.object(mailer.imaplib, "IMAP4_SSL", Imap), \
                patch.object(mailer, "_scan_bounces", side_effect=lambda user, *a: user != "old@gmail.test"):
            code = mailer.review()
        self.assertEqual(code, 1)
        self.assertEqual(sorted(opened), ["a@studio.test", "b@studio.test"])
        printed = " ".join(str(c.args[0]) for c in print.call_args_list if c.args)
        self.assertIn("old@gmail.test: bounce scan failed", printed)

    def test_scan_bounces_reports_which_mailbox_failed(self):
        with patch("bounces.process", side_effect=TimeoutError("handshake timed out")):
            self.assertFalse(mailer._scan_bounces("x@studio.test", "pw"))
        with patch("bounces.process", return_value={"bounces": 0}):
            self.assertTrue(mailer._scan_bounces("x@studio.test", "pw"))
        printed = " ".join(str(c.args[0]) for c in print.call_args_list if c.args)
        self.assertIn("bounce scan failed for x@studio.test [app_password]: handshake timed out", printed)
        self.assertIn("bounces (x@studio.test)", printed)

    def test_scan_bounces_reconnects_and_retries_a_dropped_database_once(self):
        drop = RuntimeError("Hrana: `http error: `connection closed before message completed``")
        with patch("bounces.process", side_effect=[drop, {"bounces": 1}]) as process, \
                patch.object(mailer.pipeline, "reconnect") as reconnect:
            self.assertTrue(mailer._scan_bounces("x@studio.test", "pw"))
        self.assertEqual(process.call_count, 2)
        reconnect.assert_called_once()
        with patch("bounces.process", side_effect=[drop, drop]) as process, \
                patch.object(mailer.pipeline, "reconnect") as reconnect:
            self.assertFalse(mailer._scan_bounces("x@studio.test", "pw"))
        self.assertEqual((process.call_count, reconnect.call_count), (2, 2))
        with patch("bounces.process", side_effect=ValueError("bad bounce")) as process, \
                patch.object(mailer.pipeline, "reconnect"):
            self.assertFalse(mailer._scan_bounces("x@studio.test", "pw"))
        self.assertEqual(process.call_count, 1)   # not a database drop: no retry

    def test_bounce_scanner_retries_then_gives_up(self):
        import bounces
        attempts = []
        def connect(host, timeout):
            attempts.append(host)
            raise TimeoutError("timed out")
        with patch.object(bounces.imaplib, "IMAP4_SSL", side_effect=connect), \
                patch.object(bounces.time, "sleep") as sleep:
            with self.assertRaises(TimeoutError):
                bounces._imap_connect("outlook.office365.com")
        self.assertEqual(len(attempts), bounces.IMAP_CONNECT_TRIES)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], list(bounces.IMAP_RETRY_SECONDS))

    def test_check_accounts_logs_in_without_sending(self):
        from unittest.mock import Mock
        smtp, imap = Mock(), Mock()
        def login(user, pw):
            if user == "b@studio.test":
                raise smtplib.SMTPAuthenticationError(535, b"bad")
        smtp.login.side_effect = login
        with patch.object(mailer.smtplib, "SMTP", return_value=smtp), \
                patch.object(mailer.imaplib, "IMAP4_SSL", return_value=imap), \
                patch.object(mailer.ssl, "create_default_context"):
            self.assertEqual(mailer.check_accounts(), 1)
        smtp.send_message.assert_not_called()
        status = dict(self.sql("SELECT email, last_status FROM sender_accounts"))
        self.assertEqual(status["a@studio.test"], "ok (login checked)")
        self.assertIn("login failed", status["b@studio.test"])
        self.assertEqual(status["m@ms.test"], "Microsoft not connected yet")
        self.assertEqual(status["nopw@studio.test"], "no app password in SENDER_ACCOUNTS")


if __name__ == "__main__":
    unittest.main()
