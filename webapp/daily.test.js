import assert from 'node:assert/strict';
import test from 'node:test';
import { dailyStart, dailyStarts, lastMark, DAILY_JOBS } from './daily.js';

const at = (text) => Date.parse(text);
const env = { GH_REPO: 'o/r', GH_PAT: 'p' };
const [discover, replies] = DAILY_JOBS;
// GitHub stand-in: answers the latest-run read per workflow file, records dispatches.
function github(lastByFile = {}) {
  const calls = [];
  const fetcher = async (url, options = {}) => {
    const path = new URL(url).pathname;
    calls.push(`${options.method || 'GET'} ${path}`);
    if (options.method === 'POST') return new Response(null, { status: 204 });
    const file = path.split('/').at(-2);
    return Response.json({ workflow_runs: lastByFile[file] ? [lastByFile[file]] : [] });
  };
  return { calls, fetcher, dispatched: () => calls.filter(c => c.startsWith('POST')).map(c => c.split('/').at(-2)) };
}

test('the daily marks: discovery 01:00 IST, reply check 06:00 IST', () => {
  assert.deepEqual([discover.workflow, discover.hour, discover.minute], ['discover', 19, 30]);   // 19:30 UTC = 01:00 IST
  assert.deepEqual([replies.workflow, replies.hour, replies.minute], ['replies', 0, 30]);       // 00:30 UTC = 06:00 IST
  const ist = (job) => new Date(lastMark(job, at('2026-12-13T12:00:00Z')) + 5.5 * 3600000).toISOString().slice(11, 16);
  assert.equal(ist(discover), '01:00');
  assert.equal(ist(replies), '06:00');
  assert.equal(lastMark(discover, at('2026-12-12T19:32:00Z')), at('2026-12-12T19:30:00Z'));
  assert.equal(lastMark(discover, at('2026-12-12T19:29:00Z')), at('2026-12-11T19:30:00Z'));
  assert.equal(lastMark(replies, at('2027-01-01T00:32:00Z')), at('2027-01-01T00:30:00Z'));
});

test('starts a job once after its mark, and not again that day', async () => {
  const before = github({ 'review-mails.yml': { status: 'completed', created_at: '2026-12-12T06:40:40Z' } });
  assert.equal(await dailyStart(env, replies, { now: at('2026-12-13T00:32:00Z'), fetcher: before.fetcher }), 'started');
  assert.deepEqual(before.calls, ['GET /repos/o/r/actions/workflows/review-mails.yml/runs', 'POST /repos/o/r/actions/workflows/review-mails.yml/dispatches']);
  const after = github({ 'review-mails.yml': { status: 'in_progress', created_at: '2026-12-13T00:32:05Z' } });
  assert.equal(await dailyStart(env, replies, { now: at('2026-12-13T00:42:00Z'), fetcher: after.fetcher }), 'already ran today');
  assert.deepEqual(after.dispatched(), []);
  const next = github({ 'review-mails.yml': { status: 'completed', created_at: '2026-12-13T00:32:05Z' } });
  assert.equal(await dailyStart(env, replies, { now: at('2026-12-14T00:32:00Z'), fetcher: next.fetcher }), 'started');
});

test('discovery starts at 19:32 UTC through discover.yml', async () => {
  const gh = github({ 'discover.yml': { status: 'completed', created_at: '2026-12-11T11:39:26Z' } });
  assert.equal(await dailyStart(env, discover, { now: at('2026-12-12T19:22:00Z'), fetcher: gh.fetcher }), 'outside the start window');
  assert.equal(await dailyStart(env, discover, { now: at('2026-12-12T19:32:00Z'), fetcher: gh.fetcher }), 'started');
  assert.deepEqual(gh.dispatched(), ['discover.yml']);
});

