# Steam SRE — Studio Reach Engine: workflow

The pipeline runs **in the cloud**. Nightly GitHub Actions runs discovery.
Triage and email scraping are manual, not triggered by discovery. You review and drive the rest from the phone-friendly web app,
which fires drafting and sending as on-demand GitHub Actions runs. Your PC no longer needs
to be on.

All local/manual commands still exist through the one launcher: `python SRE.py <command>`.

```
 discover.yml (nightly) → SRE --discover → Turso scrape_tracker + R2 media
      │
      ├─ triage: an agent calls MCP submit_triage → Pending ──► Triaged (triage_decision pass / flag)
      │
      └─ email scraping (manual GitHub Actions run): hermes.yml or kimchi.yml
                                        │
                     Web app (Cloudflare Worker) — review on your phone
                                        │
   Pending view ── Accept (→ Triaged pass) ──► Passed view ◄── Pass / Flag ──► Flagged view
                              │ Accept (Triaged + pass + email only)   (Reject / Delete = delete)
                              ▼
                          Verifying ── verify.yml: email check + media ──► dead email: back to no-email
                              ▼
                          Accepted ──(✍️ Draft button, or any agent via MCP draft_mails)──► Drafted
                                                                             │
                                          Drafts: Schedule  ◄───────────────┘
                                                                             │
                          Scheduled ◄────────────────────────────────────────┘
                              │ (📨 Send scheduled mails button → send.yml)
                              ▼
                          Sending (one row at a time) → Sent
                                                          │  bounce (nightly reply check):
                                                          │  Steam email → no-email · researched → Invalid
             reply-watch.yml (every 10 min) / review-mails.yml (nightly) ──► Replied
```

---

## State model (Turso `scrape_tracker`)

- **`scrape_status`**: `pending` (awaiting email scraping) · `seeded` (Steam listed a
  valid one) · `scraped` (Hermes/Kimchi found a valid one) · `no_email` · `invalid`
  (a non-empty value failed validation) · `failed`.
- **`Mail_status`**: valid leads follow `Pending` → `Triaged` → `Verifying` → `Accepted` → `Drafted` →
  `Scheduled` → `Sending` → `Sent` → `Replied`; invalid leads branch to `Invalid` and
  stop. `Invalid` is quarantined and never rendered in the review views.
  Discovery never quarantines: a malformed Steam support email (a website, "<redacted>") is
  dropped and the game starts `Pending` with no email, so it is triaged and researched like
  any other no-email game.

  | Status | Meaning | Set by |
  |---|---|---|
  | `Pending` | new lead, not triaged yet | discovery |
  | `Triaged` | triaged; `triage_decision` says `pass` or `flag` | MCP `submit_triage` |
  | `Verifying` | accepted; `verify.yml` is checking the email and the media | dashboard **Accept** or MCP `accept_games` |
  | `Accepted` | email verified and media ready; needs a draft. Only `Triaged` + `pass` + an email can be accepted | `verify.yml` |
  | `Drafted` | draft saved; awaiting your approval | `draft.yml` or MCP `save_draft` |
  | `Scheduled` | approved; **waiting**. Sent by the next send run: the Send button, or the automatic send when an account's 24h cap has room | dashboard **Schedule** |
  | `Sending` | hidden claim held only while one mail is being submitted | `send.yml`, per row |
  | `Sent` | Gmail accepted the message; R2 media purged | `send.yml` |
  | `Replied` | verified reply to the retained Message-ID | `reply-watch.yml`, `review-mails.yml` |
  | `Invalid` | unusable or verified-invalid researched recipient | scrapers, `send.yml` |

  Backward moves: a temporary SMTP failure returns `Sending` → `Scheduled`; a permanent
  rejection returns the row to `Drafted`; a missing draft returns it to `Accepted`;
  a recipient that turns out to be missing returns an unsent row to `Triaged` (or
  `Pending` if it was never triaged); an inconclusive check at Accept returns
  `Verifying` → `Triaged` with the email kept. Reject deletes the row; it is not a status.

  **Dead addresses** (see *Email verification* and *Bounces* below) clear the email:
  `emails=''`, `scrape_status='no_email'`, back to `Triaged` (or `Pending`), with
  `email_issue` (JSON: email, reason, source `accept`/`test`/`send`/`bounce`, time) shown as a badge
  on the card. Research a new address, then Accept again. At send time and on a bounce, an
  address that was already researched (`scrape_status='scraped'`) makes the game `Invalid`
  instead, so it cannot loop. Addresses known to be invalid are never saved again (scrapers
  and MCP `save_email` skip them).
- **Triage** (in `scrape_tracker`): `triage_decision` is `pass` / `flag` from MCP
  `submit_triage`; `triage_reason` is the reviewer's reason; `triage_criteria_id` points
  at the rubric text in the `triage_criteria` table; `triaged_at` is the UTC timestamp.
  NULL means not triaged yet (`Pending`). Only `Pending` games can be triaged by the AI, so
  a `Triaged` game never receives another AI recommendation. A human can triage a Pending
  game as pass (dashboard Pending → Accept) and switch Passed ↔ Flagged; the reason then
  records the override, e.g. `Passed by user (AI flagged: …)`. Deleting a row deletes its
  triage record with it.
