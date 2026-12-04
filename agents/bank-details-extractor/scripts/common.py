"""Shared tables and normalisation for the Bank Details Extractor scripts.

Everything here is deterministic: the same input always gives the same output.
"""
from __future__ import annotations

import re
from typing import Optional

SUPPORTED_EXTENSIONS = (".pdf", ".jpg", ".jpeg", ".png", ".tif", ".tiff")
EMAIL_EXTENSIONS = (".eml", ".msg")
MAX_EMAIL_PARTS = 20     # body and attachments read from one uploaded email
MIN_IMAGE_SIDE = 400     # images in an email smaller than this (logos, icons) are skipped
DOCS_FOLDER = "bank_docs"

FIELDS = ("account_holder_name1", "account_holder_name2", "account_holder_name3",
          "account_number", "bank_name", "branch_address", "branch_state", "ifsc_code")

DOCUMENT_TYPES = ("cheque", "passbook", "statement", "bank letter", "other bank document",
                  "not a bank document")

IFSC_RE = re.compile(r"[A-Z]{4}0[A-Z0-9]{6}")

# --- template headers -----------------------------------------------------------------
# Header text is compared after norm_header(): lower case, letters and digits only.
COLUMN_ALIASES = {
    "sno": ["s no", "sno", "sr no", "sl no", "serial no", "serial number", "#", "no"],
    "account_holder_name1": ["account holder name 1", "account holder name1", "holder name 1",
                             "account holder 1", "name 1", "account holder name", "account holder",
                             "holder name", "account name", "name of account holder",
                             "beneficiary name"],
    "account_holder_name2": ["account holder name 2", "account holder name2", "holder name 2",
                             "account holder 2", "name 2", "joint holder", "joint holder 1",
                             "joint holder name", "second holder"],
    "account_holder_name3": ["account holder name 3", "account holder name3", "holder name 3",
                             "account holder 3", "name 3", "joint holder 2", "third holder"],
    "account_number": ["account number", "account no", "a c no", "a c number", "ac no",
                       "bank account number", "bank account no", "acc no", "account"],
    "ifsc_code": ["ifsc code", "ifsc", "ifs code", "ifsc no"],
    "bank_name": ["bank name", "bank", "name of bank"],
    "branch_address": ["branch address", "bank address", "branch", "address"],
    "branch_state": ["branch state", "state"],
    "source_files": ["source files", "source file", "source", "file name", "file names",
                     "files", "document", "documents"],
    "remarks": ["remarks", "remark", "notes", "comments", "comment"],
}
FILES_SHEET_ALIASES = {
    "file": ["file", "file name", "document"],
    "status": ["status"],
    "rows": ["row s", "rows", "row", "row no", "rows used"],
    "remarks": ["remarks", "remark", "notes"],
}


def norm_header(value) -> str:
    return re.sub(r"[^a-z0-9#]", "", str(value or "").casefold())


def match_columns(header_cells, aliases: dict) -> dict:
    """{field: column index} for one header row. Exact alias matches only; a
    column is used for at most one field, the more specific alias wins."""
    normalised = {i: norm_header(v) for i, v in header_cells if norm_header(v)}
    ranked = sorted(((len(norm_header(a)), field, norm_header(a))
                     for field, names in aliases.items() for a in names), reverse=True)
    found, used = {}, set()
    for _, field, alias in ranked:
        if field in found:
            continue
        for i, text in sorted(normalised.items()):
            if text == alias and i not in used:
                found[field] = i
                used.add(i)
                break
    return found


