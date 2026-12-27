"""
scraper_errors.py

Structured exception types for the ForexFactory scraper.

Historically every scrape failure was swallowed and surfaced as an empty
event list, which made a Cloudflare challenge indistinguishable from a
legitimately empty calendar (see issue #2). These exceptions make the
failure modes explicit and diagnosable:

- :class:`ForexFactoryScraperError`
    Base class for all scraper failures. Catch this to handle any
    "the calendar could not be fetched" situation.
- :class:`CloudflareChallengeError`
    The response was an anti-bot / Cloudflare challenge (or a block
    status such as 403/503/429) instead of the calendar.
- :class:`CalendarDataMissingError`
    The page loaded and no challenge was detected, but the embedded
    ``window.calendarComponentStates`` calendar payload was absent.
    This means the page structure changed or a soft block occurred.
- :class:`CalendarParseError`
    The calendar payload was found but could not be parsed.

All of them carry diagnostics (URL, HTTP status, matched challenge
markers, HTML snippet) so callers and MCP clients can see *why* a call
failed instead of receiving a silent ``[]``.
"""

from __future__ import annotations

from typing import List, Optional

_SNIPPET_LIMIT = 300


class ForexFactoryScraperError(Exception):
    """Base class for all ForexFactory scraper failures."""


class CloudflareChallengeError(ForexFactoryScraperError):
    """
    Raised when the scraper receives an anti-bot challenge instead of the
    ForexFactory calendar.

    Attributes
    ----------
    url : str
        The URL that was requested.
    status : Optional[int]
        HTTP status of the navigation response, when available.
    markers : List[str]
        Anti-bot challenge markers detected in the response body.
    snippet : Optional[str]
        A short excerpt of the response body for diagnostics.
    """

    def __init__(
        self,
        url: str,
        *,
        status: Optional[int] = None,
        markers: Optional[List[str]] = None,
        snippet: Optional[str] = None,
    ):
        self.url = url
        self.status = status
        self.markers: List[str] = list(markers or [])
        self.snippet = (snippet or "")[:_SNIPPET_LIMIT]

        reasons: List[str] = []
        if self.status is not None:
            reasons.append(f"HTTP {self.status}")
        if self.markers:
            reasons.append("challenge markers: " + ", ".join(self.markers))
        if not reasons:
            reasons.append("anti-bot challenge detected")

        super().__init__(
            "ForexFactory returned an anti-bot challenge instead of the "
            f"calendar ({'; '.join(reasons)}). url={url}. "
            "The scraper will not return an empty event list for a blocked "
            "request; retry after a cooldown, or investigate the Cloudflare "
            "configuration for this client."
        )


class CalendarDataMissingError(ForexFactoryScraperError):
    """
    Raised when the page loaded without any detected challenge, but the
    embedded ``window.calendarComponentStates`` calendar payload is absent.

    This is distinct from a legitimately empty calendar: a real calendar
    page always embeds the payload (possibly with an empty ``days`` array).
    A missing payload means the page structure changed or a soft block
    occurred, and must not be reported as "no events".
    """

    def __init__(
        self,
        url: str,
        *,
        status: Optional[int] = None,
        snippet: Optional[str] = None,
    ):
        self.url = url
        self.status = status
        self.snippet = (snippet or "")[:_SNIPPET_LIMIT]

        status_part = f" (HTTP {self.status})" if self.status is not None else ""
        super().__init__(
            "ForexFactory page loaded but no calendar payload "
            "(window.calendarComponentStates) was found in the HTML"
            f"{status_part}. The page structure may have changed or the "
            f"request was soft-blocked. url={url}. Snippet: {self.snippet!r}"
        )


class CalendarParseError(ForexFactoryScraperError):
    """
    Raised when the calendar payload was located in the HTML but could not
    be extracted or parsed as JSON.
    """

    def __init__(
        self,
        url: str,
        *,
        detail: str = "",
        snippet: Optional[str] = None,
    ):
        self.url = url
        self.detail = detail
        self.snippet = (snippet or "")[:_SNIPPET_LIMIT]

        detail_part = f" ({detail})" if detail else ""
        super().__init__(
            "ForexFactory calendar payload was found but could not be "
            f"parsed{detail_part}. url={url}. Snippet: {self.snippet!r}"
        )