// The Replies view's reply-check indicator and the Refresh button, plus the server side.
import test from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import { readFileSync } from 'node:fs';
import worker from './worker.js';
import { replyCheckStatus, startReplyCheck } from './agent-actions.js';

const html = readFileSync(new URL('./public/index.html', import.meta.url), 'utf8');
const source = html.slice(html.indexOf('<script>') + 8, html.lastIndexOf('load();'));
const emptyState = { index: {}, counts: {}, pending: [], passed: [], flagged: [], noMail: [], mail: [], triageReviews: {} };
const tick = async (n = 6) => { for (let i = 0; i < n; i++) await new Promise(resolve => setImmediate(resolve)); };

// The page in a vm with a scriptable /api/replies/check answer.
function page(check) {
  const elements = new Map(), calls = [], timers = [];
  const state = { check, act: { ok: true }, actStatus: 200 };
  const fetch = async (url, options) => {
    calls.push(url === '/api/act' ? JSON.parse(options.body) : url);
    if (url === '/api/act') return { ok: state.actStatus === 200, status: state.actStatus, json: async () => state.act };
    if (url === '/api/replies/check') return state.check instanceof Error
      ? { ok: false, status: 500, json: async () => ({ error: state.check.message }) }
      : { ok: true, status: 200, json: async () => state.check };
    return { ok: true, status: 200, json: async () => (url === '/api/state' ? emptyState : { conversations: [] }) };
  };
  const ctx = vm.createContext({ fetch, AbortSignal, URL, console, clearTimeout, Date,
    setTimeout: (fn, ms) => { timers.push([fn, ms]); return timers.length; },
    localStorage: { getItem: () => null, setItem() {} }, Image: class {},
    document: { querySelector: key => { if (!elements.has(key)) elements.set(key, { innerHTML: '', textContent: '', className: '', querySelectorAll: () => [] }); return elements.get(key); },
      querySelectorAll: () => [], addEventListener() {} } });
  vm.runInContext(source, ctx);
  const run = code => vm.runInContext(code, ctx);
  return { run, calls, timers, state, view: () => elements.get('#view').innerHTML, toast: () => elements.get('#toast')?.textContent || '' };
}
const open = async (p) => { await p.run('load()'); p.run("openTab('replies')"); await tick(); };
const button = (view) => /<button ([^>]*)onclick="refreshReplies\(\)">([^<]*)<\/button>/.exec(view);
const idle = { running: false, started_at: '2026-12-12T06:40:40Z', finished_at: '2026-12-12T07:12:00Z', conclusion: 'success', url: 'https://github.com/o/r/actions/runs/1' };
const running = { running: true, started_at: new Date(Date.now() - 4 * 60000).toISOString(), finished_at: null, conclusion: null, url: 'https://github.com/o/r/actions/runs/2' };

test('no check running: the line says so with when the last one finished, and Refresh can be pressed', async () => {
  const p = page(idle);
  await open(p);
  assert.match(p.view(), /class="check idle" role="status">.*No reply check running\. Last one finished /);
  const [, attrs, label] = button(p.view());
  assert.doesNotMatch(attrs, /disabled/);
  assert.match(label, /Refresh replies/);
});

test('a check is running: the line says so, and Refresh is disabled and cannot start another', async () => {
  const p = page(running);
  await open(p);
  assert.match(p.view(), /class="check running" role="status">.*Reply check running · started \d\d:\d\d \(4 min ago\)/);
  const [, attrs, label] = button(p.view());
  assert.match(attrs, /disabled/);
  assert.match(label, /Reply check running/);
  await p.run('refreshReplies()');                       // even called directly it does nothing
  assert.equal(p.calls.filter(c => c.action === 'trigger').length, 0);
});

test('pressing Refresh starts one check, disables the button at once, and a second press does nothing', async () => {
  const p = page(idle);
  await open(p);
  await p.run('refreshReplies()');
  assert.deepEqual(p.calls.filter(c => c.action === 'trigger'), [{ action: 'trigger', workflow: 'replies' }]);
  assert.match(button(p.view())[1], /disabled/);
  assert.match(p.view(), /Reply check running · starting/);
  await p.run('refreshReplies()');
  assert.equal(p.calls.filter(c => c.action === 'trigger').length, 1);
  // GitHub still lists the previous run for a few seconds: the button must stay disabled
  await p.run('loadReplyCheck()');
  assert.match(button(p.view())[1], /disabled/);
  p.state.check = { ...running, started_at: new Date().toISOString() };
  await p.run('loadReplyCheck()');
  assert.match(p.view(), /class="check running"/);
});

test('when the check finishes the list reloads, the button comes back, and a failure is shown as one', async () => {
  for (const [conclusion, line, note] of [['success', /class="check idle".*Last one finished/, /finished\. The list is up to date/],
                                         ['failure', /class="check bad".*Last one failed.*details/, /ended with a problem/]]) {
    const p = page(running);
    await open(p);
    const before = p.calls.filter(c => c === '/api/replies').length;
    p.state.check = { ...idle, conclusion, finished_at: new Date().toISOString() };
    await p.run('loadReplyCheck()');
    await tick();
    assert.match(p.view(), line);
    assert.doesNotMatch(button(p.view())[1], /disabled/);
    assert.equal(p.calls.filter(c => c === '/api/replies').length, before + 1);
    assert.match(p.toast(), note);
  }
});

test('the server refusing (a check started elsewhere) leaves the button to the real status', async () => {
  const p = page(idle);
  await open(p);
  p.state.actStatus = 409; p.state.act = { error: 'A reply check is already running. The list updates when it finishes.', refused: true };
  p.state.check = running;
  await p.run('refreshReplies()');
  await tick();
  assert.match(p.toast(), /already running/);
  assert.match(button(p.view())[1], /disabled/);
});

