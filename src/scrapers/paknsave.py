"""Public guest-API scraper for Pak'nSave NZ supermarkets.

Pak'nSave's storefront runs on the same Foodstuffs commerce platform as New
World and is backed by an Algolia catalogue API at
``api-prod.paknsave.co.nz``. Public catalogue requests use a short-lived guest
bearer token issued by
``www.paknsave.co.nz/api/user/get-current-user``. No customer account or
browser is needed.

Algolia returns at most 1,000 products for a single query. A store has more
products than that, so the scraper walks the store's category tree and splits
any capped category into its children (or, for a capped leaf, into its brand
facets). Results are deduplicated because a product can belong to more than
one category (including promotional and seasonal aisles).
"""

from __future__ import annotations

import base64
import json
import logging
import random
import re
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import quote

import httpx

from src.config import (
    MAX_REQUEST_DELAY_SECONDS,
    MIN_REQUEST_DELAY_SECONDS,
    REQUEST_TIMEOUT_SECONDS,
    SCRAPER_PROXY_PASSWORD,
    SCRAPER_PROXY_SERVER,
    SCRAPER_PROXY_USERNAME,
)
from src.scrapers.base import (
    BaseSupermarketScraper,
    StoreScrapeResult,
    merge_category_path,
    normalize_category_path,
    normalize_product,
)

logger = logging.getLogger(__name__)

PAKNSAVE_WEB_URL = "https://www.paknsave.co.nz"
PAKNSAVE_API_URL = "https://api-prod.paknsave.co.nz/v1/edge"
PAKNSAVE_GUEST_TOKEN_PATH = "/api/user/get-current-user"
PAKNSAVE_IMAGE_URL_TEMPLATE = (
    "https://a.fsimg.co.nz/product/retail/fan/image/400x400/{sku}.png"
)

# The storefront rejects hitsPerPage values above 50 with HTTP 400.
PAKNSAVE_PAGE_SIZE = 50
PAKNSAVE_MAX_PAGE_SIZE = 50
# Algolia's public index reports at most this many hits, whatever the real total.
PAKNSAVE_RESULT_CAP = 1000

_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36"
)
_DEFAULT_FINGERPRINT_USER = "nz-supermarket-scraper"
_CATEGORY_LEVEL_FIELDS = ("category0NI", "category1NI", "category2NI")
# Promotional/seasonal tiles are listed alongside the real grocery departments.
# Their names can change weekly ("Super Deals Week 1"), so match both a fixed
# set and the deal/special naming pattern.
_PROMOTIONAL_TOP_LEVEL_CATEGORIES = frozenset(
    {"aisle of value", "christmas", "cracker deals", "featured"}
)
_PROMOTIONAL_TOP_LEVEL_RE = re.compile(r"\b(deals?|specials?)\b")
_TOKEN_REFRESH_MARGIN_SECONDS = 60.0
_BACKOFF_STATUS_CODES = frozenset({403, 429})
_BANNER_PREFIX_RE = re.compile(r"^\s*pak\s*'?\s*n\s*'?\s*save\b", re.IGNORECASE)
_BANNER_SLUG_RE = re.compile(r"^\s*pak\s*'?\s*n\s*'?\s*save\b[\s\-]*", re.IGNORECASE)
_CANONICAL_BANNER = "PAK'nSAVE"


class PakNSaveAPIError(RuntimeError):
    """Raised when a Pak'nSave guest API request cannot be completed."""


class PakNSaveBackoffError(PakNSaveAPIError):
    """Raised when Pak'nSave rate-limits or blocks a request (HTTP 403/429)."""

    def __init__(self, status_code: int, url: str) -> None:
        self.status_code = status_code
        self.url = url
        super().__init__(f"Pak'nSave returned HTTP {status_code} for {url}")


def _ascii_fold(value: Any) -> str:
    return (
        unicodedata.normalize("NFKD", str(value))
        .encode("ascii", "ignore")
        .decode("ascii")
    )


def normalize_paknsave_store_name(name: Any) -> str:
    """Return a display name with the banner consistently written as PAK'nSAVE.

    The store API occasionally returns the banner without its apostrophe
    (for example ``PAKnSAVE Wairau Road``). Everything after the banner is
    kept exactly as supplied by the API.
    """
    cleaned = " ".join(str(name or "").split()).strip()
    if not cleaned:
        return ""
    match = _BANNER_PREFIX_RE.match(cleaned)
    if not match:
        return cleaned
    rest = cleaned[match.end():].strip()
    return f"{_CANONICAL_BANNER} {rest}" if rest else _CANONICAL_BANNER


