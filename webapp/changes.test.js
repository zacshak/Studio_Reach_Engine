// The change numbers on real SQLite: every kind of write to a watched table moves its lists.
import test from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { changes, marksFor, WATCHED } from './changes.js';
import { campaignList, CAMPAIGN_BLOCK } from './campaign.js';
import { campaignLeads } from './test-helpers.js';

const BASE = `CREATE TABLE scrape_tracker (appid INTEGER PRIMARY KEY, Mail_status TEXT);
  CREATE TABLE mail_replies (reply_id TEXT PRIMARY KEY, appid INTEGER, direction TEXT);
  CREATE TABLE mail_send_log (id INTEGER PRIMARY KEY, appid INTEGER, sender TEXT);
  CREATE TABLE direct_outreach (id INTEGER PRIMARY KEY, studio TEXT);
  CREATE TABLE triage_criteria (id INTEGER PRIMARY KEY); CREATE TABLE sender_accounts (email TEXT PRIMARY KEY)`;
function fixture() {
  const db = new DatabaseSync(':memory:');
  db.exec(BASE);
  const calls = [];
  const run = async (_env, stmts) => { calls.push(stmts.length); return stmts.map(([q, ...args]) => db.prepare(q).all(...args).map(r => Object.values(r))); };
  return { db, run, calls };
}

test('the first look creates the numbers and the triggers, a later one only reads', async () => {
  const { db, run, calls } = fixture();
  assert.deepEqual(await changes({}, run), { games: 1, leads: 1, replies: 1, index: null });
  calls.length = 0;
  await changes({}, run);
  assert.deepEqual(calls, [1]);
  // a table that does not exist gets no trigger: one without its table would break every write
  assert.equal(db.prepare("SELECT count(*) n FROM sqlite_master WHERE type='trigger' AND tbl_name='mail_bounce_log'").get().n, 0);
  for (const [list, tables] of Object.entries(WATCHED)) for (const table of tables.filter(t => t !== 'mail_bounce_log'))
    assert.equal(db.prepare("SELECT count(*) n FROM sqlite_master WHERE type='trigger' AND name LIKE ?").get(`changed_${list}_${table}_%`).n, 3, `${list} ${table}`);
});

test('insert, update and delete move the lists the table belongs to, and no other', async () => {
  const { db, run } = fixture();
  let last = await changes({}, run);
  const moved = async statement => {
    db.exec(statement);
    const now = await changes({}, run), out = ['games', 'leads', 'replies'].filter(list => now[list] !== last[list]);
    last = now;
    return out.join();
  };
  for (const s of ["INSERT INTO scrape_tracker VALUES (1,'Pending')", "UPDATE scrape_tracker SET Mail_status='Sent'", 'DELETE FROM scrape_tracker'])
    assert.equal(await moved(s), 'games', s);
  assert.equal(await moved("INSERT INTO mail_replies VALUES ('<a>',1,'in')"), 'games,leads,replies');
  assert.equal(await moved("INSERT INTO research_campaign (strategy,id,studio) VALUES ('s1',1,'A')"), 'leads');
  assert.equal(await moved("UPDATE research_campaign SET studio='B' WHERE id=99"), '', 'a write that changes no row');
  assert.equal(await moved("INSERT INTO direct_outreach VALUES (1,'A')"), 'replies');
});

test('the triggers leave what a write reports untouched', async () => {
  const { db, run } = fixture();
  await changes({}, run);
  assert.equal(db.prepare("INSERT INTO scrape_tracker VALUES (1,'Pending'),(2,'Pending')").run().changes, 2);
  assert.deepEqual(db.prepare("UPDATE scrape_tracker SET Mail_status='Sent' WHERE appid=2 RETURNING appid").all().map(r => r.appid), [2]);
  assert.equal(Number(db.prepare("INSERT INTO direct_outreach (studio) VALUES ('x')").run().lastInsertRowid), 1);
});

test('a list still loads when the numbers cannot be read; the page is told so when it asks for them', async () => {
  const down = async () => { throw new Error('reads are blocked'); };
  const error = console.error; console.error = () => {};
  try { assert.equal(await marksFor({}, down), null); } finally { console.error = error; }
  await assert.rejects(changes({}, down), /reads are blocked/);
});

test('leads are read in blocks of rows: all of them, once each, whatever was deleted', async () => {
  const { db, run } = fixture();
  await campaignList({}, run);          // creates the table
  const add = db.prepare("INSERT INTO research_campaign (strategy,id,studio) VALUES (?,?,'A')");
  for (let i = 1; i <= CAMPAIGN_BLOCK * 2 + 3; i++) add.run(i % 2 ? 'strategy18' : 'strategy19', i);
  db.exec(`DELETE FROM research_campaign WHERE id BETWEEN 10 AND ${CAMPAIGN_BLOCK + 20}`);
  const first = JSON.parse(await campaignList({}, run));
  assert.equal(first.parts, 3);
  assert.deepEqual(first.campaigns.map(c => c.strategy).sort(), ['strategy18', 'strategy19']);
  const ids = (await campaignLeads({}, run)).leads.map(l => l.id).sort((a, b) => a - b);
  assert.deepEqual(ids, db.prepare('SELECT id FROM research_campaign ORDER BY id').all().map(r => r.id));
  const plan = db.prepare('EXPLAIN QUERY PLAN SELECT * FROM research_campaign c WHERE c.rowid > 0 AND c.rowid <= 500').all();
  assert.match(plan[0].detail, /SEARCH .*rowid>/);
});
