// SRE review app — the entire backend, one Cloudflare Worker. No npm, no build step.
//
// The page (public/index.html) is served by entry.js, the deployed entry point, which
// wraps this handler; review actions update the page after server confirmation.
//
//   GET  /api/state   -> Home counts + all review views (1 DB round-trip + 1 R2 get)
//   GET  /api/replies -> studio replies for the Replies view (newest first, with both mails,
//                        each conversation's review record and review_state)
//   GET  /api/address-test?email= -> history of the test mail to one address (address-tests.js)
//   GET  /api/campaign -> research campaign leads for the Campaign view (see campaign.js)
//   POST /api/campaigns/save, /import, /templates, /templates/save -> campaigns.js
//   POST /api/campaign/act -> {action, leads:[{strategy,id}]} accept / approve / unschedule / redraft /
//                        reject / restore, or {action:'save_draft', strategy, id, subject, body}
//   POST /api/act     -> {action, ...} — triage_pass / pass / flag / accept / accept_many /
//                        verify_status /
//                        reject / reject_all / approve / approve_all / trigger /
//                        review_conversations ({appid, decision, ...} or {reviews: [...]})
//                        (409 + {refused: true} when the game's state does not allow it)
//   POST /api/triage/save -> {criteria, results} AI recommendations (MCP submit_triage)
//   GET  /media/<key> -> R2 passthrough (images + manifests), same-origin so no CORS/bot-block
//
// Public dashboard, including review actions and workflow dispatch (owner requested).
// Secrets (wrangler secret put): TURSO_URL, TURSO_TOKEN, GH_REPO, GH_PAT.
// Bindings (wrangler.jsonc): MEDIA -> the existing sre-media R2 bucket.
//
// SQL here mirrors Claude_Lead_Discovery_Engine/pipeline.py exactly (same tables, same
// status strings); R2 layout mirrors Leads_Reviewer/media_store.py (index.json,
// <GameName>_<appid>/manifest.json + images). Triage lives in scrape_tracker.

import { triageSnapshot, saveTriage, setDecision, TRIAGE_SQL, TRIAGE_PASS_SQL } from './triage.js';
import { rejectRows, cleanupJobs } from './deletion.js';
import { autoSend, startSend } from './autosend.js';
import { draftRequest } from './drafting.js';
import { saveSocials, readSocialRequestBody, SOCIAL_FIELDS } from './socials.js';
import { REVIEW_SCHEMA, REVIEWS_SQL, reviewMap, reviewState, saveReviews } from './reviews.js';
import { DIRECT_SCHEMA, conversationKey } from './direct.js';
import { markPending, RETRY_EVERY_MIN } from './mailbox.js';
import { checkAccounts, msAuthUrl, msConnect } from './accounts.js';
import { dailyStarts } from './daily.js';
import { readWithSchema, listPart } from './schema.js';
import { ADDRESS_TEST_SCHEMAS, addressHistory, testsFrom, testStatements } from './address-tests.js';
import { campaignList, campaignMail, campaignAct, withCampaignSchema } from './campaign.js';
import { saveCampaign, importLeads, campaignTemplates, saveTemplates } from './campaigns.js';
import { campaignQueue, campaignContext, saveResearch } from './campaign-work.js';
import { queues, keepMany, acceptOne, acceptMany, startVerification, dispatchWorkflow, replyCheckStatus, startReplyCheck, verifyStatus, parseIssue, approveMany, returnToAccepted, saveEmail, triageDetails, workflowRuns, restoreGames, restoreStatus, Refused } from './agent-actions.js';

// ---- Turso over HTTP (Hrana v2 pipeline; one fetch = N statements, no client lib) ----
// null/undefined must go as SQL NULL: String(null) would store the text 'null'.
export const hranaStmt = ([q, ...args]) => ({
  sql: q,
  args: args.map((v) =>
    v == null
      ? { type: "null" }
      : typeof v === "number"
        ? { type: "integer", value: String(v) }
        : { type: "text", value: String(v) }),
});

