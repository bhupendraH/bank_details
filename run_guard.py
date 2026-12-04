"""Close the backend execution as FAIL when a run ends without reporting its status.

Registered in .claude/settings.json for the StopFailure and Stop hooks. Claude
Code runs it itself, without the model, so it still runs when the usage limit
has been reached or the token expired and the agent can no longer act.

  StopFailure  the turn died on a Claude API error -> FAIL with a plain-English
               reason and a fail_code (FAIL_CODES; any other error is
               CLAUDE_ERROR). For a usage limit (rate_limit, LICENCE_LIMIT) also
               limit_reset_on, the UTC time the limit resets as
               DD-MM-YYYY HH:MM:SS, when Claude's message gives one that can be
               read; the backend then sends the next runs to another licence
               until that time. Never guessed: left out when unreadable.
  Stop         the agent ended the run without calling `blob.py status` (e.g. it
               gave up mid-run) -> FAIL, fail_code RUN_ENDED_EARLY. An unattended
               run is one turn, so Stop fires once, at its end. StopFailure
               fires instead of Stop when the turn dies on an API error.

Sends nothing when: Windows (a local dev session) | STATUS_API_URL not set |
blob.STATUS_MARKER exists | the run's IDs cannot be read from the transcript.

blob.STATUS_MARKER is written by `blob.py status` BEFORE it calls the API: once
the agent has tried to report its own result, that result is final and the
hooks never send a FAIL over it (it may be a delivered output whose SUCCESS call
failed). The hook itself writes the marker only AFTER the backend accepted its
FAIL. If the backend rejects fail_code (400: not deployed yet, or no
X-Routine-Key), blob.send_status sends the FAIL again without it, so the run is
still closed.

The IDs come from the fire payload: the first user message holding a
"transaction_id" field, before the agent's first reply. Tool results, system
reminders (isMeta) and compact summaries are never read for IDs.

Always exits 0 and prints nothing (hook output could otherwise affect the
session). One line goes to work/run_guard.log (none for a Stop with nothing to
do, which is every successful run). Exception messages, env values and response
bodies are never logged.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Mapping, Optional

try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python < 3.9: only UTC/GMT reset times can be read
    ZoneInfo = None

sys.path.insert(0, str(Path(__file__).resolve().parent))
import blob  # noqa: E402

LOG_FILE = Path(__file__).resolve().parent / "work" / "run_guard.log"
MAX_LINES = 5000
IS_WINDOWS = sys.platform == "win32"  # cloud runs are Linux; Windows = a local dev session

_RETRY = "Please run it again"
REASONS = {
    "rate_limit": ("The run stopped because the Claude usage limit was reached. "
                   + _RETRY + " after the limit resets."),
    "authentication_failed": ("The run stopped because the Claude access token expired or is invalid. "
                              "Please re-authenticate the routine and run it again."),
    "billing_error": ("The run stopped because of a Claude billing problem (credits or plan). "
                      + _RETRY + " once billing is fixed."),
    "max_output_tokens": "The run stopped because a Claude response hit its token limit. " + _RETRY + ".",
    "server_error": "The run stopped because the Claude service had an error. Please try again later.",
    "invalid_request": ("The run stopped because Claude rejected a request (e.g. a file too large to read). "
                        + _RETRY + " with smaller files."),
}
OTHER_REASON = "The run stopped because of a problem with the Claude service. Please try again later."
STOP_REASON = "The run ended before a result was reported (the agent stopped early). Please run it again."

# The fail_code the backend acts on (blocks the licence seat); any other error is CLAUDE_ERROR.
FAIL_CODES = {
    "rate_limit": "LICENCE_LIMIT",
    "authentication_failed": "LICENCE_AUTH",
    "billing_error": "LICENCE_BILLING",
}
CLAUDE_ERROR = "CLAUDE_ERROR"
RUN_ENDED_EARLY = "RUN_ENDED_EARLY"

RESET_MAX_AHEAD = timedelta(days=8)        # the backend ignores anything further ahead
TIME_ONLY_MAX_AHEAD = timedelta(hours=6)   # a bare time further ahead has most likely just passed
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
# Claude Code's text, e.g. "You've hit your limit · resets 7:40pm (Asia/Calcutta)".
# A time without a zone is UTC. Only spaces inside: never a line break.
_RESET = re.compile(
    r"\breset(?:s)? +(?:at +|on +)?(?P<when>"
    r"in +(?P<amount>\d{1,3}) *(?P<unit>minutes?|mins?|hours?|hrs?|h)\b"
    r"|(?:(?P<wd>mon|tue|wed|thu|fri|sat|sun)[a-z]*,? +(?:at +)?)?"
    r"(?:(?P<mon>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.? +(?P<day>\d{1,2})"
    r"(?:st|nd|rd|th)?,? +(?:at +)?)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))? *(?P<ampm>[ap]\.?m\.?)?"
    r"(?: *\((?P<zone>[A-Za-z0-9_/+-]{1,40})\)| +(?P<zone2>UTC|GMT|[A-Za-z]+/[A-Za-z_]+))?)",
    re.IGNORECASE,
)
# Old zone names Claude may print that newer Linux images keep only in tzdata-legacy.
ZONE_ALIASES = {
    "asia/calcutta": "Asia/Kolkata",
    "asia/saigon": "Asia/Ho_Chi_Minh",
    "asia/katmandu": "Asia/Kathmandu",
    "asia/rangoon": "Asia/Yangon",
    "europe/kiev": "Europe/Kyiv",
}
# An expired/invalid token reported under another error name. Read from error_details only,
# never from the agent's last message: that can quote bank data (e.g. a "401" branch code).
_EXPIRED = re.compile(
    r"\btoken[ \t]+(?:has[ \t]+)?expired\b|\boauth\b[^\n]{0,40}\bexpired\b"
    r"|\binvalid[ \t]+(?:api[ \t_-]?key|x-api-key|(?:oauth[ \t]+|access[ \t]+|bearer[ \t]+)?token)\b",
    re.IGNORECASE)


def _field(name: str):
    # Matches "name": "value" also when the payload's quotes are backslash-escaped.
    return re.compile(r'\\*"' + name + r'\\*"\s*:\s*\\*"([^"\\]{1,200})')


_TENANT, _AGENT, _TXN = _field("tenant_id"), _field("agent_name"), _field("transaction_id")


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


def _zone(name: Optional[str]):
    """tzinfo for a zone name; UTC when none is given; None for a name that isn't known."""
    if not name or name.upper() in ("UTC", "GMT", "Z"):
        return timezone.utc
    if ZoneInfo is None:
        return None
    for candidate in dict.fromkeys((ZONE_ALIASES.get(name.lower(), name), name)):
        try:
            return ZoneInfo(candidate)
        except Exception:  # ZoneInfoNotFoundError, ValueError, OSError (e.g. a folder name)
            continue
    return None


