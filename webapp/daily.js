// Jobs started by the worker's clock: the daily ones, and the quick reply check every 10 minutes.
//
// The reply check and the nightly discovery used to start from GitHub's own schedule, which
// ran them 5 to 15 hours late or skipped them. The worker's cron is on time, so it starts
// those workflows instead. Every CHECK_EVERY_MIN minutes, for each job, it reads the latest
// run; if none was started since the job's daily mark it dispatches one.
//   - A run started by hand after the mark counts, so a job never runs twice for one day.
//   - A refused dispatch is tried again on the next tick, for up to `window` hours after the
//     mark. Past that the day is skipped, so a long outage never starts a night job at noon.
//   - Set the job's `flag` variable to 'off' to stop the worker starting it.
import { dispatchWorkflow, latestRun, WORKFLOWS } from './agent-actions.js';

// Times are UTC. IST is UTC+5:30.
export const DAILY_JOBS = [
  { workflow: 'discover', hour: 19, minute: 30, window: 4, flag: 'NIGHTLY_DISCOVERY' },   // 01:00 IST
  { workflow: 'replies', hour: 0, minute: 30, window: 12, flag: 'REPLY_CHECK' },           // 06:00 IST
];
export const CHECK_EVERY_MIN = 10;
const CHECK_MINUTE = 2;                    // offset from auto-send's minute 0

// The job's most recent daily mark at or before `now` (ms).
export function lastMark(job, now) {
  const day = new Date(now);
  const mark = Date.UTC(day.getUTCFullYear(), day.getUTCMonth(), day.getUTCDate(), job.hour, job.minute);
  return mark <= now ? mark : mark - 86400000;
}

// One job. Returns what it decided, for logs and tests.
export async function dailyStart(env, job, { now = Date.now(), fetcher = fetch } = {}) {
  if (env[job.flag] === 'off') return 'disabled';
  if (new Date(now).getUTCMinutes() % CHECK_EVERY_MIN !== CHECK_MINUTE) return 'not this minute';
  const mark = lastMark(job, now);
  if (now - mark > job.window * 3600000) return 'outside the start window';
  const last = await latestRun(env, WORKFLOWS[job.workflow], fetcher);
  if (last && Date.parse(last.created_at) >= mark) return 'already ran today';
  if (last && last.status !== 'completed') return 'a run is still active';
  await dispatchWorkflow(env, job.workflow, fetcher);
  return 'started';
}

// The quick reply check (reply-watch.yml): every WATCH_EVERY_MIN minutes, unless a reply check
// is still running. It reads only the mail that arrived since the last check, so a run is
// short. Set REPLY_WATCH to 'off' to stop the worker starting it; the nightly check stays.
export const WATCH_EVERY_MIN = 10;
const WATCH_MINUTE = 7;                    // offset from auto-send (0), the daily jobs (2), mark-read (5)

export async function replyWatchStart(env, { now = Date.now(), fetcher = fetch } = {}) {
  if (env.REPLY_WATCH === 'off') return 'disabled';
  if (new Date(now).getUTCMinutes() % WATCH_EVERY_MIN !== WATCH_MINUTE) return 'not this minute';
  for (const workflow of ['reply_watch', 'replies']) {
    const last = await latestRun(env, WORKFLOWS[workflow], fetcher);
    if (last && last.status !== 'completed') return 'a run is still active';
  }
  await dispatchWorkflow(env, 'reply_watch', fetcher);
  return 'started';
}

// Every job; one failing does not stop the others. Logs only what is worth reading.
export async function dailyStarts(env, options = {}, log = console) {
  const quiet = new Set(['not this minute', 'already ran today', 'outside the start window', 'disabled']);
  for (const job of DAILY_JOBS) {
    try {
      const result = await dailyStart(env, job, options);
      if (!quiet.has(result)) log.log(JSON.stringify({ event: 'daily_start', workflow: job.workflow, result }));
    } catch (error) {
      log.error(JSON.stringify({ event: 'daily_start_failed', workflow: job.workflow, message: String(error?.message || error) }));
    }
  }
  try {
    const result = await replyWatchStart(env, options);
    if (!quiet.has(result) && result !== 'started') log.log(JSON.stringify({ event: 'reply_watch', result }));
  } catch (error) {
    log.error(JSON.stringify({ event: 'reply_watch_failed', message: String(error?.message || error) }));
  }
}
