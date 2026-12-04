#!/usr/bin/env python3
"""Build the Bank Details workbook from the readings of each document.

Usage (from the repo root):
    python3 agents/bank-details-extractor/scripts/build.py work/run work/prep work/extract work/out <transaction_id>

Reads work/prep/manifest.json (from prepare.py) and one work/extract/<id>.json
per prepared document (written by the agent, format in AGENT.md), then:
  - cleans every value (names, account number, IFSC, address) and works out
    the branch state from the address and PIN code;
  - checks the bank name against the IFSC prefix and the account number and
    IFSC against the PDF's own text layer (when the account's page has one),
    adding remarks;
  - merges rows whose account number and IFSC are both present and equal;
  - fills the template (config/Outputformat.xlsx, else the only .xlsx in
    config/, else the built-in default layout) and a Files sheet listing every input
    file, and saves work/out/Bank_Details_<transaction_id>.xlsx;
  - re-opens the saved workbook and checks it. If a check fails the file is
    renamed to Bank_Details_<transaction_id>_CHECK_FAILED.xlsx.

Prints:
    BUILT <file name>
    SUMMARY documents=<n> read=<n> accounts=<n> merged=<n> no_details=<n> not_bank=<n> unreadable=<n> unsupported=<n>
            (documents/read count uploaded files, an email once; the status counts
            count Files-sheet rows, so each part of an email is counted)
    CREDIT <n>  (= read)
    CHECKS OK | CHECKS FAILED <reason>
    NOTE ... (zero or more)
or, without writing a workbook:
    MISSING_EXTRACTION <id> ... | INVALID_EXTRACTION <id>: <problem> (exit 2)
    TEMPLATE_UNUSABLE <reason> (exit 3) | ERROR <reason> (exit 4)
"""
from __future__ import annotations

import copy
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (COLUMN_ALIASES, DOCUMENT_TYPES, FIELDS, FILES_SHEET_ALIASES,  # noqa: E402
                    IFSC_BANKS, IFSC_RE, account_number, alnum_upper, bank_matches_ifsc,
                    canonical_state, clean_name, clean_text, digits_only, ifsc_code,
                    match_columns, pins_in_text, state_from_pin, states_in_text)

DEFAULT_TEMPLATE = None   # find_template: None = the built-in layout (default_workbook)
ACCOUNT_KEYS = set(FIELDS) | {"page", "account_number_label", "notes"}
DOC_KEYS = {"file", "document_type", "unreadable", "accounts", "notes"}
HEADER_SCAN_ROWS = 15
_TXN = re.compile(r"[A-Za-z0-9_-]+")


class BuildError(Exception):
    def __init__(self, code: int, lines: list):
        super().__init__("\n".join(lines))
        self.code, self.lines = code, lines


@dataclass
class Row:
    names: list
    account: Optional[str]
    account_kind: Optional[str]
    ifsc: Optional[str]
    bank: Optional[str]
    address: Optional[str]
    state: Optional[str]
    sources: list = field(default_factory=list)
    remarks: list = field(default_factory=list)   # (file, text)

    @property
    def key(self):
        if self.account_kind == "digits" and self.ifsc:
            return self.account, self.ifsc
        return None

    def is_empty(self) -> bool:
        return not (self.names or self.account or self.ifsc or self.bank or self.address)


# --- reading inputs -------------------------------------------------------------------

def _child(folder: Path, name: str):
    if not folder.is_dir():
        return None
    for p in sorted(folder.iterdir()):
        if p.name.casefold() == name:
            return p
    return None


def find_template(run_dir: Path):
    """(template path, run note or None)."""
    config = _child(run_dir, "config")
    if config is not None and config.is_dir():
        files = [p for p in sorted(config.iterdir()) if p.is_file()]
        named = [p for p in files if p.name.casefold() == "outputformat.xlsx"]
        if named:
            return named[0], None
        xlsx = [p for p in files if p.suffix.lower() == ".xlsx" and not p.name.startswith("~$")]
        if len(xlsx) == 1:
            return xlsx[0], f"Template {xlsx[0].name} from the config folder was used."
        if len(xlsx) > 1:
            return DEFAULT_TEMPLATE, ("Several .xlsx files in the config folder and none named "
                                      "Outputformat.xlsx; the default template was used.")
    return DEFAULT_TEMPLATE, "No Outputformat.xlsx in the config folder; the default template was used."


