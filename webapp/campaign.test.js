// Runs the real campaign SQL on SQLite.
import test from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { campaignLeads } from './test-helpers.js';
import { campaignMail, campaignAct, CAMPAIGN_FIELDS, CAMPAIGN_SCHEMA, CAMPAIGN_COLUMNS, CAMPAIGN_SCHEDULED_SQL } from './campaign.js';
import { autoSend } from './autosend.js';
import { ADDRESS_TEST_SCHEMAS, addressHistory } from './address-tests.js';

function fixture() {
  const db = new DatabaseSync(':memory:');
  db.exec(CAMPAIGN_SCHEMA);
  for (const [name, kind] of CAMPAIGN_COLUMNS) db.exec(`ALTER TABLE research_campaign ADD COLUMN ${name} ${kind}`);
  db.exec("CREATE TABLE mail_replies (reply_id TEXT PRIMARY KEY, appid INTEGER NOT NULL, direction TEXT NOT NULL DEFAULT 'in')");
  for (const schema of ADDRESS_TEST_SCHEMAS) db.exec(schema);
  const sql = async (_env, stmts) => stmts.map(([query, ...args]) => db.prepare(query).all(...args).map(row => Object.values(row)));
  const add = (id, extra = {}) => {
    db.prepare("INSERT INTO research_campaign (strategy, id, studio, best_email) VALUES ('strategy18', ?, ?, ?)").run(id, `Studio ${id}`, `hi@s${id}.test`);
    for (const [k, v] of Object.entries(extra)) db.prepare(`UPDATE research_campaign SET ${k}=? WHERE id=?`).run(v, id);
  };
  const status = id => db.prepare('SELECT mail_status FROM research_campaign WHERE id=?').get(id).mail_status;
  return { db, sql, add, status };
}
const lead = id => ({ strategy: 'strategy18', id });
const ok = async () => {};

test('leads come back as named fields, with the mail stage and whether the studio replied', async () => {
  const { sql, add, db } = fixture();
  add(7, { emails_found: 2, mail_status: 'Sent', direct_id: 31 });
  add(8);
  db.exec("INSERT INTO mail_replies (reply_id, appid, direction) VALUES ('a', -31, 'in'), ('b', -99, 'in')");
  const { leads } = await campaignLeads({}, sql);
  assert.deepEqual(Object.keys(leads[0]), [...CAMPAIGN_FIELDS, 'replied']);
  assert.deepEqual([leads[0].id, leads[0].emails_found, leads[0].mail_status, leads[0].replied], [7, 2, 'Sent', true]);
  assert.deepEqual([leads[1].mail_status, leads[1].replied, leads[1].website], ['New', false, null]);
});

test('accept moves New leads to Verifying and starts verification; studios already in the tracker are held', async () => {
  const { sql, add, status } = fixture();
  add(1); add(2, { tracker_match: 'Some Game (Sent)' }); add(3, { flags: 'Already in tracker; Check site before sending' }); add(4, { mail_status: 'Sent' });
  const started = [];
  const out = await campaignAct({}, { action: 'accept', leads: [1, 2, 3, 4].map(lead) }, sql, { dispatch: async w => started.push(w) });
  assert.deepEqual(out.moved, [lead(1)]);
  assert.deepEqual(out.failed.map(x => x.id), [2, 3, 4]);
  assert.deepEqual(started, ['verify']);
  assert.deepEqual([1, 2, 3, 4].map(status), ['Verifying', 'New', 'New', 'Sent']);
  await campaignAct({}, { action: 'accept', include_held: true, leads: [lead(2)] }, sql, { dispatch: ok });
  assert.equal(status(2), 'Verifying');
});

test('when verification cannot start, the accepted leads go back to New', async () => {
  const { sql, add, status } = fixture();
  add(1);
  await assert.rejects(campaignAct({}, { action: 'accept', leads: [lead(1)] }, sql, { dispatch: async () => { throw new Error('github 500'); } }),
    /nothing was accepted/);
  assert.equal(status(1), 'New');
});

