import smtplib
import unittest
from contextlib import closing
from datetime import timedelta
from unittest.mock import patch

import address_probe as probe
import campaign
from test_campaign import CampaignCase

pipeline = campaign.pipeline
CATCH_ALL = {"result": "valid", "reason": "accept_all", "accept_all": True}


def notice(to, action="failed", status="5.1.1", why="550 5.1.1 no such user", quoted="<x@test>", key="<n1@g>"):
    return (f"From: Mail Delivery Subsystem <mailer-daemon@googlemail.com>\nMessage-ID: {key}\n"
            "Subject: Delivery Status Notification\n"
            "Content-Type: multipart/report; boundary=b; report-type=delivery-status\n\n--b\n"
            "Content-Type: text/plain\n\nnot delivered\n--b\nContent-Type: message/delivery-status\n\n"
            f"Reporting-MTA: dns; googlemail.com\n\nFinal-Recipient: rfc822; {to}\nAction: {action}\n"
            f"Status: {status}\nDiagnostic-Code: smtp; {why}\n\n--b\nContent-Type: message/rfc822\n\n"
            f"Message-ID: {quoted}\nSubject: quick question\n\nhi\n--b--\n").encode()


class Mailbox:
    """IMAP and SMTP of the test mailbox."""
    def __init__(self):
        self.mails, self.inbox, self.spam, self.on_send = [], [], [], None

    # SMTP
    def send_message(self, message):
        if self.on_send:
            error, self.on_send = self.on_send, None
            raise error
        self.mails.append(message)
        return {}

    def quit(self):
        pass

    # IMAP
    def list(self):
        return "OK", [b'(\\Sent) "/" "Sent"', b'(\\Junk) "/" "Spam"']

    def select(self, folder, readonly=False):
        assert readonly
        self.folder = folder.strip('"')
        return "OK", [b""]

    def search(self, _charset, *criteria):
        if self.folder == "Sent":
            hits = [i for i, m in enumerate(self.mails) if m["Message-ID"] == criteria[-1].strip('"')]
        else:
            hits = range(len(self.inbox if self.folder == "INBOX" else self.spam))
        return "OK", [b" ".join(str(i).encode() for i in hits)]

    def fetch(self, number, _what):
        return "OK", [(b"", (self.inbox if self.folder == "INBOX" else self.spam)[int(number)])]

    def logout(self):
        pass


