import assert from 'node:assert/strict';
import test from 'node:test';

import { Smtp, smtpLogin, checkAccount, checkAccounts, msAuthUrl, msConnect, codeFrom, ACCOUNTS_SQL, STATUS_SQL } from './accounts.js';
import { fernetDecrypt, fernetEncrypt } from './mailbox.js';
import worker from './worker.js';

const enc = new TextEncoder();
const quiet = { log() {}, error() {} };

// One in-memory duplex per protocol stage; `handle(line, push)` plays the server.
function duplex(greeting, handle, state) {
  let push;
  const readable = new ReadableStream({ start(controller) { push = (text) => {
    const bytes = enc.encode(text), cut = Math.floor(bytes.length / 2);   // replies arrive in two chunks
    for (const part of [bytes.subarray(0, cut), bytes.subarray(cut)]) if (part.length) controller.enqueue(part);
  }; } });
  let buffer = '';
  const writable = new WritableStream({ write(chunk) {
    buffer += new TextDecoder().decode(chunk);
    for (let at; (at = buffer.indexOf('\r\n')) >= 0;) { const line = buffer.slice(0, at); buffer = buffer.slice(at + 2); state.log.push(line); handle(line, push); }
  } });
  if (greeting) queueMicrotask(() => push(greeting));
  return { readable, writable, close: async () => { state.closed += 1; } };
}

// SMTP on 587: clear text until STARTTLS, then a new stream (like socket.startTls()).
function fakeSmtp({ password = 'pw', token = 'tok', user = 'me@x.test' } = {}) {
  const state = { log: [], closed: 0, tls: false, authed: false };
  const auth = (line, push) => {
    if (state.challenge) { state.challenge = false; return push('535 5.7.3 Authentication unsuccessful\r\n'); }
    const [verb, kind, blob] = line.split(' ');
    if (verb === 'EHLO') return push('250-smtp.test\r\n250-AUTH PLAIN XOAUTH2\r\n250 OK\r\n');
    if (verb === 'QUIT') return push('221 bye\r\n');
    if (verb !== 'AUTH') return push('502 unknown\r\n');
    assert.ok(state.tls, 'credentials must only travel after STARTTLS');
    const text = atob(blob);
    if (kind === 'PLAIN' && text === `\0${user}\0${password}`) { state.authed = true; return push('235 2.7.0 Accepted\r\n'); }
    if (kind === 'XOAUTH2' && text === `user=${user}\x01auth=Bearer ${token}\x01\x01`) { state.authed = true; return push('235 2.7.0 Accepted\r\n'); }
    if (kind === 'XOAUTH2') { state.challenge = true; return push('334 eyJzdGF0dXMiOiI0MDAifQ==\r\n'); }
    return push('535-5.7.8 Username and Password not accepted.\r\n535 5.7.8 Learn more\r\n');
  };
  const socket = duplex('220 smtp.test ESMTP\r\n', (line, push) => {
    const verb = line.split(' ')[0];
    if (verb === 'EHLO') return push('250-smtp.test\r\n250 STARTTLS\r\n');
    if (verb === 'STARTTLS') return push('220 2.0.0 Ready to start TLS\r\n');
    assert.fail(`${verb} before STARTTLS`);
  }, state);
  socket.startTls = () => { state.tls = true; return duplex('', auth, state); };
  return { state, socket };
}

