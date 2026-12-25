// Campaigns on real SQLite: the schema step, create and save, import, templates, pausing.
import test from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { campaignLeads } from './test-helpers.js';
import { campaignAct, withCampaignSchema, campaignScheduled, CAMPAIGN_SCHEMA, CAMPAIGN_COLUMNS, EMAIL_SCHEMA, EMAIL_COLUMNS } from './campaign.js';
import { saveCampaign, importLeads, listCampaigns, getCampaign, campaignTemplates, saveTemplates, cleanConfig, fieldKey,
  strategyLabel, CAMPAIGNS_SCHEMA, LEGACY_CONFIG, DEFAULT_CONFIG } from './campaigns.js';
import { campaignQueue, campaignContext, saveResearch, PROCEDURE } from './campaign-work.js';

// `old` builds the database as it was before campaigns: no campaigns table, no custom column.
function fixture({ old = false } = {}) {
  const db = new DatabaseSync(':memory:');
  db.exec(CAMPAIGN_SCHEMA);
  for (const [name, kind] of CAMPAIGN_COLUMNS) if (!(old && name === 'custom')) db.exec(`ALTER TABLE research_campaign ADD COLUMN ${name} ${kind}`);
  db.exec(EMAIL_SCHEMA);
  for (const [name, kind] of EMAIL_COLUMNS) db.exec(`ALTER TABLE research_campaign_email ADD COLUMN ${name} ${kind}`);
  if (!old) db.exec(CAMPAIGNS_SCHEMA);
  db.exec("CREATE TABLE mail_replies (reply_id TEXT PRIMARY KEY, appid INTEGER NOT NULL, direction TEXT NOT NULL DEFAULT 'in')");
  const log = [];
  const sql = async (_env, stmts, atomic = false) => {
    log.push(...stmts.map(s => s[0]));
    if (atomic) db.exec('BEGIN');
    try {
      const out = stmts.map(([query, ...args]) => db.prepare(query).all(...args.map(a => a ?? null)).map(row => Object.values(row)));
      if (atomic) db.exec('COMMIT');
      return out;
    } catch (error) { if (atomic) db.exec('ROLLBACK'); throw error; }
  };
  const files = new Map();
  const env = { MEDIA: { get: async key => (files.has(key) ? { text: async () => files.get(key) } : null), put: async (key, value) => { files.set(key, String(value)); } } };
  const add = (strategy, id, extra = {}) => {
    db.prepare('INSERT INTO research_campaign (strategy, id, studio, best_email) VALUES (?,?,?,?)').run(strategy, id, `Studio ${id}`, `hi@s${id}.test`);
    db.prepare('INSERT INTO research_campaign_email (strategy, id, position, email) VALUES (?,?,1,?)').run(strategy, id, `hi@s${id}.test`);
    for (const [k, v] of Object.entries(extra)) db.prepare(`UPDATE research_campaign SET ${k}=? WHERE strategy=? AND id=?`).run(v, strategy, id);
  };
  const rows = (query, ...args) => db.prepare(query).all(...args).map(row => ({ ...row }));
  return { db, sql, env, files, add, rows, log };
}
const TEMPLATES = '#Campaign Mail - 1   (has news)\n\nSubject: saw <thing>\n\nHey <name>,\n\n<line>\n\n' + '-'.repeat(30) + '\n\n#Campaign Mail - 2   (no news)\n\nSubject: hi <name>\n\nHey <name>\n';

test('a database from before campaigns gets the new table and column on first use, and its rows are untouched', async () => {
  const { sql, add, rows, log } = fixture({ old: true });
  add('strategy18', 1, { state: 'CA', mail_status: 'Sent' });
  const before = JSON.stringify(rows('SELECT * FROM research_campaign'));
  const out = await campaignLeads({}, sql);
  assert.equal(out.leads.length, 1);
  assert.deepEqual(out.leads[0].custom, {});
  assert.deepEqual(rows('SELECT * FROM research_campaign').map(({ custom, ...row }) => row), JSON.parse(before));
  assert.equal(rows('SELECT count(*) n FROM campaigns')[0].n, 0, 'reading never writes a campaign row');
  // once in place, a read carries no schema statement (Turso has one writer at a time)
  log.length = 0;
  await campaignLeads({}, sql);
  assert.ok(!log.some(statement => /^\s*(CREATE|ALTER)|pragma_/i.test(statement)), log.join('\n'));
});