class ProbeCase(CampaignCase):
    def setUp(self):
        super().setUp()
        self.box = Mailbox()
        for name, value in (("enabled", lambda: True), ("login", lambda: ("me@test.com", "pw"))):
            p = patch.object(probe, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.clock = probe._now()
        p = patch.object(probe, "_now", lambda: self.clock)
        p.start()
        self.addCleanup(p.stop)

    def verify(self, results):
        return campaign.verify(verifier=object(), verify_one=lambda _v, e: ({"email": e, **results[e]}, False))

    def send(self):
        return probe.send_queued("me@test.com", "pw", connect=lambda *_: self.box, sleep=lambda _s: None)

    def check(self, minutes=0):
        self.clock += timedelta(minutes=minutes)
        probe.check("me@test.com", "pw", connect=lambda *_: self.box)

    def state(self, address):
        return probe.get(address)["status"]

    def events(self, address):
        with closing(pipeline._ro()) as conn:
            return [r[0] for r in conn.execute("SELECT event FROM address_test_log WHERE email=? ORDER BY id", (address,))
                    if r[0] != "read"]

    def game(self, appid, address, status):
        with closing(pipeline._rw()) as conn:
            conn.execute("INSERT INTO scrape_tracker (appid, game_name, emails, Mail_status, scrape_status, triage_decision) "
                         "VALUES (?,?,?,?,'seeded','pass')", (appid, f"Game {appid}", address, status))
            conn.commit()

    def game_status(self, appid):
        with closing(pipeline._ro()) as conn:
            return tuple(conn.execute("SELECT Mail_status, emails, email_issue FROM scrape_tracker WHERE appid=?",
                                      (appid,)).fetchone())


class LeadFlow(ProbeCase):
    def test_a_catch_all_lead_waits_for_the_test_mail_and_is_accepted_without_a_bounce(self):
        self.lead(1, [("jobs@x.co", "Careers"), ("hi@x.co", "Company"), ("press@x.co", "Press")], "Verifying")
        everything = {e: CATCH_ALL for e in ("hi@x.co", "jobs@x.co", "press@x.co")}
        self.assertEqual(self.verify(everything)["testing"], 1)
        self.assertEqual(self.send(), 1)
        # To and Cc share one mail; the address we would not use is left alone
        self.assertEqual([(m["To"], m["Cc"]) for m in self.box.mails], [("jobs@x.co", "hi@x.co")])
        self.check(4)
        self.assertEqual(self.verify(everything)["testing"], 1)
        self.check(2)
        self.assertEqual(self.state("hi@x.co"), "ok")
        self.assertEqual(self.verify(everything)["accepted"], 1)
        self.assertEqual(self.row(1, "mail_status, to_email, cc_email"), ("Accepted", "jobs@x.co", "hi@x.co"))
        self.assertEqual(self.events("hi@x.co"), ["queued", "sending", "sent", "passed"])
        self.assertEqual(self.send(), 0)

    def test_a_confirmed_address_is_used_as_before_without_any_test_mail(self):
        self.lead(1, [("odd@x.co", "Company"), ("hi@x.co", "Company")], "Verifying")
        stats = self.verify({"odd@x.co": {"result": "unknown", "reason": "smtp_421"}, "hi@x.co": {"result": "valid", "reason": "mailbox_exists"}})
        self.assertEqual((stats["accepted"], self.send()), (1, 0))
        self.assertEqual(self.row(1, "to_email"), ("hi@x.co",))

    def test_after_a_bounce_the_next_address_is_tested_and_with_none_left_the_lead_is_bounced(self):
        self.lead(1, [("a@x.co", "Company"), ("b@x.co", "Support")], "Verifying")
        results = {"a@x.co": CATCH_ALL, "b@x.co": {"result": "unknown", "reason": "smtp_unreachable"}}
        self.verify(results); self.send()
        self.box.spam.append(notice("a@x.co"))                    # Gmail files some bounces in Spam
        self.check(1)
        self.assertEqual(self.state("a@x.co"), "bounced")
        self.assertEqual(self.verify(results)["testing"], 1)
        self.send()
        self.assertEqual(self.box.mails[-1]["To"], "b@x.co")
        self.box.inbox.append(notice("b@x.co", key="<n2@g>"))
        self.check(1)
        self.assertEqual(self.verify(results)["bounced"], 1)
        status, to, issue = self.row(1, "mail_status, to_email, email_issue")
        self.assertEqual((status, to), ("Bounced", None))
        self.assertIn("a@x.co (invalid: test mail bounced: 5.1.1", issue)
        self.assertEqual(pipeline.get_email_verification("a@x.co")["result"], "invalid")

    def test_a_spam_refusal_holds_the_lead_and_says_why(self):
        self.lead(1, [("a@x.co", "Company")], "Verifying")
        self.verify({"a@x.co": CATCH_ALL}); self.send()
        self.box.inbox.append(notice("a@x.co", status="5.0.0", why="554 5.7.0 Reject - SPAM. See http://filter"))
        self.check(1)
        self.assertEqual(self.state("a@x.co"), "blocked")
        self.assertEqual(self.verify({})["unverified"], 1)
        status, issue = self.row(1, "mail_status, email_issue")
        self.assertEqual(status, "New")
        self.assertIn("SPAM", issue)

    def test_a_rejected_lead_gets_no_test_mail(self):
        self.lead(1, [("a@x.co", "Company")], "Verifying")
        self.verify({"a@x.co": CATCH_ALL})
        with closing(pipeline._rw()) as conn:
            conn.execute("UPDATE research_campaign SET mail_status='Rejected'")
            conn.commit()
        self.assertEqual((self.send(), self.box.mails, probe.get("a@x.co")), (0, [], None))


    def test_a_catch_all_game_waits_then_is_accepted_or_loses_its_email(self):
        import verify_accepted as va
        self.game(10, "good@x.co", "Verifying")
        self.game(11, "dead@y.co", "Verifying")
        checker = type("V", (), {"verify": lambda _s, e: {"email": e, **CATCH_ALL}})()

        def verify():
            with patch.object(va.EmailVerifier, "from_env", return_value=checker), \
                    patch.object(va.media_store, "write_enabled", return_value=True), \
                    patch.object(va.media_store, "_client", return_value=object()), \
                    patch.object(va, "ensure_media", return_value="ok"):
                self.assertEqual(va.main(), 0)
        verify()
        self.assertEqual([self.game_status(a)[0] for a in (10, 11)], ["Verifying"] * 2)
        self.assertEqual(self.send(), 2)
        self.box.inbox.append(notice("dead@y.co"))
        self.check(6)
        verify()
        self.assertEqual(self.game_status(10)[:2], ("Accepted", "good@x.co"))
        self.assertEqual(self.game_status(11)[:2], ("Triaged", ""))
        self.assertIn('"source": "test"', self.game_status(11)[2])

    def test_a_real_bounce_after_a_passed_test_is_the_newer_answer(self):
        self.lead(1, [("a@x.co", "Company")], "Verifying")
        self.verify({"a@x.co": CATCH_ALL}); self.send(); self.check(6)
        pipeline.cache_email_verification("a@x.co", {"email": "a@x.co", "result": "invalid", "reason": "bounced 5.1.1"})
        self.assertEqual(self.verify({})["no_mail"], 1)


class LateBounces(ProbeCase):
    def landed(self, address="a@x.co", batch=None):
        probe.queue(address, "catch-all", batch)
        self.send()
        self.check(6)
        self.assertEqual(self.state(address), "ok")

    def test_a_delay_notice_holds_the_mail_and_silence_until_day_five_frees_it(self):
        self.scheduled(1, "a@x.co")
        self.landed()
        self.assertIsNone(pipeline.address_hold("a@x.co"))
        self.box.inbox.append(notice("a@x.co", "delayed", "4.4.1", "server did not accept"))
        self.check(60 * 25)
        self.assertEqual(self.state("a@x.co"), "delayed")
        self.assertIn("still trying", pipeline.address_hold("A@x.co"))
        self.assertEqual(self.row(1, "mail_status"), ("Scheduled",))     # held, not moved
        stats = campaign.send(dry_run=True, mailer=type("M", (), {"load_accounts": staticmethod(lambda record: ([1], [1]))}))
        self.assertEqual((stats["sent"], stats["deferred"]), (0, 1))
        self.check(60 * 24 * 4)
        self.assertEqual(self.state("a@x.co"), "ok")
        self.assertIsNone(pipeline.address_hold("a@x.co"))
        self.assertEqual(self.events("a@x.co")[-2:], ["delayed", "cleared"])

    def test_the_bounce_after_three_days_takes_every_unsent_lead_out(self):
        self.scheduled(1, "a@x.co")
        self.scheduled(2, "ok@x.co", cc="a@x.co")
        self.lead(3, [("a@x.co", "Company")], status="Sent", to_email="a@x.co", sent_at="2026-12-20 00:00:00")
        self.game(10, "a@x.co", "Drafted")
        self.game(11, "other-a@x.co", "Drafted")
        self.game(12, "a@x.co", "Sent")
        self.landed()
        self.box.inbox.append(notice("a@x.co", "delayed", "4.4.1", "server did not accept"))
        self.check(60 * 25)
        self.box.inbox.append(notice("a@x.co", "failed", "4.4.1", "server did not accept", key="<n2@g>"))
        self.check(60 * 48)
        self.assertEqual(self.state("a@x.co"), "bounced")
        status, issue = self.row(1, "mail_status, email_issue")
        self.assertEqual(status, "Bounced")
        self.assertIn("could not be reached for days", issue)
        self.assertEqual(self.row(2, "mail_status, to_email, cc_email"), ("Scheduled", "ok@x.co", None))
        self.assertEqual(self.row(3, "mail_status"), ("Bounced",))
        self.assertEqual(self.game_status(10)[:2], ("Triaged", ""))
        self.assertIn('"source": "test"', self.game_status(10)[2])
        self.assertEqual(self.game_status(11)[0], "Drafted")
        self.assertEqual(self.game_status(12)[0], "Sent")
        self.assertEqual(self.events("a@x.co").count("lead"), 4)
        self.check(5)                                                   # the same notices again change nothing
        self.assertEqual(self.events("a@x.co").count("bounced"), 1)

    def test_a_studio_that_answered_our_mail_is_not_marked_bounced(self):
        self.lead(1, [("a@x.co", "Company")], status="Sent", to_email="a@x.co", direct_id=7)
        with closing(pipeline._rw()) as conn:
            conn.execute("INSERT INTO mail_replies (reply_id, appid, mailbox) VALUES ('r', -7, 'me')")
            conn.commit()
        self.landed()
        self.box.inbox.append(notice("a@x.co"))
        self.check(1)
        self.assertEqual(self.row(1, "mail_status"), ("Sent",))

    def test_an_answer_is_kept_and_ends_a_hold(self):
        self.landed()
        mid = self.box.mails[0]["Message-ID"]
        self.box.inbox.append(notice("a@x.co", "delayed", "4.4.1", "x"))
        self.check(60)
        self.box.inbox.append(f"From: Bo <bo@x.co>\nMessage-ID: <r@x>\nIn-Reply-To: {mid}\nSubject: Re: quick question\n\nYes it is".encode())
        self.check(60)
        test = probe.get("a@x.co")
        self.assertEqual(test["status"], "ok")
        self.assertEqual(test["reply"], "reply: Re: quick question | Yes it is")

    def test_a_forwarding_target_that_refuses_holds_the_address_we_wrote_to(self):
        self.landed()
        self.box.inbox.append(notice("owner@gmail.com", quoted=self.box.mails[0]["Message-ID"]))
        self.check(1)
        self.assertEqual(self.state("a@x.co"), "blocked")
        self.assertIn("forwards", probe.get("a@x.co")["detail"])

    def test_a_notice_about_somebody_else_is_ignored(self):
        self.landed()
        self.box.inbox.append(notice("stranger@y.co"))
        self.check(1)
        self.assertEqual(self.state("a@x.co"), "ok")


class Sending(ProbeCase):
    def test_gmails_daily_limit_pauses_and_the_address_is_tried_again_later(self):
        probe.queue("a@x.co", "catch-all")
        self.box.on_send = smtplib.SMTPDataError(550, b"5.4.5 Daily user sending limit exceeded")
        self.assertEqual(self.send(), 0)
        self.assertEqual(self.state("a@x.co"), "queued")
        self.assertTrue(probe.paused())
        self.assertFalse(probe.needs_run())
        self.assertEqual(self.send(), 0)
        self.clock += timedelta(hours=4)
        self.assertTrue(probe.needs_run())
        self.assertEqual(self.send(), 1)

    def test_a_limit_notice_is_not_held_against_the_address(self):
        probe.queue("a@x.co", "catch-all")
        self.send()
        self.box.inbox.append(notice("a@x.co", status="5.4.5", why="You have reached a limit for sending mail"))
        self.check(1)
        self.assertEqual(self.state("a@x.co"), "queued")
        self.assertTrue(probe.paused())

    def test_a_mail_that_left_before_the_connection_dropped_is_never_sent_twice(self):
        probe.queue("a@x.co", "catch-all")
        self.box.on_send = smtplib.SMTPServerDisconnected("gone")
        self.send()
        self.assertEqual(self.state("a@x.co"), "sending")
        sent = type("Mail", (dict,), {})({"Message-ID": probe.get("a@x.co")["message_id"]})
        self.box.mails.append(sent)
        self.assertEqual(self.send(), 0)
        self.check(3)
        self.assertEqual(self.state("a@x.co"), "sending")     # maybe still being sent
        self.check(10)
        self.assertEqual(len(self.box.mails), 1)
        self.assertIn(self.state("a@x.co"), ("waiting", "ok"))

    def test_an_address_is_queued_once_ever(self):
        self.assertTrue(probe.queue("a@x.co", "catch-all"))
        self.assertFalse(probe.queue("A@x.co", "catch-all"))

    def test_run_sends_waits_and_finishes(self):
        probe.queue("a@x.co", "catch-all")
        finished = []

        def later(seconds):
            self.clock += timedelta(seconds=seconds)
        with patch.object(probe, "_smtp", lambda *_: self.box), patch.object(probe, "_imap", lambda *_: self.box), \
                patch.object(probe.send_queued, "__kwdefaults__", {**probe.send_queued.__kwdefaults__, "connect": lambda *_: self.box, "sleep": lambda _s: None}), \
                patch.object(probe.read_mailbox, "__kwdefaults__", {"connect": lambda *_: self.box}):
            self.assertEqual(probe.run(sleep=later, finish=lambda: finished.append(1) or False), 0)
        self.assertEqual((self.state("a@x.co"), finished), ("ok", [1]))

    def test_a_lead_nobody_is_working_on_asks_for_a_run_even_when_its_test_was_another_leads(self):
        self.lead(1, [("a@x.co", "Company")], "Verifying")
        self.lead(2, [("a@x.co", "Company")], "Verifying")
        self.verify({"a@x.co": CATCH_ALL})
        self.send()
        self.assertFalse(probe.needs_run())             # its test is out
        with closing(pipeline._rw()) as conn:
            conn.execute("UPDATE research_campaign SET mail_status='Rejected' WHERE id=1")
            conn.commit()
        self.assertFalse(probe.needs_run())
        self.check(6)
        self.assertTrue(probe.needs_run())
        self.verify({})
        self.assertEqual(self.row(2, "mail_status"), ("Accepted",))
        self.assertFalse(probe.needs_run())

    def test_a_mailbox_that_cannot_be_read_settles_nothing_and_does_not_fail_the_reply_watch(self):
        probe.queue("a@x.co", "catch-all")
        self.send()
        self.clock += timedelta(minutes=30)
        with patch.object(probe, "read_mailbox", side_effect=probe.imaplib.IMAP4.error("no")):
            self.assertEqual(probe.watch(), 0)
        self.assertEqual(self.state("a@x.co"), "waiting")
        self.assertTrue(probe.paused())


class Classify(unittest.TestCase):
    def test_refusals(self):
        for status, why, want in (
                ("5.1.1", "smtp; 550 5.1.1 no such user", "bounced"),
                ("5.1.2", "DNS Error: Domain name not found", "bounced"),
                ("4.4.1", "The recipient server did not accept our requests to connect", "bounced"),
                ("4.4.4", "451 4.4.4 tenant which has no mail-enabled subscriptions", "bounced"),
                ("5.0.0", "smtp; 554 5.7.0 Reject, id=1 - SPAM.", "blocked"),
                ("5.0.0", "smtp; 455 4.7.1 Service unavailable; Client host blocked using RBL", "blocked"),
                ("5.2.2", "552 mailbox full", "blocked")):
            self.assertEqual(probe.classify(status, why), want, why)

    def test_which_results_need_a_test_mail(self):
        self.assertEqual(probe.reason_to_test(CATCH_ALL), "catch-all")
        self.assertEqual(probe.reason_to_test({"result": "valid", "accept_all": "true"}), "catch-all")
        self.assertIn("smtp_421", probe.reason_to_test({"result": "unknown", "reason": "smtp_421"}))
        self.assertIsNone(probe.reason_to_test({"result": "valid", "reason": "mailbox_exists", "accept_all": "false"}))
        self.assertIsNone(probe.reason_to_test({"result": "invalid"}))


if __name__ == "__main__":
    unittest.main()
