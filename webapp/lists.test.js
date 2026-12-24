// The list tabs: Steam games and campaign leads together, the picked one on the right.
import test from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import { readFileSync } from 'node:fs';

const html = readFileSync(new URL('./public/index.html', import.meta.url), 'utf8');
const source = html.slice(html.indexOf('<script>') + 8, html.lastIndexOf('load();'));
const base = { index: {}, counts: {}, pending: [], passed: [], flagged: [], noMail: [], mail: [], triageReviews: {} };
const tick = async (n = 8) => { for (let i = 0; i < n; i++) await new Promise(resolve => setImmediate(resolve)); };
const CAMPAIGNS = [{ strategy: 's19', name: 'Strategy 19', status: 'Active', config: { labels: { name: 'Studio', noun: 'studios' }, fields: [] } }];
const lead = (id, mail_status, extra = {}) => ({ strategy: 's19', id, studio: `Studio ${id}`, mail_status, status_at: `2026-12-0${id} 10:00:00`, ...extra });
const draft = (id, extra = {}) => lead(id, 'Drafted', { to_email: `jobs@s${id}.test`, mail_subject: `question ${id}`, mail_body: `Hey ${id}`, ...extra });

// The page with a server that keeps what the actions change.
function page({ state = {}, leads = [], tests = [], fail = () => null } = {}) {
  const data = structuredClone({ state: { ...base, ...state }, leads }), posts = [], elements = new Map(), handlers = {};
  const moves = { accept: 'Verifying', approve: 'Scheduled', reject: 'Rejected', redraft: 'Accepted', unschedule: 'Drafted' };
  const fetch = async (url, options) => {
    const ok = value => ({ ok: true, status: 200, json: async () => structuredClone(value), text: async () => '# Notes' });
    if (options?.method === 'POST') {
      const body = JSON.parse(options.body); posts.push([url, body]);
      const error = fail(url, body);
      if (error) return { ok: false, status: 500, json: async () => ({ error }) };
      if (url === '/api/campaign/act') {
        for (const { id } of body.leads) { const x = data.leads.find(l => l.id === id); if (body.action === 'mail_anyway') x.research_verdict = null; else x.mail_status = moves[body.action]; }
        return ok({ action: body.action, moved: body.leads, failed: [] });
      }
      if (body.action === 'approve_all') data.state.mail = data.state.mail.filter(m => !body.appids.includes(m.appid));
      return ok({ ok: true });
    }
    return ok(url === '/api/state' ? data.state : url === '/api/campaign' ? { leads: data.leads, campaigns: CAMPAIGNS, tests, testsPaused: null }
      : url === '/api/replies' ? { conversations: [] } : { name: null, images: ['SpriteSheet_Screenshots.png'], mail: 'Subject: Steam subject\n\nHey <b>there</b>', desc: 'About it' });
  };
  const element = () => ({ innerHTML: '', textContent: '', className: '', dataset: {}, querySelectorAll: () => [] });
  const ctx = vm.createContext({ fetch, AbortSignal, URL, console, clearTimeout, Date, setTimeout: () => 0, structuredClone,
    localStorage: { getItem: () => null, setItem() {} }, Image: class {}, prompt: () => '',
    document: { activeElement: null, querySelector: key => { if (!elements.has(key)) elements.set(key, element()); return elements.get(key); },
      querySelectorAll: () => [], addEventListener: (type, fn) => { handlers[type] = fn; } } });
  vm.runInContext(source, ctx);
  const run = code => vm.runInContext(code, ctx), view = () => elements.get('#view').innerHTML;
  return { run, view, posts, data, handlers, toast: () => elements.get('#toast').textContent,
    rows: () => [...view().matchAll(/class="row[^"]*"[^>]*onclick="pick\('([^']+)'\)"/g)].map(m => m[1]),
    title: () => /<h2>([^<]*)<\/h2>/.exec(view())?.[1],
    start: async (tab) => { await run('load()'); await run('loadCampaign()'); run(`openTab('${tab}')`); await tick(); } };
}
const drafts = { state: { index: { 1: 'Alpha_1', 2: 'Beta_2' }, names: { 1: 'Alpha', 2: 'Beta' }, mail: [{ appid: 1, emails: 'a@a.test' }, { appid: 2, emails: 'b@b.test' }] },
  leads: [draft(3), draft(4, { cc_email: 'info@s4.test' })] };

