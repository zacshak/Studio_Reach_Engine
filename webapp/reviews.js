// Reply reviews: one record per conversation (game) saying it was looked at, what was decided,
// and up to which message. A later scan only needs the conversations with a studio message newer
// than `reviewed_through`, plus follow-ups whose date has come. See WORKFLOW.md "Reply reviews".
import { Refused } from './agent-actions.js';

export const REVIEW_SCHEMA = `CREATE TABLE IF NOT EXISTS reply_reviews (
  appid INTEGER PRIMARY KEY,
  reviewed_at TEXT NOT NULL,
  reviewed_through TEXT NOT NULL,
  decision TEXT NOT NULL CHECK (decision IN ('replied','skipped','no_action','follow_up')),
  follow_up_after TEXT,
  note TEXT
)`;

// replied: we answered · skipped: chose not to answer (e.g. unpaid offer) · no_action: nothing to answer
// (auto-reply, polite no, we already wrote last) · follow_up: nudge them on or after follow_up_after
export const REVIEW_DECISIONS = ['replied', 'skipped', 'no_action', 'follow_up'];
export const REVIEWS_SQL = 'SELECT appid, reviewed_at, reviewed_through, decision, follow_up_after, note FROM reply_reviews WHERE abs(appid) % ? = ?';

// reviewed_through defaults to the newest stored message of that game (the review covers everything
// seen so far). GROUP BY yields no row for a game with no conversation, so the upsert is a no-op
// there. (Turso's parser rejects HAVING without GROUP BY, so don't use that form.)
export const SAVE_REVIEW_SQL = `INSERT INTO reply_reviews (appid, reviewed_at, reviewed_through, decision, follow_up_after, note)
  SELECT ?, strftime('%Y-%m-%dT%H:%M:%SZ','now'), coalesce(?, max(received_at)), ?, ?, ?
  FROM mail_replies WHERE appid=? GROUP BY appid
  ON CONFLICT(appid) DO UPDATE SET reviewed_at=excluded.reviewed_at, reviewed_through=excluded.reviewed_through,
    decision=excluded.decision, follow_up_after=excluded.follow_up_after, note=excluded.note
  RETURNING appid, reviewed_at, reviewed_through, decision, follow_up_after, note`;

const ISO = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$/;
const DAY = /^\d{4}-\d{2}-\d{2}$/;
const MAX_BATCH = 200;

export function reviewMap(rows) {
  const out = {};
  for (const [appid, reviewed_at, reviewed_through, decision, follow_up_after, note] of rows || [])
    out[Number(appid)] = { reviewed_at, reviewed_through, decision, follow_up_after: follow_up_after || null, note: note || null };
  return out;
}

// What a scan should do with this conversation:
// unreviewed · new_activity (a studio message after the review) · follow_up_due · reviewed (nothing to do)
export function reviewState(conversation, review, today = new Date().toISOString().slice(0, 10)) {
  if (!review) return 'unreviewed';
  const through = Date.parse(review.reviewed_through || '') || 0;
  const newer = (conversation.messages || []).some(m => m.direction !== 'out' && (Date.parse(m.received_at || '') || 0) > through);
  if (newer) return 'new_activity';
  if (review.decision === 'follow_up' && review.follow_up_after && review.follow_up_after <= today) return 'follow_up_due';
  return 'reviewed';
}

function checkReview(r) {
  const appid = r?.appid;
  // a game (> 0) or a direct outreach mail (< 0, see direct.js)
  if (!Number.isSafeInteger(appid) || appid === 0) throw new Refused('Each review needs a valid appid.');
  if (!REVIEW_DECISIONS.includes(r.decision)) throw new Refused(`decision must be one of ${REVIEW_DECISIONS.join(', ')}.`);
  const note = r.note == null || r.note === '' ? null : r.note;
  if (note !== null && (typeof note !== 'string' || note.length > 500)) throw new Refused('note must be text of at most 500 characters.');
  const after = r.follow_up_after == null || r.follow_up_after === '' ? null : r.follow_up_after;
  if (r.decision === 'follow_up' ? !(typeof after === 'string' && DAY.test(after) && !Number.isNaN(Date.parse(after)))
                                 : after !== null)
    throw new Refused('follow_up_after (YYYY-MM-DD) is required for follow_up and only allowed there.');
  const through = r.reviewed_through == null || r.reviewed_through === '' ? null : r.reviewed_through;
  if (through !== null && !(typeof through === 'string' && ISO.test(through)))
    throw new Refused('reviewed_through must be an ISO time like 2026-12-05T10:00:00Z.');
  return { appid, decision: r.decision, note, after, through };
}

// body: {appid, decision, note?, follow_up_after?, reviewed_through?} or {reviews: [those, ...]}
export async function saveReviews(env, body, sql) {
  const list = Array.isArray(body?.reviews) ? body.reviews : [body];
  if (!list.length || list.length > MAX_BATCH) throw new Refused(`Send between 1 and ${MAX_BATCH} reviews.`);
  const checked = list.map(checkReview);
  if (new Set(checked.map(r => r.appid)).size !== checked.length) throw new Refused('Each appid may appear only once.');
  const results = await sql(env, [[REVIEW_SCHEMA], ...checked.map(r =>
    [SAVE_REVIEW_SQL, r.appid, r.through, r.decision, r.after, r.note, r.appid])]);
  const saved = {}, missing = [];
  checked.forEach((r, i) => {
    const rows = results[i + 1] || [];
    if (rows.length) Object.assign(saved, reviewMap(rows)); else missing.push(r.appid);
  });
  if (!Object.keys(saved).length) throw new Refused('None of those games has a conversation to review.');
  return { ok: true, saved, missing };
}