- **Social enrichment**: `Require_Socials=1` queues MCP research.
  `Socials_Data` stores X, LinkedIn, Instagram, TikTok, Discord, and Website JSON
  (rows saved before TikTok was added have no TikTok key, read as null).
  `Socials_Request_ID` is nullable TEXT reserved for Send click deduplication.

Media (screenshots, sprite sheet, manifest with the drafted mail) lives in
**Cloudflare R2**, keyed by appid via `index.json`. The public Worker serves it through
its R2 binding. Cloud jobs use S3 credentials. Nightly sync queues inactive media for cleanup.

---

## 1. Discovery, with optional manual triage and scraping
Discovery runs nightly at `30 22 * * *` (22:30 UTC = 04:00 IST).
Triage, Hermes and Kimchi run only on demand. Hermes and Kimchi share a concurrency group.
Epic discovery (`epic-discovery.yml`) runs at the same time into its own separate database.
- Diff Steam's app list vs `known_comingsoon`, fetch details for the new appids into
  `newly_added`, seed `scrape_tracker` (`seeded` if Steam gave an email, else `pending`)
  with Steam's display `release_date`, and mirror each lead's media to R2. Unfinished
  fetch/upload work is kept in `pending_discovery` and retried on the next run.
- **Triage: MCP.** Standing rules: [TRIAGE.md](TRIAGE.md), served to agents as the MCP `triage_games` prompt.
  A calling agent inspects each Pending game's images and description
  and saves `pass`/`flag` decisions with `submit_triage`, which stores them on the
  game's `scrape_tracker` row through the review Worker and moves it `Pending` →
  `Triaged`. See `db-mcp/README.md`. It never deletes games or re-triages a `Triaged`
  game. The dashboard header shows how many games are still untriaged.
- Hermes and Kimchi process `pending` and `failed` leads (`Pending` or `Triaged`, not yet
  accepted) and record the best published contact email. Start them from GitHub Actions; the dashboard has no button for them.

Every step below can also be done by an agent through the MCP: see the workflow-tools
table in `db-mcp/README.md` (`get_queues`, `accept_games`, `approve_mails`,
`send_scheduled_mails`, …). The MCP uses the same guarded backend as the dashboard.

## 2. Review — the web app
`https://sre-review.zacgamedev.com` (public). It opens on **Home**. The tabs follow the work:
**New · Accepted · Drafts · Scheduled · Replies**, then **Campaigns**. Every list tab works the
same way: the list on the left, the picked one on the right with its buttons below (a phone shows
one or the other; swipe pages). ↑/↓ move through the list. Steam games and campaign leads are in
the same lists; **All / Steam / Campaign** and **Search** narrow them, and a bulk button acts on
exactly what is shown, after a second click. The picked item is followed by its id, so a refresh
never puts another one under your click; when it leaves the list the next one opens.

**New** has its own lists: **Pending**, **Passed**, **Flagged** (Steam games), **Campaign leads**
(not accepted yet; shown while there are any), **Testing the address** (the email check or a test
mail is not finished) and **Not worth mailing** (campaign leads in New or Accepted whose research
said `do_not_send`, each with the reason: **Reject**, **Reject all**, or **Mail them anyway**,
which clears the verdict and goes on with the lead). The New count leaves the last one out.

A game shows its decision and reason. Next to the developer name, **N games** is how many games
that developer has on Steam (including this one; no demos or DLC). Discovery fetches it for
every new game and saves it in `scrape_tracker.dev_game_count`. A pending game without its
screenshots yet is listed by name, without buttons.

**Sort** (top of Pending, Passed, Flagged, Accepted and Scheduled; each view keeps its own
choice in the browser):
- **Date added** (default): newest `added_at` first.
- **Release date**: latest release first, soonest last. A window counts as its last day
  ("Q1 2027" = Mar 31, "March 2027" = Mar 31, "2027" = Dec 31); "Coming soon", "To be
  announced" and blanks go after every dated game.
- **Studio's games**: most `dev_game_count` first; unknown counts last.
- **A–Z** by game name.

Replies opens on the unread ones (**Show** switches to everything; a search looks through all). It has its own **Sort**: **Date received** (default, the studio's latest message,
newest first; your own answers don't move a thread), **State** (Unread, Needs reply, Replied,
newest first within each), **Date pitched** (when the outreach mail went out, newest first),
and **To review first** (see *Reply reviews* below).

### Home
**Deleted by mistake?** Ask an agent to run the MCP tool `restore_games` with the appids
(optionally `decision="pass"`). `restore.yml` re-fetches each game from Steam, re-creates its
rows and review images, and saves the pass; `get_restore_status` shows the outcome. It never
runs a discovery pass. Released games and pages without screenshots cannot be restored.

The dashboard refreshes itself every 30 seconds while its tab is visible, and again when you
return to the tab. It keeps the open item and skips a refresh while an action is saving,
a delete is armed or a dialog is open. The ↻ button refreshes immediately.

**Needs you** lists what is waiting for a decision, each line opening its list. **Where everything
is** has one row for Steam and one per campaign: New, Accepted, Drafts, Scheduled, Mailed, Replied,
Bounced, reply rate. Bounced is the number of sent addresses that bounced as dead
(`mail_bounce_log`; spam/policy blocks are not counted). **Sending** shows the mailboxes. **Draft
accepted mails** (fires `draft.yml`) shows while `Accepted` games exist; **Send scheduled mails**
(also on Scheduled) shows while `Scheduled` rows exist.

