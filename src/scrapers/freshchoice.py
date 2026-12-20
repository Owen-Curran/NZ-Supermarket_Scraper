"""Patchright-based Myfoodlink sitemap & aisle scraper for FreshChoice stores."""

from __future__ import annotations

import json
import logging
import os
import random
import re
import shutil
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup, Tag
from patchright.sync_api import (
    BrowserContext,
    Error as PlaywrightError,
    Playwright,
    Response,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

from src.config import (
    BASE_DIR,
    CLOUDFLARE_CHALLENGE_TIMEOUT_SECONDS,
    MAX_REQUEST_DELAY_SECONDS,
    MIN_REQUEST_DELAY_SECONDS,
    REQUEST_TIMEOUT_SECONDS,
    SCRAPER_ACCOUNT_EMAIL,
    SCRAPER_ACCOUNT_PASSWORD,
    SCRAPER_BROWSER_CHANNEL,
    SCRAPER_HEADLESS,
    SCRAPER_PROXY_PASSWORD,
    SCRAPER_PROXY_SERVER,
    SCRAPER_PROXY_USERNAME,
    SCRAPER_TEMP_DIR,
    SCRAPER_USER_DATA_DIR,
    STORE_URL_TEMPLATE,
)

from src.scrapers.base import (
    BaseSupermarketScraper,
    StoreScrapeResult,
    build_search_tokens,
    merge_category_path,
    normalize_category_path,
    normalize_product,
    parse_price,
    stable_product_id,
)

logger = logging.getLogger(__name__)

_SUFFIX_DUP_RE = re.compile(r"^(.+)-\d+$")
_BACKOFF_STATUS_CODES = {403, 429}
_CHALLENGE_STATUS_CODES = {403, 429, 503}
_CHALLENGE_POLL_SECONDS = 0.5
_TURNSTILE_FIRST_CLICK_SECONDS = 3.0
_TURNSTILE_CLICK_INTERVAL_SECONDS = 5.0
_CHALLENGE_LOAD_ATTEMPTS = 3
_IN_PAGE_FETCH_JS = """
async (url) => {
  try {
    const response = await fetch(url, {
      credentials: "include",
      redirect: "follow",
      headers: {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-User": "?1",
        "Sec-Fetch-Site": "none",
      },
    });
    return {
      ok: true,
      status: response.status,
      url: response.url,
      text: await response.text(),
    };
  } catch (error) {
    return {ok: false, error: String(error)};
  }
}
"""

_CORE_FOOD_DEPARTMENTS = frozenset(
    {
        "bakery",
        "fruit-vegetables",
        "meat",
        "seafood",
        "dairy-eggs",
        "groceries",
        "frozen-foods",
        "snacks",
        "snacks-1",
        "drinks",
        "drinks-1",
        "pantry",
    }
)
_PREFER_SUFFIXED_SLUGS = frozenset({"drinks", "snacks", "cheese"})

_TOP_LEVEL_DEPARTMENT_SLUGS = (
    "bakery",
    "fruit-vegetables",
    "meat",
    "deli",
    "deli-kitchen",
    "seafood",
    "dairy-eggs",
    "groceries",
    "frozen-foods",
    "snacks-1",
    "snacks",
    "drinks-1",
    "drinks",
    "pantry",
    "pet",
    "household",
    "health-beauty",
    "baby",
)
_TOP_LEVEL_DEPT_RANK = {slug: idx for idx, slug in enumerate(_TOP_LEVEL_DEPARTMENT_SLUGS)}

_STAPLE_CATEGORY_SLUGS = (
    "milk",
    "cheese-1",
    "cheese",
    "yoghurt",
    "butter-margarine",
    "bread",
    "eggs",
    "pasta-rice",
    "canned-goods",
    "cereals",
    "chilled-juice-drinks",
    "water",
    "butter",
    "pasta",
    "rice",
    "canned-soup",
    "canned-dried-vegetables",
    "canned-fruit",
    "canned-fish-chicken",
)
_STAPLE_CATEGORY_RANK = {slug: idx for idx, slug in enumerate(_STAPLE_CATEGORY_SLUGS)}

_R18_AGE_GATE_MARKERS = (
    "to view alcohol products",
    "tell us your date of birth",
    "set my date of birth",
    "you must be 18",
    "age verification",
)
_CHALLENGE_MARKERS = (
    "cf-turnstile",
    "challenge-platform",
    "verify you are human",
    "g-recaptcha",
    "hcaptcha",
)
_CLOUDFLARE_CHALLENGE_MARKERS = (
    "just a moment...",
    "window._cf_chl_opt",
    "enable javascript and cookies to continue",
    "cf-browser-verification",
    "attention required! | cloudflare",
    "challenge-running",
    "challenge-stage",
    "checking your browser",
    "/cdn-cgi/challenge-platform/h/",
)


class StoreBackoffError(RuntimeError):
    """Raised when a store responds with HTTP 403 or 429 requiring immediate backoff."""

    def __init__(
        self,
        store_slug: str,
        status_code: int,
        url: str,
    ) -> None:
        self.store_slug = store_slug
        self.status_code = status_code
        self.url = url
        super().__init__(f"Store '{store_slug}' returned HTTP {status_code} for {url}")


class StoreChallengeError(RuntimeError):
    """Raised when a page presents an anti-bot/CAPTCHA gate."""

    def __init__(self, store_slug: str, url: str) -> None:
        self.store_slug = store_slug
        self.url = url
        super().__init__(
            f"Store '{store_slug}' returned an anti-bot/CAPTCHA challenge at {url}"
        )


def _extract_line_id_from_tag(card: Tag) -> Optional[str]:
    """Extract `id` from Myfoodlink line attributes or card `id="line_<id>"`."""
    candidates: List[Tag] = [card]
    if isinstance(card.parent, Tag):
        candidates.append(card.parent)
    candidates.extend(
        card.select("[data-line-content], [data-line-list], [data-line-control]")
    )

    for attr in ("data-line-content", "data-line-list", "data-line-control"):
        for node in candidates:
            raw_attr = node.get(attr)
            if not raw_attr:
                continue
            try:
                payload = json.loads(str(raw_attr))
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict):
                continue
            raw_id = payload.get("id")
            if raw_id is None and isinstance(payload.get("quantity"), dict):
                raw_id = payload["quantity"].get("id")
            if raw_id is not None and str(raw_id).strip():
                return str(raw_id).strip()

    dom_id = card.get("id")
    if dom_id:
        dom_id_str = str(dom_id).strip()
        if dom_id_str.startswith("line_") and len(dom_id_str) > 5:
            return dom_id_str[5:]
        if dom_id_str:
            return dom_id_str
    return None


