import { setDecision } from './triage.js';
import { readWithSchema } from './schema.js';
// Backend for the MCP workflow tools. Every write uses the same guarded SQL as the
// dashboard so an agent cannot move a row from a state the dashboard would refuse.

const BATCH = 100;
export const WORKFLOWS = {
  send: 'send.yml', draft: 'draft.yml', discover: 'discover.yml', verify: 'verify.yml',
  hermes: 'hermes.yml', kimchi: 'kimchi.yml', epic: 'epic-discovery.yml', restore: 'restore.yml',
  replies: 'review-mails.yml', mark_read: 'mark-read.yml', reply_watch: 'reply-watch.yml',
};

export function batchIds(body, max = BATCH) {
  if (!Array.isArray(body?.appids) || !body.appids.length || body.appids.length > max)
    throw new Error(`appids must be an array of 1-${max} values`);
  return [...new Set(body.appids.map(value => {
    value = Number(value);
    if (!Number.isSafeInteger(value) || value <= 0) throw new Error('invalid appid');
    return value;
  }))];
}

// Every review queue as appid lists, without media indexes or recommendation text.
export async function queues(env, sql) {
  const [untriaged, approval, nomail, triage, verifying, accepted, drafted, scheduled, sending] = await sql(env, [
    ["SELECT appid FROM scrape_tracker WHERE Mail_status='Pending' ORDER BY appid"],
    ["SELECT appid FROM scrape_tracker WHERE Mail_status='Triaged' AND triage_decision='pass' AND scrape_status IN ('seeded','scraped') ORDER BY appid"],
    ["SELECT appid FROM scrape_tracker WHERE Mail_status='Triaged' AND triage_decision='pass' AND scrape_status IN ('pending','no_email','failed') ORDER BY appid"],
    ["SELECT appid FROM scrape_tracker WHERE Mail_status='Triaged' AND triage_decision='flag' ORDER BY appid"],
    ["SELECT appid FROM scrape_tracker WHERE Mail_status='Verifying' ORDER BY appid"],
    ["SELECT appid FROM scrape_tracker WHERE Mail_status='Accepted' ORDER BY appid"],
    ["SELECT appid FROM scrape_tracker WHERE Mail_status='Drafted' ORDER BY appid"],
    ["SELECT appid FROM scrape_tracker WHERE Mail_status='Scheduled' ORDER BY appid"],
    ["SELECT appid FROM scrape_tracker WHERE Mail_status='Sending' ORDER BY appid"],
  ]);
  const ids = rows => rows.map(r => Number(r[0]));
  const out = { untriaged: ids(untriaged), approval: ids(approval), nomail: ids(nomail), triage: ids(triage),
    verifying: ids(verifying), accepted: ids(accepted), mail_approval: ids(drafted), scheduled: ids(scheduled), sending: ids(sending) };
  out.counts = Object.fromEntries(Object.entries(out).map(([k, v]) => [k, v.length]));
  return out;
}

// A request the server refuses on purpose (wrong state, no email): HTTP 409, not retried.
export class Refused extends Error {
  constructor(message) { super(message); this.refused = true; }
}

// Accept = Triaged -> Verifying, then verify.yml checks the email (own SMTP check, QEV
// fallback) and the media (rebuilt from Steam if missing) and moves the game on to
// Accepted, or back to "no email" when the address is dead. Cloudflare Workers cannot
// open port 25, so the check runs on a GitHub runner. Each refusal names its reason.
export async function acceptOne(env, appid, sql) {
  const [rows] = await sql(env, [["SELECT Mail_status, triage_decision, scrape_status FROM scrape_tracker WHERE appid=?", appid]]);
  if (!rows.length) throw new Refused('game no longer exists');
  const [status, decision, scrape] = rows[0];
  if (status === 'Pending') throw new Refused('not triaged yet');
  if (status !== 'Triaged') throw new Refused(`already ${status}`);
  if (decision !== 'pass') throw new Refused('flagged in triage; Pass it first');
  if (!['seeded', 'scraped'].includes(scrape)) throw new Refused('has no email');
  const [changed] = await sql(env, [[ACCEPT_SQL, appid]]);
  if (!changed.length) throw new Refused('changed state while accepting; refresh and retry');
}
export const ACCEPT_SQL = "UPDATE scrape_tracker SET Mail_status='Verifying' WHERE appid=? AND Mail_status='Triaged' AND triage_decision='pass' AND scrape_status IN ('seeded','scraped') RETURNING appid";

