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