test('a draft is saved only for an accepted lead with a verified address, then approved, unscheduled and sent back for redrafting', async () => {
  const { sql, add, status, db } = fixture();
  add(1, { mail_status: 'Accepted', to_email: 'hi@s1.test' }); add(2, { mail_status: 'New' });
  const early = { action: 'save_draft', subject: 'Hello there Studio 1', body: 'Hi there, I looked at what you are building and would like to help.' };
  await assert.rejects(campaignAct({}, { ...early, ...lead(1) }, sql), /research saved in the last 7 days/, 'no draft before research');
  db.exec("UPDATE research_campaign SET researched_at=datetime('now','-8 days'), research_verdict='ok', mail_template=2 WHERE id=1");
  await assert.rejects(campaignAct({}, { ...early, ...lead(1) }, sql), /research saved in the last 7 days/, 'stale research');
  db.exec("UPDATE research_campaign SET researched_at=datetime('now'), research_verdict='do_not_send' WHERE id=1");
  await assert.rejects(campaignAct({}, { ...early, ...lead(1) }, sql), /research saved in the last 7 days/, 'research said do not send');
  db.exec("UPDATE research_campaign SET research_verdict='ok' WHERE id=1");
  await assert.rejects(campaignAct({}, { ...early, ...lead(1), body: 'Hi <founder first name>, I looked at what you are building and want to help.' }, sql), /template slot/);
  const draft = { action: 'save_draft', subject: 'Programming help for Studio 1', body: 'Hi there, I looked at what you are building and would like to help.' };
  await campaignAct({}, { ...draft, ...lead(1) }, sql);
  assert.equal(status(1), 'Drafted');
  await assert.rejects(campaignAct({}, { ...draft, ...lead(2) }, sql), /Accepted or Drafted lead/);
  await assert.rejects(campaignAct({}, { ...draft, ...lead(1), subject: 'two\nlines' }, sql), /subject/);
  await assert.rejects(campaignAct({}, { ...draft, ...lead(1), body: 'short' }, sql), /body/);
  assert.equal(Number((await sql({}, [[CAMPAIGN_SCHEDULED_SQL]]))[0][0][0]), 0);
  await campaignAct({}, { action: 'approve', leads: [lead(1)] }, sql);
  assert.equal(Number((await sql({}, [[CAMPAIGN_SCHEDULED_SQL]]))[0][0][0]), 1);
  await campaignAct({}, { action: 'unschedule', leads: [lead(1)] }, sql);
  assert.equal(status(1), 'Drafted');
  await campaignAct({}, { action: 'redraft', leads: [lead(1)] }, sql);
  assert.equal(status(1), 'Accepted');
  assert.equal(db.prepare('SELECT to_email FROM research_campaign WHERE id=1').get().to_email, 'hi@s1.test');
});

test('a mail being sent or already sent cannot be rejected, approved again or restored', async () => {
  const { sql, add, status } = fixture();
  add(1, { mail_status: 'Sending' }); add(2, { mail_status: 'Sent' }); add(3, { mail_status: 'Scheduled' });
  for (const action of ['reject', 'approve', 'restore', 'unschedule', 'redraft', 'accept']) {
    const out = await campaignAct({}, { action, leads: [lead(1), lead(2)] }, sql, { dispatch: ok });
    assert.deepEqual(out.moved, [], action);
  }
  assert.deepEqual([1, 2].map(status), ['Sending', 'Sent']);
  await campaignAct({}, { action: 'reject', leads: [lead(3)] }, sql);
  assert.equal(status(3), 'Rejected');
  await campaignAct({}, { action: 'restore', leads: [lead(3)] }, sql);
  assert.equal(status(3), 'New');
});

test('bad requests are refused', async () => {
  const { sql } = fixture();
  await assert.rejects(campaignAct({}, { action: 'delete_everything', leads: [lead(1)] }, sql), /unknown campaign action/);
  await assert.rejects(campaignAct({}, { action: 'accept', leads: [] }, sql), /1 to 600/);
  await assert.rejects(campaignAct({}, { action: 'accept', leads: [{ strategy: "x'; DROP", id: 1 }] }, sql), /strategy/);
  await assert.rejects(campaignAct({}, { action: 'accept', leads: [{ strategy: 'strategy18', id: -4 }] }, sql), /positive id/);
});