async function sql(env, stmts, atomic = false) {
  if (!stmts.length) return [];
  const url = env.TURSO_URL.replace(/^libsql:/, "https:").replace(/\/$/, "") + "/v2/pipeline";
  let requests;
  if (atomic && stmts.length > 1) {
    const steps = [{ stmt: { sql: "BEGIN IMMEDIATE" } }];
    stmts.forEach((statement, i) => steps.push({
      condition: { type: "ok", step: i },
      stmt: hranaStmt(statement),
    }));
    steps.push({ condition: { type: "ok", step: stmts.length }, stmt: { sql: "COMMIT" } });
    steps.push({
      condition: {
        type: "or",
        conds: [...stmts.map((_, i) => ({ type: "error", step: i + 1 })),
                { type: "error", step: stmts.length + 1 }],
      },
      stmt: { sql: "ROLLBACK" },
    });
    requests = [{ type: "batch", batch: { steps } }];
  } else {
    requests = stmts.map((statement) => ({ type: "execute", stmt: hranaStmt(statement) }));
  }
  requests.push({ type: "close" });
  const r = await fetch(url, {
    method: "POST",
    signal: AbortSignal.timeout(25000),
    headers: { Authorization: `Bearer ${env.TURSO_TOKEN}`, "Content-Type": "application/json" },
    body: JSON.stringify({ requests }),
  });
  if (!r.ok) throw new Error(`turso http ${r.status}: ${await r.text()}`);
  const { results } = await r.json();
  if (atomic && stmts.length > 1) {
    const res = results[0];
    if (res.type === "error") throw new Error(res.error?.message || "turso batch error");
    const batch = res.response?.result || {};
    const errors = (batch.step_errors || []);
    const failed = errors.find(Boolean);
    if (failed) throw new Error(failed.message || "turso statement error");
    if (!batch.step_results?.[0] || !batch.step_results?.[stmts.length + 1])
      throw new Error('turso transaction did not confirm BEGIN and COMMIT');
    return (batch.step_results || []).slice(1, stmts.length + 1).map((result) =>
      (result?.rows || []).map((row) => row.map((cell) => cell.value)));
  }
  return results.slice(0, stmts.length).map((res) => {
    if (res.type === "error") throw new Error(res.error?.message || "turso error");
    const rows = res.response?.result?.rows || [];
    return rows.map((row) => row.map((cell) => cell.value)); // cells arrive as {type,value}
  });
}

// ---- R2 helpers (mirror media_store.py's layout) ----
const getJSON = async (env, key) => {
  const o = await env.MEDIA.get(key);
  return o ? o.json() : null;
};
async function updateJSON(env, key, fallback, mutate) {
  for (let attempt = 0; attempt < 5; attempt++) {
    const object = await env.MEDIA.get(key);
    const current = object ? await object.json() : fallback;
    const written = await env.MEDIA.put(key, JSON.stringify(mutate(current)), {
      onlyIf: object ? { etagMatches: object.etag } : { etagDoesNotMatch: "*" },
      httpMetadata: { contentType: "application/json" },
    });
    if (written) return;
  }
  throw new Error(`concurrent R2 update did not settle for ${key}`);
}


