import os
import smtplib
import tempfile
import time
import unittest
from contextlib import closing
from unittest.mock import Mock, patch

import address_probe
import campaign
import mailer

pipeline = campaign.pipeline


class Fake:
    """Stands in for mailer: records sends, hands out accounts."""
    MIN_GAP, MAX_GAP = 1, 1
    MailNotSubmittedError = mailer.MailNotSubmittedError
    gmail_api = mailer.gmail_api
    _pick_sender = staticmethod(mailer._pick_sender)

    def __init__(self, accounts, fail=None):
        self.accounts, self.sent, self.fail = accounts, [], fail

    def load_accounts(self, record=False):
        return list(self.accounts), list(self.accounts)

    def _send(self, user, password, to, subject, body, *, message_id=None, cc=None, **_):
        if self.fail:
            raise self.fail
        self.sent.append(dict(sender=user, to=to, cc=cc, subject=subject, body=body, message_id=message_id))


def account(email, cap):
    return mailer.Account(email, "pw", "google", cap, backend=mailer.gmail_api.APP_PASSWORD)


class CampaignCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        for target, name, value in ((pipeline, "TURSO_URL", ""), (pipeline, "_ensured", False),
                                    (pipeline, "DB_PATH", os.path.join(self.temp.name, "t.sqlite")),
                                    (campaign, "_ready", None)):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        import sqlite3
        with closing(sqlite3.connect(pipeline.DB_PATH)) as conn:
            conn.execute("CREATE TABLE newly_added (appid INTEGER PRIMARY KEY, success INTEGER, fetched_at TEXT)")
            conn.commit()
        pipeline.init_tracker()
        campaign.ensure_schema()

    def lead(self, lead_id, addresses, status="New", **cols):
        with closing(pipeline._rw()) as conn:
            conn.execute("INSERT INTO research_campaign (strategy, id, studio, best_email, mail_status) "
                         "VALUES ('strategy18', ?, ?, ?, ?)", (lead_id, f"Studio {lead_id}", addresses[0][0], status))
            for i, (email, kind) in enumerate(addresses):
                conn.execute("INSERT INTO research_campaign_email (strategy, id, position, email, email_type) "
                             "VALUES ('strategy18', ?, ?, ?, ?)", (lead_id, i, email, kind))
            for name, value in cols.items():
                conn.execute(f"UPDATE research_campaign SET {name}=? WHERE id=?", (value, lead_id))
            conn.commit()

    def row(self, lead_id, columns):
        with closing(pipeline._ro()) as conn:
            return conn.execute(f"SELECT {columns} FROM research_campaign WHERE id=?", (lead_id,)).fetchone()

    def scheduled(self, lead_id, to, cc=None):
        self.lead(lead_id, [(to, "Company")], status="Scheduled", to_email=to, cc_email=cc,
                  mail_subject=f"Hi {lead_id}", mail_body="Body", status_at=f"2026-12-16 00:00:{lead_id:02d}")


class ChooseRecipients(unittest.TestCase):
    def test_placeholder_addresses_are_never_picked_even_when_verified(self):
        to, cc = campaign.choose_recipients([
            ("you@studio.com", "Company", "valid"), ("hello@studio.co", "Company", "valid"),
            ("you@somewhere.com", "Personal/named", "valid"), ("jobs@studio.co", "Careers", "valid")])
        self.assertEqual((to, cc), ("hello@studio.co", "jobs@studio.co"))
        self.assertEqual(campaign.choose_recipients([("name@example.com", "Company", "valid")]), (None, None))

    def test_placeholder_detection(self):
        fake = ["you@somewhere.com", "you@studio.com", "name@example.com", "Your.Name@x.co", "john.doe@gmail.com",
                "a1@o4.ingest.sentry.io", "abc@sentry.wixpress.com", "logo@2x.png", "x@y.test", "hi@yoursite.games",
                "example@gmail.com", "your@comms.channel"]
        real = ["info@hedgerowgames.com", "john@spikepitgames.com", "me@coolstudio.com", "team@email.com",
                "hello@thecompany.com", "contact@domainstudio.com", "youssef@studio.co", "users@x.co", "", "not-an-email"]
        self.assertEqual([e for e in fake if not campaign.placeholder_email(e)], [])
        self.assertEqual([e for e in real if campaign.placeholder_email(e)], [])

    def test_to_is_first_valid_and_cc_is_first_other_valid_of_an_allowed_type(self):
        to, cc = campaign.choose_recipients([
            ("a@x.co", "Company", "invalid"), ("support@x.co", "Support", "valid"),
            ("legal@x.co", "Legal/privacy", "valid"), ("press@x.co", "Press", "valid"),
            ("jobs@x.co", "Careers", "valid"), ("amy@x.co", "Personal/named", "valid")])
        self.assertEqual((to, cc), ("support@x.co", "jobs@x.co"))

    def test_no_cc_when_only_support_legal_or_press_remain(self):
        self.assertEqual(campaign.choose_recipients([
            ("a@x.co", "Company", "valid"), ("support@x.co", "Support", "valid"),
            ("legal@x.co", "Legal/privacy", "valid")]), ("a@x.co", None))

    def test_unknown_addresses_are_not_used(self):
        self.assertEqual(campaign.choose_recipients([("a@x.co", "Company", "unknown")]), (None, None))

    def test_label(self):
        self.assertEqual(campaign.campaign_label("strategy18"), "Strategy 18")


