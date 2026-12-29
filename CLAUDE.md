# Notes for every session on this repository

## Database limits: read this before running or writing any query

The database is Turso, free plan. The limits are hard, per account and per calendar month:

- **500 million rows read**
- **10 million rows written**

When the month's reads are used up, Turso blocks **every** read until the 1st of the next month:
the dashboard, sending, reply checks, everything. This happened on 27 December 2026. The owner
does not want a paid plan, so the budget is what there is: about **16 million rows read a day**,
for everything together.

What counts:

- Every row a query **scans** is billed, not the rows it returns. `count(*)`, `DISTINCT`, `x % ?`,
  `lower(col)=?` or a filter without an index reads the whole table, every time.
- Every index entry and every row a trigger touches is a write. `CREATE INDEX` reads its table.
- `known_comingsoon` has over 100,000 rows. Never scan it.

What caused the block: an open dashboard tab read 38,790 rows for the leads every 45 seconds and
19,154 for the games every 30 seconds, about 5 million rows an hour, day and night.

Rules:

1. **Never poll a list.** The page asks `/api/changes` (3 rows) and reads a list only when its number
   moved (`webapp/changes.js`). A new table that a list is made from goes into `WATCHED` there.
2. **No query on a timer or inside a loop without an index.** Check it with `EXPLAIN QUERY PLAN`:
   `SEARCH`, not `SCAN`. An index on an expression is used only if the query is written the same way
   (`lower(trim(to_email))`).
3. **Work out the daily cost before adding or changing a query**: rows scanned x runs a day. Say so
   in the pull request. More than 1 million a day needs a better query.
4. A list split into parts must split by a key range (`rowid > ? AND rowid <= ?`), never by `id % n`:
   each part would scan the whole table.
5. When exploring the live data by hand or through the MCP `query` tool, use keys, narrow columns and
   `LIMIT`; do not repeat full reads, and never poll the database in a loop.
6. The reply check loads the list of sent mails (about 18,000 rows) only when a mailbox holds
   something new (`Mail_Sender/reply_watch.py`, `Book`). Keep it that way.

## "Did we already mail them?": check every mailbox, every time

The owner has said this more than once. Before saying that a game or studio was never mailed:

1. **Search the real Sent folder of all 14 sending mailboxes**, never only some of them. The 8 Google
   Workspace ones open with the service account. The other 6 (2 zacgamedev, 2 xrevise, 2 Gmail) open
   through **Composio**, which the owner connected for this (Gmail and Outlook).
2. **`mail_send_log` is not proof.** It starts on 11 November 2026; the Gmail mailboxes hold mails
   from months before that.
3. Look for the exact address (To and Cc), the studio's own domain and the game's name, with "Demo" and
   "Playtest" left out. Look for other games of the same studio too.
4. If one mailbox cannot be read, name it. Do not call the check complete.

## Never contact list

Owner's rule, no exceptions: **never** mail, reply to, pitch, test-mail or apply to these, or anyone
who works there:

- **Froglet** (Froglet Inc. / Froglet Games, `froglet.games`, the game *Cosmic Shore*)
- **Ayelet Studio** (Ayelet Labs, Ayelet Technology, `ayelet.studio`, the game *Son of Thanjai*)
- **Madras Mind Works** (Madras MindWorks, `madrasmindworks.com`, `madrasmindworks.in`)

How it is kept:

- Never add them as a lead or a game. If an import or a search brings them up, drop them and tell the owner.
- The database also refuses them: the triggers named `never_contact_*`. Never remove or work around
  these. If a table they are on is rebuilt, or the database is moved, create them again and test them.
- Mails sent outside the pipeline (Composio, Gmail, a job site) do not pass those triggers: check by hand.