def _first_text(node: Tag, selectors: Sequence[str]) -> str:
    """Return text (or title attribute) from the first matching selector."""
    for selector in selectors:
        found = node.select_one(selector)
        if not found:
            continue
        if selector == "a[title]" and found.get("title"):
            title_attr = " ".join(str(found["title"]).split()).strip()
            if title_attr:
                return title_attr
        text = found.get_text(" ", strip=True)
        if text:
            return " ".join(text.split()).strip()
    return ""


def _extract_sell_price(node: Tag, selectors: Sequence[str]) -> Optional[float]:
    """Extract sell price while ignoring Price__SellUnit elements."""
    for selector in selectors:
        for el in node.select(selector):
            classes = " ".join(el.get("class") or [])
            if "SellUnit" in classes or "UnitPricing" in classes:
                continue
            parsed = parse_price(el.get_text(" ", strip=True))
            if parsed is not None:
                return parsed
    return None


def _extract_image_url(node: Tag, selectors: Sequence[str], base_url: str) -> str:
    """Extract an absolute product image URL from `src` or `data-src`."""
    for selector in selectors:
        img = node.select_one(selector)
        if not img:
            continue
        for attr in ("src", "data-src"):
            val = img.get(attr)
            if not val:
                continue
            cleaned = str(val).strip()
            if cleaned and not cleaned.startswith("data:"):
                return urljoin(base_url, cleaned) if base_url else cleaned
    return ""


def _json_ld_nodes(value: Any) -> List[Mapping[str, Any]]:
    """Flatten JSON-LD data, including ``@graph`` containers, into objects."""
    if isinstance(value, list):
        nodes: List[Mapping[str, Any]] = []
        for entry in value:
            nodes.extend(_json_ld_nodes(entry))
        return nodes
    if not isinstance(value, Mapping):
        return []
    nodes = [value]
    graph = value.get("@graph")
    if isinstance(graph, (list, Mapping)):
        nodes.extend(_json_ld_nodes(graph))
    return nodes


def _strip_breadcrumb_prefixes(names: Sequence[str]) -> List[str]:
    """Drop store/home/all-products breadcrumb entries, keeping category names."""
    cleaned = [" ".join(str(name or "").split()).strip() for name in names]
    cleaned = [name for name in cleaned if name]
    for index, name in enumerate(cleaned):
        if name.casefold() in {"all products", "browse"}:
            cleaned = cleaned[index + 1 :]
    return [
        name
        for name in cleaned
        if name.casefold() not in {"all products", "browse", "home"}
        and not re.fullmatch(r"home\s*[-–—|].*", name.casefold())
    ]


def extract_category_path_from_html(html_body: str) -> List[str]:
    """Read the category breadcrumb trail from a Myfoodlink aisle page.

    The page includes a schema.org ``BreadcrumbList`` such as
    ``Home -> All Products -> Dairy & Eggs -> Eggs``. Only the category part is
    returned, in root-to-leaf order.
    """
    soup = BeautifulSoup(html_body, "html.parser")
    return _extract_category_path_from_soup(soup)


def _extract_category_path_from_soup(soup: BeautifulSoup) -> List[str]:
    json_ld_categories: List[List[str]] = []
    json_ld_generic: List[List[str]] = []
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = script.string if script.string is not None else script.get_text()
        try:
            data = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            continue
        for node in _json_ld_nodes(data):
            raw_type = node.get("@type")
            types = raw_type if isinstance(raw_type, list) else [raw_type]
            if not any(str(value).casefold() == "breadcrumblist" for value in types):
                continue
            raw_elements = node.get("itemListElement")
            if not isinstance(raw_elements, list):
                continue

            entries: List[Tuple[int, str, str]] = []
            for index, element in enumerate(raw_elements):
                if not isinstance(element, Mapping):
                    continue
                try:
                    position = int(element.get("position", index))
                except (TypeError, ValueError):
                    position = index
                item = element.get("item")
                name = ""
                url = ""
                if isinstance(item, Mapping):
                    name = " ".join(str(item.get("name") or "").split()).strip()
                    url = str(item.get("@id") or item.get("url") or "")
                elif isinstance(item, str):
                    item_text = item.strip()
                    if urlparse(item_text).scheme or item_text.startswith("/"):
                        url = item_text
                    else:
                        name = " ".join(item_text.split())
                if not name:
                    name = " ".join(str(element.get("name") or "").split()).strip()
                if not url:
                    url = str(element.get("url") or element.get("@id") or "")
                if name:
                    entries.append((position, name, url))

            entries.sort(key=lambda entry: entry[0])
            names = [name for _position, name, _url in entries]
            if not names:
                continue
            category_names = [
                name
                for _position, name, url in entries
                if "/category/" in urlparse(url).path.lower()
                or "/aisles/" in urlparse(url).path.lower()
            ]
            if category_names:
                json_ld_categories.append(category_names)
            else:
                generic = _strip_breadcrumb_prefixes(names)
                if generic:
                    json_ld_generic.append(generic)

    if json_ld_categories:
        return json_ld_categories[0]
    if json_ld_generic:
        return json_ld_generic[0]

    # Fallback for pages without JSON-LD: the visible Myfoodlink breadcrumb.
    for selector in (
        ".Breadcrumb__List .Breadcrumb__Item",
        ".Breadcrumb__Item",
        "nav[aria-label*='breadcrumb' i] li",
        "nav[aria-label*='Breadcrumb'] li",
    ):
        elements = soup.select(selector)
        if not elements:
            continue
        entries: List[Tuple[str, str]] = []
        for element in elements:
            name = " ".join(element.get_text(" ", strip=True).split()).strip()
            if not name:
                continue
            link = element.find("a", href=True)
            href = str(link.get("href") or "") if link else ""
            entries.append((name, urlparse(href).path.lower()))
        category_names = [
            name
            for name, path in entries
            if "/category/" in path or "/aisles/" in path
        ]
        if category_names:
            return category_names
        names = _strip_breadcrumb_prefixes([name for name, _path in entries])
        if names:
            return names
    return []


