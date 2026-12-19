"""Unit tests for sharding, index merging, and GitHub Actions matrix planning."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.ci_plan import (
    MAX_SHARDS,
    build_multi_chain_plan,
    build_scrape_matrix,
    build_scrape_plan,
    main as ci_plan_main,
)
from src.config import STORES_FILE, get_stores_file, load_stores
from src.main import (
    load_index_updates_from_dir,
    main as cli_main,
    resolve_target_stores,
    select_shard_stores,
)
from src.scrapers.base import StoreScrapeResult


class ResolveTargetStoresTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sample_stores = {
            "avondale": "FreshChoice Avondale",
            "nelsoncity": "FreshChoice Nelson City",
            "queenstown": "FreshChoice Queenstown",
        }

    def test_none_returns_all_stores(self) -> None:
        self.assertEqual(resolve_target_stores(self.sample_stores, None), self.sample_stores)

    def test_single_and_comma_separated_mixed_case(self) -> None:
        selected = resolve_target_stores(
            self.sample_stores, [" NelsonCity, queenstown ", "nelsoncity"]
        )
        self.assertEqual(
            selected,
            {
                "nelsoncity": "FreshChoice Nelson City",
                "queenstown": "FreshChoice Queenstown",
            },
        )

    def test_all_and_wildcard_keywords_return_all(self) -> None:
        self.assertEqual(resolve_target_stores(self.sample_stores, ["ALL"]), self.sample_stores)
        self.assertEqual(resolve_target_stores(self.sample_stores, ["*"]), self.sample_stores)
        self.assertEqual(
            resolve_target_stores(self.sample_stores, ["nelsoncity,all"]),
            self.sample_stores,
        )

    def test_unknown_slug_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            resolve_target_stores(self.sample_stores, ["nonexistent"])


class SelectShardStoresTests(unittest.TestCase):
    def test_real_stores_file_partitions_cleanly_across_four_shards(self) -> None:
        all_stores = load_stores(STORES_FILE)
        self.assertEqual(len(all_stores), 74)

        shards = [select_shard_stores(all_stores, i, 4) for i in range(4)]
        for shard in shards:
            self.assertGreater(len(shard), 0)

        combined: dict[str, str] = {}
        for shard in shards:
            for slug, name in shard.items():
                self.assertNotIn(slug, combined)
                combined[slug] = name

        self.assertEqual(combined, all_stores)

    def test_shard_count_greater_than_store_count_yields_empty_extra_shards(self) -> None:
        stores = {"a": "Store A", "b": "Store B"}
        self.assertEqual(select_shard_stores(stores, 0, 4), {"a": "Store A"})
        self.assertEqual(select_shard_stores(stores, 1, 4), {"b": "Store B"})
        self.assertEqual(select_shard_stores(stores, 2, 4), {})
        self.assertEqual(select_shard_stores(stores, 3, 4), {})

    def test_invalid_shard_parameters_raise_value_error(self) -> None:
        stores = {"a": "Store A"}
        with self.assertRaises(ValueError):
            select_shard_stores(stores, 0, 0)
        with self.assertRaises(ValueError):
            select_shard_stores(stores, -1, 2)
        with self.assertRaises(ValueError):
            select_shard_stores(stores, 2, 2)


class LoadIndexUpdatesFromDirTests(unittest.TestCase):
    def test_missing_directory_returns_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(load_index_updates_from_dir(Path(tmp) / "missing"), {})

    def test_nested_dirs_merge_and_pick_newer_updated_at(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "shard-0").mkdir()
            (root / "shard-1").mkdir()

            (root / "shard-0" / "shard-index-0.json").write_text(
                json.dumps(
                    {
                        "avondale": {
                            "storeSlug": "avondale",
                            "branchName": "FreshChoice Avondale",
                            "updatedAt": "2026-12-05T00:00:00Z",
                            "itemCount": 10,
                        },
                        "nelsoncity": {
                            "storeSlug": "nelsoncity",
                            "branchName": "FreshChoice Nelson City",
                            "updatedAt": "2026-12-05T00:00:00Z",
                            "itemCount": 20,
                        },
                    }
                ),
                encoding="utf-8",
            )
            (root / "shard-1" / "shard-index-1.json").write_text(
                json.dumps(
                    {
                        "stores": {
                            "nelsoncity": {
                                "storeSlug": "nelsoncity",
                                "branchName": "FreshChoice Nelson City",
                                "updatedAt": "2026-12-05T01:00:00Z",
                                "itemCount": 25,
                            },
                            "queenstown": {
                                "storeSlug": "queenstown",
                                "branchName": "FreshChoice Queenstown",
                                "updatedAt": "2026-12-05T00:30:00Z",
                                "itemCount": 15,
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            # Invalid JSON file should be skipped gracefully.
            (root / "bad.json").write_text("{not valid json", encoding="utf-8")

            merged = load_index_updates_from_dir(root)
            self.assertEqual(list(merged.keys()), ["avondale", "nelsoncity", "queenstown"])
            self.assertEqual(merged["nelsoncity"]["itemCount"], 25)
            self.assertEqual(merged["nelsoncity"]["updatedAt"], "2026-12-05T01:00:00Z")


class CiPlanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.all_stores = load_stores(STORES_FILE)

    def test_blank_scrape_stores_selects_all_with_auto_twenty_shards(self) -> None:
        plan = build_scrape_plan(self.all_stores)
        self.assertEqual(plan["mode"], "all")
        self.assertEqual(plan["stores_arg"], "")
        self.assertEqual(plan["store_count"], 74)
        self.assertEqual(plan["shard_count"], 20)
        self.assertEqual(plan["shards"], list(range(20)))
        self.assertFalse(plan["dry_run"])

    def test_specific_stores_uses_single_shard_by_default(self) -> None:
        plan = build_scrape_plan(self.all_stores, var_stores="nelsoncity,queenstown")
        self.assertEqual(plan["mode"], "specific")
        self.assertEqual(plan["stores_arg"], "nelsoncity,queenstown")
        self.assertEqual(plan["store_count"], 2)
        self.assertEqual(plan["shard_count"], 1)
        self.assertEqual(plan["shards"], [0])

    def test_input_stores_all_overrides_var_stores(self) -> None:
        plan = build_scrape_plan(
            self.all_stores,
            input_stores="all",
            var_stores="nelsoncity",
        )
        self.assertEqual(plan["mode"], "all")
        self.assertEqual(plan["stores_arg"], "")
        self.assertEqual(plan["store_count"], 74)
        self.assertEqual(plan["shard_count"], 20)

    def test_explicit_shards_clamped_and_validated(self) -> None:
        plan_eight = build_scrape_plan(self.all_stores, input_shards="8")
        self.assertEqual(plan_eight["shard_count"], 8)
        self.assertEqual(plan_eight["shards"], list(range(8)))

        self.assertEqual(MAX_SHARDS, 20)
        plan_clamped_max = build_scrape_plan(self.all_stores, input_shards="99")
        self.assertEqual(plan_clamped_max["shard_count"], MAX_SHARDS)

        plan_clamped_stores = build_scrape_plan(
            self.all_stores, var_stores="nelsoncity,queenstown", input_shards="8"
        )
        self.assertEqual(plan_clamped_stores["shard_count"], 2)

        with self.assertRaises(ValueError):
            build_scrape_plan(self.all_stores, input_shards="0")
        with self.assertRaises(ValueError):
            build_scrape_plan(self.all_stores, input_shards="abc")
        with self.assertRaises(ValueError):
            build_scrape_plan(self.all_stores, input_max_aisles="0")
        with self.assertRaises(ValueError):
            build_scrape_plan(self.all_stores, input_max_aisles="xyz")
        with self.assertRaises(ValueError):
            build_scrape_plan(self.all_stores, var_stores="invalid-slug")

    def test_main_writes_github_output_and_step_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            gh_output = tmp_path / "github_output.txt"
            gh_summary = tmp_path / "github_summary.md"

            env_updates = {
                "VAR_STORES": "nelsoncity,queenstown",
                "INPUT_STORES": "",
                "INPUT_SHARDS": "",
                "VAR_SHARDS": "",
                "INPUT_MAX_AISLES": "2",
                "INPUT_DRY_RUN": "true",
                "GITHUB_OUTPUT": str(gh_output),
                "GITHUB_STEP_SUMMARY": str(gh_summary),
            }
            buf = io.StringIO()
            with patch.dict(os.environ, env_updates, clear=False), redirect_stdout(buf):
                rc = ci_plan_main(["--stores-file", str(STORES_FILE)])

            self.assertEqual(rc, 0)
            output_text = gh_output.read_text(encoding="utf-8")
            self.assertIn("chain=freshchoice", output_text)
            self.assertIn("stores_file=stores/freshchoice.json", output_text)
            self.assertIn("shards_json=[0]", output_text)
            self.assertIn("shard_count=1", output_text)
            self.assertIn("stores_arg=nelsoncity,queenstown", output_text)
            self.assertIn("store_count=2", output_text)
            self.assertIn("max_aisles=2", output_text)
            self.assertIn("dry_run=true", output_text)
            self.assertIn("mode=specific", output_text)

            summary_text = gh_summary.read_text(encoding="utf-8")
            self.assertIn("NZ Supermarket Scraper Daily Plan", summary_text)
            self.assertIn("`freshchoice`", summary_text)
            self.assertIn("nelsoncity,queenstown", summary_text)


class MultiChainCiPlanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.stores_by_chain = {
            "freshchoice": load_stores(get_stores_file("freshchoice")),
            "newworld": load_stores(get_stores_file("newworld")),
            "paknsave": load_stores(get_stores_file("paknsave")),
        }
        self.stores_files = {
            "freshchoice": "stores/freshchoice.json",
            "newworld": "stores/newworld.json",
            "paknsave": "stores/paknsave.json",
        }

    def test_all_chains_build_independent_full_store_plans(self) -> None:
        plan = build_multi_chain_plan(
            self.stores_by_chain,
            stores_files=self.stores_files,
        )

        self.assertEqual(plan["chain"], "both")
        self.assertEqual(plan["chains"], ["freshchoice", "newworld", "paknsave"])
        self.assertEqual(plan["mode"], "all")
        self.assertEqual(plan["shard_count"], 60)
        self.assertEqual(
            plan["store_count"],
            sum(len(stores) for stores in self.stores_by_chain.values()),
        )
        self.assertEqual(
            [(item["chain"], item["store_count"], item["shard_count"]) for item in plan["plans"]],
            [
                ("freshchoice", len(self.stores_by_chain["freshchoice"]), 20),
                ("newworld", len(self.stores_by_chain["newworld"]), 20),
                ("paknsave", len(self.stores_by_chain["paknsave"]), 20),
            ],
        )
        for item in plan["plans"]:
            self.assertEqual(item["mode"], "all")
            self.assertEqual(item["stores_arg"], "")
            self.assertEqual(item["stores_file"], self.stores_files[item["chain"]])
            self.assertEqual(item["shards"], list(range(20)))

        matrix = build_scrape_matrix(plan["plans"])
        self.assertEqual(len(matrix), 60)
        self.assertEqual(
            {(entry["chain"], entry["shard_index"]) for entry in matrix},
            {
                (chain, shard_index)
                for chain in ("freshchoice", "newworld", "paknsave")
                for shard_index in range(20)
            },
        )
        for entry in matrix:
            self.assertEqual(entry["shard_count"], 20)
            self.assertEqual(entry["stores_arg"], "")
            self.assertEqual(entry["max_aisles"], "")
            self.assertEqual(entry["dry_run"], "false")

    def test_specific_stores_match_each_chain_and_skip_chains_without_a_match(self) -> None:
        stores_by_chain = {
            "freshchoice": {
                "shared": "FreshChoice Shared",
                "fc_only": "FreshChoice Only",
                "unused": "FreshChoice Unused",
            },
            "newworld": {
                "shared": "New World Shared",
                "nw_only": "New World Only",
                "unused": "New World Unused",
            },
        }

        plan = build_multi_chain_plan(
            stores_by_chain,
            input_stores="SHARED, nw_only, nw_only",
        )

        self.assertEqual(plan["chain"], "both")
        self.assertEqual(plan["mode"], "specific")
        self.assertEqual(plan["chains"], ["freshchoice", "newworld"])
        self.assertEqual(plan["store_count"], 3)
        self.assertEqual(plan["shard_count"], 2)
        freshchoice, newworld = plan["plans"]
        self.assertEqual(freshchoice["stores_arg"], "shared")
        self.assertEqual(freshchoice["store_count"], 1)
        self.assertEqual(newworld["stores_arg"], "shared,nw_only")
        self.assertEqual(newworld["store_count"], 2)

        matrix = build_scrape_matrix(plan["plans"])
        self.assertEqual(
            [(entry["chain"], entry["stores_arg"]) for entry in matrix],
            [("freshchoice", "shared"), ("newworld", "shared,nw_only")],
        )

        only_newworld = build_multi_chain_plan(
            stores_by_chain,
            input_stores="nw_only",
        )
        self.assertEqual(only_newworld["chain"], "both")
        self.assertEqual(only_newworld["chains"], ["newworld"])
        self.assertEqual(
            build_scrape_matrix(only_newworld["plans"])[0]["chain"],
            "newworld",
        )

        with self.assertRaises(ValueError):
            build_multi_chain_plan(stores_by_chain, input_stores="missing-slug")

    def test_input_stores_takes_precedence_and_wildcard_selects_all_chains(self) -> None:
        stores_by_chain = {
            "freshchoice": {"fc_only": "FreshChoice Only"},
            "newworld": {"nw_only": "New World Only"},
        }

        specific = build_multi_chain_plan(
            stores_by_chain,
            input_stores="fc_only",
            var_stores="nw_only",
        )
        self.assertEqual([item["chain"] for item in specific["plans"]], ["freshchoice"])

        all_stores = build_multi_chain_plan(
            stores_by_chain,
            input_stores="*",
            var_stores="fc_only",
        )
        self.assertEqual(all_stores["mode"], "all")
        self.assertEqual(all_stores["chains"], ["freshchoice", "newworld"])
        self.assertEqual(all_stores["store_count"], 2)

    def test_build_scrape_matrix_preserves_shard_plan_settings(self) -> None:
        plans = [
            {
                "chain": "freshchoice",
                "shards": [0, 1],
                "shard_count": 2,
                "stores_arg": "a,b",
                "max_aisles": "2",
                "dry_run": True,
            },
            {
                "chain": "newworld",
                "shards": [0],
                "shard_count": 1,
                "stores_arg": "",
                "max_aisles": "",
                "dry_run": True,
            },
        ]

        self.assertEqual(
            build_scrape_matrix(plans),
            [
                {
                    "chain": "freshchoice",
                    "shard_index": 0,
                    "shard_count": 2,
                    "stores_arg": "a,b",
                    "max_aisles": "2",
                    "dry_run": "true",
                },
                {
                    "chain": "freshchoice",
                    "shard_index": 1,
                    "shard_count": 2,
                    "stores_arg": "a,b",
                    "max_aisles": "2",
                    "dry_run": "true",
                },
                {
                    "chain": "newworld",
                    "shard_index": 0,
                    "shard_count": 1,
                    "stores_arg": "",
                    "max_aisles": "",
                    "dry_run": "true",
                },
            ],
        )

    def test_main_both_writes_chain_list_matrix_and_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            gh_output = tmp_path / "github_output.txt"
            gh_summary = tmp_path / "github_summary.md"
            env_updates = {
                "INPUT_CHAIN": "both",
                "VAR_CHAIN": "",
                "INPUT_STORES": "",
                "VAR_STORES": "",
                "INPUT_SHARDS": "",
                "VAR_SHARDS": "",
                "INPUT_MAX_AISLES": "",
                "INPUT_DRY_RUN": "false",
                "STORES_FILE": "",
                "GITHUB_OUTPUT": str(gh_output),
                "GITHUB_STEP_SUMMARY": str(gh_summary),
            }
            buf = io.StringIO()
            with patch.dict(os.environ, env_updates, clear=False), redirect_stdout(buf):
                rc = ci_plan_main(["--chain", "both"])

            self.assertEqual(rc, 0)
            output = dict(
                line.split("=", 1)
                for line in gh_output.read_text(encoding="utf-8").splitlines()
            )
            self.assertEqual(output["chain"], "both")
            self.assertEqual(
                json.loads(output["chains_json"]),
                ["freshchoice", "newworld", "paknsave"],
            )
            matrix = json.loads(output["scrape_matrix_json"])
            self.assertEqual(len(matrix), 60)
            self.assertEqual(
                {entry["chain"] for entry in matrix},
                {"freshchoice", "newworld", "paknsave"},
            )
            self.assertEqual(output["store_count"], "281")
            self.assertEqual(output["shard_count"], "60")
            self.assertEqual(output["stores_file"], "")

            summary_text = gh_summary.read_text(encoding="utf-8")
            self.assertIn("| Chain | Stores | Parallel Shards | Stores Filter |", summary_text)
            self.assertIn("| `freshchoice` | All (74 stores) | 20 | `all` |", summary_text)
            self.assertIn("| `newworld` | All (149 stores) | 20 | `all` |", summary_text)
            self.assertIn("| `paknsave` | All (58 stores) | 20 | `all` |", summary_text)
            self.assertIn("Total shards: 60", summary_text)

    def test_main_accepts_all_chain_aliases_and_rejects_stores_file_override(self) -> None:
        for alias in ("all", "*"):
            with self.subTest(alias=alias):
                buf = io.StringIO()
                with (
                    patch.dict(
                        os.environ,
                        {
                            "GITHUB_OUTPUT": "",
                            "GITHUB_STEP_SUMMARY": "",
                            "STORES_FILE": "",
                            "INPUT_STORES": "",
                            "VAR_STORES": "",
                            "INPUT_CHAIN": "",
                            "VAR_CHAIN": "",
                        },
                        clear=False,
                    ),
                    redirect_stdout(buf),
                ):
                    self.assertEqual(ci_plan_main(["--chain", alias]), 0)
                self.assertEqual(
                    json.loads(buf.getvalue())["chains"],
                    ["freshchoice", "newworld", "paknsave"],
                )

        stderr = io.StringIO()
        with (
            patch.dict(os.environ, {"STORES_FILE": ""}, clear=False),
            redirect_stdout(io.StringIO()),
            redirect_stderr(stderr),
        ):
            rc = ci_plan_main(
                ["--chain", "both", "--stores-file", str(STORES_FILE)]
            )
        self.assertEqual(rc, 2)
        self.assertIn("cannot be used when scraping all chains", stderr.getvalue())


class CliShardingAndMergeTests(unittest.TestCase):
    def test_skip_index_and_index_out_uploads_snapshots_without_index_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            stores_path = tmp_path / "stores.json"
            stores_path.write_text(
                json.dumps(
                    {
                        "avondale": "FreshChoice Avondale",
                        "nelsoncity": "FreshChoice Nelson City",
                    }
                ),
                encoding="utf-8",
            )
            index_out = tmp_path / "out" / "shard-index-1.json"

            mock_scraper = MagicMock()
            mock_scraper.__enter__.return_value = mock_scraper
            mock_scraper.__exit__.return_value = None
            mock_scraper.scrape_store.return_value = StoreScrapeResult(
                store_slug="nelsoncity",
                aisles_discovered=1,
                aisles_crawled=1,
                items=[{"id": "nelsoncity_1", "title": "Milk", "price": 4.5}],
            )

            mock_r2 = MagicMock()
            mock_r2.upload_store_snapshot.return_value = (
                "stores/freshchoice/nelsoncity.json.gz",
                123,
                "2026-12-05T00:00:00Z",
            )

            with (
                patch("src.main.create_scraper", return_value=mock_scraper) as create_scraper_mock,
                patch("src.main.R2Sync", return_value=mock_r2),
            ):
                rc = cli_main(
                    [
                        "--stores-file",
                        str(stores_path),
                        "--shard-index",
                        "1",
                        "--shard-count",
                        "2",
                        "--skip-index",
                        "--index-out",
                        str(index_out),
                    ],
                    sleep_fn=lambda _s: None,
                )

            self.assertEqual(rc, 0)
            create_scraper_mock.assert_called_once_with("freshchoice")
            mock_scraper.scrape_store.assert_called_once_with("nelsoncity", max_aisles=None)
            mock_r2.upload_store_snapshot.assert_called_once()
            mock_r2.upload_index_manifest.assert_not_called()

            written = json.loads(index_out.read_text(encoding="utf-8"))
            self.assertIn("nelsoncity", written)
            self.assertEqual(written["nelsoncity"]["itemCount"], 1)

    def test_merge_index_dir_uploads_combined_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            merge_dir = tmp_path / "shard-indexes"
            merge_dir.mkdir()
            (merge_dir / "shard-0.json").write_text(
                json.dumps(
                    {
                        "avondale": {
                            "storeSlug": "avondale",
                            "branchName": "FreshChoice Avondale",
                            "updatedAt": "2026-12-05T00:00:00Z",
                            "itemCount": 50,
                        }
                    }
                ),
                encoding="utf-8",
            )
            (merge_dir / "shard-1.json").write_text(
                json.dumps(
                    {
                        "nelsoncity": {
                            "storeSlug": "nelsoncity",
                            "branchName": "FreshChoice Nelson City",
                            "updatedAt": "2026-12-05T00:05:00Z",
                            "itemCount": 75,
                        }
                    }
                ),
                encoding="utf-8",
            )

            mock_r2 = MagicMock()
            with patch("src.main.R2Sync", return_value=mock_r2):
                rc = cli_main(["--merge-index-dir", str(merge_dir)])

            self.assertEqual(rc, 0)
            mock_r2.upload_index_manifest.assert_called_once()
            merged_arg = mock_r2.upload_index_manifest.call_args[0][0]
            self.assertEqual(set(merged_arg.keys()), {"avondale", "nelsoncity"})

    def test_empty_shard_exits_zero_without_scraper_or_r2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            stores_path = tmp_path / "stores.json"
            stores_path.write_text(
                json.dumps({"nelsoncity": "FreshChoice Nelson City"}),
                encoding="utf-8",
            )
            index_out = tmp_path / "shard-index-1.json"

            with (
                patch("src.main.create_scraper") as scraper_factory,
                patch("src.main.R2Sync") as r2_cls,
            ):
                rc = cli_main(
                    [
                        "--stores-file",
                        str(stores_path),
                        "--shard-index",
                        "1",
                        "--shard-count",
                        "2",
                        "--index-out",
                        str(index_out),
                    ]
                )

            self.assertEqual(rc, 0)
            scraper_factory.assert_not_called()
            r2_cls.assert_not_called()
            self.assertEqual(json.loads(index_out.read_text(encoding="utf-8")), {})

    def test_index_out_flushes_incrementally_after_each_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            stores_path = tmp_path / "stores.json"
            stores_path.write_text(
                json.dumps(
                    {
                        "avondale": "FreshChoice Avondale",
                        "nelsoncity": "FreshChoice Nelson City",
                    }
                ),
                encoding="utf-8",
            )
            index_out = tmp_path / "out" / "shard-index-0.json"

            mock_scraper = MagicMock()
            mock_scraper.__enter__.return_value = mock_scraper
            mock_scraper.__exit__.return_value = None
            mock_scraper.scrape_store.side_effect = [
                StoreScrapeResult(
                    store_slug="avondale",
                    aisles_discovered=1,
                    aisles_crawled=1,
                    items=[{"id": "avondale_1", "title": "Bread", "price": 3.5}],
                ),
                KeyboardInterrupt("simulated timeout on second store"),
            ]

            mock_r2 = MagicMock()
            mock_r2.upload_store_snapshot.return_value = (
                "stores/freshchoice/avondale.json.gz",
                111,
                "2026-12-19T00:00:00Z",
            )

            with (
                patch("src.main.create_scraper", return_value=mock_scraper),
                patch("src.main.R2Sync", return_value=mock_r2),
                self.assertRaises(KeyboardInterrupt),
            ):
                cli_main(
                    [
                        "--stores-file",
                        str(stores_path),
                        "--skip-index",
                        "--index-out",
                        str(index_out),
                    ],
                    sleep_fn=lambda _s: None,
                )

            written = json.loads(index_out.read_text(encoding="utf-8"))
            self.assertEqual(list(written.keys()), ["avondale"])
            self.assertEqual(written["avondale"]["itemCount"], 1)


if __name__ == "__main__":
    unittest.main()