### New › Pending (`Mail_status = Pending`, not triaged yet)
- **Accept** → triages the game as `pass` by hand (`Triaged`, reason `Passed by user`);
  it moves to Passed.
- **Reject** → deleted (rows + queued R2 cleanup).

### New › Passed (`Mail_status = Triaged`, `triage_decision = pass`)
- **Accept** → `Mail_status = Verifying` and starts `verify.yml` (about a minute). One
  run at a time: games accepted while a run is working are picked up by that same run
  before it finishes (a queued run then finds nothing). The page polls it: verified → `Accepted`; a dead address → pop-up error, the email is cleared
  and the game stays in Passed with a "No email" badge, ready for a new address; an
  address nobody could check either way (blocked, timed out, QEV and Abstract out) is
  **not accepted**: it stays in Passed with its email and a "couldn't verify" badge, to
  retry later. A game
  without an email is refused at once with a pop-up. Missing media (e.g. purged after an
  earlier send) is rebuilt from Steam by the verify run.
- **Flag** → `triage_decision = flag` (reason records the override); it moves to Flagged.
- **Accept all** (two taps) → accepts every passed game with an email, 10 per request;
  games without an email are skipped and the result pop-up lists any refusals.

### New › Flagged (`Mail_status = Triaged`, `triage_decision = flag`)
- **Pass** → `triage_decision = pass` (reason records the override); it moves to Passed.
- **Delete** / **Delete all** (two taps) → deleted (rows + queued R2 cleanup).

Override reasons keep the AI's view: passing an AI flag gives
`Passed by user (AI flagged: <reason>)`, and switching back to the AI's decision restores
its original reason. A refused action (wrong state, no email) answers HTTP 409 and is
not kept for retry.

### Drafts (`Mail_status = Drafted`)
- **Schedule** / **Schedule all** (two clicks) → `Mail_status = Scheduled`.
- **Write a new draft** (campaign leads) → back to `Accepted`.
- **Reject** → a game is deleted; a campaign lead moves to `Rejected` with a reason.

To find emails, run `hermes.yml` (Playwright + LLM) or `kimchi.yml` from GitHub Actions,
or record one with MCP `save_email_result`. A hit removes the No email mark.

### Drafting with any agent through MCP
No pipeline AI key needed: the agent writes with its own model. Use the MCP prompt
`draft_mails` with a count (e.g. 20), or call `list_draftable_games` → `get_draft_context`
→ `save_draft` yourself. Each saved draft goes `Accepted` → `Drafted` for your review.
A game is skipped (left `Accepted`) when its media is not ready, the screenshots do not
show enough to fill the template honestly, or a save keeps failing; the agent reports
each skipped game with a reason. Details: `db-mcp/README.md`.

### Social research through MCP
The Send button queues the click's `Scheduled` snapshot once per lead.
The calling coding agent researches X, LinkedIn, Instagram, TikTok, Discord, and Website,
then saves using MCP through the scoped review backend. A successful save clears `Require_Socials`.
Sending mail does not clear the request or its saved data.
There is no socials dashboard, manual ReqSocial action, or socials GitHub Actions job.

Research rules (owner decisions):
- **Studio over game.** The socials are for job outreach, so when a studio has both a
  studio account and a game-only account for a field (for example a studio Discord server
  and a separate game server, or a studio X and a game X), save the studio one.
- **Developer over publisher.** A publisher's accounts are not the studio's; prefer the
  developer's own.
- **Only links that belong to the studio or game:** linked from their Steam page or own
  site, or clearly tied to them. Never a guessed handle or a same-name account; leave the
  field null instead.
- **Check Discord invites** with `https://discord.com/api/v10/invites/<code>` to see the
  server name; never save a dead invite (404).
- **If a page will not load**, try a scraper such as Firecrawl (through Composio) before
  giving up. A domain with no web server (email only) has no site to save.
Hermes continues to scrape email addresses only.

Python initialization adds `Socials_Request_ID` without rebuilding the tracker or
resetting existing social state. The separate main migration initializes existing
flags to 0 and normalizes the JSON to the new fields. Run `node webapp/migrate-socials.mjs` as part of
the coordinated rollout, not on every Python initialization. When rolling back code,
leave the additive column and saved social state in place. Do not restart the retired
Hermes socials writer alongside MCP ownership.

## 3. Send (`send.yml`)
**Automatic:** every 10 minutes the dashboard worker's cron (`webapp/autosend.js`) checks for
`Scheduled` (approved) mails and a sending account with room left in its rolling 24h cap (only
accounts whose last login check was ok). If both, and no send run is active or started in the
last 30 minutes, it starts `send.yml` the same way the Send button does. It runs in the cloud;
nothing needs to be open. Only approved mails are sent. Set the worker variable
`AUTO_SEND=off` to disable it.

**Manual:** the **Send scheduled mails** button (Home or Scheduled) → fires `send.yml`.
The run works through the `Scheduled` rows **one at a time**, Steam mails first, then campaign
mails. Both keep 2–4 min between two mails from the *same* mailbox and rotate across the
mailboxes 20–45 s apart, so more mailboxes means faster sending. For
each row it reads the draft from the R2 manifest (the address was verified at Accept; there
is no second check here, and a dead address found later is caught by the nightly bounce
scan), then claims that single row `Scheduled → Sending` just before SMTP submission and flips it
`Sending → Sent` after. Rows not yet reached stay `Scheduled`, so at most one row is
`Sending` at a time. It preserves `Require_Socials` and `Socials_Data` and purges the
sent lead's R2 media. Clicking Send also queues social research for the `Scheduled` rows.
No schedule: a human presses the button, so outbound always has a gate.

