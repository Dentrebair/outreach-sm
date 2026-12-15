"""Text matching shared by the evidence check and the draft checks: quotes found on a page, numbers in a text."""
from __future__ import annotations

import re
import unicodedata
from decimal import Decimal


def normalise(text: str) -> str:
    t = unicodedata.normalize("NFKC", text or "").casefold()
    t = re.sub(r"[‘’“”\"'`]", "", t)
    return " ".join(t.split()).strip(" .,;:-…")


def quote_found(quote: str, text: str) -> bool:
    q = normalise(quote)
    return len(q) >= 3 and q in normalise(text)


def numbers_in(text: str) -> set[Decimal]:
    """Every number written in the text: 1,200 / 1200 / 3.5 / 40+ (thousands separators removed)."""
    out = set()
    for m in re.findall(r"\d[\d,]*(?:\.\d+)?", text or ""):
        try:
            out.add(Decimal(m.replace(",", "")).normalize())
        except ArithmeticError:
            continue
    return out
