// Test mails to addresses no checker can settle (Mail_Sender/address_probe.py does the work; the
// tables are the same as in pipeline.py). The dashboard only reads them: where each test is, and
// the history of one address. A mail whose address has a test in any state but ok is not sent.
import { readWithSchema } from './schema.js';

export const ADDRESS_TEST_SCHEMAS = [
  `CREATE TABLE IF NOT EXISTS address_tests (email TEXT PRIMARY KEY, status TEXT NOT NULL, why TEXT, batch TEXT,
    message_id TEXT, queued_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, sent_at TEXT,
    status_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, detail TEXT, reply TEXT)`,
  `CREATE TABLE IF NOT EXISTS address_test_log (id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT NOT NULL,
    at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, event TEXT NOT NULL, detail TEXT, notice TEXT)`,
  'CREATE TABLE IF NOT EXISTS address_test_state (id INTEGER PRIMARY KEY CHECK (id = 1), paused_until TEXT, reason TEXT)',
];

// SQL condition: the address in `expression` is on hold.
export const onHold = expression =>
  `EXISTS (SELECT 1 FROM address_tests t WHERE t.status<>'ok' AND t.email=lower(trim(${expression})))`;
// The address a game's mail goes to: the first of a comma-separated list.
export const FIRST_EMAIL = "substr(emails, 1, instr(emails || ',', ',') - 1)";

const FIELDS = ['email', 'status', 'why', 'batch', 'sent_at', 'status_at', 'detail', 'reply'];
// Not ok = every other state, written out so the index on status is used.
const OPEN = "WHERE status IN ('queued','sending','waiting','delayed','blocked','bounced')";
const testsSql = where => `SELECT ${FIELDS.join(', ')} FROM address_tests ${where} ORDER BY queued_at, email`;
const PAUSE_SQL = "SELECT paused_until, reason FROM address_test_state WHERE paused_until > datetime('now')";

// The two reads behind the dashboard's test-mail lines, and what their rows become. `open`: only
// the tests that are not ok (the game views load often and need no more).
export const testStatements = (open = false) => [[testsSql(open ? OPEN : '')], [PAUSE_SQL]];
export const testsFrom = (tests, pause) => ({
  tests: (tests || []).map(row => Object.fromEntries(FIELDS.map((k, i) => [k, row[i] ?? null]))),
  testsPaused: pause?.length ? { until: pause[0][0], reason: pause[0][1] ?? '' } : null,
});
export async function addressTests(env, run) {
  return testsFrom(...await readWithSchema(env, run, ADDRESS_TEST_SCHEMAS, testStatements()));
}

// Everything that happened to one address, oldest first.
export async function addressHistory(env, run, email) {
  const key = String(email || '').trim().toLowerCase();
  if (!key || key.length > 320) return { email: key, events: [] };
  const [rows] = await readWithSchema(env, run, ADDRESS_TEST_SCHEMAS,
    [["SELECT at, event, detail FROM address_test_log WHERE email=? AND event<>'read' ORDER BY id", key]]);
  return { email: key, events: rows.map(([at, event, detail]) => ({ at, event, detail: detail ?? '' })) };
}