class Verify(CampaignCase):
    def run_verify(self, results):
        return campaign.verify(verifier=object(), verify_one=lambda _v, email: (
            {"email": email, "result": results[email], "reason": "r"}, False))

    def test_a_placeholder_is_dropped_without_asking_the_verifier(self):
        self.lead(9, [("you@studio.com", "Company"), ("hello@real.co", "Company"), ("you@somewhere.com", "Careers")], "Verifying")
        asked = []
        stats = campaign.verify(verifier=object(), verify_one=lambda _v, email: (
            asked.append(email) or {"email": email, "result": "valid", "reason": "accept_all"}, False))
        self.assertEqual(stats["accepted"], 1)
        self.assertEqual(asked, ["hello@real.co"])
        status, to, cc, issue = self.row(9, "mail_status, to_email, cc_email, email_issue")
        self.assertEqual((status, to, cc), ("Accepted", "hello@real.co", None))
        self.assertIn("you@studio.com (invalid: placeholder address)", issue)

    def test_failed_addresses_are_dropped_and_the_lead_goes_on_with_the_rest(self):
        self.lead(1, [("dead@x.co", "Company"), ("amy@x.co", "Personal/named"), ("jobs@x.co", "Careers")], "Verifying")
        stats = self.run_verify({"dead@x.co": "invalid", "amy@x.co": "valid", "jobs@x.co": "valid"})
        self.assertEqual(stats["accepted"], 1)
        status, to, cc, issue = self.row(1, "mail_status, to_email, cc_email, email_issue")
        self.assertEqual((status, to, cc), ("Accepted", "amy@x.co", "jobs@x.co"))
        self.assertIn("dead@x.co", issue)

    def test_no_working_address_returns_the_lead_to_new_with_the_reason(self):
        self.lead(2, [("dead@x.co", "Company")], "Verifying")
        self.lead(3, [("maybe@x.co", "Company")], "Verifying")
        stats = self.run_verify({"dead@x.co": "invalid", "maybe@x.co": "unknown"})
        self.assertEqual((stats["no_mail"], stats["unverified"]), (1, 1))
        self.assertEqual(self.row(2, "mail_status, to_email")[0:2], ("New", None))
        self.assertTrue(self.row(2, "email_issue")[0].startswith("No working address"))
        self.assertTrue(self.row(3, "email_issue")[0].startswith("Could not verify"))

    def test_leads_not_in_verifying_are_untouched(self):
        self.lead(4, [("a@x.co", "Company")], "New")
        self.assertEqual(sum(self.run_verify({}).values()), 0)
        self.assertEqual(self.row(4, "mail_status")[0], "New")