test('Drafts lists games and leads together, and the switch and the search narrow it', async () => {
  const p = page(drafts); await p.start('mail');
  assert.deepEqual(p.rows(), ['s1', 's2', 's19:3', 's19:4']);
  assert.match(p.view(), /<b>Steam subject<\/b>Hey &lt;b&gt;there/, 'the subject is the letter\'s title, and mail text is escaped');
  p.run("setSource('campaign')"); assert.deepEqual(p.rows(), ['s19:3', 's19:4']); assert.equal(p.title(), 'Studio 3');
  p.run("setSource('steam')"); assert.deepEqual(p.rows(), ['s1', 's2']);
  p.run("setSource('all'); setListQuery('question 4')"); assert.deepEqual(p.rows(), ['s19:4']);
  p.run("setListQuery('zzz')"); assert.match(p.view(), /Nothing matches “zzz”/);
  p.run("openTab('accepted')"); assert.equal(p.run('listQuery'), '', 'another tab starts without the search');
});

test('the picked item is followed by key: rows added above it never swap it for another', async () => {
  const p = page(drafts); await p.start('mail');
  p.run("pick('s19:3')"); assert.equal(p.title(), 'Studio 3');
  p.data.state.index[9] = 'New_9'; p.data.state.mail.unshift({ appid: 9, emails: '' });
  await p.run('load({ background: true })'); await tick();
  assert.equal(p.title(), 'Studio 3');
  assert.equal(p.rows().length, 5);
});

test('Schedule acts on the open lead only, shows the next one at once, and uses the approve action', async () => {
  const p = page(drafts); await p.start('mail');
  p.run("pick('s19:3')");
  await p.run("campDo('approve', 's19:3'); 0"); await tick();
  assert.deepEqual(p.posts, [['/api/campaign/act', { action: 'approve', leads: [{ strategy: 's19', id: 3 }] }]]);
  assert.equal(p.title(), 'Studio 4');
  assert.equal(p.run("navCount('scheduled')"), 1);
  assert.match(p.toast(), /Studio 3 scheduled/);
});

test('a failed campaign action changes nothing on the page and says why', async () => {
  const p = page({ ...drafts, fail: () => 'database is busy' }); await p.start('mail');
  p.run("pick('s19:3')"); await p.run("campDo('approve', 's19:3'); 0"); await tick();
  assert.equal(p.title(), 'Studio 3');
  assert.equal(p.run("navCount('scheduled')"), 0);
  assert.match(p.toast(), /failed: database is busy/);
});

test('Schedule all needs a second click, and covers exactly what is shown', async () => {
  const p = page(drafts); await p.start('mail');
  assert.match(p.view(), /Schedule all 4/);
  await p.run('approveAll()'); assert.deepEqual(p.posts, []); assert.match(p.view(), /Yes, schedule 4/);
  p.run("setSource('campaign')"); assert.equal(p.run('armed'), null, 'changing what is shown disarms it');
  await p.run('approveAll()'); await p.run('approveAll()'); await tick();
  assert.deepEqual(p.posts.map(([url, b]) => [url, b.action, (b.leads || b.appids).length]), [['/api/campaign/act', 'approve', 2]]);
  p.run("setSource('all')"); await p.run('approveAll()'); await p.run('approveAll()'); await tick();
  assert.deepEqual(p.posts.at(-1), ['/api/act', { action: 'approve_all', appids: [1, 2] }]);
  assert.match(p.view(), /No drafts waiting/);
});

test('a draft whose files are missing is listed but cannot be scheduled', async () => {
  const p = page({ state: { names: { 7: 'Ghost' }, mail: [{ appid: 7, emails: 'g@g.test' }] } }); await p.start('mail');
  assert.match(p.view(), /The files of this draft are missing/);
  assert.doesNotMatch(p.view(), /doAct\('approve'\)/);
  p.handlers.keydown({ key: 'a', target: { tagName: 'BODY' } });
  await p.run('approveAll()'); await p.run('approveAll()'); await tick();
  assert.deepEqual(p.posts, []);
});