// ---- the snapshot the page renders from: Home counts + every view ----
const HAS_EMAIL = "scrape_status IN ('seeded','scraped')";
export const VIEW_SQL = {
  pending: "SELECT appid FROM scrape_tracker WHERE Mail_status='Pending' ORDER BY appid",
  passed: "SELECT appid FROM scrape_tracker WHERE Mail_status='Triaged' AND triage_decision='pass' ORDER BY appid",
  flagged: "SELECT appid FROM scrape_tracker WHERE Mail_status='Triaged' AND triage_decision='flag' ORDER BY appid",
  // games not yet accepted that have no usable email (badged on their cards)
  noMail: `SELECT appid FROM scrape_tracker WHERE Mail_status IN ('Pending','Triaged') AND NOT (${HAS_EMAIL}) ORDER BY appid`,
  // why a game's last email was dropped (failed verification or bounce), for its badge
  issues: "SELECT appid, email_issue, game_name FROM scrape_tracker WHERE Mail_status IN ('Pending','Triaged') AND email_issue IS NOT NULL ORDER BY appid",
  verifying: "SELECT appid FROM scrape_tracker WHERE Mail_status='Verifying' ORDER BY appid",
  counts: `SELECT Mail_status, coalesce(triage_decision,''), ${HAS_EMAIL}, count(*) FROM scrape_tracker GROUP BY 1, 2, 3`,
  // sending accounts: daily cap (rolling 24h), mails sent in the last 24h, last status from the mailer
  senders: `SELECT a.email, a.provider, a.daily_cap, a.last_status, a.last_checked_at,
    (SELECT count(*) FROM mail_send_log l WHERE l.sender=a.email AND l.sent_at >= datetime('now','-1 day'))
    FROM sender_accounts a ORDER BY a.daily_cap DESC, a.email`,
  // Steam release date shown on each review card, next to the appid
  releases: "SELECT appid, release_date FROM scrape_tracker WHERE Mail_status IN ('Pending','Triaged','Accepted','Drafted','Scheduled') AND coalesce(release_date,'')<>'' ORDER BY appid",
  // games the developer has on Steam (saved at discovery), shown next to the developer name
  devGames: "SELECT appid, dev_game_count FROM scrape_tracker WHERE Mail_status IN ('Pending','Triaged','Accepted','Drafted','Scheduled') AND dev_game_count IS NOT NULL ORDER BY appid",
  // sent mails that bounced as a dead address (spam/policy blocks and delays are logged as 'ignored')
  bounced: "SELECT count(DISTINCT lower(recipient)) FROM mail_bounce_log WHERE recipient<>'' AND outcome NOT IN ('ignored','error')",
  // Accepted view: verified games waiting to be drafted, with the address the mail will go to
  accepted: "SELECT appid, emails, added_at FROM scrape_tracker WHERE Mail_status='Accepted' ORDER BY appid",
  // Scheduled view: approved mails waiting for the send run
  scheduledGames: "SELECT appid, emails, added_at FROM scrape_tracker WHERE Mail_status='Scheduled' ORDER BY appid",
  // researched studio socials (X, LinkedIn, Instagram, TikTok, Discord, Website), shown as links on cards and replies
  socials: "SELECT appid, Socials_Data FROM scrape_tracker WHERE Mail_status IN ('Pending','Triaged','Accepted','Drafted','Scheduled','Sent','Replied') AND coalesce(Socials_Data,'') NOT IN ('','{}') ORDER BY appid",
  // Replies tab badge: replies still unread in their mailbox (and not marked read here)
  repliesUnread: "SELECT count(DISTINCT appid) FROM mail_replies WHERE status='unread' AND coalesce(direction,'in')='in'",
  // names for the lists: a game can be listed before its screenshots (and their manifest) exist
  names: "SELECT appid, game_name FROM scrape_tracker WHERE Mail_status IN ('Pending','Triaged','Verifying','Accepted','Drafted','Scheduled') AND coalesce(game_name,'')<>'' ORDER BY appid",
  // when each game in a card view joined the database, for the "Date added" sort
  added: "SELECT appid, added_at FROM scrape_tracker WHERE Mail_status IN ('Pending','Triaged','Accepted','Scheduled') AND added_at IS NOT NULL ORDER BY appid",
};

// Replies view: one conversation per game, every message in order (mail_replies is filled by
// Mail_Sender/replies.py in the nightly reply check and the Refresh button's run). direction:
// 'in' = the studio's message, 'out' = ours later in the thread; our_* is the outreach mail.
// A negative appid is a direct outreach mail (webapp/direct.js): its name comes from direct_outreach.
const replyColumns = (body, ourBody, cut) => `r.reply_id, r.appid, coalesce(s.game_name, d.studio), r.mailbox, r.from_name, r.from_addr,
  r.subject, r.received_at, r.status, ${body}, r.our_subject, ${ourBody}, r.our_sent_at, r.updated_at,
  coalesce(r.direction,'in'), d.campaign, d.contact, d.email, ${cut}`;
const REPLIES_FROM = `FROM mail_replies r LEFT JOIN scrape_tracker s ON s.appid=r.appid
  LEFT JOIN direct_outreach d ON r.appid < 0 AND d.id = -r.appid`;
// The list carries the start of each mail, not all of it, and only says whether the pitch text is
// there; opening a conversation reads the rest (REPLY_THREAD_SQL). SQLite builds the rows as one
// JSON text: unpacking every value of every row here ran the Worker into its CPU limit (a 503).
export const PREVIEW_CHARS = 300;
export const REPLIES_SQL = `SELECT json_group_array(json_array(${replyColumns(`substr(r.body,1,${PREVIEW_CHARS})`,
  "CASE WHEN coalesce(r.our_body,'')<>'' THEN 1 END", `length(r.body)>${PREVIEW_CHARS}`)})) ${REPLIES_FROM} WHERE abs(r.appid) % ? = ?`;
export const REPLY_PARTS = 7;   // Steam numbers are multiples of 10: 4 or 5 would fill some parts and not others
export const REPLY_THREAD_SQL = `SELECT ${replyColumns('r.body', 'r.our_body', '0 AS cut')} ${REPLIES_FROM} WHERE r.appid=?`;
const REPLY_FIELDS = ['reply_id', 'appid', 'game_name', 'mailbox', 'from_name', 'from_addr', 'subject',
  'received_at', 'status', 'body', 'our_subject', 'our_body', 'our_sent_at', 'updated_at', 'direction',
  'campaign', 'contact', 'outreach_email', 'cut'];

