"""Reply attribution tests. IMAP is the in-memory fake_imap server; database writes are mocked.

A reply is proven by the thread: our unique outgoing Message-ID in In-Reply-To/References,
dated after the send, from any address that is not our own mailbox or a delivery system.
"""
import os
import unittest
from datetime import datetime
from unittest.mock import patch

import mailer
import replies
from fake_imap import GMAIL_FOLDERS, OUTLOOK_FOLDERS, FakeImap, mail

OURS = "<outgoing@example.com>"
STARTED = "2026-10-16 10:00:00"
ME = "sender@example.com"


def headers(sender="Studio <studio@example.com>", date="Fri, 16 Oct 2026 10:01:00 +0000",
            thread="In-Reply-To: <outgoing@example.com>", extra=""):
    return f"From: {sender}\r\nDate: {date}\r\n{thread}\r\n{extra}\r\n".encode()


def match(raw, addr="studio@example.com", own=(ME,)):
    return mailer._matches_reply(raw, addr, OURS, STARTED, own=own)


class MatcherTest(unittest.TestCase):
    def test_reply_from_the_address_we_wrote_to(self):
        self.assertTrue(match(headers()))

    def test_reply_from_any_other_address_is_accepted_because_the_thread_proves_it(self):
        for sender in ("carl@redbeardengineering.com",                 # wrote to steam+support@
                       "danniehansenweb@gmail.com",                     # wrote to ...+ashwend@gmail.com
                       "Gergo <gergo.akademia@gmail.com>",              # wrote to roomies@haroldware.games
                       "support+noreply@hornandivory.com",             # a helpdesk answering
                       "STUDIO@EXAMPLE.COM"):
            with self.subTest(sender=sender):
                self.assertTrue(match(headers(sender=sender)))

    def test_qq_mail_encoded_display_name_inside_quotes(self):
        """QQ Mail writes "=?utf-8?B?...?=" <addr>: a header defect, but one clear address."""
        raw = headers(sender='"=?utf-8?B?5Zyw55CD5pyA5by66LaF57qn5peg5pWM55qE54yr56We?=" <125909528@qq.com>')
        self.assertTrue(match(raw, addr="125909528@qq.com"))

    def test_other_odd_but_readable_from_headers(self):
        for sender in ("=?gb18030?B?1cXI/Q==?= <zhang@163.com>",
                       '"Studio, Inc." <studio@example.com>',
                       "studio@example.com (Studio Team)"):
            with self.subTest(sender=sender):
                self.assertTrue(match(headers(sender=sender)))

    def test_our_own_mailbox_never_counts_even_in_the_thread(self):
        for sender in (ME, f"Meshak <{ME.upper()}>"):
            with self.subTest(sender=sender):
                self.assertFalse(match(headers(sender=sender)))

    def test_delivery_systems_and_reports_never_count(self):
        for raw in (headers(sender="Mail Delivery Subsystem <mailer-daemon@googlemail.com>"),
                    headers(sender="postmaster@outlook.com"),
                    headers(sender="MicrosoftExchange329e71ec88ae4615bbc36ab6ce41109e@xrevise.cc"),
                    headers(extra="Content-Type: multipart/report; report-type=delivery-status\r\n")):
            with self.subTest(raw=raw):
                self.assertFalse(match(raw))

    def test_thread_must_name_our_exact_message_id(self):
        for thread in ("In-Reply-To: <unrelated@example.com>",
                       "In-Reply-To: <prefixoutgoing@example.com>",
                       "In-Reply-To: <outgoing@example.com.evil>",
                       "Subject: Re: <outgoing@example.com>",   # mentioned, not threaded
                       ""):
            with self.subTest(thread=thread):
                self.assertFalse(match(headers(thread=thread)))

    def test_folded_references_and_timezones(self):
        raw = headers(date="Fri, 16 Oct 2026 15:31:00 +0530",
                      thread="References: <older@example.com>\r\n <outgoing@example.com>\r\n\t<newer@x.y>")
        self.assertTrue(match(raw))

    def test_dates(self):
        self.assertFalse(match(headers(date="Thu, 15 Oct 2026 10:01:00 +0000")))   # before the send
        self.assertFalse(match(headers(date="Fri, 16 Oct 2026 15:29:00 +0530")))   # 09:59 UTC
        self.assertTrue(match(headers(date="Fri, 16 Oct 2026 10:01:00 -0000")))    # unknown zone = UTC
        self.assertFalse(match(headers(date="Fri, 16 Oct 2026 09:59:00 -0000")))
        for date in ("not a date", ""):
            with self.subTest(date=date):
                self.assertFalse(match(headers(date=date)))
        no_date = b"From: studio@example.com\r\nIn-Reply-To: <outgoing@example.com>\r\n\r\n"
        self.assertFalse(match(no_date))
        two_dates = headers(extra="Date: Fri, 16 Oct 2026 11:00:00 +0000\r\n")
        self.assertFalse(match(two_dates))

    def test_sender_must_be_exactly_one_real_address(self):
        for raw in (headers(sender="studio@example.com, other@example.com"),
                    headers(sender="Undisclosed recipients:;"),
                    headers(sender="nobody"),
                    headers(sender=""),
                    headers(extra="From: studio@example.com\r\n"),     # two From headers
                    b"Date: Fri, 16 Oct 2026 10:01:00 +0000\r\nIn-Reply-To: <outgoing@example.com>\r\n\r\n"):
            with self.subTest(raw=raw):
                self.assertFalse(match(raw))

    def test_garbage_never_raises(self):
        for raw in (b"", b"\x00\xff\xfe", b"From: \r\n\r\n", "From: Ünïcödé <a@b.c>\r\n".encode()):
            self.assertFalse(match(raw))

    def test_scan_window(self):
        today = datetime(2026, 11, 30)
        self.assertEqual(replies.earliest(["2026-11-20 10:00:00", "2026-11-25 10:00:00"],
                                          mailer._imap_since, today), "19-Nov-2026")
        # never further back than SCAN_WINDOW_DAYS, however old the oldest send is
        self.assertEqual(replies.earliest(["2026-01-01 10:00:00"], mailer._imap_since, today),
                         "31-Aug-2026")


