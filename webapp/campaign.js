// Campaign leads, shown in the Campaign view. One row per lead; `strategy` is the key of the
// campaign it belongs to (campaigns.js). A lead has a few fixed fields (studio = its name,
// what_they_make = what it is, website, the mail fields) and anything else a campaign wants
// to keep per lead goes in `custom` (a JSON object). The columns state, registered, platforms,
// steam_game, linkedin and founders belong to the first research campaign and stay for it.
// A lead's write-up, when it has one, is a markdown file in the media bucket (details_key).
import { CAMPAIGNS_SCHEMA, listCampaigns } from './campaigns.js';
import { ADDRESS_TEST_SCHEMAS, addressTests, onHold } from './address-tests.js';
import { readWithSchema, listPart } from './schema.js';
import { marksFor } from './changes.js';

export const CAMPAIGN_SCHEMA = `CREATE TABLE IF NOT EXISTS research_campaign (
  strategy TEXT NOT NULL, id INTEGER NOT NULL, studio TEXT NOT NULL, best_email TEXT, email_type TEXT,
  emails_found INTEGER, website TEXT, what_they_make TEXT, platforms TEXT, state TEXT, registered TEXT,
  registered_date TEXT, steam_game TEXT, linkedin TEXT, founders TEXT, status TEXT, flags TEXT,
  details_key TEXT, details_url TEXT, PRIMARY KEY (strategy, id))`;

// Columns added after the first import (Mail_Sender/campaign.py LEAD_COLUMNS adds the same ones).
export const CAMPAIGN_COLUMNS = [
  ['tracker_match', 'TEXT'], ['mail_status', "TEXT NOT NULL DEFAULT 'New'"], ['to_email', 'TEXT'], ['cc_email', 'TEXT'],
  ['email_issue', 'TEXT'], ['mail_subject', 'TEXT'], ['mail_body', 'TEXT'], ['sender', 'TEXT'], ['message_id', 'TEXT'],
  ['send_token', 'TEXT'], ['send_started_at', 'TEXT'], ['sent_at', 'TEXT'], ['direct_id', 'INTEGER'], ['status_at', 'TEXT'],
  // research before drafting (campaign-work.js): when, what it concluded, and the template chosen
  ['researched_at', 'TEXT'], ['research_verdict', 'TEXT'], ['research_note', 'TEXT'], ['template_fits', 'TEXT'], ['mail_template', 'INTEGER'],
  ['reject_reason', 'TEXT'],          // why the owner rejected the studio (shown in the Rejected view)
  ['custom', 'TEXT'],                 // JSON object: the campaign's own per-lead fields
];
// Every address found for a lead (Mail_Sender/campaign.py EMAIL_SCHEMA and EMAIL_COLUMNS).
export const EMAIL_SCHEMA = `CREATE TABLE IF NOT EXISTS research_campaign_email (
  strategy TEXT NOT NULL, id INTEGER NOT NULL, position INTEGER NOT NULL, email TEXT NOT NULL,
  email_type TEXT, found_at TEXT, PRIMARY KEY (strategy, id, email))`;
export const EMAIL_COLUMNS = [['verify_result', 'TEXT'], ['verify_reason', 'TEXT'], ['verified_at', 'TEXT']];
const TABLES = [['research_campaign', CAMPAIGN_SCHEMA, CAMPAIGN_COLUMNS],
  ['research_campaign_email', EMAIL_SCHEMA, EMAIL_COLUMNS], ['campaigns', CAMPAIGNS_SCHEMA, []]];

// Runs `work`; if it fails because a campaign table or column does not exist yet, creates what
// is missing and runs it once more. Nothing is written while the schema is already in place
// (Turso has one writer at a time, so a read must not carry schema statements; see schema.js).
export async function withCampaignSchema(env, run, work) {
  try { return await work(); }
  catch (error) {
    if (!/no such (table|column)/i.test(String(error?.message || error))) throw error;
    await run(env, TABLES.map(([, schema]) => [schema]));
    const have = await run(env, TABLES.map(([table]) => [`SELECT name FROM pragma_table_info('${table}')`]));
    const add = TABLES.flatMap(([table, , columns], i) => {
      const names = new Set(have[i].map(row => row[0]));
      return columns.filter(([name]) => !names.has(name)).map(([name, kind]) => [`ALTER TABLE ${table} ADD COLUMN ${name} ${kind}`]);
    });
    // one at a time: a column another request added in the meantime is not an error
    for (const statement of add) {
      try { await run(env, [statement]); }
      catch (failure) { if (!/duplicate column/i.test(String(failure?.message || failure))) throw failure; }
    }
    return work();
  }
}

