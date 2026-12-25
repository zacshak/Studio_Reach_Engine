import test from 'node:test';
import assert from 'node:assert/strict';
import {DatabaseSync} from 'node:sqlite';
import {REVIEW_SCHEMA, REVIEWS_SQL, reviewMap, reviewState, saveReviews} from './reviews.js';

function fixture(t) {
  const db = new DatabaseSync(':memory:'); t.after(() => db.close());
  db.exec(`CREATE TABLE mail_replies(reply_id TEXT PRIMARY KEY, appid INTEGER, received_at TEXT, direction TEXT);
    INSERT INTO mail_replies VALUES('<a1>',1,'2026-11-16T04:54:14Z','in'),('<a2>',1,'2026-11-20T09:00:00Z','out'),
                                   ('<b1>',2,'2026-11-21T02:14:59Z','in')`);
  const run = async (_env, stmts) => stmts.map(([q, ...args]) => db.prepare(q).all(...args).map(r => Object.values(r)));
  return {db, run};
}

test('a review covers every message seen so far and can be replaced later', async t => {
  const {db, run} = fixture(t);
  const first = await saveReviews({}, {appid: 1, decision: 'skipped', note: 'unpaid, declined'}, run);
  assert.deepEqual(first.missing, []);
  assert.equal(first.saved[1].reviewed_through, '2026-11-20T09:00:00Z');   // newest message of that game
  assert.match(first.saved[1].reviewed_at, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/);
  await saveReviews({}, {appid: 1, decision: 'follow_up', follow_up_after: '2027-01-05', note: 'nudge'}, run);
  const rows = db.prepare(REVIEWS_SQL).all(1, 0).map(r => Object.values(r));
  assert.equal(rows.length, 1);                                             // upsert, not a second row
  assert.deepEqual(reviewMap(rows)[1], {reviewed_at: rows[0][1], reviewed_through: '2026-11-20T09:00:00Z',
    decision: 'follow_up', follow_up_after: '2027-01-05', note: 'nudge'});
});

test('batch saves report games without a conversation instead of inventing a review', async t => {
  const {run} = fixture(t);
  const r = await saveReviews({}, {reviews: [{appid: 1, decision: 'replied'}, {appid: 2, decision: 'no_action',
    reviewed_through: '2026-11-21T02:14:59Z'}, {appid: 99, decision: 'skipped'}]}, run);
  assert.deepEqual(Object.keys(r.saved).map(Number), [1, 2]);
  assert.deepEqual(r.missing, [99]);
  await assert.rejects(saveReviews({}, {appid: 99, decision: 'skipped'}, run), /None of those games/);
});

test('bad input is refused before touching the database', async t => {
  const {run} = fixture(t);
  for (const [body, why] of [
    [{appid: 1, decision: 'maybe'}, /decision must be/],
    [{appid: 0, decision: 'skipped'}, /valid appid/],
    [{appid: 1, decision: 'follow_up'}, /follow_up_after/],
    [{appid: 1, decision: 'skipped', follow_up_after: '2027-01-05'}, /follow_up_after/],
    [{appid: 1, decision: 'follow_up', follow_up_after: '5 Jan'}, /follow_up_after/],
    [{appid: 1, decision: 'skipped', note: 'x'.repeat(501)}, /note/],
    [{appid: 1, decision: 'skipped', reviewed_through: 'yesterday'}, /reviewed_through/],
    [{reviews: [{appid: 1, decision: 'skipped'}, {appid: 1, decision: 'replied'}]}, /only once/],
    [{reviews: []}, /between 1 and/]]) {
    await assert.rejects(saveReviews({}, body, run), why);
  }
  assert.match(REVIEW_SCHEMA, /CHECK \(decision IN \('replied','skipped','no_action','follow_up'\)\)/);
});

test('review state: new studio messages reopen a thread, follow-ups come due on their date', () => {
  const conv = (...msgs) => ({messages: msgs.map(([direction, received_at]) => ({direction, received_at}))});
  const c = conv(['in', '2026-11-16T04:54:14Z'], ['out', '2026-11-20T09:00:00Z']);
  const review = (extra) => ({reviewed_through: '2026-11-20T09:00:00Z', decision: 'skipped', ...extra});
  assert.equal(reviewState(c, null), 'unreviewed');
  assert.equal(reviewState(c, review()), 'reviewed');
  assert.equal(reviewState(conv(['in', '2026-11-16T04:54:14Z'], ['in', '2026-12-01T00:00:00Z']), review()), 'new_activity');
  assert.equal(reviewState(conv(['out', '2026-12-01T00:00:00Z']), review({reviewed_through: '2026-11-01T00:00:00Z'})), 'reviewed');
  const fu = review({decision: 'follow_up', follow_up_after: '2027-01-05'});
  assert.equal(reviewState(c, fu, '2027-01-04'), 'reviewed');
  assert.equal(reviewState(c, fu, '2027-01-05'), 'follow_up_due');
});
