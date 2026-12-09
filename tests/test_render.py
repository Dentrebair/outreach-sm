"""The shared email renderer (legacy and engine sends): links, spacing and width."""
from dentrebair.execution.render import MAX_WIDTH, render


def test_bare_url_is_a_link_and_trailing_punctuation_stays_outside():
    html_doc, text = render("See https://dentrebair.com/process-review. Thanks", "Deepak", "")
    assert '<a href="https://dentrebair.com/process-review">https://dentrebair.com/process-review</a>. Thanks' in html_doc
    assert "https://dentrebair.com/process-review. Thanks" in text           # plain text keeps the URL as written


def test_markdown_link_still_works_and_url_is_not_double_linked():
    html_doc, _ = render("Read [the review](https://dentrebair.com/x) now.", "", "")
    assert html_doc.count("<a ") == 1 and '<a href="https://dentrebair.com/x">the review</a>' in html_doc


def test_unsafe_text_is_escaped_and_only_http_links_are_made():
    html_doc, _ = render('Try javascript:alert(1) and <b>x</b> and "https://a.example/q?x=1&y=2"', "", "")
    assert "<b>" not in html_doc and "javascript:" in html_doc and 'href="javascript' not in html_doc
    assert 'href="https://a.example/q?x=1&amp;y=2"' in html_doc


def test_paragraphs_are_spaced_and_width_is_capped():
    html_doc, text = render("Hello team,\n\nFirst point.\n\nA question?", "Deepak", "Footer")
    assert f"max-width:{MAX_WIDTH}px" in html_doc and MAX_WIDTH <= 640
    # Operator, 2026-12-09: margins alone were dropped by the mail client. Each paragraph is a table row and a spacer row
    # (fixed height, a non-breaking space) separates them, so the gap survives clients that strip CSS.
    from dentrebair.execution.render import SPACER
    assert html_doc.count("<tr><td style=") == 5 and html_doc.count(SPACER) == 4   # 3 paragraphs, signature, footer
    assert "&nbsp;" in SPACER and 'height="18"' in SPACER
    assert text.startswith("Hello team,\n\nFirst point.\n\nA question?")


def test_render_is_deterministic():
    args = ("Hello,\n\nSee https://dentrebair.com/a.", "Deepak", "Footer")
    assert render(*args) == render(*args)


def test_image_link_wraps_the_image_and_is_escaped():
    from dentrebair.execution.render import place_marker
    body = place_marker("Hello,\n\nA point.\n\nA question?")
    html_doc, text = render(body, "", "", image_cid="img@x", image_alt="A story", image_link='https://dentrebair.com/a?b=1&c="2"')
    assert '<a href="https://dentrebair.com/a?b=1&amp;c=&quot;2&quot;" target="_blank" rel="noopener"><img src="cid:img@x"' in html_doc
    assert '[Image: A story] How it works: https://dentrebair.com/a?b=1&c="2"' in text
    plain, _ = render(body, "", "", image_cid="img@x", image_alt="A story")
    assert "<a " not in plain                                                # no link, no anchor