def paknsave_store_slug(name: str) -> str:
    """Turn a Pak'nSave branch name into the stable CLI slug used in stores JSON.

    ``PAK'nSAVE Cameron Road`` becomes ``cameronroad``. The banner, spacing,
    apostrophes, and punctuation are removed (rather than replaced by hyphens)
    to match the New World slug style in this repository. Accents are stripped
    so a name change such as macron usage does not change the slug.
    """
    ascii_name = _ascii_fold(name).lower()
    ascii_name = _BANNER_SLUG_RE.sub("", ascii_name)
    return re.sub(r"[^a-z0-9]+", "", ascii_name)


def build_paknsave_store_index(
    stores: Iterable[Mapping[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """Return ``storeSlug -> store payload`` for the Pak'nSave store list.

    Sorting makes collision suffixes deterministic (for example ``foo-2``).
    A generated slug is normally the branch name without its banner,
    spaces, or punctuation.
    """
    normalized: List[Dict[str, Any]] = []
    for store in stores:
        if not isinstance(store, Mapping):
            continue
        store_id = str(store.get("id") or "").strip()
        name = normalize_paknsave_store_name(store.get("name"))
        if not store_id or not name:
            continue
        item = dict(store)
        item["id"] = store_id
        item["name"] = name
        normalized.append(item)

    normalized.sort(key=lambda item: item["name"].casefold())
    index: Dict[str, Dict[str, Any]] = {}
    for store in normalized:
        base = paknsave_store_slug(store["name"])
        if not base:
            fallback = re.sub(r"[^a-z0-9]+", "", store["id"].lower())
            base = f"store{fallback[:8]}" if fallback else "store"
        slug = base
        suffix = 2
        while slug in index:
            slug = f"{base}-{suffix}"
            suffix += 1
        index[slug] = store
    return index


def _is_active_paknsave_store(store: Mapping[str, Any]) -> bool:
    return bool(
        store.get("onlineActive") is True
        and str(store.get("id") or "").strip()
        and str(store.get("name") or "").strip()
    )


def _proxy_from_config(
    proxy_server: str,
    proxy_username: str,
    proxy_password: str,
) -> Optional[httpx.Proxy]:
    server = (proxy_server or "").strip()
    if not server:
        return None
    auth: Optional[Tuple[str, str]] = None
    if proxy_username or proxy_password:
        auth = (proxy_username, proxy_password)
    return httpx.Proxy(server, auth=auth)


def _jwt_expiry(token: str) -> Optional[float]:
    """Read an unverified JWT ``exp`` claim (only used to refresh the token)."""
    try:
        encoded = token.split(".")[1]
        encoded += "=" * (-len(encoded) % 4)
        payload = json.loads(base64.urlsafe_b64decode(encoded).decode("utf-8"))
        expiry = payload.get("exp")
        if isinstance(expiry, (int, float)) and expiry > 0:
            return float(expiry)
    except (IndexError, ValueError, TypeError, json.JSONDecodeError):
        pass
    return None


def _iso_expiry(value: Any) -> Optional[float]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


class PakNSaveAPIClient:
    """Small HTTP client for Pak'nSave's public guest catalogue API.

    The guest token normally lasts about 30 minutes. It is refreshed shortly
    before expiry, and also immediately after any 401 response.
    """

    def __init__(
        self,
        *,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
        transport: Optional[httpx.BaseTransport] = None,
        web_url: str = PAKNSAVE_WEB_URL,
        api_url: str = PAKNSAVE_API_URL,
        user_agent: str = _DEFAULT_USER_AGENT,
        fingerprint_user: str = _DEFAULT_FINGERPRINT_USER,
        proxy_server: str = SCRAPER_PROXY_SERVER,
        proxy_username: str = SCRAPER_PROXY_USERNAME,
        proxy_password: str = SCRAPER_PROXY_PASSWORD,
        clock_fn: Callable[[], float] = time.time,
    ) -> None:
        self.web_url = web_url.rstrip("/")
        self.api_url = api_url.rstrip("/")
        self.user_agent = user_agent
        self.fingerprint_user = fingerprint_user
        self._clock = clock_fn
        self._access_token: Optional[str] = None
        self._token_expires_at = 0.0

        headers = {
            "User-Agent": user_agent,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-NZ,en;q=0.8",
            "Origin": self.web_url,
            "Referer": self.web_url + "/",
        }
        client_kwargs: Dict[str, Any] = {
            "headers": headers,
            "timeout": httpx.Timeout(timeout),
            "follow_redirects": True,
        }
        if transport is not None:
            client_kwargs["transport"] = transport
        proxy = _proxy_from_config(proxy_server, proxy_username, proxy_password)
        if proxy is not None:
            client_kwargs["proxy"] = proxy
        self._client = httpx.Client(**client_kwargs)

    def __enter__(self) -> "PakNSaveAPIClient":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def _invalidate_token(self) -> None:
        self._access_token = None
        self._token_expires_at = 0.0

    def _ensure_token(self) -> str:
        now = self._clock()
        if (
            self._access_token
            and now + _TOKEN_REFRESH_MARGIN_SECONDS < self._token_expires_at
        ):
            return self._access_token

        payload = {
            "fingerprintUser": self.fingerprint_user,
            "fingerprintGuest": self.user_agent,
        }
        data = self._request_json(
            "POST",
            self.web_url + PAKNSAVE_GUEST_TOKEN_PATH,
            json_body=payload,
            auth=False,
        )
        token = data.get("access_token") if isinstance(data, dict) else None
        if not isinstance(token, str) or not token.strip():
            raise PakNSaveAPIError("Pak'nSave guest token response had no access_token")
        token = token.strip()

        expiry = _iso_expiry(data.get("expires_time")) if isinstance(data, dict) else None
        if expiry is None:
            expiry = _jwt_expiry(token)
        if expiry is None:
            expiry = now + 25 * 60
        self._access_token = token
        self._token_expires_at = expiry
        return token

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        json_body: Optional[Mapping[str, Any]] = None,
        auth: bool = True,
    ) -> Any:
        last_response: Optional[httpx.Response] = None
        token: Optional[str] = None

        for attempt in range(2):
            headers: Dict[str, str] = {}
            if auth:
                if token is None:
                    token = self._ensure_token()
                headers["Authorization"] = f"Bearer {token}"
            try:
                response = self._client.request(
                    method,
                    url,
                    json=dict(json_body) if json_body is not None else None,
                    headers=headers,
                )
            except httpx.HTTPError as exc:
                raise PakNSaveAPIError(f"Request to {url} failed: {exc}") from exc
            last_response = response

            if response.status_code == 401 and auth and attempt == 0:
                self._invalidate_token()
                token = None
                continue
            break

        assert last_response is not None
        status = last_response.status_code
        if status in _BACKOFF_STATUS_CODES:
            raise PakNSaveBackoffError(status, url)
        if status >= 400:
            excerpt = " ".join(last_response.text[:300].split())
            raise PakNSaveAPIError(
                f"Pak'nSave returned HTTP {status} for {url}"
                + (f": {excerpt}" if excerpt else "")
            )
        if not last_response.content:
            return None
        try:
            return last_response.json()
        except json.JSONDecodeError as exc:
            raise PakNSaveAPIError(f"Pak'nSave returned invalid JSON from {url}") from exc

    def get_stores(self) -> List[Dict[str, Any]]:
        """Return the complete Pak'nSave store directory."""
        data = self._request_json("GET", self.api_url + "/store")
        if isinstance(data, dict) and isinstance(data.get("stores"), list):
            stores = data["stores"]
        elif isinstance(data, list):
            stores = data
        else:
            raise PakNSaveAPIError("Unexpected /store response shape")
        return [dict(store) for store in stores if isinstance(store, Mapping)]

    def get_categories(self, store_id: str) -> List[Dict[str, Any]]:
        """Return a store's category tree (names and nested children)."""
        encoded_store = quote(str(store_id), safe="")
        data = self._request_json(
            "GET", f"{self.api_url}/store/{encoded_store}/categories"
        )
        if not isinstance(data, list):
            raise PakNSaveAPIError("Unexpected /categories response shape")
        return [node for node in data if isinstance(node, dict)]

    def search_products(
        self,
        store_id: str,
        *,
        filters: str = "",
        page: int = 0,
        hits_per_page: int = PAKNSAVE_PAGE_SIZE,
        facets: Optional[Sequence[str]] = None,
        query: str = "",
    ) -> Dict[str, Any]:
        """Run one store-filtered catalogue search and return the raw response."""
        if page < 0:
            raise ValueError("page must be >= 0")
        if not 1 <= hits_per_page <= PAKNSAVE_MAX_PAGE_SIZE:
            raise ValueError(
                f"hits_per_page must be between 1 and {PAKNSAVE_MAX_PAGE_SIZE}"
            )

        algolia_query: Dict[str, Any] = {
            "attributesToHighlight": [],
            "attributesToRetrieve": [
                "productID",
                "Type",
                "sponsored",
                "category0NI",
                "category1NI",
                "category2NI",
                "categoryTrees",
            ],
            "facets": list(facets or []),
            "filters": filters,
            "highlightPostTag": "__/ais-highlight__",
            "highlightPreTag": "__ais-highlight__",
            "hitsPerPage": hits_per_page,
            "maxValuesPerFacet": 1000,
            "page": page,
            "query": query,
            "analyticsTags": ["fs#WEB:desktop"],
        }
        payload = {
            "algoliaQuery": algolia_query,
            "algoliaFacetQueries": [],
            "storeId": store_id,
            "hitsPerPage": hits_per_page,
            "page": page,
            "sortOrder": "NI_POPULARITY_ASC",
            "tobaccoQuery": True,
            "precisionMedia": {
                "adDomain": "CATEGORY_PAGE",
                "adPositions": [4, 8, 12],
                "publishImpressionEvent": False,
                "disableAds": True,
            },
        }
        data = self._request_json(
            "POST",
            self.api_url + "/search/paginated/products",
            json_body=payload,
        )
        if not isinstance(data, dict):
            raise PakNSaveAPIError("Unexpected /search/paginated/products response shape")
        if not isinstance(data.get("products"), list):
            raise PakNSaveAPIError("Search response did not contain a products list")
        return data


def _clean_text(value: Any) -> str:
    return " ".join(str(value or "").split()).strip()


def _product_title(product: Mapping[str, Any]) -> str:
    """Build the display title from Pak'nSave's brand, name, and pack size."""
    name = _clean_text(product.get("name"))
    if not name:
        return ""
    brand = _clean_text(product.get("brand") or product.get("brandName"))
    pack_size = _clean_text(product.get("displayName"))

    parts: List[str] = []
    if brand and brand.casefold() not in name.casefold():
        parts.append(brand)
    parts.append(name)
    if pack_size and pack_size.casefold() not in " ".join(parts).casefold():
        parts.append(pack_size)
    return " ".join(parts)


def _price_in_dollars(product: Mapping[str, Any]) -> Optional[float]:
    """Return the shelf price in dollars.

    Pak'nSave reports ``singlePrice.price`` in cents. Separate promotional
    offers live under ``promotions`` and are intentionally not folded into the
    snapshot price, matching the New World scraper.
    """
    single_price = product.get("singlePrice")
    if not isinstance(single_price, Mapping):
        return None
    raw_price = single_price.get("price")
    if raw_price is None or isinstance(raw_price, bool):
        return None
    try:
        return round(float(raw_price) / 100.0, 2)
    except (TypeError, ValueError):
        return None


def _unit_price_text(product: Mapping[str, Any]) -> str:
    single_price = product.get("singlePrice")
    if not isinstance(single_price, Mapping):
        return ""
    comparative = single_price.get("comparativePrice")
    if not isinstance(comparative, Mapping):
        return ""
    raw_price = comparative.get("pricePerUnit")
    if raw_price is None or isinstance(raw_price, bool):
        return ""
    try:
        price = float(raw_price) / 100.0
    except (TypeError, ValueError):
        return ""

    measure = _clean_text(comparative.get("measureDescription"))
    if not measure:
        quantity = comparative.get("unitQuantity")
        uom = _clean_text(comparative.get("unitQuantityUom"))
        if quantity is not None and uom:
            if isinstance(quantity, float) and quantity.is_integer():
                quantity = int(quantity)
            measure = f"{quantity}{uom}"
    if not measure:
        return ""
    return f"${price:.2f}/{measure}"


def _unit_text(product: Mapping[str, Any]) -> str:
    product_id = _clean_text(product.get("productId") or product.get("productID")).upper()
    sale_type = _clean_text(product.get("saleType")).upper()
    display_name = _clean_text(product.get("displayName")).lower()
    is_weighted = (
        "-KGM-" in product_id
        or sale_type in {"WEIGHT", "BOTH"}
        or bool(product.get("variableWeight"))
        or display_name in {"kg", "per kg"}
    )
    return "per kg" if is_weighted else "each"


def _image_url(product: Mapping[str, Any]) -> str:
    images = product.get("images")
    if isinstance(images, Mapping):
        for key in ("md", "lg", "sm", "xs"):
            value = _clean_text(images.get(key))
            if value:
                return value

    for key in ("imageUrl", "imageURL", "image"):
        value = _clean_text(product.get(key))
        if value:
            return value

    product_id = _clean_text(product.get("productId") or product.get("productID"))
    sku_match = re.match(r"^(\d+)", product_id)
    if sku_match:
        return PAKNSAVE_IMAGE_URL_TEMPLATE.format(sku=sku_match.group(1))
    return ""


def _category_tree_path(tree: Mapping[str, Any]) -> List[str]:
    """Return the non-empty level0..levelN names from one API category tree."""
    levels: List[Tuple[int, str]] = []
    for key, value in tree.items():
        match = re.fullmatch(r"level(\d+)", str(key))
        if not match:
            continue
        name = _clean_text(value)
        if name:
            levels.append((int(match.group(1)), name))
    levels.sort(key=lambda item: item[0])
    return [name for _level, name in levels]


def _category_path_from_product(product: Mapping[str, Any]) -> List[str]:
    """Choose the product's primary grocery path from its API category trees.

    ``categoryTrees`` starts with the regular store taxonomy, followed by
    promotional and seasonal aisles. Prefer a non-promotional tree so a
    product gets its grocery path rather than a deal or Christmas tile.
    """
    raw_trees = product.get("categoryTrees")
    if isinstance(raw_trees, Mapping):
        raw_trees = [raw_trees]

    paths: List[List[str]] = []
    if isinstance(raw_trees, list):
        for tree in raw_trees:
            if not isinstance(tree, Mapping):
                continue
            path = _category_tree_path(tree)
            if path:
                paths.append(path)

    if paths:
        for path in paths:
            if not _is_promotional_top_level_category(path[0]):
                return path
        return paths[0]

    # Older responses may expose the same levels as flat category fields.
    fallback: List[str] = []
    for field in _CATEGORY_LEVEL_FIELDS:
        name = _clean_text(product.get(field))
        if name:
            fallback.append(name)
    return fallback


def normalize_paknsave_product(
    product: Mapping[str, Any],
    store_slug: str,
) -> Optional[Dict[str, Any]]:
    """Convert one Pak'nSave API product into the canonical snapshot item shape."""
    if not isinstance(product, Mapping):
        return None
    product_id = _clean_text(product.get("productId") or product.get("productID"))
    title = _product_title(product)
    price = _price_in_dollars(product)
    if not title or price is None:
        return None

    return normalize_product(
        store_slug=store_slug,
        title=title,
        price=price,
        line_id=product_id or None,
        unit_text=_unit_text(product),
        unit_price_text=_unit_price_text(product),
        image_url=_image_url(product),
        category_path=_category_path_from_product(product),
    )


# A descriptive alias for callers that prefer the verb used by the other scrapers.
parse_paknsave_product = normalize_paknsave_product


def _escape_filter_value(value: str) -> str:
    """Escape a value for an Algolia facet filter quoted string."""
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


def _children(node: Mapping[str, Any]) -> List[Dict[str, Any]]:
    children = node.get("children") or []
    if not isinstance(children, list):
        return []
    return [child for child in children if isinstance(child, dict) and _clean_text(child.get("name"))]


def _is_promotional_top_level_category(name: str) -> bool:
    normalized = _clean_text(name).casefold()
    return normalized in _PROMOTIONAL_TOP_LEVEL_CATEGORIES or bool(
        _PROMOTIONAL_TOP_LEVEL_RE.search(normalized)
    )


def _order_top_level_categories(
    categories: Sequence[Mapping[str, Any]],
) -> List[Dict[str, Any]]:
    """Put ordinary grocery departments before promotional/seasonal aisles.

    The API lists tiles such as ``Super Deals Week 1`` and ``Featured`` first.
    Moving them behind the grocery departments makes ``--max-aisles 2`` a
    useful dry run and keeps a capped quick run focused on the regular range.
    """
    valid = [
        dict(category)
        for category in categories
        if isinstance(category, Mapping) and _clean_text(category.get("name"))
    ]
    regular: List[Dict[str, Any]] = []
    promotional: List[Dict[str, Any]] = []
    for category in valid:
        if _is_promotional_top_level_category(_clean_text(category.get("name"))):
            promotional.append(category)
        else:
            regular.append(category)
    return regular + promotional


def _as_nonnegative_int(value: Any, default: int = 0) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _brand_facets(response: Mapping[str, Any]) -> Dict[str, int]:
    algolia_result = response.get("algoliaSearchResult")
    if not isinstance(algolia_result, Mapping):
        return {}
    facets = algolia_result.get("facets")
    if not isinstance(facets, Mapping):
        return {}
    raw_brands = facets.get("brand")
    if not isinstance(raw_brands, Mapping):
        return {}
    brands: Dict[str, int] = {}
    for brand, count in raw_brands.items():
        name = _clean_text(brand)
        if not name:
            continue
        try:
            brands[name] = int(count)
        except (TypeError, ValueError):
            continue
    return brands


class PakNSaveScraper(BaseSupermarketScraper):
    """Polite full-catalogue scraper for Pak'nSave stores.

    It uses the same public guest API as the Pak'nSave website and needs no
    customer credentials. A top-level category is treated as an "aisle" for
    ``max_aisles`` / ``aisles_discovered`` / ``aisles_crawled`` reporting.
    """

    chain = "paknsave"

    def __init__(
        self,
        *,
        min_delay: float = MIN_REQUEST_DELAY_SECONDS,
        max_delay: float = MAX_REQUEST_DELAY_SECONDS,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
        page_size: int = PAKNSAVE_PAGE_SIZE,
        result_cap: int = PAKNSAVE_RESULT_CAP,
        proxy_server: str = SCRAPER_PROXY_SERVER,
        proxy_username: str = SCRAPER_PROXY_USERNAME,
        proxy_password: str = SCRAPER_PROXY_PASSWORD,
        client: Optional[PakNSaveAPIClient] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        if not 1 <= page_size <= PAKNSAVE_MAX_PAGE_SIZE:
            raise ValueError(
                f"page_size must be between 1 and {PAKNSAVE_MAX_PAGE_SIZE}"
            )
        if result_cap < 1:
            raise ValueError("result_cap must be >= 1")
        self.min_delay = min_delay
        self.max_delay = max(min_delay, max_delay)
        self.timeout = timeout
        self.page_size = page_size
        self.result_cap = result_cap
        self._sleep = sleep_fn
        self._clock = clock_fn
        self._has_requested = False
        self._owns_client = client is None
        self._client = client or PakNSaveAPIClient(
            timeout=timeout,
            proxy_server=proxy_server,
            proxy_username=proxy_username,
            proxy_password=proxy_password,
        )
        self._store_index: Optional[Dict[str, Dict[str, Any]]] = None

    def __enter__(self) -> "PakNSaveScraper":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _polite_delay(self) -> None:
        if self._has_requested and self.max_delay > 0:
            delay = random.uniform(self.min_delay, self.max_delay)
            logger.debug("Sleeping %.2fs before next Pak'nSave request.", delay)
            self._sleep(delay)
        self._has_requested = True

    def _load_store_index(self) -> Dict[str, Dict[str, Any]]:
        if self._store_index is None:
            self._polite_delay()
            stores = self._client.get_stores()
            active = [store for store in stores if _is_active_paknsave_store(store)]
            self._store_index = build_paknsave_store_index(active)
        return self._store_index

    def _resolve_store_id(self, store_slug: str) -> str:
        entry = self._load_store_index().get(store_slug)
        if entry is None:
            raise ValueError(f"Pak'nSave store slug {store_slug!r} was not found")
        return str(entry["id"])

    def _search(
        self,
        store_id: str,
        filters: str,
        *,
        page: int = 0,
        hits_per_page: Optional[int] = None,
        facets: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        self._polite_delay()
        return self._client.search_products(
            store_id,
            filters=filters,
            page=page,
            hits_per_page=hits_per_page or self.page_size,
            facets=facets,
        )

    @staticmethod
    def _category_filters(store_id: str, path: Sequence[str]) -> str:
        parts = [f"stores:{store_id}"]
        for level, name in enumerate(path):
            if level >= len(_CATEGORY_LEVEL_FIELDS):
                break
            field = _CATEGORY_LEVEL_FIELDS[level]
            parts.append(f'{field}:"{_escape_filter_value(name)}"')
        return " AND ".join(parts)

    @staticmethod
    def _add_products(
        products: Sequence[Mapping[str, Any]],
        store_slug: str,
        collected: Dict[str, Dict[str, Any]],
        category_path: Optional[Sequence[str]] = None,
    ) -> int:
        before = len(collected)
        fallback_path = normalize_category_path(category_path)
        for product in products:
            if not isinstance(product, Mapping):
                continue
            normalized = normalize_paknsave_product(product, store_slug)
            if not normalized:
                continue
            candidate_path = normalized["categoryPath"] or fallback_path
            existing = collected.get(normalized["id"])
            if existing is None:
                if not normalized["categoryPath"] and candidate_path:
                    normalized["categoryPath"] = list(candidate_path)
                collected[normalized["id"]] = normalized
            else:
                existing["categoryPath"] = merge_category_path(
                    existing.get("categoryPath"), candidate_path
                )
        return len(collected) - before

    def _collect_all_pages(
        self,
        store_id: str,
        store_slug: str,
        filters: str,
        collected: Dict[str, Dict[str, Any]],
        *,
        first_response: Optional[Mapping[str, Any]] = None,
        category_path: Optional[Sequence[str]] = None,
    ) -> None:
        """Fetch every page of a query whose uncapped total is below the cap."""
        response: Mapping[str, Any] = (
            first_response
            if first_response is not None
            else self._search(store_id, filters, page=0)
        )
        page = 0
        total_pages = _as_nonnegative_int(response.get("totalPages"))
        while True:
            self._add_products(
                response.get("products") or [],
                store_slug,
                collected,
                category_path=category_path,
            )
            page += 1
            if page >= total_pages:
                break
            response = self._search(store_id, filters, page=page)
            # A live index may shift slightly between requests. Follow a grown
            # page count, and stop if a page has no products so the run cannot
            # loop forever.
            total_pages = max(
                total_pages, _as_nonnegative_int(response.get("totalPages"))
            )
            if not (response.get("products") or []):
                break

    def _collect_capped_query(
        self,
        store_id: str,
        store_slug: str,
        filters: str,
        collected: Dict[str, Dict[str, Any]],
        *,
        first_response: Optional[Mapping[str, Any]] = None,
        category_path: Optional[Sequence[str]] = None,
    ) -> None:
        """Best-effort collection for a still-capped leaf, partitioned by brand."""
        if first_response is None:
            first_response = self._search(store_id, filters, page=0)
        self._add_products(
            first_response.get("products") or [],
            store_slug,
            collected,
            category_path=category_path,
        )

        # Ask Algolia for the brand facet values so a very large leaf can be
        # split again without relying on an unsupported price range filter.
        facet_response = (
            first_response
            if first_response.get("algoliaSearchResult")
            else self._search(
                store_id,
                filters,
                page=0,
                hits_per_page=1,
                facets=["brand"],
            )
        )
        brands = _brand_facets(facet_response)
        if not brands:
            logger.warning(
                "Pak'nSave category %s is capped at %d and has no brand facets; "
                "only the first %d results can be collected.",
                filters,
                self.result_cap,
                self.result_cap,
            )
            self._collect_all_pages(
                store_id,
                store_slug,
                filters,
                collected,
                first_response=first_response,
                category_path=category_path,
            )
            return

        for brand, count in sorted(brands.items()):
            brand_filters = f'{filters} AND brand:"{_escape_filter_value(brand)}"'
            brand_response = self._search(store_id, brand_filters, page=0)
            brand_total = _as_nonnegative_int(brand_response.get("totalHits"))
            if brand_total >= self.result_cap:
                logger.warning(
                    "Pak'nSave brand %r within %s still reaches the %d result cap; "
                    "collecting the %d results made available for that brand.",
                    brand,
                    filters,
                    self.result_cap,
                    self.result_cap,
                )
            self._collect_all_pages(
                store_id,
                store_slug,
                brand_filters,
                collected,
                first_response=brand_response,
                category_path=category_path,
            )

    def _crawl_category(
        self,
        store_id: str,
        store_slug: str,
        path: Sequence[str],
        node: Mapping[str, Any],
        collected: Dict[str, Dict[str, Any]],
    ) -> None:
        filters = self._category_filters(store_id, path)
        first_response = self._search(store_id, filters, page=0)
        total_hits = _as_nonnegative_int(first_response.get("totalHits"))
        children = _children(node)

        if total_hits >= self.result_cap:
            # The reported total is capped and therefore untrustworthy. Include
            # the sample we already have, then partition by the next category
            # level so every child query has its own result budget.
            self._add_products(
                first_response.get("products") or [],
                store_slug,
                collected,
                category_path=path,
            )
            if children:
                logger.info(
                    "[%s] Category %s reached the %d-result cap; splitting into %d child categories.",
                    store_slug,
                    " / ".join(path),
                    self.result_cap,
                    len(children),
                )
                for child in children:
                    child_name = _clean_text(child.get("name"))
                    self._crawl_category(
                        store_id,
                        store_slug,
                        [*path, child_name],
                        child,
                        collected,
                    )
            else:
                self._collect_capped_query(
                    store_id,
                    store_slug,
                    filters,
                    collected,
                    first_response=first_response,
                    category_path=path,
                )
            return

        self._collect_all_pages(
            store_id,
            store_slug,
            filters,
            collected,
            first_response=first_response,
            category_path=path,
        )

    def _collect_supplemental_products(
        self,
        store_id: str,
        store_slug: str,
        filters: str,
        collected: Dict[str, Dict[str, Any]],
        *,
        label: str,
    ) -> None:
        """Collect a small non-category slice such as uncategorised products."""
        first_response = self._search(store_id, filters, page=0)
        total_hits = _as_nonnegative_int(first_response.get("totalHits"))
        if total_hits >= self.result_cap:
            self._collect_capped_query(
                store_id,
                store_slug,
                filters,
                collected,
                first_response=first_response,
            )
        else:
            self._collect_all_pages(
                store_id,
                store_slug,
                filters,
                collected,
                first_response=first_response,
            )
        logger.info(
            "[%s] %s -> %d unique products total.",
            store_slug,
            label,
            len(collected),
        )

    @staticmethod
    def _uncategorized_filters(
        store_id: str,
        categories: Sequence[Mapping[str, Any]],
    ) -> str:
        """Exclude every known department so uncategorised products remain."""
        parts = [f"stores:{store_id}"]
        for category in categories:
            name = _clean_text(category.get("name"))
            if name:
                parts.append(
                    f'NOT category0NI:"{_escape_filter_value(name)}"'
                )
        return " AND ".join(parts)

    def scrape_store(
        self,
        store_slug: str,
        max_aisles: Optional[int] = None,
    ) -> StoreScrapeResult:
        """Crawl all (or the first ``max_aisles``) departments for one store."""
        normalized_slug = str(store_slug).strip().lower()
        result = StoreScrapeResult(store_slug=normalized_slug, chain=self.chain)
        collected: Dict[str, Dict[str, Any]] = {}

        try:
            store_id = self._resolve_store_id(normalized_slug)
            self._polite_delay()
            categories = _order_top_level_categories(
                self._client.get_categories(store_id)
            )
            all_categories = list(categories)
            result.aisles_discovered = len(categories)
            if max_aisles is not None and max_aisles >= 0:
                categories = categories[:max_aisles]

            logger.info(
                "[%s] Discovered %d Pak'nSave department(s); crawling %d.",
                normalized_slug,
                result.aisles_discovered,
                len(categories),
            )

            for category in categories:
                name = _clean_text(category.get("name"))
                before = len(collected)
                self._crawl_category(
                    store_id,
                    normalized_slug,
                    [name],
                    category,
                    collected,
                )
                result.aisles_crawled += 1
                logger.info(
                    "[%s] Department %s -> %d new products (%d unique total).",
                    normalized_slug,
                    name,
                    len(collected) - before,
                    len(collected),
                )

            # A few products (notably tobacco and newly-added lines) have no
            # category tree at all, so no department query can see them. These
            # two small sweeps make an untruncated run complete. Skip them for
            # deliberately partial --max-aisles runs.
            if len(categories) == result.aisles_discovered:
                self._collect_supplemental_products(
                    store_id,
                    normalized_slug,
                    self._uncategorized_filters(store_id, all_categories),
                    collected,
                    label="Uncategorised products",
                )
                self._collect_supplemental_products(
                    store_id,
                    normalized_slug,
                    f"stores:{store_id} AND tobacco:true",
                    collected,
                    label="Tobacco products",
                )
        except PakNSaveBackoffError as exc:
            logger.warning("Immediate store-level backoff triggered: %s", exc)
            result.backed_off = True
            result.backoff_status = exc.status_code
            result.error = str(exc)
        except (PakNSaveAPIError, ValueError) as exc:
            logger.error("[%s] Scrape error: %s", normalized_slug, exc)
            result.error = str(exc)

        result.items = list(collected.values())
        return result


def fetch_active_paknsave_stores(
    client: PakNSaveAPIClient,
) -> Dict[str, Dict[str, Any]]:
    """Return active online Pak'nSave stores keyed by their CLI slug."""
    stores = client.get_stores()
    active = [store for store in stores if _is_active_paknsave_store(store)]
    return build_paknsave_store_index(active)


def sync_paknsave_stores_file(
    stores_path: Path,
    *,
    client: Optional[PakNSaveAPIClient] = None,
) -> Dict[str, str]:
    """Refresh ``stores/paknsave.json`` from the public online store list."""
    owns_client = client is None
    if client is None:
        client = PakNSaveAPIClient()
    try:
        store_index = fetch_active_paknsave_stores(client)
    finally:
        if owns_client:
            client.close()

    if not store_index:
        raise ValueError("No active Pak'nSave stores returned by the store API")

    stores = {
        slug: _clean_text(store.get("name"))
        for slug, store in sorted(store_index.items())
    }
    stores_path = Path(stores_path)
    stores_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = stores_path.with_name(f".{stores_path.name}.tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(stores, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
    temporary.replace(stores_path)
    return stores
