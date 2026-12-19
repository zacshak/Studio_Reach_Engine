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
import { CampaignRefused, parseCustom } from './campaign.js';
import { getCampaign, listCampaigns, parseTemplates, LEGACY_TEMPLATES_KEY } from './campaigns.js';

export { parseTemplates };
export const TEMPLATES_KEY = LEGACY_TEMPLATES_KEY;
export const RESEARCH_FRESH_DAYS = 7;       // a draft needs research no older than this
export const TEMPLATE_CEILING = 0.4;        // no context template above this share of drafts
export const FALLBACK_TEMPLATE = 3;         // first research campaigns: a studio with no recent activity gets the "nothing announced yet" mail (campaigns.js LEGACY_CONFIG.fallback_template)
const CONTEXT_TEMPLATES = [1, 2, 3];
const SECTION = '## Recent activity';
const FRESH = `researched_at >= datetime('now','-${RESEARCH_FRESH_DAYS} days')`;

async function templates(env, campaign) {
  const object = await env.MEDIA.get(campaign.templates_key);
  const list = object ? parseTemplates(await object.text()) : [];
  if (!list.length) throw new Error(`The mail templates of campaign ${campaign.name} are unavailable.`);
  return list;
}

// The templates research may choose between: 1 to 3 for the first research campaigns, every
// template in the file for the others.
const allowed = (campaign, all) => (campaign.config.legacy ? CONTEXT_TEMPLATES : all.map(t => t.n));

// The template for a researched studio: of the ones it fits, the one used least so far.
// A template already above the ceiling is passed over while another one fits.
export function pickTemplate(fits, counts, choices = CONTEXT_TEMPLATES) {
  const order = [...new Set(fits)].filter(n => choices.includes(n))
    .sort((a, b) => (counts[a] || 0) - (counts[b] || 0) || a - b);
  if (!order.length) return null;
  const total = choices.reduce((sum, n) => sum + (counts[n] || 0), 0);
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
  template_fits, mail_template, ${FRESH}, email_issue, custom FROM research_campaign WHERE strategy=? AND id=?`;

async function lead(env, run, strategy, id) {
  const [[row]] = await run(env, [[LEAD_SQL, strategy, id]]);
  if (!row) throw new CampaignRefused('that campaign lead does not exist');
  const [studio, mail_status, to_email, cc_email, website, what_they_make, platforms, state, registered, steam_game,
    linkedin, founders, status, flags, details_key, researched_at, research_verdict, research_note, fits, mail_template,
    fresh, email_issue, custom] = row;
  return { strategy, id, studio, mail_status, to_email, cc_email, website, what_they_make, platforms, state, registered,
    steam_game, linkedin, founders, status, flags, details_key, researched_at, research_verdict, research_note,
    template_fits: fits ? JSON.parse(fits) : [], mail_template: mail_template == null ? null : Number(mail_template),
    research_fresh: Number(fresh) === 1, email_issue, custom: parseCustom(custom) };
}

async function campaignFor(env, run, strategy) {
  const campaign = await getCampaign(env, run, strategy);
  if (!campaign) throw new CampaignRefused('that campaign does not exist');
  return campaign;
}

// What is known about a lead that has no write-up file: its fields, as markdown.
export function leadSummary(item, campaign) {
  const rows = [['Website', item.website], ...campaign.config.fields.map(f => [f.label, item[f.key] ?? item.custom?.[f.key]]),
    ...Object.entries(item.custom || {}).filter(([key]) => !campaign.config.fields.some(f => f.key === key))];
  const lines = rows.filter(([, value]) => value != null && String(value).trim() !== '')
    .map(([label, value]) => `- **${label}:** ${String(value).replace(/\s+/g, ' ').trim()}`);
  return `# ${item.studio}\n\n${item.what_they_make ? `${item.what_they_make}\n\n` : ''}${lines.join('\n')}`.trimEnd();
}

// The procedure for a campaign that is not one of the first research batches of game studios.
export const GENERIC_PROCEDURE = `For each Accepted lead of this campaign:
1. get_campaign_context. Read the lead's fields, the whole write-up and the campaign brief. The brief says who these leads are and what the mail is for; follow it.
2. If needs_research is true, research the lead now. Look everywhere you can reach (its website and blog, social profiles, news, job posts). Find what it did in the LAST 30 DAYS and anything that sharpens the picture.
3. save_campaign_research with: activity (markdown bullets, each with its date and a source link; say plainly when you found nothing), verdict, fits and note.
   verdict "ok": there is enough solid, specific material to write the mail.
   verdict "no_recent_activity": nothing from the last 30 days and nothing specific to open with.
   verdict "do_not_send": mailing this lead would be wrong (closed, not what the campaign is for, or the brief rules it out). Put the reason in note. Never reject the lead yourself.
   fits: every template number the lead honestly qualifies for (templates_overview says when each one fits).
4. The reply names the template chosen. Call get_campaign_context again and write the mail from that template: keep its fixed wording, fill each <...> slot from facts in the write-up, nothing invented. No angle brackets may remain.
5. save_campaign_draft with the subject and body. The lead moves to Drafted for the owner to review. Nothing is sent.
Skip a lead (leave it Accepted) when you cannot fill a slot honestly, and say why in your report.`;
const procedureFor = campaign => (campaign.config.legacy ? PROCEDURE : GENERIC_PROCEDURE)
  + (campaign.brief ? `\n\nCampaign brief from the owner (follow it):\n${campaign.brief}` : '');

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
  // Each campaign has its own procedure and brief. With only the first research batches queued
  // the studio procedure is returned as before; otherwise the lead's own context carries it.
  const campaigns = await listCampaigns(env, run, rows.map(row => row[0]));
  const queued = campaigns.filter(c => rows.some(row => row[0] === c.strategy));
  const procedure = queued.every(c => c.config.legacy) ? PROCEDURE
    : `These leads belong to different campaigns. For each lead, follow the procedure and the campaign brief that get_campaign_context returns for it. In general:\n${GENERIC_PROCEDURE}`;
  return { needs_research: needs_research.slice(0, count), ready_to_draft: ready_to_draft.slice(0, count),
    waiting_on_owner, totals: { needs_research: needs_research.length, ready_to_draft: ready_to_draft.length },
    campaigns: queued.map(c => ({ strategy: c.strategy, name: c.name })), procedure };
}

