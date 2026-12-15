"""Infographic emails: rendering, figures, estimates, image generation/review, approval binding and inline sending."""
from __future__ import annotations

import base64
import io
import json

import httpx
from PIL import Image, ImageDraw

from dentrebair.engine.image_files import add_logo_strip, compress, logo_config
from dentrebair.execution.render import IMAGE_MARKER, place_marker, render
from dentrebair.integrations.openrouter.images import GeneratedImage, ImageClient


def png(w=1584, h=672, label="workflow") -> bytes:
    im = Image.new("RGB", (w, h), "white")
    d = ImageDraw.Draw(im)
    for i in range(0, w, 40):
        d.rectangle([i, 100, i + 30, 500], fill=(30 + i % 200, 120, 90))
    d.text((40, 30), label, fill="navy")
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


class FakeImages:
    def __init__(self):
        self.prompts: list[str] = []

    def generate(self, *, model, prompt, aspect_ratio, resolution):
        self.prompts.append(prompt)
        return GeneratedImage(png(label=f"attempt {len(self.prompts)}"), "image/png", model, 0.067)


BRIEF = {"heading": "From Purchase Request to Stocked Shelves", "subtitle": "Stock checks and approval routing run automatically; your team decides.",
         "steps": [{"title": "Low stock detected", "caption": "Stock levels checked automatically", "kind": "AUTOMATED", "visual": "snack packets"},
                   {"title": "Suppliers confirmed", "caption": "Availability requested and captured", "kind": "AUTOMATED", "visual": "film rolls"},
                   {"title": "Director approves", "caption": "One-tap approval, exceptions flagged", "kind": "HUMAN", "visual": "manager"},
                   {"title": "Owner dashboard", "caption": "Only what needs attention", "kind": "DASHBOARD", "visual": "dashboard"}],
         "dashboard_labels": ["Pending approvals", "Supplier delays"], "customer_journey": ["Order", "Stock confirmed", "On-time dispatch"],
         "outcome_line": "Fewer delays. Less chasing.", "alt_text": "Workflow from low stock to approved purchase.", "industry_visuals": "snacks, vans"}


def good_review(user):
    return {"rendered_text": "From Purchase Request to Stocked Shelves ...", "automates_human_work": False, "readability": 5, "matches_solution": 5}


def bad_review(user):
    return good_review(user) | {"text_errors": ["'reptured' should be 'captured'"], "revision_notes": ["fix spelling"]}


# ---------------------------------------------------------------- rendering
def test_render_escapes_and_formats():
    body = ("Hi Asha, I saw your [review page](https://x.example/r).\n\n**Potential operational outcome:**\n\n- Fewer delays\n- Less <script>x</script>\n\n"
            f"{IMAGE_MARKER}\n\nWould a call help?")
    html_doc, text = render(body, "Deepak", "Reply unsubscribe", image_cid="infographic", image_alt="Workflow")
    assert '<a href="https://x.example/r">review page</a>' in html_doc and "<strong>Potential operational outcome:</strong>" in html_doc
    assert "<script>" not in html_doc and "&lt;script&gt;" in html_doc
    assert '<img src="cid:infographic" alt="Workflow"' in html_doc and "<li>Fewer delays</li>" in html_doc
    assert "review page (https://x.example/r)" in text and "[Image: Workflow]" in text and IMAGE_MARKER not in text
    assert "javascript:" not in render("[x](javascript:alert(1))", "", "")[0].replace("[x](javascript:alert(1))", "")


def test_marker_placed_before_call_to_action():
    assert place_marker("A\n\nB\n\nWould a call help?") == f"A\n\nB\n\n{IMAGE_MARKER}\n\nWould a call help?"
    assert place_marker(f"A\n\n{IMAGE_MARKER}\n\nB").count(IMAGE_MARKER) == 1


def test_without_image_marker_is_dropped():
    html_doc, text = render(f"Hello\n\n{IMAGE_MARKER}\n\nBye", "", "")
    assert "img" not in html_doc and IMAGE_MARKER not in text


# ---------------------------------------------------------------- figures and estimates


