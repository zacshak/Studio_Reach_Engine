// Has anything changed since the page last loaded its lists?
//
// Turso bills every row a query scans, and an open page used to read both lists again every 30
// to 45 seconds: about 5 million rows an hour, which used up a month's allowance. Triggers now
// count every write to the tables behind each list, whoever makes it (this Worker, the mail
// jobs, an MCP tool). The page compares two numbers and reads a list only when its number moved.
import { ADDRESS_TEST_SCHEMAS } from './address-tests.js';
import { CAMPAIGN_SCHEMA } from './campaign.js';
import { CAMPAIGNS_SCHEMA } from './campaigns.js';
import { REVIEW_SCHEMA } from './reviews.js';

// list -> the tables it is made from
export const WATCHED = {
  games: ['scrape_tracker', 'mail_replies', 'reply_reviews', 'mail_bounce_log', 'mail_send_log', 'sender_accounts',
    'triage_criteria', 'address_tests', 'address_test_state'],
  replies: ['mail_replies', 'reply_reviews', 'direct_outreach'],
  leads: ['research_campaign', 'campaigns', 'mail_replies', 'address_tests', 'address_test_state'],
};

// Made here on first use, like everywhere else they are read. A function: the modules import each other.
const tables = () => [...ADDRESS_TEST_SCHEMAS, CAMPAIGN_SCHEMA, CAMPAIGNS_SCHEMA, REVIEW_SCHEMA];
const trigger = (list, table, event) => `CREATE TRIGGER IF NOT EXISTS changed_${list}_${table}_${event}
  AFTER ${event} ON ${table} BEGIN UPDATE change_marks SET n=n+1 WHERE list='${list}'; END`;
// `tables`: the ones that exist. A list whose table is created later only loses that trigger, and
// is still read again after 10 minutes.
export const changeSetup = tables => [
  'CREATE TABLE IF NOT EXISTS change_marks (list TEXT PRIMARY KEY, n INTEGER NOT NULL)',
  ...Object.keys(WATCHED).map(list => `INSERT OR IGNORE INTO change_marks (list, n) VALUES ('${list}', 1)`),
  ...Object.entries(WATCHED).flatMap(([list, watched]) =>
    watched.filter(table => tables.has(table)).flatMap(table => ['insert', 'update', 'delete'].map(event => trigger(list, table, event)))),
];
const MARKS_SQL = 'SELECT list, n FROM change_marks';

// {games, replies, leads, index}: a number per list and the version of the media index. Throws when the
// database cannot be read.
export async function changes(env, run) {
  const read = async () => (await run(env, [[MARKS_SQL]]))[0];
  const index = env.MEDIA?.head ? env.MEDIA.head('index.json').then(o => o?.etag ?? null, () => null) : null;
  let rows;
  try { rows = await read(); }
  catch (error) {
    if (!/no such table/i.test(String(error?.message || error))) throw error;
    // its own tables first, so that the list of tables below has them
    await run(env, tables().map(schema => [schema]));
    const [names] = await run(env, [["SELECT name FROM sqlite_master WHERE type='table'"]]);
    await run(env, changeSetup(new Set(names.map(([name]) => name))).map(statement => [statement]), true);
    rows = await read();
  }
  return { ...Object.fromEntries(rows.map(([list, n]) => [list, Number(n)])), index: await index };
}

// The same for a list that is about to be read: always before the read, so a write in between
// shows as a change next time. A list still loads when this fails; the page then goes by time.
export async function marksFor(env, run) {
  try { return await changes(env, run); }
  catch (error) {
    console.error(JSON.stringify({ event: 'change_marks_failed', message: String(error?.message || error).slice(0, 200) }));
    return null;
  }
}
