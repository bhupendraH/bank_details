"""Blob I/O for one agent run, limited to that run's folder.

The run folder is <tenant_id>/<agent_name>/<transaction_id>/ (called RUN).
Claude does the work; this script is its only way to reach Blob. The agents
this runner handles are the keys of agents/agents.json (matched ignoring case);
each entry gives the agent's allowed output extensions and its max credit.

Usage:
    python3 blob.py pull   <tenant> <agent> <txn> <local_dir>
        Download everything under RUN except its output folder into <local_dir>
        (same relative paths, blob modified time kept). <local_dir> must be
        new or empty.
    python3 blob.py put    <tenant> <agent> <txn> <local_file>
        Upload the output file to RUN/<output folder>/<file name>. The name must
        use letters, digits, spaces and . _ ( ) - and end in one of the agent's
        output_extensions.
    python3 blob.py status <tenant> <agent> <txn> done|failed <credit_used> <result message>
        Close the backend execution: POST to STATUS_API_URL
        (update_agent_execution_log) with execution_id = <txn>, SUCCESS for
        done, FAIL for failed with the result message (max 255 chars) as
        agent_fail_reason, and credit_used = <credit_used> in both: a whole
        number written plainly, 0 to the agent's max_credit (only 0 for an
        agent that is not in agents.json). Does not touch Blob. Any further
        arguments are ignored.

The agent name is used exactly as received in Blob paths (Blob is
case-sensitive); only the agents.json lookup ignores case.

<output folder> is RUN's existing output folder with its own spelling
("Output", "OUTPUT", ...), else "output". Reads stay inside RUN, the only write
is the output file into its output folder; nothing is ever deleted.

Environment (an Entra ID app with Storage Blob Data Contributor):
    AZURE_TENANT_ID, AZURE_CLIENT_ID, AZURE_STORAGE_ACCOUNT, AZURE_STORAGE_CONTAINER
    AZURE_CLIENT_SECRET (optional: in the cloud it is a network secret that the
        sandbox proxy adds to requests to login.microsoftonline.com, so the run
        never sees it; set it in the shell for local use. Never printed.)
    STATUS_API_URL (optional: the backend's update_agent_execution_log URL;
        not set = the API is not called)
    ROUTINE_UPDATE_KEY (optional: sent as the X-Routine-Key header to
        STATUS_API_URL; never printed. Omit it if a network secret adds the header.)

Prints exactly one line and exits with:
    0  PULLED <n> file(s) | UPLOADED <blob path> | NOTIFIED
       | STATUS_API_URL not set, API not called
    1  INVALID_TRANSACTION | USAGE ...
    2  NOT_FOUND <RUN>
    3  ERROR <reason>
    4  ERROR status API failed (<reason>)
    5  UNSUPPORTED_AGENT <agent_name>
"""
from __future__ import annotations

import json as _json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Mapping, Optional

try:
    import requests
except ImportError:  # run_guard.py's hooks can run before setup.sh installs it
    requests = None

# Written by every valid `status` call, before the API is called, and by run_guard.py
# after the backend accepted its own FAIL. run_guard.py (Stop/StopFailure hooks)
# reports a run only if this file does not exist.
STATUS_MARKER = Path(__file__).resolve().parent / "work" / ".status_sent"

_ID = re.compile(r"[A-Za-z0-9_-]+")
_OUT_STEM = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._()-]{0,150}")
_ERROR_CODE = re.compile(r"[A-Za-z0-9_]{1,64}")
_CREDIT = re.compile(r"0|[1-9][0-9]{0,5}")  # credit_used: ASCII digits, no sign/zero-padding
_EXT = re.compile(r"\.[a-z0-9]{1,10}")
# The agent name may have single spaces between words (e.g. the Blob folder
# "Bank Details Extractor"); tenant and transaction ids may not. No '/', '.', tabs.
_AGENT_NAME = re.compile(r"[A-Za-z0-9_-]+(?: [A-Za-z0-9_-]+)*")
AGENTS_FILE = Path(__file__).resolve().parent / "agents" / "agents.json"
ENV_VARS = ("AZURE_TENANT_ID", "AZURE_CLIENT_ID",
            "AZURE_STORAGE_ACCOUNT", "AZURE_STORAGE_CONTAINER")