export const MARK_READ_SQL = "UPDATE mail_replies SET status='read', mark_read_pending=1, " +
  "updated_at=CURRENT_TIMESTAMP WHERE reply_id=? AND status='unread' RETURNING reply_id";
// Mark every unread message of one conversation read (here first, then in the mailbox).
export const MARK_CONVERSATION_READ_SQL = "UPDATE mail_replies SET status='read', mark_read_pending=1, " +
  "updated_at=CURRENT_TIMESTAMP WHERE appid=? AND status='unread' AND coalesce(direction,'in')='in' " +
  "RETURNING reply_id";

// Conversation state from its messages: unread (a studio message is unread), replied (we sent
// the last message, or answered the latest studio message), otherwise read = waiting on us.
export function conversationStatus(messages) {
  const inbound = messages.filter(m => m.direction !== 'out');
  if (inbound.some(m => m.status === 'unread')) return 'unread';
  const last = messages.at(-1);
  if (last?.direction === 'out' || inbound.at(-1)?.status === 'replied') return 'replied';
  return 'read';
}

export function conversations(rows, reviews = {}, today) {
  const byGame = new Map();
  for (const row of rows) {
    if (!byGame.has(row.appid)) byGame.set(row.appid, []);
    byGame.get(row.appid).push(row);
  }
  const time = m => Date.parse(m.received_at || '') || 0;
  const list = [...byGame.entries()].map(([appid, msgs]) => {
    msgs.sort((a, b) => time(a) - time(b) || String(a.reply_id).localeCompare(String(b.reply_id)));
    const pitch = msgs.find(m => m.direction !== 'out' && m.our_body) || msgs.find(m => m.direction !== 'out') || msgs[0];
    const last = msgs.at(-1);
    return {
      appid, game_name: pitch.game_name, mailbox: pitch.mailbox,
      kind: appid < 0 ? 'direct' : 'game', campaign: pitch.campaign ?? null, contact: pitch.contact ?? null,
      outreach_email: pitch.outreach_email ?? null,
      our_subject: pitch.our_subject, our_body: pitch.our_body, our_sent_at: pitch.our_sent_at,
      status: conversationStatus(msgs),
      unread: msgs.filter(m => m.direction !== 'out' && m.status === 'unread').length,
      last_at: last.received_at, last_direction: last.direction,
      messages: msgs.map(({ reply_id, direction, from_name, from_addr, subject, received_at, status, body, cut }) =>
        ({ reply_id, direction, from_name, from_addr, subject, received_at, status, body, ...(Number(cut) ? { cut: true } : {}) })),
    };
  }).map(c => ({ ...c, review: reviews[c.appid] || null, review_state: reviewState(c, reviews[c.appid], today) }));
  return list.sort((a, b) => (Date.parse(b.last_at || '') || 0) - (Date.parse(a.last_at || '') || 0));
}

export async function repliesList(env, run = sql, asked = 0) {
  const part = listPart(asked, REPLY_PARTS);
  // the read alone: a CREATE TABLE here would make every tab load wait for the write lock
  const [rows, reviews] = await readWithSchema(env, run, [REVIEW_SCHEMA, DIRECT_SCHEMA], [[REPLIES_SQL, REPLY_PARTS, part], [REVIEWS_SQL, REPLY_PARTS, part]]);
  const list = conversations(replyRows(JSON.parse(rows[0]?.[0] || '[]')), reviewMap(reviews));
  return { parts: REPLY_PARTS, conversations: list.map(({ our_body, ...conversation }) => conversation) };
}
const replyRows = rows => rows.map(row => Object.fromEntries(REPLY_FIELDS.map((k, i) =>
  [k, k === 'appid' ? Number(row[i]) : k === 'direction' ? (row[i] || 'in') : row[i] ?? null])));

// One conversation with every mail in full, and our pitch.
export async function replyThread(env, value, run = sql) {
  const [rows] = await run(env, [[REPLY_THREAD_SQL, conversationKey(value)]]);
  const [thread] = conversations(replyRows(rows));
  return { our_body: thread?.our_body ?? null,
    messages: (thread?.messages || []).map(({ reply_id, body }) => ({ reply_id, body })) };
}