class Send(CampaignCase):
    def send(self, fake, **kwargs):
        return campaign.send(mailer=fake, sleep=lambda _s: None, **kwargs)

    def test_sends_with_cc_registers_reply_tracking_and_counts_against_the_cap(self):
        self.scheduled(1, "amy@x.co", "jobs@x.co")
        fake = Fake([account("me@mail.co", 20)])
        stats = self.send(fake)
        self.assertEqual(stats["sent"], 1)
        self.assertEqual((fake.sent[0]["to"], fake.sent[0]["cc"]), ("amy@x.co", "jobs@x.co"))
        status, sender, direct = self.row(1, "mail_status, sender, direct_id")
        self.assertEqual((status, sender), ("Sent", "me@mail.co"))
        threads = pipeline.direct_threads()
        self.assertEqual((threads[0][0], threads[0][1], threads[0][4]), (-direct, "amy@x.co", "me@mail.co"))
        self.assertEqual(pipeline.sent_last_24h(), {"me@mail.co": 1})
        with closing(pipeline._ro()) as conn:
            self.assertEqual(conn.execute("SELECT campaign, note FROM direct_outreach").fetchone(),
                             ("Strategy 18", "cc jobs@x.co"))

    def campaign_row(self, strategy, name, status="Active"):
        with closing(pipeline._rw()) as conn:
            conn.execute("INSERT INTO campaigns (strategy, name, status) VALUES (?,?,?) ON CONFLICT(strategy) "
                         "DO UPDATE SET name=excluded.name, status=excluded.status", (strategy, name, status))
            conn.commit()

    def other_lead(self, strategy, lead_id, to):
        with closing(pipeline._rw()) as conn:
            conn.execute("INSERT INTO research_campaign (strategy, id, studio, best_email, mail_status, to_email, "
                         "mail_subject, mail_body, status_at, custom) VALUES (?,?,?,?,'Scheduled',?,?,'Body',"
                         "'2026-12-16 00:00:00','{\"country\":\"Germany\"}')",
                         (strategy, lead_id, f"Publisher {lead_id}", to, to, f"Hello {lead_id}"))
            conn.commit()

    def status_of(self, strategy, lead_id):
        with closing(pipeline._ro()) as conn:
            return conn.execute("SELECT mail_status FROM research_campaign WHERE strategy=? AND id=?",
                                (strategy, lead_id)).fetchone()[0]

    def test_a_paused_or_completed_campaign_keeps_its_approved_mails_and_the_others_still_send(self):
        self.scheduled(1, "amy@x.co")
        self.other_lead("pubs", 1, "bob@pub.co")
        self.other_lead("done", 1, "cat@done.co")
        self.campaign_row("pubs", "Publishers", "Paused")
        self.campaign_row("done", "Finished", "Completed")
        fake = Fake([account("me@mail.co", 20)])
        stats = self.send(fake)
        self.assertEqual(stats["sent"], 1)
        self.assertEqual([m["to"] for m in fake.sent], ["amy@x.co"])
        self.assertEqual((self.status_of("strategy18", 1), self.status_of("pubs", 1), self.status_of("done", 1)),
                         ("Sent", "Scheduled", "Scheduled"))
        # resumed: its mail goes out on the next run, registered under the campaign's own name
        self.campaign_row("pubs", "Publishers", "Active")
        self.assertEqual(self.send(fake)["sent"], 1)
        self.assertEqual(fake.sent[-1]["to"], "bob@pub.co")
        self.assertEqual((self.status_of("pubs", 1), self.status_of("done", 1)), ("Sent", "Scheduled"))
        with closing(pipeline._ro()) as conn:
            self.assertEqual(conn.execute("SELECT campaign FROM direct_outreach ORDER BY id").fetchall(),
                             [("Strategy 18",), ("Publishers",)])

    def test_the_schema_step_adds_the_campaigns_table_and_custom_column_to_an_older_database(self):
        with closing(pipeline._rw()) as conn:
            conn.execute("DROP TABLE campaigns")
            conn.execute("ALTER TABLE research_campaign DROP COLUMN custom")
            conn.commit()
        campaign._ready = None
        self.scheduled(1, "amy@x.co")          # lead() works on the older shape
        campaign.ensure_schema()
        with closing(pipeline._ro()) as conn:
            self.assertIn("custom", [c[1] for c in conn.execute("PRAGMA table_info(research_campaign)")])
            self.assertEqual(conn.execute("SELECT count(*) FROM campaigns").fetchone()[0], 0)
        self.assertEqual([lead["id"] for lead in campaign.scheduled_leads()], [1])

    def test_stops_when_every_account_is_at_its_cap(self):
        for i in (1, 2, 3):
            self.scheduled(i, f"a{i}@x.co")
        fake = Fake([account("me@mail.co", 2)])
        stats = self.send(fake)
        self.assertEqual((stats["sent"], len(fake.sent)), (2, 2))
        self.assertEqual([self.row(i, "mail_status")[0] for i in (1, 2, 3)], ["Sent", "Sent", "Scheduled"])

    def test_steam_mails_already_sent_today_use_up_the_same_cap(self):
        self.scheduled(1, "a1@x.co")
        with closing(pipeline._rw()) as conn:
            conn.execute("INSERT INTO mail_send_log (appid, sender) VALUES (10, 'me@mail.co')")
            conn.commit()
        fake = Fake([account("me@mail.co", 1)])
        self.assertEqual(self.send(fake)["sent"], 0)
        self.assertEqual(self.row(1, "mail_status")[0], "Scheduled")

    def test_dry_run_sends_nothing_and_changes_nothing(self):
        self.scheduled(1, "a1@x.co")
        fake = Fake([account("me@mail.co", 5)])
        self.send(fake, dry_run=True)
        self.assertEqual((fake.sent, self.row(1, "mail_status")[0]), ([], "Scheduled"))

    def test_a_permanent_rejection_returns_the_mail_to_drafted_and_a_temporary_one_to_scheduled(self):
        self.scheduled(1, "a1@x.co")
        fake = Fake([account("me@mail.co", 5)], fail=smtplib.SMTPResponseException(550, b"no"))
        self.assertEqual(self.send(fake)["rejected"], 1)
        self.assertEqual(self.row(1, "mail_status, sender"), ("Drafted", None))
        self.scheduled(2, "a2@x.co")
        fake = Fake([account("me@mail.co", 5)], fail=smtplib.SMTPResponseException(451, b"later"))
        self.assertEqual(self.send(fake)["deferred"], 1)
        self.assertEqual(self.row(2, "mail_status")[0], "Scheduled")

    def test_an_unexplained_failure_leaves_the_mail_in_sending_and_stops_the_run(self):
        self.scheduled(1, "a1@x.co")
        self.scheduled(2, "a2@x.co")
        fake = Fake([account("me@mail.co", 5)], fail=OSError("connection dropped"))
        self.assertEqual(self.send(fake)["uncertain"], 1)
        self.assertEqual([self.row(i, "mail_status")[0] for i in (1, 2)], ["Sending", "Scheduled"])
        campaign.resolve_sending("strategy18", 1, "retry")
        self.assertEqual(self.row(1, "mail_status")[0], "Scheduled")

    def test_a_dropped_connection_benches_that_mailbox_and_the_others_carry_on(self):
        for i in (1, 2, 3):
            self.scheduled(i, f"a{i}@x.co")

        class Flaky(Fake):
            def _send(self, user, *args, **kwargs):
                if user == "bad@mail.co":
                    raise OSError("connection dropped")
                return super()._send(user, *args, **kwargs)

        fake = Flaky([account("bad@mail.co", 20), account("good@mail.co", 5)])
        stats = self.send(fake)
        self.assertEqual((stats["uncertain"], stats["sent"]), (1, 2))
        self.assertEqual({m["sender"] for m in fake.sent}, {"good@mail.co"})
        self.assertEqual([self.row(i, "mail_status")[0] for i in (1, 2, 3)], ["Sending", "Sent", "Sent"])

    def test_repeated_dropped_connections_end_the_run(self):
        for i in range(1, 6):
            self.scheduled(i, f"a{i}@x.co")
        accounts = [account(f"m{i}@mail.co", 5) for i in range(5)]
        stats = self.send(Fake(accounts, fail=OSError("down")))
        self.assertEqual(stats["uncertain"], campaign.MAX_UNCERTAIN_PER_RUN)
        self.assertEqual(self.row(5, "mail_status")[0], "Scheduled")

    def stuck(self, lead_id, to, sender, message_id):
        self.scheduled(lead_id, to)
        lead = dict(strategy="strategy18", id=lead_id, to=to, cc=None, subject=f"Hi {lead_id}", body="Body")
        self.assertTrue(campaign.claim(lead, token="tok", message_id=message_id, sender=sender))

    def gmail_fake(self, accounts, found_id=None, found_sent=None):
        fake = Fake(accounts)
        fake.gmail_api = Mock(find_message_id=Mock(return_value=found_id),
                              find_sent=Mock(return_value=found_sent))
        return fake

    def test_a_mail_stuck_in_sending_found_in_sent_is_marked_sent_without_failing_the_run(self):
        ws = mailer.Account("me@thaswin.com", "", "google", 20, backend=mailer.gmail_api.GMAIL_API)
        self.stuck(1, "a1@x.co", "me@thaswin.com", "<ours@thaswin.com>")
        fake = self.gmail_fake([ws], found_id={"id": "g1"})
        stats = self.send(fake)
        self.assertEqual((stats["uncertain"], stats["needs_review"]), (0, 0))
        self.assertEqual(self.row(1, "mail_status")[0], "Sent")
        self.assertEqual(fake.sent, [])
        fake.gmail_api.find_message_id.assert_called_with("me@thaswin.com", "<ours@thaswin.com>")

    def test_a_mail_stuck_in_sending_not_in_sent_is_left_for_review_and_never_resent(self):
        ws = mailer.Account("me@thaswin.com", "", "google", 20, backend=mailer.gmail_api.GMAIL_API)
        self.stuck(1, "a1@x.co", "me@thaswin.com", "<ours@thaswin.com>")
        fake = self.gmail_fake([ws])
        stats = self.send(fake)
        self.assertEqual((stats["uncertain"], stats["needs_review"]), (0, 1))
        self.assertEqual(self.row(1, "mail_status")[0], "Sending")
        self.assertEqual(fake.gmail_api.find_sent.call_args.args[1], "a1@x.co")

    def age(self, lead_id, minutes):
        with closing(pipeline._rw()) as conn:
            conn.execute("UPDATE research_campaign SET send_started_at=datetime('now', ?) WHERE id=?",
                         (f"-{minutes} minutes", lead_id))
            conn.commit()

    def test_an_old_stuck_mail_proven_absent_from_sent_goes_back_to_scheduled(self):
        ws = mailer.Account("me@thaswin.com", "", "google", 20, backend=mailer.gmail_api.GMAIL_API)
        self.stuck(1, "a1@x.co", "me@thaswin.com", "<ours@thaswin.com>")
        self.age(1, campaign.RETRY_AFTER_MINUTES + 5)
        fake = self.gmail_fake([ws])
        fake._gmail_control_ok = Mock(return_value=False)
        self.assertEqual(self.send(fake)["needs_review"], 1)   # search not proven: hands off
        self.assertEqual(self.row(1, "mail_status")[0], "Sending")
        fake._gmail_control_ok = Mock(return_value=True)
        stats = self.send(fake)
        self.assertEqual((stats["uncertain"], stats["needs_review"]), (0, 0))
        self.assertEqual(self.row(1, "mail_status, sender, message_id, send_token"),
                         ("Scheduled", None, None, None))
        fake._gmail_control_ok.assert_called_once_with(ws)

    def test_an_old_stuck_mail_stays_in_sending_when_sent_cannot_be_checked(self):
        ws = mailer.Account("me@thaswin.com", "", "google", 20, backend=mailer.gmail_api.GMAIL_API)
        self.stuck(1, "a1@x.co", "me@thaswin.com", "<ours@thaswin.com>")
        self.age(1, 600)
        fake = self.gmail_fake([ws])
        fake.gmail_api.find_message_id.side_effect = OSError("google down")
        self.assertEqual(self.send(fake)["needs_review"], 1)
        self.assertEqual(self.row(1, "mail_status")[0], "Sending")
        gone = self.gmail_fake([account("other@mail.co", 5)])
        self.assertEqual(self.send(gone)["needs_review"], 1)
        self.assertEqual(self.row(1, "mail_status")[0], "Sending")

    def test_an_old_stuck_imap_mail_needs_a_clean_search_before_retry(self):
        box = account("me@mail.co", 5)
        self.stuck(1, "a1@x.co", "me@mail.co", "<ours@mail.co>")
        self.age(1, 600)
        imap = Mock()
        imap.search.return_value = ("NO", [b"busy"])
        fake = Fake([box])
        fake._open_sent = Mock(return_value=imap)
        fake._imap_since = mailer._imap_since
        fake._has_message_id = mailer._has_message_id
        fake._imap_control_ok = Mock(return_value=True)
        self.assertEqual(self.send(fake)["needs_review"], 1)
        self.assertEqual(self.row(1, "mail_status")[0], "Sending")
        imap.search.return_value = ("OK", [b""])
        fake._imap_control_ok = Mock(return_value=False)
        self.assertEqual(self.send(fake)["needs_review"], 1)
        self.assertEqual(self.row(1, "mail_status")[0], "Sending")
        fake._imap_control_ok = Mock(return_value=True)
        self.assertEqual(self.send(fake)["needs_review"], 0)
        self.assertEqual(self.row(1, "mail_status")[0], "Scheduled")

    def test_each_mailbox_keeps_its_own_gap_and_mails_rotate_with_a_short_spacing(self):
        for i in (1, 2, 3):
            self.scheduled(i, f"a{i}@x.co")
        fake = Fake([account("a@mail.co", 5), account("b@mail.co", 5)])
        fake.MIN_GAP = fake.MAX_GAP = 100
        fake.SPACING_MIN = fake.SPACING_MAX = 10
        waits = []
        stats = campaign.send(mailer=fake, sleep=waits.append)
        self.assertEqual(stats["sent"], 3)
        # second mail: the other mailbox, after the short spacing; third: a mailbox must
        # wait out its own gap (time does not pass in this test)
        self.assertEqual(waits, [10, 100])
        self.assertEqual([m["sender"] for m in fake.sent][:2], ["a@mail.co", "b@mail.co"])

    def test_the_first_mail_after_the_steam_send_keeps_the_full_gap(self):
        for i in (1, 2):
            self.scheduled(i, f"a{i}@x.co")
        fake = Fake([account("a@mail.co", 5), account("b@mail.co", 5)])
        fake.MIN_GAP = fake.MAX_GAP = 100
        fake.SPACING_MIN = fake.SPACING_MAX = 10
        waits = []
        campaign.send(mailer=fake, sleep=waits.append, wait_first=True)
        self.assertEqual(waits, [100, 10])

    def test_an_empty_draft_goes_back_to_accepted(self):
        self.scheduled(1, "a1@x.co")
        with closing(pipeline._rw()) as conn:
            conn.execute("UPDATE research_campaign SET mail_body='' WHERE id=1")
            conn.commit()
        fake = Fake([account("me@mail.co", 5)])
        self.send(fake)
        self.assertEqual((fake.sent, self.row(1, "mail_status")[0]), ([], "Accepted"))

    def test_mark_sent_twice_logs_one_send(self):
        self.scheduled(1, "a1@x.co")
        self.send(Fake([account("me@mail.co", 5)]))
        campaign.mark_sent("strategy18", 1)
        self.assertEqual(pipeline.sent_last_24h(), {"me@mail.co": 1})


