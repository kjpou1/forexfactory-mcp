"""
Unit tests for the ForexFactory scraper service.

These tests exercise the pure response-processing logic (challenge
detection, balanced-bracket extraction, JSON parsing, error surfacing)
without launching a browser or hitting the network.

They cover issue #2: a Cloudflare challenge must never masquerade as a
legitimately empty calendar (silent ``[]``).
"""

import asyncio

import pytest

from forexfactory_mcp.services.ff_scraper_service import FFScraperService
from forexfactory_mcp.services.scraper_errors import (
    CalendarDataMissingError,
    CalendarParseError,
    CloudflareChallengeError,
    ForexFactoryScraperError,
)
from forexfactory_mcp.settings import Settings

URL = "https://www.forexfactory.com/calendar?week=this"

# A realistic (trimmed) Cloudflare interstitial, as served to headless
# Chromium when issue #2 was reproduced.
CHALLENGE_HTML = """<!DOCTYPE html><html lang="en-us" dir="ltr"><head>
<title>Just a moment...</title>
<meta name="robots" content="noindex,nofollow">
<meta http-equiv="content-security-policy" content="default-src 'none'; script-src 'nonce-abc' 'unsafe-eval' https://challenges.cloudflare.com">
</head><body><div id="cdn-cgi-challenge-platform"></div></body></html>"""

# A minimal but valid embedded calendar payload, mirroring the shape the
# site uses: window.calendarComponentStates = [..., { days: [...] }, ...]
def _calendar_html(days_json: str) -> str:
    return f"""<!DOCTYPE html><html><head><title>Forex Factory Calendar</title></head>
<body>
<script>
window.calendarComponentStates = [{{"settings": {{}}}}, {{"days": {days_json}}}];
</script>
</body></html>"""


ONE_DAY_JSON = (
    '[{"date":"Mon Jan 05 2026","dateline":"Mon Jan 05 2026","events":'
    '[{"id":"101","name":"Non-Farm Employment Change","currency":"USD",'
    '"impact":"High","timeLabel":"08:30","actual":"","forecast":"150K",'
    '"previous":"199K"}]}]'
)

EMPTY_DAYS_JSON = "[]"


# ---------------------------------------------------------------------------
# Challenge detection
# ---------------------------------------------------------------------------


class TestChallengeDetection:
    def test_detects_cloudflare_interstitial(self):
        markers = FFScraperService._detect_challenge(CHALLENGE_HTML)
        assert markers, "expected challenge markers in a CF interstitial"
        assert any("just a moment" in m for m in markers)

    def test_detects_attention_required_page(self):
        html = "<html><head><title>Attention Required! | Cloudflare</title></head>"
        assert FFScraperService._detect_challenge(html)

    def test_no_markers_on_clean_page(self):
        html = "<html><head><title>Forex Factory Calendar</title></head><body>hi</body></html>"
        assert FFScraperService._detect_challenge(html) == []

    def test_challenge_page_raises_instead_of_returning_empty(self):
        # The core regression test for issue #2: a blocked scrape must
        # raise, never return [].
        with pytest.raises(CloudflareChallengeError) as exc_info:
            FFScraperService._process_calendar_response(
                URL, CHALLENGE_HTML, status=403
            )
        err = exc_info.value
        assert err.markers
        assert err.status == 403
        assert URL in str(err)
        # Diagnostics are carried on the exception.
        assert isinstance(err, ForexFactoryScraperError)

    def test_payload_wins_over_incidental_markers(self):
        # A page that embeds the real calendar payload IS the real calendar,
        # even if challenge-ish strings appear incidentally in the HTML.
        html = _calendar_html(ONE_DAY_JSON) + (
            '<script src="https://www.forexfactory.com/cdn-cgi/'
            'challenge-platform/scripts/jsd/main.js"></script>'
        )
        days = FFScraperService._process_calendar_response(URL, html, status=200)
        assert days and days[0]["events"]

    def test_cloudflare_jsd_background_script_is_not_a_challenge(self):
        # Regression: Cloudflare's background bot-detection (JSD) script is
        # served from /cdn-cgi/challenge-platform/ on EVERY legitimate page.
        # It must not be mistaken for a challenge interstitial.
        html = _calendar_html(ONE_DAY_JSON).replace(
            "</head>",
            '<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script></head>',
            1,
        )
        assert FFScraperService._detect_challenge(html) == []
        days = FFScraperService._process_calendar_response(URL, html, status=200)
        assert days and days[0]["events"]

    def test_blocked_status_without_payload_raises_challenge_error(self):
        html = "<html><body>error</body></html>"
        with pytest.raises(CloudflareChallengeError):
            FFScraperService._process_calendar_response(URL, html, status=503)


