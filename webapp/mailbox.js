// "Mark as read" in the mailbox itself, done by the worker (no GitHub job).
//
// The dashboard sets mail_replies.mark_read_pending=1; this signs in to that mailbox over
// IMAP (cloudflare:sockets, TLS on 993), sets \Seen on exactly those replies and clears the
// request. It is the same procedure as replies.mark_read in Mail_Sender: INBOX plus the spam
// folder, find by sender, match the Message-ID header, STORE +FLAGS (\Seen). It only ever
// sets the read flag: nothing is sent, moved or deleted.
//
// The Workspace inboxes that mail_backends.json puts on the Gmail API are flagged through
// that API instead (service account acting as the mailbox), as gmail_api.py does.
//
// Credentials (worker secrets, same values as the GitHub secrets of the same name):
//   SENDER_ACCOUNTS  {"email": "app password"}        Google mailboxes on IMAP
//   MS_TOKEN_KEY     key of the stored refresh tokens  Microsoft mailboxes (XOAUTH2)
//   GOOGLE_SA_KEY    the service account key JSON      Workspace inboxes on the Gmail API
// A mailbox whose credential is not set is left to the "Mark replies read" workflow, started
// only when a click needs it.
import backends from '../Mail_Sender/mail_backends.json' with { type: 'json' };

export const HOSTS = { google: 'imap.gmail.com', microsoft: 'outlook.office365.com' };
export const SESSION_MS = 25000;        // one mailbox: connect, sign in and mark, or give up
export const RETRY_EVERY_MIN = 10;      // cron retry of requests a click could not finish
const FETCH_CHUNK = 200;

export const PENDING_SQL = "SELECT reply_id, mailbox, from_addr FROM mail_replies " +
  "WHERE mark_read_pending=1 AND coalesce(direction,'in')='in' ORDER BY mailbox";
export const PROVIDERS_SQL = 'SELECT email, provider FROM sender_accounts';
export const CLEAR_SQL = 'UPDATE mail_replies SET mark_read_pending=0, updated_at=CURRENT_TIMESTAMP WHERE reply_id=?';
const TOKEN_SQL = 'SELECT token_enc FROM oauth_tokens WHERE email=?';
const SAVE_TOKEN_SQL = 'INSERT INTO oauth_tokens (email, token_enc) VALUES (?,?) ON CONFLICT(email) ' +
  'DO UPDATE SET token_enc=excluded.token_enc, updated_at=CURRENT_TIMESTAMP';

// The "SRE Mailer" app registration (Mail_Sender/ms_oauth.py). Not secrets.
const MS_CLIENT_ID = '452aad1d-5427-4ae5-82fc-5918373faa13';
const MS_TENANT_ID = 'fd42f542-0db0-4257-b0b3-86217a7aaad9';
const MS_SCOPES = 'https://outlook.office.com/SMTP.Send https://outlook.office.com/IMAP.AccessAsUser.All offline_access openid';

