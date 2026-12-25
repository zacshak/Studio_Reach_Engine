// The Replies view's search box: filters the list as you type, without redrawing the box.
import test from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import { readFileSync } from 'node:fs';

const html = readFileSync(new URL('./public/index.html', import.meta.url), 'utf8');
const source = html.slice(html.indexOf('<script>') + 8, html.lastIndexOf('load();'));
const emptyState = { index: {}, counts: {}, pending: [], passed: [], flagged: [], noMail: [], mail: [], triageReviews: {} };
const tick = async (n = 6) => { for (let i = 0; i < n; i++) await new Promise(resolve => setImmediate(resolve)); };
const msg = (from_name, from_addr, body, direction = 'in', status = 'read') =>
  ({ reply_id: `<${from_addr}.${body.length}@x>`, direction, status, from_name, from_addr, subject: 'Re: question', body, received_at: '2026-12-19T10:00:00Z' });
const conversations = [
  { appid: 11, kind: 'game', game_name: 'Scooter Z', mailbox: 'meshakzac@gmail.com', our_subject: 'question about Scooter Z', our_body: 'hey',
    our_sent_at: '2026-12-10T10:00:00Z', review_state: 'unreviewed', messages: [msg('Achia', 'achia@oneup.test', 'The dotted lines turn off in freestyle.', 'in', 'unread')] },
  { appid: -7, kind: 'direct', game_name: 'Flower Money Games', campaign: 'strategy19', mailbox: 'meshak@thaswin.com', our_subject: "who's doing the programming?",
    our_body: 'hey', our_sent_at: '2026-12-11T10:00:00Z', review_state: 'reviewed', review: { decision: 'replied', reviewed_at: '2026-12-20T10:00:00Z', note: 'Sent resume' },
    messages: [msg('Devin', 'flowermoney@gmail.test', 'Send your portfolio and resume over.'), msg('Meshak', 'meshak@thaswin.com', 'attached', 'out', 'sent')] },
  { appid: 12, kind: 'game', game_name: 'Garden of Gamelan', mailbox: 'meshak@zacgamedev.com', our_subject: 'question', our_body: 'hey',
    outreach_email: 'hello@gardenstudio.test', our_sent_at: '2026-12-12T10:00:00Z', review_state: 'unreviewed', messages: [msg('Dante', 'dante@googlemail.test', 'A micro Mario 64 speedrun.')] },
];

function page() {
  const elements = new Map();
  const fetch = async (url) => ({ ok: true, status: 200, json: async () => (url === '/api/state' ? emptyState
    : url === '/api/replies' ? { conversations } : { running: false, started_at: null, finished_at: null, conclusion: null, url: null }) });
  const element = () => ({ innerHTML: '', textContent: '', className: '', querySelectorAll: () => [] });
  const ctx = vm.createContext({ fetch, AbortSignal, URL, console, clearTimeout, Date, setTimeout: () => 0,
    localStorage: { getItem: () => null, setItem() {} }, Image: class {},
    document: { activeElement: null, querySelector: key => { if (!elements.has(key)) elements.set(key, element()); return elements.get(key); },
      querySelectorAll: () => [], addEventListener() {} } });
  vm.runInContext(source, ctx);
  const run = code => vm.runInContext(code, ctx);
  const shown = () => [...(elements.get('#replyRows')?.innerHTML || elements.get('#view').innerHTML).matchAll(/class="game">([^<]*)</g)].map(m => m[1]);
  return { ctx, run, elements, shown, view: () => elements.get('#view').innerHTML, count: () => elements.get('#replyCount').textContent };
}
const open = async () => { const p = page(); await p.run('load()'); p.run("replyShow = 'all'; openTab('replies')"); await tick(); return p; };

test('the list starts unfiltered with a search box in the bar', async () => {
  const p = await open();
  assert.match(p.view(), /<input type="search" id="replySearch"[^>]*aria-label="Search replies" value=""/);
  assert.equal(p.shown().length, 3);
  assert.match(p.view(), /3 conversations · 1 unread · 2 to review/);
});

