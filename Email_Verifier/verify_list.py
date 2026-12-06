"""Check a pasted list of addresses with the same chain used at Accept (own SMTP check, then
QEV, then Abstract). Read-only: no database, no mail sent. Used by the manual
"Verify email list" workflow (.github/workflows/verify-emails.yml).

    python -m Email_Verifier.verify_list "a@x.com, b@y.com"   # or one per line on stdin
"""

from __future__ import annotations

import json
import os
import re
import sys

if __package__:
    from .client import is_safe_to_send
    from .verifier import EmailVerifier
else:  # run as a script
    from pathlib import Path as _Path
    sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))
    from Email_Verifier.client import is_safe_to_send
    from Email_Verifier.verifier import EmailVerifier

EMAIL = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
MAX_EMAILS = 100


def parse_emails(text: str) -> list[str]:
    """Every address in the text, lowercased, first occurrence order, no duplicates."""
    seen, out = set(), []
    for match in EMAIL.findall(text or ""):
        email = match.lower().rstrip(".")
        if email not in seen:
            seen.add(email)
            out.append(email)
    return out


def verdict(result: dict) -> str:
    if is_safe_to_send(result):
        return "send"
    return "do not send" if result.get("result") == "invalid" else "unknown"


def verify_all(emails: list[str], verifier) -> list[dict]:
    rows = []
    for email in emails:
        try:
            result = verifier.verify(email)
        except Exception as exc:  # one bad lookup must not stop the list
            result = {"email": email, "result": "unknown", "reason": f"error: {exc}"}
        rows.append({"email": email, "verdict": verdict(result), "result": result.get("result", "unknown"),
                     "accept_all": bool(result.get("accept_all")), "source": result.get("source", ""),
                     "reason": str(result.get("reason", ""))[:200]})
    return rows


def markdown(rows: list[dict]) -> str:
    lines = ["| Email | Verdict | Result | Catch-all | Source | Reason |", "|---|---|---|---|---|---|"]
    for r in rows:
        reason = r["reason"].replace("|", "/")
        lines.append(f"| {r['email']} | {r['verdict']} | {r['result']} | {'yes' if r['accept_all'] else 'no'} "
                     f"| {r['source']} | {reason} |")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    emails = parse_emails(" ".join(argv) if argv else sys.stdin.read())
    if not emails:
        print("No email addresses given.", file=sys.stderr)
        return 2
    if len(emails) > MAX_EMAILS:
        print(f"At most {MAX_EMAILS} addresses per run (got {len(emails)}).", file=sys.stderr)
        return 2
    verifier = EmailVerifier.from_env()
    rows = verify_all(emails, verifier)
    table = markdown(rows)
    print(table)
    print("RESULTS_JSON " + json.dumps(rows))
    print(f"QEV calls: {verifier.qev_calls}, Abstract calls: {verifier.abstract_calls}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write("## Email verification\n\n" + table + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