class ReviewTest(unittest.TestCase):
    """mailer.review() end to end against the fake server."""

    def run_review(self, server, evidence, direct=(), starts=None):
        if starts is None:      # every mail we sent, by address: what pipeline.send_starts() returns
            starts = {}
            for _id, addr, _mid, started, *_ in [*evidence, *direct]:
                if isinstance(addr, str) and started:
                    starts.setdefault(addr.casefold(), []).append(started)
        with patch.object(mailer, "_load_env"), \
                patch.object(mailer.pipeline, "send_starts", return_value=starts), \
                patch.dict(os.environ, {"GMAIL_USER": ME, "GMAIL_APP_PASSWORD": "fake"}), \
                patch.object(mailer.pipeline, "reply_evidence", return_value=evidence), \
                patch.object(mailer.pipeline, "sender_accounts", return_value=[]), \
                patch.object(mailer.pipeline, "replied_threads", return_value=[]), \
                patch.object(mailer.pipeline, "direct_threads", return_value=list(direct)), \
                patch.object(mailer.pipeline, "stored_our_message", return_value=None), \
                patch.object(mailer.pipeline, "stored_reply_ids", return_value=[]), \
                patch.object(mailer.pipeline, "mailbox_cursor", return_value=None), \
                patch.object(mailer.pipeline, "set_mailbox_cursor") as self.cursor, \
                patch.object(mailer.pipeline, "save_reply", side_effect=self.saved.append), \
                patch.object(mailer.pipeline, "set_mail_status") as status, \
                patch.object(mailer, "_scan_bounces") as self.bounces, \
                patch.object(mailer.imaplib, "IMAP4_SSL", return_value=server) as connect, \
                patch("builtins.print"):
            code = mailer.review()
        return code, status, connect

    def setUp(self):
        self.saved = []

    def test_direct_outreach_reply_is_stored_under_its_negative_key_and_no_game_changes(self):
        server = FakeImap({"INBOX": [self.reply("Hiring <jobs@studio.example>")]})
        code, status, _ = self.run_review(server, [], direct=[(-7, "jobs@studio.example", OURS, STARTED, ME)])
        self.assertEqual(code, 0)
        status.assert_not_called()                       # no scrape_tracker row to mark Replied
        self.assertEqual([r["appid"] for r in self.saved], [-7])
        self.assertEqual(self.saved[0]["from_addr"], "jobs@studio.example")
        self.assertTrue(server.peeked_only)

    def test_direct_outreach_without_a_reply_stores_nothing(self):
        server = FakeImap({"INBOX": [self.reply(ref="<someone-else@example.com>")]})
        self.run_review(server, [], direct=[(-7, "jobs@studio.example", OURS, STARTED, ME)])
        self.assertEqual(self.saved, [])

    def evidence(self, *extra):
        return [(1, "studio@example.com", OURS, STARTED), *extra]

    def reply(self, sender="Studio <studio@example.com>", ref=OURS, date="Fri, 16 Oct 2026 12:00:00 +0000"):
        return [mail(sender, ME, "Re: hi", date, message_id="<r@x.y>", in_reply_to=ref), False]

    def test_reply_from_a_different_address_marks_replied(self):
        server = FakeImap({"INBOX": [self.reply("Carl <carl@example.com>")]})
        code, status, _ = self.run_review(server, self.evidence())
        self.assertEqual(code, 0)
        status.assert_called_once_with(1, "Replied")
        self.assertTrue(server.peeked_only)
        self.assertEqual(server.rw_selects, [])
        self.assertTrue(server.logged_out)

    def test_reply_in_gmail_spam_marks_replied(self):
        server = FakeImap({'"[Gmail]/Spam"': [self.reply()]})
        _, status, _ = self.run_review(server, self.evidence())
        status.assert_called_once_with(1, "Replied")

    def test_reply_in_outlook_junk_and_header_search_ignored(self):
        server = FakeImap({'"Junk Email"': [self.reply("yurii@stviga.com")]}, layout=OUTLOOK_FOLDERS)
        _, status, _ = self.run_review(server, self.evidence())
        status.assert_called_once_with(1, "Replied")
        self.assertFalse(any("HEADER" in c for _f, c in server.searches))

    def test_junk_folder_found_by_name_when_the_server_has_no_flags(self):
        layout = {"INBOX": "\\HasNoChildren", "Junk": "\\HasNoChildren", "Archive": "\\HasNoChildren"}
        server = FakeImap({"Junk": [self.reply()], "Archive": [self.reply()]}, layout=layout)
        _, status, _ = self.run_review(server, self.evidence())
        status.assert_called_once_with(1, "Replied")
        self.assertNotIn("Archive", {f for f, _c in server.searches})

    def test_qq_reply_marks_replied(self):
        qq = '"=?utf-8?B?5Zyw55CD5pyA5by66LaF57qn5peg5pWM55qE54yr56We?=" <125909528@qq.com>'
        server = FakeImap({"INBOX": [self.reply(qq)]})
        _, status, _ = self.run_review(server, [(1, "125909528@qq.com", OURS, STARTED)])
        status.assert_called_once_with(1, "Replied")

    def test_only_the_thread_that_was_answered_is_marked(self):
        server = FakeImap({"INBOX": [self.reply()]})
        _, status, _ = self.run_review(server, self.evidence((2, "studio@example.com", "<second@example.com>", STARTED),
                                                              (3, "other@example.com", "<third@example.com>", STARTED)))
        status.assert_called_once_with(1, "Replied")

    def test_noise_never_marks_replied(self):
        inbox = [self.reply(date="Thu, 15 Oct 2026 12:00:00 +0000"),               # before the send
                 self.reply(ref="<other@example.com>"),                             # another thread
                 self.reply(ME),                                                    # our own copy
                 self.reply("Mail Delivery Subsystem <mailer-daemon@googlemail.com>"),   # bounce
                 [mail("warmup@pool.test", ME, "Hi | XQMW3MZ", "Fri, 16 Oct 2026 12:00:00 +0000"), False]]
        server = FakeImap({"INBOX": inbox})
        code, status, _ = self.run_review(server, self.evidence())
        self.assertEqual(code, 0)
        status.assert_not_called()

    # -- replies whose mail client sends no In-Reply-To / References (e.g. Kakao/Hanmail) --
    def bare(self, sender="help <studio@example.com>", subject="RE: hi", date="Fri, 16 Oct 2026 12:00:00 +0000", extra=""):
        return [mail(sender, ME, subject, date, message_id="<bare@x.y>", extra=extra), False]

    def test_reply_without_thread_headers_from_the_address_we_wrote_to_marks_replied(self):
        for subject in ("RE: hi", "Re: hi", "AW: hi", "回复：hi", "Odp: hi"):
            server = FakeImap({"INBOX": [self.bare(subject=subject)]})
            code, status, _ = self.run_review(server, self.evidence())
            self.assertEqual(code, 0)
            status.assert_called_once_with(1, "Replied")
            self.assertTrue(server.peeked_only)

    def test_mail_without_thread_headers_that_is_not_a_reply_from_that_address_is_ignored(self):
        for message in (self.bare(sender="Carl <carl@example.com>"),                  # another address
                        self.bare(subject="Our new trailer is out"),                  # not a reply subject
                        self.bare(extra="Auto-Submitted: auto-replied\r\n"),           # an auto-responder
                        self.bare(extra="Precedence: bulk\r\n"),                       # a mailing
                        self.bare(date="Thu, 15 Oct 2026 12:00:00 +0000"),            # before the send
                        self.bare(sender=ME)):                                        # our own copy
            server = FakeImap({"INBOX": [message]})
            _, status, _ = self.run_review(server, self.evidence())
            status.assert_not_called()

    def test_reply_without_thread_headers_goes_to_the_latest_mail_sent_to_that_address(self):
        # two games of one studio, written to at 10:00 and 11:00; the bare reply at 12:00 answers the later one
        later = (2, "studio@example.com", "<second@example.com>", "2026-10-16 11:00:00")
        server = FakeImap({"INBOX": [self.bare()]})
        _, status, _ = self.run_review(server, self.evidence(later))
        status.assert_called_once_with(2, "Replied")
        # a bare reply at 10:30 can only answer the first one
        server = FakeImap({"INBOX": [self.bare(date="Fri, 16 Oct 2026 10:30:00 +0000")]})
        _, status, _ = self.run_review(server, self.evidence(later))
        status.assert_called_once_with(1, "Replied")
        # the later mail went out as a game that is already Replied (not in this scan): still not the older one
        server = FakeImap({"INBOX": [self.bare()]})
        _, status, _ = self.run_review(server, self.evidence(),
                                       starts={"studio@example.com": [STARTED, "2026-10-16 11:00:00"]})
        status.assert_not_called()

    def test_a_reply_that_names_another_message_never_uses_the_fallback(self):
        server = FakeImap({"INBOX": [[mail("Studio <studio@example.com>", ME, "Re: hi", "Fri, 16 Oct 2026 12:00:00 +0000",
                                           message_id="<r@x.y>", in_reply_to="<other@example.com>"), False]]})
        _, status, _ = self.run_review(server, self.evidence())
        status.assert_not_called()

    def test_direct_outreach_reply_without_thread_headers_is_stored(self):
        server = FakeImap({"INBOX": [self.bare(sender="Hiring <jobs@studio.example>")]})
        self.run_review(server, [], direct=[(-7, "jobs@studio.example", OURS, STARTED, ME)])
        self.assertEqual([r["appid"] for r in self.saved], [-7])

    def test_reply_buried_in_warmup_traffic_is_found_with_chunked_header_fetches(self):
        noise = [[mail(f"w{i}@pool.test", ME, f"Hi {i} | XQMW3MZ", "Fri, 16 Oct 2026 11:00:00 +0000",
                       message_id=f"<w{i}@pool.test>"), False] for i in range(450)]
        server = FakeImap({"INBOX": noise + [self.reply("ben@tippens.co.uk")]})
        _, status, _ = self.run_review(server, self.evidence())
        status.assert_called_once_with(1, "Replied")
        headers = [f for f in server.fetches if f[0] == "INBOX" and "HEADER.FIELDS" in f[2]]
        self.assertEqual(len(headers), 3)        # 451 messages in chunks of FETCH_CHUNK=200
        self.assertEqual([r["reply_id"] for r in self.saved], ["<r@x.y>"])   # and stored at once
        self.assertTrue(server.peeked_only)

    def test_a_reply_after_the_window_start_but_before_this_send_is_not_counted(self):
        """Two threads to one studio: an answer to the older mail must not mark the newer one."""
        server = FakeImap({"INBOX": [self.reply(ref="<old@example.com>", date="Fri, 16 Oct 2026 12:00:00 +0000")]})
        _, status, _ = self.run_review(server, [(1, "studio@example.com", "<old@example.com>", "2026-10-10 10:00:00"),
                                                (2, "studio@example.com", OURS, STARTED)])
        status.assert_called_once_with(1, "Replied")

    def test_cannot_open_inbox_is_reported_and_logs_out(self):
        server = FakeImap({"INBOX": [self.reply()]}, broken_select={"INBOX"})
        code, status, _ = self.run_review(server, self.evidence())
        self.assertEqual(code, 1)
        status.assert_not_called()
        self.assertTrue(server.logged_out)

    def test_missing_spam_folder_still_scans_inbox(self):
        server = FakeImap({"INBOX": [self.reply()]}, broken_select={'"[Gmail]/Spam"'})
        _, status, _ = self.run_review(server, self.evidence())
        status.assert_called_once_with(1, "Replied")

    def test_failed_fetch_does_not_mark_replied_is_reported_and_logs_out(self):
        """Headers that could not be read are a failed check, not an empty mailbox: the run
        shows it and the stored position stays where it was, so nothing is skipped later."""
        server = FakeImap({"INBOX": [self.reply()]}, fail_fetch=True)
        code, status, _ = self.run_review(server, self.evidence())
        self.assertEqual(code, 1)
        status.assert_not_called()
        self.cursor.assert_not_called()
        self.assertTrue(server.logged_out)

    def test_bad_evidence_rows_are_skipped(self):
        server = FakeImap({"INBOX": [self.reply()]})
        _, status, connect = self.run_review(server, [(1, "", OURS, STARTED),
                                                      (2, "studio@example.com", "not-an-id", STARTED),
                                                      (3, "studio@example.com", OURS, "")])
        status.assert_not_called()

    def test_bounces_are_scanned_first_even_without_reply_evidence(self):
        _, status, connect = self.run_review(FakeImap(), [])
        self.bounces.assert_called_once_with(ME, "fake")
        status.assert_not_called()
        connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
