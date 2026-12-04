"""Split a saved email (.eml or .msg) into the parts the agent reads.

Used by prepare.py. An email becomes:
    "<rel> (body)"            the body (with a From / Date / Subject block at the
                              top, for context only), rendered to a PDF
    "<rel> › <name>"          each attachment; PDFs and images are read like any
                              uploaded file, other types are listed as not supported
    "<rel> › <name> (body)"   an attached email is opened one level deep: its body
    "<rel> › <name> › <x>"    and its attachments
Images smaller than MIN_IMAGE_SIDE (logos, icons) are skipped, and at most
MAX_EMAIL_PARTS parts are kept per uploaded email.
"""
from __future__ import annotations

import email
import email.policy
import html as _html
import io
import mimetypes
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (EMAIL_EXTENSIONS, MAX_EMAIL_PARTS, MIN_IMAGE_SIDE,  # noqa: E402
                    SUPPORTED_EXTENSIONS)

SEP = " › "
DEEP_REASON = "Emails attached more than one level deep are not read"
IMAGE_EXTENSIONS = tuple(e for e in SUPPORTED_EXTENSIONS if e != ".pdf") + (".gif", ".bmp", ".webp")
_KNOWN_TYPES = {"application/pdf": ".pdf", "image/jpeg": ".jpg", "image/png": ".png",
                "image/tiff": ".tif", "message/rfc822": ".eml"}
BODY_CSS = ("body {font-family: sans-serif; font-size: 10pt;} "
            "table {border-collapse: collapse;} td, th {border: 1px solid #999; padding: 2px 4px;}")
MAX_BODY_PAGES = 50      # rendering guard; prepare.py reads only the first pages anyway


@dataclass
class Attachment:
    name: str                          # file name as given (a fallback name if it had none)
    data: Optional[bytes]              # None only for an embedded email object
    email: Optional["Email"] = None    # set when the attachment is itself an email
    content_type: str = ""


@dataclass
class Email:
    sender: str
    date: str
    subject: str
    html: Optional[str]
    text: Optional[str]
    attachments: list


@dataclass
class Part:
    display: str
    ext: str
    data: Optional[bytes]
    status: str                        # "ready" | "unsupported" | "unreadable"
    reason: Optional[str]
    remarks: list = field(default_factory=list)


# --- reading --------------------------------------------------------------------------

def _ext_for(content_type: str) -> str:
    ct = (content_type or "").lower()
    return _KNOWN_TYPES.get(ct) or mimetypes.guess_extension(ct) or ".bin"


def fallback_name(index: int, content_type: str, email_ext: Optional[str] = None) -> str:
    if email_ext:
        return f"attached email {index}{email_ext}"
    return f"attachment {index}{_ext_for(content_type)}"


def _header(msg, name: str) -> str:
    try:
        value = msg.get(name)
    except Exception:  # a malformed header must not stop the email being read
        return ""
    return re.sub(r"\s+", " ", str(value)).strip() if value is not None else ""


def _body_content(msg, kind: str) -> Optional[str]:
    try:
        part = msg.get_body((kind,))
        return part.get_content() if part is not None else None
    except Exception:
        return None


def _from_message(msg) -> Email:
    attachments = []
    for i, part in enumerate(msg.iter_attachments(), start=1):
        ct = part.get_content_type()
        name = part.get_filename() or ""
        if ct == "message/rfc822":
            payload = part.get_payload()
            inner = payload[0] if isinstance(payload, list) else payload
            attachments.append(Attachment(name or fallback_name(i, ct, ".eml"), None,
                                          _from_message(inner), ct))
        else:
            data = part.get_payload(decode=True) or b""
            attachments.append(Attachment(name or fallback_name(i, ct), data, None, ct))
    return Email(sender=_header(msg, "From"), date=_header(msg, "Date"),
                 subject=_header(msg, "Subject"), html=_body_content(msg, "html"),
                 text=_body_content(msg, "plain"), attachments=attachments)


def read_eml(data: bytes) -> Email:
    return _from_message(email.message_from_bytes(data, policy=email.policy.default))


def read_msg(source) -> Email:
    raise NotImplementedError(".msg support is not available yet")


def read_email(path: Path) -> Email:
    suffix = path.suffix.lower()
    if suffix == ".eml":
        return read_eml(path.read_bytes())
    if suffix == ".msg":
        return read_msg(path)
    raise ValueError(f"not an email file: {path.name}")


# --- rendering the body ---------------------------------------------------------------

_DROP_BLOCKS = re.compile(r"<(head|script|style|iframe|object|embed|noscript|title|xml)\b.*?</\1\s*>",
                          re.I | re.S)
_DROP_TAGS = re.compile(r"<(?:img|iframe|object|embed|link|meta|base|source|video|audio)\b[^>]*>", re.I)
_NS_TAGS = re.compile(r"</?[a-z]+:[a-z0-9]+\b[^>]*>", re.I)       # Outlook's <o:p>, <v:shape> ...
_COMMENTS = re.compile(r"<!--.*?-->", re.S)
_BODY = re.compile(r"<body\b[^>]*>(.*?)(?:</body\s*>|$)", re.I | re.S)
_CSS_URL = re.compile(r"url\([^)]*\)", re.I)