function fakeImap({ password = 'pw', token = 'tok', user = 'me@x.test' } = {}) {
  const state = { log: [], closed: 0, authed: false };
  let pending = null;
  const socket = duplex('* OK ready\r\n', (line, push) => {
    if (pending) { const tag = pending; pending = null;
      if (atob(line) === `user=${user}\x01auth=Bearer ${token}\x01\x01`) { state.authed = true; return push(`${tag} OK done\r\n`); }
      return push(`${tag} NO AUTHENTICATE failed\r\n`); }
    const [tag, verb, ...rest] = line.split(' ');
    if (verb === 'LOGIN') { const ok = rest.join(' ') === `"${user}" "${password}"`; state.authed ||= ok;
      return push(ok ? `${tag} OK logged in\r\n` : `${tag} NO [AUTHENTICATIONFAILED] Invalid credentials\r\n`); }
    if (verb === 'AUTHENTICATE') { pending = tag; return push('+ \r\n'); }
    return push(`* BYE\r\n${tag} OK bye\r\n`);
  }, state);
  return { state, socket };
}
const servers = (options) => {
  const smtp = fakeSmtp(options), imap = fakeImap(options), calls = [];
  return { smtp, imap, calls, connect: async (host, port) => { calls.push(`${host}:${port}`); return port === 587 ? smtp.socket : imap.socket; } };
};

function fakeSql({ accounts = [], recent = 0, tokens = [], microsoft = [], token = null } = {}) {
  const writes = [];
  const sql = async (_env, stmts) => stmts.map(([text, ...args]) => {
    if (text === ACCOUNTS_SQL) return accounts;
    if (text.startsWith('SELECT count(*) FROM sender_accounts WHERE last_checked_at')) return [[String(recent)]];
    if (text === 'SELECT email FROM oauth_tokens') return tokens.map(email => [email]);
    if (text.startsWith('SELECT email FROM sender_accounts WHERE lower(email)=?')) return microsoft.includes(args[0]) ? [[args[0]]] : [];
    if (text.startsWith('SELECT token_enc')) return token ? [[token]] : [];
    writes.push([text, ...args]);
    return [];
  });
  return { sql, writes };
}

test('SMTP sign-in: STARTTLS first, then AUTH PLAIN, then QUIT; no message commands', async () => {
  const { state, socket } = fakeSmtp();
  await smtpLogin(async () => socket, 'smtp.test', 'me@x.test', { password: 'pw' }, Date.now() + 5000);
  assert.equal(state.authed, true);
  assert.deepEqual(state.log.map(l => l.split(' ')[0]), ['EHLO', 'STARTTLS', 'EHLO', 'AUTH', 'QUIT']);
  assert.ok(state.log.every(l => !/^(MAIL|RCPT|DATA)\b/i.test(l)));
  assert.ok(state.closed >= 1);
});

test('SMTP sign-in: a wrong password and a refused token both fail with the server reply', async () => {
  const a = fakeSmtp({ password: 'right' });
  await assert.rejects(smtpLogin(async () => a.socket, 'smtp.test', 'me@x.test', { password: 'wrong-secret' }, Date.now() + 5000),
    (error) => /SMTP AUTH failed: 535/.test(error.message) && !error.message.includes('wrong-secret'));
  const b = fakeSmtp({ token: 'expected' });
  await assert.rejects(smtpLogin(async () => b.socket, 'smtp.test', 'me@x.test', { token: 'other' }, Date.now() + 5000), /SMTP AUTH failed: 535/);
  assert.equal(b.state.authed, false);
});

test('SMTP: a silent server ends in a timeout', async () => {
  const state = { log: [], closed: 0 };
  const socket = duplex('', () => {}, state);
  await assert.rejects(new Smtp(socket, { deadline: Date.now() + 100 }).reply(), /SMTP timed out/);
});

