"""Conservative conversions. Never accept negative, nonfinite or rounded prices."""

import re
import unicodedata
from decimal import Decimal, InvalidOperation

SPACES = re.compile(r"[\s\u2007\u200b\u202f\ufeff]+")
CURRENCY = r"(?:₽|руб(?:лей|ля|ль)?\.?|р\.?|rur|rub)"
IDENTIFIER = re.compile(r"^(\d+)\.0+$")


def norm(s):
    return SPACES.sub(" ", unicodedata.normalize("NFKC", str(s or "")).casefold().replace("ё", "е")).strip()


def key(s, field):
    s = norm(s).strip("'")
    if s in {"", "-", "—", "–", "нет", "б/а", "n/a", "null", "none", "nan", "0"} or s.startswith("⚠"):
        return ""
    if field == "title":
        # Packaging, volume and punctuation are part of the identity.
        return s.replace("–", "-").replace("—", "-")
    s = IDENTIFIER.sub(r"\1", s)
    if field == "barcode":
        s = re.sub(r"[\s-]", "", s)
    if "e" in s and re.fullmatch(r"\d{1,15}(?:[.,]\d{1,15})?e\+?\d{1,2}", s):
        v = Decimal(s.replace(",", "."))
        if v == v.to_integral_value() and v.adjusted() <= 17:
            return format(v, "f").split(".")[0]
    return s


def number(raw, quantity=False, allow_zero=False):
    """Parse grouped Russian/international values. Return a canonical decimal string or None."""
    if raw is None or isinstance(raw, bool):
        return None
    s = unicodedata.normalize("NFKC", str(raw)).strip().lower().removeprefix("'").strip()
    if not s or len(s) > 70:
        return None
    if quantity:
        s = re.sub(r"\s*(?:шт(?:ук[аи]?)?\.?|pcs?|ед\.?|кг|г|мл|л)$", "", s).strip()
    else:
        s = re.sub("^" + CURRENCY + r"\s*", "", s, flags=re.I)
        s = re.sub(r"\s*" + CURRENCY + "$", "", s, flags=re.I).strip()
    s = s.removeprefix("+")
    if re.fullmatch(r"\d{1,3}(?:[ '\u2019]\d{3})+(?:[.,]\d+)?", s):
        s = re.sub("[ '\u2019]", "", s)
    if not re.fullmatch(r"(?:\d+[.,]?|[.,])\d*(?:[.,]\d+)*", s) or s.endswith((".", ",")):
        return None
    if "." in s and "," in s:
        split = max(s.rfind("."), s.rfind(","))
        head, tail = s[:split], s[split + 1 :]
        sep = "," if s[split] == "." else "."
        if not re.fullmatch(r"\d{1,3}(?:" + re.escape(sep) + r"\d{3})+", head):
            return None
        s = head.replace(sep, "") + "." + tail
    elif s.count(",") + s.count(".") > 1:
        if not re.fullmatch(r"\d{1,3}([.,])\d{3}(?:\1\d{3})+", s):
            return None
        s = s.replace(",", "").replace(".", "")
    elif "," in s or "." in s:
        s = s.replace(",", ".")
        before, after = s.split(".")
        if not quantity and len(after) == 3 and 1 <= len(before) <= 3 and before != "0":
            # "1,000" is ambiguous between one and a thousand. Do not guess.
            return None
    try:
        v = Decimal(s)
        step = Decimal("0.001" if quantity else "0.01")
        if (
            not v.is_finite()
            or v > Decimal("9999999.999" if quantity else "999999999.99")
            or v < 0
            or (v == 0 and not allow_zero)
            or v.quantize(step) != v
        ):
            return None
        return format(v.normalize(), "f")
    except (InvalidOperation, ValueError):
        return None
