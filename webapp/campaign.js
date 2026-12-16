// Research campaign leads (studios found by research, not Steam discovery), shown in the
// Campaign view. One row per studio; `strategy` names the research batch it came from.
// Each row's full write-up is a markdown file in the media bucket (details_key), also
// reachable at its public link (details_url).
import { readWithSchema } from './schema.js';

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
];
const SCHEMAS = [CAMPAIGN_SCHEMA.replace(/, PRIMARY KEY/, `, ${CAMPAIGN_COLUMNS.map(c => c.join(' ')).join(', ')}, PRIMARY KEY`)];

export const CAMPAIGN_FIELDS = ['strategy', 'id', 'studio', 'best_email', 'email_type', 'emails_found', 'website',
  'what_they_make', 'platforms', 'state', 'registered', 'registered_date', 'steam_game', 'linkedin', 'founders',
  'status', 'flags', 'details_key', 'details_url', 'tracker_match', 'mail_status', 'to_email', 'cc_email',
  'email_issue', 'mail_subject', 'mail_body', 'sender', 'sent_at', 'direct_id', 'status_at', 'researched_at',
  'research_verdict', 'research_note', 'mail_template', 'reject_reason'];
const NUMBERS = new Set(['id', 'emails_found', 'direct_id', 'mail_template']);

// replied: the studio answered the sent mail (the reply scan stores it under the key -direct_id)
export const CAMPAIGN_SQL = `SELECT ${CAMPAIGN_FIELDS.map(f => 'c.' + f).join(', ')},
  EXISTS (SELECT 1 FROM mail_replies r WHERE c.direct_id IS NOT NULL AND r.appid = -c.direct_id AND r.direction <> 'out')
  FROM research_campaign c ORDER BY c.strategy, c.id`;

export async function campaignList(env, run) {
  const [rows] = await readWithSchema(env, run, SCHEMAS, [[CAMPAIGN_SQL]]);
  return {
    leads: rows.map(row => ({
      ...Object.fromEntries(CAMPAIGN_FIELDS.map((k, i) =>
        [k, row[i] == null ? null : NUMBERS.has(k) ? Number(row[i]) : row[i]])),
      replied: Number(row[CAMPAIGN_FIELDS.length]) === 1,
    })),
  };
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
export const CAMPAIGN_SCHEDULED_SQL = "SELECT count(*) FROM research_campaign WHERE mail_status='Scheduled'";
