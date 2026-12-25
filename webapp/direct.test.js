import test from 'node:test';
import assert from 'node:assert/strict';
import {DatabaseSync} from 'node:sqlite';
import {DIRECT_SCHEMA, conversationKey, isDirect} from './direct.js';
import {REPLIES_SQL} from './worker.js';
import {saveReviews} from './reviews.js';

test('replies of a direct outreach mail are named after its studio; games keep their game name', t => {
  const db = new DatabaseSync(':memory:'); t.after(() => db.close());
  db.exec(`CREATE TABLE scrape_tracker(appid INTEGER PRIMARY KEY, game_name TEXT);
    CREATE TABLE mail_replies(reply_id TEXT PRIMARY KEY, appid INTEGER, mailbox TEXT, from_name TEXT, from_addr TEXT,
      subject TEXT, received_at TEXT, status TEXT, body TEXT, our_subject TEXT, our_body TEXT, our_sent_at TEXT,
      updated_at TEXT, direction TEXT);
    ${DIRECT_SCHEMA};
    INSERT INTO scrape_tracker VALUES (2, 'Game Two');
    INSERT INTO direct_outreach(id, campaign, studio, contact, email, mailbox, message_id, sent_at)
      VALUES (2, 'Strategy 12', 'Studio Two', 'Ann', 'jobs@two.co', 'me@x.co', '<m@x>', '2026-12-08T11:45:05Z');
    INSERT INTO mail_replies(reply_id, appid, received_at, status, direction) VALUES
      ('<g>', 2, '2026-12-08T10:00:00Z', 'unread', 'in'), ('<d>', -2, '2026-12-09T10:00:00Z', 'unread', 'in');`);
  const rows = JSON.parse(Object.values(db.prepare(REPLIES_SQL).get(1, 0))[0]).sort((a, b) => a[1] - b[1]);
  assert.deepEqual(rows.map(r => [r[1], r[2], r[15], r[16], r[17]]), [
    [-2, 'Studio Two', 'Strategy 12', 'Ann', 'jobs@two.co'],     // same id 2, but never mixed up with game 2
    [2, 'Game Two', null, null, null]]);
});

test('conversation keys: games are positive, direct mails negative, zero and junk refused', () => {
  assert.equal(conversationKey('7'), 7);
  assert.equal(conversationKey(-3), -3);
  assert.ok(isDirect(-3) && !isDirect(7));
  for (const bad of [0, '0', 'x', 1.5, null]) assert.throws(() => conversationKey(bad), /invalid appid/);
});

test('a direct outreach conversation can be reviewed like a game', async t => {
  const db = new DatabaseSync(':memory:'); t.after(() => db.close());
  db.exec(`CREATE TABLE mail_replies(reply_id TEXT PRIMARY KEY, appid INTEGER, received_at TEXT, direction TEXT);
    INSERT INTO mail_replies VALUES('<d>', -4, '2026-12-09T10:00:00Z', 'in')`);
  const run = async (_env, stmts) => stmts.map(([q, ...args]) => db.prepare(q).all(...args).map(r => Object.values(r)));
  const r = await saveReviews({}, {appid: -4, decision: 'follow_up', follow_up_after: '2026-12-20'}, run);
  assert.equal(r.saved[-4].reviewed_through, '2026-12-09T10:00:00Z');
  await assert.rejects(saveReviews({}, {appid: 0, decision: 'skipped'}, run), /valid appid/);
});