// ---- bytes ----
const enc = new TextEncoder();
const latin1 = (bytes) => { let s = ''; for (const b of bytes) s += String.fromCharCode(b); return s; };
const b64 = (bytes) => btoa(latin1(bytes));
const unb64url = (text) => Uint8Array.from(atob(text.replace(/-/g, '+').replace(/_/g, '/')), c => c.charCodeAt(0));
const b64url = (bytes) => b64(bytes).replace(/\+/g, '-').replace(/\//g, '_');
const concat = (...parts) => {
  const out = new Uint8Array(parts.reduce((n, p) => n + p.length, 0));
  let at = 0;
  for (const p of parts) { out.set(p, at); at += p.length; }
  return out;
};

// ---- Fernet (the format ms_oauth.py stores refresh tokens in) ----
async function fernetKeys(secret) {
  if (!secret || secret.length < 16) throw new Error('MS_TOKEN_KEY secret is missing or shorter than 16 characters');
  const key = new Uint8Array(await crypto.subtle.digest('SHA-256', enc.encode(secret)));
  return {
    sign: await crypto.subtle.importKey('raw', key.slice(0, 16), { name: 'HMAC', hash: 'SHA-256' }, false, ['sign', 'verify']),
    crypt: await crypto.subtle.importKey('raw', key.slice(16), 'AES-CBC', false, ['encrypt', 'decrypt']),
  };
}

export async function fernetDecrypt(secret, token) {
  const { sign, crypt } = await fernetKeys(secret);
  const raw = unb64url(String(token).trim());
  if (raw.length < 73 || raw[0] !== 0x80) throw new Error('stored token is not a Fernet token');
  const body = raw.slice(0, -32);
  if (!await crypto.subtle.verify('HMAC', sign, raw.slice(-32), body))
    throw new Error('stored token cannot be decrypted (MS_TOKEN_KEY changed?)');
  const plain = await crypto.subtle.decrypt({ name: 'AES-CBC', iv: body.slice(9, 25) }, crypt, body.slice(25));
  return new TextDecoder().decode(plain);
}

export async function fernetEncrypt(secret, text, { now = Date.now(), iv = crypto.getRandomValues(new Uint8Array(16)) } = {}) {
  const { sign, crypt } = await fernetKeys(secret);
  const head = new Uint8Array(9);
  head[0] = 0x80;
  new DataView(head.buffer).setBigUint64(1, BigInt(Math.floor(now / 1000)));
  const cipher = new Uint8Array(await crypto.subtle.encrypt({ name: 'AES-CBC', iv }, crypt, enc.encode(text)));
  const body = concat(head, iv, cipher);
  return b64url(concat(body, new Uint8Array(await crypto.subtle.sign('HMAC', sign, body))));
}

// A fresh Microsoft access token; the renewed refresh token is stored like ms_oauth.py does.
export { enc, b64, MS_CLIENT_ID, MS_TENANT_ID, MS_SCOPES, SAVE_TOKEN_SQL, openSocket };

export async function msAccessToken(env, sql, email, fetcher = fetch) {
  const [rows] = await sql(env, [[TOKEN_SQL, email.toLowerCase()]]);
  if (!rows.length || !rows[0][0]) throw new Error(`${email} is not connected (run the Microsoft connect workflow)`);
  const refresh = await fernetDecrypt(env.MS_TOKEN_KEY, rows[0][0]);
  const r = await fetcher(`https://login.microsoftonline.com/${MS_TENANT_ID}/oauth2/v2.0/token`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: new URLSearchParams({ client_id: MS_CLIENT_ID, grant_type: 'refresh_token', refresh_token: refresh, scope: MS_SCOPES }),
    signal: AbortSignal.timeout(20000),
  });
  const data = await r.json().catch(() => ({}));
  if (!data.access_token)
    throw new Error(`token refresh failed: ${data.error || r.status}: ${String(data.error_description || '').slice(0, 160)}`);
  if (data.refresh_token)
    await sql(env, [[SAVE_TOKEN_SQL, email.toLowerCase(), await fernetEncrypt(env.MS_TOKEN_KEY, data.refresh_token)]]);
  return data.access_token;
}

// ---- Gmail API (Workspace inboxes) ----
export const GMAIL_API = 'gmail_api', APP_PASSWORD = 'app_password';
const GMAIL_SCOPE = 'https://mail.google.com/';

// Same rule as gmail_api.backend_for: the mailbox's own setting, else the domain default.
export function backendFor(email, config = backends) {
  const box = String(email || '').trim().toLowerCase();
  const own = Object.entries(config.mailboxes || {}).find(([name]) => name.trim().toLowerCase() === box)?.[1]?.backend;
  const domains = (config.gmail_api_domains || []).map(d => d.trim().toLowerCase());
  return own || (domains.includes(box.split('@').pop()) ? GMAIL_API : APP_PASSWORD);
}

