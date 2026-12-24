import test from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import { readFileSync } from 'node:fs';

const html = readFileSync(new URL('./public/index.html', import.meta.url), 'utf8');
const source = html.slice(html.indexOf('<script>') + 8, html.lastIndexOf('load();'));
const emptyState = { index: {}, counts: {}, pending: [], passed: [], flagged: [], noMail: [], mail: [], triageReviews: {} };
const response = value => ({ ok: true, json: async () => value });
function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
function fixture(fetch, setup) {
  const elements = new Map();
  const ctx = vm.createContext({ fetch, AbortSignal, URL, console, setTimeout, clearTimeout,
    localStorage: { getItem: () => null, setItem() {} },
    Image: class {},
    document: {
      querySelector: key => {
        if (!elements.has(key)) elements.set(key, { innerHTML: '', querySelectorAll: () => [] });
        return elements.get(key);
      },
      querySelectorAll: () => [], addEventListener() {}
    }
  });
  setup?.(ctx);
  vm.runInContext(source, ctx);
  return { ctx, run: code => vm.runInContext(code, ctx), elements };
}

test('the seven tabs and the game lists render without socials state or controls', async () => {
  const views = ['pending', 'passed', 'flagged', 'accepted', 'scheduled', 'mail'];
  assert.deepEqual([...html.matchAll(/data-tab="([^"]+)"/g)].map(match => match[1]), ['home', 'new', 'accepted', 'mail', 'scheduled', 'replies', 'campaign']);
  assert.doesNotMatch(html, /renderSocials|toggleSocials|reqsocial|social-links|social-empty|Fetch requested socials|social research/);
  const buttons = { pending: ['triage_pass', 'reject'], passed: ['accept', 'flag'], flagged: ['pass', 'reject'], accepted: ['reject'], scheduled: ['reject'], mail: ['approve', 'reject'] };
  for (const view of views) {
    const state = { ...emptyState, index: { 1: 'Game_1' }, [view === 'scheduled' ? 'scheduledGames' : view]: ['mail', 'accepted', 'scheduled'].includes(view) ? [{ appid: 1, emails: 'studio@x.co' }] : [1] };
    const { run, elements } = fixture(async url => response(url === '/api/state' ? state
      : { name: 'Game', desc: 'Description', images: ['SpriteSheet_Screenshots.png'], mail: 'Draft' }));
    await run('load()');
    assert.equal(run('tab'), 'home', 'the dashboard opens on Home');
    run(`openTab('${view}')`);
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(Array.from(run('Object.keys(Q)')), [...views, 'testing']);
    assert.match(elements.get('#view').innerHTML, /Description/);
    assert.deepEqual([...elements.get('#view').innerHTML.matchAll(/doAct\('([a-z_]+)'\)/g)].map(m => m[1]), buttons[view]);
    assert.doesNotMatch(elements.get('#view').innerHTML, /social/i);
    if (view === 'accepted' || view === 'scheduled') assert.match(elements.get('#view').innerHTML, /<dt>To<\/dt><dd class="">studio@x\.co/);
    if (view === 'scheduled') assert.match(elements.get('#view').innerHTML, /Draft[\s\S]*Goes out with the next send run/);
  }
});

test('Home says what needs you, where everything is, and links each list', async () => {
  const counts = { pending: 2, triaged: 1190, passed: 3, flagged: 1, no_mail: 24, accepted: 1, drafted: 2,
    scheduled: 1, sending: 0, sent: 2300, replied: 200, bounced: 50, invalid: 1 };
  const index = Object.fromEntries([1, 2, 3, 4, 5, 6, 7, 8, 9, 10].map(n => [n, `G_${n}`]));
  const { run, elements } = fixture(async url => response(url === '/api/state' ? { ...emptyState, index, counts, pending: [1, 2], passed: [3, 4, 5], flagged: [6], noMail: [4],
    accepted: [{ appid: 7, emails: '' }], mail: [{ appid: 8, emails: '' }, { appid: 9, emails: '' }], scheduledGames: [{ appid: 10, emails: '' }], repliesUnread: 4,
    scheduled: true, pendingDrafts: true } : { leads: [], campaigns: [] }));
  await run('load()');
  const page = elements.get('#view').innerHTML;
  for (const [tab, n, label] of [['mail', 2, 'Drafts to schedule'], ['replies', 4, 'Replies to read'], ['passed', 3, 'Passed games'], ['pending', 2, 'Pending games'], ['flagged', 1, 'Flagged games']])
    assert.match(page, new RegExp(`openTab\\('${tab}'\\)"><b>${n}</b><span>${label}`), label);
  assert.match(page, /1 of them have no email yet/);
  assert.doesNotMatch(page, /Leads to reject|New campaign leads/, 'a line with nothing in it is left out');
  // New, Accepted, Drafts, Scheduled, Mailed, Replied, Bounced, reply rate
  assert.match(page, /<td>Steam<\/td><td>6<\/td><td>1<\/td><td>2<\/td><td>1<\/td><td>2,550<\/td><td>200<\/td><td>50<\/td><td>7\.8%<\/td>/);
  assert.match(page, /1,190 triaged, 24 with no email, 1 invalid/);
  assert.match(page, /Draft accepted mails/);
  assert.match(page, /Send scheduled mails/);
});

test('Passed Accept on a game without email shows an error without any request', async () => {
  let writes = 0;
  const state = { ...emptyState, index: { 1: 'A_1' }, passed: [1], noMail: [1] };
  const { run, elements } = fixture(async url => { if (url === '/api/act') writes++; return response(url === '/api/state' ? state : { name: 'Alpha', images: [] }); });
  await run('load()');
  run("openTab('passed')");
  await new Promise(resolve => setImmediate(resolve));
  await run("doAct('accept')");
  assert.equal(writes, 0);
  assert.match(elements.get('#toast').textContent, /Can't accept Alpha: it has no email/);
  assert.equal(run('Q.passed.length'), 1);
  assert.match(elements.get('#view').innerHTML, /No email/);
});

test('a refused card action is final: the card returns and nothing is kept for retry', async () => {
  const state = { ...emptyState, index: { 1: 'A_1' }, passed: [1] };
  const { run, elements } = fixture(async url => url === '/api/act'
    ? { ok: false, status: 409, json: async () => ({ error: 'Cannot accept 1: has no email.', refused: true }) }
    : response(url === '/api/state' ? state : { images: [] }));
  await run('load()');
  run("openTab('passed')");
  await run("doAct('accept')");
  assert.equal(run('failed.length'), 0);
  assert.equal(run('Q.passed.length'), 1);
  assert.match(elements.get('#toast').textContent, /has no email/);
});

test('refresh refetches cached drafts and ignores an earlier manifest completion', async () => {
  const old = deferred();
  let calls = 0;
  const { run } = fixture(async url => {
    if (url === '/api/state') return response(emptyState);
    return ++calls === 1 ? old.promise : response({ mail: 'new draft', images: [] });
  });
  const pending = run("manifest('Game_1')");
  await run('load()');
  assert.equal((await run("manifest('Game_1')")).mail, 'new draft');
  old.resolve(response({ mail: 'old draft', images: [] }));
  assert.equal(await pending, null);
  assert.equal(run("manifests.get('Game_1').mail"), 'new draft');
  await run('load()');
  await run("manifest('Game_1')");
  assert.equal(calls, 3);
});

test('stale manifest failures cannot overwrite a fresh generation', async () => {
  const old = deferred();
  let calls = 0;
  const { run } = fixture(async url => url === '/api/state' ? response(emptyState)
    : ++calls === 1 ? old.promise : response({ mail: 'fresh', images: [] }));
  const pending = run("manifest('Game_1')");
  await run('load()');
  await run("manifest('Game_1')");
  old.reject(new Error('old timeout'));
  assert.equal(await pending, null);
  assert.equal(run("manifests.get('Game_1').mail"), 'fresh');
});

test('an older state response cannot invalidate newer manifests', async () => {
  const old = deferred();
  let calls = 0;
  const { run } = fixture(async () => ++calls === 1 ? old.promise : response(emptyState));
  const first = run('load()');
  await run('load()');
  run("manifests.set('Game_1',{mail:'current'})");
  const generation = run('mediaGeneration');
  old.resolve(response({ ...emptyState, index: { 1: 'Old_1' } }));
  await first;
  assert.equal(run('mediaGeneration'), generation);
  assert.equal(run("manifests.get('Game_1').mail"), 'current');
  assert.equal(run('S.index[1]'), undefined);
});

test('hero, thumbnails and expanded images expose failure and cache-bypassing retry', async () => {
  const media = { images: ['SpriteSheet_Screenshots.png', 'shot.png'], mail: 'draft' };
  const state = { ...emptyState, index: { 1: 'Game_1' }, mail: [{ appid: 1 }] };
  const { ctx, run, elements } = fixture(async url => response(url === '/api/state' ? state : media));
  run("tab='mail'"); await run('load()');
  // Flush the manifest fetch started by render().
  await new Promise(resolve => setImmediate(resolve));
  run('showAll=true;render()');
  const view = elements.get('#view');
  assert.equal((view.innerHTML.match(/onerror="imageFailed\(this\)"/g) || []).length, 5);
  const key = '/media/Game_1/shot.png';
  ctx.failedImage = { isConnected: true, dataset: { mediaKey: key, generation: String(run('mediaGeneration')) } };
  run('imageFailed(failedImage)');
  assert.match(view.innerHTML, /Could not load image: shot.png/);
  assert.match(view.innerHTML, /onclick="retryMedia\(\)"/);
  assert.doesNotMatch(view.innerHTML, /src="\/media\/Game_1\/shot.png"/);
  run('retryMedia()');
  await new Promise(resolve => setImmediate(resolve));
  assert.match(view.innerHTML, /src="\/media\/Game_1\/shot.png\?retry=1"/);
  assert.doesNotMatch(view.innerHTML, /Could not load image/);
  // A late event from the replaced DOM must not reintroduce the error.
  run('imageFailed(failedImage)');
  assert.equal(run('imageFailures.size'), 0);
  ctx.failedImage = { isConnected: false, dataset: { mediaKey: key, generation: String(run('mediaGeneration')) } };
  run('imageFailed(failedImage)');
  assert.equal(run('imageFailures.size'), 0);
});

test('manifest failure retains the existing explicit retry path', async () => {
  const { run, elements } = fixture(async url => url === '/api/state'
    ? response({ ...emptyState, index: { 1: 'Game_1' }, mail: [{ appid: 1 }] })
    : { ok: false, status: 503 });
  run("tab='mail'"); await run('load()');
  await new Promise(resolve => setImmediate(resolve));
  assert.match(elements.get('#view').innerHTML, /Media request failed \(503\)/);
  assert.match(elements.get('#view').innerHTML, /Retry images/);
});

test('background refresh preserves loaded media but revalidates newly drafted rows', async () => {
  const next={...emptyState,index:{1:'Game_1'},mail:[{appid:1}]};
  const {run}=fixture(async url=>response(url==='/api/state'?next:{mail:'fresh draft',images:[]}));
  run("S={index:{},mail:[]}; Q={pending:[],passed:[],flagged:[],mail:[]}; manifests.set('Game_1',{mail:null}); manifests.set('Other_2',{name:'cached'})");
  run("tab='mail'"); await run('load({background:true})');
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(run("manifests.get('Game_1').mail"),'fresh draft');
  assert.equal(run("manifests.get('Other_2').name"),'cached');
});

test('neighbor prefetch does not repaint the current card or fetch neighboring images', async () => {
  let paints=0,images=0;
  const {ctx,run}=fixture(async()=>response({images:['SpriteSheet_Screenshots.png']}));
  ctx.Image=class { constructor(){images++;} };
  ctx.countPaint=()=>paints++;
  run("tab='flagged';Q={flagged:[{folder:'Current_1'},{folder:'Neighbor_2'}]};render=countPaint");
  await run("manifest('Neighbor_2')");
  assert.equal(paints,0);
  assert.equal(images,0);
});

test('neighbor prefetch downloads bounded lookahead hero previews once and uses the rendered URL', async () => {
  const images=[];
  const {ctx,run}=fixture(async()=>response({images:['shot.jpg','SpriteSheet_Screenshots.png'],previews:{'SpriteSheet_Screenshots.png':{src:'preview.webp'}}}));
  ctx.Image=class {set src(value){this.url=value;images.push(this);}};
  run("Q={flagged:[{folder:'Far_0'},{folder:'Previous_1'},{folder:'Current_2'},{folder:'Next_3'},{folder:'Far_4'}]};tab='flagged';idx.flagged=2;render=()=>{};prefetch(Q.flagged,2)");
  await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(images.map(x=>x.url).sort(),['/media/Far_4/preview.webp','/media/Next_3/preview.webp','/media/Previous_1/preview.webp']);
  assert(images.every(x=>x.fetchPriority==='low'));
  assert.match(run("imageTag('Next_3','SpriteSheet_Screenshots.png','class=\"hero\"')"),/src="\/media\/Next_3\/preview.webp"/);
  run('prefetch(Q.flagged,2)');
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(images.length,3);
  images[0].onerror();
  run('prefetch(Q.flagged,2)');
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(images.length,4);
});

test('normal background refresh preserves in-flight media and its generation', async () => {
  const pending=deferred();let requests=0;
  const {run}=fixture(async url=>url==='/api/state'?response(emptyState):(requests++,pending.promise));
  run('S={mail:[]};Q={pending:[],passed:[],flagged:[],mail:[]}');
  const loading=run("manifest('Next_2')");
  const generation=run('mediaGeneration');
  await run('load({background:true})');
  assert.equal(run('mediaGeneration'),generation);
  pending.resolve(response({images:['SpriteSheet_Screenshots.png']}));
  await loading;
  assert.equal(run("manifests.get('Next_2').images.length"),1);
  assert.equal(requests,1);
});

test('newly drafted row invalidates only its own in-flight manifest', async () => {
  const old=deferred();let calls=0;
  const {run}=fixture(async url=>url==='/api/state'
    ?response({...emptyState,index:{1:'Game_1'},mail:[{appid:1}]})
    :++calls===1?old.promise:response({mail:'fresh',images:[]}));
  run("S={mail:[]};Q={pending:[],passed:[],flagged:[],mail:[]}");
  const loading=run("manifest('Game_1')");
  run("tab='mail'"); await run('load({background:true})');
  await new Promise(r=>setImmediate(r));
  old.resolve(response({mail:'stale',images:[]}));
  await loading;
  assert.equal(run("manifests.get('Game_1').mail"),'fresh');
});

test('outdated neighboring metadata cannot start a preload after navigating away', async () => {
  const delayed=deferred();let images=0;
  const {ctx,run}=fixture(async()=>delayed.promise);
  ctx.Image=class {constructor(){images++;}};
  run("Q={flagged:[{folder:'Current_1'},{folder:'Next_2'},{folder:'Other_3'},{folder:'Last_4'}]};tab='flagged';render=()=>{};prefetch(Q.flagged,0);Q={flagged:[{folder:'Unrelated_9'}]};idx.flagged=0");
  delayed.resolve(response({images:['SpriteSheet_Screenshots.png']}));
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(images,0);
});

test('preview assets and lazy thumbnails replace full PNG downloads only for display', () => {
  const {run}=fixture(async()=>response({}));
  run("manifests.set('Game_1',{images:['SpriteSheet_Screenshots.png'],previews:{'SpriteSheet_Screenshots.png':{src:'preview-abc.webp',thumb:'thumb-abc.webp',width:860,height:484,thumb_width:160,thumb_height:90}}})");
  assert.match(run("imageTag('Game_1','SpriteSheet_Screenshots.png','class=\"hero\"')"),/preview-abc.webp/);
  assert.match(run("imageTag('Game_1','SpriteSheet_Screenshots.png','data-thumb loading=\"lazy\"')"),/thumb-abc.webp/);
  assert.equal(run("manifests.get('Game_1').images[0]"),'SpriteSheet_Screenshots.png');
});

test('background refresh failure keeps the current card visible', async () => {
  const {run,elements}=fixture(async()=>{throw new Error('offline');});
  run("S={mail:[]};Q={pending:[],passed:[],flagged:[],mail:[]};document.querySelector('#view').innerHTML='Current card'");
  await run('load({background:true})');
  assert.equal(elements.get('#view').innerHTML,'Current card');
  assert.match(run('actionNotice'),/offline/);
});

test('card actions advance before confirmation, serialize writes, and hide pending cards on refresh', async () => {
  const first = deferred(), second = deferred();
  const state = { ...emptyState, index: {1:'A_1',2:'B_2',3:'C_3'}, passed:[1,2,3] };
  let writes = 0;
  const {run} = fixture(async url => url === '/api/act'
    ? (++writes === 1 ? first.promise : second.promise)
    : response(url === '/api/state' ? structuredClone(state) : {images:['SpriteSheet_Screenshots.png']}));
  await run('load()');
  run("tab='passed'");
  const saving1 = run("doAct('accept')");
  assert.deepEqual(Array.from(run('Q.passed.map(c=>c.appid)')), [2,3]);
  const saving2 = run("doAct('reject')");
  assert.deepEqual(Array.from(run('Q.passed.map(c=>c.appid)')), [3]);
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(writes,1);
  await run('load({background:true})');
  assert.deepEqual(Array.from(run('Q.passed.map(c=>c.appid)')), [3]);
  state.passed=[2,3]; first.resolve(response({ok:true}));
  await saving1;
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(writes,2);
  state.passed=[3]; second.resolve(response({ok:true,deleted:[2]}));
  await saving2;
  assert.equal(run('pendingCards.size'),0);
  assert.equal(run('failed.length'),0);
  assert.deepEqual(Array.from(run('Q.passed.map(c=>c.appid)')), [3]);
});

test('failed card is restored and cannot receive a conflicting action before retry', async () => {
  const write = deferred();
  const state = {...emptyState,index:{1:'A_1',2:'B_2'},passed:[1,2]};
  let writes=0;
  const {run,elements}=fixture(async url=>url==='/api/act' ? (writes++,write.promise)
    : response(url==='/api/state'?state:{images:['SpriteSheet_Screenshots.png']}));
  await run('load()');
  run("tab='passed'");
  const saving=run("doAct('accept')");
  assert.deepEqual(Array.from(run('Q.passed.map(c=>c.appid)')), [2]);
  write.resolve({ok:false,status:503,json:async()=>({error:'offline'})});
  await saving;
  assert.deepEqual(Array.from(run('Q.passed.map(c=>c.appid)')), [1,2]);
  assert.equal(run('failed.length'),1);
  assert.match(elements.get('#bannerText').textContent,/offline/);
  assert.equal(run('pickedCard().appid'),2,'the page stays on the game that was open');
  run("pick('s1')");
  await run("doAct('reject')");
  assert.equal(writes,1);
});

test('storage failure prevents optimistic advance and network write', async () => {
  const state={...emptyState,index:{1:'A_1'},passed:[1]};
  let writes=0;
  const {ctx,run}=fixture(async url=>{if(url==='/api/act') writes++; return response(url==='/api/state'?state:{});});
  await run('load()');
  run("tab='passed'");
  ctx.localStorage.setItem=()=>{throw new Error('quota');};
  await run("doAct('accept')");
  assert.equal(writes,0);
  assert.equal(run('Q.passed.length'),1);
  assert.equal(run('failed.length'),0);
});

test('workflow and bulk actions do not overtake queued card writes', async () => {
  let writes=0;
  const {run}=fixture(async()=>{writes++; return response({ok:true});});
  run('pendingCards.add(1)');
  await run("fireGha('send')");
  await run('approveAll()');
  await run('deleteAll()');
  await run('acceptAll()');
  await run('retryFailed()');
  assert.equal(writes,0);
});

test('cards show the release date after the developer, or say there is none', async () => {
  for (const [releases, expected] of [[{ 1: 'Mar 26, 2027' }, />Mar 26, 2027 ·/], [{}, />No release date ·/]]) {
    const state = { ...emptyState, index: { 1: 'Game_1' }, pending: [1], releases };
    const { run, elements } = fixture(async url => response(url === '/api/state' ? state
      : { name: 'Game', desc: 'Description', images: ['SpriteSheet_Screenshots.png'] }));
    await run('load()');
    run("openTab('pending')");
    await new Promise(resolve => setImmediate(resolve));
    assert.match(elements.get('#view').innerHTML, expected);
  }
});

test('cards show the developer and Steam game count, without genres or appid', async () => {
  for (const [devGames, meta, expected] of [
    [{ 1: 3 }, 'Red <Corn>  ·  Action, Indie', /Red &lt;Corn&gt;<span class="devcount"[^>]*>3 games<\/span> · No release/],
    [{ 1: 1 }, 'Solo', /Solo<span class="devcount"[^>]*>1 game<\/span> · No release/],
    [{}, 'Studio  ·  Action', /<div class="sub">Studio · No release/]]) {
    const state = { ...emptyState, index: { 1: 'Game_1' }, pending: [1], devGames };
    const { run, elements } = fixture(async url => response(url === '/api/state' ? state
      : { name: 'Game', desc: 'Description', meta, images: ['SpriteSheet_Screenshots.png'] }));
    await run('load()');
    run("openTab('pending')");
    await new Promise(resolve => setImmediate(resolve));
    assert.match(elements.get('#view').innerHTML, expected);
    assert.doesNotMatch(elements.get('#view').innerHTML, /Action|appid 1/);
  }
});

test('Accepted view sorts by date added (default), release date, studio games or A-Z, and remembers the choice', async () => {
  const accepted = [{ appid: 1, emails: 'a@x.co', added_at: '2026-11-10T10:00:00+05:30' },
                    { appid: 2, emails: 'b@x.co', added_at: '2026-11-20 08:00:00' },
                    { appid: 3, emails: 'c@x.co', added_at: '2026-10-01T00:00:00+05:30' }];
  const state = { ...emptyState, index: { 1: 'Zeta_1', 2: 'Alpha_2', 3: 'Mid_3' }, accepted,
    releases: { 1: 'Q1 2027', 2: 'Coming soon', 3: 'Mar 11, 2027' }, devGames: { 1: 4, 3: 9 } };
  const saved = {};
  const { run, elements, ctx } = fixture(async url => response(url === '/api/state' ? state
    : { name: 'Game', desc: 'Description', images: ['SpriteSheet_Screenshots.png'] }));
  ctx.localStorage.setItem = (k, v) => { saved[k] = v; };
  await run('load()');
  run("openTab('accepted')");
  await new Promise(resolve => setImmediate(resolve));
  const order = () => Array.from(run('Q.accepted.map(c => c.appid)'));
  assert.deepEqual(order(), [2, 1, 3]);                       // newest added first by default
  assert.match(elements.get('#view').innerHTML, /<option value="newest" selected>Date added<\/option>/);
  assert.match(elements.get('#view').innerHTML, /Added 20 Nov/);
  run("setSort('accepted', 'release')");
  assert.deepEqual(order(), [1, 3, 2]);                       // Q1 2027 (Mar 31), Mar 11 2027, no date last
  run("setSort('accepted', 'studio')");
  assert.deepEqual(order(), [3, 1, 2]);                       // most studio games first, unknown last
  run("setSort('accepted', 'name')");
  assert.deepEqual(order(), [2, 3, 1]);                       // A-Z
  assert.match(elements.get('#view').innerHTML, /<option value="name" selected>A–Z<\/option>/);
  assert.equal(saved.sre_accepted_sort, 'name');
  run("setSort('accepted', 'bogus')");
  assert.deepEqual(order(), [2, 3, 1]);                       // unknown key ignored
});

test('Pending, Passed and Flagged each have their own sort, and a saved choice is restored', async () => {
  const state = { ...emptyState, index: { 1: 'Zeta_1', 2: 'Alpha_2', 3: 'Mid_3' },
    pending: [1, 2, 3], passed: [1, 2, 3], flagged: [1, 2, 3],
    added: { 1: '2026-12-01T10:00:00+05:30', 2: '2026-11-01T10:00:00+05:30', 3: '2026-11-15T10:00:00+05:30' },
    releases: { 1: 'December 2026', 2: '2027', 3: 'To be announced' }, devGames: { 2: 1, 3: 7 } };
  const { elements, ctx } = fixture(async url => response(url === '/api/state' ? state
    : { name: 'Game', desc: 'Description', images: ['SpriteSheet_Screenshots.png'] }),
    c => { c.localStorage.getItem = k => k === 'sre_flagged_sort' ? 'studio' : null; });   // saved choice
  await vm.runInContext('load()', ctx);
  const order = v => Array.from(vm.runInContext(`Q.${v}.map(c => c.appid)`, ctx));
  assert.deepEqual(order('pending'), [1, 3, 2]);              // newest added first
  assert.deepEqual(order('flagged'), [3, 2, 1]);              // restored: studio games
  vm.runInContext("setSort('passed', 'release')", ctx);
  assert.deepEqual(order('passed'), [2, 1, 3]);               // Dec 31 2027, Dec 31 2026, then no date
  assert.deepEqual(order('pending'), [1, 3, 2]);              // Pending untouched
  vm.runInContext("openTab('pending')", ctx);
  await new Promise(resolve => setImmediate(resolve));
  assert.match(elements.get('#view').innerHTML, /Sort <select onchange="setSort\('pending', this.value\)">/);
  assert.match(elements.get('#view').innerHTML, /Added 1 Dec/);
});

test('releaseTime reads Steam dates and windows as their last day; unknown text is null', () => {
  const { run } = fixture(async () => response({}));
  const day = (y, m, d) => Date.UTC(y, m - 1, d);
  assert.equal(run("releaseTime('Mar 11, 2027')"), day(2027, 3, 11));
  assert.equal(run("releaseTime('11 Mar, 2027')"), day(2027, 3, 11));
  assert.equal(run("releaseTime('Sept 3, 2027')"), day(2027, 9, 3));
  assert.equal(run("releaseTime('March 2027')"), day(2027, 3, 31));
  assert.equal(run("releaseTime('February 2027')"), day(2027, 2, 28));
  assert.equal(run("releaseTime('Q1 2027')"), day(2027, 3, 31));
  assert.equal(run("releaseTime('Q4 2026')"), day(2026, 12, 31));
  assert.equal(run("releaseTime('2027')"), day(2027, 12, 31));
  for (const text of ['Coming soon', 'To be announced', '', 'Soon™'])
    assert.equal(run(`releaseTime(${JSON.stringify(text)})`), null);
  assert.equal(run('releaseTime(null)'), null);
});

// Conversations as /api/replies returns them (worker.conversations): one per game, messages in order.
const msg = (reply_id, direction, received_at, status, body, from_name = 'Michal', from_addr = 'dev@x.co') =>
  ({ reply_id, direction, received_at, status, body, from_name, from_addr, subject: 'Re: FixIt' });
const CONVERSATIONS = [
  { appid: 7, game_name: 'FixIt', mailbox: 'meshak@xrevise.cc', our_subject: 'FixIt: chain bonuses?',
    our_body: 'hey WilDanger Studio, what if mods chained?', our_sent_at: '2026-11-12T12:30:34Z',
    messages: [msg('<r1@x.co>', 'in', '2026-11-19T14:32:54Z', 'replied', 'Send me your portfolio.'),
               msg('<f@me>', 'out', '2026-11-20T09:00:00Z', 'sent', 'Here it is: thaswinmeshak.com', 'Meshak', 'meshak@xrevise.cc'),
               msg('<r2@x.co>', 'in', '2026-11-21T09:00:00Z', 'unread', 'Love the physicalAnim project.')] },
  { appid: 8, game_name: 'Spellout', mailbox: 'meshak@zacgamedev.com', our_subject: 'Spellout', our_body: null, our_sent_at: null,
    messages: [msg('<s1@y.co>', 'in', '2026-11-17T06:30:46Z', 'read', 'Thanks but tell me more.', '', 'g@y.co')] },
  { appid: 9, game_name: 'Earthlings', mailbox: 'meshak@zacgamedev.com', our_subject: 'E', our_body: 'b', our_sent_at: null,
    messages: [msg('<e1@z.co>', 'in', '2026-11-11T10:49:04Z', 'replied', 'Sure, send it.', 'Patrick', 'patrick@earthlings.land'),
               msg('<e2@me>', 'out', '2026-11-12T10:00:00Z', 'sent', 'Portfolio attached', 'Meshak', 'meshak@zacgamedev.com')] }];
const conversationsCopy = () => JSON.parse(JSON.stringify(CONVERSATIONS));

test('Replies view shows one entry per conversation with its state, opens the whole thread in order, and goes back', async () => {
  const { run, elements } = fixture(async url => response(url === '/api/state' ? emptyState
    : url === '/api/replies' ? { conversations: conversationsCopy() } : {}));
  await run('load()');
  run("replyShow = 'all'; openTab('replies')");
  for (let i = 0; i < 5; i++) await new Promise(resolve => setImmediate(resolve));
  let page = elements.get('#view').innerHTML;
  assert.match(page, /3 conversations · 1 unread · 3 to review<\/p>/);
  assert.doesNotMatch(page, /needs? a reply/);
  assert.equal((page.match(/class="row ritem /g) || []).length, 3);                   // not one per message
  assert.match(page, /class="row ritem unread on"[\s\S]*FixIt[\s\S]*Michal: Love the physicalAnim project\./);
  assert.match(page, /Spellout[\s\S]*pill read">Needs reply<\/span>/);
  assert.match(page, /Earthlings[\s\S]*You: Portfolio attached[\s\S]*pill replied">Replied<\/span>/);
  assert.match(page, /Refresh replies/);
  run('showReply(7)');
  page = elements.get('#view').innerHTML;
  assert.match(page, /Back to replies/);
  assert.match(page, /pill unread">Unread<\/span> · 3 messages after your pitch/);
  // pitch, then their reply, your answer, their response, in that order
  assert.match(page, /Your pitch[\s\S]*what if mods chained\?[\s\S]*rmsg theirs[\s\S]*Send me your portfolio\.[\s\S]*rmsg mine[\s\S]*Here it is[\s\S]*rmsg theirs unread[\s\S]*Love the physicalAnim/);
  assert.match(page, /From You \(meshak@xrevise\.cc\)/);
  assert.match(page, /store\.steampowered\.com\/app\/7\//);
  run('closeReply()');
  assert.match(elements.get('#view').innerHTML, /3 conversations/);
  run('showReply(8)');
  assert.match(elements.get('#view').innerHTML, /your original mail was not found in Sent/);
  assert.doesNotMatch(elements.get('#view').innerHTML, /Mark as read/);
});

test('dashboard times are shown in IST', async () => {
  const { run } = fixture(async url => response(emptyState));
  await run('load()');
  assert.equal(run("fmtIST('2026-11-19T14:32:54Z')"), '2026-11-19 20:02 IST');       // UTC ISO
  assert.equal(run("fmtIST('2026-11-22 23:00:00')"), '2026-11-23 04:30 IST');        // SQLite UTC, crosses midnight
  assert.equal(run("fmtIST('2026-11-20T09:47:54+05:30')"), '2026-11-20 09:47 IST');  // already IST
  assert.equal(run("fmtIST('2026-11-22 20:00:00', true)"), '2026-11-23');            // date only, IST day
  assert.equal(run("fmtIST(null)"), '');
});

test('mailbox-style dates: time today, day and month this year, full date when opened', async () => {
  const { run } = fixture(async () => response(emptyState));
  await run('load()');
  const now = "Date.parse('2026-11-22T06:30:00Z')";                       // 12:00 IST, 22 Nov
  assert.equal(run(`fmtShort('2026-11-22T02:50:18Z', ${now})`), '08:20');      // today in IST
  assert.equal(run(`fmtShort('2026-11-21T17:15:10Z', ${now})`), '21 Nov');     // yesterday
  assert.equal(run(`fmtShort('2026-11-21T19:00:00Z', ${now})`), '00:30');      // after IST midnight = today
  assert.equal(run(`fmtShort('2025-12-31T10:00:00Z', ${now})`), '31 Dec 2025');
  assert.equal(run(`fmtLong('2026-11-22T02:50:18Z', ${now})`), 'Sun, 22 Nov, 08:20');
  assert.equal(run(`fmtLong('2025-12-31T10:00:00Z', ${now})`), 'Wed, 31 Dec 2025, 15:30');
});

test('opened conversation: pitch starts collapsed and Mark as read clears every unread message at once', async () => {
  const calls = [];
  const fetch = async (url, options) => {
    if (url === '/api/act') { calls.push(JSON.parse(options.body)); return { ok: true, status: 200, json: async () => ({ ok: true }) }; }
    return response(url === '/api/state' ? emptyState : url === '/api/replies' ? { conversations: conversationsCopy() } : {});
  };
  const { run, elements } = fixture(fetch);
  await run('load()');
  run("replyShow = 'all'; openTab('replies')");
  for (let i = 0; i < 5; i++) await new Promise(resolve => setImmediate(resolve));
  run('showReply(7)');
  let page = elements.get('#view').innerHTML;
  assert.match(page, /<details class="rmsg mine ours" +ontoggle=/);          // collapsed: no "open"
  assert.match(page, /Mark as read/);
  await run('markConversationRead(7)');
  assert.deepEqual(calls.at(-1), { action: 'mark_conversation_read', appid: 7 });
  page = elements.get('#view').innerHTML;
  assert.doesNotMatch(page, /Mark as read/);
  assert.doesNotMatch(page, /rmsg theirs unread/);
  assert.match(page, /pill read">Needs reply/);                                // read now, your turn
  run('oursOpen = true; renderedHTML = null; render()');
  assert.match(elements.get('#view').innerHTML, /<details class="rmsg mine ours" open/);
});

test('conversation state comes from the latest message', async () => {
  const { run } = fixture(async () => response(emptyState));
  await run('load()');
  const st = (msgs) => run(`convStatus(${JSON.stringify({ messages: msgs })})`);
  assert.equal(st([{ direction: 'in', status: 'unread' }]), 'unread');
  assert.equal(st([{ direction: 'in', status: 'read' }]), 'read');
  assert.equal(st([{ direction: 'in', status: 'replied' }, { direction: 'out', status: 'sent' }]), 'replied');
  assert.equal(st([{ direction: 'in', status: 'replied' }]), 'replied');
  assert.equal(st([{ direction: 'in', status: 'replied' }, { direction: 'out', status: 'sent' }, { direction: 'in', status: 'read' }]), 'read');
});

test('Replies tab badge counts unread conversations, before and after the list loads', async () => {
  const badge = { textContent: '' };
  const { run, ctx } = fixture(async url => response(url === '/api/state' ? { ...emptyState, repliesUnread: 1 }
    : { conversations: conversationsCopy() }));
  ctx.document.querySelectorAll = sel => sel === '.tab' ? [{ dataset: { tab: 'replies' }, classList: { toggle() {} }, querySelector: () => badge }] : [];
  await run('load()');
  assert.equal(badge.textContent, 1);                       // from /api/state, list not loaded
  run("replyShow = 'all'; openTab('replies')");
  for (let i = 0; i < 5; i++) await new Promise(resolve => setImmediate(resolve));
  assert.equal(badge.textContent, 1);                       // 1 of 3 conversations unread
  run("R[0].messages[2].status = 'read'; render()");
  assert.equal(badge.textContent, 0);
});

test('Scheduled view sorts on its own setting', async () => {
  const scheduledGames = [{ appid: 1, emails: 'a@x.co', added_at: '2026-11-10T10:00:00Z' },
                          { appid: 2, emails: 'b@x.co', added_at: '2026-11-20T10:00:00Z' }];
  const state = { ...emptyState, index: { 1: 'Zeta_1', 2: 'Alpha_2' }, scheduledGames, accepted: [],
    counts: { scheduled: 2 }, scheduled: true, releases: { 1: '2027', 2: 'Q1 2027' } };
  const { run, elements } = fixture(async url => response(url === '/api/state' ? state
    : { name: 'Game', desc: 'Description', images: ['SpriteSheet_Screenshots.png'], mail: 'Subject: Hi' }));
  await run('load()');
  run("openTab('scheduled')");
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(Array.from(run('Q.scheduled.map(c => c.appid)')), [2, 1]);       // newest added
  assert.match(elements.get('#view').innerHTML, /Send scheduled mails/);
  run("setSort('scheduled', 'release')");
  assert.deepEqual(Array.from(run('Q.scheduled.map(c => c.appid)')), [1, 2]);       // 2027 after Q1 2027
  run("setSort('scheduled', 'name')");
  assert.deepEqual(Array.from(run('Q.scheduled.map(c => c.appid)')), [2, 1]);       // A-Z
  assert.equal(run('listSort.accepted'), 'newest');                                   // Accepted untouched
});

test('Replies sort by latest studio message (default), state, or date pitched', async () => {
  const convs = conversationsCopy();
  convs[1].our_sent_at = '2026-11-14T08:00:00Z';                                   // Spellout pitched latest
  const saved = {};
  const { run, elements, ctx } = fixture(async url => response(url === '/api/state' ? emptyState
    : url === '/api/replies' ? { conversations: convs } : {}));
  ctx.localStorage.setItem = (k, v) => { saved[k] = v; };
  await run('load()');
  run("replyShow = 'all'; openTab('replies')");
  for (let i = 0; i < 5; i++) await new Promise(resolve => setImmediate(resolve));
  const games = () => [...elements.get('#view').innerHTML.matchAll(/class="game">([^<]+)</g)].map(m => m[1]);
  // FixIt studio wrote Nov 21, Spellout Nov 17, Earthlings Nov 11 (your Nov 12 answer does not count)
  assert.deepEqual(games(), ['FixIt', 'Spellout', 'Earthlings']);
  assert.match(elements.get('#view').innerHTML, /<option value="received" selected>Date received<\/option>/);
  run("setReplySort('state')");
  assert.deepEqual(games(), ['FixIt', 'Spellout', 'Earthlings']);                  // unread, needs reply, replied
  run("setReplySort('pitched')");
  assert.deepEqual(games(), ['Spellout', 'FixIt', 'Earthlings']);                  // Nov 14, Nov 12, unknown last
  assert.equal(saved.sre_replies_sort, 'pitched');
  run("setReplySort('nope')");
  assert.deepEqual(games(), ['Spellout', 'FixIt', 'Earthlings']);
});

test('Replies state sort keeps newest first inside each state', async () => {
  const convs = conversationsCopy();
  convs[0].messages[2].status = 'read';                                           // FixIt now needs a reply too
  const { run, elements } = fixture(async url => response(url === '/api/state' ? emptyState
    : url === '/api/replies' ? { conversations: convs } : {}));
  await run('load()');
  run("replyShow = 'all'; openTab('replies')");
  for (let i = 0; i < 5; i++) await new Promise(resolve => setImmediate(resolve));
  run("setReplySort('state')");
  const games = [...elements.get('#view').innerHTML.matchAll(/class="game">([^<]+)</g)].map(m => m[1]);
  assert.deepEqual(games, ['FixIt', 'Spellout', 'Earthlings']);
});

test('arrow keys in the sort picker do not move between cards', async () => {
  let handler;
  const state = { ...emptyState, index: { 1: 'A_1', 2: 'B_2' }, pending: [1, 2] };
  const { ctx } = fixture(async url => response(url === '/api/state' ? state
    : { name: 'Game', desc: 'Description', images: ['SpriteSheet_Screenshots.png'] }),
    c => { c.document.addEventListener = (type, fn) => { if (type === 'keydown') handler = fn; }; });
  await vm.runInContext('load()', ctx);
  vm.runInContext("openTab('pending')", ctx);
  await new Promise(resolve => setImmediate(resolve));
  handler({ key: 'ArrowRight', target: { tagName: 'SELECT' } });
  assert.equal(vm.runInContext('idx.pending', ctx), 0);
  handler({ key: 'ArrowRight', target: { tagName: 'BODY' } });
  assert.equal(vm.runInContext('idx.pending', ctx), 1);
});

test('Replies show each thread\'s review state and sort to-review first; the open thread shows the review read-only', async () => {
  const convs = conversationsCopy();
  convs[0].review = { reviewed_at: '2026-11-20T10:00:00Z', reviewed_through: '2026-11-20T09:00:00Z', decision: 'replied', follow_up_after: null, note: 'sent portfolio' };
  convs[0].review_state = 'new_activity';
  convs[1].review = null; convs[1].review_state = 'unreviewed';
  convs[2].review = { reviewed_at: '2026-12-05T08:00:00Z', reviewed_through: '2026-11-12T10:00:00Z', decision: 'skipped', follow_up_after: null, note: 'unpaid' };
  convs[2].review_state = 'reviewed';
  const posted = [];
  const { run, elements } = fixture(async (url, options) => {
    if (url === '/api/act') { posted.push(JSON.parse(options.body)); return response({ ok: true }); }
    return response(url === '/api/state' ? emptyState : url === '/api/replies' ? { conversations: convs } : {});
  });
  await run('load()');
  run("replyShow = 'all'; openTab('replies')");
  for (let i = 0; i < 5; i++) await new Promise(resolve => setImmediate(resolve));
  let page = elements.get('#view').innerHTML;
  assert.match(page, /· 2 to review<\/p>/);
  assert.match(page, /FixIt[\s\S]*pill rv-new">New since review/);
  assert.match(page, /Spellout[\s\S]*pill rv-none">Not reviewed/);
  assert.match(page, /Earthlings[\s\S]*pill rv-ok">Reviewed · Skipped/);
  run("setReplySort('review')");
  page = elements.get('#view').innerHTML;
  assert.ok(page.indexOf('FixIt') < page.indexOf('Spellout') && page.indexOf('Spellout') < page.indexOf('Earthlings'));
  run('showReply(9)');
  page = elements.get('#view').innerHTML;
  assert.match(page, /Review: <span class="pill rv-ok">Reviewed · Skipped<\/span> on [^·]+ · unpaid/);
  // no form: reviews are recorded by the AI, the page only shows them
  assert.doesNotMatch(page, /<select id="rv-|rv-after|rv-note|Save review|saveReview/);
  assert.equal(run('typeof saveReview'), 'undefined');
  run('showReply(8)');
  assert.match(elements.get('#view').innerHTML, /Review: <span class="pill rv-none">Not reviewed<\/span><\/div><\/div>/);
  assert.deepEqual(posted, []);
});

test('campaign details markdown is escaped, drops front matter, and links only http(s) addresses', async () => {
  const { run } = fixture(async () => response(emptyState));
  const out = run(`mdHtml(${JSON.stringify('---\nid: 1\n---\n\n# A <b>Studio</b>\n\n> quote\n\n| Email | Type |\n|---|---|\n| a@b.co | Press |\n\n- Site: https://x.test/a?b=1&c=2.\n- [Game](https://store.test/app/1) and [bad](javascript:alert(1))\n- **Team:** <script>alert(1)</script>\n')})`);
  assert.doesNotMatch(out, /id: 1|<script|href="javascript/);
  assert.match(out, /<h1>A &lt;b&gt;Studio&lt;\/b&gt;<\/h1>/);
  assert.match(out, /<blockquote>quote<\/blockquote>/);
  assert.match(out, /<thead><tr><th>Email<\/th><th>Type<\/th><\/tr><\/thead><tbody><tr><td>a@b\.co<\/td><td>Press<\/td><\/tr>/);
  assert.match(out, /<a href="https:\/\/x\.test\/a\?b=1&amp;c=2" target="_blank" rel="noopener">https:\/\/x\.test\/a\?b=1&amp;c=2<\/a>\./);
  assert.match(out, /<a href="https:\/\/store\.test\/app\/1" target="_blank" rel="noopener">Game<\/a>/);
  assert.match(out, /<b>Team:<\/b> &lt;script&gt;/);
});

test('campaign search, filters and sorting narrow and order the leads', async () => {
  const { run } = fixture(async () => response(emptyState));
  run(`C = ${JSON.stringify([
    { strategy: 's18', id: 1, studio: 'Zeta Games', best_email: 'a@zeta.test', state: 'TX', status: 'Confirmed game studio', flags: null, registered_date: '2026-03-01', what_they_make: 'racing game' },
    { strategy: 's18', id: 2, studio: 'Alpha Works', best_email: 'b@alpha.test', state: 'CA', status: 'Likely studio (check)', flags: 'Already in tracker; Check site before sending', registered_date: null, what_they_make: 'puzzle' },
    { strategy: 's18', id: 3, studio: 'Mid Studio', best_email: 'c@mid.test', state: 'TX', status: 'Confirmed game studio', flags: 'Check site before sending', registered_date: '2026-09-01', what_they_make: 'racing sim' },
  ])}`);
  run("campView.strategy='s18'");   // the table lists the leads of the open campaign
  const ids = () => Array.from(run('campRows().map(x => x.id)'));
  assert.deepEqual(ids(), [1, 2, 3]);
  run("campSort.key='studio'"); assert.deepEqual(ids(), [2, 3, 1]);
  run("campSort.key='registered_date';campSort.dir=-1"); assert.deepEqual(ids(), [3, 1, 2], 'blank dates stay last');
  run("campSort.key='id';campSort.dir=1;campFilter.q='RACING tx'"); assert.deepEqual(ids(), []);
  run("campFilter.q='racing'"); assert.deepEqual(ids(), [1, 3]);
  run("campFilter.q='';campFilter.fields.state='TX';campFilter.flags='any'"); assert.deepEqual(ids(), [3]);
  run("campFilter.fields.state='';campFilter.flags='none'"); assert.deepEqual(ids(), [1]);
  run("campFilter.flags='Already in tracker'"); assert.deepEqual(ids(), [2]);
});

test('campaign leads are counted on the review tabs by mail stage, and a sent mail with a reply counts as Replied', async () => {
  const { run } = fixture(async () => response(emptyState));
  await run('load()');
  run(`C = ${JSON.stringify([
    { strategy: 's18', id: 1, studio: 'A', mail_status: 'Verifying' }, { strategy: 's18', id: 2, studio: 'B', mail_status: 'Accepted' },
    { strategy: 's18', id: 3, studio: 'C', mail_status: 'Drafted' }, { strategy: 's18', id: 4, studio: 'D', mail_status: 'Scheduled' },
    { strategy: 's18', id: 5, studio: 'E', mail_status: 'Sent', replied: true }, { strategy: 's18', id: 6, studio: 'F', mail_status: 'Sent', replied: false },
    { strategy: 's18', id: 7, studio: 'G', mail_status: 'New', tracker_match: 'Game (Sent)' }, { strategy: 's18', id: 8, studio: 'H', mail_status: 'New', flags: 'Already in tracker' },
  ])}`);
  const ids = t => Array.from(run(`campStageLeads('${t}').map(x => x.id)`));
  assert.deepEqual([ids('testing'), ids('accepted'), ids('mail'), ids('scheduled'), ids('fresh'), ids('pending')], [[1], [2], [3], [4], [7, 8], []]);
  assert.deepEqual(Array.from(run('C.map(campStage)')), ['Verifying', 'Accepted', 'Drafted', 'Scheduled', 'Replied', 'Sent', 'New', 'New']);
  assert.deepEqual(Array.from(run('C.filter(campHeld).map(x => x.id)')), [7, 8]);
  run("campView.strategy='s18';campFilter.stage='Replied'"); assert.deepEqual(Array.from(run('campRows().map(x => x.id)')), [5]);
});

test('a campaign reload asked for during a running load waits, then loads the newer state', async () => {
  const answers = [];
  let served = 0;
  const { run } = fixture(async url => {
    if (url !== '/api/campaign') return response(emptyState);
    const n = ++served;
    return new Promise(resolve => answers.push(() => resolve(response({ leads: [{ strategy: 's18', id: 1, studio: 'A', mail_status: n === 1 ? 'Drafted' : 'Scheduled' }] }))));
  });
  const tick = () => new Promise(resolve => setImmediate(resolve));
  if (!served) run('loadCampaign()');          // the page's own first load, still in flight
  await tick();
  assert.equal(served, 1);
  const again = run('loadCampaign()');         // what an Approve click does while that load runs
  let done = false; again.then(() => { done = true; });
  answers.shift()(); for (let i = 0; i < 5; i++) await tick();
  assert.equal(run('C[0].mail_status'), 'Drafted', 'the running load returned the older state');
  assert.equal(done, false, 'so the second call is still waiting');
  assert.equal(served, 2, 'and a fresh load was started for it');
  answers.shift()(); await again;
  assert.equal(run('C[0].mail_status'), 'Scheduled');
});

test('rejected campaign studios are kept out of the table and the tab count, and listed on their own', async () => {
  const { run } = fixture(async () => response(emptyState));
  await run('load()');
  run(`C = ${JSON.stringify([
    { strategy: 's18', id: 1, studio: 'A', mail_status: 'New' }, { strategy: 's18', id: 2, studio: 'B', mail_status: 'Rejected', reject_reason: 'too big' },
    { strategy: 's18', id: 3, studio: 'C', mail_status: 'Sent' }, { strategy: 's18', id: 4, studio: 'D', mail_status: 'Rejected' },
  ])}`);
  run("campView.strategy='s18'");
  const ids = () => Array.from(run('campRows().map(x => x.id)'));
  assert.deepEqual(ids(), [1, 3]);
  run("campShowRejected = true"); assert.deepEqual(ids(), [2, 4]);
  run("campFilter.q = 'a'"); assert.deepEqual(ids(), [], 'search works inside the rejected list too');
  run("campFilter.q = ''; campShowRejected = false");
  assert.equal(run("campStageLeads('fresh').length"), 1);
});

test('a campaign shows its own columns and words; the leads of another campaign stay out of its table', async () => {
  const { run } = fixture(async () => response(emptyState));
  await run('load()');
  run(`CAMPS = ${JSON.stringify([
    { strategy: 's18', name: 'Strategy 18', status: 'Active', config: { legacy: true, labels: { name: 'Studio', about: 'What they make', noun: 'studios' },
      fields: [{ key: 'state', label: 'State', show: true, filter: true }, { key: 'registered_date', label: 'Registered', show: true }, { key: 'founders', label: 'Founders' }] } },
    { strategy: 'pubs', name: 'Publishers', status: 'Completed', config: { labels: { name: 'Publisher', about: 'About', noun: 'publishers' },
      fields: [{ key: 'team_size', label: 'Team size', show: true }, { key: 'country', label: 'Country', show: true, filter: true }, { key: 'notes', label: 'Notes' }] } },
  ])}`);
  run(`C = ${JSON.stringify([
    { strategy: 's18', id: 1, studio: 'Zeta', state: 'TX', registered: '2026-03-01 (filed)', mail_status: 'New', custom: {} },
    { strategy: 'pubs', id: 1, studio: 'Acme', mail_status: 'New', custom: { team_size: '12', country: 'Germany', notes: 'likes sims' } },
    { strategy: 'pubs', id: 2, studio: 'Bolt', mail_status: 'Sent', replied: true, sender: 'a@x.test', mail_template: 1, custom: { team_size: '4', country: 'France' } },
    { strategy: 'pubs', id: 3, studio: 'Cedar', mail_status: 'Bounced', sent_at: '2026-12-01 10:00:00', sender: 'a@x.test', mail_template: 2, custom: { team_size: '30', country: 'France' } },
  ])}`);
  const cols = () => Array.from(run('campCols(campNow()).map(c => c[1])'));
  run("campView.strategy='s18'");
  assert.deepEqual(cols(), ['#', 'Studio', 'What they make', 'State', 'Registered', 'Mail', 'Flags']);
  assert.equal(run("campVal(C[0], 'registered_date')"), '2026-03-01 (filed)', 'falls back to the registered text');
  assert.deepEqual(Array.from(run('campRows().map(x => x.studio)')), ['Zeta']);
  run("campView.strategy='pubs'");
  assert.deepEqual(cols(), ['#', 'Publisher', 'Team size', 'Country', 'Mail'], 'no description or flags column when no lead has one');
  assert.deepEqual(Array.from(run('campRows().map(x => x.studio)')), ['Acme', 'Bolt', 'Cedar']);
  run("campSort.key='team_size'"); assert.deepEqual(Array.from(run('campRows().map(x => x.id)')), [2, 1, 3], 'numbers in text sort as numbers');
  run("campSort.key='id';campFilter.fields.country='France'"); assert.deepEqual(Array.from(run('campRows().map(x => x.id)')), [2, 3]);
  run("campFilter.fields={};campFilter.q='sims'"); assert.deepEqual(Array.from(run('campRows().map(x => x.id)')), [1], 'search reads the custom fields');
  run("campFilter.q=''");
  const stats = run('campStats(campLeads())');
  assert.deepEqual([stats.leads, stats.todo, stats.out, stats.replied, stats.bounced, stats.replyRate], [3, 1, 2, 1, 1, 0.5]);
  assert.deepEqual([run('pct(0.5)'), run('pct(0.034)'), run('pct(null)'), run('pct(0)')], ['50%', '3.4%', '–', '0%']);
  // a campaign that is gone (or was never there) falls back to the list instead of an empty table
  run("campView.strategy='nope'"); assert.equal(run('campNow()'), null);
});

test('pasted or uploaded rows are read as CSV, TSV or semicolon files, with quotes, line breaks and a BOM', async () => {
  const { run } = fixture(async () => response(emptyState));
  const parse = text => JSON.parse(run(`JSON.stringify(parseDelimited(${JSON.stringify(text)}))`));
  assert.deepEqual(parse('\uFEFFName,Email,Notes\r\n"Acme, Inc.",hi@acme.test,"said ""hi""\nthen left"\r\n\r\n ,, \nBolt,b@bolt.test,'),
    [['Name', 'Email', 'Notes'], ['Acme, Inc.', 'hi@acme.test', 'said "hi"\nthen left'], ['Bolt', 'b@bolt.test', '']]);
  assert.deepEqual(parse('Name\tEmail\nAcme, Inc.\thi@acme.test'), [['Name', 'Email'], ['Acme, Inc.', 'hi@acme.test']]);
  assert.deepEqual(parse('Name;Email\nAcme;hi@acme.test'), [['Name', 'Email'], ['Acme', 'hi@acme.test']]);
  assert.deepEqual(parse(''), []);
  run("campImport = { step: 'pick' }");
  run(`campImportRead(${JSON.stringify('Studio name,E-mail,Backup Email,Site URL,About,Team\nAcme,hi@acme.test,ceo@acme.test;x@acme.test,acme.test,Makes games,4')})`);
  assert.deepEqual(Array.from(run('campImport.map')), ['name', 'email', 'email', 'website', 'about', 'custom']);
  assert.deepEqual(JSON.parse(run('JSON.stringify(campImportLeads())')),
    [{ name: 'Acme', emails: ['hi@acme.test', 'ceo@acme.test', 'x@acme.test'], website: 'acme.test', about: 'Makes games', custom: { Team: '4' } }]);
  run("campImport = { step: 'pick' }"); run("campImportRead('just one line')");
  assert.match(run('campImport.error'), /header row and at least one lead/);
});

test('the campaign table source has no template slot left inside a plain string', () => {
  // a ${...} inside '...' or "..." is shown to the user as raw text
  const script = html.slice(html.indexOf('<script>'));
  const plain = [...script.matchAll(/'[^'\n`]*\$\{[^'\n`]*'/g)].map(m => m[0]).filter(text => !/`/.test(text));
  assert.deepEqual(plain.filter(text => /class="empty"/.test(text)), []);
});
