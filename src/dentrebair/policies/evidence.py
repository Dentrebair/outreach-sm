"""Evidence integrity rules.

The model must quote; the code checks that the quote exists in the retrieved source. A claim
whose quote cannot be found is downgraded to HYPOTHESIS, so fabricated or paraphrased
"evidence" can never satisfy an evidential gate.
"""
from __future__ import annotations

import re
import unicodedata


_QUOTES = {"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-", " ": " "}


def normalise(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "")
    for a, b in _QUOTES.items():
        text = text.replace(a, b)
    text = re.sub(r"\s+", " ", text)
    return text.strip().lower()
