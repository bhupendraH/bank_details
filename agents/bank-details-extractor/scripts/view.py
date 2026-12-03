#!/usr/bin/env python3
"""Turn a prepared page upright, or zoom into part of it, for reading.

Usage (from the repo root):
    python3 agents/bank-details-extractor/scripts/view.py work/prep <id> <page> rotate <degrees>
        Set the page's clockwise turn (0, 90, 180 or 270, counted from the file
        as stored) and re-render <id>_p<page>.png. When Tesseract is available
        the page's OCR text is redone too.
    python3 agents/bank-details-extractor/scripts/view.py work/prep <id> <page> zoom <x0> <y0> <x1> <y1>
        Render part of the upright page at high resolution. The box is given
        as fractions (0 to 1) of the upright page's width and height, e.g.
        0 0.5 0.5 1 = bottom-left quarter. Writes <id>_p<page>_zoom<k>.png.

Both re-render from the original file, so zoomed digits stay sharp.
Prints one line: VIEW <absolute path of the image> | ERROR <reason>.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import prepare  # noqa: E402

ZOOM_SOURCE = 5000   # longest side of the page before cutting the box out
ZOOM_MAX = 2000      # longest side of the saved zoom image


def _load(prep_dir: Path, file_id: str, page_no: int):
    manifest_path = prep_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for entry in manifest["files"]:
        if entry["id"] == file_id and entry["status"] == "ready":
            for page in entry["pages"]:
                if page["page"] == page_no:
                    return manifest_path, manifest, entry, page
    raise LookupError(f"no prepared page {page_no} for document {file_id}")


def do_rotate(prep_dir: Path, file_id: str, page_no: int, degrees: int, tess=None, lang=None) -> Path:
    if degrees not in (0, 90, 180, 270):
        raise ValueError("degrees must be 0, 90, 180 or 270")
    manifest_path, manifest, entry, page = _load(prep_dir, file_id, page_no)
    source = Path(entry["source"])
    pages_dir = prep_dir / "pages"
    img = prepare.rotate(prepare.page_image(source, page_no, prepare.VIEW_MAX), degrees)
    out = pages_dir / page["image"]
    img.save(out)
    page["rotation"] = degrees
    if tess:
        text = prepare.ocr_text(tess, lang, prepare.rotate(
            prepare.page_image(source, page_no, prepare.OCR_MAX), degrees))
        page["ocr_text"] = prepare._write(pages_dir / f"{file_id}_p{page_no}.ocr.txt", text)
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return out


def do_zoom(prep_dir: Path, file_id: str, page_no: int, box) -> Path:
    x0, y0, x1, y1 = box
    if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
        raise ValueError("box must be 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1")
    _, _, entry, page = _load(prep_dir, file_id, page_no)
    img = prepare.rotate(prepare.page_image(Path(entry["source"]), page_no, ZOOM_SOURCE),
                         page["rotation"])
    w, h = img.size
    crop = img.crop((round(x0 * w), round(y0 * h), round(x1 * w), round(y1 * h)))
    crop = prepare._scale(crop, ZOOM_MAX)
    pages_dir = prep_dir / "pages"
    k = 1
    while (pages_dir / f"{file_id}_p{page_no}_zoom{k}.png").exists():
        k += 1
    out = pages_dir / f"{file_id}_p{page_no}_zoom{k}.png"
    crop.save(out)
    return out


def main() -> None:
    args = sys.argv[1:]
    try:
        prep_dir, file_id, page_no, action = Path(args[0]), args[1], int(args[2]), args[3]
        if action == "rotate" and len(args) == 5:
            tess, lang = prepare.tesseract()
            out = do_rotate(prep_dir, file_id, page_no, int(args[4]), tess, lang)
        elif action == "zoom" and len(args) == 8:
            out = do_zoom(prep_dir, file_id, page_no, [float(a) for a in args[4:8]])
        else:
            raise ValueError("usage")
    except (IndexError, ValueError) as exc:
        msg = str(exc) if str(exc) != "usage" and not isinstance(exc, IndexError) else \
            "USAGE view.py <prep_dir> <id> <page> rotate <deg> | zoom <x0> <y0> <x1> <y1>"
        print(f"ERROR {msg}" if not msg.startswith("USAGE") else msg)
        sys.exit(1)
    except Exception as exc:
        print(f"ERROR {type(exc).__name__}: {exc}" if isinstance(exc, LookupError)
              else f"ERROR {type(exc).__name__}")
        sys.exit(3)
    print(f"VIEW {out.resolve().as_posix()}")


if __name__ == "__main__":
    main()