test('typing filters by studio, person, address, mailbox, campaign, message text and review note', async () => {
  const p = await open();
  const cases = [['scooter', ['Scooter Z']], ['DEVIN', ['Flower Money Games']], ['googlemail', ['Garden of Gamelan']],
    ['zacgamedev', ['Garden of Gamelan']], ['gardenstudio', ['Garden of Gamelan']], ['strategy19', ['Flower Money Games']], ['dotted lines', ['Scooter Z']],
    ['sent resume', ['Flower Money Games']], ['mario  speedrun', ['Garden of Gamelan']], ['game', ['Flower Money Games', 'Garden of Gamelan']]];
  for (const [query, expected] of cases) {
    p.run(`setReplyQuery(${JSON.stringify(query)})`);
    assert.deepEqual(p.shown().sort(), expected, query);
  }
  p.run("setReplyQuery('game')");
  assert.equal(p.count(), '2 of 3 conversations match · 0 unread · 1 to review');
});

test('every word must match, and no match says so instead of showing an empty page', async () => {
  const p = await open();
  p.run("setReplyQuery('devin scooter')");
  assert.deepEqual(p.shown(), []);
  assert.match(p.elements.get('#replyRows').innerHTML, /No conversation matches that search\./);
  p.run("setReplyQuery('   ')");
  assert.equal(p.shown().length, 3);
});

test('typing redraws only the rows: the search box is not rebuilt, and a later refresh changes nothing', async () => {
  const p = await open();
  const before = p.view();
  p.run("setReplyQuery('scooter')");
  assert.equal(p.view(), before);                       // the page (and the box with the cursor in it) is untouched
  p.run('render()');                                    // an auto-refresh with the same data
  assert.equal(p.view(), before);
  assert.deepEqual(p.shown(), ['Scooter Z']);
});

test('the search survives opening a conversation and coming back, and special characters are safe', async () => {
  const p = await open();
  p.run("setReplyQuery('flower')");
  p.run('showReply(-7)');
  assert.match(p.view(), /Back to replies/);
  p.run('closeReply()');
  assert.match(p.view(), /id="replySearch"[^>]*value="flower"/);
  assert.deepEqual([...p.view().matchAll(/class="game">([^<]*)</g)].map(m => m[1]), ['Flower Money Games']);
  p.run(`setReplyQuery('"><script>x')`);
  p.run('showReply(-7)'); p.run('closeReply()');
  assert.doesNotMatch(p.view(), /value=""><script>/);
  assert.match(p.view(), /value="&quot;&gt;&lt;script&gt;x"/);
});

// The list as the server sends it: the start of a long mail, and no pitch text.
function cutPage(answers) {
  const p = page(), asked = [];
  const list = conversations.map(({ our_body, ...c }) => ({ ...c, messages: c.messages.map(m => ({ ...m })) }));
  Object.assign(list[0].messages[0], { body: 'The dotted', cut: true });
  p.asked = asked; p.timers = [];
  p.run('0'); p.ctx.setTimeout = fn => { p.timers.push(fn); return p.timers.length; };
  p.ctx.fetch = async url => {
    asked.push(url);
    const custom = answers(url, asked.filter(u => u === url).length);
    if (custom) return custom;
    const body = url === '/api/state' ? emptyState : url === '/api/replies' ? { conversations: list } : { running: false };
    return { ok: true, status: 200, json: async () => body };
  };
  p.fire = async () => { for (const fn of p.timers.splice(0)) fn(); await tick(); };
  return p;
}
const reply = (body, status = 200) => ({ ok: status < 400, status, json: async () => body });
const openCut = async (answers) => { const p = cutPage(answers); await p.run('load()'); p.run("replyShow = 'all'; openTab('replies')"); await tick(); return p; };

