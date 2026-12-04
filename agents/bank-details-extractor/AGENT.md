# Agent: Bank Details Extractor

Reads Indian bank documents (cancelled cheques, passbooks, statements, bank
letters) from `input/bank_docs/` and lists every bank account found, with
its holder names, account number, IFSC, bank name, branch address and branch
state, in the `Outputformat.xlsx` template.

`S` below is `agents/bank-details-extractor/scripts`. Run every script on its
own, from the repo root, exactly in the form shown (RUNNER.md).

## Inputs

All paths relative to `work/run/`; names match ignoring case.

| What | Where | Required | If missing |
|---|---|---|---|
| documents | `INPUT/bank_docs/` and its subfolders; if there is no `bank_docs` folder, every file under `INPUT/` (run note) | yes | **No documents** |
| template | `CONFIG/Outputformat.xlsx`, else the only `.xlsx` in `CONFIG/`, else the default layout built into `build.py` (run note) | no | default layout |
| run parameters | none: this agent has no `input.json` | | |
| config | none: this agent has no `config.json` | | |

If `INPUT/input.json` or `CONFIG/config.json` is there anyway, do not read it;
record the run note "input.json / config.json is not used by this agent and was ignored".

Supported document files: `.pdf` (text or scanned), `.jpg`, `.jpeg`, `.png`,
`.tif`, `.tiff`. Other files are listed as *Not supported* on the Files sheet.
Only the first 5 pages of a PDF are read (run note when a PDF has more).

## Validate (before the work)

Done by step 1 below: `prepare.py` printing `NO_DOCUMENTS …` → **No documents**.

## Procedure

### Step 1: prepare

```bash
python3 agents/bank-details-extractor/scripts/prepare.py work/run work/prep
```

It prints `PREPARED <n> document(s) (<u> not supported, <r> unreadable)`,
then `NOTE …` lines (keep them as run notes). `NO_DOCUMENTS …` → **No
documents**. `ERROR …` or anything else → **Unexpected**.

It writes `work/prep/manifest.json`, which lists every input file with an
`id` (`001`, `002`, …), its `file` path (relative to the documents folder),
its `status` (`ready`, `unsupported`, `unreadable`) and, for ready files,
its `pages`: the page image `work/prep/pages/<id>_p<n>.png` and, when there
is one, the PDF's own text (`<id>_p<n>.text.txt`). Page images are as the
file stores them (photos turned by their camera orientation); a scanned page
may be sideways or upside down, and you turn it in step 2.

### Step 2: read every document

This is the step RUNNER.md section 5 allows to be done by looking at the
page images. Do it for every `ready` file in the manifest, in `id` order,
one document at a time:

1. Open every page image of the document (the `.png` file) and first check
   its orientation. Pages are not turned automatically. If a page is
   sideways or upside down, turn it before you read any value from it:
   ```bash
   python3 agents/bank-details-extractor/scripts/view.py work/prep <id> <page> rotate <degrees>
   ```
   `<degrees>` is the clockwise turn from the file as stored: text running
   bottom-to-top → `90`; upside down → `180`; text running top-to-bottom →
   `270`. It prints `VIEW <path>`; open that image and read from it.
2. Read every (upright) page image, and its `.text.txt` when there is one.
   The image is what counts; the text layer helps you find and confirm
   values. A statement's details may be spread over several pages (the
   branch address is often on the last page).
3. Before you write an account number or IFSC, zoom in on it unless the
   text layer (`.text.txt`) shows exactly the same characters:
   ```bash
   python3 agents/bank-details-extractor/scripts/view.py work/prep <id> <page> zoom <x0> <y0> <x1> <y1>
   ```
   The box is fractions (0–1) of the upright page's width and height, e.g.
   `0 0.4 0.5 0.8`. Read the digits one by one from the zoomed image. Also
   zoom on small branch-address text and on names you cannot read clearly.
4. Apply `instructions.txt` to decide each value.
5. Write `work/extract/<id>.json` (format below). Then go to the next
   document. Never let one document's values fill another's, and never use
   a file or folder name as a value.

Reading format, `work/extract/<id>.json`:

```json
{
  "file": "<the file's path exactly as in the manifest>",
  "document_type": "cheque | passbook | statement | bank letter | other bank document | not a bank document",
  "unreadable": null,
  "notes": [],
  "accounts": [
    {
      "account_holder_name1": "string or null",
      "account_holder_name2": null,
      "account_holder_name3": null,
      "account_number": "string or null",
      "account_number_label": "the label printed next to it, e.g. A/c No",
      "bank_name": "string or null",
      "branch_address": "string or null",
      "branch_state": "string or null",
      "ifsc_code": "string or null",
      "page": 1,
      "notes": []
    }
  ]
}
```

- `document_type`: exactly one of the listed values.
- `unreadable`: `null`, or a short reason when the document cannot be read
  at all (blank, too blurred, cut off). Then `accounts` is `[]`.
- `notes` (document level): short plain-English remarks for the Files sheet.
- `accounts`: one entry per distinct bank account the document shows (a
  cheque shows one; a letter may list several). Same account on several
  pages → one entry. A bank document with no readable details → `[]`.
