"""Report a run whose session died on a Claude API error (Claude Code StopFailure hook).

Registered in .claude/settings.json for the StopFailure hook. Claude Code runs
it itself, without the model, so it still runs when the account's usage limit
has been reached and the agent can no longer act.

What it does, once per run:
  - Does nothing on Windows or if STATUS_API_URL is not set (local sessions),
    if `blob.py status` already ran (blob.STATUS_MARKER exists), for any other
    hook event, or if the run's IDs cannot be read from the session transcript.
  - Otherwise closes the backend execution through blob.py's own status call
    (same API, same body; credit_used 0) with one of these result messages:
      StopFailure, error rate_limit or billing_error:
        "The run stopped because the Claude usage limit was reached. Please run
         it again after the limit resets." (+ " Limit resets <time>." when the
         error text gives one)
      StopFailure, any other error:
        "The run stopped because of a problem with the Claude service. Please
         try again later."
Stop is deliberately not used: it fires at the end of every agent turn, also in
the middle of a run that would still succeed. Runs that end without a result
for other reasons are left to the backend's INITIATED timeout.

The IDs come from the fire payload: the first user message holding a
"transaction_id" field, before the agent's first reply. Tool results, system
reminders (isMeta) and compact summaries are never read for IDs. Always exits 0 and prints nothing (hook output could
otherwise affect the session); what happened goes to work/run_guard.log.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Callable, Mapping, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import blob  # noqa: E402

LOG_FILE = Path(__file__).resolve().parent / "work" / "run_guard.log"
MAX_LINES = 5000
IS_WINDOWS = sys.platform == "win32"  # cloud runs are Linux; Windows = a local dev session

USAGE_MSG = ("The run stopped because the Claude usage limit was reached. "
             "Please run it again after the limit resets.")
SERVICE_MSG = "The run stopped because of a problem with the Claude service. Please try again later."
USAGE_ERRORS = ("rate_limit", "billing_error")


def _field(name: str):
    # Matches "name": "value" also when the payload's quotes are backslash-escaped.
    return re.compile(r'\\*"' + name + r'\\*"\s*:\s*\\*"([^"\\]{1,200})')


_TENANT, _AGENT, _TXN = _field("tenant_id"), _field("agent_name"), _field("transaction_id")
_RESET = re.compile(
    r"\breset(?:s)?\s+(?:at\s+)?"
    r"((?:[A-Za-z]{3} \d{1,2}, )?(?:\d{1,2}:\d{2}(?: ?[ap]m)?|\d{1,2} ?[ap]m))"
    r"(?:\s+(\([A-Za-z_/+\-]{1,40}\)))?", re.I)


def _user_text(entry: dict) -> Optional[str]:
    """Text of a user message; None for anything else, including tool results."""
    if not isinstance(entry, dict) or entry.get("type") != "user":
        return None
    if entry.get("isMeta") or entry.get("isCompactSummary"):
        return None
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return None
        return "\n".join(b.get("text", "") for b in content
                         if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str))
    return None


def payload_ids(transcript_path: str) -> Optional[list]:
    """[tenant_id, agent_name, transaction_id] from the fire payload, or None."""
    if not transcript_path:
        return None
    try:
        with open(transcript_path, encoding="utf-8", errors="replace") as f:
            for n, line in enumerate(f):
                if n >= MAX_LINES:
                    return None
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) and entry.get("type") == "assistant":
                    return None  # the payload always comes before the agent's first reply
                text = _user_text(entry)
                if not text:
                    continue
                txn = _TXN.search(text)
                if not txn:
                    continue
                tenant, agent = _TENANT.search(text), _AGENT.search(text)
                if not (tenant and agent):
                    return None
                ids = [tenant.group(1), agent.group(1), txn.group(1)]
                return ids if blob._ids_valid(ids) else None
    except OSError:
        return None
    return None


def _reset_suffix(*texts) -> str:
    for text in texts:
        if isinstance(text, str):
            m = _RESET.search(text)
            if m:
                zone = f" {m.group(2)}" if m.group(2) else ""
                return f" Limit resets {m.group(1)}{zone}."
    return ""


def reason(hook: Mapping) -> Optional[str]:
    """The result message for this hook event, or None if it should send nothing."""
    event = hook.get("hook_event_name")
    if event == "StopFailure":
        if hook.get("error") in USAGE_ERRORS:
            return USAGE_MSG + _reset_suffix(hook.get("error_details"), hook.get("last_assistant_message"))
        return SERVICE_MSG
    return None


def run(hook: Mapping, environ: Mapping[str, str], marker: Optional[Path] = None,
        status: Optional[Callable] = None) -> str:
    """Send the update if this run needs one. Returns a line for the log."""
    marker = marker or blob.STATUS_MARKER
    status = status or blob._status
    event = hook.get("hook_event_name") or "-"
    if IS_WINDOWS:
        return f"{event}: skipped, local Windows session"
    if not environ.get("STATUS_API_URL"):
        return f"{event}: skipped, STATUS_API_URL not set"
    message = reason(hook)
    if message is None:
        return f"{event}: skipped, nothing to report for this event"
    if marker.exists():
        return f"{event}: skipped, status already sent"
    ids = payload_ids(str(hook.get("transcript_path") or ""))
    if ids is None:
        return f"{event}: skipped, no valid payload in the transcript"
    code, line = status(ids, "failed", 0, message, environ)
    return f"{event}: sent FAIL for {ids[2]} ({hook.get('error') or 'no error'}): {line}"


def _log(line: str) -> None:
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {line}\n")
    except OSError:
        pass


def main() -> None:
    try:
        raw = sys.stdin.read()
        try:
            hook = json.loads(raw) if raw.strip() else {}
        except ValueError:
            hook = {}
        _log(run(hook if isinstance(hook, dict) else {}, os.environ))
    except Exception as exc:  # a hook must never affect the session; never log messages
        _log(f"error {type(exc).__name__}")
    sys.exit(0)


if __name__ == "__main__":
    main()
