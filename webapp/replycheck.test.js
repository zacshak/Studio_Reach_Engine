import assert from 'node:assert/strict';
import test from 'node:test';
import { dailyReplyCheck, lastMark, REVIEW_AT_UTC } from './replycheck.js';

const at = (text) => Date.parse(text);
const env = { GH_REPO: 'o/r', GH_PAT: 'p' };
// GitHub stand-in: answers the latest-run read, records dispatches.
function github(last) {
  const calls = [];
  const fetcher = async (url, options = {}) => {
    calls.push(`${options.method || 'GET'} ${new URL(url).pathname}`);
    if (options.method === 'POST') return new Response(null, { status: 204 });
    return Response.json({ workflow_runs: last ? [last] : [] });
  };
  return { calls, fetcher, dispatched: () => calls.filter(c => c.startsWith('POST')).length };
}

test('the daily mark is 18:30 UTC, today once it has passed and yesterday before that', () => {
  assert.deepEqual(REVIEW_AT_UTC, { hour: 18, minute: 30 });
  assert.equal(lastMark(at('2026-12-12T18:32:00Z')), at('2026-12-12T18:30:00Z'));
  assert.equal(lastMark(at('2026-12-12T18:30:00Z')), at('2026-12-12T18:30:00Z'));
  assert.equal(lastMark(at('2026-12-12T06:02:00Z')), at('2026-12-11T18:30:00Z'));
  assert.equal(lastMark(at('2027-01-01T00:02:00Z')), at('2026-12-31T18:30:00Z'));
});

test('starts the reply check once after the mark, and not again that day', async () => {
  const before = github({ status: 'completed', created_at: '2026-12-12T06:03:14Z' });
  assert.equal(await dailyReplyCheck(env, { now: at('2026-12-12T18:32:00Z'), fetcher: before.fetcher }), 'started');
  assert.deepEqual(before.calls, ['GET /repos/o/r/actions/workflows/review-mails.yml/runs', 'POST /repos/o/r/actions/workflows/review-mails.yml/dispatches']);
  const after = github({ status: 'in_progress', created_at: '2026-12-12T18:32:05Z' });
  assert.equal(await dailyReplyCheck(env, { now: at('2026-12-12T18:42:00Z'), fetcher: after.fetcher }), 'already ran today');
  assert.equal(after.dispatched(), 0);
  const done = github({ status: 'completed', created_at: '2026-12-12T18:32:05Z' });
  assert.equal(await dailyReplyCheck(env, { now: at('2026-12-13T18:22:00Z'), fetcher: done.fetcher }), 'already ran today');
  assert.equal(await dailyReplyCheck(env, { now: at('2026-12-13T18:32:00Z'), fetcher: done.fetcher }), 'started');
});

test('a run started by hand after the mark counts for that day', async () => {
  const manual = github({ status: 'completed', created_at: '2026-12-12T19:10:00Z' });
  assert.equal(await dailyReplyCheck(env, { now: at('2026-12-13T09:02:00Z'), fetcher: manual.fetcher }), 'already ran today');
  assert.equal(manual.dispatched(), 0);
});

test('waits for a run that is still going, starts when there has never been one, retries after a failure', async () => {
  const running = github({ status: 'in_progress', created_at: '2026-12-12T18:10:00Z' });
  assert.equal(await dailyReplyCheck(env, { now: at('2026-12-12T18:32:00Z'), fetcher: running.fetcher }), 'a run is still active');
  assert.equal(running.dispatched(), 0);
  const never = github(null);
  assert.equal(await dailyReplyCheck(env, { now: at('2026-12-12T03:12:00Z'), fetcher: never.fetcher }), 'started');
  await assert.rejects(dailyReplyCheck(env, { now: at('2026-12-12T18:32:00Z'), fetcher: async () => new Response('down', { status: 502 }) }), /github 502/);
  const later = github({ status: 'completed', created_at: '2026-12-12T06:03:14Z' });     // nothing was started: the next tick tries again
  assert.equal(await dailyReplyCheck(env, { now: at('2026-12-12T18:42:00Z'), fetcher: later.fetcher }), 'started');
});

test('only looks every ten minutes, and can be switched off', async () => {
  const gh = github(null);
  for (const minute of ['18:30', '18:31', '18:33', '18:40'])
    assert.equal(await dailyReplyCheck(env, { now: at(`2026-12-12T${minute}:00Z`), fetcher: gh.fetcher }), 'not this minute');
  assert.equal(await dailyReplyCheck({ ...env, REPLY_CHECK: 'off' }, { now: at('2026-12-12T18:32:00Z'), fetcher: gh.fetcher }), 'disabled');
  assert.deepEqual(gh.calls, []);
});