def validate_extraction(data, entry: dict) -> list:
    problems = []
    if not isinstance(data, dict):
        return ["not a JSON object"]
    extra = set(data) - DOC_KEYS
    if extra:
        problems.append(f"unknown keys {sorted(extra)}")
    if data.get("file") != entry["file"]:
        problems.append(f'"file" must be "{entry["file"]}"')
    if data.get("document_type") not in DOCUMENT_TYPES:
        problems.append(f'"document_type" must be one of {list(DOCUMENT_TYPES)}')
    if data.get("unreadable") is not None and not isinstance(data.get("unreadable"), str):
        problems.append('"unreadable" must be null or a reason')
    notes = data.get("notes", [])
    if not (isinstance(notes, list) and all(isinstance(n, str) for n in notes)):
        problems.append('"notes" must be a list of strings')
    accounts = data.get("accounts")
    if not isinstance(accounts, list):
        return problems + ['"accounts" must be a list']
    pages = {p["page"] for p in entry.get("pages", [])}
    for i, acc in enumerate(accounts, start=1):
        if not isinstance(acc, dict):
            problems.append(f"account {i} is not an object")
            continue
        extra = set(acc) - ACCOUNT_KEYS
        if extra:
            problems.append(f"account {i}: unknown keys {sorted(extra)}")
        for key in FIELDS + ("account_number_label",):
            if acc.get(key) is not None and not isinstance(acc.get(key), str):
                problems.append(f"account {i}: {key} must be a string or null")
        if "page" in acc and acc["page"] not in pages:
            problems.append(f"account {i}: page must be one of {sorted(pages)}")
        notes = acc.get("notes", [])
        if not (isinstance(notes, list) and all(isinstance(n, str) for n in notes)):
            problems.append(f"account {i}: notes must be a list of strings")
    return problems


