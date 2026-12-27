// Shared by the tests: the answer of /api/campaign with its rows turned into leads, as the page does.
import { readFileSync } from 'node:fs';
import { campaignList } from './campaign.js';

const html = readFileSync(new URL('./public/index.html', import.meta.url), 'utf8');
const start = html.indexOf('const campRowsToLeads');
const campRowsToLeads = new Function(`${html.slice(start, html.indexOf('\n// The text of a mail', start))}; return campRowsToLeads;`)();

export async function campaignLeads(env, run) {
  const read = async part => JSON.parse(await campaignList(env, run, part));
  const first = await read(0);
  const more = await Promise.all(Array.from({ length: first.parts - 1 }, (_, i) => read(i + 1)));
  const { parts, marks, fields, rows, ...rest } = first;
  return { ...rest, leads: campRowsToLeads({ fields, rows: [rows, ...more.map(p => p.rows)].flat() }) };
}
