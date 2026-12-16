// Research and drafting gate for campaign leads, on real SQL (SQLite) with an in-memory bucket.
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { DatabaseSync } from 'node:sqlite';
import { CAMPAIGN_SCHEMA, CAMPAIGN_COLUMNS, campaignAct } from './campaign.js';
import { campaignQueue, campaignContext, saveResearch, parseTemplates, pickTemplate, TEMPLATES_KEY } from './campaign-work.js';

const TEMPLATES = readFileSync(new URL('../Mail_Sender/campaign_mail_templates.txt', import.meta.url), 'utf8');

function fixture(templates = TEMPLATES) {
  const db = new DatabaseSync(':memory:');
  db.exec(CAMPAIGN_SCHEMA);
  for (const [name, kind] of CAMPAIGN_COLUMNS) db.exec(`ALTER TABLE research_campaign ADD COLUMN ${name} ${kind}`);
  db.exec(`CREATE TABLE research_campaign_email (strategy TEXT, id INTEGER, position INTEGER, email TEXT, email_type TEXT, found_at TEXT, verify_result TEXT)`);
  const files = new Map([[TEMPLATES_KEY, templates]]);
  const env = { MEDIA: {
    get: async key => files.has(key) ? { text: async () => files.get(key) } : null,
    put: async (key, value) => { files.set(key, value); },
  } };
  const sql = async (_env, stmts) => stmts.map(([query, ...args]) => db.prepare(query).all(...args).map(row => Object.values(row)));
  const add = (id, extra = {}) => {
    const key = `campaign/s18/${id}.md`;
    files.set(key, `---\nid: ${id}\n---\n\n# Studio ${id}\n\n## Contact\n\nhi@s${id}.test\n\n## Sources\n\n- registry`);
    db.prepare("INSERT INTO research_campaign (strategy, id, studio, mail_status, to_email, details_key) VALUES ('s18', ?, ?, 'Accepted', ?, ?)")
      .run(id, `Studio ${id}`, `hi@s${id}.test`, key);
    db.prepare("INSERT INTO research_campaign_email VALUES ('s18', ?, 0, ?, 'Company', 'site', 'valid')").run(id, `hi@s${id}.test`);
    for (const [k, v] of Object.entries(extra)) db.prepare(`UPDATE research_campaign SET ${k}=? WHERE id=?`).run(v, id);
    return key;
  };
  const row = id => db.prepare('SELECT * FROM research_campaign WHERE id=?').get(id);
  return { db, env, sql, add, row, files };
}
const lead = id => ({ strategy: 's18', id });
const research = (id, extra = {}) => ({ ...lead(id), verdict: 'ok', fits: [2],
  activity: '- 2026-12-10: posted a devlog about the save system (https://x.test/devlog)', ...extra });

