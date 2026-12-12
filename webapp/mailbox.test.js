import assert from 'node:assert/strict';
import test from 'node:test';

import {
  Imap, markSeen, markPending, replyFolders, fernetDecrypt, fernetEncrypt, passwords,
  PENDING_SQL, PROVIDERS_SQL, CLEAR_SQL, backendFor, googleAccessToken, markSeenGmail,
} from './mailbox.js';
import worker, { markMailboxes } from './worker.js';

const enc = new TextEncoder();
const GMAIL = { INBOX: '\\HasNoChildren', '"[Gmail]/Sent Mail"': '\\HasNoChildren \\Sent', '"[Gmail]/Spam"': '\\HasNoChildren \\Junk' };
const OUTLOOK = { INBOX: '\\HasNoChildren', '"Sent Items"': '\\HasNoChildren \\Sent', '"Junk Email"': '\\HasNoChildren \\Junk' };
const mail = (from, id, { fold = false } = {}) => ({ from, seen: false,
  header: fold ? `Message-ID:\r\n ${id}\r\n\r\n` : `Message-ID: ${id}\r\n\r\n` });

// A small IMAP server on an in-memory duplex stream: enough of Gmail and Exchange Online for
// the mark-as-read procedure. Bytes arrive split at awkward places on purpose.
function fakeServer({ layout = GMAIL, boxes = {}, password = 'pw', token = 'tok', greeting = '* OK ready', stall = null } = {}) {
  const state = { log: [], closed: false, selected: null, user: null, layout, boxes };
  let push;
  const readable = new ReadableStream({ start(controller) { push = (text) => {
    const bytes = enc.encode(text);                       // split every reply in three chunks
    const a = Math.floor(bytes.length / 3), b = Math.floor(2 * bytes.length / 3);
    for (const part of [bytes.subarray(0, a), bytes.subarray(a, b), bytes.subarray(b)]) if (part.length) controller.enqueue(part);
  }; } });
  let buffer = '', authTag = null;
  const handle = (line) => {
    state.log.push(line);
    if (authTag) {
      const tag = authTag; authTag = null;
      const text = atob(line);
      if (text === `user=${state.wantUser}\x01auth=Bearer ${token}\x01\x01`) { state.user = state.wantUser; return push(`${tag} OK authenticated\r\n`); }
      state.failing = tag;
      return push('+ eyJzdGF0dXMiOiI0MDAifQ==\r\n');
    }
    if (state.failing) { const tag = state.failing; state.failing = null; return push(`${tag} NO AUTHENTICATE failed\r\n`); }
    const [, tag, command, rest = ''] = /^(\S+) (\S+) ?(.*)$/.exec(line);
    const verb = command.toUpperCase();
    if (stall === verb) return;                            // never answers
    if (verb === 'LOGIN') {
      const [, user, pass] = /^"([^"]*)" "([^"]*)"$/.exec(rest);
      if (pass !== password) return push(`${tag} NO [AUTHENTICATIONFAILED] Invalid credentials\r\n`);
      state.user = user;
      return push(`${tag} OK logged in\r\n`);
    }
    if (verb === 'AUTHENTICATE') { authTag = tag; return push('+ \r\n'); }
    if (verb === 'LIST') return push(Object.entries(layout).map(([name, flags]) => `* LIST (${flags}) "/" ${name}\r\n`).join('') + `${tag} OK done\r\n`);
    if (verb === 'SELECT') {
      if (!(rest in layout)) return push(`${tag} NO no such folder\r\n`);
      state.selected = rest;
      return push(`* ${(boxes[rest] || []).length} EXISTS\r\n${tag} OK [READ-WRITE] selected\r\n`);
    }
    const box = boxes[state.selected] || [];
    if (verb === 'SEARCH') {
      const addr = /^FROM "([^"]*)"$/.exec(rest)[1];
      const hits = box.map((m, i) => (m.from === addr ? i + 1 : 0)).filter(Boolean);
      return push(`* SEARCH${hits.map(n => ' ' + n).join('')}\r\n${tag} OK done\r\n`);
    }
    if (verb === 'FETCH') {
      const numbers = rest.split(' ')[0].split(',').map(Number);
      return push(numbers.map(n => {
        const header = box[n - 1].header;
        return `* ${n} FETCH (BODY[HEADER.FIELDS (MESSAGE-ID)] {${header.length}}\r\n${header})\r\n`;
      }).join('') + `${tag} OK done\r\n`);
    }
    if (verb === 'STORE') {
      const [numbers, what, flags] = rest.split(' ');
      assert.equal(`${what} ${flags}`, '+FLAGS (\\Seen)');
      for (const n of numbers.split(',')) box[Number(n) - 1].seen = true;
      return push(numbers.split(',').map(n => `* ${n} FETCH (FLAGS (\\Seen))\r\n`).join('') + `${tag} OK done\r\n`);
    }
    if (verb === 'LOGOUT') return push(`* BYE\r\n${tag} OK bye\r\n`);
    return push(`${tag} BAD unknown\r\n`);
  };
  const writable = new WritableStream({ write(chunk) {
    buffer += new TextDecoder().decode(chunk);
    for (let at; (at = buffer.indexOf('\r\n')) >= 0;) { const line = buffer.slice(0, at); buffer = buffer.slice(at + 2); handle(line); }
  } });
  queueMicrotask(() => push(`${greeting}\r\n`));
  return { state, socket: { readable, writable, close: async () => { state.closed = true; } } };
}