test('New: every campaign lead is in one list only, and leads not worth mailing leave Accepted', async () => {
  const no = { research_verdict: 'do_not_send', research_note: 'Closed in 2023' };
  const p = page({ leads: [lead(1, 'New'), lead(2, 'Verifying'), lead(3, 'New', { best_email: 'x@s3.test' }), lead(4, 'New', no), lead(5, 'Accepted', no),
    lead(6, 'Accepted', { to_email: 'a@s6.test' }), lead(7, 'Sent', no), lead(8, 'Rejected', no), lead(9, 'New', { best_email: 'x@s9.test' }), lead(10, 'New', { best_email: 'x@s10.test' })],
    tests: [{ email: 'x@s3.test', batch: 's19:3', status: 'waiting', sent_at: '2026-12-23 10:00:00' }, { email: 'x@s9.test', batch: 's19:9', status: 'ok' },
      { email: 'x@s10.test', batch: 's19:10', status: 'blocked' }] });
  await p.start('out');
  const ids = t => Array.from(p.run(`campStageLeads('${t}').map(x => x.id)`));
  assert.deepEqual(['fresh', 'testing', 'out', 'accepted'].map(ids), [[1, 9, 10], [2, 3], [4, 5], [6]], 'a finished test leaves the testing list');
  assert.equal(p.run("navCount('new')"), 5, 'the New count leaves out the ones not worth mailing');
  assert.match(p.view(), /Why not<\/dt><dd class="warnc">Closed in 2023/);
  p.run("pick('s19:5')"); await p.run("campDo('mail_anyway', 's19:5'); 0"); await tick();
  assert.deepEqual(p.posts[0][1], { action: 'mail_anyway', leads: [{ strategy: 's19', id: 5 }] });
  assert.deepEqual(ids('accepted'), [5, 6]);
  await p.run('rejectOut()'); assert.equal(p.posts.length, 1, 'the first click only asks');
  await p.run('rejectOut()'); await tick();
  assert.deepEqual(p.posts[1][1], { action: 'reject', leads: [{ strategy: 's19', id: 4 }] });
  p.run("openTab('testing'); pick('s19:3')");
  assert.match(p.view(), /Test mail sent to x@s3\.test[\s\S]*Waiting 5 minutes for a bounce/);
  p.run("openTab('fresh'); pick('s19:10')");
  assert.match(p.view(), /Their server refused the test mail\./);
});

test('a draft on hold for its test mail says so in the row and in the detail', async () => {
  const p = page({ leads: [draft(3), draft(4)], tests: [{ email: 'jobs@s4.test', status: 'blocked', detail: 'Refused', sent_at: '2026-12-23 10:00:00' }, { email: 'jobs@s3.test', status: 'ok' }] });
  await p.start('mail');
  assert.match(p.view(), /Tested, did not bounce/);
  assert.equal((p.view().match(/On hold/g) || []).length, 1);
  p.run("pick('s19:4')"); assert.match(p.view(), /their server refused the test mail to jobs@s4\.test/);
});

test('arrow keys walk the list and stop at its ends; letters leave campaign leads alone', async () => {
  const p = page(drafts); await p.start('mail');
  const key = (k, extra = {}) => p.handlers.keydown({ key: k, target: { tagName: 'BODY' }, ...extra });
  key('ArrowUp'); assert.equal(p.run('picked.mail'), 's1');
  key('ArrowDown'); key('ArrowDown'); assert.equal(p.run('picked.mail'), 's19:3');
  key('a'); key('r'); key('ArrowDown'); key('ArrowDown'); assert.equal(p.run('picked.mail'), 's19:4');
  p.run("pick('s1')"); key('r', { ctrlKey: true }); await tick();
  assert.deepEqual(p.posts, [], 'Ctrl+R reloads the page and rejects nothing');
});

test('pending games are listed by name before their screenshots exist, without buttons', async () => {
  const p = page({ state: { names: { 5: 'Core <VR>' }, pending: [5] } }); await p.start('pending');
  assert.match(p.view(), /Core &lt;VR&gt;[\s\S]*Waiting for its screenshots/);
  assert.doesNotMatch(p.view(), /doAct\(/);
});

test('more than 500 leads are sent in several requests', async () => {
  const many = Array.from({ length: 1100 }, (_, i) => ({ ...lead(1, 'New'), id: i + 1, research_verdict: 'do_not_send', research_note: 'x' }));
  const p = page({ leads: many }); await p.start('out');
  assert.equal(p.rows().length, 300); assert.match(p.view(), /Showing 300 of 1100/);
  await p.run('rejectOut()'); await p.run('rejectOut()'); await tick();
  assert.deepEqual(p.posts.map(([, b]) => b.leads.length), [500, 500, 100]);
  assert.match(p.toast(), /1100 rejected/);
});
