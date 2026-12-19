// Campaigns: the container a set of leads belongs to. A campaign has a name, a status, its own
// mail templates, a brief for the agent that researches and drafts, and a config that says what
// its leads look like (labels and the extra per-lead fields). Nothing here knows what kind of
// lead a campaign holds.
//
//   GET  /api/campaign                    -> { campaigns, leads }            (campaign.js)
//   POST /api/campaigns/save              {strategy?, name, description, status, brief, config}
//   POST /api/campaigns/import            {strategy, leads:[{name, emails, website, about, custom:{label: value}}]}
//   POST /api/campaigns/templates         {strategy}            -> the campaign's template file
//   POST /api/campaigns/templates/save    {strategy, text}
//
// This module must not import campaign.js (campaign.js imports it). Callers wrap the functions
// that write in withCampaignSchema, so a missing table or column is created on first use.

export const CAMPAIGNS_SCHEMA = `CREATE TABLE IF NOT EXISTS campaigns (
  strategy TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT, status TEXT NOT NULL DEFAULT 'Active',
  templates_key TEXT, brief TEXT, config TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT)`;

// Active: mails are sent. Paused: approved mails wait. Completed: finished, kept for the record
// (also not sent, and its leads are left out of the counts of work to do).
export const CAMPAIGN_STATUSES = ['Active', 'Paused', 'Completed'];
export const LEGACY_TEMPLATES_KEY = 'campaign_mails.txt';

// The first campaigns were research batches of game studios, imported before campaigns existed.
// A strategy with leads and no campaigns row is shown with this config, so it looks and behaves
// exactly as it did.
export const LEGACY_CONFIG = {
  legacy: true,
  labels: { name: 'Studio', about: 'What they make', noun: 'studios' },
  fields: [
    { key: 'state', label: 'State', show: true, filter: true },
    { key: 'registered_date', label: 'Registered', show: true },
    { key: 'status', label: 'Status', show: true, filter: true, pill: true },
    { key: 'email_type', label: 'Email type', filter: true },
    { key: 'platforms', label: 'Platforms' },
    { key: 'steam_game', label: 'Steam game' },
    { key: 'founders', label: 'Founders' },
    { key: 'linkedin', label: 'LinkedIn' },
  ],
  fallback_template: 3,
};
export const DEFAULT_CONFIG = { labels: { name: 'Name', about: 'About', noun: 'leads' }, fields: [], fallback_template: null };

// Lead columns a custom field may not be named after.
const RESERVED = new Set(['strategy', 'id', 'studio', 'name', 'about', 'best_email', 'email', 'emails', 'emails_found',
  'website', 'what_they_make', 'flags', 'details_key', 'details_url', 'tracker_match', 'mail_status', 'to_email',
  'cc_email', 'email_issue', 'mail_subject', 'mail_body', 'sender', 'message_id', 'send_token', 'send_started_at',
  'sent_at', 'direct_id', 'status_at', 'researched_at', 'research_verdict', 'research_note', 'template_fits',
  'mail_template', 'reject_reason', 'custom', 'replied', 'stage']);
const LEGACY_KEYS = new Set(LEGACY_CONFIG.fields.map(field => field.key).concat('registered'));

export class Refused extends Error { constructor(message) { super(message); this.refused = true; } }

const text = (value, max) => (typeof value === 'string' ? value.replace(/\r/g, '').trim().slice(0, max) : '');
const line = (value, max) => text(value, max).replace(/\s+/g, ' ');
const STRATEGY = /^[a-z0-9_-]{1,40}$/i;

// "strategy18" -> "Strategy 18" (Mail_Sender/campaign.py campaign_label does the same).
export function strategyLabel(strategy) {
  const value = String(strategy);
  const head = value.replace(/\d+$/, '');
  return head !== value && head ? `${head[0].toUpperCase()}${head.slice(1).toLowerCase()} ${value.slice(head.length)}` : value;
}

export function fieldKey(label) {
  let key = String(label || '').toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '').slice(0, 40);
  if (!key) return '';
  if (RESERVED.has(key) || LEGACY_KEYS.has(key)) key = `x_${key}`.slice(0, 40);
  return key;
}