// sql() stand-in: answers the queue and provider reads, records everything else.
function fakeSql({ pending = [], providers = [], token = null } = {}) {
  const writes = [];
  const sql = async (_env, stmts) => stmts.map(([text, ...args]) => {
    if (text === PENDING_SQL) return pending;
    if (text === PROVIDERS_SQL) return providers;
    if (text.startsWith('SELECT token_enc')) return token ? [[token]] : [];
    writes.push([text, ...args]);
    return [];
  });
  return { sql, writes };
}
const quiet = { log() {}, error() {} };

test('finds the reply by sender and Message-ID and sets only its read flag (Gmail)', async () => {
  const boxes = { INBOX: [mail('dev@game.test', '<other@game.test>'), mail('dev@game.test', '<reply.1@game.test>'), mail('x@y.test', '<reply.1@game.test>')] };
  const { socket, state } = fakeServer({ boxes });
  const imap = new Imap(socket);
  await imap.greeting();
  await imap.must('LOGIN "me@gmail.com" "pw"');
  const out = await markSeen(imap, [{ reply_id: '<reply.1@game.test>', from_addr: 'dev@game.test' }]);
  await imap.close();
  assert.deepEqual(out, { done: ['<reply.1@game.test>'], missing: [] });
  assert.deepEqual(boxes.INBOX.map(m => m.seen), [false, true, false]);
  assert.ok(state.log.some(l => l.endsWith('STORE 2 +FLAGS (\\Seen)')));
  assert.ok(state.log.every(l => !/EXPUNGE|DELETE|APPEND|COPY|MOVE/i.test(l)));
  assert.equal(state.closed, true);
});

test('finds a reply that sits in spam, with a folded Message-ID header (Outlook)', async () => {
  const boxes = { INBOX: [], '"Junk Email"': [mail('dev@game.test', '<reply.1@game.test>', { fold: true })] };
  const { socket } = fakeServer({ layout: OUTLOOK, boxes });
  const imap = new Imap(socket);
  await imap.greeting();
  const out = await markSeen(imap, [{ reply_id: '<reply.1@game.test>', from_addr: 'dev@game.test' }]);
  assert.deepEqual(out.done, ['<reply.1@game.test>']);
  assert.equal(boxes['"Junk Email"'][0].seen, true);
});

test('reports a reply that is gone and flags nothing', async () => {
  const boxes = { INBOX: [mail('dev@game.test', '<other@game.test>')] };
  const { socket, state } = fakeServer({ boxes });
  const imap = new Imap(socket);
  await imap.greeting();
  const out = await markSeen(imap, [{ reply_id: '<reply.1@game.test>', from_addr: 'dev@game.test' }, { reply_id: '<no.sender@x>', from_addr: '' }]);
  assert.deepEqual(out, { done: [], missing: ['<reply.1@game.test>', '<no.sender@x>'] });
  assert.equal(boxes.INBOX[0].seen, false);
  assert.ok(state.log.every(l => !/ STORE /.test(l)));
});

