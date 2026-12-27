import { DatabaseSync } from 'node:sqlite';
import { REVIEW_SCHEMA, REVIEWS_SQL } from './reviews.js';
import { DIRECT_SCHEMA } from './direct.js';
import assert from "node:assert/strict";
import test from "node:test";

import {
  approveStmt, VIEW_SQL, homeCounts, sql, updateJSON, REPLIES_SQL, PREVIEW_CHARS, REPLY_PARTS, repliesList, replyThread, searchReplies, MARK_READ_SQL,
  MARK_CONVERSATION_READ_SQL, conversations, conversationStatus, hranaStmt,
} from "./worker.js";
import worker from "./worker.js";

test('social save HTTP route reaches guarded completion',async()=>{
  const original=globalThis.fetch;
  try {
    globalThis.fetch=async(_url,options)=>{
      assert.match(JSON.parse(options.body).requests[0].stmt.sql,/Socials_Data=\?,Require_Socials=0/);
      return Response.json({results:[{type:'ok',response:{result:{rows:[[{type:'integer',value:'1'}]]}}},{type:'ok'}]});
    };
    const socials={X:null,LinkedIn:null,Instagram:null,TikTok:null,Discord:null,Website:'https://example.invalid'};
    const r=await worker.fetch(new Request('https://review.test/api/socials/save',{method:'POST',body:JSON.stringify({appid:1,request_id:'a'.repeat(32),socials})}),{TURSO_URL:'https://db.invalid'});
    assert.equal(r.status,200);assert.deepEqual((await r.json()).socials,socials);
  }finally{globalThis.fetch=original;}
});

test('accept moves the game to Verifying and dispatches verify.yml; a failed dispatch reverts it', async () => {
  const original = globalThis.fetch;
  for (const ghStatus of [204, 500]) {
    const queries = [], github = [];
    globalThis.fetch = async (url, options) => {
      if (String(url).startsWith('https://api.github.com/')) { github.push(String(url)); return new Response(null, { status: ghStatus }); }
      const query = JSON.parse(options.body).requests[0].stmt.sql;
      queries.push(query);
      const rows = query.startsWith('SELECT Mail_status') ? [[{ type: 'text', value: 'Triaged' }, { type: 'text', value: 'pass' }, { type: 'text', value: 'seeded' }]]
        : query.includes("SET Mail_status='Verifying'") ? [[{ type: 'integer', value: '1' }]] : [];
      return Response.json({ results: [{ type: 'ok', response: { result: { rows } } }, { type: 'ok' }] });
    };
    try {
      const response = await worker.fetch(new Request('https://example/api/act', { method: 'POST', body: JSON.stringify({ action: 'accept', appid: 1 }) }),
        { TURSO_URL: 'libsql://example', TURSO_TOKEN: 'test', GH_REPO: 'o/r', GH_PAT: 'p' });
      assert.match(github[0], /verify\.yml\/dispatches$/);
      assert.ok(queries.some(q => q.includes("SET Mail_status='Verifying'")));
      if (ghStatus === 204) {
        assert.equal(response.status, 200);
        assert.deepEqual(await response.json(), { ok: true, verifying: [1] });
      } else {
        assert.equal(response.status, 500);
        assert.match((await response.json()).error, /could not start email verification/);
        assert.ok(queries.some(q => q.includes("SET Mail_status='Triaged' WHERE Mail_status='Verifying'")));
      }
    } finally { globalThis.fetch = original; }
  }
});

test('oversized deletion batches fail before touching storage', async () => {
  const response = await worker.fetch(new Request('https://example/api/act', { method: 'POST', body: JSON.stringify({ action: 'reject_all_irrelevant', appids: Array.from({length:10001}, (_,i)=>i+1) }) }), {});
  assert.equal(response.status, 500);
  assert.match((await response.json()).error, /at most 10000/);
});