// A config as stored: only known keys, sizes bounded. `legacy` cannot be set from outside.
export function cleanConfig(input, base = DEFAULT_CONFIG) {
  const source = input && typeof input === 'object' ? input : {};
  const labels = { ...base.labels };
  for (const key of ['name', 'about', 'noun']) {
    const value = line(source.labels?.[key], 40);
    if (value) labels[key] = value;
  }
  let fields = base.fields;
  if (Array.isArray(source.fields)) {
    const seen = new Set();
    fields = [];
    for (const field of source.fields.slice(0, 60)) {
      let key = typeof field?.key === 'string' && /^[a-z0-9_]{1,40}$/.test(field.key) ? field.key : '';
      // a name that is one of the lead's own columns is kept apart from it (x_state, not state)
      if (key && !(base.legacy && LEGACY_KEYS.has(key)) && (RESERVED.has(key) || LEGACY_KEYS.has(key))) key = `x_${key}`.slice(0, 40);
      if (!key || seen.has(key)) continue;
      seen.add(key);
      fields.push({ key, label: line(field.label, 60) || key, ...(field.show ? { show: true } : {}),
        ...(field.filter ? { filter: true } : {}), ...(field.pill ? { pill: true } : {}) });
    }
  }
  let fallback = base.fallback_template ?? null;
  if ('fallback_template' in source) {
    const n = source.fallback_template == null || source.fallback_template === '' ? null : Number(source.fallback_template);
    if (n != null && !(Number.isInteger(n) && n >= 1 && n <= 20)) throw new Refused('the fallback template must be a number from 1 to 20, or empty');
    fallback = n;
  }
  return { ...(base.legacy ? { legacy: true } : {}), labels, fields, fallback_template: fallback };
}

function parseConfig(raw, legacy) {
  let stored = null;
  try { stored = raw ? JSON.parse(raw) : null; } catch { stored = null; }
  const base = stored?.legacy || (legacy && !stored) ? LEGACY_CONFIG : DEFAULT_CONFIG;
  return stored ? cleanConfig(stored, base) : cleanConfig({}, base);
}

function shape(row, strategy) {
  if (!row) {   // leads exist, no campaigns row: an imported research batch
    return { strategy, name: strategyLabel(strategy), description: null, status: 'Active',
      templates_key: LEGACY_TEMPLATES_KEY, brief: null, config: cleanConfig({}, LEGACY_CONFIG), created_at: null, saved: false };
  }
  const [key, name, description, status, templates_key, brief, config, created_at] = row;
  const parsed = parseConfig(config, false);
  return { strategy: key, name, description: description || null, status: CAMPAIGN_STATUSES.includes(status) ? status : 'Paused',
    templates_key: templates_key || (parsed.legacy ? LEGACY_TEMPLATES_KEY : `campaign/${key}/templates.txt`),
    brief: brief || null, config: parsed, created_at: created_at || null, saved: true };
}

const ROW_SQL = 'SELECT strategy, name, description, status, templates_key, brief, config, created_at FROM campaigns';

// Every campaign: the saved ones, plus one for each strategy in `strategies` (the ones leads
// belong to) that has no row yet. A database with no campaigns table has only the latter.
export async function listCampaigns(env, run, strategies = []) {
  let rows = [];
  try { [rows] = await run(env, [[`${ROW_SQL} ORDER BY created_at, strategy`]]); }
  catch (error) { if (!/no such table/i.test(String(error?.message || error))) throw error; }
  const saved = new Map(rows.map(row => [row[0], shape(row)]));
  const unsaved = [...new Set(strategies)].filter(strategy => !saved.has(strategy)).sort();
  return [...unsaved.map(strategy => shape(null, strategy)), ...saved.values()];
}

// One campaign, or null. A strategy counts as a campaign when it has a row or has leads.
export async function getCampaign(env, run, strategy) {
  if (typeof strategy !== 'string' || !STRATEGY.test(strategy)) throw new Refused('a campaign key is required');
  let rows = [];
  try { [rows] = await run(env, [[`${ROW_SQL} WHERE strategy=?`, strategy]]); }
  catch (error) { if (!/no such table/i.test(String(error?.message || error))) throw error; }
  if (rows.length) return shape(rows[0]);
  const [leads] = await run(env, [['SELECT 1 FROM research_campaign WHERE strategy=? LIMIT 1', strategy]]);
  return leads.length ? shape(null, strategy) : null;
}