def _is_permitted_aisle_url(url: str) -> bool:
    """Return True if a sitemap URL is a robots-permitted `/aisles/` or `/category/` listing."""
    parsed = urlparse(url)
    path_lower = parsed.path.lower()
    if "/aisles/" not in path_lower and "/category/" not in path_lower:
        return False
    if "/search" in path_lower or parsed.query:
        return False
    return True


def _path_segments(url: str) -> Tuple[str, ...]:
    """Extract normalized lowercase path segments from a URL."""
    path = urlparse(url).path.strip("/")
    if not path:
        return ()
    return tuple(seg.lower() for seg in path.split("/") if seg)


def prune_overlapping_category_urls(urls: Sequence[str]) -> List[str]:
    """Prune redundant categories, retain core food subcategories, and prioritize staples."""
    deduped: List[Tuple[int, str, Tuple[str, ...]]] = []
    seen_paths: set[Tuple[str, ...]] = set()
    for idx, url in enumerate(urls):
        segs = _path_segments(url)
        if not segs or segs in seen_paths:
            continue
        seen_paths.add(segs)
        deduped.append((idx, url, segs))

    # Prefer `<slug>-1` over `<slug>` for configured slugs (e.g. drinks-1 over drinks),
    # and drop other `-N` suffix duplicates when the base slug already exists.
    filtered: List[Tuple[int, str, Tuple[str, ...]]] = []
    for idx, url, segs in deduped:
        leaf = segs[-1]
        if leaf in _PREFER_SUFFIXED_SLUGS and (*segs[:-1], f"{leaf}-1") in seen_paths:
            continue
        match = _SUFFIX_DUP_RE.match(leaf)
        if match:
            base = match.group(1)
            if base not in _PREFER_SUFFIXED_SLUGS and (*segs[:-1], base) in seen_paths:
                continue
        filtered.append((idx, url, segs))

    # Drop nested `/category/<parent>/<child>` URLs unless `<parent>` is a core food department.
    kept_prefixes: set[Tuple[str, ...]] = set()
    non_nested: List[Tuple[int, str, Tuple[str, ...]]] = []
    for idx, url, segs in sorted(filtered, key=lambda item: (len(item[2]), item[0])):
        parent_slug = segs[1] if len(segs) >= 2 else ""
        has_kept_parent = any(segs[:k] in kept_prefixes for k in range(2, len(segs)))
        if has_kept_parent and parent_slug not in _CORE_FOOD_DEPARTMENTS:
            continue
        kept_prefixes.add(segs)
        non_nested.append((idx, url, segs))

    def _priority_key(entry: Tuple[int, str, Tuple[str, ...]]) -> Tuple[int, int, int, int]:
        idx, _url, segs = entry
        parent_slug = segs[1] if len(segs) >= 2 else ""
        leaf = segs[-1] if segs else ""

        if len(segs) == 2 and parent_slug in _TOP_LEVEL_DEPT_RANK:
            return (0, _TOP_LEVEL_DEPT_RANK[parent_slug], len(segs), idx)
        if len(segs) == 2 and leaf in _STAPLE_CATEGORY_RANK:
            return (1, _STAPLE_CATEGORY_RANK[leaf], len(segs), idx)
        if len(segs) > 2 and parent_slug in _CORE_FOOD_DEPARTMENTS:
            return (2, _TOP_LEVEL_DEPT_RANK.get(parent_slug, 999), len(segs), idx)
        return (3, 999, len(segs), idx)

    return [url for _idx, url, _segs in sorted(non_nested, key=_priority_key)]


def parse_aisle_urls_from_sitemap(xml_body: str) -> Tuple[List[str], List[str]]:
    """Parse permitted `/aisles/` or `/category/` URLs and nested sitemaps from XML."""
    aisle_urls: List[str] = []
    sub_sitemaps: List[str] = []
    seen_aisles: set[str] = set()
    seen_sitemaps: set[str] = set()

    try:
        root = ET.fromstring(xml_body)
        for elem in root.iter():
            local_name = elem.tag.rsplit("}", 1)[-1].lower()
            if local_name == "sitemap":
                for child in elem:
                    if child.tag.rsplit("}", 1)[-1].lower() == "loc" and child.text:
                        url = child.text.strip()
                        if url and url not in seen_sitemaps:
                            seen_sitemaps.add(url)
                            sub_sitemaps.append(url)
            elif local_name == "url":
                for child in elem:
                    if child.tag.rsplit("}", 1)[-1].lower() == "loc" and child.text:
                        url = child.text.strip()
                        if url and _is_permitted_aisle_url(url) and url not in seen_aisles:
                            seen_aisles.add(url)
                            aisle_urls.append(url)
        return prune_overlapping_category_urls(aisle_urls), sub_sitemaps
    except ET.ParseError:
        soup = BeautifulSoup(xml_body, "html.parser")
        for sitemap_tag in soup.find_all("sitemap"):
            loc = sitemap_tag.find("loc")
            if loc:
                url = loc.get_text(strip=True)
                if url and url not in seen_sitemaps:
                    seen_sitemaps.add(url)
                    sub_sitemaps.append(url)

        for loc in soup.find_all("loc"):
            if loc.parent and loc.parent.name == "sitemap":
                continue
            url = loc.get_text(strip=True)
            if url and _is_permitted_aisle_url(url) and url not in seen_aisles:
                seen_aisles.add(url)
                aisle_urls.append(url)
        return prune_overlapping_category_urls(aisle_urls), sub_sitemaps