**Multiple sending accounts.** The accounts are rows in `sender_accounts` (email,
provider, `daily_cap`). Each mail goes from the account with the most room left in its
cap over the last 24 hours (ties: the one that sent least), so mail spreads across them.
When every account is full, the run stops and the rest stay `Scheduled` for a later Send.
The account used is stored with the send (`mail_send_attempt.sender`, `mail_send_log`), so
the Sent-folder check and the nightly reply and bounce check read that account's mailbox.
App passwords come from the `SENDER_ACCOUNTS` secret, a JSON object
`{"you@domain.com": "app password", ...}`; `GMAIL_USER` / `GMAIL_APP_PASSWORD` still work and
its inbox is still checked for replies to older mails. An account whose login fails is
dropped for that run and the others continue. Microsoft 365 accounts sign in with OAuth
(XOAUTH2 over SMTP/IMAP, `Mail_Sender/ms_oauth.py`, app "SRE Mailer" in the xrevise.cc
tenant): connect each once with a browser sign-in. Open the link from
`python Mail_Sender/ms_oauth.py --auth-url MAILBOX` (or run the **Connect Microsoft mailbox**
workflow, `ms-connect.yml`, with only the mailbox: it prints the link), sign in as that
mailbox, copy the final `.../nativeclient?code=...` address and run the workflow again with
it as `signed_in_address` within about 10 minutes. (Device-code sign-in is blocked in this
tenant, AADSTS530035.) The refresh token is stored encrypted (key: `MS_TOKEN_KEY` secret)
in `oauth_tokens` and renewed on every use. The mailbox needs Authenticated SMTP and IMAP
turned on in the Microsoft 365 admin center. `send.yml` with `check_accounts` logs in to
every account without sending. Home shows each account's sent / cap for the last 24 hours
and why it is not sending (cap 0, no password, Microsoft not connected, login error).
Change a cap with SQL: `UPDATE sender_accounts SET daily_cap=10 WHERE email='...'`.

Temporary SMTP rejections (4xx) return the row to `Scheduled` and retry after 5 and
15 minutes. If both retries fail, it stays `Scheduled` for a later run. A permanent
message/recipient rejection returns it to `Drafted` for review. Authentication or
sender setup errors stop the batch without leaving the current row in `Sending`.

A campaign mail whose send could not be confirmed (for example the connection to Google
dropped mid-send) stays in `Sending` and is not resent in that run; its mailbox sits out the
rest of the run and the other mailboxes carry on (three such mails end the run). At the
start of every later run each campaign mail left in `Sending` is looked up in its sender's
Sent folder: found means `Sent`. If the search ran completely and the mail is still not in
Sent 60 minutes after the attempt, it was never sent (Gmail and Outlook file every accepted
mail in Sent at once), so it goes back to `Scheduled` and is sent again. If the Sent folder
cannot be searched, it stays in `Sending` with a warning. A mail is never marked `Sent`
without being found in Sent. `campaign.py --resolve-sending` still settles one by hand.

Every claimed send records an ownership token and Message-ID in `mail_send_attempt`.
If SMTP acceptance is uncertain or Sent cannot be recorded, media is retained and the
row remains `Sending`. The next send run checks Sent for that Message-ID and completes
only confirmed matches. A row whose Sent search ran completely and still finds nothing 60
minutes after the attempt goes back to `Scheduled` (same rule as campaign mails); a row
whose Sent folder could not be searched stays `Sending` and does not block other Scheduled
rows. Resolve one by hand with `python SRE.py --send-mails --resolve-sending APPID sent|retry`.

**One mail per address.** A Steam game is never mailed at an address that already got a
mail: from another game (Sending, Sent or Replied), a research-campaign mail (To or Cc), or
direct outreach. It is checked when the game is accepted (before verification) and again
right before each send, so a second game with the same address in the same run is caught
too. Such a game goes back to Triaged (or Pending) with its email kept and `email_issue`
saying where the address was mailed (`source: "duplicate"`); the dashboard shows that note.

The Actions summary reports sent, deferred, invalid, uncertain, and unprocessed
counts. There is no daily email-count cap. The job stops between mails after 330 minutes
to avoid the runner's 350-minute hard timeout. Unprocessed rows stay `Scheduled`.
**Email verification** (`Email_Verifier/`) runs once, when a game is accepted
(`verify.yml`, `Mail_Sender/verify_accepted.py`): `valid` → Accepted, `invalid` → email
cleared (no-email), catch-all or `unknown` → a test mail decides (below). Each check is capped
at 60 s; definitive results are cached in `email_verification_cache`:
1. Own SMTP check (`smtp_check.py`, free): syntax → DNS MX (lowest preference first;
   A-record fallback; no domain / null MX → `invalid`) → connect to the MX on port 25,
   `MAIL FROM` our sender, `RCPT TO` the address, then `RCPT TO` a random address at the
   same domain. No message is ever sent. `valid` = the address is accepted and the random
   one is refused. `invalid` = only an explicit "no such mailbox" answer (5.1.x / 5.2.1 or
   that wording). Catch-all domains (the random address is accepted too) come back as `valid`
   with `accept_all`: no checker can prove those mailboxes, QEV included, so they get a test mail.
   Policy/IP blocks (5.7.x), greylisting (4xx) and timeouts are `unknown`. Role addresses (`info@`, `contact@`) are not penalised.