// An access token for the service account acting as `mailbox` (domain-wide delegation).
export async function googleAccessToken(keyJson, mailbox, fetcher = fetch, now = Date.now()) {
  let key;
  try { key = JSON.parse(keyJson); } catch { throw new Error('GOOGLE_SA_KEY is not valid JSON'); }
  if (!key.client_email || !key.private_key) throw new Error('GOOGLE_SA_KEY has no client_email or private_key');
  const der = Uint8Array.from(atob(key.private_key.replace(/-----[^-]+-----|\s/g, '')), c => c.charCodeAt(0));
  const signer = await crypto.subtle.importKey('pkcs8', der, { name: 'RSASSA-PKCS1-v1_5', hash: 'SHA-256' }, false, ['sign']);
  const part = (value) => b64url(enc.encode(JSON.stringify(value))).replace(/=+$/, '');
  const at = Math.floor(now / 1000);
  const unsigned = `${part({ alg: 'RS256', typ: 'JWT' })}.${part({ iss: key.client_email, sub: mailbox, scope: GMAIL_SCOPE,
    aud: 'https://oauth2.googleapis.com/token', iat: at, exp: at + 600 })}`;
  const signature = new Uint8Array(await crypto.subtle.sign('RSASSA-PKCS1-v1_5', signer, enc.encode(unsigned)));
  const r = await fetcher('https://oauth2.googleapis.com/token', {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: new URLSearchParams({ grant_type: 'urn:ietf:params:oauth:grant-type:jwt-bearer',
      assertion: `${unsigned}.${b64url(signature).replace(/=+$/, '')}` }),
    signal: AbortSignal.timeout(20000),
  });
  const data = await r.json().catch(() => ({}));
  if (!data.access_token)
    throw new Error(`Google refused to act as ${mailbox}: ${data.error || r.status}: ${String(data.error_description || '').slice(0, 160)}`);
  return data.access_token;
}

// Removes UNREAD from each reply, found by its Message-ID (spam included, trash not).
export async function markSeenGmail(token, items, fetcher = fetch) {
  const api = 'https://gmail.googleapis.com/gmail/v1/users/me/messages';
  const call = async (url, options = {}) => {
    const r = await fetcher(url, { ...options, signal: AbortSignal.timeout(20000),
      headers: { Authorization: `Bearer ${token}`, ...(options.body ? { 'Content-Type': 'application/json' } : {}) } });
    if (!r.ok) throw new Error(`Gmail API ${r.status}: ${(await r.text()).slice(0, 160)}`);
    return r.json();
  };
  const done = [], missing = [];
  for (const { reply_id } of items) {
    const id = String(reply_id).trim().replace(/^<|>$/g, '');
    const query = new URLSearchParams({ q: `rfc822msgid:${id} -in:trash`, includeSpamTrash: 'true', maxResults: '1' });
    const hit = (await call(`${api}?${query}`)).messages?.[0];
    if (!hit) { missing.push(reply_id); continue; }
    await call(`${api}/${encodeURIComponent(hit.id)}/modify`, { method: 'POST', body: JSON.stringify({ removeLabelIds: ['UNREAD'] }) });
    done.push(reply_id);
  }
  return { done, missing };
}

// ---- IMAP ----
const quote = (value) => {
  const text = String(value);
  if (/[\r\n\0]/.test(text)) throw new Error('invalid character in an IMAP argument');
  return `"${text.replace(/[\\"]/g, '\\$&')}"`;
};

// Line and byte reads over a duplex byte stream ({ readable, writable, close }), with one
// deadline for the whole session so a silent server ends in an error, never a hang.
export class Lines {
  constructor(socket, { deadline = Date.now() + SESSION_MS, name = 'IMAP' } = {}) {
    this.socket = socket;
    this.reader = socket.readable.getReader();
    this.writer = socket.writable.getWriter();
    this.buffer = new Uint8Array(0);
    this.deadline = deadline;
    this.name = name;
    this.count = 0;
  }

  async more() {
    const left = this.deadline - Date.now();
    if (left <= 0) throw new Error(`${this.name} timed out`);
    let timer;
    const timeout = new Promise((_, reject) => { timer = setTimeout(() => reject(new Error(`${this.name} timed out`)), left); });
    try {
      const { value, done } = await Promise.race([this.reader.read(), timeout]);
      if (done) throw new Error(`${this.name} connection closed`);
      this.buffer = concat(this.buffer, value);
    } finally { clearTimeout(timer); }
  }

  async line() {
    for (;;) {
      const at = this.buffer.indexOf(10);
      if (at >= 0) {
        const text = latin1(this.buffer.subarray(0, at)).replace(/\r$/, '');
        this.buffer = this.buffer.slice(at + 1);
        return text;
      }
      await this.more();
    }
  }

  async bytes(n) {
    while (this.buffer.length < n) await this.more();
    const out = this.buffer.slice(0, n);
    this.buffer = this.buffer.slice(n);
    return out;
  }

  write(text) { return this.writer.write(enc.encode(text)); }

  release() {
    try { this.reader.releaseLock(); this.writer.releaseLock(); } catch { /* a read may be pending */ }
  }
}