// Start verify.yml. If GitHub refuses, the games just moved go back to Triaged so none is
// left waiting in Verifying with no run to finish it.
export async function startVerification(env, appids, sql, fetcher = fetch) {
  if (!appids.length) return;
  try {
    await dispatchWorkflow(env, 'verify', fetcher);
  } catch (error) {
    await sql(env, [["UPDATE scrape_tracker SET Mail_status='Triaged' WHERE Mail_status='Verifying' AND appid IN (SELECT value FROM json_each(?))", JSON.stringify(appids)]]);
    throw new Error(`could not start email verification (${error.message}); nothing was accepted`);
  }
}

export async function dispatchWorkflow(env, workflow, fetcher = fetch) {
  const file = WORKFLOWS[workflow];
  if (!file) throw new Error(`unknown workflow ${workflow}`);
  if (!env.GH_REPO) throw new Error("GH_REPO secret is not set");
  if (!env.GH_PAT) throw new Error("GH_PAT secret is not set");
  const r = await fetcher(`https://api.github.com/repos/${env.GH_REPO}/actions/workflows/${file}/dispatches`, {
    method: "POST",
    headers: { Authorization: `Bearer ${env.GH_PAT}`, Accept: "application/vnd.github+json", "User-Agent": "sre-review-worker" },
    body: JSON.stringify({ ref: env.GH_REF || "master" }),
  });
  if (r.status !== 204) throw new Error(`github ${r.status}: ${await r.text()}`);
}

// Triaged -> Verifying for a batch (dashboard Accept All and MCP accept_games).
export async function acceptMany(env, body, sql, fetcher = fetch) {
  const appids = batchIds(body);
  const results = [];
  for (const appid of appids) {
    try { await acceptOne(env, appid, sql); results.push({ appid, ok: true }); }
    catch (error) { results.push({ appid, ok: false, error: error.message }); }
  }
  const accepted = results.filter(r => r.ok).map(r => r.appid);
  await startVerification(env, accepted, sql, fetcher);
  return { accepted, verifying: accepted, failed: results.filter(r => !r.ok) };
}

// Where verification has got to, for the page's poll after Accept.
export async function verifyStatus(env, body, sql) {
  const appids = batchIds(body);
  const [rows] = await sql(env, [["SELECT appid, Mail_status, email_issue FROM scrape_tracker WHERE appid IN (SELECT value FROM json_each(?)) ORDER BY appid", JSON.stringify(appids)]]);
  return { games: rows.map(([appid, status, issue]) => ({ appid: Number(appid), mail_status: status ?? null, issue: parseIssue(issue) })) };
}

export function parseIssue(raw) {
  if (raw == null || raw === '') return null;
  try { const v = JSON.parse(raw); return v && typeof v === 'object' ? v : { reason: String(raw) }; }
  catch { return { reason: String(raw) }; }
}

// Drafted -> Scheduled; returns the rows that actually moved.
export async function approveMany(env, body, sql) {
  const appids = batchIds(body);
  const [rows] = await sql(env, [["UPDATE scrape_tracker SET Mail_status='Scheduled' WHERE appid IN (SELECT value FROM json_each(?)) AND Mail_status='Drafted' AND scrape_status IN ('seeded','scraped') RETURNING appid", JSON.stringify(appids)]]);
  const moved = new Set(rows.map(r => Number(r[0])));
  return { approved: appids.filter(a => moved.has(a)), not_drafted: appids.filter(a => !moved.has(a)) };
}

