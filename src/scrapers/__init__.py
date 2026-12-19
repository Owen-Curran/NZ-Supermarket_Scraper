"""Supermarket chain registry for NZ Supermarket scraper."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Type

from src.config import (
    DEFAULT_CHAIN,
    get_stores_file,
    normalize_chain_name,
    sync_freshchoice_stores_file,
    sync_newworld_stores_file,
    sync_paknsave_stores_file,
)
from src.scrapers.base import BaseSupermarketScraper, StoreScrapeResult
from src.scrapers.freshchoice import MyfoodlinkScraper
from src.scrapers.newworld import NewWorldScraper
from src.scrapers.paknsave import PakNSaveScraper


@dataclass(frozen=True)
class ChainSpec:
    """Registration metadata for a supported supermarket chain."""

    name: str
    display_name: str
    stores_file: Path
    scraper_cls: Type[BaseSupermarketScraper]
    sync_stores_fn: Optional[Callable[[Path], Dict[str, str]]] = None


# Register additional supermarket chains here (e.g. "woolworths") once their
# BaseSupermarketScraper subclass and stores/<chain>.json file are added.
CHAINS: Dict[str, ChainSpec] = {
    "freshchoice": ChainSpec(
        name="freshchoice",
        display_name="FreshChoice",
        stores_file=get_stores_file("freshchoice"),
        scraper_cls=MyfoodlinkScraper,
        sync_stores_fn=sync_freshchoice_stores_file,
    ),
    "newworld": ChainSpec(
        name="newworld",
        display_name="New World",
        stores_file=get_stores_file("newworld"),
        scraper_cls=NewWorldScraper,
        sync_stores_fn=sync_newworld_stores_file,
    ),
    "paknsave": ChainSpec(
        name="paknsave",
        display_name="Pak'nSave",
        stores_file=get_stores_file("paknsave"),
        scraper_cls=PakNSaveScraper,
        sync_stores_fn=sync_paknsave_stores_file,
    ),
}


def list_chains() -> List[str]:
    """Return sorted registered supermarket chain slugs."""
    return sorted(CHAINS.keys())


def get_chain(chain: str = DEFAULT_CHAIN) -> ChainSpec:
    """Look up a registered ChainSpec by slug (case-insensitive)."""
    normalized = normalize_chain_name(chain)
    spec = CHAINS.get(normalized)
    if spec is None:
        available = ", ".join(list_chains()) or "<none>"
        raise ValueError(
            f"Unknown supermarket chain {chain!r}. Available chains: {available}"
        )
    return spec


def create_scraper(chain: str = DEFAULT_CHAIN, **kwargs: Any) -> BaseSupermarketScraper:
    """Instantiate the registered scraper class for a supermarket chain."""
    spec = get_chain(chain)
    return spec.scraper_cls(**kwargs)


__all__ = [
    "BaseSupermarketScraper",
    "CHAINS",
    "ChainSpec",
    "DEFAULT_CHAIN",
    "StoreScrapeResult",
    "create_scraper",
    "get_chain",
    "list_chains",
]