// A minimal IMAP4rev1 client.
export class Imap extends Lines {
  // One response line with its literals read in: { text, literals }.
  async item() {
    let text = await this.line();
    const literals = [];
    for (let m; (m = /\{(\d+)\}$/.exec(text));) {
      literals.push(await this.bytes(Number(m[1])));
      text += await this.line();
    }
    return { text, literals };
  }

  // Sends a command; `answer` (optional) is sent once when the server asks to continue.
  async command(text, answer) {
    const tag = `A${++this.count}`;
    await this.write(`${tag} ${text}\r\n`);
    const untagged = [];
    for (;;) {
      const item = await this.item();
      if (item.text.startsWith('+')) {     // a second "+" is the server's error detail: send an empty line
        await this.write(`${answer ?? ''}\r\n`);
        answer = '';
        continue;
      }
      if (item.text.startsWith(`${tag} `)) {
        const [, status, rest] = /^\S+ (\S+) ?(.*)$/.exec(item.text) || [];
        return { ok: (status || '').toUpperCase() === 'OK', status, text: rest || '', untagged };
      }
      untagged.push(item);
    }
  }

  async must(text, answer) {
    const result = await this.command(text, answer);
    if (!result.ok) throw new Error(`IMAP ${text.split(' ')[0]} failed: ${result.status || ''} ${result.text}`.trim().slice(0, 200));
    return result;
  }

  async greeting() {
    const item = await this.item();
    if (!/^\* (OK|PREAUTH)\b/i.test(item.text)) throw new Error(`IMAP greeting: ${item.text.slice(0, 120)}`);
  }

  async close() {
    try { await Promise.race([this.command('LOGOUT'), new Promise(done => setTimeout(done, 2000))]); } catch { /* closing anyway */ }
    this.release();
    try { await this.socket.close?.(); } catch { /* already closed */ }
  }
}