test('reply folders: INBOX plus the junk folder by flag or by name', () => {
  const list = (lines) => lines.map(text => ({ text, literals: [] }));
  assert.deepEqual(replyFolders(list(['* LIST (\\HasNoChildren) "/" INBOX', '* LIST (\\Junk) "/" "[Gmail]/Spam"', '* LIST (\\Sent) "/" "[Gmail]/Sent Mail"'])), ['INBOX', '"[Gmail]/Spam"']);
  assert.deepEqual(replyFolders(list(['* LIST () "/" INBOX', '* LIST () "/" "Junk Email"', '* LIST () NIL Archive'])), ['INBOX', '"Junk Email"']);
});

test('an argument cannot smuggle a second IMAP command', async () => {
  const { socket } = fakeServer({ boxes: { INBOX: [] } });
  const imap = new Imap(socket);
  await imap.greeting();
  await assert.rejects(markSeen(imap, [{ reply_id: '<a@b>', from_addr: 'x@y"\r\nA9 DELETE INBOX' }]), /invalid character/);
});

test('a server that stops answering ends in a timeout, not a hang', async () => {
  const { socket } = fakeServer({ stall: 'LIST' });
  const imap = new Imap(socket, { deadline: Date.now() + 150 });
  await imap.greeting();
  await assert.rejects(markSeen(imap, []), /IMAP timed out/);
});

test('Fernet matches the Python library both ways', async () => {
  const key = 'test-key-0123456789';
  const fromPython = 'gAAAAABpO2RgAAECAwQFBgcICQoLDA0ODxG1ZHV_nz9UhS2SuCn2xnz4YwQpRzcamE5wayB2Rwc1Nfqn1K0vrpMMaiZrxDZSuLpWTJdFPLqC2POQHBsxMh4=';
  assert.equal(await fernetDecrypt(key, fromPython), 'refresh-token-value-1');
  const iv = Uint8Array.from({ length: 16 }, (_, i) => i);
  assert.equal(await fernetEncrypt(key, 'refresh-token-value-1', { now: 1765500000000, iv }), fromPython);
  await assert.rejects(fernetDecrypt('another-key-0123456789', fromPython), /cannot be decrypted/);
  await assert.rejects(fernetDecrypt('short', fromPython), /MS_TOKEN_KEY/);
});

test('app passwords come from SENDER_ACCOUNTS and the legacy pair, spaces removed', () => {
  assert.deepEqual(passwords({ SENDER_ACCOUNTS: '{"A@x.test":"ab cd ef","b@x.test":""}', GMAIL_USER: 'c@x.test', GMAIL_APP_PASSWORD: 'zz' }),
    { 'a@x.test': 'abcdef', 'c@x.test': 'zz' });
  assert.deepEqual(passwords({}), {});
});