test('status unavailable: says so and leaves Refresh usable (the server still refuses a second check)', async () => {
  const p = page(new Error('github 502'));
  await open(p);
  assert.match(p.view(), /Reply check status unavailable: github 502/);
  assert.doesNotMatch(button(p.view())[1], /disabled/);
});

// ---- server ----
const gh = (run) => {
  const calls = [];
  const fetcher = async (url, options = {}) => {
    calls.push(`${options.method || 'GET'} ${new URL(url).pathname}`);
    return options.method === 'POST' ? new Response(null, { status: 204 }) : Response.json({ workflow_runs: run ? [run] : [] });
  };
  return { calls, fetcher };
};
const env = { GH_REPO: 'o/r', GH_PAT: 'p' };

test('replyCheckStatus: queued and in-progress runs are running; a completed one reports how it ended', async () => {
  for (const status of ['queued', 'in_progress', 'waiting', 'pending', 'requested'])
    assert.deepEqual(await replyCheckStatus(env, gh({ status, conclusion: null, run_started_at: '2026-12-12T06:40:40Z', updated_at: '2026-12-12T06:41:00Z', html_url: 'u' }).fetcher),
      { running: true, started_at: '2026-12-12T06:40:40Z', finished_at: null, conclusion: null, url: 'u' });
  assert.deepEqual(await replyCheckStatus(env, gh({ status: 'completed', conclusion: 'failure', run_started_at: '2026-12-12T06:40:40Z', updated_at: '2026-12-12T07:12:00Z', html_url: 'u' }).fetcher),
    { running: false, started_at: '2026-12-12T06:40:40Z', finished_at: '2026-12-12T07:12:00Z', conclusion: 'failure', url: 'u' });
  assert.deepEqual(await replyCheckStatus(env, gh(null).fetcher), { running: false, started_at: null, finished_at: null, conclusion: null, url: null });
  await assert.rejects(replyCheckStatus({}, gh(null).fetcher), /GitHub access is not configured/);
});

test('startReplyCheck refuses while one is running and dispatches otherwise', async () => {
  const busy = gh({ status: 'in_progress', run_started_at: '2026-12-12T06:40:40Z' });
  await assert.rejects(startReplyCheck(env, busy.fetcher), (e) => e.refused && /already running/.test(e.message));
  assert.equal(busy.calls.filter(c => c.startsWith('POST')).length, 0);
  const free = gh({ status: 'completed', conclusion: 'success', run_started_at: '2026-12-12T06:40:40Z', updated_at: '2026-12-12T07:12:00Z' });
  await startReplyCheck(env, free.fetcher);
  // Refresh starts the quick check (new mail only), not the nightly full one
  assert.deepEqual(free.calls.filter(c => c.startsWith('POST')), ['POST /repos/o/r/actions/workflows/reply-watch.yml/dispatches']);
});

test('replyCheckStatus looks at both reply workflows: either one running counts, else the latest is reported', async () => {
  const two = (watch, nightly) => async (url) => Response.json({ workflow_runs: [new URL(url).pathname.includes('reply-watch.yml') ? watch : nightly].filter(Boolean) });
  const done = (started, conclusion, url) => ({ status: 'completed', conclusion, run_started_at: started, updated_at: started, html_url: url });
  // the nightly full check is running while the quick one finished earlier
  assert.equal((await replyCheckStatus(env, two(done('2026-12-13T00:20:00Z', 'success', 'w'), { status: 'in_progress', run_started_at: '2026-12-13T00:30:00Z', html_url: 'n' }))).running, true);
  await assert.rejects(startReplyCheck(env, two(done('2026-12-13T00:20:00Z', 'success', 'w'), { status: 'queued', created_at: '2026-12-13T00:30:00Z' })), (e) => e.refused);
  // both finished: the one that started last is shown, whichever workflow it is
  assert.deepEqual(await replyCheckStatus(env, two(done('2026-12-13T09:10:00Z', 'failure', 'w'), done('2026-12-13T00:30:00Z', 'success', 'n'))),
    { running: false, started_at: '2026-12-13T09:10:00Z', finished_at: '2026-12-13T09:10:00Z', conclusion: 'failure', url: 'w' });
  assert.equal((await replyCheckStatus(env, two(done('2026-12-12T23:50:00Z', 'success', 'w'), done('2026-12-13T00:30:00Z', 'failure', 'n')))).url, 'n');
  // only one of them has ever run
  assert.equal((await replyCheckStatus(env, two(null, done('2026-12-13T00:30:00Z', 'success', 'n')))).url, 'n');
});

test('the worker serves the status and answers a second start with 409', async () => {
  const original = globalThis.fetch;
  try {
    const posts = [];
    globalThis.fetch = async (url, options = {}) => {
      if (options.method === 'POST') { posts.push(String(url)); return new Response(null, { status: 204 }); }
      return Response.json({ workflow_runs: [{ status: 'in_progress', conclusion: null, run_started_at: '2026-12-12T06:40:40Z', html_url: 'u' }] });
    };
    const status = await worker.fetch(new Request('https://test/api/replies/check'), env);
    assert.equal(status.status, 200);
    assert.equal((await status.json()).running, true);
    const start = await worker.fetch(new Request('https://test/api/act', { method: 'POST', body: JSON.stringify({ action: 'trigger', workflow: 'replies' }) }), env);
    assert.equal(start.status, 409);
    assert.equal((await start.json()).refused, true);
    assert.deepEqual(posts, []);
  } finally { globalThis.fetch = original; }
});
