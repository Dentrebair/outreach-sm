"""OpenRouter Image API client.

Verified against OpenRouter docs and one live call (2026-11-30):
  POST /api/v1/images {model, prompt, aspect_ratio, resolution, response_format: "b64_json"}
  -> {"created", "data": [{"b64_json", "media_type"}], "usage": {"cost", ...}}
Billing is all-or-nothing: a failed generation returns 502 and is not billed.
Per-endpoint parameters (e.g. aspect_ratio values) come from GET /api/v1/images/models/{id}/endpoints;
google/gemini-3.1-flash-image accepts 21:9 (closest to the 2.5:1 email strip) and resolutions 512/1K/2K/4K.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass

import httpx

from dentrebair.integrations.openrouter.client import BASE_URL, OpenRouterError, _error_text


@dataclass
class GeneratedImage:
    data: bytes
    media_type: str
    model: str
    cost_usd: float | None


class ImageClient:
    def __init__(self, api_key: str, timeout_s: float = 180.0, transport: httpx.BaseTransport | None = None):
        self._http = httpx.Client(base_url=BASE_URL, timeout=timeout_s, transport=transport,
                                  headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"})

    def generate(self, *, model: str, prompt: str, aspect_ratio: str, resolution: str) -> GeneratedImage:
        try:
            r = self._http.post("/images", json={"model": model, "prompt": prompt, "aspect_ratio": aspect_ratio,
                                                 "resolution": resolution, "response_format": "b64_json"})
        except httpx.HTTPError as exc:
            raise OpenRouterError(None, f"transport: {exc}", True)
        if r.status_code != 200:
            try:
                msg = _error_text(r.json().get("error", {}))
            except ValueError:
                msg = r.text[:300]
            raise OpenRouterError(r.status_code, msg, r.status_code in (402, 429, 500, 502, 503, 504))
        body = r.json()
        item = (body.get("data") or [{}])[0]
        if not item.get("b64_json"):
            raise OpenRouterError(200, "no image returned", False)
        cost = (body.get("usage") or {}).get("cost")
        return GeneratedImage(base64.b64decode(item["b64_json"]), item.get("media_type") or "image/png", model,
                              float(cost) if cost is not None else None)