MAX_FILES = 60
MAX_BYTES = 200 * 1024 * 1024
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
CONTENT_TYPES = {
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".csv": "text/csv",
    ".pdf": "application/pdf",
    ".json": "application/json",
    ".txt": "text/plain",
    ".zip": "application/zip",
}
USAGE = ("USAGE blob.py pull|put <tenant_id> <agent_name> <transaction_id> <path> | "
         "status <tenant_id> <agent_name> <transaction_id> done|failed <credit_used> <message>")


def load_agents(path: Optional[Path] = None) -> dict:
    """agents.json as {casefolded name: {"name", "output_extensions", "max_credit"}}.

    Malformed entries are skipped; an unreadable file gives {} (every agent is
    then unsupported, and `status` still works with credit 0)."""
    try:
        raw = _json.loads(Path(path or AGENTS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    agents = {}
    if not isinstance(raw, dict):
        return agents
    for name, entry in raw.items():
        if not (isinstance(name, str) and _AGENT_NAME.fullmatch(name) and isinstance(entry, dict)):
            continue
        exts = entry.get("output_extensions")
        credit = entry.get("max_credit")
        if not (isinstance(exts, list) and exts
                and all(isinstance(e, str) and _EXT.fullmatch(e.lower()) for e in exts)):
            continue
        if not (isinstance(credit, int) and not isinstance(credit, bool) and 0 <= credit <= 999999):
            continue
        agents[name.casefold()] = {"name": name, "output_extensions": [e.lower() for e in exts],
                                   "max_credit": credit}
    return agents


class _Fail(Exception):
    def __init__(self, code: int, line: str):
        super().__init__(line)
        self.code, self.line = code, line


class TokenError(Exception):
    """Token request failed. Carries only the HTTP status and Entra error code."""

    def __init__(self, status_code: int, error_code: str):
        super().__init__(f"token request failed: {status_code} {error_code}")
        self.status_code, self.error_code = status_code, error_code


class AppTokenCredential:
    """Client-credentials token for the Entra ID app, usable by the Azure SDK.

    The client secret is sent only if AZURE_CLIENT_SECRET is set (local use).
    In the cloud it is a network secret: the sandbox proxy adds it to requests
    to login.microsoftonline.com, so we send no secret and no Authorization header.
    """

    def __init__(self, environ: Mapping[str, str]):
        self._tenant = environ["AZURE_TENANT_ID"]
        self._client = environ["AZURE_CLIENT_ID"]
        self._secret = environ.get("AZURE_CLIENT_SECRET") or ""
        self._cache = {}

    def get_token(self, *scopes, **kwargs):
        from azure.core.credentials import AccessToken
        scope = " ".join(scopes)
        cached = self._cache.get(scope)
        if cached and cached.expires_on - 300 > time.time():
            return cached
        form = {"grant_type": "client_credentials", "client_id": self._client, "scope": scope}
        if self._secret:
            form["client_secret"] = self._secret
        resp = requests.post(
            f"https://login.microsoftonline.com/{self._tenant}/oauth2/v2.0/token",
            data=form, headers={"Accept": "application/json"}, timeout=60)
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code != 200 or not body.get("access_token"):
            codes = body.get("error_codes") or []
            code = f"AADSTS{codes[0]}" if codes else str(body.get("error") or "")
            raise TokenError(resp.status_code, code)
        token = AccessToken(body["access_token"], int(time.time()) + int(body.get("expires_in", 3599)))
        self._cache[scope] = token
        return token


def make_container(environ: Mapping[str, str]):
    """Container client signed in as the Entra ID app (client credentials)."""
    from azure.storage.blob import ContainerClient
    credential = AppTokenCredential(environ)
    return ContainerClient(
        account_url=f"https://{environ['AZURE_STORAGE_ACCOUNT']}.blob.core.windows.net",
        container_name=environ["AZURE_STORAGE_CONTAINER"],
        credential=credential,
    )


def azure_error_line(exc: BaseException) -> str:
    """'ERROR <type> [<http status>] [<azure error code>]' - never the message."""
    reason = type(exc).__name__
    status = getattr(exc, "status_code", None)
    if status is not None:
        reason += f" {status}"
    code = getattr(exc, "error_code", None)
    code = str(getattr(code, "value", code) or "")
    if _ERROR_CODE.fullmatch(code):
        reason += f" {code}"
    return f"ERROR {reason}"


def _content_settings(content_type: str):
    from azure.storage.blob import ContentSettings
    return ContentSettings(content_type=content_type)


def _list(container, run: str) -> list:
    """Blobs under RUN/ as (relative name, blob item)."""
    return [(b.name[len(run) + 1:], b) for b in container.list_blobs(name_starts_with=f"{run}/")]


def _output_dir(rels) -> str:
    for rel in rels:
        first, sep, _ = rel.partition("/")
        if sep and first.lower() == "output":
            return first
    return "output"


def _is_output(rel: str) -> bool:
    return rel.partition("/")[0].lower() == "output"


def _safe(rel: str) -> bool:
    parts = rel.split("/")
    return all(p not in ("", ".", "..") and "\\" not in p and ":" not in p
               and not any(ord(ch) < 32 for ch in p) for p in parts)


def _pull(container, run: str, local_dir: str) -> tuple:
    listed = _list(container, run)
    rels = {rel for rel, _ in listed}
    wanted = [(rel, b) for rel, b in listed
              if not _is_output(rel)
              and not any(other.startswith(rel + "/") for other in rels)]  # folder markers
    if not wanted:
        raise _Fail(2, f"NOT_FOUND {run}")
    if not all(_safe(rel) for rel, _ in wanted):
        raise _Fail(3, "ERROR unsafe blob name in run folder")
    if len(wanted) > MAX_FILES:
        raise _Fail(3, f"ERROR too many files ({len(wanted)} > {MAX_FILES})")
    total = sum(b.size or 0 for _, b in wanted)
    if total > MAX_BYTES:
        raise _Fail(3, f"ERROR inputs too large ({total} bytes > {MAX_BYTES})")

    root = Path(local_dir)
    if root.exists() and any(root.iterdir()):
        raise _Fail(3, "ERROR local dir is not empty")
    for rel, b in wanted:
        dest = root.joinpath(*rel.split("/"))
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(container.download_blob(b.name).readall())
        if b.last_modified is not None:
            stamp = b.last_modified.timestamp()
            os.utime(dest, (stamp, stamp))
    return 0, f"PULLED {len(wanted)} file(s)"


def _existing_output_dir(container, run: str) -> str:
    rels = [rel for rel, _ in _list(container, run)]
    if not rels:
        raise _Fail(2, f"NOT_FOUND {run}")
    return _output_dir(rels)


def _put(container, run: str, local_file: str, agent: dict) -> tuple:
    path = Path(local_file)
    exts = agent["output_extensions"]
    ext = path.suffix.lower()
    stem = path.name[:-len(ext)] if ext else ""
    if ext not in exts or not _OUT_STEM.fullmatch(stem):
        raise _Fail(3, "ERROR output name not allowed (letters, digits, space . _ ( ) -; "
                       + " ".join(exts) + ")")
    if not path.is_file():
        raise _Fail(3, f"ERROR local file not found: {path.name}")
    data = path.read_bytes()
    if len(data) > MAX_UPLOAD_BYTES:
        raise _Fail(3, f"ERROR output file too large ({len(data)} bytes)")
    name = f"{run}/{_existing_output_dir(container, run)}/{path.name}"
    container.upload_blob(name, data, overwrite=True, content_settings=_content_settings(
        CONTENT_TYPES.get(ext, "application/octet-stream")))
    return 0, f"UPLOADED {name}"


def execution_body(execution_id: str, state: str, result_line: str, credit_used: int,
                   fail_code: Optional[str] = None, limit_reset_on: Optional[str] = None) -> dict:
    """Body for the backend's update_agent_execution_log API.

    fail_code / limit_reset_on are sent only by run_guard.py (the hooks), only with
    FAIL, and limit_reset_on only together with a fail_code. The agent's own
    `status` call never sends them."""
    if state == "done":
        return {"execution_id": execution_id, "agent_execution_status": "SUCCESS",
                "credit_used": credit_used}
    reason = (result_line or "failed")[:255]
    body = {"execution_id": execution_id, "agent_execution_status": "FAIL",
            "agent_fail_reason": reason, "credit_used": credit_used}
    if fail_code:
        body["fail_code"] = fail_code
        if limit_reset_on:
            body["limit_reset_on"] = limit_reset_on
    return body


def _body_status_code(resp):
    """The 'status_code' inside a JSON response body: an int, None if there is no
    such field (or no JSON body), or 'invalid' if it is present but not a number."""
    try:
        body = resp.json()
    except Exception:
        return None
    if not isinstance(body, dict) or "status_code" not in body:
        return None
    try:
        return int(body["status_code"])
    except (TypeError, ValueError):
        return "invalid"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # urllib then raises HTTPError with the 3xx code


def _urllib_post(url: str, json: dict = None, headers: dict = None, timeout: float = 30,
                 allow_redirects: bool = False):
    """requests.post stand-in (stdlib only): JSON body, no redirects. Returns an
    object with .status_code and .json(); HTTP errors are returned, not raised.
    `allow_redirects` is accepted for requests compatibility; redirects are never followed."""
    data = _json.dumps(json).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={**(headers or {}), "Content-Type": "application/json"})
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=timeout) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read() or b""
    return SimpleNamespace(status_code=status,
                           json=lambda: _json.loads(raw.decode("utf-8")))