test('a missing table is created with every column, then the read is repeated', async () => {
  const db = new DatabaseSync(':memory:');
  db.exec("CREATE TABLE mail_replies (reply_id TEXT PRIMARY KEY, appid INTEGER NOT NULL, direction TEXT NOT NULL DEFAULT 'in')");
  const sql = async (_env, stmts) => stmts.map(([query, ...args]) => db.prepare(query).all(...args).map(row => Object.values(row)));
  assert.deepEqual(await campaignLeads({}, sql), { campaigns: [], leads: [], tests: [], testsPaused: null });
});

test('automatic send starts a run when only campaign mails are approved', async () => {
  const { db, sql, add } = fixture();
  add(1, { mail_status: 'Scheduled' });
  db.exec(`CREATE TABLE scrape_tracker(appid INTEGER PRIMARY KEY, Mail_status TEXT, emails TEXT, Require_Socials INTEGER DEFAULT 0, Socials_Request_ID TEXT, Socials_Data TEXT DEFAULT '{}');
    CREATE TABLE sender_accounts(email TEXT PRIMARY KEY, daily_cap INTEGER, last_status TEXT);
    CREATE TABLE mail_send_log(id INTEGER PRIMARY KEY, appid INTEGER, sender TEXT, sent_at TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE mail_send_attempt(appid INTEGER PRIMARY KEY, sender TEXT);
    INSERT INTO sender_accounts VALUES ('a@x', 20, 'ok')`);
  const calls = [];
  const fetcher = async (url, init) => {
    calls.push([init?.method || 'GET', url]);
    return init?.method === 'POST' ? new Response(null, { status: 204 }) : new Response(JSON.stringify({ workflow_runs: [] }));
  };
  const env = { GH_REPO: 'o/r', GH_PAT: 't' };
  const now = Date.UTC(2026, 11, 16, 5, 10);
  assert.equal(await autoSend(env, sql, { now, fetcher }), 'started');
  assert.match(calls.at(-1)[1], /send\.yml\/dispatches$/);
  db.exec("UPDATE research_campaign SET mail_status='Sent'");
  assert.equal(await autoSend(env, sql, { now, fetcher }), 'nothing approved');
});

test('test mails come with the leads, a held mail is not sendable, and the history reads in order', async () => {
  const { db, sql, add } = fixture();
  add(1, { mail_status: 'Scheduled', to_email: 'Hi@s1.test' });
  add(2, { mail_status: 'Scheduled', to_email: 'hi@s2.test', cc_email: 'cc@s2.test' });
  add(3, { mail_status: 'Scheduled', to_email: 'hi@s3.test' });
  db.exec(`INSERT INTO address_tests(email, status, detail) VALUES ('hi@s1.test','waiting','still trying'),('cc@s2.test','blocked','spam'),('hi@s3.test','ok','');
    INSERT INTO address_test_state VALUES (1, datetime('now','+1 hour'), 'daily limit');
    INSERT INTO address_test_log(email, event, detail) VALUES ('hi@s1.test','sent',''),('hi@s1.test','read',''),('hi@s1.test','waiting','still trying')`);
  assert.equal((await sql({}, [[CAMPAIGN_SCHEDULED_SQL]]))[0][0][0], 1);
  const { tests, testsPaused } = await campaignLeads({}, sql);
  assert.deepEqual(tests.map(t => [t.email, t.status]).sort(), [['cc@s2.test', 'blocked'], ['hi@s1.test', 'waiting'], ['hi@s3.test', 'ok']]);
  assert.equal(testsPaused.reason, 'daily limit');
  assert.deepEqual((await addressHistory({}, sql, ' HI@s1.test ')).events.map(e => e.event), ['sent', 'waiting']);
});