test('confirmed rejection schedules cleanup without synchronous media deletion', async () => {
  const original = globalThis.fetch;
  const objects = { 'index.json': { 1: 'One_1', 2: 'Two_2' } };
  let deletedRows = false;
  globalThis.fetch = async (_url, options) => {
    const steps = JSON.parse(options.body).requests[0].batch.steps;
    assert.match(steps[1].stmt.sql, /INSERT INTO media_cleanup_jobs/);
    assert.match(steps[3].stmt.sql, /DELETE FROM newly_added/);
    assert.match(steps[4].stmt.sql, /DELETE FROM scrape_tracker/);
    deletedRows = true;
    return Response.json({ results: [{ type: 'ok', response: { result: { step_results: [{}, {}, {}, {}, {}, {}, {rows:[]}, {}, null], step_errors: [] } } }] });
  };
  try {
    const response = await worker.fetch(new Request('https://example/api/act', { method: 'POST', body: JSON.stringify({ action: 'reject_all_irrelevant', appids: [1] }) }), {
      TURSO_URL: 'libsql://example', TURSO_TOKEN: 'test', MEDIA: {
        get: async key => ({ etag: 'v1', json: async () => objects[key] }),
        list: async () => ({ objects: [{ key: 'One_1/img.png' }], truncated: false }),
        delete: async () => { throw new Error('must not delete media synchronously'); },
        put: async (key, value) => { objects[key] = JSON.parse(value); return { etag: 'v2' }; }
      }
    });
    assert.equal(response.status, 200); assert.equal(deletedRows, true);
    assert.deepEqual(objects['index.json'], { 1: 'One_1', 2: 'Two_2' });
  } finally { globalThis.fetch = original; }
});

test('transaction begin and commit errors are never reported as success', async () => {
  const original = globalThis.fetch;
  try {
    for (const failedStep of [0,3]) {
      globalThis.fetch = async () => {
        const errors = [null,null,null,null,null]; errors[failedStep] = { message: 'transaction failed' };
        return Response.json({ results: [{ type: 'ok', response: { result: { step_errors: errors, step_results: [{},{},{},{},null] } } }] });
      };
      await assert.rejects(sql({ TURSO_URL: 'libsql://example' }, [['DELETE FROM a'], ['DELETE FROM b']], true), /transaction failed/);
    }
  } finally { globalThis.fetch = original; }
});