// Which conversations hold each word anywhere in a mail: the page has only the start of each.
// Case is ignored for a-z only, as SQLite's lower() does.
export async function searchReplies(env, words, run = sql) {
  const asked = [...new Set(words.map(w => String(w).replace(/[A-Z]/g, c => c.toLowerCase())))].filter(Boolean).slice(0, 8);
  if (!asked.length || asked.some(w => w.length > 200)) return { words: {} };
  const found = await run(env, asked.map(word => ['SELECT DISTINCT appid FROM mail_replies WHERE instr(lower(body), ?) > 0', word]));
  return { words: Object.fromEntries(asked.map((word, i) => [word, found[i].map(row => Number(row[0]))])) };
}

// appid -> {X, LinkedIn, Instagram, TikTok, Discord, Website} with only the saved http(s) links kept
export function socialsMap(rows) {
  const out = {};
  for (const [appid, raw] of rows || []) {
    let data; try { data = JSON.parse(raw); } catch { continue; }
    const links = Object.fromEntries(SOCIAL_FIELDS
      .filter(k => typeof data?.[k] === 'string' && /^https?:\/\//i.test(data[k])).map(k => [k, data[k]]));
    if (Object.keys(links).length) out[Number(appid)] = links;
  }
  return out;
}

export function homeCounts(rows) {
  const c = { pending: 0, triaged: 0, passed: 0, flagged: 0, no_mail: 0, verifying: 0, accepted: 0, drafted: 0,
    scheduled: 0, sending: 0, sent: 0, replied: 0, invalid: 0 };
  for (const [status, decision, hasEmail, n] of rows) {
    const count = Number(n) || 0;
    const key = String(status).toLowerCase();
    if (key in c && key !== 'triaged') c[key] += count;
    if (status === 'Triaged') {
      c.triaged += count;
      if (decision === 'pass') c.passed += count;
      if (decision === 'flag') c.flagged += count;
    }
    if ((status === 'Pending' || status === 'Triaged') && !Number(hasEmail)) c.no_mail += count;
  }
  return c;
}

async function state(env) {
  const [index, db] = await Promise.all([
    getJSON(env, "index.json"),
    readWithSchema(env, sql, ADDRESS_TEST_SCHEMAS, [
      [VIEW_SQL.pending], [VIEW_SQL.passed], [VIEW_SQL.flagged], [VIEW_SQL.noMail],
      ["SELECT appid, emails FROM scrape_tracker WHERE Mail_status='Drafted' ORDER BY appid"],
      [VIEW_SQL.counts],
      [TRIAGE_SQL],
      [VIEW_SQL.issues],
      [VIEW_SQL.verifying],
      [VIEW_SQL.senders],
      [VIEW_SQL.releases],
      [VIEW_SQL.devGames],
      [VIEW_SQL.bounced],
      [VIEW_SQL.accepted],
      [VIEW_SQL.repliesUnread],
      [VIEW_SQL.scheduledGames],
      [VIEW_SQL.socials],
      [VIEW_SQL.added],
      [VIEW_SQL.names],
      ...testStatements(true),
    ]),
  ]);
  const [pending, passed, flagged, noMail, drafted, counts, reviews, issues, verifying, senders, releases, devGames, bounced, accepted, repliesUnread, scheduledGames, socials, added, names, tests, testPause] = db;
  const ids = rows => rows.map(r => Number(r[0]));
  const home = { ...homeCounts(counts), bounced: Number(bounced?.[0]?.[0]) || 0 };
  return {
    index: index || {},
    ...testsFrom(tests, testPause),     // test mails that are not ok yet (address-tests.js)
    counts: home,
    pending: ids(pending),
    passed: ids(passed),
    flagged: ids(flagged),
    noMail: ids(noMail),
    verifying: ids(verifying),
    releases: Object.fromEntries((releases || []).map(([appid, date]) => [Number(appid), String(date)])),
    devGames: Object.fromEntries((devGames || []).map(([appid, n]) => [Number(appid), Number(n)])),
    names: Object.fromEntries((names || []).map(([appid, name]) => [Number(appid), String(name)])),
    added: Object.fromEntries((added || []).map(([appid, at]) => [Number(appid), String(at)])),
    issues: Object.fromEntries(issues.map(([appid, raw, game]) => [Number(appid), { ...parseIssue(raw), game: game ?? null }])),
    mail: drafted.map((r) => ({ appid: Number(r[0]), emails: r[1] || "" })),
    accepted: (accepted || []).map((r) => ({ appid: Number(r[0]), emails: r[1] || "", added_at: r[2] ?? null })),
    repliesUnread: Number(repliesUnread?.[0]?.[0]) || 0,
    socials: socialsMap(socials),
    scheduledGames: (scheduledGames || []).map((r) => ({ appid: Number(r[0]), emails: r[1] || "", added_at: r[2] ?? null })),
    triageReviews: triageSnapshot(reviews).triageReviews,
    scheduled: home.scheduled > 0,
    pendingDrafts: home.accepted > 0,
    senders: senders.map(([email, provider, cap, status, checked, sent]) => ({ email, provider,
      daily_cap: Number(cap) || 0, sent_24h: Number(sent) || 0, status: status ?? null, checked_at: checked ?? null })),
  };
}

// ---- confirmed actions ----
const approveStmt = (appid) => [
  "UPDATE scrape_tracker SET Mail_status='Scheduled' WHERE appid=? AND Mail_status='Drafted' AND scrape_status IN ('seeded','scraped')",
  appid,
];







async function rejectGames(env, appids) {
  return rejectRows(env, appids, sql, getJSON);
}

function oneId(body) {
  const value = Number(body.appid);
  if (!Number.isSafeInteger(value) || value <= 0) throw new Error("invalid appid");
  return value;
}

function manyIds(body) {
  if (!Array.isArray(body.appids) || body.appids.length > 10000)
    throw new Error("appids must be an array of at most 10000 values per request");
  return [...new Set(body.appids.map((value) => {
    value = Number(value);
    if (!Number.isSafeInteger(value) || value <= 0) throw new Error("invalid appid");
    return value;
  }))];
}

async function act(env, body) {
  switch (body.action) {
    case "triage_pass": { // Pending view ✅: Pending -> Triaged as pass
      const appid = oneId(body);
      const [moved] = await sql(env, [[TRIAGE_PASS_SQL, appid]]);
      if (!moved.length) throw new Refused(`Cannot pass ${appid}: it is no longer Pending.`);
      break;
    }
    case "pass": case "keep": case "flag": { // Flagged ✅ Pass / Passed 🚩 Flag
      const appid = oneId(body);
      const target = body.action === 'flag' ? 'flag' : 'pass';
      const { changed } = await setDecision(env, [appid], target, sql);
      if (!changed.length) throw new Refused(`Cannot ${target} ${appid}: it is not a ${target === 'pass' ? 'flagged' : 'passed'} Triaged game.`);
      break;
    }
    case "accept": { // Passed ✅ -> 'Verifying'; verify.yml moves it to Accepted or back
      const appid = oneId(body);
      try { await acceptOne(env, appid, sql); }
      catch (error) { throw error.refused ? new Refused(`Cannot accept ${appid}: ${error.message}.`) : error; }
      await startVerification(env, [appid], sql);
      return { ok: true, verifying: [appid] };
    }
    case "verify_status": return verifyStatus(env, body, sql);
    case "reject": { // ❌ anywhere -> delete both tables + purge media
      const appid = oneId(body);
      return rejectGames(env, [appid]);
    }
    case "reject_all": { // No-Mail bulk purge — same as reject
      const appids = manyIds(body);
      return rejectGames(env, appids);
    }
    case "approve": { // Mail Approval ✅ -> 'Scheduled'
      const appid = oneId(body);
      await sql(env, [approveStmt(appid)]);
      break;
    }
    case "keep_many": return keepMany(env, body, sql);
    case "accept_many": return acceptMany(env, body, sql);
    case "restore": return restoreGames(env, body, sql);
    case "restore_status": return restoreStatus(env, body, sql);
    case "approve_many": return approveMany(env, body, sql);
    case "return_to_accepted": return returnToAccepted(env, body, sql, getJSON);
    case "approve_all": {
      const appids = manyIds(body);
      await sql(env, [["UPDATE scrape_tracker SET Mail_status='Scheduled' WHERE appid IN (SELECT value FROM json_each(?)) AND Mail_status='Drafted' AND scrape_status IN ('seeded','scraped')", JSON.stringify(appids)]]);
      break;
    }
    case "reject_irrelevant": { // Triage ❌: full delete (drops the recommendation with the row)
      const appid = oneId(body);
      return rejectGames(env, [appid]);
    }
    case "reject_all_irrelevant": {
      const appids = manyIds(body);
      return rejectGames(env, appids);
    }
    case "mark_reply_read": { // Replies view: mark an unread reply read here, then in its mailbox
      const replyId = String(body.reply_id || "");
      if (!replyId || replyId.length > 998) throw new Error("invalid reply_id");
      const [changed] = await sql(env, [[MARK_READ_SQL, replyId]]);
      if (!changed.length) throw new Refused("That reply is not unread any more.");
      return { ok: true, mailbox: 'queued' };     // fetch() then sets the read flag in the mailbox
    }
    case "mark_conversation_read": { // Replies view: every unread studio message of one conversation
      const appid = conversationKey(body.appid);   // a game, or a direct outreach mail (< 0)
      const [changed] = await sql(env, [[MARK_CONVERSATION_READ_SQL, appid]]);
      if (!changed.length) throw new Refused("Nothing unread in that conversation any more.");
      return { ok: true, marked: changed.map(r => r[0]), mailbox: 'queued' };
    }
    case "review_conversation": case "review_conversations": // Replies: record that a thread was reviewed
      return saveReviews(env, body, sql);
    case "check_accounts": // Home: sign in to every sending account (no send) and record the result
      return { ok: true, accounts: await checkAccounts(env, sql) };
    case "ms_auth_url": // Home: the browser sign-in link for a Microsoft mailbox
      return { ok: true, url: await msAuthUrl(env, sql, body.email) };
    case "ms_connect": // Home: store the token from the address the sign-in ended on
      return msConnect(env, sql, body.email, body.address);
    case "trigger": { // fire a GHA workflow (send / draft / verify ...) on master
      if (body.workflow === 'send') await startSend(env, sql);
      else if (body.workflow === 'replies') await startReplyCheck(env);   // never two at once
      else await dispatchWorkflow(env, body.workflow);
      break;
    }
    default:
      throw new Error(`unknown action ${body.action}`);
  }
  return { ok: true };
}

const json = (obj, status = 200) =>
  new Response(JSON.stringify(obj), {
    status,
    headers: { "Content-Type": "application/json" },
  });

export {
  approveStmt,
  sql, updateJSON,
};

// Sets the read flag in the mailboxes for every queued "Mark as read". A click also starts the
// "Mark replies read" workflow, but only for mailboxes the worker has no credential for.
export async function markMailboxes(env, { fallback = false, deps } = {}) {
  try {
    const result = await markPending(env, sql, deps);
    if (result.marked || result.missing || result.failed || result.other)
      console.log(JSON.stringify({ event: 'mark_read', ...result }));
    if (fallback && result.other) await dispatchWorkflow(env, 'mark_read', deps?.fetcher);
    return result;
  } catch (error) {
    console.error(JSON.stringify({ event: 'mark_read_failed', message: String(error?.message || error) }));
    return null;
  }
}

export default {
  async scheduled(event, env, ctx) {
    if (env.ROLLOUT_PAUSED === 'true') return;
    ctx.waitUntil(cleanupJobs(env, sql, updateJSON).catch(error => {
      console.error(JSON.stringify({ event: 'media_cleanup_failed', message: error.message }));
      throw error;
    }));
    // start sending approved mails as soon as an account's 24h cap frees up
    ctx.waitUntil(autoSend(env, sql, { now: event?.scheduledTime ?? Date.now() }).then(result => {
      if (result !== 'not this minute') console.log(JSON.stringify({ event: 'auto_send', result }));
    }).catch(error => {
      console.error(JSON.stringify({ event: 'auto_send_failed', message: error.message }));
    }));
    // the daily jobs (nightly discovery, reply check), on the worker's clock: GitHub's own
    // schedule ran them hours late
    ctx.waitUntil(dailyStarts(env, { now: event?.scheduledTime ?? Date.now() }));
    // retry "Mark as read" requests a click could not finish (mailbox unreachable at the time)
    if (new Date(event?.scheduledTime ?? Date.now()).getUTCMinutes() % RETRY_EVERY_MIN === 5)
      ctx.waitUntil(markMailboxes(env));
  },
  async fetch(req, env, ctx) {
    const path = new URL(req.url).pathname;
    if (env.ROLLOUT_PAUSED === 'true' && req.method === 'POST' && path.startsWith('/api/'))
      return json({error:'Deployment in progress. Please retry shortly.'},503);
    // Public R2 passthrough.
    if (path.startsWith("/media/")) {
      let key;
      try {
        key = decodeURIComponent(path.slice("/media/".length));
      } catch {
        return new Response("invalid media path", { status: 400 });
      }
      const obj = await env.MEDIA.get(key);
      if (!obj) return new Response("not found", { status: 404 });
      return new Response(obj.body, {
        headers: {
          "Content-Type": obj.httpMetadata?.contentType || "application/octet-stream",
          // manifests change (drafts get written); images are immutable per lead
          "Cache-Control": key.endsWith(".json") || key.startsWith("campaign/") ? "no-store" : /\/(?:preview|thumb)-[a-f0-9]{32}\.webp$/.test(key)
            ? "public, max-age=31536000, immutable" : "public, max-age=86400",
        },
      });
    }

    if (path.startsWith("/api/")) {
      let response;
      try {
        if (req.method === 'POST' && path === '/api/socials/save')
          response = json(await saveSocials(env, await readSocialRequestBody(req), sql));
        if (req.method === 'POST' && ['/api/draft/context','/api/draft/save','/api/draft/list'].includes(path))
          response = json(await draftRequest(req, env, sql, path.split('/').pop()));
        if (req.method === 'POST' && path === '/api/triage/save')
          response = json(await saveTriage(env, await req.json(), sql, getJSON));
        if (req.method === 'POST' && path === '/api/triage/get')
          response = json(await triageDetails(env, await req.json(), sql));
        if (req.method === 'POST' && path === '/api/queues') response = json(await queues(env, sql));
        if (req.method === 'POST' && path === '/api/email/save')
          response = json(await saveEmail(env, await req.json(), sql));
        if (req.method === 'POST' && path === '/api/workflows/runs')
          response = json(await workflowRuns(env, await req.json()));
        if (path === "/api/state") response = json(await state(env));
        if (path === "/api/replies" && req.method === "GET") response = json(await repliesList(env, sql, new URL(req.url).searchParams.get("part")));
        if (path === "/api/replies/thread" && req.method === "GET") response = json(await replyThread(env, new URL(req.url).searchParams.get("appid")));
        if (path === "/api/replies/search" && req.method === "GET") response = json(await searchReplies(env, new URL(req.url).searchParams.getAll("w")));
        if (path === "/api/address-test" && req.method === "GET") response = json(await addressHistory(env, sql, new URL(req.url).searchParams.get("email")));
        if (path === "/api/campaign" && req.method === "GET")
          response = new Response(await campaignList(env, sql, new URL(req.url).searchParams.get("part")), { headers: { "Content-Type": "application/json" } });
        if (path === "/api/campaign/mail" && req.method === "GET") {
          const lead = new URL(req.url).searchParams;
          response = json(await campaignMail(env, { strategy: lead.get("strategy"), id: lead.get("id") }, sql));
        }
        if (req.method === "POST" && path === "/api/campaign/queue") response = json(await campaignQueue(env, await req.json(), sql));
        if (req.method === "POST" && path === "/api/campaign/context") response = json(await campaignContext(env, await req.json(), sql));
        if (req.method === "POST" && path === "/api/campaign/research/save") response = json(await saveResearch(env, await req.json(), sql));
        if (req.method === "POST" && path === "/api/campaigns/save") response = json(await withCampaignSchema(env, sql, async () => saveCampaign(env, await req.clone().json(), sql)));
        if (req.method === "POST" && path === "/api/campaigns/import") response = json(await withCampaignSchema(env, sql, async () => importLeads(env, await req.clone().json(), sql)));
        if (req.method === "POST" && path === "/api/campaigns/templates") response = json(await campaignTemplates(env, await req.json(), sql));
        if (req.method === "POST" && path === "/api/campaigns/templates/save") response = json(await saveTemplates(env, await req.json(), sql));
        if (path === "/api/campaign/act" && req.method === "POST")
          response = json(await campaignAct(env, await req.json(), sql, { dispatch: workflow => dispatchWorkflow(env, workflow) }));
        if (path === "/api/replies/check" && req.method === "GET") response = json(await replyCheckStatus(env));
        if (path === "/api/act" && req.method === "POST") {
          const result = await act(env, await req.json());
          response = json(result);
          if (result.mailbox === 'queued' && ctx?.waitUntil) ctx.waitUntil(markMailboxes(env, { fallback: true }));
          if (result.cleanup === 'queued' && ctx?.waitUntil) {
            ctx.waitUntil(cleanupJobs(env, sql, updateJSON).catch(error =>
              console.error(JSON.stringify({ event: 'media_cleanup_deferred', message: error.message }))));
          }
        }
        response ||= json({ error: "not found" }, 404);
      } catch (e) {
        if (e?.refused) response = json({ error: e.message, refused: true }, 409);
        else {
          console.error(JSON.stringify({ event: 'api_failed', path, message: String(e.message || e) }));
          response = json({ error: String((e && e.message) || e) }, 500);
        }
      }
      return response;
    }

    // "/" (the page) is served by entry.js before this handler runs.
    return new Response("not found", { status: 404 });
  },
};

