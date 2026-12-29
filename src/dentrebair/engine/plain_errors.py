"""D-111: technical errors from OpenRouter, ReachHunt and the model workers, said in plain words for the screen.

`plain(text)` returns the first rule that matches, with what to do about it; text that matches no rule comes back
unchanged, so it is safe on any system message. Logs and the audit trail keep the original text."""
from __future__ import annotations

import re

# Order matters: the first match wins, so specific causes come before a service's general rule.
RULES: list[tuple[str, str]] = [
    # OpenRouter (the model gateway)
    (r"OpenRouter error 401", "The OpenRouter key was refused (expired or wrong). Put a new key in OPENROUTER_API_KEY on Railway."),
    (r"OpenRouter error 402", "OpenRouter is out of credit. Add credit at openrouter.ai, then Run again."),
    (r"OpenRouter error 429", "OpenRouter is busy (rate limit). It is tried again on the next run."),
    (r"OpenRouter error (5\d\d|None)", "OpenRouter did not answer. It is tried again on the next run."),
    (r"OPENROUTER_API_KEY", "No OpenRouter key is set (OPENROUTER_API_KEY), so the AI steps cannot run."),
    (r"no valid output after \d+ attempts", "The AI model gave no usable answer. Run it again."),
    (r"timeout: no complete response", "The AI model took too long to answer. Run it again."),
    # FullEnrich (email lookups, D-120), before the generic credit rule below
    (r"FullEnrich (401|403)", "FullEnrich refused the API key. Check FULLENRICH_API_KEY on Railway."),
    (r"FullEnrich 402|FullEnrich is out of credits|FullEnrich.*credits", "FullEnrich is out of credits. Top up, then try again."),
    (r"FullEnrich (429|5\d\d|transport error)", "FullEnrich did not answer. It is tried again on the next run."),
    # ReachHunt (LinkedIn and email lookups)
    (r"filtered out by this campaign's exclusion settings",
     "This person is already in another ReachHunt campaign, so the request was not sent twice."),
    (r"a day can send for at most \d+ hours", "ReachHunt allows at most 10 sending hours a day. Press Send again."),
    (r"ReachHunt (401|403)", "ReachHunt refused the API key. Check REACHHUNT_API_KEY on Railway."),
    (r"ReachHunt 402|lack of credits|insufficient credits|not enough credits", "ReachHunt is out of credits. Top up, then try again."),
    (r"ReachHunt 429", "ReachHunt is busy (rate limit). It is tried again on the next run."),
    (r"ReachHunt (5\d\d|transport error)", "ReachHunt did not answer. It is tried again on the next run."),
    # Email (Hostinger SMTP)
    (r"\b535\b|authentication (failed|unsuccessful)", "The mail server refused the mailbox password. Check the mailbox on Mailboxes & controls."),
    (r"not found in Sent folder", "The email did not show up in the Sent folder, so it is not counted as sent. Send it again."),
    (r"connection refused|errno (61|111)|name or service not known|nodename nor servname", "The mail server could not be reached. Try again later."),
    (r"^timeout: |error during send:", "The connection broke while sending, so it may or may not have gone. Check the Sent folder before sending again."),
    # Files
    (r"could not open the spreadsheet: \w+", "The file could not be opened. Save it again as .xlsx or CSV and upload it."),
]
_COMPILED = [(re.compile(p, re.I), msg) for p, msg in RULES]
_RH_OTHER = re.compile(r"ReachHunt \d{3}: (.+)", re.S)


_OR_403 = re.compile(r"OpenRouter error 403:?\s*(.*)", re.S)


def plain(text) -> str:
    """The plain version of a technical error; anything else unchanged."""
    s = re.sub(r"^(retryable|permanent): ", "", str(text or ""))
    m = _OR_403.search(s)
    if m:                                            # D-151: OpenRouter's own reason, since a 403 has several causes
        why = m.group(1).strip().rstrip(".") or "no reason given"
        hint = ("Raise or remove the key's credit limit at openrouter.ai, Settings, Keys" if "limit" in why.lower() else
                "Check the key and your account settings at openrouter.ai")
        return f"OpenRouter refused this key: {why}. {hint}."
    for rx, msg in _COMPILED:
        if rx.search(s):
            return msg
    m = _RH_OTHER.search(s)
    if m:                                            # another ReachHunt refusal: its own words, without the HTTP code
        return "ReachHunt: " + m.group(1).strip().rstrip(".") + "."
    return s