class SendSafety(CampaignCase):
    """Cases an independent review found: none of them may send a mail twice or lose its record."""

    def send(self, fake, **kwargs):
        return campaign.send(mailer=fake, sleep=lambda _s: None, **kwargs)

    def test_cc_refused_but_to_accepted_is_sent_once_and_never_resent(self):
        self.scheduled(1, "amy@x.co", "jobs@x.co")
        fake = Fake([account("me@mail.co", 5)],
                    fail=smtplib.SMTPRecipientsRefused({"jobs@x.co": (451, b"try later")}))
        self.assertEqual(self.send(fake)["sent"], 1)
        status, issue, direct = self.row(1, "mail_status, email_issue, direct_id")
        self.assertEqual(status, "Sent")
        self.assertIn("Refused at send: jobs@x.co", issue)
        self.assertIsNotNone(direct)
        fake.fail = None
        self.assertEqual(self.send(fake)["sent"], 0)
        self.assertEqual(fake.sent, [], "a second run must not mail the studio again")
        self.assertEqual(pipeline.sent_last_24h(), {"me@mail.co": 1})

    def test_to_refused_but_cc_accepted_is_also_sent_once(self):
        self.scheduled(1, "amy@x.co", "jobs@x.co")
        fake = Fake([account("me@mail.co", 5)],
                    fail=smtplib.SMTPRecipientsRefused({"<Amy@X.co>": (550, b"no such user")}))
        self.assertEqual(self.send(fake)["sent"], 1)
        self.assertIn("Refused at send: amy@x.co", self.row(1, "email_issue")[0])

    def test_every_recipient_refused_is_not_sent(self):
        self.scheduled(1, "amy@x.co", "jobs@x.co")
        fake = Fake([account("me@mail.co", 5)], fail=smtplib.SMTPRecipientsRefused(
            {"amy@x.co": (550, b"no"), "jobs@x.co": (550, b"no")}))
        self.assertEqual(self.send(fake)["rejected"], 1)
        self.assertEqual(self.row(1, "mail_status, direct_id"), ("Drafted", None))
        self.assertEqual(pipeline.sent_last_24h(), {})

    def test_bookkeeping_lost_by_a_database_error_is_finished_on_the_retry(self):
        self.scheduled(1, "amy@x.co")
        lead = campaign.scheduled_leads()[0]
        self.assertTrue(campaign.claim(lead, token="t", message_id="<m1@mail.co>", sender="me@mail.co"))
        # the state an interrupted older version could leave behind: Sent, nothing registered
        with closing(pipeline._rw()) as conn:
            conn.execute("UPDATE research_campaign SET mail_status='Sent', sent_at=CURRENT_TIMESTAMP WHERE id=1")
            conn.commit()
        self.assertEqual((pipeline.direct_threads(), pipeline.sent_last_24h()), ([], {}))
        campaign.mark_sent("strategy18", 1)
        self.assertEqual(len(pipeline.direct_threads()), 1)
        self.assertEqual(pipeline.sent_last_24h(), {"me@mail.co": 1})
        campaign.mark_sent("strategy18", 1)
        campaign.resolve_sending("strategy18", 1, "sent")
        self.assertEqual(len(pipeline.direct_threads()), 1)
        self.assertEqual(pipeline.sent_last_24h(), {"me@mail.co": 1})

    def test_a_failure_inside_mark_sent_leaves_nothing_half_done(self):
        self.scheduled(1, "amy@x.co")
        lead = campaign.scheduled_leads()[0]
        campaign.claim(lead, token="t", message_id="<m1@mail.co>", sender="me@mail.co")
        with patch.object(pipeline, "_utc_seconds", side_effect=RuntimeError("database went away")):
            with self.assertRaises(RuntimeError):
                campaign.mark_sent("strategy18", 1, token="t")
        self.assertEqual(self.row(1, "mail_status, direct_id"), ("Sending", None), "rolled back as a whole")
        self.assertEqual(pipeline.sent_last_24h().get("me@mail.co"), None)
        campaign.mark_sent("strategy18", 1, token="t")
        self.assertEqual(self.row(1, "mail_status")[0], "Sent")
        self.assertEqual(len(pipeline.direct_threads()), 1)

    def test_a_draft_changed_after_it_was_read_is_not_sent(self):
        self.scheduled(1, "amy@x.co")
        lead = campaign.scheduled_leads()[0]
        with closing(pipeline._rw()) as conn:    # the owner redrafted and approved again meanwhile
            conn.execute("UPDATE research_campaign SET mail_body='A newer body' WHERE id=1")
            conn.commit()
        fake = Fake([account("me@mail.co", 5)])
        self.assertEqual(campaign.deliver(lead, fake.accounts[0], fake), "skipped")
        self.assertEqual((fake.sent, self.row(1, "mail_status")[0]), ([], "Scheduled"))
        self.assertEqual(self.send(fake)["sent"], 1)
        self.assertEqual(fake.sent[0]["body"], "A newer body")

    def test_a_lead_with_no_usable_recipient_returns_to_new_with_the_reason(self):
        self.scheduled(1, "amy@x.co")
        with closing(pipeline._rw()) as conn:
            conn.execute("UPDATE research_campaign SET to_email='not an address' WHERE id=1")
            conn.commit()
        fake = Fake([account("me@mail.co", 5)])
        self.send(fake)
        self.assertEqual(fake.sent, [])
        self.assertEqual(self.row(1, "mail_status, email_issue"), ("New", "No usable recipient at send time"))

    def test_the_hang_watchdog_is_armed_for_each_mail_and_always_disarmed(self):
        self.scheduled(1, "amy@x.co")
        fake = Fake([account("me@mail.co", 5)])
        fake.MAIL_WATCHDOG_SECONDS = 1234
        with patch.object(campaign.faulthandler, "dump_traceback_later") as arm, \
                patch.object(campaign.faulthandler, "cancel_dump_traceback_later") as disarm:
            self.send(fake)
        arm.assert_called_once_with(1234, exit=True)
        disarm.assert_called_once()