test('the templates file has the three campaign templates with their notes', () => {
  const list = parseTemplates(TEMPLATES);
  assert.deepEqual(list.map(t => t.n), [1, 2, 3]);
  assert.match(list[0].note, /small team/);
  assert.match(list[1].text, /^Subject: question about/);
  assert.doesNotMatch(list[0].text, /-{20,}|#Campaign/);
  assert.match(list[2].text, /should i send it to you or someone on your team\?\n\nmeshak$/);
});

test('the least used fitting template is picked, and one above 40% is passed over while another fits', () => {
  assert.equal(pickTemplate([1, 2, 3], {}), 1);
  assert.equal(pickTemplate([2, 3], { 2: 3, 3: 1 }), 3);
  assert.equal(pickTemplate([2], { 1: 10, 2: 40, 3: 10 }), 2, 'the only fit is used even above the ceiling');
  assert.equal(pickTemplate([1, 2], { 1: 30, 2: 30, 3: 0 }), 1, 'both above the ceiling: least used, lowest number');
  assert.equal(pickTemplate([1, 3], { 1: 20, 2: 20, 3: 21 }), 1);
  assert.equal(pickTemplate([4, 9], {}), null, 'the fallback is never picked from context');
});

test('research is appended to the write-up, replaces an earlier check, and chooses a template', async () => {
  const { env, sql, add, row, files } = fixture();
  const key = add(1);
  let out = await saveResearch(env, research(1, { fits: [2, 3] }), sql);
  assert.equal(out.template, 2);
  assert.match(files.get(key), /# Studio 1[\s\S]*## Sources\n\n- registry\n\n## Recent activity \(checked \d{4}-\d\d-\d\d\)\n\n- 2026-12-10: posted a devlog/);
  out = await saveResearch(env, research(1, { fits: [3], activity: '- 2026-12-14: opened a Steam page (https://x.test/steam)' }), sql);
  assert.equal(out.template, 3);
  assert.equal(files.get(key).match(/## Recent activity/g).length, 1, 'one activity section, the latest');
  assert.doesNotMatch(files.get(key), /devlog/);
  assert.match(files.get(key), /## Sources\n\n- registry/, 'the original research is kept');
  assert.deepEqual([row(1).research_verdict, row(1).mail_template, row(1).template_fits], ['ok', 3, '[3]']);
});

test('templates are spread: each new studio gets the least used one it fits', async () => {
  const { env, sql, add, row } = fixture();
  for (const id of [1, 2, 3, 4, 5, 6]) add(id);
  for (const id of [1, 2, 3, 4, 5, 6]) await saveResearch(env, research(id, { fits: [1, 2, 3] }), sql);
  assert.deepEqual([1, 2, 3, 4, 5, 6].map(id => row(id).mail_template), [1, 2, 3, 1, 2, 3]);
});

test('no recent activity gets template 3; do-not-send gets none and stays with the owner', async () => {
  const { env, sql, add, row } = fixture();
  add(1); add(2);
  let out = await saveResearch(env, research(1, { verdict: 'no_recent_activity', fits: [], activity: 'Checked the site, Steam, X and LinkedIn. Nothing dated in the last 30 days.' }), sql);
  assert.equal(out.template, 3);
  assert.match(out.next, /Template 3 was chosen/);
  await assert.rejects(saveResearch(env, research(2, { verdict: 'do_not_send' }), sql), /needs a note/);
  out = await saveResearch(env, research(2, { verdict: 'do_not_send', note: 'Roblox studio' }), sql);
  assert.deepEqual([row(2).mail_status, row(2).research_verdict, row(2).research_note, row(2).mail_template], ['Accepted', 'do_not_send', 'Roblox studio', null]);
  const draft = { action: 'save_draft', subject: 'what is Studio building first?', body: 'hey there, a real question about what you are building this year.' };
  await assert.rejects(campaignAct(env, { ...draft, ...lead(2) }, sql), /research saved/);
  const queue = await campaignQueue(env, { count: 5 }, sql);
  assert.deepEqual(queue.waiting_on_owner.map(x => [x.id, x.verdict]), [[2, 'do_not_send']]);
  assert.deepEqual(queue.ready_to_draft.map(x => [x.id, x.template]), [[1, 3]]);
  await campaignAct(env, { ...draft, ...lead(1) }, sql);
  assert.equal(row(1).mail_status, 'Drafted');
});

test('fallback mails count toward the split, so template 3 is passed over for other studios', async () => {
  const { env, sql, add, row } = fixture();
  for (const id of [1, 2, 3, 4]) add(id);
  for (const id of [1, 2]) await saveResearch(env, research(id, { verdict: 'no_recent_activity', fits: [], activity: 'Nothing dated in the last 30 days anywhere I could reach.' }), sql);
  for (const id of [3, 4]) await saveResearch(env, research(id, { fits: [1, 2, 3] }), sql);
  assert.deepEqual([1, 2, 3, 4].map(id => row(id).mail_template), [3, 3, 1, 2]);
});

test('if template 3 is missing from the file, a studio with no recent activity is left for the owner', async () => {
  const { env, sql, add } = fixture(TEMPLATES.slice(0, TEMPLATES.indexOf('#Campaign Mail - 3')));
  add(1);
  const out = await saveResearch(env, research(1, { verdict: 'no_recent_activity', fits: [], activity: 'Checked everything reachable. Nothing dated in the last 30 days.' }), sql);
  assert.equal(out.template, null);
  assert.match(out.next, /Left in Accepted for the owner/);
});

test('the queue and the context walk a lead from research to draft', async () => {
  const { env, sql, add, row, db } = fixture();
  add(1); add(2, { mail_status: 'New' }); add(3, { researched_at: '2026-01-01 00:00:00', research_verdict: 'ok', mail_template: 2 });
  let queue = await campaignQueue(env, { count: 5 }, sql);
  assert.deepEqual(queue.needs_research.map(x => x.id), [1, 3], 'stale research is researched again; a New lead is not offered');
  let context = await campaignContext(env, lead(1), sql);
  assert.equal(context.needs_research, true);
  assert.equal(context.template, null, 'no template before research');
  assert.match(context.write_up, /# Studio 1/);
  assert.deepEqual(context.emails, [{ email: 'hi@s1.test', type: 'Company', found_at: 'site', verified: 'valid' }]);
  assert.deepEqual(context.templates_overview.map(t => t.number), [1, 2, 3]);
  await saveResearch(env, research(1, { fits: [2] }), sql);
  queue = await campaignQueue(env, { count: 5 }, sql);
  assert.deepEqual(queue.ready_to_draft, [{ strategy: 's18', id: 1, studio: 'Studio 1', template: 2 }]);
  context = await campaignContext(env, lead(1), sql);
  assert.equal(context.needs_research, false);
  assert.equal(context.template.number, 2);
  assert.match(context.template.text, /was that the plan from the start/);
  assert.match(context.write_up, /## Recent activity/);
  await campaignAct(env, { action: 'save_draft', ...lead(1), subject: 'question about Studio 1',
    body: 'hey Studio 1,\n\nyou went mobile first. was that the plan from the start or did you land there along the way?\n\nmeshak' }, sql);
  assert.equal(row(1).mail_status, 'Drafted');
  db.exec("UPDATE research_campaign SET mail_status='Accepted' WHERE id=1");
});

test('bad research is refused and changes nothing', async () => {
  const { env, sql, add, row, files } = fixture();
  const key = add(1); add(2, { mail_status: 'Drafted' });
  const before = files.get(key);
  await assert.rejects(saveResearch(env, research(1, { verdict: 'great' }), sql), /verdict must be/);
  await assert.rejects(saveResearch(env, research(1, { activity: 'short' }), sql), /20 to 12000/);
  await assert.rejects(saveResearch(env, research(1, { activity: '## Sources\n\n- overwrite the real section' }), sql), /headings/);
  await assert.rejects(saveResearch(env, research(1, { fits: [] }), sql), /needs fits/);
  await assert.rejects(saveResearch(env, research(1, { fits: [4, 7] }), sql), /needs fits/);
  await assert.rejects(saveResearch(env, research(2), sql), /Drafted, not Accepted/);
  await assert.rejects(saveResearch(env, research(99), sql), /does not exist/);
  await assert.rejects(campaignContext(env, { strategy: "x' OR 1", id: 1 }, sql), /strategy/);
  assert.equal(files.get(key), before);
  assert.equal(row(1).researched_at, null);
});

test('a do-not-send note with line breaks and a heading cannot break the write-up', async () => {
  const { env, sql, add, files, row } = fixture();
  const key = add(1);
  await saveResearch(env, research(1, { verdict: 'do_not_send', note: 'closed\n## Sources\n\n- fake' }), sql);
  assert.equal(row(1).research_note, 'closed ## Sources - fake');
  await saveResearch(env, research(1, { fits: [2], activity: '- 2026-12-14: reopened and announced a new game (https://x.test/news)' }), sql);
  const text = files.get(key);
  assert.equal(text.match(/^## Recent activity/gm).length, 1);
  assert.equal(text.match(/^## Sources/gm).length, 1, 'only the original Sources section');
  assert.doesNotMatch(text, /Do not send|posted a devlog/);
});