export const CAMPAIGN_FIELDS = ['strategy', 'id', 'studio', 'best_email', 'email_type', 'emails_found', 'website',
  'what_they_make', 'platforms', 'state', 'registered', 'registered_date', 'steam_game', 'linkedin', 'founders',
  'status', 'flags', 'details_key', 'details_url', 'tracker_match', 'mail_status', 'to_email', 'cc_email',
  'email_issue', 'mail_subject', 'mail_body', 'sender', 'sent_at', 'direct_id', 'status_at', 'researched_at',
  'research_verdict', 'research_note', 'mail_template', 'reject_reason', 'custom'];
const NUMBERS = new Set(['id', 'emails_found', 'direct_id', 'mail_template']);

// replied: the studio answered the sent mail (the reply scan stores it under the key -direct_id)
// SQLite builds the rows as one JSON text and the Worker passes it on as it is: unpacking 36 values
// of 2,000 leads here ran it into its CPU limit (a 503). The page turns the rows into leads.
// The text of a mail is included only while it waits to go out; campaignMail reads the others.
const column = f => f === 'custom' ? "json(CASE WHEN json_valid(c.custom) THEN CASE WHEN json_type(c.custom)='object' THEN c.custom ELSE '{}' END ELSE '{}' END)"
  : f === 'mail_body' ? "CASE WHEN c.mail_status IN ('Drafted','Scheduled','Sending') THEN c.mail_body END"
  : NUMBERS.has(f) ? `CAST(c.${f} AS INTEGER)` : 'c.' + f;
export const CAMPAIGN_SQL = `SELECT json_group_array(json_array(${CAMPAIGN_FIELDS.map(column).join(', ')},
  EXISTS (SELECT 1 FROM mail_replies r WHERE c.direct_id IS NOT NULL AND r.appid = -c.direct_id AND r.direction <> 'out')))
  FROM research_campaign c WHERE c.rowid > ? AND c.rowid <= ?`;
// Each part is one block of rows, found by row number, so all parts together read the table once.
// (They were chosen by id % 6 before: every part then read the whole table.)
export const CAMPAIGN_BLOCK = 500;
const LAST_ROW_SQL = 'SELECT max(rowid) FROM research_campaign';
// The strategies in the table, by jumping from one to the next in the primary key (DISTINCT reads every row).
const STRATEGIES_SQL = `WITH RECURSIVE s(name) AS (SELECT min(strategy) FROM research_campaign
  UNION ALL SELECT (SELECT min(strategy) FROM research_campaign WHERE strategy > s.name) FROM s WHERE s.name IS NOT NULL)
  SELECT name FROM s WHERE name IS NOT NULL`;

export function parseCustom(text) {
  try {
    const value = text ? JSON.parse(text) : null;
    return value && typeof value === 'object' && !Array.isArray(value) ? value : {};
  } catch { return {}; }
}

// The answer of /api/campaign, as JSON text: {parts, fields, rows}, and in the first part also
// {campaigns, tests, testsPaused, marks}. Only the first part knows how many parts there are.
export async function campaignList(env, run, asked = 0) {
  const part = listPart(asked, 1000);
  const block = [CAMPAIGN_SQL, part * CAMPAIGN_BLOCK, (part + 1) * CAMPAIGN_BLOCK];
  const marks = part ? undefined : await marksFor(env, run);      // before the rows: see changes.js
  const [rows, last, strategies] = await withCampaignSchema(env, run, () =>
    run(env, part ? [block] : [block, [LAST_ROW_SQL], [STRATEGIES_SQL]]));
  const [campaigns, checks] = part ? [] : await Promise.all([
    listCampaigns(env, run, strategies.map(row => row[0])), addressTests(env, run)]);
  const parts = part ? undefined : Math.max(1, Math.ceil(Number(last[0]?.[0] || 0) / CAMPAIGN_BLOCK));
  const head = JSON.stringify({ parts, campaigns, ...checks, marks, fields: [...CAMPAIGN_FIELDS, 'replied'] });
  return `${head.slice(0, -1)},"rows":${rows[0]?.[0] || '[]'}}`;
}

