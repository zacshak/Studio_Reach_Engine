"""A send run must end, with a stack trace, when one mail hangs.

libsql has no network timeout and holds the GIL while blocked, so a hung Turso call
froze a real send run for hours. The per-mail faulthandler watchdog is the only guard
that still fires then. This runs the real main() loop in a child process with
claim_mail blocked forever and checks that the process exits on its own."""
import os
import subprocess
import sys
import textwrap
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))

CHILD = textwrap.dedent("""
    import sys, threading, types
    import mailer, pipeline
    mailer.MAIL_WATCHDOG_SECONDS = 2
    acct = types.SimpleNamespace(email="a@x.test", ready=True, cap=20, password="p",
                                 smtp=None, name=mailer.SENDER_NAME, oauth=False,
                                 gmail=False, backend="app")
    mailer._load_env = lambda: None
    mailer.load_accounts = lambda record=True: ([acct], [])
    mailer._reconcile_sending = lambda *a: 0
    mailer._load_mail = lambda appid: ("subject", "body", "path")
    mailer._pick_sender = lambda senders, counts: acct
    pipeline.mail_status_emails = lambda status: [(1, "dev@example.com")]
    pipeline.sent_last_24h = lambda: {}
    pipeline.previous_mail_to = lambda *a, **k: None
    pipeline.address_hold = lambda *a: None
    pipeline.claim_mail = lambda *a, **k: threading.Event().wait()   # never answers
    mailer.main()
    print("MAIN RETURNED")
""")


class WatchdogTest(unittest.TestCase):
    def test_hung_mail_ends_the_run_with_a_stack(self):
        proc = subprocess.run([sys.executable, "-c", CHILD], cwd=HERE, capture_output=True,
                              text=True, timeout=60)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertNotIn("MAIN RETURNED", proc.stdout)
        self.assertIn("Timeout", proc.stderr)
        self.assertIn("in _deliver", proc.stderr)

    def test_watchdog_outlasts_a_normal_mail(self):
        import mailer
        self.assertGreater(mailer.MAIL_WATCHDOG_SECONDS,
                           mailer.MAX_GAP + sum(mailer.SMTP_RETRY_DELAYS))


if __name__ == "__main__":
    unittest.main()