def reset_time(text: Optional[str], now: Optional[datetime] = None) -> Optional[str]:
    """The UTC time a usage limit resets, as DD-MM-YYYY HH:MM:SS, from Claude's message.

    None when the text has no reset time, it can't be read (unknown zone, "Feb 30",
    "13pm"), or it is past or more than 8 days ahead; also for a bare time of day more
    than 6 hours ahead (it has most likely just passed). Never raises."""
    if not isinstance(text, str):
        return None
    now = now or datetime.now(timezone.utc)
    m = _RESET.search(text)
    if not m:
        return None
    try:
        if m["amount"]:
            unit = timedelta(minutes=1) if m["unit"].lower().startswith("m") else timedelta(hours=1)
            reset = now + int(m["amount"]) * unit
        else:
            if not m["ampm"] and not m["minute"]:
                return None  # a bare number is not a time
            hour, minute = int(m["hour"]), int(m["minute"] or 0)
            if m["ampm"]:
                if not 1 <= hour <= 12:
                    return None
                hour = hour % 12 + (12 if m["ampm"].lower().startswith("p") else 0)
            zone = _zone(m["zone"] or m["zone2"])
            if zone is None or hour > 23 or minute > 59:
                return None
            local_now = now.astimezone(zone)
            if m["mon"]:
                month = _MONTHS.index(m["mon"].lower()) + 1
                reset = datetime(local_now.year, month, int(m["day"]), hour, minute, tzinfo=zone)
                if reset < local_now - timedelta(days=1):  # e.g. "Jan 2" read on Dec 31
                    reset = reset.replace(year=local_now.year + 1)
            else:
                reset = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if m["wd"]:
                    reset += timedelta(days=(_WEEKDAYS.index(m["wd"].lower()) - reset.weekday()) % 7)
                if reset <= local_now:
                    reset += timedelta(days=7 if m["wd"] else 1)
                if not m["wd"] and reset - local_now > TIME_ONLY_MAX_AHEAD:
                    return None
            reset = reset.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None
    if not now < reset <= now + RESET_MAX_AHEAD:
        return None
    return reset.strftime("%d-%m-%Y %H:%M:%S")