def parse_products_from_html(
    html_body: str,
    store_slug: str,
    base_url: str,
    category_path: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    """Parse Myfoodlink `.TalkerGrid__Item .talker` cards (with `.ProductDetail` fallback)."""
    soup = BeautifulSoup(html_body, "html.parser")
    results: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()
    if category_path is None:
        page_category_path = _extract_category_path_from_soup(soup)
    else:
        page_category_path = normalize_category_path(category_path)

    talker_cards = soup.select(".TalkerGrid__Item .talker")
    for card in talker_cards:
        title = _first_text(card, [".talker__title", ".talker__name", "a[title]"])
        price = _extract_sell_price(
            card, [".price__sell", "[class*='Price__Sell']", "[class*='price__sell']"]
        )
        unit_text = _first_text(
            card, [".price__units", "[class*='Price__SellUnit']", "[class*='price__units']"]
        )
        unit_price_text = _first_text(
            card,
            [
                ".talker__prices__comparison--UnitPrice",
                ".talker__prices__comparison",
                "[class*='Price__UnitPricing']",
                "[class*='UnitPrice']",
            ],
        )
        image_url = _extract_image_url(card, [".talker__imagery img"], base_url)
        line_id = _extract_line_id_from_tag(card)

        normalized = normalize_product(
            store_slug=store_slug,
            title=title,
            price=price,
            line_id=line_id,
            unit_text=unit_text,
            unit_price_text=unit_price_text,
            image_url=image_url,
            base_url=base_url,
            category_path=page_category_path,
        )
        if normalized and normalized["id"] not in seen_ids:
            seen_ids.add(normalized["id"])
            results.append(normalized)

    if results:
        return results

    # Fallback for single-product detail pages.
    for detail in soup.select(".ProductDetail"):
        title = _first_text(detail, ["h1.ProductDetail__Title", ".ProductDetail__Title"])
        price = _extract_sell_price(
            detail, [".ProductDetail__Price__Sell", "[class*='Price__Sell']"]
        )
        unit_text = _first_text(
            detail, [".ProductDetail__Price__SellUnit", "[class*='Price__SellUnit']"]
        )
        unit_price_text = _first_text(
            detail,
            [".ProductDetail__Price__UnitPricing", "[class*='Price__UnitPricing']"],
        )
        image_url = _extract_image_url(
            detail, [".ProductDetail__Imagery img"], base_url
        )
        line_id = _extract_line_id_from_tag(detail)

        normalized = normalize_product(
            store_slug=store_slug,
            title=title,
            price=price,
            line_id=line_id,
            unit_text=unit_text,
            unit_price_text=unit_price_text,
            image_url=image_url,
            base_url=base_url,
            category_path=page_category_path,
        )
        if normalized and normalized["id"] not in seen_ids:
            seen_ids.add(normalized["id"])
            results.append(normalized)

    return results


def _has_challenge_gate(body: str) -> bool:
    """Detect common anti-bot/CAPTCHA gates.

    Kept as the broad detector used by older callers. Cloudflare-specific
    handling uses :func:`_has_cloudflare_challenge` so an ordinary page that
    embeds a CAPTCHA widget is not mistaken for a full-page challenge.
    """
    lowered = body.lower()
    return any(marker in lowered for marker in _CHALLENGE_MARKERS)


def _has_cloudflare_challenge(body: str) -> bool:
    """Return True when the document looks like a Cloudflare interstitial."""
    lowered = body.lower()
    return any(marker in lowered for marker in _CLOUDFLARE_CHALLENGE_MARKERS)


def _is_cloudflare_challenge_response(
    status: int,
    headers: Optional[Dict[str, str]],
    body: str = "",
) -> bool:
    """Identify a Cloudflare challenge response, including managed 403s."""
    header_map = {str(key).lower(): str(value) for key, value in (headers or {}).items()}
    if header_map.get("cf-mitigated", "").strip().lower() == "challenge":
        return True
    if _has_cloudflare_challenge(body):
        return True
    return status in _CHALLENGE_STATUS_CODES and "cloudflare" in header_map.get(
        "server", ""
    ).lower() and not body


def _has_r18_age_gate(body: str) -> bool:
    """Detect alcohol R18 date-of-birth gates (e.g. /category/beer-wine-cider)."""
    lowered = body.lower()
    return any(marker in lowered for marker in _R18_AGE_GATE_MARKERS)


class MyfoodlinkScraper(BaseSupermarketScraper):
    """Polite Patchright crawler for FreshChoice Myfoodlink sitemaps and `/aisles/` pages.

    A real Chrome profile is kept for the whole run so Cloudflare clearance
    cookies survive between requests. The browser is intentionally headed by
    default because Cloudflare's managed challenge detects stock headless
    Chromium; on display-less Linux hosts run the CLI under ``xvfb-run``.
    """

    chain = "freshchoice"

    def __init__(
        self,
        *,
        min_delay: float = MIN_REQUEST_DELAY_SECONDS,
        max_delay: float = MAX_REQUEST_DELAY_SECONDS,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
        challenge_timeout: float = CLOUDFLARE_CHALLENGE_TIMEOUT_SECONDS,
        headless: bool = SCRAPER_HEADLESS,
        browser_channel: str = SCRAPER_BROWSER_CHANNEL,
        user_data_dir: str = SCRAPER_USER_DATA_DIR,
        temp_dir: str = SCRAPER_TEMP_DIR,
        proxy_server: str = SCRAPER_PROXY_SERVER,
        proxy_username: str = SCRAPER_PROXY_USERNAME,
        proxy_password: str = SCRAPER_PROXY_PASSWORD,
        account_email: str = SCRAPER_ACCOUNT_EMAIL,
        account_password: str = SCRAPER_ACCOUNT_PASSWORD,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
        fetch_fn: Optional[Callable[[str, str, bool], Tuple[int, str, str]]] = None,
    ) -> None:
        self.min_delay = min_delay
        self.max_delay = max(min_delay, max_delay)
        self.timeout = timeout
        self.challenge_timeout = max(0.0, challenge_timeout)
        self.headless = headless
        self.browser_channel = browser_channel
        self.user_data_dir = user_data_dir
        self.temp_dir = temp_dir
        self.proxy_server = proxy_server
        self.proxy_username = proxy_username
        self.proxy_password = proxy_password
        self.account_email = account_email.strip()
        self.account_password = account_password
        self._sleep = sleep_fn
        self._clock = clock_fn
        self._fetch_fn = fetch_fn
        self._has_requested = False
        self._backed_off_stores: Dict[str, int] = {}

        self._playwright: Optional[Playwright] = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Any] = None
        self._temporary_profile_dir: Optional[Path] = None
        self._challenge_diag_seq = 0
        self._in_page_fetch_notified = False
        self._signed_in_stores: set[str] = set()

    def __enter__(self) -> "MyfoodlinkScraper":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        """Close the browser context, driver, and any temporary Chrome profile."""
        if self._context is not None:
            try:
                self._context.close()
            finally:
                self._context = None
                self._page = None
        if self._playwright is not None:
            try:
                self._playwright.stop()
            finally:
                self._playwright = None
        if self._temporary_profile_dir is not None:
            shutil.rmtree(self._temporary_profile_dir, ignore_errors=True)
            self._temporary_profile_dir = None

    def _launch_context(self, profile_dir: Path) -> BrowserContext:
        assert self._playwright is not None
        options: Dict[str, Any] = {
            "user_data_dir": str(profile_dir),
            "headless": self.headless,
            "locale": "en-NZ",
            "timezone_id": "Pacific/Auckland",
            # Let Chrome use the real window size and its native fingerprint.
            "no_viewport": True,
        }
        if self.proxy_server:
            proxy: Dict[str, str] = {"server": self.proxy_server}
            if self.proxy_username:
                proxy["username"] = self.proxy_username
            if self.proxy_password:
                proxy["password"] = self.proxy_password
            options["proxy"] = proxy

        channel = (self.browser_channel or "").strip()
        if channel:
            try:
                return self._playwright.chromium.launch_persistent_context(
                    channel=channel,
                    **options,
                )
            except PlaywrightError as exc:
                logger.warning(
                    "Could not launch browser channel %r (%s); trying bundled Chromium.",
                    channel,
                    exc,
                )
        return self._playwright.chromium.launch_persistent_context(**options)

    def _prepare_profile_dir(self) -> Path:
        if self.user_data_dir:
            profile_dir = Path(self.user_data_dir).expanduser()
            if not profile_dir.is_absolute():
                profile_dir = BASE_DIR / profile_dir
            profile_dir.mkdir(parents=True, exist_ok=True)
            return profile_dir

        profile_dir = Path(
            tempfile.mkdtemp(prefix="freshchoice-browser-", dir=self._prepare_temp_dir())
        )
        self._temporary_profile_dir = profile_dir
        return profile_dir

    def _prepare_temp_dir(self) -> Path:
        """Create the project-local directory used for browser temporary files."""
        temp_dir = Path(self.temp_dir).expanduser()
        if not temp_dir.is_absolute():
            temp_dir = BASE_DIR / temp_dir
        temp_dir.mkdir(parents=True, exist_ok=True)
        return temp_dir

    def _ensure_context(self) -> BrowserContext:
        if self._context is not None:
            return self._context

        profile_dir = self._prepare_profile_dir()
        temp_dir = self._prepare_temp_dir()
        original_temp_env = {
            name: os.environ.get(name) for name in ("TEMP", "TMP", "TMPDIR")
        }
        # Patchright's driver inherits TEMP/TMP when it starts. Keep its own
        # browser artifacts out of Windows' user temp directory, which can reject
        # Python/Node directory creation even when PowerShell can write there.
        for name in original_temp_env:
            os.environ[name] = str(temp_dir)
        try:
            self._playwright = sync_playwright().start()
            self._context = self._launch_context(profile_dir)
            self._page = None
            self._context.set_default_timeout(int(self.timeout * 1000))
        except Exception:
            self.close()
            raise
        finally:
            for name, value in original_temp_env.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        return self._context

    def _new_context(self) -> BrowserContext:
        """Return the one persistent browser context shared by the whole run."""
        return self._ensure_context()

    def _get_work_page(self, context: BrowserContext) -> Any:
        """Reuse one tab so Cloudflare sees the same normal browsing session."""
        if self._page is not None:
            is_closed = getattr(self._page, "is_closed", None)
            if is_closed is None or not is_closed():
                return self._page

        pages = getattr(context, "pages", [])
        self._page = pages[0] if pages else context.new_page()
        return self._page

    def _sign_in_for_store(
        self,
        context: BrowserContext,
        store_slug: str,
        base_url: str,
    ) -> bool:
        """Sign in once per store so age-restricted categories show products.

        FreshChoice stores the date of birth on the customer account and scopes
        the login session to each store subdomain. If account credentials are
        not configured, or sign-in fails, normal scraping continues and the
        existing R18 gate check still skips those categories.
        """
        if not self.account_email or not self.account_password:
            return False
        if store_slug in self._signed_in_stores:
            return True

        page = self._get_work_page(context)
        try:
            self._load_past_cloudflare(
                page,
                store_slug,
                f"{base_url}/signin",
                is_xml=False,
            )
        except (PlaywrightError, RuntimeError) as exc:
            logger.warning(
                "[%s] Could not load the account sign-in page: %s",
                store_slug,
                exc,
            )
            return False

        try:
            email_field = page.locator("#email")
            if email_field.count() == 0:
                # A remembered session can skip the sign-in form. The R18 pages
                # will still pass through the normal gate check if this is not
                # actually a signed-in session.
                self._signed_in_stores.add(store_slug)
                logger.info("[%s] Account session is already signed in.", store_slug)
                return True

            email_field.fill(self.account_email)
            page.locator(
                "#email-check-form button[type=submit], "
                "#email-check-form input[type=submit]"
            ).first.click()
            page.wait_for_selector(
                "input[type=password]", timeout=int(self.timeout * 1000)
            )
            page.locator("input[type=password]").first.fill(self.account_password)
            page.locator("#signin_button_password").click()
            page.wait_for_url(
                lambda current: not urlparse(current).path.startswith("/signin"),
                timeout=int(self.timeout * 1000),
            )
        except PlaywrightTimeoutError as exc:
            logger.warning(
                "[%s] Account sign-in timed out; R18 categories may remain gated: %s",
                store_slug,
                exc,
            )
            return False
        except PlaywrightError as exc:
            logger.warning(
                "[%s] Account sign-in failed; R18 categories may remain gated: %s",
                store_slug,
                exc,
            )
            return False

        self._signed_in_stores.add(store_slug)
        logger.info(
            "[%s] Signed in to access age-restricted categories.", store_slug
        )
        return True

    def _polite_delay(self) -> None:
        """Sleep a randomized polite interval between consecutive requests."""
        if self._has_requested and self.max_delay > 0:
            delay = random.uniform(self.min_delay, self.max_delay)
            logger.debug("Sleeping %.2fs before next page fetch.", delay)
            self._sleep(delay)
        self._has_requested = True

    @staticmethod
    def store_base_url(store_slug: str) -> str:
        """Build the HTTPS storefront origin for a FreshChoice branch slug."""
        return STORE_URL_TEMPLATE.format(store_slug=store_slug)

    def _try_click_turnstile(self, page: Any) -> bool:
        """Click a visible Turnstile checkbox when Cloudflare shows one."""
        for frame in page.frames:
            if "challenges.cloudflare.com" not in (frame.url or ""):
                continue
            for selector in (
                'input[type="checkbox"]',
                '[role="checkbox"]',
                "label",
            ):
                try:
                    locator = frame.locator(selector)
                    if locator.count() == 0:
                        continue
                    locator.first.click(timeout=1500, no_wait_after=True)
                    logger.debug("Clicked a Cloudflare Turnstile control.")
                    return True
                except PlaywrightError:
                    continue

        # Fallback for a widget rendered in a closed shadow root: click near
        # the left side of the iframe where Turnstile places its checkbox.
        try:
            iframe = page.locator(
                'iframe[src*="challenges.cloudflare.com"]'
            ).first
            if iframe.count():
                box = iframe.bounding_box()
                if box and box.get("width", 0) > 0 and box.get("height", 0) > 0:
                    page.mouse.click(
                        box["x"] + min(28.0, box["width"] / 4),
                        box["y"] + box["height"] / 2,
                    )
                    logger.debug("Clicked the Cloudflare Turnstile iframe.")
                    return True
        except PlaywrightError:
            pass
        return False

    def _wait_for_cloudflare_challenge(self, page: Any, url: str) -> bool:
        """Wait for an automated or one-click Turnstile challenge to clear."""
        started = self._clock()
        deadline = started + self.challenge_timeout
        next_click_at = started + _TURNSTILE_FIRST_CLICK_SECONDS
        click_count = 0

        while True:
            try:
                title = (page.title() or "").strip().lower()
                html = page.content()
            except PlaywrightError:
                title = ""
                html = ""

            still_challenged = (
                not html.strip()
                or "just a moment" in title
                or "attention required" in title
                or _has_cloudflare_challenge(html)
            )
            if not still_challenged:
                logger.info(
                    "Cloudflare challenge cleared after %.1fs at %s "
                    "(title=%r, content=%d bytes).",
                    self._clock() - started,
                    url,
                    title,
                    len(html),
                )
                return True

            now = self._clock()
            if now >= deadline:
                logger.warning(
                    "Cloudflare challenge still active after %.1fs at %s "
                    "(title=%r, Turnstile clicks=%d).",
                    now - started,
                    url,
                    title,
                    click_count,
                )
                self._capture_challenge_diagnostics(page, url)
                return False

            if now >= next_click_at:
                clicked = self._try_click_turnstile(page)
                click_count += int(clicked)
                logger.debug(
                    "Cloudflare challenge still active after %.1fs; clicked=%s.",
                    now - started,
                    clicked,
                )
                next_click_at = now + _TURNSTILE_CLICK_INTERVAL_SECONDS

            remaining = max(0.05, deadline - now)
            page.wait_for_timeout(
                int(min(_CHALLENGE_POLL_SECONDS, remaining) * 1000)
            )
            if self._clock() <= now and self.challenge_timeout == 0:
                return False

    def _try_in_page_fetch(
        self,
        page: Any,
        url: str,
    ) -> Optional[Tuple[int, str, str]]:
        """Fetch with the already-cleared page's Chrome session, if possible."""
        if not hasattr(page, "evaluate"):
            return None
        current_url = getattr(page, "url", "") or ""
        if not current_url.startswith(("http://", "https://")):
            return None
        if urlparse(current_url).netloc != urlparse(url).netloc:
            return None
        try:
            result = page.evaluate(_IN_PAGE_FETCH_JS, url)
        except PlaywrightError as exc:
            logger.debug("In-page fetch failed for %s: %s", url, exc)
            return None
        if not isinstance(result, dict) or not result.get("ok"):
            logger.debug("In-page fetch failed for %s: %s", url, result)
            return None
        try:
            status = int(result["status"])
        except (KeyError, TypeError, ValueError):
            return None
        body = result.get("text")
        if not isinstance(body, str):
            return None
        return status, body, str(result.get("url") or url)

    def _capture_challenge_diagnostics(self, page: Any, url: str) -> None:
        """Save best-effort screenshot/frame details when a challenge stalls."""
        if not hasattr(page, "screenshot") or self._challenge_diag_seq >= 20:
            return
        self._challenge_diag_seq += 1
        directory = BASE_DIR / "out" / "challenge-diagnostics"
        directory.mkdir(parents=True, exist_ok=True)
        parsed = urlparse(url)
        label = f"{parsed.hostname or 'unknown'}-{parsed.path.strip('/') or 'root'}"
        label = re.sub(r"[^A-Za-z0-9._-]+", "-", label)[:100]
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        stem = f"{stamp}-{self._challenge_diag_seq:02d}-{label}"

        try:
            page.screenshot(path=str(directory / f"{stem}.png"), timeout=5000)
        except Exception as exc:
            logger.warning("Could not save Cloudflare challenge screenshot: %s", exc)

        details = [f"Requested URL: {url}", f"Title: {page.title()!r}", ""]
        for index, frame in enumerate(page.frames):
            details.append(f"=== Frame {index}: {frame.url} ===")
            try:
                text = frame.locator("body").inner_text(timeout=1000)
                details.append(text[:4000])
            except Exception as exc:
                details.append(f"<could not read frame text: {exc}>")
            details.append("")
        try:
            (directory / f"{stem}.txt").write_text(
                "\n".join(details), encoding="utf-8"
            )
        except OSError as exc:
            logger.warning("Could not save Cloudflare frame details: %s", exc)
        logger.warning(
            "Saved Cloudflare challenge diagnostics to %s", directory
        )

    def _load_document(
        self,
        page: Any,
        url: str,
        is_xml: bool,
    ) -> Tuple[int, str, str, Dict[str, str]]:
        response: Optional[Response] = page.goto(
            url,
            wait_until="domcontentloaded",
            timeout=int(self.timeout * 1000),
        )
        status = response.status if response is not None else 0
        final_url = response.url if response is not None else page.url
        headers = dict(response.headers) if response is not None else {}
        if is_xml:
            body = (
                response.body().decode("utf-8", errors="replace")
                if response is not None
                else page.content()
            )
        else:
            body = page.content()
        return status, body, final_url, headers

    def _load_past_cloudflare(
        self,
        page: Any,
        store_slug: str,
        url: str,
        is_xml: bool,
    ) -> Tuple[int, str, str, Dict[str, str]]:
        """Load a URL, waiting out a Cloudflare managed challenge when present."""
        for attempt in range(1, _CHALLENGE_LOAD_ATTEMPTS + 1):
            status, body, final_url, headers = self._load_document(page, url, is_xml)
            if not _is_cloudflare_challenge_response(status, headers, body):
                return status, body, final_url, headers

            logger.info(
                "[%s] Cloudflare challenge intercepted %s (HTTP %d); "
                "waiting up to %.0fs for verification.",
                store_slug,
                final_url,
                status,
                self.challenge_timeout,
            )
            if not self._wait_for_cloudflare_challenge(page, final_url):
                if attempt < _CHALLENGE_LOAD_ATTEMPTS:
                    logger.warning(
                        "[%s] Cloudflare challenge stayed active; refreshing for "
                        "attempt %d/%d.",
                        store_slug,
                        attempt + 1,
                        _CHALLENGE_LOAD_ATTEMPTS,
                    )
                    continue
                raise StoreChallengeError(store_slug, final_url)

            if not is_xml:
                # The challenge's own navigation has already rendered the page.
                # Returning that DOM avoids another Cloudflare request.
                try:
                    cleared_body = page.content()
                except PlaywrightError:
                    continue
                return 200, cleared_body, getattr(page, "url", "") or final_url, {}

            raw_xml = self._try_in_page_fetch(page, url)
            if raw_xml is not None:
                xml_status, xml_body, xml_url = raw_xml
                if (
                    xml_status < 400
                    and not _is_cloudflare_challenge_response(xml_status, {}, xml_body)
                ):
                    return xml_status, xml_body, xml_url, {}

            # Re-request with the now-cleared browser session. This also gets
            # the raw XML body instead of Chrome's XML-viewer HTML wrapper.
        # The final allowed wait may have just cleared the challenge; still
        # request the page once so that clearance is not discarded.
        status, body, final_url, headers = self._load_document(page, url, is_xml)
        if not _is_cloudflare_challenge_response(status, headers, body):
            return status, body, final_url, headers
        raise StoreChallengeError(store_slug, final_url)

    def _fetch_url(
        self,
        store_slug: str,
        url: str,
        context: Optional[BrowserContext],
        *,
        is_xml: bool = False,
        wait_for_products: bool = True,
    ) -> Tuple[int, str, str]:
        """Fetch one URL, preserving the browser session and waiting out CF challenges."""
        if store_slug in self._backed_off_stores:
            raise StoreBackoffError(store_slug, self._backed_off_stores[store_slug], url)

        self._polite_delay()

        if self._fetch_fn is not None:
            status, body, final_url = self._fetch_fn(store_slug, url, is_xml)
        else:
            assert context is not None
            page = self._get_work_page(context)
            in_page_result = self._try_in_page_fetch(page, url)
            used_in_page_fetch = False
            if in_page_result is not None:
                status, body, final_url = in_page_result
                if (
                    status < 400
                    and not _is_cloudflare_challenge_response(status, {}, body)
                ):
                    used_in_page_fetch = True
                    if not self._in_page_fetch_notified:
                        logger.info(
                            "[%s] Browser-session fetch succeeded for %s; "
                            "reusing that session for subsequent pages.",
                            store_slug,
                            final_url,
                        )
                        self._in_page_fetch_notified = True

            if used_in_page_fetch:
                headers = {}
            else:
                status, body, final_url, headers = self._load_past_cloudflare(
                    page,
                    store_slug,
                    url,
                    is_xml,
                )

            if (
                not used_in_page_fetch
                and not is_xml
                and wait_for_products
                and status < 400
                and page.locator(
                    ".TalkerGrid__Item .talker, .ProductDetail"
                ).count()
                == 0
                and not _has_r18_age_gate(body)
            ):
                try:
                    page.wait_for_selector(
                        ".TalkerGrid__Item .talker, .ProductDetail",
                        timeout=1500,
                    )
                except PlaywrightTimeoutError:
                    pass
                body = page.content()

                # A challenge can replace the first response after
                # DOMContentLoaded. Wait for it and re-request the URL.
                if _is_cloudflare_challenge_response(status, headers, body):
                    if not self._wait_for_cloudflare_challenge(page, final_url):
                        raise StoreChallengeError(store_slug, final_url)
                    status, body, final_url, headers = (
                        self._load_past_cloudflare(
                            page,
                            store_slug,
                            url,
                            is_xml,
                        )
                    )

        if status in _BACKOFF_STATUS_CODES:
            self._backed_off_stores[store_slug] = status
            raise StoreBackoffError(store_slug, status, final_url)

        if status >= 400 or status == 0:
            raise RuntimeError(f"HTTP {status} fetching {final_url}")

        if not is_xml and _is_cloudflare_challenge_response(status, {}, body):
            raise StoreChallengeError(store_slug, final_url)

        if not is_xml and _has_challenge_gate(body):
            raise StoreChallengeError(store_slug, final_url)

        return status, body, final_url

    def _discover_aisle_urls(
        self,
        store_slug: str,
        context: Optional[BrowserContext],
    ) -> List[str]:
        """Fetch `sitemap.xml` (and any sub-sitemaps) and extract permitted `/aisles/` URLs."""
        base_url = self.store_base_url(store_slug)
        sitemap_url = f"{base_url}/sitemap.xml"
        _, xml_body, _ = self._fetch_url(store_slug, sitemap_url, context, is_xml=True)
        aisle_urls, sub_sitemaps = parse_aisle_urls_from_sitemap(xml_body)

        seen = set(aisle_urls)
        for sub_url in sub_sitemaps:
            _, sub_xml, _ = self._fetch_url(store_slug, sub_url, context, is_xml=True)
            sub_aisles, _ = parse_aisle_urls_from_sitemap(sub_xml)
            for url in sub_aisles:
                if url not in seen:
                    seen.add(url)
                    aisle_urls.append(url)

        return prune_overlapping_category_urls(aisle_urls)

    def scrape_store(
        self,
        store_slug: str,
        max_aisles: Optional[int] = None,
    ) -> StoreScrapeResult:
        """Discover `/aisles/` URLs from `sitemap.xml` and parse product cards for one store."""
        result = StoreScrapeResult(store_slug=store_slug, chain=self.chain)
        base_url = self.store_base_url(store_slug)
        deduped: Dict[str, Dict[str, Any]] = {}
        context: Optional[BrowserContext] = None

        try:
            if self._fetch_fn is None:
                context = self._new_context()
                # A quick visit to the storefront establishes a normal browser
                # session (and any clearance cookie) before the sitemap request.
                try:
                    self._fetch_url(
                        store_slug,
                        base_url,
                        context,
                        is_xml=False,
                        wait_for_products=False,
                    )
                except (PlaywrightError, RuntimeError) as exc:
                    # Warm-up is best effort; the sitemap may still be reachable.
                    self._backed_off_stores.pop(store_slug, None)
                    logger.debug(
                        "[%s] Storefront warm-up did not complete (continuing): %s",
                        store_slug,
                        exc,
                    )

                if self.account_email and self.account_password:
                    self._sign_in_for_store(context, store_slug, base_url)

            aisle_urls = self._discover_aisle_urls(store_slug, context)
            result.aisles_discovered = len(aisle_urls)
            if max_aisles is not None and max_aisles >= 0:
                aisle_urls = aisle_urls[:max_aisles]

            logger.info(
                "[%s] Discovered %d /aisles/ URL(s); crawling %d.",
                store_slug,
                result.aisles_discovered,
                len(aisle_urls),
            )

            for aisle_url in aisle_urls:
                if store_slug in self._backed_off_stores:
                    result.backed_off = True
                    result.backoff_status = self._backed_off_stores[store_slug]
                    break

                _, html_body, final_url = self._fetch_url(
                    store_slug, aisle_url, context, is_xml=False
                )
                if _has_r18_age_gate(html_body):
                    logger.info(
                        "[%s] Skipping R18 age-gated category: %s",
                        store_slug,
                        aisle_url,
                    )
                    continue

                result.aisles_crawled += 1
                items = parse_products_from_html(
                    html_body, store_slug=store_slug, base_url=final_url or base_url
                )
                for item in items:
                    existing = deduped.get(item["id"])
                    if existing is not None:
                        item["categoryPath"] = merge_category_path(
                            existing.get("categoryPath"),
                            item.get("categoryPath"),
                        )
                    deduped[item["id"]] = item

                logger.info(
                    "[%s] Aisle %s -> %d items (%d unique total).",
                    store_slug,
                    aisle_url,
                    len(items),
                    len(deduped),
                )
        except StoreBackoffError as exc:
            logger.warning("Immediate store-level backoff triggered: %s", exc)
            result.backed_off = True
            result.backoff_status = exc.status_code
            result.error = str(exc)
        except StoreChallengeError as exc:
            logger.warning("Stopped store due to challenge gate: %s", exc)
            result.error = str(exc)
        except (PlaywrightError, RuntimeError) as exc:
            logger.error("[%s] Scrape error: %s", store_slug, exc)
            result.error = str(exc)

        result.items = list(deduped.values())
        return result