def notify_api(url: str, body: dict, headers: dict, post: Callable = None,
               sleep: Callable = time.sleep) -> str:
    """POST the result to the backend. Returns '' on success, else a short reason.

    Success = HTTP 2xx and, if the JSON body has a status_code, that it is 200.
    Retries connection errors and 5xx (3 attempts). Never echoes response bodies,
    headers or exception messages.
    """
    post = post or (requests.post if requests is not None else _urllib_post)
    reason = ""
    for attempt in range(3):
        if attempt:
            sleep(2 * attempt)
        try:
            # No redirects: a redirect would resend as GET and carry the key elsewhere.
            resp = post(url, json=body, headers=headers, timeout=30, allow_redirects=False)
        except Exception as exc:
            reason = type(exc).__name__
            continue
        if 200 <= resp.status_code < 300:
            inner = _body_status_code(resp)
            if inner is None or inner == 200:
                return ""
            return f"API status_code {inner}"
        reason = f"HTTP {resp.status_code}"
        if resp.status_code < 500:
            break
    return reason


def write_status_marker(state: str, marker: Optional[Path] = None) -> None:
    """Write the marker that tells run_guard.py (the hooks) to send nothing more."""
    marker = marker or STATUS_MARKER
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(f"{state} {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n",
                          encoding="utf-8")
    except OSError:
        pass