# --- states ---------------------------------------------------------------------------
STATES = (
    "Andhra Pradesh", "Arunachal Pradesh", "Assam", "Bihar", "Chhattisgarh", "Goa", "Gujarat",
    "Haryana", "Himachal Pradesh", "Jharkhand", "Karnataka", "Kerala", "Madhya Pradesh",
    "Maharashtra", "Manipur", "Meghalaya", "Mizoram", "Nagaland", "Odisha", "Punjab",
    "Rajasthan", "Sikkim", "Tamil Nadu", "Telangana", "Tripura", "Uttar Pradesh",
    "Uttarakhand", "West Bengal", "Andaman and Nicobar Islands", "Chandigarh",
    "Dadra and Nagar Haveli and Daman and Diu", "Delhi", "Jammu and Kashmir", "Ladakh",
    "Lakshadweep", "Puducherry",
)
STATE_ALIASES = {
    "orissa": "Odisha", "uttaranchal": "Uttarakhand", "pondicherry": "Puducherry",
    "tamilnadu": "Tamil Nadu", "new delhi": "Delhi", "nct of delhi": "Delhi",
    "j&k": "Jammu and Kashmir", "j and k": "Jammu and Kashmir", "jammu & kashmir": "Jammu and Kashmir",
    "andaman & nicobar": "Andaman and Nicobar Islands", "andaman and nicobar": "Andaman and Nicobar Islands",
    "chattisgarh": "Chhattisgarh", "maharastra": "Maharashtra", "maharashtra": "Maharashtra",
    "daman": "Dadra and Nagar Haveli and Daman and Diu", "silvassa": "Dadra and Nagar Haveli and Daman and Diu",
    "dadra and nagar haveli": "Dadra and Nagar Haveli and Daman and Diu",
    "महाराष्ट्र": "Maharashtra", "गुजरात": "Gujarat", "दिल्ली": "Delhi", "कर्नाटक": "Karnataka",
    "राजस्थान": "Rajasthan", "मध्य प्रदेश": "Madhya Pradesh", "उत्तर प्रदेश": "Uttar Pradesh",
    "बिहार": "Bihar", "पंजाब": "Punjab", "हरियाणा": "Haryana",
}