// INBOX plus the spam folder (by its \Junk flag, or by name on servers without flags).
export function replyFolders(listItems) {
  const junk = [];
  for (const { text } of listItems) {
    const m = /^\* LIST \(([^)]*)\) (?:"(?:[^"\\]|\\.)*"|NIL) (.+)$/i.exec(text);
    if (!m) continue;
    const [, flags, name] = m;
    if (/\\Junk\b/i.test(flags) || /^"?(\[Gmail\]\/)?(Spam|Junk|Junk E-?mail|Bulk Mail)"?$/i.test(name)) junk.push(name);
  }
  return ['INBOX', ...[...new Set(junk)].filter(name => name.replace(/"/g, '').toUpperCase() !== 'INBOX')];
}

const messageId = (bytes) => {
  const header = latin1(bytes).replace(/\r?\n[ \t]+/g, ' ');
  return (/^Message-ID:(.*)$/im.exec(header)?.[1] || '').trim();
};

// Sets \Seen on each { reply_id, from_addr } in an authenticated session.
// Returns { done, missing }: reply_ids flagged, and reply_ids that are not in the mailbox.
export async function markSeen(imap, items) {
  const folders = replyFolders((await imap.must('LIST "" "*"')).untagged);
  await imap.must('SELECT INBOX');          // read-write: setting the flag is the one write we make
  const done = [];
  let pending = [...items];
  for (const folder of folders) {
    if (!pending.length) break;
    if (folder !== 'INBOX' && !(await imap.command(`SELECT ${folder}`)).ok) continue;
    const left = [];
    for (const item of pending) {
      // Outlook ignores HEADER searches: find by sender, then match the Message-ID.
      const search = item.from_addr ? await imap.command(`SEARCH FROM ${quote(item.from_addr)}`) : { ok: false };
      const numbers = !search.ok ? [] : search.untagged
        .flatMap(({ text }) => (/^\* SEARCH\b(.*)$/i.exec(text)?.[1] || '').trim().split(/\s+/)).filter(Boolean);
      const hits = [];
      for (let at = 0; at < numbers.length; at += FETCH_CHUNK) {
        const fetched = await imap.command(`FETCH ${numbers.slice(at, at + FETCH_CHUNK).join(',')} (BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])`);
        for (const { text, literals } of fetched.ok ? fetched.untagged : []) {
          const number = /^\* (\d+) FETCH\b/i.exec(text)?.[1];
          if (number && literals.some(bytes => messageId(bytes) === item.reply_id)) hits.push(number);
        }
      }
      if (hits.length) {
        await imap.must(`STORE ${hits.join(',')} +FLAGS (\\Seen)`);
        done.push(item.reply_id);
      } else left.push(item);
    }
    pending = left;
  }
  return { done, missing: pending.map(item => item.reply_id) };
}

async function openSocket(hostname, port = 993) {
  const { connect } = await import('cloudflare:sockets');
  // 993 is TLS from the first byte; 587 (SMTP) starts in the clear and upgrades with STARTTLS.
  return connect({ hostname, port }, { secureTransport: port === 993 ? 'on' : 'starttls', allowHalfOpen: false });
}

export function passwords(env) {
  const out = {};
  if (env.SENDER_ACCOUNTS) {
    const data = JSON.parse(env.SENDER_ACCOUNTS);
    for (const [email, password] of Object.entries(data || {}))
      if (password) out[email.trim().toLowerCase()] = String(password).replace(/ /g, '');
  }
  if (env.GMAIL_USER && env.GMAIL_APP_PASSWORD) out[env.GMAIL_USER.trim().toLowerCase()] ??= env.GMAIL_APP_PASSWORD;
  return out;
}

// One mailbox: sign in, flag, sign out. Throws when the mailbox cannot be reached or refuses.
async function markMailbox(env, sql, mailbox, provider, password, items, { connect, fetcher }) {
  if (provider === GMAIL_API)
    return markSeenGmail(await googleAccessToken(env.GOOGLE_SA_KEY, mailbox, fetcher), items, fetcher);
  const microsoft = provider === 'microsoft';
  const token = microsoft ? await msAccessToken(env, sql, mailbox, fetcher) : null;
  const deadline = Date.now() + SESSION_MS;
  const imap = new Imap(await connect(HOSTS[provider]), { deadline });
  try {
    await imap.greeting();
    if (microsoft)
      await imap.must('AUTHENTICATE XOAUTH2', b64(enc.encode(`user=${mailbox}\x01auth=Bearer ${token}\x01\x01`)));
    else await imap.must(`LOGIN ${quote(mailbox)} ${quote(password)}`);
    return await markSeen(imap, items);
  } finally { await imap.close(); }
}

// Applies every queued "Mark as read" the worker has credentials for.
// Returns { marked, missing, failed, other }: other = requests in mailboxes it cannot sign in to.
export async function markPending(env, sql, { connect = openSocket, fetcher = fetch, log = console } = {}) {
  const [pending, accounts] = await sql(env, [[PENDING_SQL], [PROVIDERS_SQL]]);
  const result = { marked: 0, missing: 0, failed: 0, other: 0 };
  if (!pending.length) return result;
  const provider = Object.fromEntries(accounts.map(([email, kind]) => [String(email).trim().toLowerCase(), kind]));
  const secrets = passwords(env);
  const groups = new Map();
  for (const [reply_id, mailbox, from_addr] of pending) {
    const box = String(mailbox || '').trim().toLowerCase();
    if (!groups.has(box)) groups.set(box, []);
    groups.get(box).push({ reply_id, from_addr: from_addr || '' });
  }
  for (const [mailbox, items] of groups) {
    const kind = backendFor(mailbox) === GMAIL_API ? GMAIL_API : (provider[mailbox] || 'google');
    const able = kind === GMAIL_API ? !!env.GOOGLE_SA_KEY
      : HOSTS[kind] && (kind === 'microsoft' ? !!env.MS_TOKEN_KEY : !!secrets[mailbox]);
    if (!able) { result.other += items.length; continue; }
    try {
      const { done, missing } = await markMailbox(env, sql, mailbox, kind, secrets[mailbox], items, { connect, fetcher });
      // A reply that is no longer in the mailbox has nothing left to flag: clear its request too.
      const clear = [...done, ...missing];
      if (clear.length) await sql(env, clear.map(id => [CLEAR_SQL, id]));
      result.marked += done.length;
      result.missing += missing.length;
      log.log(JSON.stringify({ event: 'mark_read_mailbox', mailbox, marked: done.length, missing }));
    } catch (error) {
      result.failed += items.length;   // stays queued; the cron retries it
      log.error(JSON.stringify({ event: 'mark_read_failed', mailbox, message: String(error?.message || error).slice(0, 300) }));
    }
  }
  return result;
}