test('two requests that reach an old database together both succeed', async () => {
  const { sql, add } = fixture({ old: true });
  add('strategy18', 1);
  const [a, b] = await Promise.all([campaignLeads({}, sql), campaignLeads({}, sql)]);
  assert.deepEqual([a.leads.length, b.leads.length], [1, 1]);
  // and when the column appears between the check and the ALTER
  const late = fixture({ old: true });
  late.add('strategy18', 1);
  const racing = async (env, stmts, atomic) => {
    if (/^ALTER TABLE research_campaign ADD COLUMN custom/.test(stmts[0][0])) late.db.exec('ALTER TABLE research_campaign ADD COLUMN custom TEXT');
    return late.sql(env, stmts, atomic);
  };
  assert.equal((await campaignLeads({}, racing)).leads.length, 1);
});

test('withCampaignSchema passes other errors through and does not repeat the work', async () => {
  const { sql } = fixture();
  let calls = 0;
  await assert.rejects(withCampaignSchema({}, sql, async () => { calls++; throw new Error('turso http 500'); }), /turso http 500/);
  assert.equal(calls, 1);
});

test('a strategy with leads and no campaign row is shown as the studio campaign it always was', async () => {
  const { sql, add } = fixture();
  add('strategy18', 1);
  const { campaigns } = await campaignLeads({}, sql);
  assert.equal(campaigns.length, 1);
  const [c] = campaigns;
  assert.deepEqual([c.strategy, c.name, c.status, c.templates_key, c.saved], ['strategy18', 'Strategy 18', 'Active', 'campaign_mails.txt', false]);
  assert.deepEqual(c.config, LEGACY_CONFIG);
  assert.equal(strategyLabel('publishers'), 'publishers');
});

test('create makes a key from the name and never reuses one; save changes only what is sent', async () => {
  const { sql, add, rows } = fixture();
  add('publishers', 1);                       // a key already used by leads
  const a = await saveCampaign({}, { name: '  Publishers  ' }, sql);
  assert.deepEqual([a.created, a.campaign.strategy, a.campaign.name, a.campaign.status], [true, 'publishers-2', 'Publishers', 'Active']);
  assert.deepEqual(a.campaign.config, DEFAULT_CONFIG);
  assert.equal(a.campaign.templates_key, 'campaign/publishers-2/templates.txt');
  const b = await saveCampaign({}, { name: 'Publishers' }, sql);
  assert.equal(b.campaign.strategy, 'publishers-3');
  const c = await saveCampaign({}, { strategy: 'publishers-2', status: 'Paused', brief: 'Only PC publishers.' }, sql);
  assert.deepEqual([c.created, c.campaign.name, c.campaign.status, c.campaign.brief], [false, 'Publishers', 'Paused', 'Only PC publishers.']);
  await assert.rejects(saveCampaign({}, { name: '   ' }, sql), /needs a name/);
  await assert.rejects(saveCampaign({}, { strategy: 'publishers-2', status: 'Gone' }, sql), /status must be/);
  await assert.rejects(saveCampaign({}, { strategy: 'nope', name: 'x' }, sql), /does not exist/);
  await assert.rejects(saveCampaign({}, { strategy: 'a b; DROP', name: 'x' }, sql), /campaign key/);
  assert.equal(rows('SELECT count(*) n FROM campaigns')[0].n, 2);
});

test('saving the first research campaign keeps its studio config and its templates file', async () => {
  const { sql, add } = fixture();
  add('strategy18', 1);
  const { campaign } = await saveCampaign({}, { strategy: 'strategy18', name: 'US studios', config: { labels: { noun: 'teams' }, legacy: false } }, sql);
  assert.equal(campaign.name, 'US studios');
  assert.equal(campaign.config.legacy, true, 'legacy cannot be switched off from outside');
  assert.equal(campaign.config.labels.noun, 'teams');
  assert.equal(campaign.config.labels.name, 'Studio');
  assert.equal(campaign.config.fallback_template, 3);
  assert.equal(campaign.templates_key, 'campaign_mails.txt');
  assert.deepEqual(campaign.config.fields, LEGACY_CONFIG.fields);
});