test('markPending: Google by app password, Microsoft by XOAUTH2, queue cleared for flagged and gone replies', async () => {
  const key = 'test-key-0123456789';
  const google = fakeServer({ boxes: { INBOX: [mail('dev@game.test', '<g1@game.test>')] } });
  const ms = fakeServer({ layout: OUTLOOK, token: 'access-1', boxes: { INBOX: [mail('pub@studio.test', '<m1@studio.test>')] } });
  ms.state.wantUser = 'me@xrevise.test';
  const { sql, writes } = fakeSql({
    pending: [['<g1@game.test>', 'Me@Gmail.test', 'dev@game.test'], ['<gone@game.test>', 'me@gmail.test', 'dev@game.test'],
      ['<m1@studio.test>', 'me@xrevise.test', 'pub@studio.test'], ['<w1@x.test>', 'box@nokey.test', 'a@b.test']],
    providers: [['me@gmail.test', 'google'], ['me@xrevise.test', 'microsoft'], ['box@nokey.test', 'google']],
    token: await fernetEncrypt(key, 'refresh-1'),
  });
  const hosts = [];
  const tokenCalls = [];
  const result = await markPending({ SENDER_ACCOUNTS: '{"me@gmail.test":"pw"}', MS_TOKEN_KEY: key }, sql, {
    log: quiet,
    connect: async (host) => { hosts.push(host); return host === 'imap.gmail.com' ? google.socket : ms.socket; },
    fetcher: async (url, options) => {
      tokenCalls.push([String(url), Object.fromEntries(options.body)]);
      return Response.json({ access_token: 'access-1', refresh_token: 'refresh-2' });
    },
  });
  assert.deepEqual(result, { marked: 2, missing: 1, failed: 0, other: 1 });
  assert.deepEqual(hosts, ['imap.gmail.com', 'outlook.office365.com']);
  assert.equal(google.state.boxes.INBOX[0].seen, true);
  assert.equal(ms.state.boxes.INBOX[0].seen, true);
  assert.equal(google.state.user, 'me@gmail.test');
  assert.equal(tokenCalls[0][1].refresh_token, 'refresh-1');
  const saved = writes.find(w => w[0].startsWith('INSERT INTO oauth_tokens'));
  assert.equal(await fernetDecrypt(key, saved[2]), 'refresh-2');           // renewed token stored encrypted
  assert.deepEqual(writes.filter(w => w[0] === CLEAR_SQL).map(w => w[1]).sort(), ['<g1@game.test>', '<gone@game.test>', '<m1@studio.test>']);
  assert.ok(google.state.closed && ms.state.closed);
});

test('markPending: a refused sign-in leaves the request queued and never logs the password', async () => {
  const server = fakeServer({ password: 'right', boxes: { INBOX: [mail('dev@game.test', '<g1@game.test>')] } });
  const { sql, writes } = fakeSql({ pending: [['<g1@game.test>', 'me@gmail.test', 'dev@game.test']], providers: [] });
  const lines = [];
  const result = await markPending({ SENDER_ACCOUNTS: '{"me@gmail.test":"wrong-secret"}' }, sql,
    { connect: async () => server.socket, log: { log: l => lines.push(l), error: l => lines.push(l) } });
  assert.deepEqual(result, { marked: 0, missing: 0, failed: 1, other: 0 });
  assert.deepEqual(writes, []);
  assert.equal(server.state.boxes.INBOX[0].seen, false);
  assert.match(lines.join('\n'), /mark_read_failed.*LOGIN failed/);
  assert.doesNotMatch(lines.join('\n'), /wrong-secret/);
  assert.equal(server.state.closed, true);
});

test('markPending: a refused Microsoft token answers the server challenge and fails cleanly', async () => {
  const key = 'test-key-0123456789';
  const server = fakeServer({ layout: OUTLOOK, token: 'expected' });
  server.state.wantUser = 'me@xrevise.test';
  const { sql, writes } = fakeSql({ pending: [['<m1@s.test>', 'me@xrevise.test', 'a@s.test']], providers: [['me@xrevise.test', 'microsoft']],
    token: await fernetEncrypt(key, 'refresh-1') });
  const result = await markPending({ MS_TOKEN_KEY: key }, sql, { log: quiet, connect: async () => server.socket,
    fetcher: async () => Response.json({ access_token: 'not-expected' }) });
  assert.equal(result.failed, 1);
  assert.deepEqual(writes.filter(w => w[0] === CLEAR_SQL), []);
});

async function serviceAccount() {
  const pair = await crypto.subtle.generateKey({ name: 'RSASSA-PKCS1-v1_5', modulusLength: 2048,
    publicExponent: new Uint8Array([1, 0, 1]), hash: 'SHA-256' }, true, ['sign', 'verify']);
  const der = Buffer.from(await crypto.subtle.exportKey('pkcs8', pair.privateKey)).toString('base64');
  const pem = `-----BEGIN PRIVATE KEY-----\n${der.match(/.{1,64}/g).join('\n')}\n-----END PRIVATE KEY-----\n`;
  return { json: JSON.stringify({ client_email: 'sa@project.test', private_key: pem }), publicKey: pair.publicKey };
}