def load_extractions(extract_dir: Path, manifest: dict) -> dict:
    ready = [f for f in manifest["files"] if f["status"] == "ready"]
    missing = [f["id"] for f in ready if not (extract_dir / f"{f['id']}.json").is_file()]
    if missing:
        raise BuildError(2, ["MISSING_EXTRACTION " + " ".join(missing)])
    out, problems = {}, []
    for f in ready:
        try:
            data = json.loads((extract_dir / f"{f['id']}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            problems.append(f"INVALID_EXTRACTION {f['id']}: not valid JSON ({type(exc).__name__})")
            continue
        for p in validate_extraction(data, f):
            problems.append(f"INVALID_EXTRACTION {f['id']}: {p}")
        out[f["id"]] = data
    if problems:
        raise BuildError(2, problems)
    return out


def page_texts(prep_dir: Path, entry: dict) -> str:
    parts = []
    for page in entry.get("pages", []):
        if page.get("text_layer"):
            path = prep_dir / "pages" / page["text_layer"]
            if path.is_file():
                parts.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(parts)


def check_text(prep_dir: Path, entry: dict, page) -> str:
    """Text to check an account's number and IFSC against: the document's whole
    text layer, but only when the page the account was read from has one
    (every page, when the reading names no page). Otherwise "" (no check), so a
    value read from a scanned page is never flagged against another page's text."""
    pages = entry.get("pages", [])
    if page is None:
        has_text = bool(pages) and all(p.get("text_layer") for p in pages)
    else:
        has_text = any(p["page"] == page and p.get("text_layer") for p in pages)
    return page_texts(prep_dir, entry) if has_text else ""


# --- one account ----------------------------------------------------------------------

def resolve_state(address: Optional[str], claimed: Optional[str]):
    """(state or None, [remarks]). Order: a state named in the address, then the
    PIN code, then the reader's state (worked out from the city)."""
    remarks = []
    named = states_in_text(address)
    pins = pins_in_text(address)
    pin_states = {p: state_from_pin(p) for p in pins}
    known_pin_states = {s for s in pin_states.values() if s}
    claimed_state = canonical_state(claimed)
    if claimed and not claimed_state:
        remarks.append(f'Branch state "{claimed}" is not an Indian state or union territory; not used')
    state = None
    if len(named) == 1:
        state = named[0]
        if known_pin_states and state not in known_pin_states:
            pin = next(p for p, s in pin_states.items() if s and s != state)
            remarks.append(f"PIN code {pin} belongs to {pin_states[pin]}, but the address names {state}; please verify")
    elif len(named) > 1:
        both = [s for s in named if s in known_pin_states]
        if len(both) == 1:
            state = both[0]
        else:
            remarks.append(f"The address names more than one state ({', '.join(named)}); branch state left blank")
    elif len(known_pin_states) == 1:
        state = next(iter(known_pin_states))
    elif len(known_pin_states) > 1:
        remarks.append("The address has PIN codes of different states; branch state left blank")
    elif claimed_state:
        state = claimed_state
        remarks.append(f"Branch state {state} worked out from the city in the address")
    if state and claimed_state and claimed_state != state:
        remarks.append(f"Branch state read as {claimed_state}, but the address/PIN code gives {state}; {state} used")
    return state, remarks


def make_row(acc: dict, file: str, text: str) -> Row:
    remarks = []
    names = [n for n in (clean_name(acc.get(f"account_holder_name{i}")) for i in (1, 2, 3)) if n]
    account, kind, r = account_number(acc.get("account_number"))
    if r:
        remarks.append(r)
    ifsc, r = ifsc_code(acc.get("ifsc_code"))
    if r:
        remarks.append(r)
    bank = clean_text(acc.get("bank_name"))
    address = clean_text(acc.get("branch_address"))
    state, rs = resolve_state(address, clean_text(acc.get("branch_state")))
    remarks.extend(rs)
    if bank and ifsc and bank_matches_ifsc(bank, ifsc) is False:
        remarks.append(f"Bank name does not match the IFSC prefix {ifsc[:4]} "
                       f"({IFSC_BANKS[ifsc[:4]][0]}); please verify")
    if text.strip():
        unconfirmed = []
        if kind == "digits" and account not in digits_only(text):
            unconfirmed.append("account number")
        if ifsc and ifsc.replace("O", "0") not in alnum_upper(text).replace("O", "0"):
            unconfirmed.append("IFSC")
        if unconfirmed:
            remarks.append("Not found in the document's text, please verify: " + ", ".join(unconfirmed))
    for note in acc.get("notes", []) or []:
        note = clean_text(note)
        if note:
            remarks.append(note)
    if not account and kind is None and acc.get("account_number") in (None, ""):
        remarks.append("No account number with an account-number label was found")
    if not ifsc and acc.get("ifsc_code") in (None, ""):
        remarks.append("No IFSC found")
    return Row(names=names, account=account, account_kind=kind, ifsc=ifsc, bank=bank,
               address=address, state=state, sources=[file],
               remarks=[(file, t) for t in remarks])


def _same(a: Optional[str], b: Optional[str]) -> bool:
    norm = lambda s: re.sub(r"[^a-z0-9]", "", (s or "").casefold())  # noqa: E731
    return norm(a) == norm(b)


def merge_into(existing: Row, new: Row, file: str) -> None:
    for i in range(max(len(existing.names), len(new.names))):
        old = existing.names[i] if i < len(existing.names) else None
        cur = new.names[i] if i < len(new.names) else None
        if old is None and cur:
            existing.names.append(cur)
        elif old and cur and not _same(old, cur):
            existing.remarks.append((file, f'Account holder name {i + 1} differs: "{cur}"'))
    for attr, label in (("bank", "Bank name"), ("address", "Branch address"), ("state", "Branch state")):
        old, cur = getattr(existing, attr), getattr(new, attr)
        if not old and cur:
            setattr(existing, attr, cur)
        elif old and cur and not _same(old, cur):
            existing.remarks.append((file, f'{label} differs: "{cur}"'))
    if file not in existing.sources:
        existing.sources.append(file)
    existing.remarks.extend(new.remarks)


def collect(manifest: dict, extractions: dict, prep_dir: Path):
    """(rows, file results). File result: {file, status, rows, remarks}."""
    rows, by_key, results = [], {}, []
    for entry in manifest["files"]:
        file = entry["file"]
        result = {"file": file, "parent": entry.get("parent", file), "status": None, "rows": [],
                  "remarks": list(entry.get("remarks", []))}
        results.append(result)
        if entry.get("pages_skipped"):
            result["remarks"].append(f"Only the first {len(entry['pages'])} of {entry['pages_total']} pages were read")
        if entry["status"] == "unsupported":
            result.update(status="Not supported")
            result["remarks"].append(entry["reason"])
            continue
        if entry["status"] == "unreadable":
            result.update(status="Unreadable")
            result["remarks"].append(entry["reason"])
            continue
        data = extractions[entry["id"]]
        result["remarks"].extend(n for n in (clean_text(x) for x in data.get("notes", [])) if n)
        if data.get("unreadable"):
            result.update(status="Unreadable")
            result["remarks"].append(clean_text(data["unreadable"]))
            continue
        if data["document_type"] == "not a bank document":
            result.update(status="Not a bank document")
            continue
        new_rows = merged = 0
        for acc in data["accounts"]:
            row = make_row(acc, file, check_text(prep_dir, entry, acc.get("page")))
            if row.is_empty():
                continue
            if row.key and row.key in by_key:
                target = by_key[row.key]
                merge_into(target, row, file)
                merged += 1
            else:
                rows.append(row)
                target = row
                if row.key:
                    by_key[row.key] = row
                new_rows += 1
            n = next(i for i, r in enumerate(rows, start=1) if r is target)
            if n not in result["rows"]:
                result["rows"].append(n)
        if new_rows:
            result["status"] = "Extracted"
        elif merged:
            result["status"] = "Merged"
            others = sorted({s for n in result["rows"] for s in rows[n - 1].sources if s != file})
            result["remarks"].append("Same account as " + ", ".join(others))
        else:
            result["status"] = "No details found"
    return rows, results


# --- workbook -------------------------------------------------------------------------

DEFAULT_COLUMNS = (
    ("S.No", 6), ("Account Holder Name 1", 32), ("Account Holder Name 2", 28),
    ("Account Holder Name 3", 28), ("Account Number", 22), ("IFSC Code", 14),
    ("Bank Name", 28), ("Branch Address", 60), ("Branch State", 18),
    ("Source Files", 40), ("Remarks", 70),
)
DEFAULT_FILES_COLUMNS = (("File", 48), ("Status", 20), ("Row(s)", 10), ("Remarks", 70))


def default_workbook():
    """The default template, built in memory: sheet "Bank Details" and sheet "Files",
    headers in row 1, row 2 carrying the data style that every row copies."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    thin = Side(style="thin", color="BFBFBF")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    def sheet(ws, columns, text_columns=()):
        for col, (title, width) in enumerate(columns, start=1):
            head = ws.cell(row=1, column=col, value=title)
            head.font = Font(bold=True, color="FFFFFF")
            head.fill = PatternFill("solid", fgColor="1F4E78")
            head.border = border
            head.alignment = Alignment(vertical="center", wrap_text=True)
            ws.column_dimensions[head.column_letter].width = width
            data = ws.cell(row=2, column=col)
            data.border = border
            data.alignment = Alignment(vertical="top", wrap_text=True)
            if title in text_columns:
                data.number_format = "@"
        ws.freeze_panes = "A2"

    wb = Workbook()
    wb.active.title = "Bank Details"
    sheet(wb.active, DEFAULT_COLUMNS, {"Account Number", "IFSC Code"})
    sheet(wb.create_sheet("Files"), DEFAULT_FILES_COLUMNS)
    return wb


def map_template(wb):
    for ws in wb.worksheets:
        for r in range(1, min(ws.max_row, HEADER_SCAN_ROWS) + 1):
            cells = [(c.column, c.value) for c in ws[r] if c.value is not None]
            cols = match_columns(cells, COLUMN_ALIASES)
            if "account_number" in cols and "ifsc_code" in cols:
                return ws, r, cols
    return None


def find_files_sheet(wb, data_ws):
    for ws in wb.worksheets:
        if ws is data_ws:
            continue
        for r in range(1, min(ws.max_row, HEADER_SCAN_ROWS) + 1):
            cells = [(c.column, c.value) for c in ws[r] if c.value is not None]
            cols = match_columns(cells, FILES_SHEET_ALIASES)
            if "file" in cols and "status" in cols:
                return ws, r, cols
    return None


def _row_styles(ws, r: int) -> dict:
    return {c.column: (copy.copy(c.font), copy.copy(c.border), copy.copy(c.fill),
                       copy.copy(c.alignment), c.number_format) for c in ws[r] if c.has_style}


def _clear_below(ws, header_row: int) -> None:
    for row in ws.iter_rows(min_row=header_row + 1, max_row=max(ws.max_row, header_row + 1)):
        for c in row:
            c.value = None


def _put(ws, r: int, col: int, value, styles: dict, text: bool = False) -> None:
    cell = ws.cell(row=r, column=col)
    if col in styles:
        font, border, fill, align, fmt = styles[col]
        cell.font, cell.border, cell.fill, cell.alignment, cell.number_format = \
            copy.copy(font), copy.copy(border), copy.copy(fill), copy.copy(align), fmt
    if text:
        cell.number_format = "@"
    cell.value = value


def _remarks_text(row: Row) -> Optional[str]:
    multi = len(row.sources) > 1
    seen, parts = set(), []
    for file, text in row.remarks:
        item = f"{file}: {text}" if multi else text
        if item not in seen:
            seen.add(item)
            parts.append(item)
    return "; ".join(parts) or None


def write_workbook(template: Path, rows: list, results: list, out_path: Path) -> list:
    """Fill the template; returns run notes."""
    from openpyxl import load_workbook
    from openpyxl.styles import Font
    notes = []
    wb = default_workbook() if template is None else load_workbook(template)
    mapped = map_template(wb)
    if mapped is None:
        raise BuildError(3, ["TEMPLATE_UNUSABLE no sheet has both an account number and an IFSC column"])
    ws, hr, cols = mapped
    missing = [f for f in ("account_holder_name1", "bank_name", "branch_address", "branch_state",
                           "source_files", "remarks") if f not in cols]
    if missing:
        notes.append(f"Template sheet {ws.title} has no column for: {', '.join(missing)}; those values were not written.")
    # Holder-name columns in order; names without a column of their own go into
    # the last one there is, joined with " / ".
    slots = [cols[f] for f in ("account_holder_name1", "account_holder_name2", "account_holder_name3")
             if f in cols]
    styles = _row_styles(ws, hr + 1)
    _clear_below(ws, hr)
    for i, row in enumerate(rows, start=1):
        r = hr + i
        if "sno" in cols:
            _put(ws, r, cols["sno"], i, styles)
        if slots:
            names = list(row.names)
            values = names[:len(slots) - 1] + [" / ".join(names[len(slots) - 1:]) or None]
            for col, value in zip(slots, values + [None] * len(slots)):
                _put(ws, r, col, value, styles)
        for fld, value, text in (("account_number", row.account, True), ("ifsc_code", row.ifsc, True),
                                 ("bank_name", row.bank, False), ("branch_address", row.address, False),
                                 ("branch_state", row.state, False),
                                 ("source_files", "; ".join(row.sources), False),
                                 ("remarks", _remarks_text(row), False)):
            if fld in cols:
                _put(ws, r, cols[fld], value, styles, text)
    if slots and any(len(r.names) > len(slots) for r in rows):
        notes.append("The template has fewer holder-name columns than some accounts have holders; "
                     "extra names were joined with ' / '.")

    files = find_files_sheet(wb, ws)
    if files is None:
        fws = wb.create_sheet("Files")
        for col, head in enumerate(("File", "Status", "Row(s)", "Remarks"), start=1):
            fws.cell(row=1, column=col, value=head).font = Font(bold=True)
        for col, width in zip("ABCD", (48, 20, 10, 70)):
            fws.column_dimensions[col].width = width
        fhr, fcols = 1, {"file": 1, "status": 2, "rows": 3, "remarks": 4}
    else:
        fws, fhr, fcols = files
    fstyles = _row_styles(fws, fhr + 1)
    _clear_below(fws, fhr)
    for i, res in enumerate(results, start=1):
        r = fhr + i
        _put(fws, r, fcols["file"], res["file"], fstyles)
        _put(fws, r, fcols["status"], res["status"], fstyles)
        if "rows" in fcols:
            _put(fws, r, fcols["rows"], ", ".join(str(n) for n in res["rows"]) or None, fstyles)
        if "remarks" in fcols:
            _put(fws, r, fcols["remarks"], "; ".join(x for x in res["remarks"] if x) or None, fstyles)
    wb.active = wb.worksheets.index(ws)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out_path)
    return notes


def check_workbook(path: Path, rows: list, results: list) -> Optional[str]:
    """None if the saved workbook holds exactly what was built, else the reason."""
    from openpyxl import load_workbook
    wb = load_workbook(path)
    ws, hr, cols = map_template(wb)
    for i, row in enumerate(rows, start=1):
        acct = ws.cell(row=hr + i, column=cols["account_number"]).value
        ifsc = ws.cell(row=hr + i, column=cols["ifsc_code"]).value
        if acct != row.account or (acct is not None and not isinstance(acct, str)):
            return f"row {i}: account number in the workbook is not the value read"
        if ifsc != row.ifsc or (ifsc is not None and not IFSC_RE.fullmatch(ifsc)):
            return f"row {i}: IFSC in the workbook is not a valid IFSC"
        if acct is not None and not re.fullmatch(r"\d{1,30}|[X\d]{1,30}", acct):
            return f"row {i}: account number has characters other than digits"
    extra = [r for r in range(hr + len(rows) + 1, ws.max_row + 1)
             if any(c.value not in (None, "") for c in ws[r])]
    if extra:
        return f"{len(extra)} unexpected row(s) below the data"
    fws, fhr, fcols = find_files_sheet(wb, ws)
    listed = [fws.cell(row=fhr + i, column=fcols["file"]).value for i in range(1, len(results) + 1)]
    if listed != [r["file"] for r in results]:
        return "the Files sheet does not list every input file"
    if any(not r["status"] for r in results):
        return "a file has no status"
    keys = [r.key for r in rows if r.key]
    if len(keys) != len(set(keys)):
        return "an account number and IFSC pair appears on more than one row"
    return None


def build(run_dir: Path, prep_dir: Path, extract_dir: Path, out_dir: Path, txn: str) -> list:
    if not _TXN.fullmatch(txn or ""):
        raise BuildError(4, ["ERROR transaction id not valid"])
    manifest = json.loads((prep_dir / "manifest.json").read_text(encoding="utf-8"))
    extractions = load_extractions(extract_dir, manifest)
    rows, results = collect(manifest, extractions, prep_dir)
    template, note = find_template(run_dir)
    notes = [note] if note else []   # prepare.py's notes were printed in step 1
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("*.xlsx"):
        old.unlink()
    out_path = out_dir / f"Bank_Details_{txn}.xlsx"
    notes.extend(write_workbook(template, rows, results, out_path))
    problem = check_workbook(out_path, rows, results)
    if problem:
        failed = out_dir / f"Bank_Details_{txn}_CHECK_FAILED.xlsx"
        out_path.rename(failed)
        out_path = failed
    count = lambda s: sum(r["status"] == s for r in results)  # noqa: E731
    # Documents and credit are counted per uploaded file: an email counts once,
    # however many of its parts (body, attachments) were read.
    documents = len(dict.fromkeys(r["parent"] for r in results))
    credit = len({r["parent"] for r in results if r["status"] in ("Extracted", "Merged")})
    merged_rows = sum(len(r.sources) > 1 for r in rows)
    lines = [f"BUILT {out_path.name}",
             f"SUMMARY documents={documents} read={credit} accounts={len(rows)} merged={merged_rows} "
             f"no_details={count('No details found')} not_bank={count('Not a bank document')} "
             f"unreadable={count('Unreadable')} unsupported={count('Not supported')}",
             f"CREDIT {credit}",
             "CHECKS OK" if problem is None else f"CHECKS FAILED {problem}"]
    lines.extend(f"NOTE {n}" for n in notes)
    return lines


def main() -> None:
    if len(sys.argv) != 6:
        print("USAGE build.py <run_dir> <prep_dir> <extract_dir> <out_dir> <transaction_id>")
        sys.exit(1)
    try:
        lines = build(*(Path(a) for a in sys.argv[1:5]), sys.argv[5])
        code = 0
    except BuildError as exc:
        lines, code = exc.lines, exc.code
    except Exception as exc:
        lines, code = [f"ERROR build failed ({type(exc).__name__})"], 4
    print("\n".join(lines))
    sys.exit(code)


if __name__ == "__main__":
    main()