test('config: fields are cleaned, a name that is a lead column is kept apart, bad fallback is refused', () => {
  const config = cleanConfig({ fields: [{ key: 'team_size', label: ' Team   size ', show: 1 }, { key: 'state', label: 'State' },
    { key: 'Bad Key', label: 'x' }, { key: 'team_size', label: 'again' }, { key: 'mail_status', label: 'Sneaky' }], fallback_template: '2' });
  assert.deepEqual(config.fields, [{ key: 'team_size', label: 'Team size', show: true }, { key: 'x_state', label: 'State' }, { key: 'x_mail_status', label: 'Sneaky' }]);
  assert.equal(config.fallback_template, 2);
  assert.equal(config.legacy, undefined);
  assert.throws(() => cleanConfig({ fallback_template: 99 }), /1 to 20/);
  assert.deepEqual([fieldKey('Team Size (FTE)'), fieldKey('State'), fieldKey('émail'), fieldKey('???')], ['team_size_fte', 'x_state', 'mail', '']);
});

test('import adds New leads with their fields and reports every skipped row with its reason', async () => {
  const { db, sql, add, rows } = fixture();
  add('strategy18', 5);
  db.exec("CREATE TABLE scrape_tracker (appid INTEGER PRIMARY KEY, game_name TEXT, Mail_status TEXT, emails TEXT)");
  db.exec("INSERT INTO scrape_tracker VALUES (1,'Tracked Game','Sent','hello@tracked.test, x@tracked.test'), (2,'Near Miss','Sent','ahello@tracked.test.uk')");
  db.exec("CREATE TABLE mail_bounce_log (message_id TEXT PRIMARY KEY, recipient TEXT)");
  db.exec("INSERT INTO mail_bounce_log VALUES ('m','Dead@Bounced.test'), ('n','gone@bounced.test')");
  const { campaign } = await saveCampaign({}, { name: 'Publishers' }, sql);
  const out = await importLeads({}, { strategy: campaign.strategy, leads: [
    { name: 'Acme', email: 'Hi@Acme.test', emails: ['ceo@acme.test', 'hi@acme.test'], website: 'acme.test', about: 'Makes games', custom: { 'Team Size': 4, State: 'Bavaria', Empty: '' } },
    { name: 'Bad', email: 'not-an-email' },
    { name: '', email: 'a@b.test' },
    { name: 'Dup', email: 'ceo@acme.test' },
    { name: 'Old', email: 'HI@s5.test' },
    { name: 'Bounced', emails: 'dead@bounced.test' },
    { name: 'Tracked', emails: 'hello@tracked.test; second@tracked.test', website: 'javascript:alert(1)' },
    { name: 'Nothing' },
    { name: 'Half bounced', emails: ['gone@bounced.test', 'alive@half.test'] },
  ] }, sql);
  assert.deepEqual([out.added, out.held], [3, 1]);
  assert.deepEqual(out.skipped, [
    { row: 1, name: 'Bad', reason: 'not an email address: not-an-email' },
    { row: 2, name: null, reason: 'no name' },
    { row: 3, name: 'Dup', reason: 'ceo@acme.test is already in an earlier row' },
    { row: 4, name: 'Old', reason: 'hi@s5.test already belongs to Studio 5 (strategy18)' },
    { row: 5, name: 'Bounced', reason: 'its address bounced before' },
    { row: 7, name: 'Nothing', reason: 'no email address' },
  ]);
  const leads = rows('SELECT id, studio, best_email, emails_found, website, what_they_make, flags, tracker_match, custom, mail_status, to_email FROM research_campaign WHERE strategy=? ORDER BY id', campaign.strategy);
  assert.deepEqual(leads.map(l => [l.id, l.studio, l.best_email, l.emails_found, l.mail_status, l.to_email]),
    [[1, 'Acme', 'hi@acme.test', 2, 'New', null], [2, 'Tracked', 'hello@tracked.test', 2, 'New', null], [3, 'Half bounced', 'alive@half.test', 1, 'New', null]]);
  assert.deepEqual([leads[0].website, leads[0].what_they_make, JSON.parse(leads[0].custom)], ['https://acme.test', 'Makes games', { team_size: '4', x_state: 'Bavaria' }]);
  assert.deepEqual([leads[1].flags, leads[1].tracker_match, leads[1].website], ['Already in tracker', 'Tracked Game (Sent)', null]);
  assert.deepEqual(rows('SELECT id, position, email FROM research_campaign_email WHERE strategy=? ORDER BY id, position', campaign.strategy).map(Object.values),
    [[1, 1, 'hi@acme.test'], [1, 2, 'ceo@acme.test'], [2, 1, 'hello@tracked.test'], [2, 2, 'second@tracked.test'], [3, 1, 'alive@half.test']]);
  // the file's columns became fields of the campaign
  assert.deepEqual(out.campaign.config.fields, [{ key: 'team_size', label: 'Team Size', show: true }, { key: 'x_state', label: 'State', show: true }]);
  // a held lead is not accepted with the others
  const accepted = await campaignAct({}, { action: 'accept', leads: leads.map(l => ({ strategy: campaign.strategy, id: l.id })) }, sql, { dispatch: async () => {} });
  assert.deepEqual(accepted.failed.map(l => l.id), [2]);
  // the same file again adds nothing, and ids continue after the highest
  const again = await importLeads({}, { strategy: campaign.strategy, leads: [{ name: 'Acme', email: 'hi@acme.test' }, { name: 'New one', email: 'new@one.test' }] }, sql);
  assert.deepEqual([again.added, again.skipped.length], [1, 1]);
  assert.equal(rows('SELECT max(id) n FROM research_campaign WHERE strategy=?', campaign.strategy)[0].n, 4);
  assert.equal(rows("SELECT count(*) n FROM research_campaign WHERE strategy='strategy18'")[0].n, 1, 'other campaigns are untouched');
});

