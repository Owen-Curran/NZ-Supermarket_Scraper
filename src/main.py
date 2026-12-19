"""CLI entry point for NZ Supermarket scraper."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from src.config import (
    BASE_DIR,
    DEFAULT_CHAIN,
    DEFAULT_OUT_DIR,
    DRY_RUN_MAX_AISLES,
    INTER_STORE_DELAY_SECONDS,
    load_stores,
    normalize_chain_name,
)
from src.r2_sync import R2Sync, format_utc_iso, write_local_index, write_local_snapshot
from src.scrapers import create_scraper, get_chain, list_chains


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(
        description="Crawl configured NZ supermarket stores and upload snapshots to Cloudflare R2."
    )
    parser.add_argument(
        "--chain",
        default=DEFAULT_CHAIN,
        help="Supermarket chain to scrape (default: freshchoice).",
    )
    parser.add_argument(
        "--list-chains",
        action="store_true",
        help="Print registered supermarket chains as JSON and exit.",
    )
    parser.add_argument(
        "--sync-stores",
        action="store_true",
        help="Refresh stores/<chain>.json from the chain's configured store directory source.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Write gzipped `.json.gz` previews to `out/<chain>/` without uploading to Cloudflare R2.",
    )
    parser.add_argument(
        "--store",
        action="append",
        dest="stores",
        help="Filter to specific store slug(s) from the chain's stores JSON (repeatable or comma-separated, or 'all').",
    )
    parser.add_argument(
        "--stores-file",
        type=Path,
        default=None,
        help="Optional path to a stores JSON file (defaults to stores/<chain>.json).",
    )
    parser.add_argument(
        "--max-aisles",
        type=int,
        default=None,
        help="Maximum category/aisle URLs to crawl per store (defaults to 2 during --dry-run).",
    )
    parser.add_argument(
        "--shard-index",
        type=int,
        default=0,
        help="Zero-based shard index when splitting stores across workers (default: 0).",
    )
    parser.add_argument(
        "--shard-count",
        type=int,
        default=1,
        help="Total number of shards (default: 1).",
    )
    parser.add_argument(
        "--skip-index",
        action="store_true",
        help="Skip updating stores/<chain>/index.json (or out/<chain>/index.json) at the end of the scrape.",
    )
    parser.add_argument(
        "--index-out",
        type=Path,
        default=None,
        help="Write this run's index updates dict to a JSON file for later merging.",
    )
    parser.add_argument(
        "--merge-index-dir",
        type=Path,
        default=None,
        help="Merge shard index JSON files under this directory into R2 stores/<chain>/index.json (or out/<chain>/index.json with --dry-run) and exit.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging verbosity (default: INFO).",
    )
    return parser.parse_args(argv)


def resolve_target_stores(
    all_stores: Dict[str, str],
    requested: Optional[List[str]],
) -> Dict[str, str]:
    """Select requested stores from a chain's stores JSON or return all configured stores."""
    if not requested:
        return all_stores

    slugs: List[str] = []
    for raw in requested:
        for part in raw.split(","):
            slug = part.strip().lower()
            if slug:
                slugs.append(slug)

    if not slugs or any(slug in {"all", "*"} for slug in slugs):
        return all_stores

    unknown = [slug for slug in slugs if slug not in all_stores]
    if unknown:
        valid = ", ".join(sorted(all_stores.keys()))
        raise ValueError(f"Unknown store slug(s): {', '.join(unknown)}. Valid options: {valid}")

    return {slug: all_stores[slug] for slug in dict.fromkeys(slugs)}


def select_shard_stores(
    stores: Dict[str, str],
    shard_index: int,
    shard_count: int,
) -> Dict[str, str]:
    """Deterministically partition stores across shards using round-robin ordering."""
    if shard_count < 1:
        raise ValueError(f"--shard-count must be >= 1, got {shard_count}")
    if shard_index < 0 or shard_index >= shard_count:
        raise ValueError(
            f"--shard-index must be between 0 and {shard_count - 1}, got {shard_index}"
        )
    if shard_count == 1:
        return dict(stores)

    ordered = sorted(stores.items())
    return dict(
        item for idx, item in enumerate(ordered) if idx % shard_count == shard_index
    )


