"""Unit tests for Cloudflare challenge detection, waiting, and response loading."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List, Optional
from unittest.mock import Mock, patch

from src.scrapers.freshchoice import (
    MyfoodlinkScraper,
    StoreBackoffError,
    StoreChallengeError,
    _has_cloudflare_challenge,
    _is_cloudflare_challenge_response,
)


CHALLENGE_HTML = (
    "<!doctype html><html><head><title>Just a moment...</title></head>"
    "<body><script>window._cf_chl_opt = {cType: 'managed'};</script>"
    "<script src='/cdn-cgi/challenge-platform/h/g/orchestrate/chl_page/v1'>"
    "</script></body></html>"
)
NORMAL_HTML = (
    "<!doctype html><html><head><title>FreshChoice Bakery</title></head>"
    "<body><div class='TalkerGrid__Item'><div class='talker' "
    "id='line_123'><span class='talker__title'>Bread</span>"
    "<span class='price__sell'>$4.50</span></div></div></body></html>"
)
NORMAL_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    "<urlset><url><loc>https://example.test/category/bakery</loc></url></urlset>"
)


class FakeResponse:
    def __init__(
        self,
        status: int,
        url: str,
        body: str = "",
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.status = status
        self.url = url
        self._body = body.encode("utf-8")
        self.headers = headers or {}

    def body(self) -> bytes:
        return self._body


class ChallengeFlow:
    """Small browser double whose content clears after a little fake time."""

    def __init__(
        self,
        *,
        auto_clear: bool = True,
        regular_403: bool = False,
        status: int = 403,
        keep_challenging: bool = False,
    ) -> None:
        self.auto_clear = auto_clear
        self.regular_403 = regular_403
        self.status = status
        self.keep_challenging = keep_challenging
        self.now = 0.0
        self.attempts = 0
        self.challenge_active = False

    def goto(self, page: "FakePage", url: str) -> FakeResponse:
        self.attempts += 1
        if self.regular_403:
            page.challenge_active = False
            return FakeResponse(
                403,
                url,
                "<html><body>Forbidden</body></html>",
                {"server": "cloudflare"},
            )
        if self.attempts == 1 or self.keep_challenging:
            self.challenge_active = True
            page.challenge_active = True
            return FakeResponse(
                self.status,
                url,
                CHALLENGE_HTML,
                {"server": "cloudflare", "cf-mitigated": "challenge"},
            )
        page.challenge_active = False
        if page.is_xml:
            return FakeResponse(200, url, NORMAL_XML, {"server": "cloudflare"})
        return FakeResponse(200, url, NORMAL_HTML, {"server": "cloudflare"})

    def advance(self, seconds: float) -> None:
        self.now += seconds
        if self.auto_clear and self.now >= 1.0:
            self.challenge_active = False


class FakePage:
    def __init__(self, flow: ChallengeFlow, *, is_xml: bool = False) -> None:
        self.flow = flow
        self.is_xml = is_xml
        self.frames: List[object] = []
        self.challenge_active = True
        self.closed = False

    def goto(self, url: str, **kwargs: object) -> FakeResponse:
        return self.flow.goto(self, url)

    def content(self) -> str:
        return CHALLENGE_HTML if self.challenge_active else NORMAL_HTML

    def title(self) -> str:
        return "Just a moment..." if self.challenge_active else "FreshChoice Bakery"

    def wait_for_timeout(self, milliseconds: int) -> None:
        if self.flow.challenge_active:
            self.flow.advance(milliseconds / 1000.0)
            if not self.flow.challenge_active:
                self.challenge_active = False

    def close(self) -> None:
        self.closed = True

    def locator(self, selector: str) -> object:
        raise AssertionError("locator should not be used when wait_for_products=False")


class FakeContext:
    def __init__(self, page: FakePage) -> None:
        self.page = page
        self.pages: List[FakePage] = []

    def new_page(self) -> FakePage:
        self.pages.append(self.page)
        return self.page

    def clear_cookies(self) -> None:
        raise AssertionError("clear_cookies would discard Cloudflare clearance cookies")


class CloudflareDetectorTests(unittest.TestCase):
    def test_managed_challenge_response_is_detected_by_header(self) -> None:
        self.assertTrue(
            _is_cloudflare_challenge_response(
                403, {"cf-mitigated": "challenge"}, ""
            )
        )

    def test_challenge_markup_is_detected_without_header(self) -> None:
        self.assertTrue(_has_cloudflare_challenge(CHALLENGE_HTML))
        self.assertTrue(_is_cloudflare_challenge_response(403, {}, CHALLENGE_HTML))
        self.assertFalse(_has_cloudflare_challenge(NORMAL_HTML))

    def test_regular_cloudflare_error_is_not_a_challenge(self) -> None:
        body = "<html><body>Forbidden</body></html>"
        self.assertFalse(_is_cloudflare_challenge_response(403, {}, body))


class CloudflareBypassTests(unittest.TestCase):
    def build_scraper(self, flow: ChallengeFlow, timeout: float = 5.0) -> MyfoodlinkScraper:
        return MyfoodlinkScraper(
            min_delay=0.0,
            max_delay=0.0,
            challenge_timeout=timeout,
            headless=True,
            sleep_fn=lambda _seconds: None,
            clock_fn=lambda: flow.now,
        )

    def test_managed_403_waits_then_uses_cleared_html(self) -> None:
        flow = ChallengeFlow()
        page = FakePage(flow)
        context = FakeContext(page)
        scraper = self.build_scraper(flow)

        status, body, final_url = scraper._fetch_url(
            "nelsoncity",
            "https://nelsoncity.store.freshchoice.co.nz/category/bakery",
            context,
            wait_for_products=False,
        )

        self.assertEqual(status, 200)
        self.assertEqual(body, NORMAL_HTML)
        self.assertEqual(final_url, "https://nelsoncity.store.freshchoice.co.nz/category/bakery")
        self.assertEqual(flow.attempts, 1)
        self.assertFalse(page.closed)

    def test_xml_reload_returns_raw_body_not_chrome_xml_viewer(self) -> None:
        flow = ChallengeFlow()
        page = FakePage(flow, is_xml=True)
        context = FakeContext(page)
        scraper = self.build_scraper(flow)

        status, body, _final_url = scraper._fetch_url(
            "nelsoncity",
            "https://nelsoncity.store.freshchoice.co.nz/sitemap.xml",
            context,
            is_xml=True,
        )

        self.assertEqual(status, 200)
        self.assertEqual(body, NORMAL_XML)
        self.assertIn("<urlset>", body)
        self.assertEqual(flow.attempts, 2)

    def test_unresolved_challenge_raises_challenge_error_without_backoff(self) -> None:
        flow = ChallengeFlow(auto_clear=False, keep_challenging=True)
        page = FakePage(flow)
        context = FakeContext(page)
        scraper = self.build_scraper(flow, timeout=2.0)

        with self.assertRaises(StoreChallengeError):
            scraper._fetch_url(
                "nelsoncity",
                "https://nelsoncity.store.freshchoice.co.nz/category/bakery",
                context,
                wait_for_products=False,
            )

        self.assertNotIn("nelsoncity", scraper._backed_off_stores)
        self.assertEqual(flow.attempts, 3)
        self.assertFalse(page.closed)

    def test_stalled_challenge_retries_with_a_fresh_request(self) -> None:
        flow = ChallengeFlow(auto_clear=False)
        page = FakePage(flow)
        context = FakeContext(page)
        scraper = self.build_scraper(flow, timeout=2.0)

        status, body, _final_url = scraper._fetch_url(
            "nelsoncity",
            "https://nelsoncity.store.freshchoice.co.nz/category/bakery",
            context,
            wait_for_products=False,
        )

        self.assertEqual(status, 200)
        self.assertEqual(body, NORMAL_HTML)
        self.assertEqual(flow.attempts, 2)

    def test_consecutive_fetches_reuse_one_browser_tab(self) -> None:
        flow = ChallengeFlow()
        page = FakePage(flow)
        context = FakeContext(page)
        scraper = self.build_scraper(flow)

        for _ in range(2):
            status, _body, _final_url = scraper._fetch_url(
                "nelsoncity",
                "https://nelsoncity.store.freshchoice.co.nz/category/bakery",
                context,
                wait_for_products=False,
            )
            self.assertEqual(status, 200)

        self.assertEqual(len(context.pages), 1)
        self.assertFalse(page.closed)

    def test_in_page_fetch_uses_existing_page_and_browser_headers(self) -> None:
        requests: List[tuple] = []

        class PageWithFetch(FakePage):
            url = "https://nelsoncity.store.freshchoice.co.nz/"

            def evaluate(self, script: str, argument: str) -> Dict[str, object]:
                requests.append((script, argument))
                return {
                    "ok": True,
                    "status": 200,
                    "url": argument,
                    "text": NORMAL_HTML,
                }

        flow = ChallengeFlow()
        page = PageWithFetch(flow)
        scraper = self.build_scraper(flow)
        url = "https://nelsoncity.store.freshchoice.co.nz/category/bakery"

        status, body, final_url = scraper._fetch_url(
            "nelsoncity",
            url,
            FakeContext(page),
            wait_for_products=False,
        )

        self.assertEqual(status, 200)
        self.assertEqual(body, NORMAL_HTML)
        self.assertEqual(final_url, url)
        self.assertEqual(flow.attempts, 0)
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0][1], url)
        self.assertIn('"Accept":', requests[0][0])
        self.assertIn('"Sec-Fetch-Mode": "navigate"', requests[0][0])

    def test_regular_403_still_triggers_store_level_backoff(self) -> None:
        flow = ChallengeFlow(regular_403=True)
        page = FakePage(flow)
        context = FakeContext(page)
        scraper = self.build_scraper(flow)

        with self.assertRaises(StoreBackoffError) as raised:
            scraper._fetch_url(
                "nelsoncity",
                "https://nelsoncity.store.freshchoice.co.nz/sitemap.xml",
                context,
                is_xml=True,
            )

        self.assertEqual(raised.exception.status_code, 403)
        self.assertEqual(scraper._backed_off_stores["nelsoncity"], 403)

    def test_visible_turnstile_checkbox_is_clicked(self) -> None:
        clicks: List[str] = []

        class Checkbox:
            @property
            def first(self) -> "Checkbox":
                return self

            def count(self) -> int:
                return 1

            def click(self, **kwargs: object) -> None:
                clicks.append("clicked")

        class TurnstileFrame:
            url = "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/foo"

            def locator(self, selector: str) -> Checkbox:
                return Checkbox()

        class PageWithTurnstile:
            frames = [TurnstileFrame()]

        flow = ChallengeFlow()
        scraper = self.build_scraper(flow)
        self.assertTrue(scraper._try_click_turnstile(PageWithTurnstile()))
        self.assertEqual(clicks, ["clicked"])


class BrowserTempDirectoryTests(unittest.TestCase):
    def test_browser_and_profile_use_configured_temp_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            parent = Mock()
            context = Mock()
            parent.chromium.launch_persistent_context.return_value = context
            runner = Mock()
            observed_temp: Dict[str, str] = {}

            def start() -> Mock:
                observed_temp.update(
                    {name: os.environ[name] for name in ("TEMP", "TMP", "TMPDIR")}
                )
                return parent

            runner.start.side_effect = start
            scraper = MyfoodlinkScraper(
                temp_dir=directory,
                min_delay=0.0,
                max_delay=0.0,
                sleep_fn=lambda _seconds: None,
            )
            old_environment = {
                name: os.environ.get(name) for name in ("TEMP", "TMP", "TMPDIR")
            }

            try:
                with patch("src.scrapers.freshchoice.sync_playwright", return_value=runner):
                    self.assertIs(scraper._ensure_context(), context)

                self.assertEqual(set(observed_temp.values()), {directory})
                profile_dir = Path(
                    parent.chromium.launch_persistent_context.call_args.kwargs[
                        "user_data_dir"
                    ]
                )
                self.assertEqual(profile_dir.parent.resolve(), Path(directory).resolve())
                self.assertEqual(
                    scraper._temporary_profile_dir.parent.resolve(),
                    Path(directory).resolve(),
                )
                self.assertEqual(
                    {name: os.environ.get(name) for name in old_environment},
                    old_environment,
                )
            finally:
                scraper.close()


if __name__ == "__main__":
    unittest.main()