test('import is all or nothing, needs a real campaign and bounded input', async () => {
  const { db, sql, rows } = fixture();
  const { campaign } = await saveCampaign({}, { name: 'P' }, sql);
  await assert.rejects(importLeads({}, { strategy: 'missing', leads: [{ name: 'a', email: 'a@a.test' }] }, sql), /does not exist/);
  await assert.rejects(importLeads({}, { strategy: campaign.strategy, leads: [] }, sql), /1 to 500/);
  await assert.rejects(importLeads({}, { strategy: campaign.strategy, leads: Array(501).fill({ name: 'a', email: 'a@a.test' }) }, sql), /1 to 500/);
  // a failure half way through the insert leaves no rows behind
  db.exec("CREATE TRIGGER boom BEFORE INSERT ON research_campaign WHEN NEW.studio='Second' BEGIN SELECT RAISE(ABORT, 'boom'); END");
  await assert.rejects(importLeads({}, { strategy: campaign.strategy, leads: [{ name: 'First', email: 'a@a.test' }, { name: 'Second', email: 'b@b.test' }] }, sql), /boom/);
  assert.equal(rows('SELECT count(*) n FROM research_campaign')[0].n, 0);
  assert.equal(rows('SELECT count(*) n FROM research_campaign_email')[0].n, 0);
  // works in a database with no tracker and no bounce log
  db.exec('DROP TRIGGER boom');
  assert.equal((await importLeads({}, { strategy: campaign.strategy, leads: [{ name: 'First', email: 'a@a.test' }] }, sql)).added, 1);
});