def canonical_state(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    key = re.sub(r"\s+", " ", str(value)).strip().casefold()
    for state in STATES:
        if key == state.casefold():
            return state
    return STATE_ALIASES.get(key)


def states_in_text(text: Optional[str]) -> list:
    """Distinct states named in an address, in canonical form (longest names first,
    so 'Madhya Pradesh' is not also read as another 'Pradesh')."""
    if not text:
        return []
    low = " " + re.sub(r"[^\w&]+", " ", text.casefold()) + " "
    names = [(s.casefold(), s) for s in STATES] + list(STATE_ALIASES.items())
    names.sort(key=lambda kv: -len(kv[0]))
    found = []
    for name, state in names:
        needle = " " + re.sub(r"[^\w&]+", " ", name) + " "
        if needle in low:
            low = low.replace(needle, " ")
            if state not in found:
                found.append(state)
    return found


PIN_RE = re.compile(r"(?<!\d)([1-8]\d{2})\s?(\d{3})(?!\d)")

# First two digits of a PIN code -> state. None = shared by several states.
_PIN2 = {
    "11": "Delhi", "12": "Haryana", "13": "Haryana", "14": "Punjab", "15": "Punjab",
    "16": "Punjab", "17": "Himachal Pradesh", "18": "Jammu and Kashmir", "19": "Jammu and Kashmir",
    **{str(n): "Uttar Pradesh" for n in range(20, 29)},
    **{str(n): "Rajasthan" for n in range(30, 35)},
    **{str(n): "Gujarat" for n in range(36, 40)},
    **{str(n): "Maharashtra" for n in range(40, 45)},
    **{str(n): "Madhya Pradesh" for n in range(45, 49)},
    "49": "Chhattisgarh", "50": "Telangana", "51": "Andhra Pradesh", "52": "Andhra Pradesh",
    "53": "Andhra Pradesh", **{str(n): "Karnataka" for n in range(56, 60)},
    **{str(n): "Tamil Nadu" for n in range(60, 65)},
    **{str(n): "Kerala" for n in range(67, 70)},
    **{str(n): "West Bengal" for n in range(70, 75)},
    **{str(n): "Odisha" for n in range(75, 78)},
    "78": "Assam", "80": "Bihar", "81": None, "82": None, "83": "Jharkhand",
    "84": "Bihar", "85": "Bihar",
}
# First three digits that differ from the two-digit rule.
_PIN3 = {
    "160": None,  # Chandigarh and Punjab (Mohali)
    "194": "Ladakh",
    "244": None, "247": None, "262": None,  # Uttar Pradesh and Uttarakhand
    "246": "Uttarakhand", "248": "Uttarakhand", "249": "Uttarakhand", "263": "Uttarakhand",
    "396": None,  # Gujarat and Dadra and Nagar Haveli and Daman and Diu
    "403": "Goa",
    "605": None, "609": None,  # Tamil Nadu and Puducherry
    "737": "Sikkim", "744": "Andaman and Nicobar Islands",
    "790": "Arunachal Pradesh", "791": "Arunachal Pradesh", "792": "Arunachal Pradesh",
    "793": "Meghalaya", "794": "Meghalaya", "795": "Manipur", "796": "Mizoram",
    "797": "Nagaland", "798": "Nagaland", "799": "Tripura",
    **{str(n): "Bihar" for n in range(800, 813)}, "813": None,
    "814": "Jharkhand", "815": "Jharkhand", "816": "Jharkhand",
    "821": "Bihar", "822": "Jharkhand", "823": "Bihar", "824": "Bihar",
    **{str(n): "Jharkhand" for n in range(825, 836)},
}


def pins_in_text(text: Optional[str]) -> list:
    return [a + b for a, b in PIN_RE.findall(text or "")]


def state_from_pin(pin: str) -> Optional[str]:
    if not re.fullmatch(r"[1-8]\d{5}", pin or ""):
        return None
    if pin[:3] in _PIN3:
        return _PIN3[pin[:3]]
    return _PIN2.get(pin[:2])


# --- banks ----------------------------------------------------------------------------
# IFSC prefix -> (bank name, words that must all appear in the document's bank name).
IFSC_BANKS = {
    "SBIN": ("State Bank of India", [["state bank of india"], ["sbi"]]),
    "HDFC": ("HDFC Bank", [["hdfc"]]),
    "ICIC": ("ICICI Bank", [["icici"]]),
    "UTIB": ("Axis Bank", [["axis"]]),
    "PUNB": ("Punjab National Bank", [["punjab national"], ["pnb"]]),
    "BKID": ("Bank of India", [["bank of india"], ["boi"]]),
    "BARB": ("Bank of Baroda", [["baroda"]]),
    "CNRB": ("Canara Bank", [["canara"]]),
    "UBIN": ("Union Bank of India", [["union bank"]]),
    "IDIB": ("Indian Bank", [["indian bank"]]),
    "IOBA": ("Indian Overseas Bank", [["indian overseas"], ["iob"]]),
    "UCBA": ("UCO Bank", [["uco"]]),
    "MAHB": ("Bank of Maharashtra", [["bank of maharashtra"]]),
    "CBIN": ("Central Bank of India", [["central bank"]]),
    "PSIB": ("Punjab & Sind Bank", [["punjab", "sind"]]),
    "KKBK": ("Kotak Mahindra Bank", [["kotak"]]),
    "INDB": ("IndusInd Bank", [["indusind"]]),
    "YESB": ("Yes Bank", [["yes bank"]]),
    "IDFB": ("IDFC First Bank", [["idfc"]]),
    "IBKL": ("IDBI Bank", [["idbi"]]),
    "FDRL": ("Federal Bank", [["federal"]]),
    "KVBL": ("Karur Vysya Bank", [["karur vysya"], ["kvb"]]),
    "SIBL": ("South Indian Bank", [["south indian"]]),
    "KARB": ("Karnataka Bank", [["karnataka bank"]]),
    "CIUB": ("City Union Bank", [["city union"]]),
    "TMBL": ("Tamilnad Mercantile Bank", [["tamilnad mercantile"], ["tmb"]]),
    "RATN": ("RBL Bank", [["rbl"], ["ratnakar"]]),
    "DCBL": ("DCB Bank", [["dcb"]]),
    "DLXB": ("Dhanlaxmi Bank", [["dhanlaxmi"], ["dhanalakshmi"]]),
    "JAKA": ("Jammu & Kashmir Bank", [["jammu", "kashmir"], ["j&k"]]),
    "CSBK": ("CSB Bank", [["csb"], ["catholic syrian"]]),
    "BDBL": ("Bandhan Bank", [["bandhan"]]),
    "AUBL": ("AU Small Finance Bank", [["au small finance"], ["au bank"]]),
    "ESFB": ("Equitas Small Finance Bank", [["equitas"]]),
    "UJVN": ("Ujjivan Small Finance Bank", [["ujjivan"]]),
    "SRCB": ("Saraswat Co-operative Bank", [["saraswat"]]),
    "COSB": ("Cosmos Co-operative Bank", [["cosmos"]]),
    "SVCB": ("SVC Co-operative Bank", [["svc"], ["shamrao vithal"]]),
    "ABHY": ("Abhyudaya Co-operative Bank", [["abhyudaya"]]),
    "NKGS": ("NKGSB Co-operative Bank", [["nkgsb"]]),
    "TJSB": ("TJSB Sahakari Bank", [["tjsb"]]),
    "HSBC": ("HSBC", [["hsbc"], ["hongkong", "shanghai"]]),
    "SCBL": ("Standard Chartered Bank", [["standard chartered"]]),
    "CITI": ("Citibank", [["citi"]]),
    "DBSS": ("DBS Bank", [["dbs"]]),
    "DEUT": ("Deutsche Bank", [["deutsche"]]),
    "ANDB": ("Andhra Bank", [["andhra bank"]]),
    "ORBC": ("Oriental Bank of Commerce", [["oriental bank"]]),
    "SYNB": ("Syndicate Bank", [["syndicate"]]),
    "CORP": ("Corporation Bank", [["corporation bank"]]),
    "VIJB": ("Vijaya Bank", [["vijaya"]]),
    "ALLA": ("Allahabad Bank", [["allahabad"]]),
    "UTBI": ("United Bank of India", [["united bank"]]),
    "PYTM": ("Paytm Payments Bank", [["paytm"]]),
    "AIRP": ("Airtel Payments Bank", [["airtel"]]),
    "IPOS": ("India Post Payments Bank", [["india post"]]),
    "FINO": ("Fino Payments Bank", [["fino"]]),
}


def _plain(text: str) -> str:
    return " " + re.sub(r"[^a-z0-9&]+", " ", (text or "").casefold()).strip() + " "


def bank_matches_ifsc(bank_name: str, ifsc: str) -> Optional[bool]:
    """True/False when the IFSC prefix is known, None when it is not."""
    entry = IFSC_BANKS.get((ifsc or "")[:4])
    if not entry or not bank_name:
        return None
    plain = _plain(bank_name)
    return any(all(_plain(w).strip() in plain for w in group) for group in entry[1])


# --- field normalisation --------------------------------------------------------------
_FOR = re.compile(r"^\s*for\s+", re.I)
_PREFIX = re.compile(r"^\s*(?:m\s*/\s*s|mrs|mr|ms)\b\.?\s*", re.I)
_ROLE_WORDS = re.compile(r"^(authori[sz]ed signator(y|ies)|proprietor|partner|director|"
                         r"please sign above|signature)$", re.I)


def clean_name(value) -> Optional[str]:
    """'FOR M/S. ABC TRADERS' -> 'ABC TRADERS'. None for empty or role words."""
    if not value or not str(value).strip():
        return None
    name = re.sub(r"\s+", " ", str(value)).strip()
    for _ in range(2):  # "For M/s X" and "M/s For X" both occur
        name = _FOR.sub("", name)
        name = _PREFIX.sub("", name)
    name = name.strip(" ,;:-")
    if not name or _ROLE_WORDS.match(name):
        return None
    return name


def clean_text(value) -> Optional[str]:
    if value is None:
        return None
    text = re.sub(r"\s*\n\s*", ", ", str(value).strip())
    text = re.sub(r"\s+", " ", text).strip(" ,;")
    text = re.sub(r",\s*,", ",", text)
    return text or None


def account_number(value):
    """(normalised, kind, remark). kind: 'digits', 'masked' or None (unusable)."""
    if value is None or not str(value).strip():
        return None, None, None
    raw = str(value).strip()
    compact = re.sub(r"[\s\-./:,_]", "", raw).upper().replace("*", "X")
    if re.fullmatch(r"\d+", compact):
        if not 9 <= len(compact) <= 18:
            return compact, "digits", f"Account number has an unusual length ({len(compact)} digits); please verify"
        return compact, "digits", None
    if re.fullmatch(r"[X\d]+", compact) and "X" in compact and re.search(r"\d", compact):
        return compact, "masked", "Account number is masked in the document"
    return None, None, f'Account number read as "{raw}" is not a valid account number'


def ifsc_code(value):
    """(normalised or None, remark)."""
    if value is None or not str(value).strip():
        return None, None
    raw = str(value).strip()
    code = re.sub(r"[\s\-./:]", "", raw).upper()
    remark = None
    if len(code) == 11 and code[4] == "O":
        code = code[:4] + "0" + code[5:]
        remark = "IFSC 5th character read as the letter O; corrected to 0 (always 0 in an IFSC)"
    if not IFSC_RE.fullmatch(code):
        return None, f'IFSC read as "{raw}" does not match the IFSC format'
    return code, remark


def digits_only(text: str) -> str:
    return re.sub(r"\D", "", text or "")


def alnum_upper(text: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (text or "").upper())