class RowsRead(CampaignCase):
    """Turso bills every row a query scans, and these run for each mail or each address (CLAUDE.md)."""

    def plans(self, work):
        """The query plans of every campaign or bounce lookup `work` runs."""
        out, real = [], pipeline._rw

        class Spy:
            def __init__(self):
                self.conn = real()

            def execute(self, sql, args=()):
                if sql.lstrip().upper().startswith(("SELECT", "UPDATE")) and "scrape_tracker" not in sql:
                    out.extend((row[-1], sql) for row in self.conn.execute(f"EXPLAIN QUERY PLAN {sql}", args).fetchall())
                return self.conn.execute(sql, args)

            def __getattr__(self, name):
                return getattr(self.conn, name)

        with patch.object(pipeline, "_rw", Spy), patch.object(pipeline, "_ro", Spy):
            work()
        self.assertTrue(out)
        return out

    def test_lookups_for_one_mail_or_one_address_never_read_a_whole_table(self):
        self.scheduled(1, "amy@x.co")
        lead = campaign.scheduled_leads()[0]

        def work():
            campaign.scheduled_leads()
            campaign.sending_now()
            campaign.verifying_leads()
            pipeline.previous_mail_to("amy@x.co", appid=1)
            self.assertTrue(campaign.claim(lead, token="t", message_id="<m@x>", sender="a@x.co"))
            campaign.mark_sent("strategy18", 1, token="t")
            address_probe.stop_leads("bob@x.co", "550")
            self.assertEqual(campaign.apply_bounce(" Amy@X.co ", "550"), ["strategy18:1"])
        for step, sql in self.plans(work):
            if "sqlite_master" in sql or "campaigns" in step:      # a few rows each
                continue
            self.assertNotRegex(step, r"^SCAN (?!r\b|\d)", sql)
        self.assertEqual(self.row(1, "mail_status")[0], "Bounced")


