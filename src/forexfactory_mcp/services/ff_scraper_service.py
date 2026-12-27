import importlib
import json
import logging
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from forexfactory_mcp.models.time_period import TimePeriod
from forexfactory_mcp.services.scraper_errors import (
    CalendarDataMissingError,
    CalendarParseError,
    CloudflareChallengeError,
    ForexFactoryScraperError,
)
from forexfactory_mcp.settings import get_settings

logger = logging.getLogger(__name__)

# HTTP status codes that indicate a block (Cloudflare WAF / rate limiting)
# rather than a successful page load.
_BLOCKED_STATUSES = frozenset({403, 429, 503})

# Substrings (matched case-insensitively against the response HTML) that
# indicate an anti-bot / Cloudflare challenge page instead of the calendar.
# Kept deliberately specific to avoid false positives on the real page.
#
# NOTE: "cdn-cgi/challenge-platform" is intentionally NOT a marker. Cloudflare
# serves its background bot-detection script (JSD) from that path on every
# legitimate page, so matching it would flag real calendars as blocked. The
# markers below only appear on actual challenge/block pages. Markers are also
# only consulted when no calendar payload was found (see
# ``_process_calendar_response``), so incidental marker strings on an
# otherwise valid page can never mask real data.
_CHALLENGE_MARKERS: Tuple[str, ...] = (
    "just a moment",                 # Cloudflare JS challenge interstitial
    "challenges.cloudflare.com",     # Turnstile / challenge asset host
    "_cf_chl_opt",                   # challenge JS global
    "cf-chl-",                       # challenge element ids
    "cf-turnstile",                  # Turnstile widget
    "attention required",            # Cloudflare block error pages
    "cloudflare ray id",             # Cloudflare error page footer
)

# Matches a `days: [` / `"days": [` / `'days': [` key followed by an array
# literal, as embedded in the page's inline <script> payload.
_DAYS_KEY_RE = re.compile(r"""["']?days["']?\s*:\s*(?=\[)""")


def _load_camoufox_async_api():
    """
    Import the Camoufox async browser API under either package name.

    Upstream renamed Camoufox to Camoucat; the ``camoufox`` name remains a
    deprecated alias. Prefer the canonical ``camoucat`` package (no
    deprecation warning) and fall back to the legacy ``camoufox`` name for
    older installs.

    Returns
    -------
    type
        The async Camoufox/Camoucat browser class (``AsyncCamoufox``).

    Raises
    ------
    ImportError
        If neither package (or its async API) is installed.
    """
    last_error: Optional[ImportError] = None
    for package in ("camoucat", "camoufox"):
        try:
            module = importlib.import_module(f"{package}.async_api")
        except ImportError as e:
            last_error = e
            continue
        api = getattr(module, "AsyncCamoufox", None) or getattr(
            module, "AsyncCamoucat", None
        )
        if api is not None:
            return api
        last_error = ImportError(f"{package}.async_api exposes no browser API")
    raise last_error or ImportError("no Camoufox/Camoucat package installed")