// The mail text of one lead.
export async function campaignMail(env, lead, run) {
  const [[strategy, id]] = leadKeys({ leads: [lead] });
  const [rows] = await run(env, [['SELECT mail_body FROM research_campaign WHERE strategy=? AND id=?', strategy, id]]);
  return { mail_body: rows[0]?.[0] ?? null };
}

// ---- actions: each moves leads from the states it allows, and reports the ones it could not move ----
export class CampaignRefused extends Error { constructor(message) { super(message); this.refused = true; } }

function leadKeys(body) {
  const leads = body?.leads;
  if (!Array.isArray(leads) || !leads.length || leads.length > 600) throw new CampaignRefused('leads must list 1 to 600 studios');
  return leads.map(lead => {
    const id = Number(lead?.id);
    if (typeof lead?.strategy !== 'string' || !/^[a-z0-9_-]{1,40}$/i.test(lead.strategy) || !Number.isSafeInteger(id) || id <= 0)
      throw new CampaignRefused('each lead needs a strategy and a positive id');
    return [lead.strategy, id];
  });
}

// action -> [states it may start from, state it moves to]
const MOVES = {
  accept: [['New'], 'Verifying'],
  approve: [['Drafted'], 'Scheduled'],
  unschedule: [['Scheduled'], 'Drafted'],
  redraft: [['Drafted', 'Scheduled'], 'Accepted'],
  reject: [['New', 'Verifying', 'Accepted', 'Drafted', 'Scheduled'], 'Rejected'],
  restore: [['Rejected', 'Accepted', 'Drafted'], 'New'],
};
const HELD = "(tracker_match IS NOT NULL OR coalesce(flags,'') LIKE '%Already in tracker%')";

export async function campaignAct(env, body, run, { dispatch } = {}) {
  const action = body?.action;
  if (action === 'save_draft') return saveDraft(env, body, run);
  if (action === 'mail_anyway') return mailAnyway(env, body, run, dispatch);
  const move = MOVES[action];
  if (!move) throw new CampaignRefused(`unknown campaign action ${action}`);
  const keys = leadKeys(body);
  const [from, to] = move;
  const marks = from.map(() => '?').join(',');
  // A studio already in the Steam tracker is only accepted when the request says so.
  const guard = action === 'accept' && body.include_held !== true ? ` AND NOT ${HELD}` : '';
  const clear = to === 'New' || to === 'Rejected' ? ', to_email=NULL, cc_email=NULL' : '';
  // Reject keeps a reason: the one given, else what research said when it advised against sending.
  // Restore drops it.
  let reason = null;
  if (action === 'reject' && body.reason != null) {
    if (typeof body.reason !== 'string') throw new CampaignRefused('reason must be text');
    reason = body.reason.replace(/\s+/g, ' ').trim().slice(0, 200) || null;
  }
  const note = action === 'reject'
    ? ", reject_reason=coalesce(?, CASE WHEN research_verdict='do_not_send' THEN research_note END)"
    : action === 'restore' ? ', reject_reason=NULL' : '';
  const results = await run(env, keys.map(([strategy, id]) => [
    `UPDATE research_campaign SET mail_status=?, status_at=CURRENT_TIMESTAMP${clear}${note}
     WHERE strategy=? AND id=? AND mail_status IN (${marks})${guard} RETURNING id`,
    to, ...(action === 'reject' ? [reason] : []), strategy, id, ...from]));
  const moved = [], failed = [];
  keys.forEach(([strategy, id], i) => (results[i].length ? moved : failed).push({ strategy, id }));
  if (action === 'accept' && moved.length) {
    try { await dispatch('verify'); }
    catch (error) {
      await run(env, moved.map(({ strategy, id }) => [
        "UPDATE research_campaign SET mail_status='New' WHERE strategy=? AND id=? AND mail_status='Verifying'", strategy, id]));
      throw new Error(`could not start email verification (${error.message}); nothing was accepted`);
    }
  }
  return { action, moved, failed };
}

