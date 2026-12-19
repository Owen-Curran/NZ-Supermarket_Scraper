"""GitHub Actions matrix planner for NZ Supermarket scraper daily runs."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from src.config import BASE_DIR, DEFAULT_CHAIN, load_stores, normalize_chain_name
from src.main import resolve_target_stores
from src.scrapers import get_chain, list_chains

DEFAULT_AUTO_SHARDS = 20
AUTO_SHARD_MIN_STORES = 6
MAX_SHARDS = 20
BOTH_CHAINS = "both"
ALL_CHAIN_VALUES = frozenset({BOTH_CHAINS, "all", "*"})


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


def _requested_store_slugs(raw_stores: str) -> List[str]:
    """Split and deduplicate a comma-separated store selector."""
    slugs: List[str] = []
    for raw in raw_stores.split(","):
        slug = raw.strip().lower()
        if slug:
            slugs.append(slug)
    return list(dict.fromkeys(slugs))


def build_multi_chain_plan(
    stores_by_chain: Mapping[str, Dict[str, str]],
    *,
    stores_files: Optional[Mapping[str, str]] = None,
    input_stores: str = "",
    var_stores: str = "",
    input_shards: str = "",
    var_shards: str = "",
    input_max_aisles: str = "",
    input_dry_run: str = "false",
) -> Dict[str, Any]:
    """Build one matrix plan containing every selected supermarket chain.

    A specific store selector is matched against each chain's own directory:
    a slug shared by both chains selects the store in both, while a slug unique
    to one chain skips the other chain. A selector with no match in any chain
    is an error.
    """
    raw_stores = input_stores.strip() or var_stores.strip()
    requested = _requested_store_slugs(raw_stores)
    select_all = not requested or any(
        slug in {"all", "*"} for slug in requested
    )

    all_known_slugs = set()
    for stores in stores_by_chain.values():
        all_known_slugs.update(stores)
    if not select_all:
        unknown = [slug for slug in requested if slug not in all_known_slugs]
        if unknown:
            valid = ", ".join(sorted(all_known_slugs))
            raise ValueError(
                f"Unknown store slug(s) for the selected chains: {', '.join(unknown)}. "
                f"Valid options: {valid}"
            )

    plans: List[Dict[str, Any]] = []
    for chain, all_stores in stores_by_chain.items():
        chain_input_stores = ""
        if not select_all:
            matching = [slug for slug in requested if slug in all_stores]
            if not matching:
                continue
            chain_input_stores = ",".join(matching)

        plan = build_scrape_plan(
            all_stores,
            chain=chain,
            stores_file=(stores_files or {}).get(chain),
            input_stores=chain_input_stores,
            input_shards=input_shards,
            var_shards=var_shards,
            input_max_aisles=input_max_aisles,
            input_dry_run=input_dry_run,
        )
        plans.append(plan)

    if not plans:
        raise ValueError("No target stores configured to scrape.")

    return {
        "chain": BOTH_CHAINS,
        "chains": [plan["chain"] for plan in plans],
        "plans": plans,
        "stores_file": "",
        "mode": "all" if select_all else "specific",
        "stores_arg": "",
        "store_count": sum(plan["store_count"] for plan in plans),
        "shard_count": sum(plan["shard_count"] for plan in plans),
        "shards": [
            shard for plan in plans for shard in plan["shards"]
        ],
        "max_aisles": plans[0]["max_aisles"],
        "dry_run": plans[0]["dry_run"],
    }


def build_scrape_matrix(plans: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Expand per-chain plans into a GitHub Actions job matrix."""
    matrix: List[Dict[str, Any]] = []
    for plan in plans:
        for shard_index in plan["shards"]:
            matrix.append(
                {
                    "chain": plan["chain"],
                    "shard_index": shard_index,
                    "shard_count": plan["shard_count"],
                    "stores_arg": plan["stores_arg"],
                    "max_aisles": plan["max_aisles"],
                    "dry_run": "true" if plan["dry_run"] else "false",
                }
            )
    return matrix


def _write_github_output(path: Path, plan: Dict[str, Any]) -> None:
    """Append workflow step outputs to GITHUB_OUTPUT."""
    plans = plan.get("plans") or [plan]
    matrix = build_scrape_matrix(plans)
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
        f"chains_json={json.dumps([item['chain'] for item in plans], separators=(',', ':'))}",
        f"scrape_matrix_json={json.dumps(matrix, separators=(',', ':'))}",
    ]
    with path.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def _write_step_summary(path: Path, plan: Dict[str, Any]) -> None:
    """Append a concise Markdown run summary table to GITHUB_STEP_SUMMARY."""
    if "plans" in plan:
        _write_multi_chain_step_summary(path, plan)
        return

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


def _write_multi_chain_step_summary(path: Path, plan: Dict[str, Any]) -> None:
    """Append a per-chain summary for an all-chains plan."""
    lines = [
        "### NZ Supermarket Scraper Daily Plan",
        "",
        "| Chain | Stores | Parallel Shards | Stores Filter |",
        "| :--- | :--- | :--- | :--- |",
    ]
    for item in plan["plans"]:
        stores_display = (
            f"All ({item['store_count']} stores)"
            if item["mode"] == "all"
            else f"`{item['stores_arg']}` ({item['store_count']} store(s))"
        )
        lines.append(
            f"| `{item['chain']}` | {stores_display} | "
            f"{item['shard_count']} | `{item['mode']}` |"
        )
    aisles_display = plan["max_aisles"] or (
        "2 (dry-run default)" if plan["dry_run"] else "All"
    )
    lines.extend(
        [
            "",
            f"- Max aisles per store: {aisles_display}",
            f"- Dry run: `{'true' if plan['dry_run'] else 'false'}`",
            f"- Total shards: {plan['shard_count']}",
            "",
        ]
    )
    with path.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines))


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entry point for GitHub Actions matrix planning."""
    parser = argparse.ArgumentParser(description="Build CI matrix scrape plan.")
    parser.add_argument(
        "--chain",
        default=None,
        help=(
            "Supermarket chain slug, or 'both' for every registered chain "
            "(defaults to INPUT_CHAIN, VAR_CHAIN, or 'freshchoice')."
        ),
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
        if raw_chain.lower() in ALL_CHAIN_VALUES:
            if args.stores_file is not None or os.getenv("STORES_FILE", "").strip():
                raise ValueError(
                    "--stores-file / STORES_FILE cannot be used when scraping all chains."
                )
            stores_files = {}
            stores_by_chain = {}
            for chain_name in list_chains():
                chain_spec = get_chain(chain_name)
                stores_by_chain[chain_name] = load_stores(chain_spec.stores_file)
                stores_files[chain_name] = _format_stores_file_output(
                    chain_spec.stores_file
                )
            plan = build_multi_chain_plan(
                stores_by_chain,
                stores_files=stores_files,
                input_stores=os.getenv("INPUT_STORES", ""),
                var_stores=os.getenv("VAR_STORES", ""),
                input_shards=os.getenv("INPUT_SHARDS", ""),
                var_shards=os.getenv("VAR_SHARDS", ""),
                input_max_aisles=os.getenv("INPUT_MAX_AISLES", ""),
                input_dry_run=os.getenv("INPUT_DRY_RUN", "false"),
            )
        else:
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
