import test from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import { readFileSync } from 'node:fs';

const html = readFileSync(new URL('./public/index.html', import.meta.url), 'utf8');
const script = html.slice(html.indexOf('// ---- auto refresh ----'), html.lastIndexOf('</script>'));

// The page checks /api/changes; `server` is what that answers.
function setup() {
  const timers = [], listeners = {}, calls = [], errors = [];
  const server = { marks: { games: 1, leads: 1, replies: 1, index: 'a' }, ok: true, asked: 0 };
  const loaded = () => ({ marks: { games: 1, leads: 1, replies: 1, index: 'a' }, at: Date.now() });
  const ctx = vm.createContext({
    Date, AbortSignal, Q: {}, R: [], tab: 'home', writeBusy: false, bulkBusy: false, pendingCards: new Set(), armed: null,
    campBusy: false, campLoading: false, campError: '', repliesError: '', lastCheckAt: Date.now(),
    stateLoaded: loaded(), campLoaded: loaded(), repliesLoaded: loaded(),
    document: { visibilityState: 'visible', addEventListener: (type, fn) => { listeners[type] = fn; } },
    $: () => ({ open: false }), refreshError: text => errors.push(text),
    fetch: async url => { assert.equal(url, '/api/changes'); server.asked++; return { ok: server.ok, status: 500, json: async () => (server.ok ? server.marks : { error: 'reads are blocked' }) }; },
    setTimeout: fn => { timers.push(fn); return timers.length; }, clearTimeout() {},
    load: async opts => { calls.push(`games ${JSON.stringify(opts)}`); },
    loadCampaign: async () => { calls.push('leads'); }, loadReplies: async () => { calls.push('replies'); },
    loadReplyCheck: async () => { calls.push('reply check'); },
  });
  vm.runInContext(script, ctx);
  return { ctx, timers, listeners, calls, server, errors, refresh: () => vm.runInContext('autoRefresh()', ctx) };
}
const GAMES = 'games {"background":true}';

test('nothing changed: the check reads no list, and the next one is scheduled', async () => {
  const { timers, calls, server } = setup();
  assert.equal(timers.length, 1, 'first check is scheduled at start');
  await timers[0]();
  assert.equal(timers.length, 2, 'next check is scheduled after each one');
  await timers[1]();
  assert.equal(server.asked, 2);
  assert.deepEqual(calls, []);
});

test('only the list whose number moved is read again', async () => {
  for (const [marks, tab, expected] of [
    [{ games: 2 }, 'home', [GAMES]], [{ index: 'b' }, 'home', [GAMES]], [{ leads: 2 }, 'home', ['leads']],
    [{ games: 2, leads: 2, replies: 2 }, 'mail', [GAMES, 'leads']],
    [{ leads: 2 }, 'replies', ['reply check']],                 // leads are not shown there: read on leaving it
    [{ replies: 2 }, 'replies', ['replies', 'reply check']], [{}, 'replies', ['reply check']]]) {
    const { ctx, calls, server, refresh } = setup();
    Object.assign(server.marks, marks); ctx.tab = tab;
    await refresh();
    assert.deepEqual(calls, expected, JSON.stringify([marks, tab]));
  }
});

test('a list older than 10 minutes is read anyway, also when the server had no numbers for it', async () => {
  const { ctx, calls, refresh } = setup();
  ctx.stateLoaded = { marks: null, at: Date.now() - 1000 };
  await refresh();
  assert.deepEqual(calls, []);
  ctx.stateLoaded = { marks: null, at: Date.now() - 600001 };
  ctx.campLoaded = { ...ctx.campLoaded, at: Date.now() - 600001 };
  await refresh();
  assert.deepEqual(calls, [GAMES, 'leads']);
});

test('a failed check says why, reads nothing, and does not stop the next one', async () => {
  const { calls, server, errors, timers } = setup();
  server.ok = false;
  await timers[0]();
  assert.match(errors[0], /Could not refresh: reads are blocked/);
  assert.deepEqual(calls, []);
  assert.equal(timers.length, 2);
});

test('auto refresh is skipped while hidden, saving, armed, dialog open or before first load', async () => {
  for (const block of ["document.visibilityState='hidden'", 'writeBusy=true', 'bulkBusy=true',
                       'pendingCards.add(1)', "armed='reject'", 'Q=null', '$=()=>({open:true})']) {
    const { ctx, server, refresh } = setup();
    vm.runInContext(block, ctx);
    await refresh();
    assert.equal(server.asked, 0, block);
  }
});

test('a click made while the check runs is not overtaken by a reload', async () => {
  const { ctx, calls, server, refresh } = setup();
  server.marks.games = 2;
  const running = refresh();
  ctx.writeBusy = true;
  await running;
  assert.deepEqual(calls, []);
});

test('returning to the tab checks once, not repeatedly within 5 s', async () => {
  const { ctx, listeners, server } = setup();
  ctx.lastCheckAt = Date.now() - 60000;
  for (let i = 0; i < 2; i++) { listeners.visibilitychange(); await new Promise(r => setImmediate(r)); await new Promise(r => setImmediate(r)); }
  assert.equal(server.asked, 1);
});