test('dashboard state returns Home counts and the Pending, Passed, Flagged and Mail views', async () => {
  const originalFetch = globalThis.fetch;
  // games on their way, counts of the rest, reviews, senders, bounced, replies unread, socials of replies
  const issue = JSON.stringify({ email: 'x@y.co', reason: 'bounced 5.1.1', source: 'bounce' });
  const sets = [[
    // appid, state, decision, has email, name, release, developer's games, added, emails, issue, socials
    [1, 'Triaged', 'pass', 1, 'One', 'Coming soon', 3, null, null, null, null],
    [2, 'Triaged', 'flag', 1, null, 'Mar 26, 2027', 27, null, null, null, '{}'],
    [3, 'Triaged', 'pass', 0, 'Three', '', null, null, null, issue, null],
    [4, 'Pending', null, 0, null, null, null, '2026-12-01T10:00:00+05:30', null, null, null],
    [6, 'Drafted', null, 1, null, null, null, '2026-11-19 10:00:00', 'a@b.co', null, null],
    [8, 'Verifying', 'pass', 1, 'Eight', 'May 2027', 5, '2026-11-18 10:00:00', null, null, '{"X":"https://x.com/eight"}'],
    [9, 'Accepted', null, 1, null, null, null, '2026-11-20T09:47:54+05:30', 'studio@x.co', null, '{"X":"https://x.com/nine"}'],
    [10, 'Accepted', null, 1, null, null, null, null, null, null, null],
    [11, 'Scheduled', null, 1, null, null, null, '2026-11-21 10:00:00', 'z@x.co', null, null]],
    [['Sent', '', 1, 7], ['Invalid', '', 1, 1]],
    [[1, 'pass', 'Fits', 'Custom', '2026-11-09T00:00:00.000Z'], [2, 'flag', 'Does not fit', 'Custom', null]],
    [['a@x.co', 'google', 40, 'ok', null, 12]], [[3]], [[4]], [[70, '{"X":"https://x.com/seventy"}']], [], []];
  const cell = value => value === null ? { type: 'null' } : typeof value === 'number'
    ? { type: 'integer', value: String(value) } : { type: 'text', value };
  let statements;
  globalThis.fetch = async (_url, options) => {
    statements = JSON.parse(options.body).requests.filter(r => r.stmt).map(r => r.stmt.sql);
    return Response.json({ results: [...sets.map(rows => ({ type: 'ok', response: { result: {
      rows: rows.map(row => row.map(cell)) } } })), { type: 'ok' }] });
  };
  const objects = { 'index.json': { 1: 'One_1', 2: 'Two_2', 3: 'Three_3' } };
  const reads = [];
  try {
    const response = await worker.fetch(new Request('https://review.test/api/state'), {
      TURSO_URL: 'libsql://example', TURSO_TOKEN: 'test',
      MEDIA: { get: async key => { reads.push(key); return { json: async () => objects[key] }; } }
    });
    assert.equal(response.status, 200);
    const state = await response.json();
    assert.deepEqual(reads, ['index.json']);
    // one read of the games on their way (it was twelve over the same rows, and every row is billed)
    assert.deepEqual(statements.slice(0, 2), [VIEW_SQL.games, VIEW_SQL.counts]);
    assert.deepEqual(statements.slice(3, 7), [VIEW_SQL.senders, VIEW_SQL.bounced, VIEW_SQL.repliesUnread, VIEW_SQL.socials]);
    assert.deepEqual([state.pending, state.passed, state.flagged, state.noMail], [[4], [1, 3], [2], [3, 4]]);
    assert.deepEqual(state.mail, [{ appid: 6, emails: 'a@b.co' }]);
    assert.deepEqual(state.counts, { pending: 1, triaged: 3, passed: 2, flagged: 1, no_mail: 2, verifying: 1, accepted: 2, drafted: 1,
      scheduled: 1, sending: 0, sent: 7, replied: 0, invalid: 1, bounced: 3 });
    assert.deepEqual(state.verifying, [8]);
    assert.deepEqual(state.names, { 1: 'One', 3: 'Three', 8: 'Eight' });
    assert.deepEqual(state.releases, { 1: 'Coming soon', 2: 'Mar 26, 2027' });
    assert.equal(state.repliesUnread, 4);
    assert.deepEqual(state.scheduledGames, [{ appid: 11, emails: 'z@x.co', added_at: '2026-11-21 10:00:00' }]);
    assert.deepEqual(state.accepted, [{ appid: 9, emails: 'studio@x.co', added_at: '2026-11-20T09:47:54+05:30' }, { appid: 10, emails: '', added_at: null }]);
    assert.deepEqual(state.devGames, { 1: 3, 2: 27 });
    assert.deepEqual(state.issues, { 3: { email: 'x@y.co', reason: 'bounced 5.1.1', source: 'bounce', game: 'Three' } });
    assert.equal(state.pendingDrafts, true);
    assert.equal(state.scheduled, true);
    assert.deepEqual(state.triageReviews[1], { decision: 'pass', reason: 'Fits', criteria: 'Custom', reviewed_at: '2026-11-09T00:00:00.000Z' });
    assert.deepEqual(state.senders, [{ email: 'a@x.co', provider: 'google', daily_cap: 40, sent_24h: 12, status: 'ok', checked_at: null }]);
    assert.deepEqual(state.socials, { 9: { X: 'https://x.com/nine' }, 70: { X: 'https://x.com/seventy' } });
    assert.deepEqual(state.added, { 4: '2026-12-01T10:00:00+05:30', 9: '2026-11-20T09:47:54+05:30', 11: '2026-11-21 10:00:00' });
    for (const gone of ['triage', 'approval', 'nomail', 'untriaged', 'requireSocials']) assert.equal(gone in state, false, gone);
  } finally { globalThis.fetch = originalFetch; }
});

test('Home counts name every state, also the ones without games', () => {
  assert.deepEqual(homeCounts([['Sending', '', 1, 2], ['Replied', '', 1, 3], ['Scheduled', '', 1, 4]]),
    { pending: 0, triaged: 0, passed: 0, flagged: 0, no_mail: 0, verifying: 0, accepted: 0, drafted: 0, scheduled: 4, sending: 2, sent: 0, replied: 3, invalid: 0 });
});