test('templates: each campaign has its own file; a save is validated and never touches another campaign', async () => {
  const { sql, env, files, add } = fixture();
  add('strategy18', 1);
  files.set('campaign_mails.txt', '#Campaign Mail - 1   (studio)\n\nSubject: old\n\nbody\n');
  const { campaign } = await saveCampaign(env, { name: 'Publishers' }, sql);
  assert.deepEqual((await campaignTemplates(env, { strategy: campaign.strategy }, sql)).templates, []);
  await assert.rejects(saveTemplates(env, { strategy: campaign.strategy, text: 'no header' }, sql), /no template found/);
  await assert.rejects(saveTemplates(env, { strategy: campaign.strategy, text: '#Campaign Mail - 1\n\na\n#Campaign Mail - 1\n\nb\n' }, sql), /same number/);
  await assert.rejects(saveTemplates(env, { strategy: campaign.strategy, text: '#Campaign Mail - 42\n\na\n' }, sql), /1 to 20/);
  await assert.rejects(saveTemplates(env, { strategy: 'missing', text: TEMPLATES }, sql), /does not exist/);
  const saved = await saveTemplates(env, { strategy: campaign.strategy, text: TEMPLATES }, sql);
  assert.deepEqual(saved.templates.map(t => [t.number, t.when]), [[1, 'has news'], [2, 'no news']]);
  assert.ok(files.has('campaign/publishers/templates.txt'));
  assert.match(files.get('campaign_mails.txt'), /Subject: old/);
  assert.equal((await campaignTemplates(env, { strategy: 'strategy18' }, sql)).templates_key, 'campaign_mails.txt');
});