# ---------------------------------------------------------------------------
# Payload extraction
# ---------------------------------------------------------------------------


class TestPayloadExtraction:
    def test_extracts_days_from_embedded_payload(self):
        days = FFScraperService._process_calendar_response(
            URL, _calendar_html(ONE_DAY_JSON), status=200
        )
        assert isinstance(days, list) and len(days) == 1
        assert days[0]["events"][0]["name"] == "Non-Farm Employment Change"

    def test_legitimately_empty_calendar_returns_empty_list(self):
        # A real calendar page with no events still embeds the payload;
        # this is the ONLY case where [] is a valid result.
        days = FFScraperService._process_calendar_response(
            URL, _calendar_html(EMPTY_DAYS_JSON), status=200
        )
        assert days == []

    def test_prefers_first_nonempty_candidate(self):
        # Two days arrays: empty first, populated second → populated wins.
        html = _calendar_html(EMPTY_DAYS_JSON) + (
            "<script>x={'days': " + ONE_DAY_JSON + "}</script>"
        )
        days = FFScraperService._process_calendar_response(URL, html, status=200)
        assert days and days[0]["events"]

    def test_handles_brackets_and_quotes_inside_strings(self):
        tricky = (
            '[{"date":"Mon","events":[{"name":"OPEC Meeting [Vienna]",'
            '"note":"quote \\" inside"}]}]'
        )
        days = FFScraperService._process_calendar_response(
            URL, _calendar_html(tricky), status=200
        )
        assert days[0]["events"][0]["name"] == "OPEC Meeting [Vienna]"

    def test_json_quoted_days_key(self):
        html = (
            '<script>window.calendarComponentStates = {"main": {"days": '
            + ONE_DAY_JSON
            + "}}</script>"
        )
        days = FFScraperService._process_calendar_response(URL, html, status=200)
        assert days and days[0]["events"]

    def test_missing_payload_raises_instead_of_silent_empty(self):
        html = "<html><head><title>Forex Factory</title></head><body></body></html>"
        with pytest.raises(CalendarDataMissingError):
            FFScraperService._process_calendar_response(URL, html, status=200)

    def test_malformed_json_raises_parse_error(self):
        html = _calendar_html('[{"date":"Mon","events":[trailing comma,}]')
        with pytest.raises(CalendarParseError):
            FFScraperService._process_calendar_response(URL, html, status=200)

    def test_non_dict_items_are_not_candidates(self):
        html = _calendar_html("[1, 2, 3]")
        with pytest.raises(CalendarDataMissingError):
            FFScraperService._process_calendar_response(URL, html, status=200)


# ---------------------------------------------------------------------------
# Balanced-bracket scanner
# ---------------------------------------------------------------------------


class TestExtractBalanced:
    def test_nested_brackets(self):
        text = 'prefix [{"a": [{"b": 1}], "c": [2]}] suffix'
        start = text.index("[")
        extracted = FFScraperService._extract_balanced(text, start, "[", "]")
        assert extracted == '[{"a": [{"b": 1}], "c": [2]}]'

    def test_brackets_inside_strings_ignored(self):
        text = '["]not a close [", "real"]'
        extracted = FFScraperService._extract_balanced(text, 0, "[", "]")
        assert extracted == '["]not a close [", "real"]'

    def test_escaped_quotes_inside_strings(self):
        text = r'["quote \" ] still inside"]'
        extracted = FFScraperService._extract_balanced(text, 0, "[", "]")
        assert extracted is not None
        assert extracted.endswith("]")

    def test_unterminated_returns_none(self):
        text = '[{"a": 1'
        assert FFScraperService._extract_balanced(text, 0, "[", "]") is None


# ---------------------------------------------------------------------------
# Backend configuration
# ---------------------------------------------------------------------------


class TestBackendSelection:
    def test_unknown_backend_raises_value_error(self):
        from forexfactory_mcp.models.time_period import TimePeriod

        service = FFScraperService(TimePeriod.THIS_WEEK)
        service.settings = Settings(SCRAPER_BACKEND="selenium")
        with pytest.raises(ValueError, match="SCRAPER_BACKEND"):
            asyncio.run(service._get_calendar(URL))

    def test_default_backend_is_camoufox(self):
        assert Settings().SCRAPER_BACKEND == "camoufox"