test('checkAccount: status lines match the mailer for each kind of account', async () => {
  const env = { SENDER_ACCOUNTS: '{"me@x.test":"pw"}', MS_TOKEN_KEY: 'test-key-0123456789' };
  const { sql } = fakeSql({ token: await fernetEncrypt(env.MS_TOKEN_KEY, 'refresh-1') });
  const good = servers();
  assert.equal(await checkAccount(env, sql, { email: 'me@x.test', provider: 'google' }, { connect: good.connect }), 'ok (login checked)');
  assert.deepEqual(good.calls, ['smtp.gmail.com:587', 'imap.gmail.com:993']);
  assert.ok(good.smtp.state.authed && good.imap.state.authed);

  const bad = servers({ password: 'other' });
  assert.match(await checkAccount(env, sql, { email: 'me@x.test', provider: 'google' }, { connect: bad.connect }), /^login failed: SMTP AUTH failed: 535/);
  assert.equal(await checkAccount(env, sql, { email: 'none@x.test', provider: 'google' }, {}), 'no app password in SENDER_ACCOUNTS');
  assert.equal(await checkAccount(env, sql, { email: 'a@x.test', provider: 'yahoo' }, {}), 'unknown provider');
  assert.equal(await checkAccount(env, sql, { email: 'ms@x.test', provider: 'microsoft' }, {}), 'Microsoft not connected yet');

  const ms = servers({ user: 'ms@x.test', token: 'access-1' });
  assert.equal(await checkAccount(env, sql, { email: 'ms@x.test', provider: 'microsoft' },
    { connect: ms.connect, connected: new Set(['ms@x.test']), fetcher: async () => Response.json({ access_token: 'access-1' }) }), 'ok (login checked)');
  assert.deepEqual(ms.calls, ['smtp.office365.com:587', 'outlook.office365.com:993']);

  assert.equal(await checkAccount({}, sql, { email: 'meshak@thaswin.com', provider: 'google' }, {}), 'gmail_api: GOOGLE_SA_KEY not set');
  assert.match(await checkAccount({ GOOGLE_SA_KEY: 'not json' }, sql, { email: 'meshak@thaswin.com', provider: 'google' }, {}), /^gmail_api failed: GOOGLE_SA_KEY is not valid JSON/);
});

test('checkAccounts: records one status per account in a single write and refuses a repeat within a minute', async () => {
  const env = { SENDER_ACCOUNTS: '{"me@x.test":"pw"}' };
  const { sql, writes } = fakeSql({ accounts: [['me@x.test', 'google', '20', null], ['none@x.test', 'google', '0', null]] });
  const original = console.log; console.log = () => {};
  try {
    const good = servers();
    const out = await checkAccounts(env, sql, { connect: good.connect });
    assert.deepEqual(out, [{ email: 'me@x.test', status: 'ok (login checked)' }, { email: 'none@x.test', status: 'no app password in SENDER_ACCOUNTS' }]);
    assert.deepEqual(writes, [[STATUS_SQL, 'ok (login checked)', 'me@x.test'], [STATUS_SQL, 'no app password in SENDER_ACCOUNTS', 'none@x.test']]);
  } finally { console.log = original; }
  await assert.rejects(checkAccounts(env, fakeSql({ accounts: [['me@x.test', 'google', '20', null]], recent: 1 }).sql), (e) => e.refused && /less than a minute/.test(e.message));
  await assert.rejects(checkAccounts(env, fakeSql().sql), (e) => e.refused && /No sending accounts/.test(e.message));
});

test('Microsoft sign-in link: only for a Microsoft row, and it carries no secret', async () => {
  const { sql } = fakeSql({ microsoft: ['ms@x.test'] });
  const url = new URL(await msAuthUrl({ MS_TOKEN_KEY: 'test-key-0123456789' }, sql, ' MS@x.test '));
  assert.equal(url.host, 'login.microsoftonline.com');
  assert.deepEqual([url.searchParams.get('response_type'), url.searchParams.get('login_hint'), url.searchParams.get('redirect_uri')],
    ['code', 'ms@x.test', 'https://login.microsoftonline.com/common/oauth2/nativeclient']);
  assert.ok(!url.href.includes('test-key'));
  await assert.rejects(msAuthUrl({}, sql, 'me@gmail.test'), (e) => e.refused && /not a Microsoft row/.test(e.message));
});