def classify(hook: Mapping, now: Optional[datetime] = None) -> tuple:
    """(fail_code, reason, limit_reset_on or None) for a Stop or StopFailure event."""
    if hook.get("hook_event_name") == "Stop":
        return RUN_ENDED_EARLY, STOP_REASON, None
    error = str(hook.get("error") or "")
    details = hook.get("error_details")
    if error not in REASONS and isinstance(details, str) and _EXPIRED.search(details):
        error = "authentication_failed"
    reason = REASONS.get(error, OTHER_REASON)
    reset_on = None
    if error == "rate_limit":
        for text in (details, hook.get("last_assistant_message")):
            m = _RESET.search(text) if isinstance(text, str) else None
            if m:
                reason += f" Limit resets {m['when'].strip()}."
                reset_on = reset_time(text, now)
                break
    return FAIL_CODES.get(error, CLAUDE_ERROR), reason, reset_on


def reason(hook: Mapping) -> Optional[str]:
    """The fail reason for this hook event, or None if it should send nothing."""
    if hook.get("hook_event_name") not in ("StopFailure", "Stop"):
        return None
    return classify(hook)[1]


def run(hook: Mapping, environ: Mapping[str, str], marker: Optional[Path] = None,
        send: Optional[Callable] = None) -> Optional[str]:
    """Send the FAIL if this run needs one. Returns a line for the log (None = nothing)."""
    marker = marker or blob.STATUS_MARKER
    send = send or blob.send_status
    event = hook.get("hook_event_name") or "-"
    if event not in ("StopFailure", "Stop"):
        return f"{event}: skipped, nothing to report for this event"
    stop = event == "Stop"
    if stop and hook.get("stop_hook_active"):
        return None
    if IS_WINDOWS:
        return None if stop else f"{event}: skipped, local Windows session"
    if not (environ.get("STATUS_API_URL") or "").strip():
        return None if stop else f"{event}: skipped, STATUS_API_URL not set"
    if marker.exists():
        return None if stop else f"{event}: skipped, status already sent"
    ids = payload_ids(str(hook.get("transcript_path") or ""))
    if ids is None:
        return f"{event}: skipped, no valid payload in the transcript"
    fail_code, message, reset_on = classify(hook)
    code, line = send(ids[2], "failed", 0, message, environ,
                      fail_code=fail_code, limit_reset_on=reset_on)
    if code == 0:
        blob.write_status_marker("failed", marker)  # only once the backend accepted it
    error = re.sub(r"[^A-Za-z0-9_-]", "", str(hook.get("error") or "no error"))[:40]
    resets = f", resets {reset_on} UTC" if reset_on else ""
    return (f"{event}: {'sent' if code == 0 else 'NOT sent'} FAIL {fail_code} for {ids[2]} "
            f"({error}{resets}): {line}")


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
        line = run(hook if isinstance(hook, dict) else {}, os.environ)
        if line:
            _log(line)
    except Exception as exc:  # a hook must never affect the session; never log messages
        _log(f"error {type(exc).__name__}")
    sys.exit(0)


if __name__ == "__main__":
    main()