class Bounce(CampaignCase):
    def test_a_google_groups_refusal_marks_the_campaign_lead_bounced_end_to_end(self):
        import bounces
        from datetime import datetime, timezone
        from email import policy
        import email as email_lib
        from test_bounces import gmail_text_only, GROUP_TEXT
        self.scheduled(1, "support@studio.test")
        self.scheduled(2, "other@studio.test")
        with closing(pipeline._rw()) as conn:
            conn.execute("UPDATE research_campaign SET mail_status='Sent'")
            conn.commit()
        raw = gmail_text_only("support@studio.test", GROUP_TEXT)
        msg = email_lib.message_from_bytes(raw, policy=policy.default)
        with patch.object(bounces, "fetch_bounces", return_value=[(bounces.message_key(msg, raw), msg, raw)]):
            stats = bounces.process("u", "p", since=datetime(2026, 1, 1, tzinfo=timezone.utc), log=lambda *_: None)
        self.assertEqual(stats.get("campaign"), 1)
        status, issue = self.row(1, "mail_status, email_issue")
        self.assertEqual(status, "Bounced")
        self.assertIn("support@studio.test", issue)
        self.assertEqual(self.row(2, "mail_status")[0], "Sent")
        with closing(pipeline._ro()) as conn:
            self.assertEqual(conn.execute("SELECT outcome FROM mail_bounce_log").fetchone()[0], "campaign")

    def test_a_dead_to_address_marks_the_lead_bounced_and_a_dead_cc_is_only_noted(self):
        self.lead(1, [("amy@x.co", "Company")], "Sent", to_email="amy@x.co", cc_email="jobs@x.co")
        self.lead(2, [("bob@y.co", "Company")], "Sent", to_email="bob@y.co", cc_email="AMY@x.co")
        self.assertEqual(campaign.apply_bounce("Amy@X.co", "550 no such user"), ["strategy18:1", "strategy18:2"])
        self.assertEqual(self.row(1, "mail_status")[0], "Bounced")
        status, issue = self.row(2, "mail_status, email_issue")
        self.assertEqual(status, "Sent")
        self.assertIn("Cc bounced", issue)

    def test_a_report_only_run_changes_nothing(self):
        self.lead(1, [("amy@x.co", "Company")], "Sent", to_email="amy@x.co")
        self.assertEqual(campaign.apply_bounce("amy@x.co", "550", apply=False), ["strategy18:1"])
        self.assertEqual(self.row(1, "mail_status")[0], "Sent")