test('dashboard actions refuse with 409 and a reason instead of silently succeeding', async () => {
  const original = globalThis.fetch;
  const media = { get: async key => key === 'index.json' ? { json: async () => ({ 7: 'G_7' }) }
      : { json: async () => ({ images: ['SpriteSheet_Screenshots.png'] }) }, head: async () => ({ size: 10 }) };
  const cases = [
    ['accept', [['Triaged', 'pass', 'no_email']], /Cannot accept 7: has no email\./],
    ['accept', [['Triaged', 'flag', 'seeded']], /Cannot accept 7: flagged in triage; Pass it first\./],
    ['accept', [['Pending', null, 'seeded']], /Cannot accept 7: not triaged yet\./],
    ['accept', [], /Cannot accept 7: game no longer exists\./],
    ['triage_pass', [], /Cannot pass 7: it is no longer Pending\./],
    ['pass', [], /Cannot pass 7: it is not a flagged Triaged game\./],
    ['flag', [], /Cannot flag 7: it is not a passed Triaged game\./],
  ];
  try {
    for (const [action, rows, message] of cases) {
      globalThis.fetch = async () => Response.json({ results: [{ type: 'ok', response: { result: {
        rows: rows.map(row => row.map(v => v === null ? { type: 'null' } : { type: 'text', value: v })) } } }, { type: 'ok' }] });
      const r = await worker.fetch(new Request('https://test/api/act', { method: 'POST', body: JSON.stringify({ action, appid: 7 }) }),
        { TURSO_URL: 'libsql://example', TURSO_TOKEN: 'test', MEDIA: media });
      assert.equal(r.status, 409, action);
      const body = await r.json();
      assert.equal(body.refused, true);
      assert.match(body.error, message);
    }
  } finally { globalThis.fetch = original; }
});

test('obsolete dashboard socials actions are rejected without external requests',async()=>{
  for(const body of [{action:'require_socials',appid:1,required:true},{action:'trigger',workflow:'socials'}]){
    const r=await worker.fetch(new Request('https://test/api/act',{method:'POST',body:JSON.stringify(body)}),{});
    assert.equal(r.status,500);
  }
});

test('Send click queues socials before dispatch, but Draft click never does',async()=>{
  const original=globalThis.fetch;
  try{
    for(const workflow of ['send','draft']){
      const calls=[];
      globalThis.fetch=async(url,options)=>{
        calls.push(String(url));
        if(String(url).includes('api.github.com'))return new Response(null,{status:204});
        const statement=JSON.parse(options.body).requests[0].stmt.sql;
        assert.match(statement,/Socials_Request_ID IS NULL/);
        assert.match(statement,/Mail_status='Scheduled'/);
        return Response.json({results:[{type:'ok',response:{result:{rows:[]}}},{type:'ok'}]});
      };
      const r=await worker.fetch(new Request('https://test/api/act',{method:'POST',body:JSON.stringify({action:'trigger',workflow})}),{TURSO_URL:'https://db.invalid',GH_REPO:'example/repo',GH_PAT:'synthetic'});
      assert.equal(r.status,200);
      assert.equal(calls.length,workflow==='send'?2:1);
      assert.ok(calls.at(-1).includes('api.github.com'));
    }
  }finally{globalThis.fetch=original;}
});

test("mail approval is one guarded database update", () => {
  assert.deepEqual(approveStmt(42), [
    "UPDATE scrape_tracker SET Mail_status='Scheduled' WHERE appid=? AND Mail_status='Drafted' AND scrape_status IN ('seeded','scraped')",
    42,
  ]);
});

