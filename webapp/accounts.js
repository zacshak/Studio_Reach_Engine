// Sending-account checks and the Microsoft sign-in, done by the worker (no GitHub job).
//
// checkAccounts: signs in to every row of sender_accounts the way the mailer would, without
// sending anything, and records the result in last_status / last_checked_at. It is the same
// check as `mailer.py --check-accounts`: SMTP then IMAP for app-password and Microsoft
// mailboxes, a profile read for Workspace inboxes on the Gmail API.
// msAuthUrl / msConnect: the browser sign-in for a Microsoft mailbox (`ms_oauth.py --auth-url`
// and `--redeem`); the refresh token is stored encrypted with MS_TOKEN_KEY.
import {
  Lines, Imap, HOSTS, GMAIL_API, backendFor, passwords, googleAccessToken, msAccessToken, fernetEncrypt,
  enc, b64, MS_CLIENT_ID, MS_TENANT_ID, MS_SCOPES, SAVE_TOKEN_SQL, openSocket,
} from './mailbox.js';
import { Refused } from './agent-actions.js';

export const SMTP_HOSTS = { google: 'smtp.gmail.com', microsoft: 'smtp.office365.com' };
export const CHECK_MS = 20000;            // one account: SMTP and IMAP sign-in, or give up
export const CHECK_GAP_SECONDS = 60;      // a second full check inside this window is refused
const PARALLEL = 3;                       // accounts checked at once (a worker may hold 6 sockets)

export const ACCOUNTS_SQL = 'SELECT email, provider, daily_cap, last_checked_at FROM sender_accounts ORDER BY email';
export const STATUS_SQL = "UPDATE sender_accounts SET last_status=?, last_checked_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE email=?";
const RECENT_SQL = "SELECT count(*) FROM sender_accounts WHERE last_checked_at >= strftime('%Y-%m-%dT%H:%M:%SZ','now',?)";
const CONNECTED_SQL = 'SELECT email FROM oauth_tokens';
const MS_AUTHORITY = `https://login.microsoftonline.com/${MS_TENANT_ID}/oauth2/v2.0`;
const MS_REDIRECT = 'https://login.microsoftonline.com/common/oauth2/nativeclient';

// ---- SMTP: sign in on the submission port, then leave. Never sends a message. ----
export class Smtp extends Lines {
  constructor(socket, options = {}) { super(socket, { name: 'SMTP', ...options }); }

  // One reply (possibly multi-line): { code, text }.
  async reply() {
    const lines = [];
    for (;;) {
      const line = await this.line();
      lines.push(line.slice(4));
      if (line[3] !== '-') return { code: Number(line.slice(0, 3)), text: lines.join(' ') };
    }
  }

  async command(text, expect, label = text.split(' ')[0]) {
    await this.write(`${text}\r\n`);
    const reply = await this.reply();
    if (expect && reply.code !== expect) throw new Error(`SMTP ${label} failed: ${reply.code} ${reply.text}`.slice(0, 200));
    return reply;
  }

  async close() {
    try { await Promise.race([this.command('QUIT'), new Promise(done => setTimeout(done, 2000))]); } catch { /* closing anyway */ }
    this.release();
    try { await this.socket.close?.(); } catch { /* already closed */ }
  }
}

