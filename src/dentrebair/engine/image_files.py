"""Image files for outreach email: the logo strip and email-sized JPEG compression.

Code adds a strip along the bottom carrying the Dentrebair logo (the real file, never drawn by the model); the result
is compressed to an email-friendly JPEG.
"""
from __future__ import annotations

import io

from PIL import Image

from dentrebair.config import ROOT


def add_logo_strip(im: Image.Image, logo_path, height_px: int = 30, padding_px: int = 12) -> Image.Image:
    """Append a strip in the image's own bottom-edge colour with the logo right-aligned. Never covers the artwork."""
    logo = Image.open(logo_path).convert("RGBA")
    logo = logo.crop(logo.getchannel("A").getbbox() or (0, 0, logo.width, logo.height))
    logo = logo.resize((max(1, round(logo.width * height_px / logo.height)), height_px), Image.LANCZOS)
    edge = im.crop((0, im.height - 4, im.width, im.height)).resize((1, 1), Image.BOX).getpixel((0, 0))
    bg = edge if sum(edge[:3]) / 3 > 140 else (255, 255, 255)       # dark artwork: white strip so the navy logo reads
    out = Image.new("RGB", (im.width, im.height + height_px + 2 * padding_px), bg[:3])
    out.paste(im, (0, 0))
    out.paste(logo, (im.width - logo.width - 2 * padding_px, im.height + padding_px), logo)
    return out


def logo_config(policy) -> dict | None:
    cfg = (policy.get("outreach.infographic") or {}).get("logo") or {}
    path = cfg.get("path")
    if not path:
        return None
    full = (ROOT / path) if not str(path).startswith("/") else path
    return {"path": full, "height_px": int(cfg.get("height_px", 30)), "padding_px": int(cfg.get("padding_px", 12))}


def compress(data: bytes, max_width: int, max_bytes: int, logo: dict | None = None) -> tuple[bytes, int, int]:
    """JPEG for email: resize to max_width, add the logo strip, lower quality until under max_bytes."""
    im = Image.open(io.BytesIO(data)).convert("RGB")
    if im.width > max_width:
        im.thumbnail((max_width, 10_000), Image.LANCZOS)
    if logo:
        im = add_logo_strip(im, logo["path"], logo["height_px"], logo["padding_px"])
    for quality in (85, 80, 72, 65, 58):
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=quality, optimize=True, progressive=True)
        if buf.tell() <= max_bytes:
            break
    return buf.getvalue(), im.width, im.height
