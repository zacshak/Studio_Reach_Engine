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

export const CAMPAIGN_FIELDS = ['strategy', 'id', 'studio', 'best_email', 'email_type', 'emails_found', 'website',
  'what_they_make', 'platforms', 'state', 'registered', 'registered_date', 'steam_game', 'linkedin', 'founders',
  'status', 'flags', 'details_key', 'details_url'];
const NUMBERS = new Set(['id', 'emails_found']);

export const CAMPAIGN_SQL = `SELECT ${CAMPAIGN_FIELDS.join(', ')} FROM research_campaign ORDER BY strategy, id`;

export async function campaignList(env, run) {
  const [rows] = await readWithSchema(env, run, [CAMPAIGN_SCHEMA], [[CAMPAIGN_SQL]]);
  return {
    leads: rows.map(row => Object.fromEntries(CAMPAIGN_FIELDS.map((k, i) =>
      [k, row[i] == null ? null : NUMBERS.has(k) ? Number(row[i]) : row[i]]))),
  };
}
