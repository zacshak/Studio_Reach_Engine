import { z } from 'zod';
import { review } from './workflow.js';

// Campaign leads (not Steam games). The review Worker holds the rules: research must be saved
// before a draft, and it chooses the mail template. Each campaign has its own templates, brief
// and procedure; get_campaign_context returns them for the lead.
const strategy = z.string().regex(/^[a-z0-9_-]{1,40}$/i);
const id = z.number().int().positive().max(Number.MAX_SAFE_INTEGER);
const READ = { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false };
const WRITE = { readOnlyHint: false, destructiveHint: false, idempotentHint: true, openWorldHint: false };

export function registerCampaignTools(server, env) {
  const tool = (name, description, inputSchema, annotations, path, shape = args => args) =>
    server.registerTool(name, { description, inputSchema, annotations }, async args => {
      try { return { content: [{ type: 'text', text: JSON.stringify(await review(env, path, shape(args))) }] }; }
      catch (error) { return { isError: true, content: [{ type: 'text', text: error.message }] }; }
    });
  tool('list_campaign_queue',
    'Campaign leads (not Steam games) in Accepted, across all campaigns: needs_research (no research in the last 7 days), ready_to_draft (researched, template chosen) and waiting_on_owner. Returns the procedure to follow. Read-only.',
    { count: z.number().int().min(1).max(25).default(10) }, READ, '/api/campaign/queue');
  tool('get_campaign_context',
    'One campaign lead: its campaign (name and brief), its fields, verified To and Cc, every address found, the full research write-up, whether it needs research, and (once researched) the mail template chosen for it. Use before researching and again before drafting. Read-only.',
    { strategy, id }, READ, '/api/campaign/context');
  tool('save_campaign_research',
    'Save what you found about an Accepted campaign lead, mainly its last 30 days. activity is markdown bullets with dates and source links (no # or ## headings); it is appended to the write-up. verdict: ok, no_recent_activity or do_not_send (needs note). fits: the template numbers the lead honestly qualifies for (templates_overview in its context lists them). The server chooses the template and returns it. Never sends or rejects anything.',
    { strategy, id, verdict: z.enum(['ok', 'no_recent_activity', 'do_not_send']), activity: z.string().min(20).max(12000),
      fits: z.array(z.number().int().min(1).max(20)).max(20).default([]), note: z.string().max(300).optional() },
    WRITE, '/api/campaign/research/save');
  tool('save_campaign_draft',
    'Save the mail written from the chosen template for a researched campaign lead. Refused without research from the last 7 days, or if a template slot or angle bracket remains. Moves the lead to Drafted for the owner to review. Never sends email.',
    { strategy, id, subject: z.string().min(1).max(200), body: z.string().min(40).max(6000) },
    WRITE, '/api/campaign/act', args => ({ action: 'save_draft', ...args }));
  server.registerPrompt('campaign_research_and_draft', {
    title: 'Research and draft campaign mails',
    description: 'Research Accepted campaign studios (last 30 days), then draft each mail from the template chosen for it. Drafts land in Drafted for review; nothing is sent.',
    argsSchema: { count: z.string().regex(/^\d+$/).describe('How many studios to handle, e.g. 10') },
  }, ({ count }) => ({ messages: [{ role: 'user', content: { type: 'text', text:
    `Research and draft campaign mails for up to ${count} studios with the sre-database MCP tools. Call list_campaign_queue (count ${Math.min(Number(count), 25)}) and follow the procedure it returns, one studio at a time: needs_research first, then ready_to_draft. Do not approve, reject or send anything. Finish with a report: drafted, left for the owner (with the reason), and skipped (with the reason).` } }] }));
}