function slug(name) {
  return name.toLowerCase().normalize('NFKD').replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 32) || 'campaign';
}

// Creates a campaign (no strategy given) or changes one. Only the fields sent are changed.
export async function saveCampaign(env, body, run) {
  const has = key => body != null && Object.hasOwn(body, key);
  let current = null, strategy = body?.strategy;
  if (strategy == null || strategy === '') {
    const name = line(body?.name, 80);
    if (!name) throw new Refused('a campaign needs a name');
    const [taken] = await run(env, [['SELECT strategy FROM campaigns UNION SELECT DISTINCT strategy FROM research_campaign']]);
    const used = new Set(taken.map(row => String(row[0]).toLowerCase()));
    const base = slug(name);
    strategy = base;
    for (let n = 2; used.has(strategy); n++) strategy = `${base}-${n}`;
    current = { strategy, name, description: null, status: 'Active', templates_key: null, brief: null, config: DEFAULT_CONFIG, saved: false, created: true };
  } else {
    current = await getCampaign(env, run, strategy);
    if (!current) throw new Refused('that campaign does not exist');
  }
  const name = has('name') ? line(body.name, 80) : current.name;
  if (!name) throw new Refused('a campaign needs a name');
  const status = has('status') ? body.status : current.status;
  if (!CAMPAIGN_STATUSES.includes(status)) throw new Refused(`status must be one of ${CAMPAIGN_STATUSES.join(', ')}`);
  const description = has('description') ? text(body.description, 600) || null : current.description;
  const brief = has('brief') ? text(body.brief, 6000) || null : current.brief;
  const config = has('config') ? cleanConfig(body.config, current.config) : current.config;
  await run(env, [[
    `INSERT INTO campaigns (strategy, name, description, status, templates_key, brief, config, updated_at)
     VALUES (?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
     ON CONFLICT(strategy) DO UPDATE SET name=excluded.name, description=excluded.description, status=excluded.status,
       brief=excluded.brief, config=excluded.config, updated_at=CURRENT_TIMESTAMP`,
    strategy, name, description, status, current.saved || !current.created ? current.templates_key : null, brief, JSON.stringify(config)]]);
  return { campaign: await getCampaign(env, run, strategy), created: !!current.created };
}

