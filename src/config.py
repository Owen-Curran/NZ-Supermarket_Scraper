"""Configuration constants and store loaders for NZ Supermarket scraper."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Dict, Optional

import httpx
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

DEFAULT_CHAIN = "freshchoice"
STORES_DIR = BASE_DIR / "stores"
_CHAIN_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def normalize_chain_name(chain: str) -> str:
    """Validate and normalize a supermarket chain slug (e.g. 'freshchoice')."""
    normalized = chain.strip().lower()
    if not normalized or not _CHAIN_SLUG_RE.match(normalized):
        raise ValueError(
            f"Invalid chain name {chain!r}: must start with [a-z0-9] and contain only [a-z0-9_-]."
        )
    return normalized


def get_stores_file(chain: str = DEFAULT_CHAIN) -> Path:
    """Return the store registry JSON path (`stores/<chain>.json`) for a chain."""
    return STORES_DIR / f"{normalize_chain_name(chain)}.json"


STORES_FILE = get_stores_file(DEFAULT_CHAIN)
DEFAULT_OUT_DIR = BASE_DIR / "out"

BASKT_LOCATIONS_URL = os.getenv(
    "BASKT_LOCATIONS_URL", "https://baskt.nz/api/v1/locations"
)
EXCLUDED_STORE_SLUGS = frozenset({"richmond"})

BRANCH_DISPLAY_OVERRIDES: Dict[str, str] = {
    "bormanroad": "FreshChoice Borman Road",
    "cannonscreek": "FreshChoice Cannons Creek",
    "citymarket": "FreshChoice City Market",
    "cubastreet": "FreshChoice Cuba Street",
    "flatbush": "FreshChoice Flat Bush",
    "gleneden": "FreshChoice Glen Eden",
    "greenisland": "FreshChoice Green Island",
    "halfmoonbay": "FreshChoice Half Moon Bay",
    "kellyroad": "FreshChoice Kelly Road",
    "lakehawea": "FreshChoice Lake Hawea",
    "mangerebridge": "FreshChoice Mangere Bridge",
    "nelsoncity": "FreshChoice Nelson City",
    "pyespa": "FreshChoice Pyes Pa",
    "teanau": "FreshChoice Te Anau",
    "teawamutu": "FreshChoice Te Awamutu",
    "tengae": "FreshChoice Te Ngae",
}

STORE_URL_TEMPLATE = "https://{store_slug}.store.freshchoice.co.nz"


def _env_value(name: str, default: str) -> str:
    """Read a non-empty environment override (GitHub sets unset variables to "")."""
    value = os.getenv(name)
    return value.strip() if value and value.strip() else default


def _env_float(name: str, default: float) -> float:
    raw = _env_value(name, str(default))
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc


def _env_bool(name: str, default: bool) -> bool:
    raw = _env_value(name, "true" if default else "false").lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be true or false, got {raw!r}")


MIN_REQUEST_DELAY_SECONDS = _env_float("MIN_REQUEST_DELAY_SECONDS", 1.2)
MAX_REQUEST_DELAY_SECONDS = _env_float("MAX_REQUEST_DELAY_SECONDS", 2.5)
INTER_STORE_DELAY_SECONDS = _env_float("INTER_STORE_DELAY_SECONDS", 15.0)
REQUEST_TIMEOUT_SECONDS = _env_float("REQUEST_TIMEOUT_SECONDS", 30.0)

# Cloudflare's managed challenge is reliable in a real, visible Chrome window. A
# headed window is therefore the default; Linux CI runs it under Xvfb.
SCRAPER_HEADLESS = _env_bool("SCRAPER_HEADLESS", False)
SCRAPER_BROWSER_CHANNEL = _env_value("SCRAPER_BROWSER_CHANNEL", "chrome")
SCRAPER_USER_DATA_DIR = _env_value("SCRAPER_USER_DATA_DIR", "")
SCRAPER_TEMP_DIR = _env_value("SCRAPER_TEMP_DIR", str(BASE_DIR / ".tmp"))
CLOUDFLARE_CHALLENGE_TIMEOUT_SECONDS = _env_float(
    "CLOUDFLARE_CHALLENGE_TIMEOUT_SECONDS", 90.0
)

# Optional FreshChoice account. Signing in lets the site show age-restricted
# categories (alcohol and tobacco) once a date of birth is saved to the account.
SCRAPER_ACCOUNT_EMAIL = _env_value("SCRAPER_ACCOUNT_EMAIL", "")
SCRAPER_ACCOUNT_PASSWORD = _env_value("SCRAPER_ACCOUNT_PASSWORD", "")

# Optional sticky proxy. Residential/ISP IPs greatly reduce challenge frequency
# when the scraper is deployed on a datacenter runner.
SCRAPER_PROXY_SERVER = _env_value("SCRAPER_PROXY_SERVER", "")
SCRAPER_PROXY_USERNAME = _env_value("SCRAPER_PROXY_USERNAME", "")
SCRAPER_PROXY_PASSWORD = _env_value("SCRAPER_PROXY_PASSWORD", "")

DRY_RUN_MAX_AISLES = 2


def load_stores(stores_path: Path = STORES_FILE) -> Dict[str, str]:
    """Load storeSlug -> branchName mapping from stores.json."""
    if not stores_path.exists():
        raise FileNotFoundError(f"Stores configuration not found: {stores_path}")

    with stores_path.open("r", encoding="utf-8") as handle:
        raw = json.load(handle)

    if isinstance(raw, dict):
        return {str(slug).strip(): str(name).strip() for slug, name in raw.items()}

    if isinstance(raw, list):
        stores: Dict[str, str] = {}
        for entry in raw:
            if isinstance(entry, dict) and "slug" in entry and "name" in entry:
                stores[str(entry["slug"]).strip()] = str(entry["name"]).strip()
        return stores

    raise ValueError(f"Unsupported stores.json format in {stores_path}")


def load_chain_stores(
    chain: str = DEFAULT_CHAIN,
    stores_path: Optional[Path] = None,
) -> Dict[str, str]:
    """Load storeSlug -> branchName mapping for a chain (or explicit path)."""
    return load_stores(stores_path or get_stores_file(chain))


def format_branch_name(slug: str, raw_name: str = "") -> str:
    """Format a FreshChoice branch display name from a location slug or API name."""
    cleaned_slug = slug.strip().lower()
    if cleaned_slug in BRANCH_DISPLAY_OVERRIDES:
        return BRANCH_DISPLAY_OVERRIDES[cleaned_slug]

    candidate = raw_name.strip()
    if candidate and candidate.lower() != cleaned_slug:
        return (
            candidate
            if candidate.lower().startswith("freshchoice")
            else f"FreshChoice {candidate}"
        )

    words = cleaned_slug.replace("-", " ").title()
    return f"FreshChoice {words}"


def fetch_active_freshchoice_stores(
    url: str = BASKT_LOCATIONS_URL,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
    transport: Optional[httpx.BaseTransport] = None,
) -> Dict[str, str]:
    """Discover active NZ FreshChoice stores from the Baskt locations API."""
    with httpx.Client(timeout=timeout, follow_redirects=True, transport=transport) as client:
        response = client.get(url)
        response.raise_for_status()
        payload = response.json()

    locations = payload.get("data", {}).get("locations", [])
    stores: Dict[str, str] = {}
    for entry in locations:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("chain", "")).strip().lower() != "freshchoice":
            continue
        if entry.get("active") is not True:
            continue

        slug = str(entry.get("slug") or "").strip().lower()
        if not slug or slug in EXCLUDED_STORE_SLUGS:
            continue

        raw_name = str(entry.get("name") or "")
        stores[slug] = format_branch_name(slug, raw_name)

    return dict(sorted(stores.items()))


def sync_stores_file(
    stores_path: Path = STORES_FILE,
    url: str = BASKT_LOCATIONS_URL,
    transport: Optional[httpx.BaseTransport] = None,
) -> Dict[str, str]:
    """Fetch active NZ FreshChoice stores and write them to stores.json."""
    stores = fetch_active_freshchoice_stores(url=url, transport=transport)
    if not stores:
        raise ValueError(f"No active FreshChoice stores returned by {url}")

    stores_path.parent.mkdir(parents=True, exist_ok=True)
    with stores_path.open("w", encoding="utf-8") as handle:
        json.dump(stores, handle, indent=2)
        handle.write("\n")

    return stores


sync_freshchoice_stores_file = sync_stores_file


def sync_newworld_stores_file(
    stores_path: Optional[Path] = None,
) -> Dict[str, str]:
    """Refresh stores/newworld.json via the public New World store API."""
    # Imported lazily to avoid a config <-> scrapers circular import.
    from src.scrapers.newworld import sync_newworld_stores_file as _sync

    return _sync(stores_path or get_stores_file("newworld"))


def sync_paknsave_stores_file(
    stores_path: Optional[Path] = None,
) -> Dict[str, str]:
    """Refresh stores/paknsave.json via the public Pak'nSave store API."""
    # Imported lazily to avoid a config <-> scrapers circular import.
    from src.scrapers.paknsave import sync_paknsave_stores_file as _sync

    return _sync(stores_path or get_stores_file("paknsave"))