test('triage save route writes eligible rows in one transaction and reports skips', async () => {
  const original = globalThis.fetch;
  let steps;
  globalThis.fetch = async (_url, options) => {
    steps = JSON.parse(options.body).requests[0].batch.steps;
    // BEGIN, criteria insert, update 1 (saved), update 2 (now ineligible), COMMIT, ROLLBACK
    return Response.json({ results: [{ type: 'ok', response: { result: {
      step_results: [{}, { rows: [] }, { rows: [[{ type: 'integer', value: '1' }]] }, { rows: [] }, {}, null], step_errors: [] } } }] });
  };
  try {
    const body = { criteria: ' Rubric ', results: [
      { appid: 1, decision: 'flag', reason: 'Too small' },
      { appid: 2, decision: 'pass', reason: 'Fits' },
      { appid: 3, decision: 'pass', reason: 'No media' }] };
    const r = await worker.fetch(new Request('https://review.internal/api/triage/save', { method: 'POST', body: JSON.stringify(body) }), {
      TURSO_URL: 'libsql://example', TURSO_TOKEN: 'test',
      MEDIA: { get: async key => key === 'index.json' ? { json: async () => ({ 1: 'One_1', 2: 'Two_2' }) } : null }
    });
    assert.equal(r.status, 200);
    const result = await r.json();
    assert.deepEqual(result.saved, [1]);
    assert.deepEqual(result.skipped.map(s => s.appid), [3, 2]);
    assert.equal(steps.length, 6);
    assert.match(steps[1].stmt.sql, /INSERT INTO triage_criteria/);
    assert.equal(steps[1].stmt.args[0].value, 'Rubric');
    assert.match(steps[2].stmt.sql, /SET Mail_status='Triaged'/);
    assert.match(steps[2].stmt.sql, /Mail_status='Pending' OR \(Mail_status='Triaged' AND triage_decision IS \?/);
    assert.deepEqual(steps[2].stmt.args.map(a => a.value), ['flag', 'Too small', 'Rubric', '1', 'flag', 'Too small', 'Rubric']);
  } finally { globalThis.fetch = original; }
});

test('triage save rejects malformed batches before touching the database', async () => {
  const original = globalThis.fetch;
  globalThis.fetch = async () => { throw new Error('database must not be called'); };
  try {
    const bad = [
      { criteria: '', results: [{ appid: 1, decision: 'flag', reason: 'x' }] },
      { criteria: 'c', results: [] },
      { criteria: 'c', results: [{ appid: 1, decision: 'kept', reason: 'x' }] },
      { criteria: 'c', results: [{ appid: 1, decision: 'flag', reason: 'x' }, { appid: 1, decision: 'pass', reason: 'y' }] },
      { criteria: 'c', results: [{ appid: -1, decision: 'flag', reason: 'x' }] },
    ];
    for (const body of bad) {
      const r = await worker.fetch(new Request('https://review.internal/api/triage/save', { method: 'POST', body: JSON.stringify(body) }), { MEDIA: { get: async () => null } });
      assert.equal(r.status, 500);
    }
  } finally { globalThis.fetch = original; }
});

test("sql uses a guarded transaction for multi-statement mutations", async () => {
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (_url, options) => {
    const body = JSON.parse(options.body);
    assert.equal(body.requests[0].type, "batch");
    const steps = body.requests[0].batch.steps;
    assert.equal(steps[0].stmt.sql, "BEGIN IMMEDIATE");
    assert.equal(steps.at(-2).stmt.sql, "COMMIT");
    assert.equal(steps.at(-1).stmt.sql, "ROLLBACK");
    return new Response(JSON.stringify({
      results: [{
        type: "ok",
        response: {
          result: {
            step_results: [{ rows: [] }, { rows: [[{ value: "1" }]] }, { rows: [] }, { rows: [] }, null],
            step_errors: [null, null, null, null, null],
          },
        },
      }, { type: "ok" }],
    }));
  };
  try {
    const rows = await sql(
      { TURSO_URL: "libsql://example", TURSO_TOKEN: "token" },
      [["DELETE FROM a WHERE id=?", 1], ["DELETE FROM b WHERE id=?", 1]],
      true,
    );
    assert.deepEqual(rows, [[['1']], []]);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("updateJSON retries a failed conditional write", async () => {
  let puts = 0;
  const media = {
    get: async () => ({ etag: `v${puts}`, json: async () => ({ keep: true }) }),
    put: async (_key, value) => {
      puts += 1;
      if (puts === 1) return null;
      assert.deepEqual(JSON.parse(value), { keep: true, added: true });
      return { etag: "done" };
    },
  };
  await updateJSON({ MEDIA: media }, "index.json", {}, (value) => ({ ...value, added: true }));
  assert.equal(puts, 2);
});

test("media is available without authentication", async () => {
  const env = {
    MEDIA: { get: async () => ({ body: "ok", httpMetadata: { contentType: "text/plain" } }) },
  };
  const response = await worker.fetch(new Request("https://example/media/a"), env);
  assert.equal(response.status, 200);
  assert.equal(await response.text(), "ok");
});

test("public API does not require or set an authentication cookie", async () => {
  const response = await worker.fetch(new Request("https://example/api/not-found"), {});
  assert.equal(response.status, 404);
  assert.equal(response.headers.get("set-cookie"), null);
});

test('replies list groups every message of a game into one conversation, in order', async () => {
  let asked;
  const row = (id, appid, when, status, body, direction, from = 'dev@x.co') => [id, String(appid), appid === 7 ? 'FixIt' : 'Other',
    'meshak@xrevise.cc', direction === 'out' ? 'Meshak' : 'Michal', from, 'Re: FixIt', when, status, body,
    direction === 'out' ? null : 'FixIt?', direction === 'out' ? null : 'hey', direction === 'out' ? null : '2026-11-12T12:30:34Z',
    '2026-11-22 10:00:00', direction];
  const run = async (_env, stmts) => { asked = stmts; return [[[JSON.stringify([   // SQLite answers with one JSON text
    [...row('<d1@x>', -3, '2026-11-18T09:00:00Z', 'unread', 'We are hiring.', 'in', 'jobs@studio.co').slice(0, 2), 'Studio Co',
      ...row('<d1@x>', -3, '2026-11-18T09:00:00Z', 'unread', 'We are hiring.', 'in', 'jobs@studio.co').slice(3), 'Strategy 12', 'Ann', 'jobs@studio.co'],
    row('<r2@x>', 7, '2026-11-21T09:00:00Z', 'unread', 'Thanks, looking now.', 'in'),
    row('<f@me>', 7, '2026-11-20T09:00:00Z', 'sent', 'Here is my portfolio', 'out', 'meshak@xrevise.cc'),
    row('<o@x>', 8, '2026-11-19T15:00:00Z', 'read', 'Hello', null),          // legacy row: no direction
    row('<r1@x>', 7, '2026-11-19T14:32:54Z', 'replied', 'Send me your portfolio.', 'in')])]],
    [['7', '2026-11-20T10:00:00Z', '2026-11-20T09:00:00Z', 'replied', null, 'sent portfolio']]]; };
  const { conversations: list } = await repliesList({}, run);
  // reads only: a CREATE TABLE in this request would wait for the database's write lock
  assert.deepEqual(asked, [[REPLIES_SQL, REPLY_PARTS, 0], [REVIEWS_SQL, REPLY_PARTS, 0]]);
  assert.equal(list[0].review.decision, 'replied');
  assert.equal(list[0].review_state, 'new_activity');                     // the studio wrote again after the review
  assert.equal(list[1].review, null);
  assert.equal(list[1].review_state, 'unreviewed');
  assert.match(REPLIES_SQL, /coalesce\(r\.direction,'in'\)/);
  assert.deepEqual(list.map(c => c.appid), [7, 8, -3]);                  // latest activity first
  const direct = list[2];                                                 // a hand-sent direct outreach mail
  assert.deepEqual([direct.kind, direct.game_name, direct.campaign, direct.contact, direct.outreach_email],
    ['direct', 'Studio Co', 'Strategy 12', 'Ann', 'jobs@studio.co']);
  assert.equal(list[0].kind, 'game');
  assert.equal(list[0].campaign, null);
  const fix = list[0];
  assert.deepEqual(fix.messages.map(m => [m.reply_id, m.direction]), [['<r1@x>', 'in'], ['<f@me>', 'out'], ['<r2@x>', 'in']]);
  assert.equal(fix.status, 'unread');
  assert.equal(fix.unread, 1);
  assert.ok(!('our_body' in fix));                                        // read when the conversation is opened
  assert.equal(fix.our_subject, 'FixIt?');
  assert.equal(fix.last_direction, 'in');
  assert.equal(list[1].messages[0].direction, 'in');
  assert.equal(list[1].status, 'read');
});

test('conversation status follows the latest message', () => {
  const m = (direction, status, when) => ({ direction, status, received_at: when });
  assert.equal(conversationStatus([m('in', 'unread', '1')]), 'unread');
  assert.equal(conversationStatus([m('in', 'read', '1')]), 'read');                         // your turn
  assert.equal(conversationStatus([m('in', 'replied', '1'), m('out', 'sent', '2')]), 'replied');
  assert.equal(conversationStatus([m('in', 'replied', '1')]), 'replied');                   // our answer not stored
  assert.equal(conversationStatus([m('in', 'replied', '1'), m('out', 'sent', '2'), m('in', 'read', '3')]), 'read');
  assert.equal(conversationStatus([m('in', 'read', '1'), m('out', 'sent', '2'), m('in', 'unread', '3')]), 'unread');
  assert.equal(conversationStatus([m('in', 'unread', '1'), m('out', 'sent', '2')]), 'unread');   // still unread inbound
  assert.deepEqual(conversations([]), []);
});

test('replies list creates its tables only when one is missing, then reads again', async () => {
  const calls = [];
  let created = false;
  const run = async (_env, stmts) => {
    calls.push(stmts.map(s => s[0]));
    if (stmts[0][0] === REVIEW_SCHEMA) { created = true; return [[], []]; }
    if (!created) throw new Error('SQLite error: no such table: reply_reviews');
    return [[], []];
  };
  const marked = async (env, stmts) => /change_marks/.test(stmts[0][0]) ? [[['games', 4], ['replies', 7]]] : run(env, stmts);
  assert.deepEqual(await repliesList({}, marked), { parts: REPLY_PARTS, marks: { games: 4, replies: 7, index: null }, conversations: [] });
  assert.deepEqual(calls, [[REPLIES_SQL, REVIEWS_SQL], [REVIEW_SCHEMA, DIRECT_SCHEMA], [REPLIES_SQL, REVIEWS_SQL]]);
  // any other failure is passed on untouched, with no table creation
  const failing = [];
  await assert.rejects(repliesList({}, async (_e, stmts) => { if (!/change_marks/.test(stmts[0][0])) failing.push(stmts.length); throw new Error('The operation was aborted due to timeout'); }), /aborted due to timeout/);
  assert.deepEqual(failing, [2]);
});

test('mark conversation read only changes unread studio messages of that game', () => {
  assert.match(MARK_CONVERSATION_READ_SQL, /SET status='read', mark_read_pending=1/);
  assert.match(MARK_CONVERSATION_READ_SQL, /WHERE appid=\? AND status='unread' AND coalesce\(direction,'in'\)='in'/);
  assert.match(VIEW_SQL.repliesUnread, /count\(DISTINCT appid\)/);
});

test('mark conversation read refuses when nothing is unread; otherwise it answers without calling GitHub', async () => {
  const original = globalThis.fetch;
  try {
    for (const [rows, expected] of [[[], 409], [[['<r@x>']], 200]]) {
      const calls = [];
      globalThis.fetch = async (url, options) => {
        calls.push(String(url));
        return Response.json({ results: [{ type: 'ok', response: { result: {
          rows: rows.map(r => r.map(v => ({ type: 'text', value: v }))) } } }, { type: 'ok' }] });
      };
      const r = await worker.fetch(new Request('https://test/api/act', { method: 'POST',
        body: JSON.stringify({ action: 'mark_conversation_read', appid: 7 }) }),
        { TURSO_URL: 'libsql://example', TURSO_TOKEN: 'test', GH_PAT: 'x', GH_REPO: 'o/r' });
      assert.equal(r.status, expected);
      assert.equal(calls.some(u => u.includes('github')), false);
      if (expected === 200) assert.deepEqual((await r.json()).marked, ['<r@x>']);
    }
  } finally { globalThis.fetch = original; }
});

test('mark read only changes an unread reply and queues it for the mailbox', () => {
  assert.match(MARK_READ_SQL, /SET status='read', mark_read_pending=1/);
  assert.match(MARK_READ_SQL, /WHERE reply_id=\? AND status='unread' RETURNING reply_id/);
});

test('socialsMap keeps only saved http(s) links and drops empty games', async () => {
  const { socialsMap } = await import('./worker.js');
  const out = socialsMap([
    ['5574450', JSON.stringify({ X: 'https://x.com/a', LinkedIn: null, Instagram: null, Discord: 'https://discord.gg/b', Website: 'javascript:alert(1)' })],
    ['1', JSON.stringify({ X: null, LinkedIn: null, Instagram: null, Discord: null, Website: null })],
    ['2', 'not json'],
    ['3', JSON.stringify({ X: null, LinkedIn: null, Instagram: null, TikTok: 'https://www.tiktok.com/@c', Discord: null, Website: null })],
  ]);
  assert.deepEqual(out, { 5574450: { X: 'https://x.com/a', Discord: 'https://discord.gg/b' }, 3: { TikTok: 'https://www.tiktok.com/@c' } });
  assert.match(VIEW_SQL.socials, /Socials_Data/);
});

test('null and undefined args go to Turso as SQL NULL, never the text "null"', () => {
  assert.deepEqual(hranaStmt(['Q', null, undefined, 5, 'x', 0, '']).args, [
    { type: 'null' }, { type: 'null' }, { type: 'integer', value: '5' }, { type: 'text', value: 'x' },
    { type: 'integer', value: '0' }, { type: 'text', value: '' }]);
});

test('the replies list has the start of each mail; one conversation and the search have all of it', async () => {
  const db = new DatabaseSync(':memory:');
  db.exec(`CREATE TABLE scrape_tracker(appid INTEGER PRIMARY KEY, game_name TEXT);
    CREATE TABLE mail_replies(reply_id TEXT PRIMARY KEY, appid INTEGER, mailbox TEXT, from_name TEXT, from_addr TEXT,
      subject TEXT, received_at TEXT, status TEXT, body TEXT, our_subject TEXT, our_body TEXT, our_sent_at TEXT, updated_at TEXT, direction TEXT);
    ${DIRECT_SCHEMA}; ${REVIEW_SCHEMA}; INSERT INTO scrape_tracker VALUES (7, 'FixIt'), (8, 'Other')`);
  const add = db.prepare("INSERT INTO mail_replies(reply_id, appid, received_at, status, body, our_subject, our_body, direction) VALUES (?,?,?,?,?,?,?,?)");
  const long = `${'a "quoted" line\n'.repeat(40)}ZEBRA at the end`;
  add.run('<1>', 7, '2026-12-01T10:00:00Z', 'read', long, 'hi', 'the whole pitch', 'in');
  add.run('<2>', 7, '2026-12-02T10:00:00Z', 'sent', 'short answer', null, null, 'out');
  add.run('<3>', 8, '2026-12-03T10:00:00Z', 'unread', null, null, null, 'in');
  const run = async (_env, stmts) => stmts.map(([query, ...args]) => db.prepare(query).all(...args).map(row => Object.values(row)));
  const parts = await Promise.all(Array.from({ length: REPLY_PARTS }, (_, part) => repliesList({}, run, String(part))));
  const list = parts.flatMap(p => p.conversations).sort((a, b) => b.appid - a.appid);
  for (const bad of ['-1', String(REPLY_PARTS), 'x', '1.5']) await assert.rejects(repliesList({}, run, bad), /no such part/);
  assert.deepEqual(list.map(c => [c.appid, c.our_subject, 'our_body' in c]), [[8, null, false], [7, 'hi', false]]);
  assert.deepEqual(list[1].messages.map(m => [m.body, m.cut]), [[long.slice(0, PREVIEW_CHARS), true], ['short answer', undefined]]);
  assert.deepEqual(await replyThread({}, '7', run), { our_body: 'the whole pitch',
    messages: [{ reply_id: '<1>', body: long }, { reply_id: '<2>', body: 'short answer' }] });
  assert.deepEqual(await replyThread({}, 99, run), { our_body: null, messages: [] });
  await assert.rejects(replyThread({}, 'x', run), /invalid appid/);
  assert.deepEqual(await searchReplies({}, ['Zebra', 'SHORT', '100%', ''], run), { words: { zebra: [7], short: [7], '100%': [] } });
  assert.deepEqual(await searchReplies({}, [], run), { words: {} });
});
