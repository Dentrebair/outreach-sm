"""The sender's logo for the email signature ([[logo]] line), attached inline at send time."""
from __future__ import annotations

import hashlib
import mimetypes
from pathlib import Path

from dentrebair.config import ROOT

LOGO_CID = "dentrebair-logo@dentrebair"


def signature_logo(policy) -> dict | None:
    """{path, sha256, cid, media_type, filename, width} or None when no logo is configured or the file is missing."""
    cfg = policy.get("outreach.signature_logo") or {}
    if not cfg.get("path"):
        return None
    path = Path(cfg["path"]) if str(cfg["path"]).startswith("/") else ROOT / cfg["path"]
    if not path.is_file():
        return None
    data = path.read_bytes()
    return {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "cid": LOGO_CID, "filename": path.name,
            "media_type": mimetypes.guess_type(path.name)[0] or "image/png", "width": int(cfg.get("width_px", 120))}
