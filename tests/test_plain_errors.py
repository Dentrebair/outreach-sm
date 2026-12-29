"""D-111: technical errors said in plain words on the screen."""
from dentrebair.api.presentable import prose
from dentrebair.engine.plain_errors import plain


def test_the_errors_seen_live_are_said_plainly():
    assert plain("engine_buyers: no valid output after 2 attempts: anthropic/claude-haiku-5.5: OpenRouter error 401: "
                 "API key expired..").startswith("The OpenRouter key was refused (expired or wrong)")
    assert plain("error, retried next run: ReachHunt 200: All 1 leads were filtered out by this campaign's exclusion "
                 "settings") == "This person is already in another ReachHunt campaign, so the request was not sent twice."
    assert plain("ReachHunt 200: Day 0 sends for 24 hours — a day can send for at most 10 hours").startswith("ReachHunt allows at most 10")
    assert plain("permanent: (535, b'5.7.8 Error: authentication failed')").startswith("The mail server refused the mailbox password")
    assert plain("OpenRouter error 402: Insufficient credits").startswith("OpenRouter is out of credit")
    assert plain("engine_buyers: no valid output after 2 attempts: schema mismatch") == "The AI model gave no usable answer. Run it again."


def test_other_reachhunt_refusals_keep_their_words_without_the_code():
    assert plain("ReachHunt 400: Campaign name too long") == "ReachHunt: Campaign name too long."


def test_ordinary_text_is_left_alone_and_prose_still_tidies_it():
    t = "checking whether they are on LinkedIn; the step runs every 2 minutes"
    assert plain(t) == t
    assert prose(t) == "Checking whether they are on LinkedIn. The step runs every 2 minutes"
    assert prose("failed: OpenRouter error 429: slow down").startswith("OpenRouter is busy")


def test_an_openrouter_refusal_keeps_its_own_reason():
    # D-151: a 403 has several causes (the key's credit limit, moderation, a region), so OpenRouter's words are kept
    said = plain("engine_followups: no valid output after 2 attempts: anthropic/claude-haiku-5.5: OpenRouter error 403: "
                 "Key limit exceeded (total limit).")
    assert said == ("OpenRouter refused this key: Key limit exceeded (total limit). Raise or remove the key's credit limit "
                    "at openrouter.ai, Settings, Keys.")
    assert plain("OpenRouter error 403: ").startswith("OpenRouter refused this key: no reason given")
