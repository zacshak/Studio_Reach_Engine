import test from 'node:test';
import assert from 'node:assert/strict';
import { registerCampaignTools } from './campaign.js';

function setup(respond = () => ({ ok: true })) {
  const tools = {}, prompts = {}, calls = [];
  const server = { registerTool: (name, meta, fn) => { tools[name] = { meta, fn }; }, registerPrompt: (name, meta, fn) => { prompts[name] = fn; } };
  const env = { REVIEW: { fetch: async request => {
    const body = await request.json();
    calls.push([new URL(request.url).pathname, body]);
    const value = respond(body);
    return new Response(JSON.stringify(value.body ?? value), { status: value.status ?? 200 });
  } } };
  registerCampaignTools(server, env);
  return { tools, prompts, calls };
}

test('the four campaign tools call the review backend, and only the two save tools write', async () => {
  const { tools, calls } = setup();
  assert.deepEqual(Object.keys(tools), ['list_campaign_queue', 'get_campaign_context', 'save_campaign_research', 'save_campaign_draft']);
  assert.deepEqual(Object.values(tools).map(t => t.meta.annotations.readOnlyHint), [true, true, false, false]);
  for (const t of Object.values(tools)) assert.equal(t.meta.annotations.destructiveHint, false);
  await tools.list_campaign_queue.fn({ count: 5 });
  await tools.get_campaign_context.fn({ strategy: 'strategy18', id: 7 });
  await tools.save_campaign_research.fn({ strategy: 'strategy18', id: 7, verdict: 'ok', activity: 'x'.repeat(30), fits: [2] });
  await tools.save_campaign_draft.fn({ strategy: 'strategy18', id: 7, subject: 's', body: 'b'.repeat(50) });
  assert.deepEqual(calls.map(c => c[0]), ['/api/campaign/queue', '/api/campaign/context', '/api/campaign/research/save', '/api/campaign/act']);
  assert.equal(calls[3][1].action, 'save_draft');
});

test('a backend refusal is returned as a tool error with its reason', async () => {
  const { tools } = setup(() => ({ status: 409, body: { error: 'a draft needs research saved in the last 7 days', refused: true } }));
  const out = await tools.save_campaign_draft.fn({ strategy: 'strategy18', id: 7, subject: 's', body: 'b'.repeat(50) });
  assert.equal(out.isError, true);
  assert.match(out.content[0].text, /research saved in the last 7 days/);
});

test('the prompt tells the agent to research first and never to send', () => {
  const { prompts } = setup();
  const text = prompts.campaign_research_and_draft({ count: '12' }).messages[0].content.text;
  assert.match(text, /list_campaign_queue \(count 12\)/);
  assert.match(text, /Do not approve, reject or send/);
});