def load_index_updates_from_dir(
    index_dir: Path,
    chain: Optional[str] = None,
) -> Dict[str, Dict[str, Any]]:
    """Load and merge per-shard index update JSON files under index_dir."""
    if not index_dir.exists():
        return {}

    target_chain = normalize_chain_name(chain) if chain is not None else None
    logger = logging.getLogger(__name__)
    merged: Dict[str, Dict[str, Any]] = {}

    for json_path in sorted(index_dir.rglob("*.json")):
        try:
            payload = json.loads(json_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Skipping unreadable shard index file %s: %s", json_path, exc)
            continue

        if not isinstance(payload, dict):
            logger.warning("Skipping non-object shard index file %s.", json_path)
            continue

        raw_stores = payload.get("stores")
        if isinstance(raw_stores, dict) and "storeSlug" not in raw_stores:
            entries = raw_stores
        else:
            entries = payload

        for slug, entry in entries.items():
            if not isinstance(entry, dict) or "storeSlug" not in entry:
                continue
            entry_chain = entry.get("chain")
            if (
                target_chain is not None
                and entry_chain is not None
                and str(entry_chain).strip().lower() != target_chain
            ):
                continue
            key = str(slug)
            existing = merged.get(key)
            if existing is None or str(entry.get("updatedAt", "")) >= str(
                existing.get("updatedAt", "")
            ):
                merged[key] = dict(entry)

    return dict(sorted(merged.items()))


def _write_index_updates_file(
    index_out: Path,
    index_updates: Dict[str, Dict[str, Any]],
) -> None:
    """Atomically write a shard's index updates mapping to disk."""
    index_out.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = index_out.with_name(f".{index_out.name}.tmp")
    tmp_path.write_text(json.dumps(index_updates, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(index_out)


def _format_stores_file_display(stores_file: Path) -> str:
    try:
        return stores_file.relative_to(BASE_DIR).as_posix()
    except ValueError:
        return str(stores_file)


def main(
    argv: Optional[Sequence[str]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> int:
    """Run supermarket scraping and export gzipped store snapshots to R2 or local `out/<chain>/`."""
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    logger = logging.getLogger(__name__)

    if args.list_chains:
        chains_payload = []
        for chain_name in list_chains():
            spec = get_chain(chain_name)
            chains_payload.append(
                {
                    "name": spec.name,
                    "displayName": spec.display_name,
                    "storesFile": _format_stores_file_display(spec.stores_file),
                    "supportsStoreSync": spec.sync_stores_fn is not None,
                }
            )
        print(json.dumps(chains_payload, indent=2))
        return 0

    try:
        chain_spec = get_chain(args.chain)
    except ValueError as exc:
        logger.error("%s", exc)
        return 2

    if args.merge_index_dir is not None:
        merged = load_index_updates_from_dir(
            args.merge_index_dir, chain=chain_spec.name
        )
        if not merged:
            logger.warning(
                "No store index updates found under %s for chain '%s'; skipping index manifest upload.",
                args.merge_index_dir,
                chain_spec.name,
            )
            return 0

        run_ts = format_utc_iso()
        if args.dry_run:
            index_path = write_local_index(
                merged,
                out_dir=DEFAULT_OUT_DIR,
                updated_at=run_ts,
                chain=chain_spec.name,
            )
            logger.info(
                "Merged %d store(s) into local index %s.", len(merged), index_path
            )
        else:
            R2Sync(chain=chain_spec.name).upload_index_manifest(
                merged, updated_at=run_ts
            )
            logger.info(
                "Merged %d store(s) into R2 index manifest for '%s'.",
                len(merged),
                chain_spec.name,
            )
        return 0

    stores_path = args.stores_file or chain_spec.stores_file

    if args.sync_stores:
        if chain_spec.sync_stores_fn is None:
            logger.error("Chain '%s' does not support --sync-stores.", chain_spec.name)
            return 2
        synced_stores = chain_spec.sync_stores_fn(stores_path)
        logger.info(
            "Synced %d active %s stores into %s.",
            len(synced_stores),
            chain_spec.display_name,
            stores_path,
        )
        if not (args.dry_run or args.stores or args.max_aisles is not None):
            print(
                json.dumps(
                    {
                        "chain": chain_spec.name,
                        "syncedCount": len(synced_stores),
                        "stores": synced_stores,
                    },
                    indent=2,
                )
            )
            return 0

    all_stores = load_stores(stores_path=stores_path)
    try:
        target_stores = resolve_target_stores(all_stores, args.stores)
        target_stores = select_shard_stores(
            target_stores, args.shard_index, args.shard_count
        )
    except ValueError as exc:
        logger.error("%s", exc)
        return 2

    if args.shard_count > 1:
        logger.info(
            "[%s] Shard %d/%d: %d store(s) assigned.",
            chain_spec.name,
            args.shard_index,
            args.shard_count,
            len(target_stores),
        )

    if not target_stores:
        if args.index_out is not None:
            _write_index_updates_file(args.index_out, {})
        logger.info("No stores assigned to this shard; exiting.")
        return 0

    max_aisles = args.max_aisles
    if max_aisles is None and args.dry_run:
        max_aisles = DRY_RUN_MAX_AISLES

    syncer = None if args.dry_run else R2Sync(chain=chain_spec.name)
    run_ts = format_utc_iso()

    total_items = 0
    uploaded_stores = 0
    had_failures = False
    index_updates: Dict[str, Dict[str, Any]] = {}

    with create_scraper(chain_spec.name) as scraper:
        for idx, (store_slug, branch_name) in enumerate(target_stores.items()):
            if idx > 0 and INTER_STORE_DELAY_SECONDS > 0:
                logger.info(
                    "Sleeping %.1fs before next store '%s'...",
                    INTER_STORE_DELAY_SECONDS,
                    store_slug,
                )
                sleep_fn(INTER_STORE_DELAY_SECONDS)

            logger.info(
                "Scraping %s store '%s' (%s)...",
                chain_spec.display_name,
                store_slug,
                branch_name,
            )
            result = scraper.scrape_store(store_slug, max_aisles=max_aisles)
            total_items += len(result.items)

            if result.backed_off or result.error:
                had_failures = True
                logger.warning(
                    "[%s/%s] Stopped early (backed_off=%s, status=%s, error=%s).",
                    chain_spec.name,
                    store_slug,
                    result.backed_off,
                    result.backoff_status,
                    result.error,
                )

            if args.dry_run:
                out_path, gz_bytes, _payload = write_local_snapshot(
                    store_slug=store_slug,
                    items=result.items,
                    out_dir=DEFAULT_OUT_DIR,
                    updated_at=run_ts,
                    chain=chain_spec.name,
                )
                index_updates[store_slug] = {
                    "chain": chain_spec.name,
                    "storeSlug": store_slug,
                    "branchName": branch_name,
                    "updatedAt": run_ts,
                    "itemCount": len(result.items),
                }
                if args.index_out is not None:
                    _write_index_updates_file(args.index_out, index_updates)
                dry_summary = {
                    "chain": chain_spec.name,
                    "storeSlug": store_slug,
                    "branchName": branch_name,
                    "aislesDiscovered": result.aisles_discovered,
                    "aislesCrawled": result.aisles_crawled,
                    "backedOff": result.backed_off,
                    "backoffStatus": result.backoff_status,
                    "error": result.error,
                    "itemCount": len(result.items),
                    "outputFile": str(out_path),
                    "gzipBytes": gz_bytes,
                    "sampleItems": result.items[:5],
                }
                print(json.dumps(dry_summary, indent=2))
            elif syncer is not None and result.items:
                _key, _gz_bytes, uploaded_ts = syncer.upload_store_snapshot(
                    store_slug=store_slug,
                    items=result.items,
                    updated_at=run_ts,
                )
                uploaded_stores += 1
                index_updates[store_slug] = {
                    "chain": chain_spec.name,
                    "storeSlug": store_slug,
                    "branchName": branch_name,
                    "updatedAt": uploaded_ts,
                    "itemCount": len(result.items),
                }
                if args.index_out is not None:
                    _write_index_updates_file(args.index_out, index_updates)

    if args.index_out is not None:
        _write_index_updates_file(args.index_out, index_updates)
        logger.info("Wrote shard index updates to %s.", args.index_out)

    if index_updates and not args.skip_index:
        if args.dry_run:
            index_path = write_local_index(
                index_updates,
                out_dir=DEFAULT_OUT_DIR,
                updated_at=run_ts,
                chain=chain_spec.name,
            )
            logger.info("Wrote dry-run index manifest to %s.", index_path)
        elif syncer is not None:
            syncer.upload_index_manifest(index_updates, updated_at=run_ts)

    logger.info(
        "Completed %s run across %d store(s): %d item(s) parsed, %d snapshot(s) uploaded to R2.",
        chain_spec.name,
        len(target_stores),
        total_items,
        uploaded_stores,
    )
    if had_failures and total_items == 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
