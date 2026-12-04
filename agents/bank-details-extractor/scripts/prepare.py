#!/usr/bin/env python3
"""Prepare a run's bank documents for reading.

Usage (from the repo root):
    python3 agents/bank-details-extractor/scripts/prepare.py work/run work/prep

Finds every file under INPUT/bank_docs/ (names matched ignoring case; if that
folder is missing, every file under INPUT/). An email (.eml, .msg) is split by
emails.py into its body and attachments; each part is saved as
<prep_dir>/attachments/<id><ext> and listed as its own entry, named
"<email> (body)" or "<email> › <attachment>", with "parent" = the email.
For each supported file or part (PDF, JPG, PNG, TIFF) writes into
<prep_dir>/pages/:
    <id>_p<n>.png        the page as an image, as stored (photos turned by their
                         EXIF orientation); the agent turns sideways pages
                         upright with view.py
    <id>_p<n>.text.txt   the PDF's own text layer, when it has one
and <prep_dir>/manifest.json listing every file, its pages and its status.

Prints one line:
    PREPARED <n> document(s) (<u> not supported, <r> unreadable)
    NO_DOCUMENTS <reason>
then zero or more lines starting NOTE.
Exit code 0 for PREPARED, 2 for NO_DOCUMENTS, 3 for an unexpected error.
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import emails  # noqa: E402
from common import DOCS_FOLDER, EMAIL_EXTENSIONS, SUPPORTED_EXTENSIONS  # noqa: E402

MAX_PAGES = 5          # pages read per PDF; bank details are on the first pages
VIEW_MAX = 2000        # longest side of a page image, in pixels


def _child(folder: Path, name: str):
    if not folder.is_dir():
        return None
    for p in sorted(folder.iterdir()):
        if p.is_dir() and p.name.casefold() == name:
            return p
    return None


def _scale(img, longest: int):
    w, h = img.size
    factor = longest / max(w, h)
    if factor >= 1:
        return img
    from PIL import Image
    return img.resize((max(1, round(w * factor)), max(1, round(h * factor))), Image.LANCZOS)


def render_pdf_page(path: Path, index: int, longest: int):
    import pymupdf
    from PIL import Image
    with pymupdf.open(path) as doc:
        page = doc[index]
        zoom = min(longest / max(page.rect.width, page.rect.height), 8)
        pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
        return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)


def load_image(path: Path):
    from PIL import Image, ImageOps
    with Image.open(path) as img:
        img = ImageOps.exif_transpose(img)
        return img.convert("RGB")


def page_image(source: Path, page: int, longest: int):
    """Upright-as-stored image of one page (1-based), longest side <= longest."""
    if source.suffix.lower() == ".pdf":
        return render_pdf_page(source, page - 1, longest)
    return _scale(load_image(source), longest)


def rotate(img, degrees: int):
    """Turn the image clockwise by 0/90/180/270 degrees."""
    return img.rotate(-degrees, expand=True) if degrees % 360 else img


def _write(path: Path, text: str) -> str:
    path.write_text(text, encoding="utf-8")
    return path.name


def prepare_file(source: Path, file_id: str, pages_dir: Path) -> dict:
    entry = {"id": file_id, "status": "ready", "reason": None, "pages": [],
             "pages_total": 1, "pages_skipped": 0}
    if source.suffix.lower() == ".pdf":
        import pymupdf
        with pymupdf.open(source) as doc:
            if doc.needs_pass:
                return {**entry, "status": "unreadable", "reason": "The PDF is password-protected"}
            if len(doc) == 0:
                return {**entry, "status": "unreadable", "reason": "The PDF has no pages"}
            entry["pages_total"] = len(doc)
            texts = [doc[i].get_text("text", sort=True).strip() for i in range(min(len(doc), MAX_PAGES))]
        entry["pages_skipped"] = max(0, entry["pages_total"] - MAX_PAGES)
    else:
        texts = [""]
    for n, text in enumerate(texts, start=1):
        stem = f"{file_id}_p{n}"
        page_image(source, n, VIEW_MAX).save(pages_dir / f"{stem}.png")
        entry["pages"].append({
            "page": n, "image": f"{stem}.png", "rotation": 0,
            "text_layer": _write(pages_dir / f"{stem}.text.txt", text) if text else None})
    return entry


def _not_ready(file_id: str, status: str, reason: str) -> dict:
    return {"id": file_id, "status": status, "reason": reason,
            "pages": [], "pages_total": 0, "pages_skipped": 0}


def _file_entry(source: Path, file_id: str, pages_dir: Path) -> dict:
    """Manifest entry (without file/source/parent) for one document file."""
    if source.suffix.lower() not in SUPPORTED_EXTENSIONS:
        return _not_ready(file_id, "unsupported", f"File type {source.suffix or '(none)'} is not supported")
    try:
        return prepare_file(source, file_id, pages_dir)
    except Exception as exc:  # a broken file must not stop the run
        return _not_ready(file_id, "unreadable", f"The file could not be opened ({type(exc).__name__})")


def _email_entries(source: Path, rel: str, ids, pages_dir: Path, attachments_dir: Path) -> tuple:
    """(manifest entries, notes) for one uploaded email: one entry per part, or a
    single unreadable entry when the email cannot be opened or has nothing in it."""
    try:
        parts, notes = emails.unpack(source, rel)
    except Exception:
        parts, notes, reason = [], [], "The email could not be opened"
    else:
        reason = "The email has no text and no attachments to read"
    if not parts:
        entry = _not_ready(next(ids), "unreadable", reason)
        entry.update(file=rel, source=source.resolve().as_posix(), parent=rel, remarks=[])
        return [entry], notes
    entries = []
    for part in parts:
        file_id = next(ids)
        if part.status == "ready":
            saved = attachments_dir / f"{file_id}{part.ext}"
            saved.write_bytes(part.data)
            entry = _file_entry(saved, file_id, pages_dir)
            entry["source"] = saved.resolve().as_posix()
        else:
            entry = _not_ready(file_id, part.status, part.reason)
            entry["source"] = None
        entry.update(file=part.display, parent=rel, remarks=list(part.remarks))
        entries.append(entry)
    return entries, notes


def prepare(run_dir: Path, prep_dir: Path) -> tuple:
    notes = []
    input_dir = _child(run_dir, "input")
    if input_dir is None:
        return 2, ["NO_DOCUMENTS input folder not found"]
    docs_dir = _child(input_dir, DOCS_FOLDER)
    if docs_dir is None:
        docs_dir = input_dir
        notes.append(f"NOTE The {DOCS_FOLDER} folder was not found; every file under the input folder was used.")
    files = sorted((p for p in docs_dir.rglob("*") if p.is_file()),
                   key=lambda p: p.relative_to(docs_dir).as_posix().casefold())
    if docs_dir == input_dir:
        files = [p for p in files if p.name.casefold() != "input.json"]
    if not files:
        return 2, [f"NO_DOCUMENTS no files in {docs_dir.relative_to(run_dir).as_posix()}"]

    if prep_dir.exists():
        shutil.rmtree(prep_dir)
    pages_dir = prep_dir / "pages"
    pages_dir.mkdir(parents=True)
    manifest = {"docs_folder": docs_dir.relative_to(run_dir).as_posix(), "files": []}
    attachments_dir = prep_dir / "attachments"
    attachments_dir.mkdir()
    ids = (f"{i:03d}" for i in range(1, 100000))
    for source in files:
        rel = source.relative_to(docs_dir).as_posix()
        if source.suffix.lower() in EMAIL_EXTENSIONS:
            entries, email_notes = _email_entries(source, rel, ids, pages_dir, attachments_dir)
            notes.extend(f"NOTE {n}" for n in email_notes)
        else:
            entry = _file_entry(source, next(ids), pages_dir)
            entry.update(file=rel, source=source.resolve().as_posix(), parent=rel, remarks=[])
            entries = [entry]
        for entry in entries:
            manifest["files"].append(entry)
            if entry.get("pages_skipped"):
                notes.append(f"NOTE {entry['file']}: only the first {MAX_PAGES} of {entry['pages_total']} "
                             f"pages were read.")
    manifest["notes"] = [n[5:] for n in notes]
    (prep_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False),
                                            encoding="utf-8")
    files_ = manifest["files"]
    ready = sum(f["status"] == "ready" for f in files_)
    unsupported = sum(f["status"] == "unsupported" for f in files_)
    unreadable = sum(f["status"] == "unreadable" for f in files_)
    if ready == 0:
        return 2, [f"NO_DOCUMENTS no supported, readable files ({unsupported} not supported, "
                   f"{unreadable} unreadable)"] + notes
    return 0, [f"PREPARED {ready} document(s) ({unsupported} not supported, "
               f"{unreadable} unreadable)"] + notes


def main() -> None:
    if len(sys.argv) != 3:
        print("USAGE prepare.py <run_dir> <prep_dir>")
        sys.exit(1)
    try:
        code, lines = prepare(Path(sys.argv[1]), Path(sys.argv[2]))
    except Exception as exc:
        code, lines = 3, [f"ERROR prepare failed ({type(exc).__name__})"]
    print("\n".join(lines))
    sys.exit(code)


if __name__ == "__main__":
    main()
