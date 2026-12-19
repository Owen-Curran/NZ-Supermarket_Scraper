"""Unit tests for signing in to unlock age-restricted storefront categories."""

from __future__ import annotations

import unittest
from typing import Any, List, Optional

from src.scrapers.freshchoice import MyfoodlinkScraper


class FakeLocator:
    def __init__(self, page: "SignInPage", selector: str) -> None:
        self.page = page
        self.selector = selector

    @property
    def first(self) -> "FakeLocator":
        return self

    def count(self) -> int:
        return self.page.count(self.selector)

    def fill(self, value: str) -> None:
        self.page.fill(self.selector, value)

    def click(self) -> None:
        self.page.click(self.selector)


class SignInPage:
    """Tiny form double: email -> password -> signed-in storefront."""

    def __init__(self, *, already_signed_in: bool = False) -> None:
        self.url = "https://example.test/signin"
        self.signed_in = already_signed_in
        self.stage = "email"
        self.email = ""
        self.password = ""
        self.values: List[str] = []
        self.actions: List[Any] = []
        self.wait_for_url_arg: Any = None

    def count(self, selector: str) -> int:
        if self.signed_in:
            return 0 if selector in ("#email", "input[type=password]") else 1
        if selector == "#email":
            return 1
        if selector == "input[type=password]":
            return int(self.stage == "password")
        return 1

    def fill(self, selector: str, value: str) -> None:
        self.actions.append(("fill", selector))
        if selector == "#email":
            self.email = value
        elif selector == "input[type=password]":
            self.password = value

    def click(self, selector: str) -> None:
        self.actions.append(("click", selector))
        if selector.startswith("#email-check-form"):
            self.stage = "password"
            self.url = "https://example.test/signin/check"
        elif selector == "#signin_button_password":
            self.signed_in = True
            self.url = "https://example.test/"

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector)

    def wait_for_selector(self, selector: str, timeout: int) -> None:
        self.actions.append(("wait_for_selector", selector))
        if self.count(selector) == 0:
            raise AssertionError(f"waiting for missing selector: {selector}")

    def wait_for_url(self, predicate: Any, timeout: int) -> None:
        self.wait_for_url_arg = predicate
        if not predicate(self.url):
            raise AssertionError(f"still on sign-in URL: {self.url}")


class FakeContext:
    def __init__(self) -> None:
        self.pages: List[SignInPage] = []


class SignInTests(unittest.TestCase):
    def build_scraper(
        self, email: str = "scraper@example.com", password: str = "secret"
    ) -> MyfoodlinkScraper:
        return MyfoodlinkScraper(
            min_delay=0,
            max_delay=0,
            headless=True,
            account_email=email,
            account_password=password,
            sleep_fn=lambda _seconds: None,
        )

    def test_signs_in_once_per_store_and_submits_email_then_password(self) -> None:
        scraper = self.build_scraper()
        context = FakeContext()
        page = SignInPage()
        loaded: List[str] = []

        def load(_page: Any, _slug: str, url: str, is_xml: bool) -> Any:
            loaded.append(url)
            return 200, "<html></html>", url, {}

        scraper._load_past_cloudflare = load  # type: ignore[method-assign]
        scraper._get_work_page = lambda _context: page  # type: ignore[method-assign]

        self.assertTrue(
            scraper._sign_in_for_store(context, "nelsoncity", "https://nelson.test")
        )
        self.assertEqual(loaded, ["https://nelson.test/signin"])
        self.assertEqual(page.email, "scraper@example.com")
        self.assertEqual(page.password, "secret")
        self.assertEqual(
            [action for action in page.actions if action[0] != "fill"],
            [
                ("click", "#email-check-form button[type=submit], #email-check-form input[type=submit]"),
                ("wait_for_selector", "input[type=password]"),
                ("click", "#signin_button_password"),
            ],
        )
        self.assertTrue(page.wait_for_url_arg("https://nelson.test/"))
        self.assertFalse(page.wait_for_url_arg("https://nelson.test/signin/check"))

        # The same store must not be signed in again; another store has its own session.
        self.assertTrue(
            scraper._sign_in_for_store(context, "nelsoncity", "https://nelson.test")
        )
        self.assertEqual(len(loaded), 1)
        self.assertTrue(
            scraper._sign_in_for_store(context, "queenstown", "https://queen.test")
        )
        self.assertEqual(len(loaded), 2)

    def test_skips_login_without_both_credentials(self) -> None:
        for email, password in (("", ""), ("scraper@example.com", "")):
            with self.subTest(email=email, password=password):
                scraper = self.build_scraper(email=email, password=password)
                scraper._get_work_page = lambda _context: self.fail(  # type: ignore[method-assign]
                    "browser must not be touched without both credentials"
                )
                self.assertFalse(
                    scraper._sign_in_for_store(
                        FakeContext(), "nelsoncity", "https://nelson.test"
                    )
                )

    def test_recognises_an_already_signed_in_session(self) -> None:
        scraper = self.build_scraper()
        page = SignInPage(already_signed_in=True)
        scraper._load_past_cloudflare = lambda *_args, **_kwargs: (  # type: ignore[method-assign]
            200,
            "<html></html>",
            "https://nelson.test/signin",
            {},
        )
        scraper._get_work_page = lambda _context: page  # type: ignore[method-assign]

        self.assertTrue(
            scraper._sign_in_for_store(
                FakeContext(), "nelsoncity", "https://nelson.test"
            )
        )
        self.assertEqual(page.actions, [])


if __name__ == "__main__":
    unittest.main()