// Drafted -> Accepted: discard the saved draft so it can be drafted again.
// The manifest draft is cleared first; if the row then fails to move, the sender would
// find no draft and requeue it to Accepted anyway, so no mail can go out unreviewed.
export async function returnToAccepted(env, body, sql, getJSON) {
  const appids = batchIds(body);
  const index = await getJSON(env, 'index.json') || {};
  const results = [];
  for (const appid of appids) {
    try {
      const [status] = await sql(env, [["SELECT Mail_status FROM scrape_tracker WHERE appid=?", appid]]);
      if (status[0]?.[0] !== 'Drafted') throw new Error('only Drafted rows can be returned to Accepted');
      const folder = index[String(appid)];
      if (!folder) throw new Error('game has no indexed media');
      const key = `${folder}/manifest.json`;
      const object = await env.MEDIA.get(key);
      if (!object) throw new Error('manifest is missing');
      const manifest = await object.json();
      const { mail: _mail, draft_submission: _draft, ...rest } = manifest;
      const written = await env.MEDIA.put(key, JSON.stringify(rest), {
        onlyIf: { etagMatches: object.etag }, httpMetadata: { contentType: 'application/json' } });
      if (!written) throw new Error('manifest changed concurrently; retry');
      const [changed] = await sql(env, [["UPDATE scrape_tracker SET Mail_status='Accepted' WHERE appid=? AND Mail_status='Drafted' RETURNING appid", appid]]);
      results.push(changed.length ? { appid, ok: true } : { appid, ok: false, error: 'row changed before it could move' });
    } catch (error) { results.push({ appid, ok: false, error: error.message }); }
  }
  return { returned: results.filter(r => r.ok).map(r => r.appid), failed: results.filter(r => !r.ok) };
}

