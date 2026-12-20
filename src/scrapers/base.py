"""Shared base scraper interface and canonical product normalizers."""

from __future__ import annotations

import hashlib
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urljoin

_PRICE_RE = re.compile(r"(?:\$|NZ\$)?\s*(\d+(?:,\d{3})*(?:\.\d{1,2})?)")
_TOKEN_RE = re.compile(r"[a-z0-9]+")


@dataclass
class StoreScrapeResult:
    """Summary of scraping a single supermarket store."""

    store_slug: str
    chain: str = ""
    aisles_discovered: int = 0
    aisles_crawled: int = 0
    items: List[Dict[str, Any]] = field(default_factory=list)
    backed_off: bool = False
    backoff_status: Optional[int] = None
    error: Optional[str] = None


def build_search_tokens(title: str) -> List[str]:
    """Return deduplicated lowercased alphanumeric tokens (len >= 2) for queries."""
    tokens = [tok for tok in _TOKEN_RE.findall(title.lower()) if len(tok) >= 2]
    return list(dict.fromkeys(tokens))


def normalize_category_path(category_path: Optional[Sequence[Any]] = None) -> List[str]:
    """Return a clean list of category names from the root department to the leaf."""
    if category_path is None:
        return []
    if isinstance(category_path, str):
        raw_segments: Sequence[Any] = [category_path]
    elif isinstance(category_path, (list, tuple)):
        raw_segments = category_path
    else:
        return []

    path: List[str] = []
    for segment in raw_segments:
        if segment is None:
            continue
        name = " ".join(str(segment).split()).strip()
        if name:
            path.append(name)
    return path


def merge_category_path(
    existing: Optional[Sequence[Any]],
    candidate: Optional[Sequence[Any]],
) -> List[str]:
    """Keep the existing path, replacing it only when the candidate is a deeper refinement.

    A product can appear in several categories (including shallow department
    listings and promotional aisles). A deeper path that starts with the
    existing path is more specific and therefore preferred; otherwise the first
    meaningful path is kept.
    """
    current = normalize_category_path(existing)
    incoming = normalize_category_path(candidate)
    if not incoming:
        return current
    if not current:
        return incoming
    if len(incoming) > len(current) and [
        segment.casefold() for segment in incoming[: len(current)]
    ] == [segment.casefold() for segment in current]:
        return incoming
    return current


def parse_price(raw_price: Any) -> Optional[float]:
    """Parse a float price from strings like '$4.99' or numeric values."""
    if raw_price is None or isinstance(raw_price, bool):
        return None
    if isinstance(raw_price, (int, float)):
        return round(float(raw_price), 2)

    text = str(raw_price).strip()
    if not text:
        return None
    match = _PRICE_RE.search(text)
    if not match:
        return None
    try:
        return round(float(match.group(1).replace(",", "")), 2)
    except ValueError:
        return None


def stable_product_id(
    store_slug: str,
    line_id: Optional[Any],
    normalized_title: str,
) -> str:
    """Build `{storeSlug}_{id}` from an upstream product ID or SHA-256 of normalized title."""
    if line_id is not None and str(line_id).strip():
        cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(line_id).strip()).strip("-")
        if cleaned:
            return f"{store_slug}_{cleaned}"

    digest = hashlib.sha256(normalized_title.encode("utf-8")).hexdigest()
    return f"{store_slug}_{digest}"


def normalize_product(
    *,
    store_slug: str,
    title: str,
    price: Optional[float],
    line_id: Optional[Any] = None,
    unit_text: str = "",
    unit_price_text: str = "",
    image_url: str = "",
    base_url: str = "",
    category_path: Optional[Sequence[Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Normalize extracted product fields into the canonical snapshot item schema."""
    clean_title = " ".join(title.split()).strip()
    if not clean_title or price is None:
        return None

    abs_image = ""
    if image_url:
        abs_image = urljoin(base_url, image_url.strip()) if base_url else image_url.strip()

    return {
        "id": stable_product_id(store_slug, line_id, clean_title),
        "title": clean_title,
        "price": float(price),
        "unitText": " ".join(unit_text.split()).strip(),
        "unitPriceText": " ".join(unit_price_text.split()).strip(),
        "imageUrl": abs_image,
        "categoryPath": normalize_category_path(category_path),
        "searchTokens": build_search_tokens(clean_title),
    }


class BaseSupermarketScraper(ABC):
    """Base interface implemented by each supermarket chain scraper."""

    chain: str = ""

    def __enter__(self) -> "BaseSupermarketScraper":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        """Release any resources held by the scraper."""

    @abstractmethod
    def scrape_store(
        self,
        store_slug: str,
        max_aisles: Optional[int] = None,
    ) -> StoreScrapeResult:
        """Scrape product listings for one store slug in this chain."""