test('reject keeps a reason (given, or what research said) and restore clears it', async () => {
  const { sql, add, db } = fixture();
  add(1); add(2, { mail_status: 'Accepted', research_verdict: 'do_not_send', research_note: 'Address belongs to another studio' });
  add(3, { mail_status: 'Accepted', research_verdict: 'do_not_send', research_note: 'Closed' }); add(4);
  const reason = id => db.prepare('SELECT reject_reason, mail_status FROM research_campaign WHERE id=?').get(id);
  await campaignAct({}, { action: 'reject', leads: [lead(1)], reason: '  too  big\n## heading ' }, sql);
  assert.deepEqual({ ...reason(1) }, { reject_reason: 'too big ## heading', mail_status: 'Rejected' });
  await campaignAct({}, { action: 'reject', leads: [lead(2)] }, sql);
  assert.equal(reason(2).reject_reason, 'Address belongs to another studio', 'the research reason is kept');
  await campaignAct({}, { action: 'reject', leads: [lead(3)], reason: 'my own reason' }, sql);
  assert.equal(reason(3).reject_reason, 'my own reason', 'a typed reason wins');
  await campaignAct({}, { action: 'reject', leads: [lead(4)] }, sql);
  assert.equal(reason(4).reject_reason, null);
  await assert.rejects(campaignAct({}, { action: 'reject', leads: [lead(4)], reason: 5 }, sql), /reason must be text/);
  const { leads } = await campaignLeads({}, sql);
  assert.equal(leads.find(l => l.id === 1).reject_reason, 'too big ## heading');
  await campaignAct({}, { action: 'restore', leads: [lead(1)] }, sql);
  assert.deepEqual({ ...reason(1) }, { reject_reason: null, mail_status: 'New' });
  // a reason on any other action is ignored and changes nothing
  await campaignAct({}, { action: 'accept', leads: [lead(1)], reason: 'x' }, sql, { dispatch: ok });
  assert.equal(reason(1).reject_reason, null);
});

test('mail_anyway puts a lead research advised against back in the flow, and nothing else', async () => {
  const { sql, add, status, db } = fixture();
  const no = { research_verdict: 'do_not_send', research_note: 'Closed', researched_at: '2026-12-01 10:00:00' };
  add(1, no); add(2, { ...no, mail_status: 'Accepted', to_email: 'hi@s2.test' }); add(3, { ...no, mail_status: 'Sent' }); add(4); add(5, { mail_status: 'Accepted', research_verdict: 'ok' });
  const verdict = id => db.prepare('SELECT research_verdict v, research_note n FROM research_campaign WHERE id=?').get(id);
  const act = dispatch => campaignAct({}, { action: 'mail_anyway', leads: [1, 2, 3, 4, 5].map(lead) }, sql, { dispatch });
  await assert.rejects(act(async () => { throw new Error('github 500'); }), /nothing was changed/);
  assert.deepEqual([1, 2].map(id => [status(id), verdict(id).n]), [['New', 'Closed'], ['Accepted', 'Closed']]);
  const started = [];
  const out = await act(async w => started.push(w));
  assert.deepEqual(started, ['verify']);
  assert.deepEqual([out.moved.map(x => x.id), out.failed.map(x => x.id)], [[1, 2], [3, 4, 5]]);
  assert.deepEqual([1, 2, 3, 4, 5].map(status), ['Verifying', 'Accepted', 'Sent', 'New', 'Accepted']);
  assert.deepEqual([1, 2, 3, 5].map(id => verdict(id).v), [null, null, 'do_not_send', 'ok']);
});

test('the list carries a mail text only while the mail waits to go out; the others are read one at a time', async () => {
  const { sql, add } = fixture();
  add(2, { mail_status: 'Sent', mail_body: 'Hey "Ann",\n\nsent\u2028 one' });
  add(1, { mail_status: 'Drafted', mail_body: 'Hey "Bo",\n\nwaiting \\ one', custom: '{"tier":"A","n":2}' });
  add(3, { mail_status: 'Scheduled', mail_body: 'next', custom: '[1]' });
  add(4, { custom: '{broken' });
  const { leads } = await campaignLeads({}, sql);
  assert.deepEqual(leads.map(l => [l.id, l.mail_body]), [[1, 'Hey "Bo",\n\nwaiting \\ one'], [2, null], [3, 'next'], [4, null]]);
  assert.deepEqual(leads.map(l => l.custom), [{ tier: 'A', n: 2 }, {}, {}, {}]);
  assert.deepEqual(await campaignMail({}, { strategy: 'strategy18', id: '2' }, sql), { mail_body: 'Hey "Ann",\n\nsent\u2028 one' });
  assert.deepEqual(await campaignMail({}, { strategy: 'strategy18', id: 99 }, sql), { mail_body: null });
  await assert.rejects(campaignMail({}, { strategy: null, id: 2 }, sql), /strategy/);
});