test('backend per mailbox follows mail_backends.json: own setting, else the domain default', () => {
  const config = { gmail_api_domains: ['Work.test'], mailboxes: { 'a@work.test': {}, 'b@work.test': { backend: 'app_password' } } };
  assert.equal(backendFor('A@work.test', config), 'gmail_api');
  assert.equal(backendFor('new@work.test', config), 'gmail_api');
  assert.equal(backendFor('b@work.test', config), 'app_password');
  assert.equal(backendFor('me@gmail.com', config), 'app_password');
  assert.equal(backendFor('meshak@thaswinmeshak.com'), 'gmail_api');     // the real config
  assert.equal(backendFor('meshakzac@gmail.com'), 'app_password');
});

test('Gmail API: signs a JWT as the mailbox, finds the reply by Message-ID and removes UNREAD only', async () => {
  const account = await serviceAccount();
  const calls = [];
  const fetcher = async (url, options = {}) => {
    const u = new URL(url);
    if (u.host === 'oauth2.googleapis.com') {
      const [head, claims, signature] = options.body.get('assertion').split('.');
      const ok = await crypto.subtle.verify('RSASSA-PKCS1-v1_5', account.publicKey,
        Buffer.from(signature, 'base64url'), new TextEncoder().encode(`${head}.${claims}`));
      const body = JSON.parse(Buffer.from(claims, 'base64url'));
      assert.ok(ok, 'signature verifies with the public key');
      assert.deepEqual([body.iss, body.sub, body.scope, body.aud], ['sa@project.test', 'box@work.test', 'https://mail.google.com/', 'https://oauth2.googleapis.com/token']);
      assert.ok(body.exp - body.iat <= 3600);
      return Response.json({ access_token: 'ya29.test' });
    }
    assert.equal(options.headers.Authorization, 'Bearer ya29.test');
    calls.push([options.method || 'GET', u.pathname, u.searchParams.get('q'), u.searchParams.get('includeSpamTrash'), options.body]);
    if (u.pathname.endsWith('/messages')) return Response.json(u.searchParams.get('q').includes('here@x.test') ? { messages: [{ id: 'm1', threadId: 't1' }] } : {});
    return Response.json({ id: 'm1' });
  };
  const token = await googleAccessToken(account.json, 'box@work.test', fetcher);
  const out = await markSeenGmail(token, [{ reply_id: '<here@x.test>' }, { reply_id: '<gone@x.test>' }], fetcher);
  assert.deepEqual(out, { done: ['<here@x.test>'], missing: ['<gone@x.test>'] });
  assert.deepEqual(calls[0], ['GET', '/gmail/v1/users/me/messages', 'rfc822msgid:here@x.test -in:trash', 'true', undefined]);
  assert.deepEqual(calls[1], ['POST', '/gmail/v1/users/me/messages/m1/modify', null, null, '{"removeLabelIds":["UNREAD"]}']);
  assert.equal(calls.filter(c => c[0] === 'POST').length, 1);
});

test('Gmail API: a refusal names the problem and never the key', async () => {
  const account = await serviceAccount();
  await assert.rejects(googleAccessToken(account.json, 'box@work.test', async () => Response.json({ error: 'unauthorized_client' }, { status: 401 })),
    (error) => /refused to act as box@work\.test: unauthorized_client/.test(error.message) && !error.message.includes('PRIVATE KEY'));
  await assert.rejects(googleAccessToken('not json', 'box@work.test'), /not valid JSON/);
});

test('markPending: a Workspace inbox goes through the Gmail API when the key is set, to the workflow when not', async () => {
  const account = await serviceAccount();
  const pending = [['<w1@x.test>', 'meshak@thaswinmeshak.com', 'a@b.test']];
  const fetcher = async (url) => (new URL(url).host === 'oauth2.googleapis.com' ? Response.json({ access_token: 't' })
    : Response.json(url.includes('/modify') ? {} : { messages: [{ id: 'm9' }] }));
  const withKey = fakeSql({ pending });
  assert.deepEqual(await markPending({ GOOGLE_SA_KEY: account.json }, withKey.sql, { fetcher, log: quiet, connect: async () => assert.fail('no IMAP for this inbox') }),
    { marked: 1, missing: 0, failed: 0, other: 0 });
  assert.deepEqual(withKey.writes, [[CLEAR_SQL, '<w1@x.test>']]);
  const noKey = fakeSql({ pending });
  assert.deepEqual(await markPending({ SENDER_ACCOUNTS: '{"meshak@thaswinmeshak.com":"pw"}' }, noKey.sql, { log: quiet, connect: async () => assert.fail('must not use IMAP') }),
    { marked: 0, missing: 0, failed: 0, other: 1 });
});