def _clean_html(text: str) -> str:
    text = _COMMENTS.sub("", text)
    text = _DROP_BLOCKS.sub("", text)
    match = _BODY.search(text)
    if match:
        text = match.group(1)
    text = _DROP_TAGS.sub("", text)
    text = _NS_TAGS.sub("", text)
    return _CSS_URL.sub("none", text)


def _visible(html_text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", html_text)
    return _html.unescape(text).replace("\xa0", " ").strip()


def _draw(html_text: str) -> bytes:
    import pymupdf
    buf = io.BytesIO()
    writer = pymupdf.DocumentWriter(buf)
    story = pymupdf.Story(html=html_text, user_css=BODY_CSS)
    mediabox = pymupdf.paper_rect("a4")
    where = mediabox + (36, 36, -36, -36)
    more, pages = True, 0
    while more and pages < MAX_BODY_PAGES:
        device = writer.begin_page(mediabox)
        more, _ = story.place(where)
        story.draw(device)
        writer.end_page()
        pages += 1
    writer.close()
    return buf.getvalue()


def render_body(mail: Email) -> Optional[bytes]:
    """The body as PDF bytes, headed by From / Date / Subject. None when the
    email has no body text. HTML is tried first, then the plain text."""
    bodies = []
    if mail.html:
        cleaned = _clean_html(mail.html)
        if _visible(cleaned):
            bodies.append(cleaned)
    if mail.text and mail.text.strip():
        bodies.append("<p>" + _html.escape(mail.text.strip()).replace("\n", "<br>\n") + "</p>")
    if not bodies:
        return None
    header = "<p>" + "<br>".join(f"<b>{label}:</b> {_html.escape(value)}" for label, value in
                                 (("From", mail.sender), ("Date", mail.date), ("Subject", mail.subject))) \
        + "</p><hr>"
    error = None
    for body in bodies:
        try:
            return _draw(header + body)
        except Exception as exc:
            error = exc
    raise error


# --- unpacking ------------------------------------------------------------------------

def _base_name(name: str) -> str:
    base = PurePosixPath((name or "").replace("\\", "/")).name
    base = re.sub(r"[\x00-\x1f\x7f]", "", base).strip()
    return "" if base in (".", "..") else base


def _unique(name: str, used: set) -> str:
    candidate, k = name, 2
    stem, suffix = PurePosixPath(name).stem, PurePosixPath(name).suffix
    while candidate.casefold() in used:
        candidate, k = f"{stem} ({k}){suffix}", k + 1
    used.add(candidate.casefold())
    return candidate


def _is_small_image(att: Attachment, ext: str) -> bool:
    if att.data is None or not (ext in IMAGE_EXTENSIONS or att.content_type.startswith("image/")):
        return False
    try:
        from PIL import Image
        with Image.open(io.BytesIO(att.data)) as img:
            return max(img.size) < MIN_IMAGE_SIDE
    except Exception:  # not an image we can open: let prepare.py report it
        return False


def _expand(mail: Email, prefix: str, depth: int, parts: list, notes: list) -> None:
    body = None
    try:
        pdf = render_body(mail)
        if pdf:
            body = Part(f"{prefix} (body)", ".pdf", pdf, "ready", None)
    except Exception:
        body = Part(f"{prefix} (body)", ".pdf", None, "unreadable", "The email body could not be read")
    if body:
        parts.append(body)
    used, skipped = set(), 0
    for i, att in enumerate(mail.attachments, start=1):
        base = _base_name(att.name) or fallback_name(i, att.content_type,
                                                       ".eml" if att.email is not None else None)
        ext = PurePosixPath(base).suffix.lower()
        if _is_small_image(att, ext):
            skipped += 1
            continue
        display = f"{prefix}{SEP}{_unique(base, used)}"
        if att.email is not None or ext in EMAIL_EXTENSIONS:
            if depth >= 1:
                parts.append(Part(display, ext, None, "unsupported", DEEP_REASON))
                continue
            inner = att.email
            if inner is None:
                try:
                    inner = read_eml(att.data) if ext == ".eml" else read_msg(att.data)
                except Exception:
                    parts.append(Part(display, ext, None, "unreadable", "The attached email could not be opened"))
                    continue
            _expand(inner, display, depth + 1, parts, notes)
        elif ext in SUPPORTED_EXTENSIONS:
            parts.append(Part(display, ext, att.data, "ready", None))
        else:
            parts.append(Part(display, ext, None, "unsupported", f"File type {ext or '(none)'} is not supported"))
    if skipped:
        remark = f"{skipped} small image(s) (logos, icons) were skipped"
        if body:
            body.remarks.append(remark)
        else:
            notes.append(f"{prefix}: {remark}")


def unpack(path: Path, rel: str) -> tuple:
    """(parts, notes) for the uploaded email at path. Raises if the email itself
    cannot be opened."""
    mail = read_email(path)
    parts, notes = [], []
    _expand(mail, rel, 0, parts, notes)
    if len(parts) > MAX_EMAIL_PARTS:
        parts = parts[:MAX_EMAIL_PARTS]
        notes.append(f"{rel}: only the first {MAX_EMAIL_PARTS} parts of the email were read.")
    return parts, notes
