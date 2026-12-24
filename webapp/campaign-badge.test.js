// The New tab's number counts leads not mailed yet: new ones and ones whose address is being
// checked, not the ones marked not worth mailing, and it ignores completed campaigns.
import test from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import { readFileSync } from 'node:fs';

const html = readFileSync(new URL('./public/index.html', import.meta.url), 'utf8');
const source = html.slice(html.indexOf('<script>') + 8, html.lastIndexOf('load();'));
const emptyState = { index: {}, counts: {}, pending: [], passed: [], flagged: [], noMail: [], mail: [], triageReviews: {} };
const tick = async (n = 6) => { for (let i = 0; i < n; i++) await new Promise(resolve => setImmediate(resolve)); };

const lead = (id, mail_status, strategy = 'strategy19') => ({ strategy, id, studio: `S${id}`, mail_status });
const leads = [lead(1, 'New'), lead(2, 'New'), lead(3, 'Verifying'), lead(4, 'Accepted'), lead(5, 'Drafted'),
  lead(6, 'Sent'), lead(7, 'Rejected'), lead(8, 'New', 'strategy17'),
  { ...lead(9, 'New'), research_verdict: 'do_not_send', research_note: 'closed' }];
const campaigns = [{ strategy: 'strategy19', name: 'Strategy 19', status: 'Active' }, { strategy: 'strategy17', name: 'Old', status: 'Completed' }];

async function badge() {
  const count = { textContent: '' };
  const tabButton = { dataset: { tab: 'new' }, classList: { toggle() {} }, addEventListener() {}, querySelector: () => count };
  const el = () => ({ innerHTML: '', textContent: '', className: '', querySelectorAll: () => [] });
  const fetch = async (url) => ({ ok: true, status: 200, json: async () => (url === '/api/state' ? emptyState
    : url === '/api/campaign' ? { campaigns, leads } : url === '/api/replies' ? { conversations: [] } : {}) });
  const ctx = vm.createContext({ fetch, AbortSignal, URL, console, clearTimeout, Date, setTimeout: () => 0,
    localStorage: { getItem: () => null, setItem() {} }, Image: class {},
    document: { activeElement: null, querySelector: () => el(), querySelectorAll: s => (s === '.tab' ? [tabButton] : []), addEventListener() {} } });
  vm.runInContext(source, ctx);
  await vm.runInContext('load()', ctx); await vm.runInContext('loadCampaign()', ctx); await tick();
  vm.runInContext('render()', ctx); await tick();
  return count.textContent;
}

test('the New number counts leads to accept and in checking, not accepted, drafted, finished or advised-against ones', async () => {
  assert.equal(await badge(), 3);
});