test('codeFrom reads the code from a pasted address, a bare code, or reports the sign-in error', () => {
  assert.equal(codeFrom('https://login.microsoftonline.com/common/oauth2/nativeclient?code=ABC.123&session_state=x#'), 'ABC.123');
  assert.equal(codeFrom('  bare-code  '), 'bare-code');
  assert.throws(() => codeFrom('https://x/nativeclient?error=access_denied&error_description=nope'), /access_denied: nope/);
  assert.throws(() => codeFrom('https://x/nativeclient?state=1'), /no \?code=/);
  assert.throws(() => codeFrom(''), /Nothing was pasted/);
});

test('msConnect stores the refresh token encrypted, and refuses the wrong mailbox', async () => {
  const key = 'test-key-0123456789';
  const idToken = (name) => `x.${Buffer.from(JSON.stringify({ preferred_username: name })).toString('base64url')}.y`;
  const original = console.log; console.log = () => {};
  try {
    const { sql, writes } = fakeSql({ microsoft: ['ms@x.test'] });
    const posted = [];
    const out = await msConnect({ MS_TOKEN_KEY: key }, sql, 'ms@x.test', 'https://x/nativeclient?code=CODE1', async (url, options) => {
      posted.push([String(url), Object.fromEntries(options.body)]);
      return Response.json({ access_token: 'a', refresh_token: 'refresh-9', id_token: idToken('MS@x.test') });
    });
    assert.deepEqual(out, { ok: true, connected: 'ms@x.test' });
    assert.deepEqual([posted[0][1].grant_type, posted[0][1].code], ['authorization_code', 'CODE1']);
    assert.equal(writes.length, 1);
    assert.equal(writes[0][1], 'ms@x.test');
    assert.equal(await fernetDecrypt(key, writes[0][2]), 'refresh-9');
    assert.ok(!JSON.stringify(writes).includes('refresh-9'));

    const other = fakeSql({ microsoft: ['ms@x.test'] });
    await assert.rejects(msConnect({ MS_TOKEN_KEY: key }, other.sql, 'ms@x.test', 'CODE2',
      async () => Response.json({ access_token: 'a', refresh_token: 'r', id_token: idToken('someone@else.test') })),
      (e) => e.refused && /Signed in as someone@else.test, not ms@x.test/.test(e.message));
    assert.deepEqual(other.writes, []);
    await assert.rejects(msConnect({ MS_TOKEN_KEY: key }, other.sql, 'ms@x.test', 'CODE3', async () => Response.json({ error: 'invalid_grant' }, { status: 400 })),
      (e) => e.refused && /invalid_grant/.test(e.message));
    await assert.rejects(msConnect({}, other.sql, 'ms@x.test', 'CODE4'), /MS_TOKEN_KEY/);
  } finally { console.log = original; }
});

test('the worker routes the account actions and answers a refused check with 409', async () => {
  const original = globalThis.fetch;
  try {
    globalThis.fetch = async (_url, options) => {
      const stmts = JSON.parse(options.body).requests.filter(r => r.type === 'execute').map(r => r.stmt.sql);
      const rows = (text) => (text.startsWith('SELECT email FROM sender_accounts WHERE lower(email)=?') ? [[{ type: 'text', value: 'ms@x.test' }]] : []);
      return Response.json({ results: [...stmts.map(text => ({ type: 'ok', response: { result: { rows: rows(text) } } })), { type: 'ok' }] });
    };
    const call = (body) => worker.fetch(new Request('https://test/api/act', { method: 'POST', body: JSON.stringify(body) }), { TURSO_URL: 'libsql://example', TURSO_TOKEN: 't' });
    const link = await call({ action: 'ms_auth_url', email: 'ms@x.test' });
    assert.equal(link.status, 200);
    assert.match((await link.json()).url, /^https:\/\/login\.microsoftonline\.com\//);
    const check = await call({ action: 'check_accounts' });           // no accounts in this fake database
    assert.equal(check.status, 409);
    assert.equal((await check.json()).refused, true);
  } finally { globalThis.fetch = original; }
});