const EMAIL = /^[^\s@,<>"()[\]\\;:]+@[^\s@,<>"()[\]\\;:]+\.[^\s@,<>"()[\]\\;:.]+$/;
// Same contract as pipeline.write_result: only unaccepted (Pending or Triaged) rows
// still awaiting an email.
export async function saveEmail(env, body, sql) {
  const appid = Number(body?.appid);
  if (!Number.isSafeInteger(appid) || appid <= 0) throw new Error('invalid appid');
  const status = body?.status;
  if (!['scraped', 'no_email', 'failed'].includes(status)) throw new Error('status must be scraped, no_email or failed');
  let emails = null;
  if (status === 'scraped') {
    const list = Array.isArray(body.emails) ? body.emails.map(e => String(e).trim()).filter(Boolean) : [];
    if (!list.length || list.length > 5) throw new Error('scraped needs 1-5 emails, best first');
    for (const email of list) if (email.length > 254 || !EMAIL.test(email)) throw new Error(`invalid email: ${email}`);
    // Never save an address already verified invalid or bounced (same rule as pipeline.py).
    const [dead] = await sql(env, [["SELECT email FROM email_verification_cache WHERE email IN (SELECT lower(trim(value)) FROM json_each(?)) AND json_extract(result_json,'$.result')='invalid'", JSON.stringify(list)]]);
    const deadSet = new Set(dead.map(r => String(r[0])));
    const live = list.filter(e => !deadSet.has(e.trim().toLowerCase()));
    if (!live.length) throw new Error(`already verified invalid: ${list.join(', ')}`);
    emails = live.join(', ');
  } else if (body.emails?.length) throw new Error('emails are only accepted with status scraped');
  let website = null;
  if (body.website != null && body.website !== '') {
    const url = new URL(String(body.website));
    if (!['http:', 'https:'].includes(url.protocol)) throw new Error('website must be http(s)');
    website = url.href;
  }
  // The HTTP SQL client sends every non-number as text, so optional values are
  // added as SET clauses only when present rather than passed as NULL.
  const sets = ['scrape_status=?'], args = [status];
  if (emails) { sets.push('emails=?'); args.push(emails); }
  if (website) { sets.push('website=?'); args.push(website); }
  const [rows] = await sql(env, [[`UPDATE scrape_tracker SET ${sets.join(', ')}
    WHERE appid=? AND Mail_status IN ('Pending','Triaged') AND scrape_status IN ('pending','failed','no_email')
    RETURNING appid, scrape_status, emails`, ...args, appid]]);
  if (!rows.length) throw new Error('lead is missing, already accepted, or already has an email');
  return { appid, scrape_status: rows[0][1], emails: rows[0][2] ?? null };
}

export async function triageDetails(env, body, sql) {
  const appids = batchIds(body);
  const [rows] = await sql(env, [[`SELECT s.appid, s.Mail_status, s.triage_decision, s.triage_reason, c.text, s.triaged_at
    FROM scrape_tracker s LEFT JOIN triage_criteria c ON c.id=s.triage_criteria_id
    WHERE s.appid IN (SELECT value FROM json_each(?)) ORDER BY s.appid`, JSON.stringify(appids)]]);
  const found = new Set(rows.map(r => Number(r[0])));
  // The HTTP SQL client yields undefined for NULL cells; report them as null.
  return { games: rows.map(([appid, mail_status, decision, reason, criteria, triaged_at]) =>
    ({ appid: Number(appid), mail_status: mail_status ?? null, decision: decision ?? null, reason: reason ?? null,
      criteria: criteria ?? null, triaged_at: triaged_at ?? null })),
    missing: appids.filter(a => !found.has(a)) };
}

export async function workflowRuns(env, body) {
  const file = WORKFLOWS[body?.workflow];
  if (!file) throw new Error(`workflow must be one of ${Object.keys(WORKFLOWS).join(', ')}`);
  if (!env.GH_REPO || !env.GH_PAT) throw new Error('GitHub access is not configured');
  const limit = Math.min(Math.max(Number(body.limit) || 5, 1), 20);
  const r = await fetch(`https://api.github.com/repos/${env.GH_REPO}/actions/workflows/${file}/runs?per_page=${limit}`, {
    headers: { Authorization: `Bearer ${env.GH_PAT}`, Accept: 'application/vnd.github+json', 'User-Agent': 'sre-review-worker' },
    signal: AbortSignal.timeout(20000) });
  if (!r.ok) throw new Error(`github ${r.status}: ${(await r.text()).slice(0, 200)}`);
  const { workflow_runs = [] } = await r.json();
  return { workflow: body.workflow, runs: workflow_runs.map(run => ({ id: run.id, status: run.status,
    conclusion: run.conclusion, event: run.event, branch: run.head_branch, created_at: run.created_at,
    updated_at: run.updated_at, url: run.html_url })) };
}

// The latest reply check, for the Replies view: is one running, and how did the last one end.
// Two workflows check replies: the quick one every 10 minutes (reply-watch.yml) and the nightly
// full one (review-mails.yml). Either one running counts as running (they share one queue, and
// a queued or waiting run counts too); otherwise the one that started last is reported.
export async function latestRun(env, file, fetcher = fetch) {
  const r = await fetcher(`https://api.github.com/repos/${env.GH_REPO}/actions/workflows/${file}/runs?per_page=1`, {
    headers: { Authorization: `Bearer ${env.GH_PAT}`, Accept: 'application/vnd.github+json', 'User-Agent': 'sre-review-worker' },
    signal: AbortSignal.timeout(20000) });
  if (!r.ok) throw new Error(`github ${r.status}: ${(await r.text()).slice(0, 200)}`);
  return (await r.json()).workflow_runs?.[0] || null;
}

export async function replyCheckStatus(env, fetcher = fetch) {
  if (!env.GH_REPO || !env.GH_PAT) throw new Error('GitHub access is not configured');
  const runs = (await Promise.all([WORKFLOWS.reply_watch, WORKFLOWS.replies].map(file => latestRun(env, file, fetcher))))
    .filter(Boolean);
  if (!runs.length) return { running: false, started_at: null, finished_at: null, conclusion: null, url: null };
  const started = (run) => Date.parse(run.run_started_at || run.created_at) || 0;
  const run = runs.find(r => r.status !== 'completed') || runs.sort((a, b) => started(b) - started(a))[0];
  const running = run.status !== 'completed';
  return { running, started_at: run.run_started_at || run.created_at, finished_at: running ? null : run.updated_at,
    conclusion: running ? null : run.conclusion, url: run.html_url };
}

// Starts a quick reply check unless a check is already running (the dashboard's Refresh replies).
export async function startReplyCheck(env, fetcher = fetch) {
  if ((await replyCheckStatus(env, fetcher)).running)
    throw new Refused('A reply check is already running. The list updates when it finishes.');
  await dispatchWorkflow(env, 'reply_watch', fetcher);
}

// Triage Keep for a batch (same as the dashboard Pass): flag -> pass.
export async function keepMany(env, body, sql) {
  const { changed, unchanged } = await setDecision(env, batchIds(body), 'pass', sql);
  return { kept: changed, not_flagged: unchanged };
}

// ---- restore games deleted by mistake (MCP restore_games) ----
// Queues appids in restore_requests and starts restore.yml, which re-fetches each game from
// Steam, re-creates its rows (Pending) and media, and optionally saves triage 'pass'.
// Games still in the tracker are reported, not queued. Nothing else is discovered.
export const RESTORE_SCHEMA = `CREATE TABLE IF NOT EXISTS restore_requests (
  appid INTEGER PRIMARY KEY,
  decision TEXT,
  status TEXT NOT NULL DEFAULT 'queued',
  detail TEXT,
  requested_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  finished_at TEXT
)`;
export const RESTORE_MAX = 25;

export async function restoreGames(env, body, sql, fetcher = fetch) {
  const appids = batchIds(body, RESTORE_MAX);
  const decision = body?.decision ?? 'pending';
  if (!['pass', 'pending'].includes(decision)) throw new Refused("decision must be 'pass' or 'pending'");
  const ids = JSON.stringify(appids);
  const [, present] = await sql(env, [[RESTORE_SCHEMA],
    ["SELECT appid, Mail_status FROM scrape_tracker WHERE appid IN (SELECT value FROM json_each(?))", ids]]);
  const existing = new Map(present.map(([appid, status]) => [Number(appid), status]));
  const queue = appids.filter(a => !existing.has(a));
  if (queue.length) {
    await sql(env, [[`INSERT INTO restore_requests(appid, decision) SELECT value, ? FROM json_each(?) WHERE true
      ON CONFLICT(appid) DO UPDATE SET decision=excluded.decision, status='queued', detail=NULL,
      requested_at=CURRENT_TIMESTAMP, finished_at=NULL`, decision === 'pass' ? 'pass' : null, JSON.stringify(queue)]]);
    await dispatchWorkflow(env, 'restore', fetcher);
  }
  return { queued: queue, decision,
    already_present: [...existing].map(([appid, status]) => ({ appid, mail_status: status })),
    next: queue.length ? 'restore.yml started; check get_restore_status in a few minutes' : 'nothing to restore' };
}

export async function restoreStatus(env, body, sql) {
  const appids = batchIds(body, 100);
  const [rows] = await readWithSchema(env, sql, [RESTORE_SCHEMA],
    [[`SELECT r.appid, r.status, r.detail, r.decision, r.requested_at, r.finished_at, s.Mail_status
      FROM restore_requests r LEFT JOIN scrape_tracker s ON s.appid=r.appid
      WHERE r.appid IN (SELECT value FROM json_each(?)) ORDER BY r.appid`, JSON.stringify(appids)]]);
  const found = new Set(rows.map(r => Number(r[0])));
  return { requests: rows.map(([appid, status, detail, decision, requested_at, finished_at, mail]) => ({
    appid: Number(appid), status, detail: detail ?? null, decision: decision ?? 'pending',
    requested_at, finished_at: finished_at ?? null, mail_status: mail ?? null })),
    not_requested: appids.filter(a => !found.has(a)) };
}
