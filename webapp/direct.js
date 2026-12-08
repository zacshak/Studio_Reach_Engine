// Direct outreach: mails sent by hand (outside the SRE send run) to studios that are not leads in
// scrape_tracker. The nightly reply scan (Mail_Sender/mailer.py _sync_replies) follows their
// threads; their conversation key in mail_replies / reply_reviews is -id, so it never collides
// with a Steam appid. Same schema as Claude_Lead_Discovery_Engine/pipeline.py _DIRECT_OUTREACH_SCHEMA.
export const DIRECT_SCHEMA = `CREATE TABLE IF NOT EXISTS direct_outreach (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  campaign TEXT NOT NULL,
  studio TEXT NOT NULL,
  contact TEXT,
  email TEXT NOT NULL,
  mailbox TEXT NOT NULL,
  subject TEXT,
  message_id TEXT NOT NULL UNIQUE,
  sent_at TEXT NOT NULL,
  note TEXT,
  added_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)`;

// A conversation key: a Steam appid (> 0) or a direct outreach mail (-id, < 0).
export const isDirect = key => Number(key) < 0;

export function conversationKey(value) {
  const key = Number(value);
  if (!Number.isSafeInteger(key) || key === 0) throw new Error("invalid appid");
  return key;
}
