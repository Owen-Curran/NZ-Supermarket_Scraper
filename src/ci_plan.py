"""GitHub Actions matrix planner for NZ Supermarket scraper daily runs."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

from src.config import BASE_DIR, DEFAULT_CHAIN, load_stores, normalize_chain_name
from src.main import resolve_target_stores
from src.scrapers import get_chain

DEFAULT_AUTO_SHARDS = 20
AUTO_SHARD_MIN_STORES = 6
MAX_SHARDS = 20


def parse_bool(raw: str) -> bool:
    """Parse common truthy strings into a boolean."""
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _format_stores_file_output(stores_path: Path) -> str:
    """Format stores_file path for CI outputs using forward slashes when inside repo."""
    try:
        return stores_path.resolve().relative_to(BASE_DIR.resolve()).as_posix()
    except ValueError:
        return str(stores_path)


def build_scrape_plan(
    all_stores: Dict[str, str],
    *,
    chain: str = DEFAULT_CHAIN,
    stores_file: Optional[str] = None,
    input_stores: str = "",
    var_stores: str = "",
    input_shards: str = "",
    var_shards: str = "",
    input_max_aisles: str = "",
    input_dry_run: str = "false",
) -> Dict[str, Any]:
    """Resolve target stores, shard count, and run flags for CI execution."""
    normalized_chain = normalize_chain_name(chain)
    resolved_stores_file = (stores_file or "").strip() or f"stores/{normalized_chain}.json"

    raw_stores = input_stores.strip() or var_stores.strip()
    if raw_stores.lower() in {"", "all", "*"}:
        target = all_stores
        stores_arg = ""
        mode = "all"
    else:
        target = resolve_target_stores(all_stores, [raw_stores])
        stores_arg = ",".join(target.keys())
        mode = "specific"

    if not target:
        raise ValueError("No target stores configured to scrape.")

    raw_shards = input_shards.strip() or var_shards.strip()
    if raw_shards:
        try:
            parsed_shards = int(raw_shards)
        except ValueError as exc:
            raise ValueError(f"Invalid shard count '{raw_shards}': must be an integer >= 1.") from exc
        if parsed_shards < 1:
            raise ValueError(f"Invalid shard count '{raw_shards}': must be >= 1.")
        shard_count = min(parsed_shards, MAX_SHARDS, len(target))
    else:
        shard_count = (
            1
            if len(target) < AUTO_SHARD_MIN_STORES
            else min(DEFAULT_AUTO_SHARDS, len(target))
        )

    raw_max = input_max_aisles.strip()
    if raw_max:
        try:
            parsed_max = int(raw_max)
        except ValueError as exc:
            raise ValueError(f"Invalid max_aisles '{raw_max}': must be an integer >= 1.") from exc
        if parsed_max < 1:
            raise ValueError(f"Invalid max_aisles '{raw_max}': must be >= 1.")
        max_aisles = str(parsed_max)
    else:
        max_aisles = ""

    return {
        "chain": normalized_chain,
        "stores_file": resolved_stores_file,
        "mode": mode,
        "stores_arg": stores_arg,
        "store_count": len(target),
        "shard_count": shard_count,
        "shards": list(range(shard_count)),
        "max_aisles": max_aisles,
        "dry_run": parse_bool(input_dry_run),
    }


def _write_github_output(path: Path, plan: Dict[str, Any]) -> None:
    """Append workflow step outputs to GITHUB_OUTPUT."""
    lines = [
        f"chain={plan['chain']}",
        f"stores_file={plan['stores_file']}",
        f"shards_json={json.dumps(plan['shards'])}",
        f"shard_count={plan['shard_count']}",
        f"stores_arg={plan['stores_arg']}",
        f"store_count={plan['store_count']}",
        f"max_aisles={plan['max_aisles']}",
        f"dry_run={'true' if plan['dry_run'] else 'false'}",
        f"mode={plan['mode']}",
    ]
    with path.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def _write_step_summary(path: Path, plan: Dict[str, Any]) -> None:
    """Append a concise Markdown run summary table to GITHUB_STEP_SUMMARY."""
    stores_display = (
        f"All ({plan['store_count']} stores)"
        if plan["mode"] == "all"
        else f"`{plan['stores_arg']}` ({plan['store_count']} store(s))"
    )
    aisles_display = plan["max_aisles"] or ("2 (dry-run default)" if plan["dry_run"] else "All")
    lines = [
        "### NZ Supermarket Scraper Daily Plan",
        "",
        "| Setting | Value |",
        "| :--- | :--- |",
        f"| Chain | `{plan['chain']}` |",
        f"| Mode | `{plan['mode']}` |",
        f"| Stores | {stores_display} |",
        f"| Parallel Shards | {plan['shard_count']} |",
        f"| Max Aisles / Store | {aisles_display} |",
        f"| Dry Run | `{'true' if plan['dry_run'] else 'false'}` |",
        "",
    ]
    with path.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines))


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entry point for GitHub Actions matrix planning."""
    parser = argparse.ArgumentParser(description="Build CI matrix scrape plan.")
    parser.add_argument(
        "--chain",
        default=None,
        help="Supermarket chain slug (defaults to INPUT_CHAIN, VAR_CHAIN, or 'freshchoice').",
    )
    parser.add_argument(
        "--stores-file",
        type=Path,
        default=None,
        help="Optional path to a stores JSON file (defaults to stores/<chain>.json).",
    )
    args = parser.parse_args(argv)

    raw_chain = (
        args.chain
        or os.getenv("INPUT_CHAIN", "")
        or os.getenv("VAR_CHAIN", "")
        or DEFAULT_CHAIN
    ).strip()

    try:
        chain_spec = get_chain(raw_chain)
        env_stores_file = os.getenv("STORES_FILE", "").strip()
        stores_path = args.stores_file or (
            Path(env_stores_file) if env_stores_file else chain_spec.stores_file
        )
        all_stores = load_stores(stores_path=stores_path)
        plan = build_scrape_plan(
            all_stores,
            chain=chain_spec.name,
            stores_file=_format_stores_file_output(stores_path),
            input_stores=os.getenv("INPUT_STORES", ""),
            var_stores=os.getenv("VAR_STORES", ""),
            input_shards=os.getenv("INPUT_SHARDS", ""),
            var_shards=os.getenv("VAR_SHARDS", ""),
            input_max_aisles=os.getenv("INPUT_MAX_AISLES", ""),
            input_dry_run=os.getenv("INPUT_DRY_RUN", "false"),
        )
    except (FileNotFoundError, ValueError) as exc:
        print(f"Error building scrape plan: {exc}", file=sys.stderr)
        return 2

    github_output = os.getenv("GITHUB_OUTPUT", "").strip()
    if github_output:
        _write_github_output(Path(github_output), plan)

    github_summary = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if github_summary:
        _write_step_summary(Path(github_summary), plan)

    print(json.dumps(plan, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