# The backend's answer when it rejects fail_code / limit_reset_on (not deployed yet,
# or no X-Routine-Key): as HTTP 400, or as status_code 400 in a 2xx JSON body.
_REJECTED = ("HTTP 400", "API status_code 400")


def send_status(execution_id: str, state: str, credit_used: int, result_line: str, environ,
                fail_code: Optional[str] = None, limit_reset_on: Optional[str] = None,
                post: Callable = None, sleep: Callable = time.sleep) -> tuple:
    """POST the result to STATUS_API_URL. Writes no marker. Returns (exit code, line):
    0 NOTIFIED | 0 STATUS_API_URL not set, API not called | 4 ERROR status API failed (...).

    Sends X-Routine-Key when ROUTINE_UPDATE_KEY is set. If the backend rejects a
    body with a fail_code, it is sent once more without fail_code and
    limit_reset_on, so the run is still closed."""
    url = environ.get("STATUS_API_URL", "")
    if not url:
        return 0, "STATUS_API_URL not set, API not called"
    headers = {"Accept": "application/json"}
    key = environ.get("ROUTINE_UPDATE_KEY", "")
    if key:
        headers["X-Routine-Key"] = key
    body = execution_body(execution_id, state, result_line, credit_used, fail_code, limit_reset_on)
    reason = notify_api(url, body, headers, post, sleep)
    if reason in _REJECTED and "fail_code" in body:
        first = reason
        reason = notify_api(url, execution_body(execution_id, state, result_line, credit_used),
                            headers, post, sleep)
        if not reason:
            return 0, f"NOTIFIED without fail_code ({first} with it)"
    if reason:
        return 4, f"ERROR status API failed ({reason})"
    return 0, "NOTIFIED"