test('research and drafting follow the campaign: its brief, its templates, its fallback, a write-up made on first research', async () => {
  const { sql, env, files, add, rows } = fixture();
  files.set('campaign_mails.txt', '#Campaign Mail - 1   (a)\n\nSubject: s\n\nb\n#Campaign Mail - 2   (b)\n\nSubject: s\n\nb\n#Campaign Mail - 3   (c)\n\nSubject: s\n\nb\n#Campaign Mail - 4   (extra)\n\nSubject: s\n\nb\n');
  files.set('campaign/strategy18/1.md', '# Studio 1\n\n## Summary\n\nOld research.\n');
  add('strategy18', 1, { mail_status: 'Accepted', to_email: 'hi@s1.test', details_key: 'campaign/strategy18/1.md' });
  const { campaign } = await saveCampaign(env, { name: 'Publishers', brief: 'Skip mobile publishers.' }, sql);
  await saveTemplates(env, { strategy: campaign.strategy, text: TEMPLATES }, sql);
  await importLeads(env, { strategy: campaign.strategy, leads: [{ name: 'Acme', email: 'hi@acme.test', about: 'Publishes sims', custom: { Country: 'Germany' } },
    { name: 'Bolt', email: 'hi@bolt.test' }] }, sql);
  const key = id => ({ strategy: campaign.strategy, id });
  await sql(env, [["UPDATE research_campaign SET mail_status='Accepted', to_email=best_email WHERE strategy=?", campaign.strategy]]);

  // the studio campaign: unchanged procedure, templates 1 to 3 only, fallback 3
  const studio = await campaignContext(env, { strategy: 'strategy18', id: 1 }, sql);
  assert.equal(studio.procedure, PROCEDURE);
  assert.deepEqual(studio.templates_overview.map(t => t.number), [1, 2, 3]);
  await assert.rejects(saveResearch(env, { strategy: 'strategy18', id: 1, verdict: 'ok', activity: 'x'.repeat(30), fits: [4] }, sql), /needs fits/);
  assert.equal((await saveResearch(env, { strategy: 'strategy18', id: 1, verdict: 'no_recent_activity', activity: 'x'.repeat(30) }, sql)).template, 3);
  assert.match(files.get('campaign/strategy18/1.md'), /## Summary\n\nOld research\.\n\n## Recent activity \(checked/);

  // the new campaign
  const queue = await campaignQueue(env, { count: 10 }, sql);
  assert.match(queue.procedure, /follow the procedure and the campaign brief/);
  const ctx = await campaignContext(env, key(1), sql);
  assert.deepEqual(ctx.campaign, { strategy: campaign.strategy, name: 'Publishers', description: null, brief: 'Skip mobile publishers.' });
  assert.match(ctx.procedure, /Campaign brief from the owner \(follow it\):\nSkip mobile publishers\./);
  assert.equal(ctx.write_up, '# Acme\n\nPublishes sims\n\n- **Country:** Germany');
  assert.deepEqual(ctx.custom, { country: 'Germany' });
  assert.deepEqual(ctx.templates_overview, [{ number: 1, when: 'has news' }, { number: 2, when: 'no news' }]);
  await assert.rejects(saveResearch(env, { ...key(1), verdict: 'ok', activity: 'x'.repeat(30), fits: [3] }, sql), /template numbers \(1, 2\)/);
  const first = await saveResearch(env, { ...key(1), verdict: 'ok', activity: '- 2026-12-01 news https://acme.test', fits: [1, 2] }, sql);
  assert.equal(first.template, 1);
  assert.match(files.get(`campaign/${campaign.strategy}/1.md`), /^# Acme\n\nPublishes sims\n\n- \*\*Country:\*\* Germany\n\n## Recent activity \(checked \d{4}-\d\d-\d\d\)\n\n- 2026-12-01 news/);
  assert.equal(rows('SELECT details_key k FROM research_campaign WHERE strategy=? AND id=1', campaign.strategy)[0].k, `campaign/${campaign.strategy}/1.md`);
  // research again replaces the section, not the file
  await saveResearch(env, { ...key(1), verdict: 'ok', activity: '- 2026-12-05 newer https://acme.test', fits: [1] }, sql);
  const file = files.get(`campaign/${campaign.strategy}/1.md`);
  assert.equal(file.match(/## Recent activity/g).length, 1);
  assert.match(file, /newer/);
  // the balance counts this campaign only: template 1 is used once here, so the next lead gets 2
  assert.equal((await saveResearch(env, { ...key(2), verdict: 'ok', activity: '- 2026-12-02 news https://bolt.test', fits: [1, 2] }, sql)).template, 2);
  // no fallback template set: nothing recent leaves the lead for the owner; with one set, it is used
  const none = await saveResearch(env, { ...key(2), verdict: 'no_recent_activity', activity: 'x'.repeat(30) }, sql);
  assert.equal(none.template, null);
  assert.match(none.next, /no template for a lead with no recent activity/);
  await saveCampaign(env, { strategy: campaign.strategy, config: { fallback_template: 2 } }, sql);
  assert.equal((await saveResearch(env, { ...key(2), verdict: 'no_recent_activity', activity: 'x'.repeat(30) }, sql)).template, 2);
  const draft = await campaignAct(env, { action: 'save_draft', ...key(1), subject: 'saw the news', body: 'Hey Anna, saw the news about the signing. Looks great. Best, Meshak' }, sql);
  assert.deepEqual(draft.moved, [key(1)]);
});

test('approved mails of a campaign that is not Active are not counted as waiting to be sent', async () => {
  const { sql, add } = fixture();
  add('strategy18', 1, { mail_status: 'Scheduled' });
  add('pubs', 1, { mail_status: 'Scheduled' });
  await sql({}, [["INSERT INTO campaigns (strategy, name) VALUES ('pubs', 'Pubs')"]]);
  assert.equal(await campaignScheduled({}, sql), 2);
  await saveCampaign({}, { strategy: 'pubs', status: 'Paused' }, sql);
  assert.equal(await campaignScheduled({}, sql), 1);
  await saveCampaign({}, { strategy: 'pubs', status: 'Completed' }, sql);
  assert.equal(await campaignScheduled({}, sql), 1);
  await saveCampaign({}, { strategy: 'pubs', status: 'Active' }, sql);
  assert.equal(await campaignScheduled({}, sql), 2);
  // before the campaigns table exists every approved mail counts, as it always did
  const older = fixture({ old: true });
  older.add('strategy18', 1, { mail_status: 'Scheduled' });
  assert.equal(await campaignScheduled({}, older.sql), 1);
  assert.deepEqual(await listCampaigns({}, older.sql, ['strategy18']).then(list => list.map(c => c.strategy)), ['strategy18']);
  assert.equal((await getCampaign({}, older.sql, 'strategy18')).config.legacy, true);
  assert.equal(await getCampaign({}, older.sql, 'missing'), null);
});