// The owner overrules "not worth mailing": the lead goes on as if it had not been researched. A New
// lead is verified first, an Accepted one waits for research and a draft. The verdict is cleared
// only after verification has started, so a failed start leaves the lead and its reason as they were.
async function mailAnyway(env, body, run, dispatch) {
  const keys = leadKeys(body);
  const started = await run(env, keys.map(([strategy, id]) => [
    `UPDATE research_campaign SET mail_status='Verifying', status_at=CURRENT_TIMESTAMP
     WHERE strategy=? AND id=? AND mail_status='New' AND research_verdict='do_not_send' RETURNING id`, strategy, id]));
  const verifying = keys.filter((_, i) => started[i].length);
  if (verifying.length) {
    try { await dispatch('verify'); }
    catch (error) {
      await run(env, verifying.map(([strategy, id]) => [
        "UPDATE research_campaign SET mail_status='New' WHERE strategy=? AND id=? AND mail_status='Verifying'", strategy, id]));
      throw new Error(`could not start email verification (${error.message}); nothing was changed`);
    }
  }
  const cleared = await run(env, keys.map(([strategy, id]) => [
    `UPDATE research_campaign SET research_verdict=NULL, research_note=NULL, researched_at=NULL, status_at=CURRENT_TIMESTAMP
     WHERE strategy=? AND id=? AND mail_status IN ('Verifying','Accepted') AND research_verdict='do_not_send' RETURNING id`, strategy, id]));
  const moved = [], failed = [];
  keys.forEach(([strategy, id], i) => (cleared[i].length ? moved : failed).push({ strategy, id }));
  return { action: 'mail_anyway', moved, failed };
}

async function saveDraft(env, body, run) {
  const [[strategy, id]] = leadKeys({ leads: [body] });
  const subject = typeof body.subject === 'string' ? body.subject.trim() : '';
  const text = typeof body.body === 'string' ? body.body.trim() : '';
  if (!subject || subject.length > 200 || /[\r\n]/.test(subject)) throw new CampaignRefused('subject must be one line of 1 to 200 characters');
  if (text.length < 40 || text.length > 6000) throw new CampaignRefused('body must be 40 to 6000 characters');
  if (/[<>]/.test(subject + text)) throw new CampaignRefused('the mail still has a template slot or angle bracket in it');
  const [rows] = await run(env, [[
    `UPDATE research_campaign SET mail_subject=?, mail_body=?, mail_status='Drafted', status_at=CURRENT_TIMESTAMP
     WHERE strategy=? AND id=? AND mail_status IN ('Accepted','Drafted') AND to_email IS NOT NULL
     AND research_verdict IN ('ok','no_recent_activity') AND mail_template IS NOT NULL
     AND researched_at >= datetime('now','-7 days') RETURNING id`,
    subject, text, strategy, id]]);
  if (!rows.length) throw new CampaignRefused('a draft needs an Accepted or Drafted lead with a verified address and research saved in the last 7 days that chose a template');
  return { action: 'save_draft', moved: [{ strategy, id }], failed: [] };
}

// Approved campaign mails waiting to be sent (the automatic send starts a run for them too).
// A paused campaign's mails wait, and so do mails on hold for a test mail, so they do not count.
// The first form is for a database that has no campaigns table yet.
export const CAMPAIGN_SCHEDULED_SQL = `SELECT count(*) FROM research_campaign c WHERE mail_status='Scheduled'
  AND NOT ${onHold('c.to_email')} AND NOT ${onHold('c.cc_email')}`;
export const CAMPAIGN_SENDABLE_SQL = `${CAMPAIGN_SCHEDULED_SQL}
  AND strategy NOT IN (SELECT strategy FROM campaigns WHERE status <> 'Active')`;
export async function campaignScheduled(env, run) {
  const count = async statement => Number((await readWithSchema(env, run, ADDRESS_TEST_SCHEMAS, [[statement]]))[0][0][0]) || 0;
  try { return await count(CAMPAIGN_SENDABLE_SQL); }
  catch (error) {
    if (!/no such table: campaigns/i.test(String(error?.message || error))) throw error;
    return count(CAMPAIGN_SCHEDULED_SQL);
  }
}
