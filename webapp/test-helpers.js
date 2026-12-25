// Shared by the tests: the answer of /api/campaign with its rows turned into leads, as the page does.
import { readFileSync } from 'node:fs';
import { campaignList, CAMPAIGN_PARTS } from './campaign.js';

const html = readFileSync(new URL('./public/index.html', import.meta.url), 'utf8');
const start = html.indexOf('const campRowsToLeads');
const campRowsToLeads = new Function(`${html.slice(start, html.indexOf('\n// The text of a mail', start))}; return campRowsToLeads;`)();

export async function campaignLeads(env, run) {
  const [first, ...more] = await Promise.all(Array.from({ length: CAMPAIGN_PARTS }, async (_, part) => JSON.parse(await campaignList(env, run, part))));
  const { parts, fields, rows, ...rest } = first;
  return { ...rest, leads: campRowsToLeads({ fields, rows: [rows, ...more.map(p => p.rows)].flat() }) };
}
