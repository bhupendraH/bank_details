#!/usr/bin/env python3
"""Prepare a run's bank documents for reading.

Usage (from the repo root):
    python3 agents/bank-details-extractor/scripts/prepare.py work/run work/prep

Finds every file under INPUT/bank_docs/ (names matched ignoring case; if that
folder is missing, every file under INPUT/), and for each supported file
(PDF, JPG, PNG, TIFF) writes into <prep_dir>/pages/:
    <id>_p<n>.png        the page as an image, turned upright when Tesseract
                         can tell the orientation
    <id>_p<n>.text.txt   the PDF's own text layer, when it has one
    <id>_p<n>.ocr.txt    Tesseract OCR text, when Tesseract is installed
and <prep_dir>/manifest.json listing every file, its pages and its status.

Prints one line:
    PREPARED <n> document(s) (<u> not supported, <r> unreadable; Tesseract available|NOT available)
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
from common import DOCS_FOLDER, SUPPORTED_EXTENSIONS  # noqa: E402

MAX_PAGES = 5          # pages read per PDF; bank details are on the first pages
VIEW_MAX = 2000        # longest side of a page image, in pixels
OCR_MAX = 2400         # longest side used for OCR


def _child(folder: Path, name: str):
    if not folder.is_dir():
        return None
    for p in sorted(folder.iterdir()):
        if p.is_dir() and p.name.casefold() == name:
            return p
    return None


def tesseract():
    """(pytesseract module, OCR languages) or (None, None)."""
    try:
        import pytesseract
        langs = set(pytesseract.get_languages(config=""))
    except Exception:
        return None, None
    if "eng" not in langs:
        return None, None
    return pytesseract, ("eng+hin" if "hin" in langs else "eng")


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


def _ocr_score(tess, img, lang: str) -> float:
    data = tess.image_to_data(_scale(img, 1200), lang=lang, output_type=tess.Output.DICT)
    score = 0.0
    for word, conf in zip(data["text"], data["conf"]):
        word = (word or "").strip()
        try:
            conf = float(conf)
        except (TypeError, ValueError):
            continue
        if conf > 0 and len(word) >= 3 and any(ch.isalnum() for ch in word):
            score += conf
    return score


def best_rotation(tess, lang: str, img) -> int:
    """Clockwise turn that makes the page upright. Tesseract's orientation guess
    is checked against plain OCR in both directions, so a wrong sign or a bad
    guess never makes the page worse than leaving it as it is."""
    try:
        osd = tess.image_to_osd(_scale(img, 1600), output_type=tess.Output.DICT)
        guess = int(osd.get("rotate", 0)) % 360
    except Exception:
        guess = 0
    if guess == 0:
        return 0
    candidates = sorted({0, guess, (360 - guess) % 360})
    scores = {deg: _ocr_score(tess, rotate(img, deg), lang) for deg in candidates}
    best = max(candidates, key=lambda d: (scores[d], d == 0))
    return best


def ocr_text(tess, lang: str, img) -> str:
    return tess.image_to_string(_scale(img, OCR_MAX), lang=lang)


def _write(path: Path, text: str) -> str:
    path.write_text(text, encoding="utf-8")
    return path.name


def prepare_file(source: Path, file_id: str, pages_dir: Path, tess, lang) -> dict:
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
        img = page_image(source, n, VIEW_MAX)
        degrees = best_rotation(tess, lang, img) if tess else 0
        img = rotate(img, degrees)
        stem = f"{file_id}_p{n}"
        img.save(pages_dir / f"{stem}.png")
        page = {"page": n, "image": f"{stem}.png", "rotation": degrees,
                "text_layer": _write(pages_dir / f"{stem}.text.txt", text) if text else None,
                "ocr_text": None}
        if tess:
            try:
                page["ocr_text"] = _write(pages_dir / f"{stem}.ocr.txt",
                                          ocr_text(tess, lang, rotate(page_image(source, n, OCR_MAX), degrees)))
            except Exception:
                page["ocr_text"] = None
        entry["pages"].append(page)
    return entry


def prepare(run_dir: Path, prep_dir: Path, tess=None, lang=None) -> tuple:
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
    manifest = {"docs_folder": docs_dir.relative_to(run_dir).as_posix(),
                "tesseract": bool(tess), "ocr_languages": lang, "files": []}
    for i, source in enumerate(files, start=1):
        file_id = f"{i:03d}"
        rel = source.relative_to(docs_dir).as_posix()
        if source.suffix.lower() not in SUPPORTED_EXTENSIONS:
            entry = {"id": file_id, "status": "unsupported",
                     "reason": f"File type {source.suffix or '(none)'} is not supported",
                     "pages": [], "pages_total": 0, "pages_skipped": 0}
        else:
            try:
                entry = prepare_file(source, file_id, pages_dir, tess, lang)
            except Exception as exc:  # a broken file must not stop the run
                entry = {"id": file_id, "status": "unreadable",
                         "reason": f"The file could not be opened ({type(exc).__name__})",
                         "pages": [], "pages_total": 0, "pages_skipped": 0}
        entry["file"] = rel
        entry["source"] = source.resolve().as_posix()
        manifest["files"].append(entry)
        if entry.get("pages_skipped"):
            notes.append(f"NOTE {rel}: only the first {MAX_PAGES} of {entry['pages_total']} pages were read.")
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
    if not tess:
        notes.append("NOTE Tesseract is not available: pages were not auto-rotated and have no OCR text.")
    return 0, [f"PREPARED {ready} document(s) ({unsupported} not supported, {unreadable} unreadable; "
               f"Tesseract {'available' if tess else 'NOT available'})"] + notes


def main() -> None:
    if len(sys.argv) != 3:
        print("USAGE prepare.py <run_dir> <prep_dir>")
        sys.exit(1)
    try:
        tess, lang = tesseract()
        code, lines = prepare(Path(sys.argv[1]), Path(sys.argv[2]), tess, lang)
    except Exception as exc:
        code, lines = 3, [f"ERROR prepare failed ({type(exc).__name__})"]
    print("\n".join(lines))
    sys.exit(code)


if __name__ == "__main__":
    main()