2. Only `unknown` results go to QuickEmailVerification (`QEV_API_KEY`, 100 free credits a
   day).
3. If QEV is not set, out of credits (402) or failing, Abstract's Email Reputation API
   (`ABSTRACT_API_KEY`, 100 free requests a **month**, 1/s) answers this and every later
   inconclusive address in the run. Only a clear `undeliverable` (no mailbox, no domain,
   bad format) counts as `invalid`; catch-all is `valid`; anything else stays `unknown`.
   If Abstract is not set or also fails (401 bad key, 422/403 quota), the result is
   `unknown` and the game is not accepted. A fallback error is never `valid`.
Port 25 must be reachable: it is on GitHub-hosted runners, usually not on home networks.
`python Email_Verifier/verify_single.py ADDRESS [--smtp-only | --qev]` checks one address;
`python Email_Verifier/verify_bulk.py FILE.csv [--smtp-only | --qev]` checks a CSV (`email` column)
and writes `FILE_verified.csv` with result, reason, accept_all and source columns.
To check a pasted list of addresses that are not games (no database, no mail sent), run the
manual **Verify email list** workflow (`verify-emails.yml`, `Email_Verifier/verify_list.py`) with
the addresses as its input (max 100); the verdict table (send / do not send / unknown) is in the
run summary and log.

**Test mails** (`Mail_Sender/address_probe.py`, last step of `verify.yml`) settle what the checkers
cannot: a catch-all address, or one whose server refused the check. The address gets one short
mail, once ever, from a separate test mailbox (login encrypted in `oauth_tokens`, row
`bounce-probe`; never in `sender_accounts`, so no outreach leaves it). The lead stays in
`Verifying` meanwhile. For a campaign lead only the To and Cc it would use are tested, in one mail with the same To and Cc.
No daily limit is set here; when Gmail refuses to send more, sending pauses and resumes by itself.
Without a `bounce-probe` row nothing is tested and catch-all counts as `valid` again.

| `address_tests.status` | Meaning | What happens to the lead |
|---|---|---|
| `queued`, `sending`, `waiting` | not sent yet, being sent, sent under 5 minutes ago | waits in `Verifying` |
| `ok` | no bounce after 5 minutes (still watched for 5 days) | goes on |
| `delayed` | Gmail reports it is still trying (usually after a day) | held: its mail is not sent |
| `blocked` | refused as spam or by policy: not proof of a dead address | not accepted, reason shown; held if already accepted |
| `bounced` | dead address, or a server that stayed unreachable for about 3 days | campaign lead `Bounced`; game back to no-email |

`reply-watch.yml` reads the test mailbox (inbox and Spam) every 10 minutes. A late bounce takes the
lead out of `Accepted`, `Drafted` or `Scheduled`; a mail already sent only gets its campaign lead
marked `Bounced` (unless the studio answered). `delayed` returns to `ok` 5 days after sending if no
bounce came. Nothing is sent to an address whose test is in any state but `ok`
(`pipeline.address_hold`). Every step is kept in `address_test_log` and shown under **Test mail
history** on the lead, with any answer the studio gave. When a result leaves work and no verify run
is active, the same job starts `verify.yml`.