// ---- templates: one text file per campaign, '#Campaign Mail - N   (when it fits)' blocks ----
// [{n, note, text}] from the headers.
export function parseTemplates(raw) {
  const parts = String(raw || '').split(/^#Campaign Mail\s*-\s*(\d+)[ \t]*(?:\(([^)\n]*)\))?[ \t]*$/m);
  const out = [];
  for (let i = 1; i < parts.length; i += 3) {
    const body = parts[i + 2].replace(/\n-{20,}\s*$/, '').trim();
    if (body) out.push({ n: Number(parts[i]), note: (parts[i + 1] || '').trim(), text: body });
  }
  return out;
}

export async function campaignTemplates(env, body, run) {
  const campaign = await getCampaign(env, run, body?.strategy);
  if (!campaign) throw new Refused('that campaign does not exist');
  const object = await env.MEDIA.get(campaign.templates_key);
  const raw = object ? await object.text() : '';
  return { strategy: campaign.strategy, templates_key: campaign.templates_key, text: raw,
    templates: parseTemplates(raw).map(({ n, note, text: mail }) => ({ number: n, when: note, text: mail })) };
}

export async function saveTemplates(env, body, run) {
  const campaign = await getCampaign(env, run, body?.strategy);
  if (!campaign) throw new Refused('that campaign does not exist');
  const raw = typeof body.text === 'string' ? body.text.replace(/\r/g, '') : '';
  if (raw.length > 60000) throw new Refused('the templates file is too long (60000 characters at most)');
  const list = parseTemplates(raw);
  if (!list.length) throw new Refused('no template found: each one starts with a line like "#Campaign Mail - 1   (when it fits)"');
  const numbers = list.map(t => t.n);
  if (new Set(numbers).size !== numbers.length) throw new Refused('two templates have the same number');
  if (numbers.some(n => n < 1 || n > 20)) throw new Refused('template numbers must be 1 to 20');
  await env.MEDIA.put(campaign.templates_key, raw.endsWith('\n') ? raw : `${raw}\n`, { httpMetadata: { contentType: 'text/plain; charset=utf-8' } });
  return campaignTemplates(env, body, run);
}

// ---- import ----
const EMAIL = /^[^\s@<>(),;:"]+@[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$/i;
export const IMPORT_MAX = 500;

function cleanLead(raw) {
  const name = line(raw?.name, 200);
  const list = Array.isArray(raw?.emails) ? raw.emails : typeof raw?.emails === 'string' ? raw.emails.split(/[\s,;]+/) : [];
  if (typeof raw?.email === 'string') list.unshift(...raw.email.split(/[\s,;]+/));
  const emails = [], bad = [];
  for (const item of list) {
    const email = (typeof item === 'string' ? item : item?.email || '').trim().toLowerCase();
    if (!email) continue;
    if (!EMAIL.test(email) || email.length > 254) { bad.push(email); continue; }
    if (!emails.some(e => e.email === email)) emails.push({ email, type: line(item?.type, 40) || 'Imported' });
  }
  // custom: {label or key: value}. The key is made from the label; the label is kept for the column.
  const custom = {}, labels = {};
  if (raw?.custom && typeof raw.custom === 'object' && !Array.isArray(raw.custom)) {
    for (const [label, value] of Object.entries(raw.custom).slice(0, 40)) {
      const key = fieldKey(label), clean = text(value == null ? '' : String(value), 2000);
      if (!key || !clean || key in custom) continue;
      custom[key] = clean;
      labels[key] = line(label, 60);
    }
  }
  let website = line(raw?.website, 300);
  if (website && !/^https?:\/\//i.test(website)) website = /^[a-z0-9.-]+\.[a-z]{2,}(\/\S*)?$/i.test(website) ? `https://${website}` : '';
  return { name, emails: emails.slice(0, 10), bad, website: website || null, about: text(raw?.about, 600) || null, custom, labels };
}

// Tables that may not exist in every database: a missing one simply has no rows.
async function optional(env, run, statement) {
  try { return (await run(env, [statement]))[0]; }
  catch (error) { if (/no such (table|column)/i.test(String(error?.message || error))) return []; throw error; }
}

function chunks(list, size) {
  const out = [];
  for (let i = 0; i < list.length; i += size) out.push(list.slice(i, i + size));
  return out;
}

// Adds leads to a campaign as New. A row is skipped (and reported with the reason) when it has
// no name or no usable address, repeats an address earlier in the file, or its address already
// belongs to a lead of any campaign or has bounced before. An address that is already in the
// Steam tracker is added but held: it carries the "Already in tracker" flag, so Accept leaves
// it alone until the owner accepts it on its own.
export async function importLeads(env, body, run) {
  const campaign = await getCampaign(env, run, body?.strategy);
  if (!campaign) throw new Refused('that campaign does not exist');
  if (!Array.isArray(body.leads) || !body.leads.length || body.leads.length > IMPORT_MAX) throw new Refused(`leads must list 1 to ${IMPORT_MAX} rows`);
  const skipped = [], kept = [], seen = new Set();
  body.leads.forEach((raw, row) => {
    const lead = cleanLead(raw);
    const skip = reason => skipped.push({ row, name: lead.name || null, reason });
    if (!lead.name) return skip('no name');
    if (!lead.emails.length) return skip(lead.bad.length ? `not an email address: ${lead.bad[0]}` : 'no email address');
    const repeat = lead.emails.find(e => seen.has(e.email));
    if (repeat) return skip(`${repeat.email} is already in an earlier row`);
    lead.emails.forEach(e => seen.add(e.email));
    kept.push({ row, ...lead });
  });

  const all = [...seen];
  const marks = list => list.map(() => '?').join(',');
  const existing = new Map(), bounced = new Set(), tracked = new Map();
  for (const part of chunks(all, 200)) {
    const rows = await optional(env, run, [
      `SELECT lower(e.email), e.strategy, c.studio FROM research_campaign_email e
       JOIN research_campaign c ON c.strategy=e.strategy AND c.id=e.id WHERE lower(e.email) IN (${marks(part)})`, ...part]);
    for (const [email, strategy, studio] of rows) existing.set(email, `${studio} (${strategy})`);
    for (const [email] of await optional(env, run, [
      `SELECT DISTINCT lower(recipient) FROM mail_bounce_log WHERE lower(recipient) IN (${marks(part)})`, ...part])) bounced.add(email);
  }
  for (const part of chunks(all, 100)) {
    const rows = await optional(env, run, [
      `SELECT game_name, Mail_status, lower(emails) FROM scrape_tracker WHERE ${part.map(() => "instr(lower(coalesce(emails,'')), ?) > 0").join(' OR ')}`, ...part]);
    for (const [game, status, emails] of rows) {
      const found = String(emails || '').split(/[^a-z0-9._%+@-]+/);
      for (const email of part) if (found.includes(email) && !tracked.has(email)) tracked.set(email, `${game} (${status})`);
    }
  }

  const fresh = [];
  for (const lead of kept) {
    const taken = lead.emails.find(e => existing.has(e.email));
    if (taken) { skipped.push({ row: lead.row, name: lead.name, reason: `${taken.email} already belongs to ${existing.get(taken.email)}` }); continue; }
    lead.emails = lead.emails.filter(e => !bounced.has(e.email));
    if (!lead.emails.length) { skipped.push({ row: lead.row, name: lead.name, reason: 'its address bounced before' }); continue; }
    const match = lead.emails.find(e => tracked.has(e.email));
    lead.tracker_match = match ? tracked.get(match.email) : null;
    fresh.push(lead);
  }
  if (!fresh.length) return { strategy: campaign.strategy, added: 0, skipped: skipped.sort((a, b) => a.row - b.row), campaign };

  const [[[top]]] = await run(env, [['SELECT coalesce(max(id),0) FROM research_campaign WHERE strategy=?', campaign.strategy]]);
  const statements = [];
  fresh.forEach((lead, i) => {
    const id = Number(top) + 1 + i;
    statements.push([
      `INSERT INTO research_campaign (strategy, id, studio, best_email, email_type, emails_found, website, what_they_make,
         flags, tracker_match, custom, mail_status, status_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,'New',CURRENT_TIMESTAMP)`,
      campaign.strategy, id, lead.name, lead.emails[0].email, lead.emails[0].type, lead.emails.length, lead.website, lead.about,
      lead.tracker_match ? 'Already in tracker' : null, lead.tracker_match, Object.keys(lead.custom).length ? JSON.stringify(lead.custom) : null]);
    lead.emails.forEach((e, position) => statements.push([
      'INSERT INTO research_campaign_email (strategy, id, position, email, email_type) VALUES (?,?,?,?,?)',
      campaign.strategy, id, position + 1, e.email, e.type]));
  });
  // The fields the file brought become columns the campaign knows (the first few are shown).
  const known = new Set(campaign.config.fields.map(field => field.key));
  const labels = Object.assign({}, ...fresh.map(lead => lead.labels));
  const fields = [...campaign.config.fields];
  for (const key of new Set(fresh.flatMap(lead => Object.keys(lead.custom)))) {
    if (known.has(key) || fields.length >= 60) continue;
    fields.push({ key, label: labels[key] || key, ...(fields.filter(f => f.show).length < 4 ? { show: true } : {}) });
  }
  const config = { ...campaign.config, fields };
  statements.push([
    `INSERT INTO campaigns (strategy, name, description, status, templates_key, brief, config, updated_at)
     VALUES (?,?,?,?,?,?,?,CURRENT_TIMESTAMP) ON CONFLICT(strategy) DO UPDATE SET config=excluded.config, updated_at=CURRENT_TIMESTAMP`,
    campaign.strategy, campaign.name, campaign.description, campaign.status, campaign.saved ? campaign.templates_key : null,
    campaign.brief, JSON.stringify(config)]);
  await run(env, statements, true);   // one transaction: all rows or none
  return { strategy: campaign.strategy, added: fresh.length, skipped: skipped.sort((a, b) => a.row - b.row),
    held: fresh.filter(lead => lead.tracker_match).length, campaign: await getCampaign(env, run, campaign.strategy) };
}