export async function campaignContext(env, body, run) {
  const [strategy, id] = key(body);
  const item = await lead(env, run, strategy, id);
  const campaign = await campaignFor(env, run, strategy);
  const [emails] = await run(env, [[
    'SELECT email, email_type, found_at, verify_result FROM research_campaign_email WHERE strategy=? AND id=? ORDER BY position', strategy, id]]);
  const object = item.details_key ? await env.MEDIA.get(item.details_key) : null;
  const all = await templates(env, campaign);
  const chosen = item.research_fresh && item.mail_template != null ? all.find(t => t.n === item.mail_template) : null;
  return {
    ...item,
    campaign: { strategy: campaign.strategy, name: campaign.name, description: campaign.description, brief: campaign.brief },
    emails: emails.map(([email, type, found_at, result]) => ({ email, type, found_at, verified: result })),
    write_up: object ? await object.text() : item.details_key ? null : leadSummary(item, campaign),
    needs_research: item.mail_status === 'Accepted' && !(item.research_fresh && item.research_verdict),
    template: chosen ? { number: chosen.n, when: chosen.note, text: chosen.text } : null,
    templates_overview: all.filter(t => allowed(campaign, all).includes(t.n)).map(t => ({ number: t.n, when: t.note })),
    procedure: procedureFor(campaign),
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
  const item = await lead(env, run, strategy, id);
  const campaign = await campaignFor(env, run, strategy);
  const all = await templates(env, campaign);
  const choices = allowed(campaign, all);
  const fits = [...new Set(Array.isArray(body.fits) ? body.fits.map(Number) : [])].filter(n => choices.includes(n)).sort((a, b) => a - b);
  if (verdict === 'ok' && !fits.length) throw new CampaignRefused(`verdict ok needs fits: the template numbers (${choices.join(', ')}) the lead qualifies for`);
  if (item.mail_status !== 'Accepted') throw new CampaignRefused(`the lead is ${item.mail_status}, not Accepted`);

  let template = null;
  const fallback = campaign.config.fallback_template;
  if (verdict === 'ok') {
    // balanced within the campaign: its templates are its own
    const [used] = await run(env, [[
      `SELECT mail_template, count(*) FROM research_campaign WHERE mail_template IS NOT NULL
       AND strategy=? AND id<>? GROUP BY 1`, strategy, id]]);
    const counts = Object.fromEntries(used.map(([n, c]) => [Number(n), Number(c)]));
    template = pickTemplate(fits.filter(n => all.some(t => t.n === n)), counts, choices);
    if (template == null) throw new Error('None of the fitting templates exists in the templates file.');
  } else if (verdict === 'no_recent_activity' && fallback != null && all.some(t => t.n === fallback)) template = fallback;

  // The write-up keeps its original research; only the dated activity section is replaced.
  // A lead that came without a write-up gets one now, started from its fields.
  const details_key = item.details_key || `campaign/${strategy}/${id}.md`;
  const object = await env.MEDIA.get(details_key);
  if (!object && item.details_key) throw new Error('The write-up file is missing from storage.');
  const original = (object ? await object.text() : leadSummary(item, campaign)).replace(new RegExp(`\\n*${SECTION} \\(checked [^)]*\\)\\n[\\s\\S]*?(?=\\n## |$)`), '').trimEnd();
  const today = new Date().toISOString().slice(0, 10);
  const section = `${SECTION} (checked ${today})\n\n${verdict === 'do_not_send' ? `**Do not send:** ${note}\n\n`
    : verdict === 'no_recent_activity' ? '**Nothing found from the last 30 days.**\n\n' : ''}${activity}`;
  await env.MEDIA.put(details_key, `${original}\n\n${section}\n`, { httpMetadata: { contentType: 'text/plain; charset=utf-8' } });

  const [rows] = await run(env, [[
    `UPDATE research_campaign SET researched_at=CURRENT_TIMESTAMP, research_verdict=?, research_note=?, template_fits=?, mail_template=?,
       details_key=? WHERE strategy=? AND id=? AND mail_status='Accepted' RETURNING id`,
    verdict, note || null, JSON.stringify(fits), template, details_key, strategy, id]]);
  if (!rows.length) throw new CampaignRefused('the lead changed state while the research was being saved');
  return { strategy, id, verdict, template,
    next: verdict === 'do_not_send' ? 'Left in Accepted for the owner to decide. Do not draft it.'
      : template == null ? 'This campaign has no template for a lead with no recent activity (or it is missing from the templates file). Left in Accepted for the owner.'
      : `Template ${template} was chosen. Call get_campaign_context, then save_campaign_draft.` };
}