class FFScraperService:
    """
    Service for scraping the ForexFactory calendar.

    This class is initialized with either:
      - A predefined TimePeriod (e.g. TODAY, NEXT_WEEK, THIS_MONTH), or
      - TimePeriod.CUSTOM with explicit start and end dates.

    Based on these parameters, the service builds the correct ForexFactory URL
    and fetches events by parsing the `window.calendarComponentStates` payload
    out of the returned HTML.

    Browser backend
    ---------------
    ForexFactory sits behind Cloudflare, which reliably serves headless
    Chromium an interstitial challenge instead of the calendar (issue #2).
    The default backend is therefore `camoufox` (a stealth Firefox build),
    which passes the challenge. `SCRAPER_BACKEND=playwright` selects the
    original headless Chromium path as an explicit fallback; both backends
    share the same challenge detection and HTML extraction, and both raise
    structured errors instead of silently returning an empty list.

    The Camoufox backend requires a one-time browser fetch:
    ``python -m camoufox fetch``.

    Attributes
    ----------
    settings : object
        Project settings including BASE_URL, scraper timeouts, and HTTP headers.
    time_period : TimePeriod
        Enum value specifying which calendar period to fetch.
    custom_start_date : Optional[str]
        Start date string (YYYY-MM-DD) if using TimePeriod.CUSTOM.
    custom_end_date : Optional[str]
        End date string (YYYY-MM-DD) if using TimePeriod.CUSTOM.
    url : str
        Fully resolved ForexFactory calendar URL for the requested range.
    """

    def __init__(
        self,
        time_period: TimePeriod,
        custom_start_date: Optional[str] = None,
        custom_end_date: Optional[str] = None,
    ):
        """
        Initialize the scraper service.

        Parameters
        ----------
        time_period : TimePeriod
            Predefined period or CUSTOM for explicit date range.
        custom_start_date : Optional[str], default=None
            Start date (YYYY-MM-DD) if using CUSTOM.
        custom_end_date : Optional[str], default=None
            End date (YYYY-MM-DD) if using CUSTOM.
        """
        self.settings = get_settings()
        self.time_period = time_period
        self.custom_start_date = custom_start_date
        self.custom_end_date = custom_end_date
        self.url = self._build_url()

    def _format_date(self, date_str: str) -> str:
        """
        Convert YYYY-MM-DD into ForexFactory URL format (e.g., 'Sep26.2025' → 'sep26.2025').

        Parameters
        ----------
        date_str : str
            Date in YYYY-MM-DD format.

        Returns
        -------
        str
            Date string formatted for ForexFactory URL.
        """
        date_obj = datetime.strptime(date_str, "%Y-%m-%d")
        return date_obj.strftime("%b%d.%Y").lower()

    def _build_url(self) -> str:
        """
        Construct the ForexFactory calendar URL based on the time period.

        - For CUSTOM: Builds `/calendar?range=start-end`.
        - For other periods: Uses TimePeriod.to_href() mapping.

        Returns
        -------
        str
            Fully constructed calendar URL.
        """
        base_url = self.settings.BASE_URL

        if (
            self.time_period == TimePeriod.CUSTOM
            and self.custom_start_date
            and self.custom_end_date
        ):
            start_date = self._format_date(self.custom_start_date)
            end_date = self._format_date(self.custom_end_date)
            href = f"{TimePeriod.to_href(self.time_period)}{start_date}-{end_date}"
        else:
            href = TimePeriod.to_href(self.time_period)

        return f"{base_url}{href}"

    async def get_events(self) -> List[Dict[str, Any]]:
        """
        Public entry point to fetch events.

        Returns
        -------
        List[Dict[str, Any]]
            A list of normalized ForexFactory events grouped by days.
            May be an empty list only when the calendar page loaded
            successfully and genuinely contains no events for the period.

        Raises
        ------
        CloudflareChallengeError
            The request was answered with an anti-bot challenge or a block
            status (403/429/503). Never reported as an empty event list.
        CalendarDataMissingError
            The page loaded but contained no calendar payload at all
            (structure change or soft block).
        CalendarParseError
            The calendar payload was found but could not be parsed.
        ForexFactoryScraperError
            Any other scrape failure (browser launch, network, timeout).
        """
        return await self._get_calendar(self.url)

    async def _get_calendar(self, url: str) -> List[Dict[str, Any]]:
        """
        Perform the actual scraping.

        Steps:
        - Launch the configured browser backend (Camoufox by default;
          headless Chromium is reliably challenged by the site's
          Cloudflare protection, which returns an interstitial instead
          of the calendar).
        - Navigate to the ForexFactory calendar URL and capture the HTML.
        - Detect anti-bot challenges and parse the embedded
          `window.calendarComponentStates` payload out of the HTML.
        - Return the extracted array of days/events, or raise a structured
          error. Failures are never silently converted to an empty list.

        Parameters
        ----------
        url : str
            The ForexFactory calendar URL to scrape.

        Returns
        -------
        List[Dict[str, Any]]
            Raw event data as extracted from the embedded calendar state.
        """
        logger.info(f"🌐 Scraping ForexFactory: {url}")

        backend = (self.settings.SCRAPER_BACKEND or "camoufox").strip().lower()
        if backend == "camoufox":
            html, status = await self._fetch_html_camoufox(url)
        elif backend == "playwright":
            html, status = await self._fetch_html_playwright(url)
        else:
            raise ValueError(
                f"Unknown SCRAPER_BACKEND '{self.settings.SCRAPER_BACKEND}'. "
                "Valid values: 'camoufox', 'playwright'."
            )

        days_array = self._process_calendar_response(url, html, status)
        logger.info(f"✅ Extracted {len(days_array)} days of events")
        return days_array

    # ------------------------------------------------------------------
    # Browser backends
    # ------------------------------------------------------------------

    async def _fetch_html_camoufox(self, url: str) -> Tuple[str, Optional[int]]:
        """
        Fetch the calendar HTML with the stealth Camoufox browser.

        Returns
        -------
        Tuple[str, Optional[int]]
            The page HTML and the navigation HTTP status (when available).
        """
        try:
            CamoufoxBrowser = _load_camoufox_async_api()
        except ImportError as e:
            raise ForexFactoryScraperError(
                "The 'camoufox' (or 'camoucat') package is not installed. "
                "Install the project dependencies (`uv sync` or "
                "`pip install -e .`) and fetch the browser once with "
                "`python -m camoufox fetch`, or set "
                "SCRAPER_BACKEND=playwright to use the Chromium fallback."
            ) from e

        # Camoufox starts more slowly than Chromium; enforce a sane floor.
        timeout_ms = max(
            self.settings.SCRAPER_TIMEOUT_MS, self.settings.SCRAPER_MIN_TIMEOUT_MS
        )
        logger.info(f"⏱ Using timeout {timeout_ms}ms (camoufox backend)")

        try:
            async with CamoufoxBrowser(headless=True) as browser:
                page = await browser.new_page()
                page.set_default_timeout(timeout_ms)
                page.set_default_navigation_timeout(timeout_ms)

                # Calendar data arrives after DOMContentLoaded, so wait for
                # the network to settle before reading the HTML.
                response = await page.goto(url, wait_until="networkidle")
                status = response.status if response is not None else None
                html = await page.content()
                return html, status
        except ForexFactoryScraperError:
            raise
        except Exception as e:
            raise ForexFactoryScraperError(
                f"Camoufox scrape failed for {url}: {e}. If the Camoufox "
                "browser has not been downloaded yet, run `python -m "
                "camoufox fetch`."
            ) from e

    async def _fetch_html_playwright(self, url: str) -> Tuple[str, Optional[int]]:
        """
        Fetch the calendar HTML with headless Chromium (explicit fallback).

        Kept for environments where Camoufox cannot run. Note that this
        backend is reliably served a Cloudflare challenge by the site;
        the shared challenge detection below turns that into an explicit
        error instead of a silent empty result.

        Returns
        -------
        Tuple[str, Optional[int]]
            The page HTML and the navigation HTTP status (when available).
        """
        try:
            from playwright.async_api import async_playwright
        except ImportError as e:
            raise ForexFactoryScraperError(
                "The 'playwright' package is not installed. Install the "
                "project dependencies (`uv sync` or `pip install -e .`)."
            ) from e

        timeout_ms = self.settings.SCRAPER_TIMEOUT_MS
        logger.info(f"⏱ Using timeout {timeout_ms}ms (playwright backend)")

        # Playwright session objects
        playwright = None
        browser = None
        context = None
        page = None

        try:
            # Start Playwright engine
            playwright = await async_playwright().start()
            browser = await playwright.chromium.launch(
                headless=True, args=["--no-sandbox"]
            )
            context = await browser.new_context()
            page = await context.new_page()

            # Apply timeouts
            page.set_default_timeout(timeout_ms)
            page.set_default_navigation_timeout(timeout_ms)

            # Apply extra headers and navigate
            await page.set_extra_http_headers(self.settings.extra_http_headers)
            response = await page.goto(url, wait_until="networkidle")
            status = response.status if response is not None else None
            html = await page.content()
            return html, status

        except Exception as e:
            raise ForexFactoryScraperError(
                f"Playwright scrape failed for {url}: {e}"
            ) from e

        finally:
            # Always close resources in reverse order
            for obj, close_fn in [
                (page, page.close if page else None),
                (context, context.close if context else None),
                (browser, browser.close if browser else None),
                (playwright, playwright.stop if playwright else None),
            ]:
                if close_fn:
                    try:
                        await close_fn()
                    except Exception:
                        pass

    # ------------------------------------------------------------------
    # Response processing (pure functions — unit-testable without a browser)
    # ------------------------------------------------------------------

    @classmethod
    def _process_calendar_response(
        cls, url: str, html: str, status: Optional[int]
    ) -> List[Dict[str, Any]]:
        """
        Turn a fetched page into the days array, or raise a structured error.

        This is the single choke point that guarantees a blocked scrape can
        never masquerade as an empty calendar. The checks are ordered so
        that real data always wins:

        1. Parseable `days` payload present → return it. A page that embeds
           the calendar payload IS the real calendar, even if incidental
           strings (e.g. Cloudflare's background JSD script URLs) appear in
           the HTML. An empty array is returned only when the real calendar
           genuinely has no events for the period.
        2. No payload + challenge markers present →
           :class:`CloudflareChallengeError`.
        3. No payload + `days` keys present but unparseable →
           :class:`CalendarParseError`.
        4. No payload + block status (403/429/503) →
           :class:`CloudflareChallengeError`.
        5. Otherwise → :class:`CalendarDataMissingError` (structure change
           or soft block; never a silent empty list).
        """
        candidates, parse_failures = cls._extract_days_candidates(html)
        if candidates:
            # Prefer the first non-empty candidate in document order; fall
            # back to the first candidate when all are empty (a legitimately
            # empty calendar still embeds the payload).
            for days in candidates:
                if days:
                    return days
            return candidates[0]

        # No usable calendar payload: classify the failure explicitly.
        markers = cls._detect_challenge(html)
        if markers:
            logger.warning(
                f"🛑 Anti-bot challenge detected for {url} "
                f"(status={status}, markers={markers})"
            )
            raise CloudflareChallengeError(
                url, status=status, markers=markers, snippet=html
            )

        if parse_failures:
            raise CalendarParseError(
                url,
                detail=(
                    f"{parse_failures} 'days' array(s) located but not "
                    "parseable as JSON"
                ),
                snippet=html,
            )

        if status in _BLOCKED_STATUSES:
            raise CloudflareChallengeError(
                url, status=status, markers=[], snippet=html
            )

        raise CalendarDataMissingError(url, status=status, snippet=html)

    @staticmethod
    def _detect_challenge(html: str) -> List[str]:
        """
        Return the list of anti-bot challenge markers found in ``html``.

        Parameters
        ----------
        html : str
            The fetched page HTML.

        Returns
        -------
        List[str]
            Markers that are present (case-insensitive); empty if the page
            shows no sign of a challenge.
        """
        haystack = html.lower()
        return [marker for marker in _CHALLENGE_MARKERS if marker in haystack]

    @classmethod
    def _extract_days_candidates(
        cls, html: str
    ) -> Tuple[List[List[Dict[str, Any]]], int]:
        """
        Extract every parseable ``days`` array embedded in the page HTML.

        ForexFactory embeds the calendar data as a JS object literal in an
        inline <script> tag. The ``days`` array value is valid JSON and can
        be parsed directly without executing the surrounding JS — which
        matters because a challenge page (or a Firefox/Camoufox context)
        may never define the JS global the old code evaluated.

        Returns
        -------
        Tuple[List[List[Dict[str, Any]]], int]
            A list of candidate days arrays in document order, plus the
            count of ``days`` keys whose balanced array could be located
            but failed JSON parsing.
        """
        # Scope the search to the calendar payload region when the known
        # global is present; otherwise fall back to scanning the whole
        # document (the site may have renamed or restructured it).
        region_start = html.find("calendarComponentStates")
        if region_start == -1:
            region_start = 0

        candidates: List[List[Dict[str, Any]]] = []
        parse_failures = 0

        for match in _DAYS_KEY_RE.finditer(html, region_start):
            array_start = match.end()  # position of '['
            raw_array = cls._extract_balanced(html, array_start, "[", "]")
            if raw_array is None:
                # Unterminated structure — not usable, keep scanning.
                continue
            try:
                parsed = json.loads(raw_array)
            except json.JSONDecodeError:
                parse_failures += 1
                continue
            if isinstance(parsed, list) and all(
                isinstance(item, dict) for item in parsed
            ):
                candidates.append(parsed)

        return candidates, parse_failures

    @staticmethod
    def _extract_balanced(
        text: str, start: int, open_char: str, close_char: str
    ) -> Optional[str]:
        """
        Extract a balanced open_char...close_char substring starting at ``start``.

        ``text[start]`` must be ``open_char``. String literals (double
        quotes) and escape sequences are tracked so brackets inside strings
        are ignored.

        Parameters
        ----------
        text : str
            The text to scan.
        start : int
            Index of the opening character.
        open_char : str
            The opening delimiter (e.g. '[').
        close_char : str
            The matching closing delimiter (e.g. ']').

        Returns
        -------
        Optional[str]
            The substring including both delimiters, or None if the
            structure is not closed before the end of the text.
        """
        depth = 0
        in_string = False
        escape = False

        for i in range(start, len(text)):
            c = text[i]

            if in_string:
                if escape:
                    escape = False
                elif c == "\\":
                    escape = True
                elif c == '"':
                    in_string = False
                continue

            if c == '"':
                in_string = True
            elif c == open_char:
                depth += 1
            elif c == close_char:
                depth -= 1
                if depth == 0:
                    return text[start : i + 1]

        return None