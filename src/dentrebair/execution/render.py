"""Render an email body written in a small Markdown subset into safe HTML and plain text.

Supported: paragraphs (blank-line separated), **bold**, "- " bullet lists, [text](https://url) links and a single
[[infographic]] marker for the inline image. The signature supports links and a [[logo]] line (the sender's logo,
attached inline at send time from config `outreach.signature_logo`). Everything else is escaped; only http(s) links are emitted.
Rendering is deterministic, so the approved body (which is hashed) fully determines the HTML that is sent.
"""
from __future__ import annotations

import html
import re

IMAGE_MARKER = "[[infographic]]"
LOGO_MARKER = "[[logo]]"
_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^\s)]+)\)")
_BOLD = re.compile(r"\*\*(.+?)\*\*")


def _inline_html(text: str) -> str:
    out, pos = [], 0
    for m in _LINK.finditer(text):
        out.append(_bold(html.escape(text[pos:m.start()])))
        out.append(f'<a href="{html.escape(m.group(2), quote=True)}">{_bold(html.escape(m.group(1)))}</a>')
        pos = m.end()
    out.append(_bold(html.escape(text[pos:])))
    return "".join(out)


def _bold(escaped: str) -> str:
    return _BOLD.sub(r"<strong>\1</strong>", escaped)


def _inline_text(text: str) -> str:
    text = _LINK.sub(lambda m: m.group(2) if m.group(1).strip() == m.group(2) else f"{m.group(1)} ({m.group(2)})", text)
    return _BOLD.sub(r"\1", text)


def _blocks(body: str) -> list[list[str]]:
    return [[ln.rstrip() for ln in b.strip().splitlines()] for b in re.split(r"\n\s*\n", body.strip()) if b.strip()]


def place_marker(body: str) -> str:
    """If the drafter did not place [[infographic]], put it before the final paragraph (the call to action)."""
    if IMAGE_MARKER in body:
        return body
    blocks = re.split(r"\n\s*\n", body.strip())
    if len(blocks) < 2:
        return body.strip() + "\n\n" + IMAGE_MARKER
    return "\n\n".join(blocks[:-1] + [IMAGE_MARKER, blocks[-1]])


def _signature(signature: str, logo_cid: str | None, logo_width: int, logo_alt: str) -> tuple[str, str]:
    lines = [ln.rstrip() for ln in signature.strip().splitlines()]
    html_lines, text_lines = [], []
    for ln in lines:
        if ln.strip() == LOGO_MARKER:
            if logo_cid:
                html_lines.append(f'<img src="cid:{html.escape(logo_cid, quote=True)}" alt="{html.escape(logo_alt, quote=True)}" '
                                  f'width="{logo_width}" style="display:block;margin-top:6px;border:0">')
            continue
        html_lines.append(_inline_html(ln))
        text_lines.append(_inline_text(ln))
    return '<p style="margin-top:18px">' + "<br>".join(html_lines) + "</p>", "\n".join(text_lines)


def render(body: str, signature: str, footer: str, *, image_cid: str | None = None, image_alt: str = "",
           image_width: int = 600, logo_cid: str | None = None, logo_width: int = 120, logo_alt: str = "Dentrebair") -> tuple[str, str]:
    """Return (html, text). Without an image the marker is dropped; without a logo the [[logo]] line is dropped."""
    html_parts, text_parts = [], []
    for block in _blocks(body):
        if block == [IMAGE_MARKER]:
            if image_cid:
                html_parts.append(f'<p><img src="cid:{html.escape(image_cid, quote=True)}" alt="{html.escape(image_alt, quote=True)}" '
                                  f'width="{image_width}" style="max-width:100%;height:auto;border:0"></p>')
                text_parts.append(f"[Image: {image_alt}]" if image_alt else "")
            continue
        if all(ln.lstrip().startswith("- ") for ln in block):
            items = [ln.lstrip()[2:] for ln in block]
            html_parts.append("<ul>" + "".join(f"<li>{_inline_html(i)}</li>" for i in items) + "</ul>")
            text_parts.append("\n".join(f"- {_inline_text(i)}" for i in items))
        else:
            html_parts.append("<p>" + "<br>".join(_inline_html(ln) for ln in block) + "</p>")
            text_parts.append("\n".join(_inline_text(ln) for ln in block))
    if signature.strip():
        sig_html, sig_text = _signature(signature, logo_cid, logo_width, logo_alt)
        html_parts.append(sig_html)
        text_parts.append(sig_text)
    if footer.strip():
        html_parts.append('<p style="color:#6b7684;font-size:11px;line-height:1.45;margin-top:18px">'
                          + "<br>".join(html.escape(ln) for ln in footer.strip().splitlines()) + "</p>")
        text_parts.append(footer.strip())
    doc = ('<!doctype html><html><body style="font-family:Arial,Helvetica,sans-serif;font-size:14px;line-height:1.5;color:#1c2530">'
           + "".join(html_parts) + "</body></html>")
    return doc, "\n\n".join(p for p in text_parts if p)


def plain_body(body: str) -> str:
    """Body text as the recipient reads it (used for word counts and evaluation)."""
    blocks = [b for b in _blocks(body) if b != [IMAGE_MARKER]]
    return "\n\n".join("\n".join(_inline_text(ln) for ln in b) for b in blocks)