test('opening a conversation reads the full mail once, and again only when it changed', async () => {
  const p = await openCut(url => url.startsWith('/api/replies/thread') && reply({ our_body: 'my <pitch>',
    messages: [{ reply_id: conversations[0].messages[0].reply_id, body: 'The dotted lines turn off in freestyle.' }] }));
  p.run('showReply(11)'); await tick();
  assert.match(p.view(), /The dotted lines turn off in freestyle\.<\/div><\/div>/);
  assert.match(p.view(), /my &lt;pitch&gt;/);
  p.run('showReply(-7)'); p.run('showReply(11)'); await tick();
  assert.equal(p.asked.filter(u => u === '/api/replies/thread?appid=11').length, 1);
  assert.equal(p.asked.filter(u => u.includes('appid=-7')).length, 0);      // short mails: nothing to read
  p.run('togglePitch({ open: true }, -7)'); await tick();
  assert.equal(p.asked.filter(u => u.includes('appid=-7')).length, 1);      // until the pitch is opened
});

test('a full mail that cannot be read says so and can be tried again', async () => {
  let up = false;
  const p = await openCut(url => url.startsWith('/api/replies/thread') && (up ? reply({ our_body: null,
    messages: [{ reply_id: conversations[0].messages[0].reply_id, body: 'all of it' }] }) : reply({}, 503)));
  p.run('showReply(11)'); await tick();
  assert.match(p.view(), /The dotted…<\/div><p class="meta">Loading the full mail…/);
  await p.fire(); await p.fire();
  assert.match(p.view(), /Could not load the full mail\./);
  assert.equal(p.asked.filter(u => u.includes('thread')).length, 3);
  up = true; p.run('retryThread(11)'); await tick();
  assert.match(p.view(), />all of it</);
});

test('the search also finds words past the start of a mail', async () => {
  const p = await openCut(url => url.startsWith('/api/replies/search') && reply({ words: { freestyle: [11] } }));
  p.run("setReplyQuery('Freestyle')");
  assert.match(p.count(), /^0 of 3 .*searching the full mails…$/);
  await p.fire();
  assert.ok(p.asked.includes('/api/replies/search?w=freestyle'));
  assert.deepEqual(p.shown(), ['Scooter Z']);
  assert.match(p.count(), /^1 of 3 conversations match · 1 unread · 1 to review$/);
});

test('a 503 is tried again by itself; the page never stays on the error, and a loaded list stays', async () => {
  let down = 2;
  const p = await openCut(url => url === '/api/replies' && down-- > 0 && reply({}, 503));
  assert.match(p.view(), /Loading replies…/);
  await p.fire(); await p.fire();
  assert.equal(p.shown().length, 3);
  down = 99;
  p.run('loadReplies()'); await tick(); await p.fire(); await p.fire();
  assert.match(p.view(), /Could not refresh the replies \(503\)\. This is the last list that loaded\./);
  assert.equal([...p.view().matchAll(/class="game">/g)].length, 3);
  const first = await openCut(url => url === '/api/replies' && reply({}, 503));
  await first.fire(); await first.fire();
  assert.match(first.view(), /Could not load replies: 503<br><button[^>]*>Try again/);
});

test('a list in parts is put together, and one failed part keeps the last whole list', async () => {
  let down = false;
  const [a, b, c] = conversations;
  const p = await openCut(url => url === '/api/replies' ? reply({ parts: 3, conversations: [a] })
    : url === '/api/replies?part=1' ? reply({ parts: 3, conversations: [b] })
    : url === '/api/replies?part=2' && (down ? reply({}, 503) : reply({ parts: 3, conversations: [c] })));
  assert.deepEqual(p.shown().sort(), ['Flower Money Games', 'Garden of Gamelan', 'Scooter Z']);
  down = true;
  p.run('loadReplies()'); await tick(); await p.fire(); await p.fire();
  assert.equal([...p.view().matchAll(/class="game">/g)].length, 3);
  assert.match(p.view(), /Could not refresh the replies/);
});
