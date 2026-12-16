// Research and drafting for campaign leads, driven by an agent through the MCP tools.
//
// An Accepted lead is researched first (what the studio did in the last 30 days), the
// findings are appended to its write-up in R2, and a mail template is chosen for it from
// what the research found. Only then can a draft be saved. Nothing here sends mail.
//
//   POST /api/campaign/queue          {count}                -> leads to research / ready to draft
//   POST /api/campaign/context        {strategy, id}         -> lead, write-up, chosen template
//   POST /api/campaign/research/save  {strategy, id, verdict, activity, fits, note}
//   (the draft itself is saved with /api/campaign/act save_draft, see campaign.js)
import { CampaignRefused } from './campaign.js';

export const TEMPLATES_KEY = 'campaign_mails.txt';
export const RESEARCH_FRESH_DAYS = 7;       // a draft needs research no older than this
export const TEMPLATE_CEILING = 0.4;        // no context template above this share of drafts
export const FALLBACK_TEMPLATE = 3;         // a studio with no recent activity gets the "nothing announced yet" mail
const CONTEXT_TEMPLATES = [1, 2, 3];
const SECTION = '## Recent activity';
const FRESH = `researched_at >= datetime('now','-${RESEARCH_FRESH_DAYS} days')`;

// [{n, note, text}] from the '#Campaign Mail - N   (when it fits)' headers.
export function parseTemplates(raw) {
  const parts = String(raw || '').split(/^#Campaign Mail\s*-\s*(\d+)[ \t]*(?:\(([^)\n]*)\))?[ \t]*$/m);
  const out = [];
  for (let i = 1; i < parts.length; i += 3) {
    const text = parts[i + 2].replace(/\n-{20,}\s*$/, '').trim();
    if (text) out.push({ n: Number(parts[i]), note: (parts[i + 1] || '').trim(), text });
  }
  return out;
}

async function templates(env) {
  const object = await env.MEDIA.get(TEMPLATES_KEY);
  const list = object ? parseTemplates(await object.text()) : [];
  if (!list.length) throw new Error('Campaign mail templates are unavailable.');
  return list;
}

// The template for a researched studio: of the ones it fits, the one used least so far.
// A template already above the ceiling is passed over while another one fits.
export function pickTemplate(fits, counts) {
  const order = [...new Set(fits)].filter(n => CONTEXT_TEMPLATES.includes(n))
    .sort((a, b) => (counts[a] || 0) - (counts[b] || 0) || a - b);
  if (!order.length) return null;
  const total = CONTEXT_TEMPLATES.reduce((sum, n) => sum + (counts[n] || 0), 0);
  return order.find(n => total < 10 || ((counts[n] || 0) + 1) / (total + 1) <= TEMPLATE_CEILING) ?? order[0];
}

function key(body) {
  const id = Number(body?.id);
  if (typeof body?.strategy !== 'string' || !/^[a-z0-9_-]{1,40}$/i.test(body.strategy) || !Number.isSafeInteger(id) || id <= 0)
    throw new CampaignRefused('strategy and a positive id are required');
  return [body.strategy, id];
}

const LEAD_SQL = `SELECT studio, mail_status, to_email, cc_email, website, what_they_make, platforms, state, registered,
  steam_game, linkedin, founders, status, flags, details_key, researched_at, research_verdict, research_note,
  template_fits, mail_template, ${FRESH}, email_issue FROM research_campaign WHERE strategy=? AND id=?`;

async function lead(env, run, strategy, id) {
  const [[row]] = await run(env, [[LEAD_SQL, strategy, id]]);
  if (!row) throw new CampaignRefused('that campaign lead does not exist');
  const [studio, mail_status, to_email, cc_email, website, what_they_make, platforms, state, registered, steam_game,
    linkedin, founders, status, flags, details_key, researched_at, research_verdict, research_note, fits, mail_template,
    fresh, email_issue] = row;
  return { strategy, id, studio, mail_status, to_email, cc_email, website, what_they_make, platforms, state, registered,
    steam_game, linkedin, founders, status, flags, details_key, researched_at, research_verdict, research_note,
    template_fits: fits ? JSON.parse(fits) : [], mail_template: mail_template == null ? null : Number(mail_template),
    research_fresh: Number(fresh) === 1, email_issue };
}

export const PROCEDURE = `Campaign leads are studios found by research, not Steam games. For each Accepted lead:
1. get_campaign_context. Read the whole write-up.
2. If needs_research is true, research the studio now. Look everywhere you can reach: its website and blog, Steam page and news, X, LinkedIn, YouTube, itch.io devlogs, Discord invites, job posts, press. Find what it did in the LAST 30 DAYS and anything that sharpens the picture (team size, who the people are, what they are building, dates).
3. save_campaign_research with: activity (markdown bullets, each with its date and a source link; say plainly when you found nothing), verdict, fits and note.
   verdict "ok": there is recent activity or enough solid research to write a specific mail.
   verdict "no_recent_activity": nothing from the last 30 days and nothing specific to open with. The studio then gets template 3.
   verdict "do_not_send": the studio is closed, is a Roblox studio, is run by students, is not a game studio, or mailing it would be wrong. Put the reason in note. Never reject the lead yourself.
   fits: every template number the studio honestly qualifies for (1 named game or project and a small team, 2 a specific studio decision to ask about, 3 nothing announced yet).
4. The reply names the template chosen for the studio. Call get_campaign_context again and write the mail from that template: keep its fixed wording, fill each <...> slot from facts in the write-up, nothing invented. Ask a technical question only when the write-up shows the recipient is a programmer. For a one-person studio, a line offering to send something "to you or someone on your team" becomes "want me to send it over?". No angle brackets may remain.
5. save_campaign_draft with the subject and body. The lead moves to Drafted for the owner to review. Nothing is sent.
Skip a lead (leave it Accepted) when you cannot fill a slot honestly, and say why in your report.`;

export async function campaignQueue(env, body, run) {
  const count = Math.min(Math.max(Number(body?.count) || 10, 1), 25);
  const [rows] = await run(env, [[
    `SELECT strategy, id, studio, research_verdict, mail_template, ${FRESH} FROM research_campaign
     WHERE mail_status='Accepted' AND to_email IS NOT NULL ORDER BY status_at, strategy, id`]]);
  const needs_research = [], ready_to_draft = [], waiting_on_owner = [];
  for (const [strategy, id, studio, verdict, template, fresh] of rows) {
    const item = { strategy, id: Number(id), studio };
    if (Number(fresh) !== 1 || !verdict) needs_research.push(item);
    else if (verdict === 'do_not_send' || template == null) waiting_on_owner.push({ ...item, verdict });
    else ready_to_draft.push({ ...item, template: Number(template) });
  }
  return { needs_research: needs_research.slice(0, count), ready_to_draft: ready_to_draft.slice(0, count),
    waiting_on_owner, totals: { needs_research: needs_research.length, ready_to_draft: ready_to_draft.length },
    procedure: PROCEDURE };
}

export async function campaignContext(env, body, run) {
  const [strategy, id] = key(body);
  const item = await lead(env, run, strategy, id);
  const [emails] = await run(env, [[
    'SELECT email, email_type, found_at, verify_result FROM research_campaign_email WHERE strategy=? AND id=? ORDER BY position', strategy, id]]);
  const object = item.details_key ? await env.MEDIA.get(item.details_key) : null;
  const all = await templates(env);
  const chosen = item.research_fresh && item.mail_template != null ? all.find(t => t.n === item.mail_template) : null;
  return {
    ...item,
    emails: emails.map(([email, type, found_at, result]) => ({ email, type, found_at, verified: result })),
    write_up: object ? await object.text() : null,
    needs_research: item.mail_status === 'Accepted' && !(item.research_fresh && item.research_verdict),
    template: chosen ? { number: chosen.n, when: chosen.note, text: chosen.text } : null,
    templates_overview: all.map(t => ({ number: t.n, when: t.note })),
    procedure: PROCEDURE,
  };
}

export async function saveResearch(env, body, run) {
  const [strategy, id] = key(body);
  const verdict = body.verdict;
  if (!['ok', 'no_recent_activity', 'do_not_send'].includes(verdict)) throw new CampaignRefused('verdict must be ok, no_recent_activity or do_not_send');
  const activity = typeof body.activity === 'string' ? body.activity.trim() : '';
  if (activity.length < 20 || activity.length > 12000) throw new CampaignRefused('activity must be 20 to 12000 characters of markdown');
  if (/^#{1,2}\s/m.test(activity)) throw new CampaignRefused('activity must not contain # or ## headings (use ### or bullets)');
  // one line: a note with a line break and a heading would break the section it is written into
  const note = typeof body.note === 'string' ? body.note.replace(/\s+/g, ' ').trim().slice(0, 300) : '';
  if (verdict === 'do_not_send' && !note) throw new CampaignRefused('do_not_send needs a note saying why');
  const fits = [...new Set(Array.isArray(body.fits) ? body.fits.map(Number) : [])].filter(n => CONTEXT_TEMPLATES.includes(n)).sort();
  if (verdict === 'ok' && !fits.length) throw new CampaignRefused('verdict ok needs fits: the template numbers (1, 2, 3) the studio qualifies for');
  const item = await lead(env, run, strategy, id);
  if (item.mail_status !== 'Accepted') throw new CampaignRefused(`the lead is ${item.mail_status}, not Accepted`);
  if (!item.details_key) throw new CampaignRefused('the lead has no write-up file');

  const all = await templates(env);
  let template = null;
  if (verdict === 'ok') {
    const [used] = await run(env, [[
      `SELECT mail_template, count(*) FROM research_campaign WHERE mail_template IS NOT NULL
       AND NOT (strategy=? AND id=?) GROUP BY 1`, strategy, id]]);
    const counts = Object.fromEntries(used.map(([n, c]) => [Number(n), Number(c)]));
    template = pickTemplate(fits.filter(n => all.some(t => t.n === n)), counts);
    if (template == null) throw new Error('None of the fitting templates exists in the templates file.');
  } else if (verdict === 'no_recent_activity' && all.some(t => t.n === FALLBACK_TEMPLATE)) template = FALLBACK_TEMPLATE;

  // The write-up keeps its original research; only the dated activity section is replaced.
  const object = await env.MEDIA.get(item.details_key);
  if (!object) throw new Error('The write-up file is missing from storage.');
  const original = (await object.text()).replace(new RegExp(`\\n*${SECTION} \\(checked [^)]*\\)\\n[\\s\\S]*?(?=\\n## |$)`), '').trimEnd();
  const today = new Date().toISOString().slice(0, 10);
  const section = `${SECTION} (checked ${today})\n\n${verdict === 'do_not_send' ? `**Do not send:** ${note}\n\n`
    : verdict === 'no_recent_activity' ? '**Nothing found from the last 30 days.**\n\n' : ''}${activity}`;
  await env.MEDIA.put(item.details_key, `${original}\n\n${section}\n`, { httpMetadata: { contentType: 'text/plain; charset=utf-8' } });

  const [rows] = await run(env, [[
    `UPDATE research_campaign SET researched_at=CURRENT_TIMESTAMP, research_verdict=?, research_note=?, template_fits=?, mail_template=?
     WHERE strategy=? AND id=? AND mail_status='Accepted' RETURNING id`,
    verdict, note || null, JSON.stringify(fits), template, strategy, id]]);
  if (!rows.length) throw new CampaignRefused('the lead changed state while the research was being saved');
  return { strategy, id, verdict, template,
    next: verdict === 'do_not_send' ? 'Left in Accepted for the owner to decide. Do not draft it.'
      : template == null ? 'The template for a studio with no recent activity is missing from the templates file. Left in Accepted for the owner.'
      : `Template ${template} was chosen. Call get_campaign_context, then save_campaign_draft.` };
}