test('a run started by hand after the mark counts for that day', async () => {
  const manual = github({ 'review-mails.yml': { status: 'completed', created_at: '2026-12-13T01:10:00Z' } });
  assert.equal(await dailyStart(env, replies, { now: at('2026-12-13T09:02:00Z'), fetcher: manual.fetcher }), 'already ran today');
  assert.deepEqual(manual.dispatched(), []);
});

test('waits for a run that is still going and retries after GitHub refuses', async () => {
  const running = github({ 'review-mails.yml': { status: 'in_progress', created_at: '2026-12-13T00:10:00Z' } });
  assert.equal(await dailyStart(env, replies, { now: at('2026-12-13T00:32:00Z'), fetcher: running.fetcher }), 'a run is still active');
  assert.deepEqual(running.dispatched(), []);
  await assert.rejects(dailyStart(env, replies, { now: at('2026-12-13T00:32:00Z'), fetcher: async () => new Response('down', { status: 502 }) }), /github 502/);
  const later = github({ 'review-mails.yml': { status: 'completed', created_at: '2026-12-12T06:40:40Z' } });   // nothing started: the next tick tries again
  assert.equal(await dailyStart(env, replies, { now: at('2026-12-13T00:42:00Z'), fetcher: later.fetcher }), 'started');
});

test('a missed night is skipped once its window has passed, never started in the daytime', async () => {
  const gh = github({ 'discover.yml': { status: 'completed', created_at: '2026-12-11T11:39:26Z' } });
  assert.equal(await dailyStart(env, discover, { now: at('2026-12-12T23:22:00Z'), fetcher: gh.fetcher }), 'started');          // 3h52 after the mark
  assert.equal(await dailyStart(env, discover, { now: at('2026-12-12T23:32:00Z'), fetcher: gh.fetcher }), 'outside the start window');
  assert.equal(await dailyStart(env, discover, { now: at('2026-12-13T07:02:00Z'), fetcher: gh.fetcher }), 'outside the start window');
  assert.equal(await dailyStart(env, replies, { now: at('2026-12-13T12:42:00Z'), fetcher: gh.fetcher }), 'outside the start window');
  assert.deepEqual(gh.dispatched(), ['discover.yml']);
});

test('only looks every ten minutes, and each job can be switched off', async () => {
  const gh = github();
  for (const minute of ['00:30', '00:31', '00:33', '00:40'])
    assert.equal(await dailyStart(env, replies, { now: at(`2026-12-13T${minute}:00Z`), fetcher: gh.fetcher }), 'not this minute');
  assert.equal(await dailyStart({ ...env, REPLY_CHECK: 'off' }, replies, { now: at('2026-12-13T00:32:00Z'), fetcher: gh.fetcher }), 'disabled');
  assert.equal(await dailyStart({ ...env, NIGHTLY_DISCOVERY: 'off' }, discover, { now: at('2026-12-12T19:32:00Z'), fetcher: gh.fetcher }), 'disabled');
  assert.deepEqual(gh.calls, []);
});

test('dailyStarts runs every job; one failing does not stop the other', async () => {
  const lines = [];
  const log = { log: l => lines.push(l), error: l => lines.push(l) };
  const fetcher = async (url, options = {}) => {
    if (String(url).includes('discover.yml')) return new Response('nope', { status: 500 });
    return options.method === 'POST' ? new Response(null, { status: 204 }) : Response.json({ workflow_runs: [] });
  };
  await dailyStarts(env, { now: at('2026-12-12T19:32:00Z'), fetcher }, log);      // inside both windows (replies: 19h02 after 00:30 is outside)
  assert.equal(lines.length, 1);
  assert.match(lines[0], /daily_start_failed.*discover.*github 500/);
  lines.length = 0;
  await dailyStarts(env, { now: at('2026-12-13T00:32:00Z'), fetcher }, log);
  assert.deepEqual(lines.map(l => JSON.parse(l)), [{ event: 'daily_start', workflow: 'replies', result: 'started' }]);
});