class BounceScan(unittest.TestCase):
    """The bounce scan around the campaign hook: Steam handling must not depend on it."""

    def scan(self, hook, sent=()):
        import bounces
        from datetime import datetime, timezone
        from test_bounces import dsn
        import email
        from email import policy
        raw = dsn("amy@x.co", "5.1.1", "550 5.1.1 user unknown")
        msgs = [("k1", email.message_from_bytes(raw, policy=policy.default), raw)]
        log, rejected = [], []
        with patch.object(bounces, "fetch_bounces", return_value=msgs), \
                patch.object(campaign, "apply_bounce", side_effect=hook), \
                patch.object(bounces.pipeline, "reconnect"), \
                patch.object(bounces.pipeline, "bounce_seen", return_value=False), \
                patch.object(bounces.pipeline, "sent_rows", return_value=list(sent)), \
                patch.object(bounces.pipeline, "reject_email",
                             side_effect=lambda appid, **kw: rejected.append(appid) or "no_mail"), \
                patch.object(bounces.pipeline, "cache_email_verification"), \
                patch.object(bounces.pipeline, "record_bounce", side_effect=lambda k, **kw: log.append(kw)):
            stats = bounces.process("u", "p", since=datetime(2026, 1, 1, tzinfo=timezone.utc), log=lambda *_: None)
        return stats, log, rejected

    def test_a_campaign_only_bounce_is_recorded_as_campaign(self):
        stats, log, _ = self.scan(lambda *a, **k: ["strategy18:1"])
        self.assertEqual((stats["campaign"], stats["unmatched"], log[0]["outcome"]), (1, 0, "campaign"))

    def test_a_failing_hook_is_retried_once_and_then_succeeds(self):
        answers = [RuntimeError("database blip"), ["strategy18:1"]]
        def hook(*a, **k):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        stats, log, _ = self.scan(hook)
        self.assertEqual((stats["campaign"], stats["errors"], log[0]["outcome"]), (1, 0, "campaign"))

    def test_a_hook_that_keeps_failing_never_stops_the_steam_bounce(self):
        def hook(*a, **k):
            raise RuntimeError("down")
        stats, log, rejected = self.scan(hook, sent=[(42, "amy@x.co", "seeded")])
        self.assertEqual(rejected, [42], "the Steam game is still marked")
        self.assertEqual((stats["no_mail"], stats["errors"], log[0]["outcome"]), (1, 1, "no_mail"))

    def test_an_address_on_a_steam_game_and_a_campaign_lead_marks_both(self):
        stats, log, rejected = self.scan(lambda *a, **k: ["strategy18:1"], sent=[(42, "amy@x.co", "seeded")])
        self.assertEqual((rejected, stats["campaign"], stats["no_mail"]), ([42], 1, 1))


class Message(unittest.TestCase):
    def test_cc_header_is_set_only_when_given(self):
        build = mailer.gmail_api.build_message
        self.assertEqual(build("me@mail.co", "a@x.co", "s", "b", cc="c@x.co")["Cc"], "c@x.co")
        self.assertIsNone(build("me@mail.co", "a@x.co", "s", "b")["Cc"])


if __name__ == "__main__":
    unittest.main()