def _status(ids, state: str, credit_used: int, result_line: str, environ) -> tuple:
    """Close the backend execution (execution_id = txn). Does not touch Blob, so
    it also works when the run folder is missing or the agent is unsupported."""
    # Marker first, even if the API call then fails: the agent's own result is final,
    # and the hooks must never send a FAIL over it (e.g. over a delivered output).
    write_status_marker(state)
    return send_status(ids[2], state, credit_used, result_line, environ)


def _ids_valid(ids) -> bool:
    tenant, agent, txn = ids
    return bool(_ID.fullmatch(tenant or "") and _AGENT_NAME.fullmatch(agent or "")
                and _ID.fullmatch(txn or ""))


def run(argv: list, environ: Mapping[str, str],
        make_container: Optional[Callable[[Mapping[str, str]], Any]] = None,
        agents: Optional[dict] = None) -> tuple:
    if not argv or argv[0] not in ("pull", "put", "status"):
        return 1, USAGE
    cmd, rest = argv[0], argv[1:]
    ids, extra = rest[:3], rest[3:]
    if len(ids) != 3 or not _ids_valid(ids):
        return 1, "INVALID_TRANSACTION"
    agents = load_agents() if agents is None else agents
    agent = agents.get(ids[1].casefold())
    if cmd in ("pull", "put") and len(extra) != 1:
        return 1, USAGE
    if cmd == "status":
        if len(extra) < 3 or extra[0] not in ("done", "failed") or not _CREDIT.fullmatch(extra[1]):
            return 1, USAGE
        # An agent this runner does not handle can still close its run, with 0.
        if int(extra[1]) > (agent["max_credit"] if agent else 0):
            return 1, USAGE
        return _status(ids, extra[0], int(extra[1]), extra[2], environ)
    factory = make_container or globals()["make_container"]
    if agent is None:
        return 5, f"UNSUPPORTED_AGENT {ids[1]}"
    for name in ENV_VARS:
        if not environ.get(name):
            return 3, f"ERROR {name} not set"

    run_dir = "/".join(ids)  # agent name exactly as received: Blob paths are case-sensitive
    try:
        container = factory(environ)
        if cmd == "pull":
            return _pull(container, run_dir, extra[0])
        return _put(container, run_dir, extra[0], agent)
    except _Fail as exc:
        return exc.code, exc.line
    except Exception as exc:  # never echo str(exc): it may contain secrets or URLs
        return 3, azure_error_line(exc)


def main() -> None:
    code, line = run(sys.argv[1:], os.environ)
    print(line)
    sys.exit(code)


if __name__ == "__main__":
    main()