- Values exactly as printed (case, spelling); `null` when not printed or not
  clear. No other keys. `page` is the page the account number is on.
- account `notes`: short plain-English remarks for this row's Remarks cell
  (e.g. "Holder name is cut off at the edge of the scan").

### Step 3: build the workbook

```bash
python3 agents/bank-details-extractor/scripts/build.py work/run work/prep work/extract work/out X
```

(`X` is the transaction_id, as in RUNNER.md.) It cleans the values, works
out the branch state, merges, fills the template and checks the saved file
(see Output and Checks). It prints:

- `BUILT <file>`, `SUMMARY …`, `CREDIT <n>`, `CHECKS OK` or
  `CHECKS FAILED <reason>`, then `NOTE …` lines (run notes) → go on below.
- `MISSING_EXTRACTION <ids>` or `INVALID_EXTRACTION <id>: <problem>` → write
  or fix those reading files and run step 3 again. If it still fails after
  3 attempts → **Unexpected**.
- `TEMPLATE_UNUSABLE …` → **Template unusable**.
- `ERROR …` or anything else → **Unexpected**.

After `BUILT`, open the workbook in a Python script and look at the Remarks
column. For each row whose remark says "please verify", look at that value
again (zoom). If your reading was wrong, correct the reading file and run
step 3 again. If your reading was right, leave it: the remark stays for the
reviewer. Do this review once; then deliver.

## Output

- One `.xlsx` (the only extension in `agents.json`), built by `build.py` with
  openpyxl: `work/out/Bank_Details_<X>.xlsx`, or
  `work/out/Bank_Details_<X>_CHECK_FAILED.xlsx` if a check failed.
- Data sheet: the template sheet whose header row has an account-number and
  an IFSC column. Columns are matched by header name (ignoring case,
  spacing and punctuation; known aliases such as `A/c No`, `IFSC`, `Holder
  Name`). Default columns: S.No, Account Holder Name 1–3, Account Number,
  IFSC Code, Bank Name, Branch Address, Branch State, Source Files, Remarks.
  Account number and IFSC are written as text. Columns the template does not
  have are not written (run note); if it has fewer holder-name columns than
  an account has holders, the extra names are joined with ` / `.
- One row per bank account. Rows from different documents are merged when
  their account number and IFSC are both present and equal; differing
  values are kept from the first file and listed in Remarks. Masked account
  numbers (e.g. `XXXXXXXXXXX5541`) are never merged.
- Files sheet (the template's, or a new `Files` sheet): every input file with
  its status (`Extracted`, `Merged`, `No details found`, `Not a bank
  document`, `Unreadable`, `Not supported`), the rows it gave, and remarks.

## Checks

`build.py` re-opens the saved workbook and checks that every account number
and IFSC cell holds exactly the value read, as text, with a valid IFSC; that
there are no rows beyond the data; that the Files sheet lists every input
file with a status; and that no account number + IFSC pair appears twice.
`CHECKS FAILED <reason>` → the file is already named `…_CHECK_FAILED.xlsx`;
deliver it as **Check failed**.

## Credit

`credit_used` = the `CREDIT` line of `build.py`: the number of input files
with status `Extracted` or `Merged` (documents from which at least one bank
account was read). Range `0`–`60` (same as `agents.json`). Same count for
**Completed** and **Check failed**; **Nothing read** and early stops send `0`.

## Result messages (this agent)

Placeholders, from the `SUMMARY` line: `{accounts}` = `accounts`, `{read}` =
`read`, `{documents}` = `documents`; `{file}` = the uploaded file name.

| Situation | `status` | Result message |
|---|---|---|
| **Completed**: uploaded, `CHECKS OK`, `read` ≥ 1 | `done` | `Bank details extracted: {accounts} account(s) from {read} of {documents} file(s). Report: {file}` |
| **Check failed**: uploaded, name ends `_CHECK_FAILED` | `failed` | `Bank details extracted: {accounts} account(s) from {read} of {documents} file(s), but some final checks did not pass. Please review the report before using it: {file}` |
| **Nothing read**: uploaded, `CHECKS OK`, `read` = 0 | `failed` | `No bank details could be read from the uploaded files. The report lists each file and the reason: {file}` |
| **No documents** (step 1) | `failed` | `No bank documents were found in the bank_docs folder. Please upload them and run again.` |
| **Template unusable** (step 3) | `failed` | `The output template (Outputformat.xlsx) has no Account Number and IFSC columns. Please check the template.` |

**Completed**, **Check failed** and **Nothing read** all deliver the workbook
(RUNNER.md section 6) and send the `CREDIT` count (0 for **Nothing read**).

## Final reply (Completed / Check failed / Nothing read)

At most 6 lines:
1. `Documents: <documents> files, <read> read, <accounts> accounts (<merged> merged rows)`.
2. Files not read, by status with counts (e.g. `Not supported: 1 (prompt.txt)`).
3. Rows with "please verify" remarks: count and their S.No.
4. Template used (client template or default).
5. For **Check failed**: the `CHECKS FAILED` reason.
