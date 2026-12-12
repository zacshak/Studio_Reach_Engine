// Daily reply check, started by the worker's clock.
//
// The "Review replies" workflow used to start from GitHub's own schedule, which ran it 9 to 15
// hours late or skipped it. The worker's cron is on time, so it starts the workflow instead:
// every CHECK_EVERY_MIN minutes it looks at the latest run, and if none was started since the
// last daily mark (REVIEW_AT_UTC) it dispatches one. A run started by hand after the mark
// counts, so the check never runs twice for one day. Set REPLY_CHECK to 'off' to disable.
import { dispatchWorkflow } from './agent-actions.js';

export const REVIEW_AT_UTC = { hour: 18, minute: 30 };   // 00:00 IST, the time the schedule had
export const CHECK_EVERY_MIN = 10;
const CHECK_MINUTE = 2;                                    // offset from auto-send's minute 0

// The most recent daily mark at or before `now` (ms).
export function lastMark(now) {
  const day = new Date(now);
  const mark = Date.UTC(day.getUTCFullYear(), day.getUTCMonth(), day.getUTCDate(), REVIEW_AT_UTC.hour, REVIEW_AT_UTC.minute);
  return mark <= now ? mark : mark - 86400000;
}

async function latestRun(env, fetcher) {
  const r = await fetcher(`https://api.github.com/repos/${env.GH_REPO}/actions/workflows/review-mails.yml/runs?per_page=1`, {
    headers: { Authorization: `Bearer ${env.GH_PAT}`, Accept: 'application/vnd.github+json', 'User-Agent': 'sre-review-worker' },
    signal: AbortSignal.timeout(20000) });
  if (!r.ok) throw new Error(`github ${r.status}: ${(await r.text()).slice(0, 200)}`);
  return (await r.json()).workflow_runs?.[0] || null;
}

// Returns what it decided, for logs and tests.
export async function dailyReplyCheck(env, { now = Date.now(), fetcher = fetch } = {}) {
  if (env.REPLY_CHECK === 'off') return 'disabled';
  if (new Date(now).getUTCMinutes() % CHECK_EVERY_MIN !== CHECK_MINUTE) return 'not this minute';
  const last = await latestRun(env, fetcher);
  if (last && Date.parse(last.created_at) >= lastMark(now)) return 'already ran today';
  if (last && last.status !== 'completed') return 'a run is still active';
  await dispatchWorkflow(env, 'replies', fetcher);
  return 'started';
}