def test_compress_meets_email_limits():
    jpeg, w, h = compress(png(), max_width=1200, max_bytes=250_000)
    assert w == 1200 and len(jpeg) <= 250_000 and jpeg[:3] == b"\xff\xd8\xff"


def test_logo_strip_is_added_below_the_artwork_never_over_it(policy):
    logo = logo_config(policy)
    assert logo and logo["path"].exists()
    art = Image.open(io.BytesIO(png())).convert("RGB")
    art.thumbnail((1200, 10_000))
    out = add_logo_strip(art, logo["path"], logo["height_px"], logo["padding_px"])
    assert out.size == (1200, art.height + 30 + 24)
    assert out.crop((0, 0, 1200, art.height)).tobytes() == art.tobytes()                  # artwork untouched
    strip = out.crop((0, art.height, 1200, out.height))
    assert strip.getpixel((5, 5)) == (255, 255, 255)                                      # strip in the artwork's edge colour
    dark = [x for x in range(1200) if min(strip.getpixel((x, 27))) < 80]
    assert dark and min(dark) > 900 and max(dark) < 1200 - 12                            # logo ink right-aligned, inside padding
    jpeg, w, h = compress(png(), 1200, 250_000, logo)
    assert (w, h) == out.size and len(jpeg) <= 250_000


def test_dark_artwork_gets_a_white_strip(policy):
    logo = logo_config(policy)
    dark = Image.new("RGB", (1200, 500), (20, 30, 40))
    out = add_logo_strip(dark, logo["path"], logo["height_px"], logo["padding_px"])
    assert out.getpixel((5, 510)) == (255, 255, 255)


# ---------------------------------------------------------------- full draft flow


def test_signature_renders_link_and_logo_or_drops_the_marker():
    sig = "Deepak\nAI Consultant | Business Automations\n[http://dentrebair.com/](http://dentrebair.com/)\n[[logo]]"
    html_doc, text = render("Hello there.", sig, "--\nDentrebair\nChennai, India", logo_cid="lg@x")
    assert '<a href="http://dentrebair.com/">http://dentrebair.com/</a>' in html_doc and 'src="cid:lg@x"' in html_doc
    assert text.endswith("Deepak\nAI Consultant | Business Automations\nhttp://dentrebair.com/\n\n--\nDentrebair\nChennai, India")
    html_doc, _ = render("Hello there.", sig, "")
    assert "[[logo]]" not in html_doc and "<img" not in html_doc


def test_hostinger_request_carries_html_and_inline_attachment():
    from dentrebair.integrations.hostinger.client import HostingerMailClient
    from dentrebair.integrations.hostinger.transport import HostingerTransport
    seen = {}

    def handler(req):
        seen["body"] = json.loads(req.content)
        return httpx.Response(204)
    tr = HostingerTransport(HostingerMailClient("tok", transport=httpx.MockTransport(handler)))
    tr.send("AC1", {"to": "a@b.c", "subject": "s", "text": "t", "html": "<p>h</p>",
                    "attachments": [{"filename": "workflow.jpg", "content": "QUJD", "contentType": "image/jpeg", "cid": "infographic", "encoding": "base64"}]})
    assert seen["body"]["html"] == "<p>h</p>"
    assert seen["body"]["attachments"] == [{"filename": "workflow.jpg", "content": "QUJD", "contentType": "image/jpeg", "cid": "infographic",
                                            "encoding": "base64"}]


def test_image_client_contract():
    seen = {}

    def handler(req):
        seen.update(path=req.url.path, body=json.loads(req.content))
        return httpx.Response(200, json={"created": 1, "data": [{"b64_json": base64.b64encode(b"PNGDATA").decode(), "media_type": "image/png"}],
                                         "usage": {"cost": 0.0673}})
    out = ImageClient("k", transport=httpx.MockTransport(handler)).generate(model="google/gemini-3.1-flash-image", prompt="p",
                                                                             aspect_ratio="21:9", resolution="1K")
    assert seen["path"] == "/api/v1/images"
    assert seen["body"] == {"model": "google/gemini-3.1-flash-image", "prompt": "p", "aspect_ratio": "21:9", "resolution": "1K",
                            "response_format": "b64_json"}
    assert out.data == b"PNGDATA" and out.cost_usd == 0.0673