**Bounces** (`Mail_Sender/bounces.py`, nightly in `review-mails.yml` before the reply
scan): reads bounce notices
(mailer-daemon / postmaster) from Gmail All Mail without marking them read. Only bounces
received after this was first switched on are handled (`mail_bounce_state`), each once
(`mail_bounce_log`). Only "mailbox / domain does not exist" (DSN 5.1.x, 5.2.1 or that
wording) counts, plus Google Groups refusing outside senders ("the group you tried to
contact ... may not exist, or you may not have permission to post"), since that address
never takes our mail; spam blocks, full mailboxes and delays are logged and ignored. The
matching `Sent` game follows the dead-address rule above and the address is cached as
invalid. `python Mail_Sender/bounces.py --report --since YYYY-MM-DD` is a read-only check.
`Sent` means Gmail accepted the message, not proof of final delivery to the recipient.
The metadata table is additive and does not change dashboard columns. A code rollback
can leave that table in place. Preserve unresolved `Sending` rows and their metadata
during rollback so delivery evidence is not lost.

## 4. Review replies — automatic (`reply-watch.yml` every 10 minutes, `review-mails.yml` nightly)
Read-only on every sending mailbox (nothing is marked read); no mail is sent. Verified replies
to retained outgoing message IDs flip `Sent → Replied`, and each conversation is stored for
the Replies view. Older sends without retained message IDs require manual confirmation.
Both jobs run `Mail_Sender/reply_watch.py` and are started by the dashboard worker's clock
(`webapp/daily.js`), not by a GitHub schedule. They share one concurrency group, so they never
read a mailbox at the same time.

- **Quick check** (`reply-watch.yml`, every 10 minutes, about a minute; also the dashboard's
  *Refresh replies*). Reads only the mail that arrived since the last check. Each mailbox has a
  stored position (table `mailbox_cursor`): Gmail API mailboxes use the mailbox history
  (`historyId`), IMAP mailboxes (app passwords, Microsoft) the UIDs of INBOX, Spam/Junk and
  Sent. A mailbox without a usable position (first run, history older than Gmail keeps, a
  renumbered folder) is read like the full check, once. The position moves only after a
  mailbox was read and stored completely, and each check reads the previous check's mail once
  more, so a failed run or a mail registered minutes after its reply arrived loses nothing.
  Set the worker variable `REPLY_WATCH=off` to stop it.
- **Full check** (`review-mails.yml`, 00:30 UTC / 06:00 IST). First new bounce notices are
  handled (see *Bounces* above), then every message of the scan window (90 days) is read
  again, whatever the stored positions. It is the safety net: it finds a reply to a mail that
  was registered long after the reply arrived, and refreshes read flags of IMAP mailboxes
  (Gmail API mailboxes report a changed read flag to the quick check).

A reply is matched by its **thread**, not its sender: our outgoing Message-ID (unique per
mail) must appear in its `In-Reply-To`/`References`, it must be dated after the send, and it
must not come from our own mailbox or a delivery system (mailer-daemon, postmaster,
Exchange, delivery reports). Studios often answer from another address (a personal address
at the studio, a `+tag` dropped, a helpdesk), and those count. A reply without any thread
headers counts only when it has a reply subject and comes from exactly the address we wrote
to. Each mailbox's INBOX **and** Spam/Junk folder are read, headers only, in bulk, read-only;
for Gmail API mailboxes that includes replies Gmail filed outside our thread.
*Mark as read* also finds replies sitting in Spam.

The **Replies view** shows one conversation per game: your pitch, then every message after it
in order, the studio's (`direction='in'`) and your own answers in the same thread
(`direction='out'`). Its state comes from the latest message: **Unread** (a studio message is
unread), **Needs reply** (you've read it, your turn), **Replied** (you sent the last message).
*Mark as read* marks the whole conversation read, here and in the mailbox.

### Sending an approved reply (`send-replies.yml`)
A reply the owner approved is queued in `reply_outbox` (`pipeline.queue_reply`: conversation,
receiving mailbox, recipient, subject, text, and the Message-ID of the studio's mail it
answers) and sent by `Mail_Sender/reply_send.py` from that mailbox, in the same thread. A row
is sent at most once (`queued → sending → sent`, or `failed` with the reason); one studio mail
can be answered once. The job is started by hand and queues nothing itself.

### Reply reviews (`reply_reviews`)
A review records that a conversation was looked at and what was decided, so a later scan only
covers what is new. One row per game: `reviewed_at`, `reviewed_through` (the time of the newest
message the review covered; by default the newest stored message of that game), `decision`
and an optional `note` (max 500 characters):

- **replied**: we answered.
- **skipped**: chose not to answer, e.g. an unpaid offer.
- **no_action**: nothing to answer (auto-reply, polite no, or we already wrote last).
- **follow_up**: nudge them on or after `follow_up_after` (YYYY-MM-DD, required).

Each conversation gets a `review_state`: **Not reviewed**, **New since review** (a studio
message arrived after `reviewed_through`), **Follow-up due** (the follow-up date has come) or
**✓ Reviewed** (nothing to do). The next scan covers everything except ✓ Reviewed. The Replies
view shows the state on each thread, counts how many are left "to review", sorts them first
with **To review first**, and has a *Save review* form in the open thread.

Writes go through `POST /api/act` with `review_conversation(s)`: either `{appid, decision, note?,
follow_up_after?, reviewed_through?}` or `{reviews: [...]}` (at most 200, one per appid). Saving
again replaces the game's review. A game with no conversation is reported in `missing` and
not stored. The table is created on demand (webapp `reviews.js`) and by the Python schema setup.

### Campaigns (`campaigns`, `research_campaign`)
A campaign is a named set of leads with its own mail templates, brief and status. Leads of every
campaign live in `research_campaign`, one row per lead, with every address found for it in
`research_campaign_email`. `strategy` is the campaign's key. The campaign itself is a row in
`campaigns` (webapp `campaigns.js`; `Mail_Sender/campaign.py` keeps the same schema):

- `status`: `Active`, `Paused` or `Completed`. Only an Active campaign's approved mails are sent;
  the others stay `Scheduled` until it is Active again.
- `templates_key`: the R2 file with its mail templates (`campaign/<strategy>/templates.txt`).
- `brief`: text for the agent that researches and drafts (who the leads are, what the mail is for).
- `config` (JSON): the words the table uses (`labels`), the extra per-lead `fields` (which are
  table columns, which are filters) and `fallback_template`.

A lead has a few fixed fields (`studio` is its name, `what_they_make` its description, `website`,
the mail fields). Anything else a campaign keeps per lead is in `custom`, a JSON object keyed by
the campaign's field keys. Nothing in the pipeline depends on what kind of lead a campaign holds.

The first campaign (`strategy18`, studios found by research) was imported before campaigns
existed. A strategy with leads and no `campaigns` row is treated as that kind of campaign
(`LEGACY_CONFIG`): its own columns `state`, `registered`, `platforms`, `steam_game`, `linkedin`,
`founders`, templates file `campaign_mails.txt`, templates 1 to 3, fallback template 3 and the
studio research procedure. Saving its settings writes its row and keeps all of that.

The Campaigns tab lists the campaigns (with leads, mails sent, replies, reply rate and bounces),
and a campaign opens on four tabs: **Leads** (the table; its columns and filters come from the
campaign's fields), **Sequence** (the mail templates, editable), **Settings** (name, status,
brief, words, fields) and **Analytics** (per template and per sending mailbox). Steam games are
shown as a row too; they stay in `scrape_tracker`.

- **New campaign**: name it in the Campaigns tab. Its key is made from the name.
- **Import leads** (Leads tab): a CSV file or pasted rows, then say what each column is (name,
  email, website, description, or kept as a field). Leads arrive as `New`. A row is skipped, and
  listed with the reason, when it has no name or usable address, repeats an address of an earlier
  row, or its address already belongs to a lead of any campaign or has bounced before. An address
  that is in the Steam tracker is added with the "Already in tracker" flag, so it is held. An
  imported lead has no write-up file; the first research creates one from its fields
  (`campaign/<strategy>/<id>.md`).

A lead has its own mail state in `mail_status` and never enters `scrape_tracker`:

`New -> Verifying -> Accepted -> Drafted -> Scheduled -> Sending -> Sent` (or `Bounced`, `Rejected`)

- **Accept** (Campaign view) moves `New -> Verifying` and starts `verify.yml`. A studio that is
  already in the Steam tracker (`tracker_match`, or the "Already in tracker" flag) is held and
  must be accepted on its own from its side panel.
- **Verify** (`Mail_Sender/campaign.py --verify`, second step of `verify.yml`) checks every
  address. Failed ones are dropped and the lead goes on with the rest: To is the first valid
  address in research order, Cc is at most one other valid address of type Company,
  Personal/named or Careers. With no valid address the lead returns to `New` with `email_issue`,
  or becomes `Bounced` when test mails bounced and nothing else is left.
- **Research, then draft** (agent, through the MCP tools `list_campaign_queue`,
  `get_campaign_context`, `save_campaign_research`, `save_campaign_draft`; rules in webapp
  `campaign-work.js`). The agent researches what the studio did in the last 30 days and saves
  it: the findings are appended to the studio's write-up as a dated "Recent activity" section,
  with a verdict (`ok`, `no_recent_activity`, `do_not_send`) and the templates the studio fits.
  The server then chooses the template: the least used one of the campaign that the lead fits,
  and none above 40% of drafts while another fits. A draft is refused without research from the
  last 7 days. A lead with no recent activity gets the campaign's `fallback_template` (3 for
  the first campaign; with none set, the lead waits in Accepted). `do_not_send` leaves the lead
  in Accepted for the owner. The Accepted view has no draft button for campaign leads. The agent
  gets the campaign's brief and procedure with each lead (`get_campaign_context`).
- **Templates**: one file per campaign, one `#Campaign Mail - N   (when it fits)` block per
  template, edited in the Sequence tab. The first campaign's file is R2 key `campaign_mails.txt`
  (repo copy `Mail_Sender/campaign_mail_templates.txt`). No redeploy.
- **Schedule** (Drafts) moves `Drafted -> Scheduled`.
- **Send**: the send run (`mailer.py`) sends the Steam mails first, then campaign mails with
  the room left in the same 24h account caps (both are counted in `mail_send_log`). A sent
  campaign mail is registered in `direct_outreach`, so the reply scan follows it and replies
  appear in the Replies view. `campaign.py --resolve-sending STRATEGY ID sent|retry` settles a
  mail left in `Sending`.
- **Bounces**: a dead To address marks the lead `Bounced`; a dead Cc address is noted on it.

### Direct outreach (`direct_outreach`)
Mails sent by hand, outside the SRE send run, to studios that are not leads (e.g. a careers
inbox) are tracked here so their replies still reach the Replies view. One row per mail:
`campaign` (e.g. "Strategy 12"), `studio`, `contact`, `email`, `mailbox` (the sending
mailbox, which must be one SRE can read), `subject`, `message_id` (the mail's RFC Message-ID,
unique), `sent_at`.

- **Conversation key:** `-id`. A negative key in `mail_replies` / `reply_reviews` is a direct
  mail and can never collide with a Steam appid (webapp `direct.js`).
- **Reply scan:** the nightly review (and the Refresh button) follows every direct mail's
  thread in its mailbox with the same matching rule as SRE mails (`pipeline.direct_threads`).
  Only threads with a reply are stored, and no lead's status is touched.
- **Replies view:** the thread is named after the studio, carries a ✉️ campaign tag instead of
  a Steam link, and can be marked read and reviewed like any other conversation.
- **Register a mail:** `pipeline.add_direct_outreach(campaign, studio, email, mailbox,
  message_id, sent_at, contact=, subject=)` (idempotent on `message_id`). Also label the thread
  with the campaign name in Gmail so it is easy to find there.

---

## Cold-mail templates (in R2)
The 3 templates are the drafter's source of truth at R2 key `cold_mails.txt`. Edit and push:
```
python SRE.py --sync-templates                          # push the tracked templates file
python SRE.py --sync-templates path\to\Cold_Mails.txt   # or push a specific file
```
No redeploy needed — the next draft run reads the new templates.

---

## Launcher reference (`python SRE.py <command>`)
| Command | Does |
|---|---|
| `--discover` | discovery → stage to Turso + R2 (the nightly job's first step) |
| `--draft-mails` | AI-draft cold mails for `Accepted` leads → R2 manifests (`draft.yml`; `DRAFT_LIMIT` env / the `limit` input drafts only the first N) |
| `--verify-accepted` | check email + media of `Verifying` games → `Accepted` or back to no-email (`verify.yml`) |
| `--send-mails` | send `Scheduled` mails (`send.yml`); `--dry-run`, `--limit N` locally |
| `--check-replies` | read new mail in every sending mailbox for replies → `Replied`, store conversations (`reply-watch.yml`, every 10 min) |
| `--review-mails` | handle new bounces, then the same reply check over the whole scan window (`review-mails.yml`, nightly) |
| `--repair-invalid` | quarantine existing unsent rows with missing/invalid recipients |
| `--sync-templates` | push cold-mail templates → R2 |
| `--sync-media` | mirror local staged media → R2 |
| `--cleanup-r2 [--apply]` | audit/apply DB-authoritative R2 cleanup |
| `--snap-db` | dump live Turso DB → `last_cache.sqlite` (DB Browser) |
| `--review` | local Tkinter reviewer (Game / No-Mail / Mail approval) |
| `--delete [ids]` | local GUI review-before-delete those appids |
| `--irrelevants-list` | legacy local vision triage via headless `claude -p`; prints appids to feed `--delete` |
| `--noseed-urls` / `--ingest-mailids` | manual local email-scrape contract (superseded by Hermes in the cloud) |

---

## Secrets
**GitHub repo → Settings → Secrets → Actions** (the workflows):
`TURSO_DATABASE_URL`, `TURSO_AUTH_TOKEN`, `R2_PUBLIC_BASE`, `R2_BUCKET`, `R2_ACCOUNT_ID`,
`R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `TRIAGE_BASE_URL`, `TRIAGE_MODEL`,
`TRIAGE_API_KEY` (Hermes; also a local drafting fallback), `MAIL_WRITER_BASE_URL`, `MAIL_WRITER_MODEL`,
`MAIL_WRITER_API_KEY` (drafting), `QEV_API_KEY` (optional fallback for addresses the SMTP check cannot settle),
`ABSTRACT_API_KEY` (optional second fallback once QEV is out of credits),
`GMAIL_USER`, `GMAIL_APP_PASSWORD`, `SENDER_ACCOUNTS` (JSON of email to app password for the
rotating senders), `MS_TOKEN_KEY` (encrypts Microsoft sign-in tokens), `KIMCHI_API_KEY`, and for Epic
`EPIC_TURSO_DATABASE_URL`, `EPIC_TURSO_AUTH_TOKEN`.

**Cloudflare review Worker secrets**: `TURSO_URL`, `TURSO_TOKEN`, `GH_REPO`
(`zacshak/Studio_Reach_Engine`), and `GH_PAT` with Actions write permission. Optional
var `GH_REF` sets the dispatched branch (default `master`).
R2 access uses the `MEDIA` binding. The dashboard and MCP are intentionally public.
Cloudflare Browser Integrity Check still applies to dashboard writes (`POST /api/act`),
so scripted non-browser clients get HTTP 403 there; only `GET /api/state` and `/media/`
are exempt (see `db-mcp/README.md`).

### Triage storage and state rollout

Triage lives in `scrape_tracker` (the old R2 JSON files are retired). The `Triaged` /
`Accepted` states replaced `Pending`-with-a-decision and `Writing`, and the human Keep
became a plain `pass`. `node webapp/migrate-states.mjs` is idempotent:
1. Run it once — it installs the cleanup guard for the new states, turns `kept` into
   `pass`, moves triaged `Pending` rows to `Triaged` and `Writing` rows to `Accepted`.
2. Deploy the review Worker (`webapp`), then the MCP Worker (`db-mcp`), and merge the
   Python code to `master` (GitHub Actions run from `master`).
3. Run `node webapp/migrate-states.mjs --drop-legacy` once no old Python job is running;
   it drops the retired `triage_kept` column (old Python code would re-add it).

### Cleanup deployment order

Run `node webapp/migrate-cleanup.mjs` before deploying updated cleanup or discovery code.
First stop old cleanup dispatch and allow in-flight cleanup invocations to finish.
Do not overlap old tokenless cleanup with the new token-aware Worker.
The migration adds lease ownership, an empty discovery retry table, and
insert/reactivation guards while durable cleanup jobs own a game ID.
It does not delete lead rows. If old cleanup jobs overlap live rows, it stops for review.
Nightly reconciliation queues cleanup rather than deleting objects from a stale snapshot.
The review Worker's minute cron removes objects and metadata before releasing the job.
To roll back application code, leave the additive cleanup guards and queue in place.
Do not restore tokenless cleanup while token-aware cleanup can run.

### Discovery partial completion

A confirmed HTTP 404 or 410 during a screenshot export records local missing-media
evidence. Sync skips that incomplete folder without publishing it or acknowledging
its `pending_discovery` job. The next discovery run fetches fresh Steam metadata
and retries the export. No game rows are deleted for this condition.

If all remaining jobs have this evidence and uploads succeeded, the workflow exits
zero with a warning and a **partial completion** Actions summary listing uploaded
counts and deferred appids. GitHub displays a green run, but the summary explicitly
does not claim every game was processed. Other export errors, unclassified pending
work, finder failures, database failures, and R2 failures still produce a failed run.