// Sign in to SMTP with an app password (AUTH PLAIN) or a Microsoft access token (XOAUTH2).
export async function smtpLogin(connect, host, user, { password, token }, deadline) {
  let socket = await connect(host, 587);
  let smtp = new Smtp(socket, { deadline });
  try {
    const greeting = await smtp.reply();
    if (greeting.code !== 220) throw new Error(`SMTP greeting: ${greeting.code} ${greeting.text}`.slice(0, 200));
    await smtp.command('EHLO sre-review.worker', 250);
    await smtp.command('STARTTLS', 220);
    smtp.release();
    socket = socket.startTls();
    smtp = new Smtp(socket, { deadline });
    await smtp.command('EHLO sre-review.worker', 250);
    if (token) {
      const reply = await smtp.command(`AUTH XOAUTH2 ${b64(enc.encode(`user=${user}\x01auth=Bearer ${token}\x01\x01`))}`, 0, 'AUTH');
      if (reply.code === 334) {            // the server's error detail: answer with an empty line
        const final = await smtp.command('', 0, 'AUTH');
        throw new Error(`SMTP AUTH failed: ${final.code} ${final.text}`.slice(0, 200));
      }
      if (reply.code !== 235) throw new Error(`SMTP AUTH failed: ${reply.code} ${reply.text}`.slice(0, 200));
    } else {
      await smtp.command(`AUTH PLAIN ${b64(enc.encode(`\0${user}\0${password}`))}`, 235, 'AUTH');
    }
  } finally { await smtp.close(); }
}