test('markPending: nothing queued means no sign-in at all', async () => {
  const { sql } = fakeSql();
  const result = await markPending({ SENDER_ACCOUNTS: '{"a@b.test":"pw"}' }, sql, { connect: async () => assert.fail('must not connect') });
  assert.deepEqual(result, { marked: 0, missing: 0, failed: 0, other: 0 });
});

test('a click starts the GitHub job only for mailboxes the worker cannot sign in to', async () => {
  const original = globalThis.fetch;
  try {
    for (const [mailbox, expected] of [['me@gmail.test', 0], ['box@nokey.test', 1]]) {
      const github = [];
      const server = fakeServer({ boxes: { INBOX: [mail('dev@game.test', '<g1@game.test>')] } });
      globalThis.fetch = async (url, options) => {
        if (String(url).includes('api.github.com')) { github.push(String(url)); return new Response(null, { status: 204 }); }
        const stmts = JSON.parse(options.body).requests.filter(r => r.type === 'execute').map(r => r.stmt.sql);
        const rows = (text) => (text === PENDING_SQL ? [['<g1@game.test>', mailbox, 'dev@game.test']] : [])
          .map(r => r.map(value => ({ type: 'text', value })));
        return Response.json({ results: [...stmts.map(text => ({ type: 'ok', response: { result: { rows: rows(text) } } })), { type: 'ok' }] });
      };
      const env = { TURSO_URL: 'libsql://example', TURSO_TOKEN: 't', GH_PAT: 'x', GH_REPO: 'o/r', SENDER_ACCOUNTS: '{"me@gmail.test":"pw"}' };
      const result = await markMailboxes(env, { fallback: true, deps: { connect: async () => server.socket, log: quiet } });
      assert.equal(github.filter(u => u.endsWith('/mark-read.yml/dispatches')).length, expected);
      assert.equal(result.marked, expected ? 0 : 1);
      assert.equal((await markMailboxes(env, { deps: { connect: async () => fakeServer({ boxes: { INBOX: [mail('dev@game.test', '<g1@game.test>')] } }).socket, log: quiet } })) !== null, true);
      assert.equal(github.length, expected);                // the cron retry never starts the job
    }
  } finally { globalThis.fetch = original; }
});

test('the click answers from the database write alone and hands the mailbox work to waitUntil', async () => {
  const original = globalThis.fetch;
  try {
    const calls = [];
    globalThis.fetch = async (url, options) => {
      calls.push(String(url));
      assert.ok(!String(url).includes('github'), 'a click must not wait on GitHub');
      const stmts = JSON.parse(options.body).requests.filter(r => r.type === 'execute').map(r => r.stmt.sql);
      const rows = (text) => (text.startsWith('UPDATE mail_replies SET status') ? [[{ type: 'text', value: '<r@x>' }]] : []);
      return Response.json({ results: [...stmts.map(text => ({ type: 'ok', response: { result: { rows: rows(text) } } })), { type: 'ok' }] });
    };
    const waiting = [];
    for (const body of [{ action: 'mark_conversation_read', appid: 7 }, { action: 'mark_reply_read', reply_id: '<r@x>' }]) {
      const r = await worker.fetch(new Request('https://test/api/act', { method: 'POST', body: JSON.stringify(body) }),
        { TURSO_URL: 'libsql://example', TURSO_TOKEN: 'test' }, { waitUntil: p => waiting.push(p) });
      assert.equal(r.status, 200);
    }
    assert.equal(waiting.length, 2);
    await Promise.all(waiting);
  } finally { globalThis.fetch = original; }
});