async function imapLogin(connect, host, user, { password, token }, deadline) {
  const imap = new Imap(await connect(host, 993), { deadline });
  try {
    await imap.greeting();
    if (token) await imap.must('AUTHENTICATE XOAUTH2', b64(enc.encode(`user=${user}\x01auth=Bearer ${token}\x01\x01`)));
    else {
      if (/[\r\n\0"\\]/.test(user + password)) throw new Error('invalid character in the mailbox or its app password');
      await imap.must(`LOGIN "${user}" "${password}"`);
    }
  } finally { await imap.close(); }
}

// The status line for one account, worded like mailer._check_login.
export async function checkAccount(env, sql, account, { connect = openSocket, fetcher = fetch, connected = new Set(), secrets = passwords(env) } = {}) {
  const email = account.email.trim();
  const box = email.toLowerCase();
  const short = (error) => String(error?.message || error).slice(0, 160);
  if (backendFor(box) === GMAIL_API) {
    if (!env.GOOGLE_SA_KEY) return 'gmail_api: GOOGLE_SA_KEY not set';
    try {
      const token = await googleAccessToken(env.GOOGLE_SA_KEY, box, fetcher);
      const r = await fetcher('https://gmail.googleapis.com/gmail/v1/users/me/profile',
        { headers: { Authorization: `Bearer ${token}` }, signal: AbortSignal.timeout(20000) });
      if (!r.ok) throw new Error(`Gmail API ${r.status}: ${(await r.text()).slice(0, 120)}`);
      return 'ok (gmail_api profile checked)';
    } catch (error) { return `gmail_api failed: ${short(error)}`; }
  }
  const microsoft = account.provider === 'microsoft';
  if (!HOSTS[account.provider]) return 'unknown provider';
  if (microsoft && !(connected.has(box) && env.MS_TOKEN_KEY)) return 'Microsoft not connected yet';
  if (!microsoft && !secrets[box]) return 'no app password in SENDER_ACCOUNTS';
  try {
    const credential = microsoft ? { token: await msAccessToken(env, sql, box, fetcher) } : { password: secrets[box] };
    const deadline = Date.now() + CHECK_MS;
    await smtpLogin(connect, SMTP_HOSTS[account.provider], email, credential, deadline);
    await imapLogin(connect, HOSTS[account.provider], email, credential, deadline);
    return 'ok (login checked)';
  } catch (error) { return `login failed: ${short(error)}`; }
}

// Checks every account and records each result. Returns [{ email, status }].
export async function checkAccounts(env, sql, deps = {}) {
  const [accounts, recent, tokens] = await sql(env, [[ACCOUNTS_SQL], [RECENT_SQL, `-${CHECK_GAP_SECONDS} seconds`], [CONNECTED_SQL]]);
  if (!accounts.length) throw new Refused('No sending accounts are configured.');
  if (Number(recent[0][0])) throw new Refused('The accounts were checked less than a minute ago.');
  const connected = new Set(tokens.map(([email]) => String(email).toLowerCase()));
  const secrets = passwords(env);
  const rows = accounts.map(([email, provider, daily_cap]) => ({ email, provider, daily_cap: Number(daily_cap) }));
  const results = new Array(rows.length);
  let next = 0;
  await Promise.all(Array.from({ length: Math.min(PARALLEL, rows.length) }, async () => {
    for (let at; (at = next++) < rows.length;)
      results[at] = { email: rows[at].email, status: await checkAccount(env, sql, rows[at], { ...deps, connected, secrets }) };
  }));
  await sql(env, results.map(({ email, status }) => [STATUS_SQL, status.slice(0, 200), email]));
  console.log(JSON.stringify({ event: 'accounts_checked', ok: results.filter(r => r.status.startsWith('ok')).length, total: results.length }));
  return results;
}

// ---- Microsoft sign-in ----
async function microsoftRow(env, sql, email) {
  const box = String(email || '').trim().toLowerCase();
  const [rows] = await sql(env, [["SELECT email FROM sender_accounts WHERE lower(email)=? AND provider='microsoft'", box]]);
  if (!rows.length) throw new Refused(`${box || 'That address'} is not a Microsoft row in the sending accounts.`);
  return box;
}

// The browser sign-in link for one mailbox (no secrets in it).
export async function msAuthUrl(env, sql, email) {
  const box = await microsoftRow(env, sql, email);
  return `${MS_AUTHORITY}/authorize?${new URLSearchParams({ client_id: MS_CLIENT_ID, response_type: 'code',
    redirect_uri: MS_REDIRECT, response_mode: 'query', scope: MS_SCOPES, login_hint: box, prompt: 'select_account' })}`;
}

// The authorization code from the pasted address bar (or a bare code).
export function codeFrom(pasted) {
  const text = String(pasted || '').trim();
  if (!text) throw new Refused('Nothing was pasted.');
  if (!text.includes('?') && !text.startsWith('http')) return text;
  const query = new URLSearchParams(text.slice(text.indexOf('?') + 1).split('#')[0]);
  if (query.get('error'))
    throw new Refused(`The sign-in returned ${query.get('error')}: ${(query.get('error_description') || '').slice(0, 200)}`);
  if (!query.get('code')) throw new Refused('There is no ?code= in the pasted address. Copy the whole address bar.');
  return query.get('code');
}

// Exchanges the code for tokens and stores the refresh token, encrypted, for that mailbox.
export async function msConnect(env, sql, email, pasted, fetcher = fetch) {
  const box = await microsoftRow(env, sql, email);
  if (!env.MS_TOKEN_KEY || env.MS_TOKEN_KEY.length < 16) throw new Error('MS_TOKEN_KEY secret is missing or shorter than 16 characters');
  const r = await fetcher(`${MS_AUTHORITY}/token`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: new URLSearchParams({ client_id: MS_CLIENT_ID, grant_type: 'authorization_code', code: codeFrom(pasted),
      redirect_uri: MS_REDIRECT, scope: MS_SCOPES }),
    signal: AbortSignal.timeout(20000),
  });
  const data = await r.json().catch(() => ({}));
  if (!data.access_token)
    throw new Refused(`The sign-in could not be completed: ${data.error || r.status}: ${String(data.error_description || '').slice(0, 240)}`);
  let who = '';
  try {
    const payload = String(data.id_token || '').split('.')[1].replace(/-/g, '+').replace(/_/g, '/');
    who = String(JSON.parse(atob(payload)).preferred_username || '').toLowerCase();
  } catch { /* no readable id token: nothing to compare */ }
  if (who && who !== box)
    throw new Refused(`Signed in as ${who}, not ${box}. Nothing was saved. Sign in again with the right mailbox (a private window helps).`);
  if (!data.refresh_token) throw new Refused('No refresh token was returned (is offline_access granted?).');
  await sql(env, [[SAVE_TOKEN_SQL, box, await fernetEncrypt(env.MS_TOKEN_KEY, data.refresh_token)]]);
  console.log(JSON.stringify({ event: 'ms_connected', mailbox: box }));
  return { ok: true, connected: box };
}
