"""Unit tests for multi-chain registry, shared normalizers, and per-chain R2/CLI paths."""

from __future__ import annotations

import gzip
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Dict, Optional
from unittest.mock import patch

from botocore.exceptions import ClientError

from src.ci_plan import main as ci_plan_main
from src.config import get_stores_file, normalize_chain_name
from src.main import main as cli_main
from src.r2_sync import (
    R2Sync,
    build_store_payload,
    index_object_key,
    merge_index_manifest,
    store_object_key,
    write_local_index,
    write_local_snapshot,
)
from src.scrapers import (
    CHAINS,
    BaseSupermarketScraper,
    ChainSpec,
    StoreScrapeResult,
    create_scraper,
    get_chain,
    list_chains,
)
from src.scrapers.base import (
    build_search_tokens,
    normalize_product,
    parse_price,
    stable_product_id,
)


class _DummyChainScraper(BaseSupermarketScraper):
    chain = "demo"

    def scrape_store(
        self,
        store_slug: str,
        max_aisles: Optional[int] = None,
    ) -> StoreScrapeResult:
        item = normalize_product(
            store_slug=store_slug,
            title="Anchor Standard Milk 2L",
            price=4.49,
            line_id="sku-100",
            unit_text="2L",
            unit_price_text="$2.25/L",
            image_url="/images/milk.png",
            base_url="https://example.test",
        )
        items = [item] if item is not None else []
        return StoreScrapeResult(
            store_slug=store_slug,
            chain=self.chain,
            aisles_discovered=1,
            aisles_crawled=1,
            items=items,
        )


class _FakeBody:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self) -> bytes:
        return self._data


class _FakeS3Client:
    def __init__(self) -> None:
        self.objects: Dict[str, Dict[str, Any]] = {}

    def put_object(self, **kwargs: Any) -> None:
        self.objects[kwargs["Key"]] = kwargs

    def get_object(self, **kwargs: Any) -> Dict[str, Any]:
        key = kwargs["Key"]
        if key not in self.objects:
            raise ClientError(
                {"Error": {"Code": "NoSuchKey"}},
                "GetObject",
            )
        return {"Body": _FakeBody(self.objects[key]["Body"])}


class ChainRegistryTests(unittest.TestCase):
    def test_freshchoice_registered_and_case_insensitive_lookup(self) -> None:
        self.assertIn("freshchoice", list_chains())
        spec = get_chain(" FreshChoice ")
        self.assertEqual(spec.name, "freshchoice")
        self.assertEqual(spec.stores_file, get_stores_file("freshchoice"))

    def test_unknown_or_invalid_chain_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            get_chain("unknown-chain")
        with self.assertRaises(ValueError):
            normalize_chain_name("../escape")
        with self.assertRaises(ValueError):
            normalize_chain_name("")


class BaseNormalizerTests(unittest.TestCase):
    def test_shared_product_helpers(self) -> None:
        self.assertEqual(parse_price("NZ$1,234.50"), 1234.5)
        self.assertIsNone(parse_price(True))
        self.assertEqual(
            build_search_tokens("Milk 2L & Bread! Milk"),
            ["milk", "2l", "bread"],
        )
        self.assertEqual(
            stable_product_id("albany", "abc 123", "milk"),
            "albany_abc-123",
        )
        self.assertEqual(
            len(stable_product_id("albany", None, "Milk")),
            len("albany_") + 64,
        )

        item = normalize_product(
            store_slug="albany",
            title="  Fresh   Bread  ",
            price=3.99,
            line_id="42",
            unit_text=" 700g ",
            unit_price_text=" $0.57/100g ",
            image_url="/img/bread.jpg",
            base_url="https://demo.test",
        )
        self.assertEqual(
            item,
            {
                "id": "albany_42",
                "title": "Fresh Bread",
                "price": 3.99,
                "unitText": "700g",
                "unitPriceText": "$0.57/100g",
                "imageUrl": "https://demo.test/img/bread.jpg",
                "categoryPath": [],
                "searchTokens": ["fresh", "bread"],
            },
        )
        self.assertIsNone(
            normalize_product(store_slug="albany", title="No Price", price=None)
        )


class PerChainStorageAndR2Tests(unittest.TestCase):
    def test_object_keys_and_payload_include_chain(self) -> None:
        self.assertEqual(
            store_object_key("freshchoice", "nelsoncity"),
            "stores/freshchoice/nelsoncity.json.gz",
        )
        self.assertEqual(
            index_object_key("freshchoice"),
            "stores/freshchoice/index.json",
        )

        payload = build_store_payload("nelsoncity", [], updated_at="2026-12-19T00:00:00Z", chain="demo")
        self.assertEqual(payload["chain"], "demo")
        self.assertEqual(payload["storeSlug"], "nelsoncity")

        manifest = merge_index_manifest(
            None,
            {"albany": {"storeSlug": "albany", "itemCount": 1}},
            "2026-12-19T00:00:00Z",
            chain="demo",
        )
        self.assertEqual(manifest["chain"], "demo")
        self.assertEqual(manifest["storeCount"], 1)

    def test_r2_sync_writes_to_per_chain_prefixes(self) -> None:
        fake_s3 = _FakeS3Client()
        syncer = R2Sync(bucket_name="test-bucket", s3_client=fake_s3, chain="demo")

        key, gz_bytes, ts = syncer.upload_store_snapshot(
            store_slug="albany",
            items=[{"id": "albany_1", "title": "Milk", "price": 4.5}],
            updated_at="2026-12-19T00:00:00Z",
        )
        self.assertEqual(key, "stores/demo/albany.json.gz")
        self.assertGreater(gz_bytes, 0)
        self.assertEqual(ts, "2026-12-19T00:00:00Z")

        decompressed = json.loads(
            gzip.decompress(fake_s3.objects[key]["Body"]).decode("utf-8")
        )
        self.assertEqual(decompressed["chain"], "demo")
        self.assertEqual(decompressed["storeSlug"], "albany")

        idx_key = syncer.upload_index_manifest(
            {
                "albany": {
                    "chain": "demo",
                    "storeSlug": "albany",
                    "branchName": "Demo Albany",
                    "updatedAt": ts,
                    "itemCount": 1,
                }
            },
            updated_at=ts,
        )
        self.assertEqual(idx_key, "stores/demo/index.json")
        idx_payload = json.loads(fake_s3.objects[idx_key]["Body"].decode("utf-8"))
        self.assertEqual(idx_payload["chain"], "demo")
        self.assertIn("albany", idx_payload["stores"])

    def test_local_exports_write_under_chain_subdirectory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            snap_path, _gz_bytes, payload = write_local_snapshot(
                store_slug="albany",
                items=[{"id": "albany_1", "title": "Bread", "price": 3.5}],
                out_dir=out_dir,
                updated_at="2026-12-19T00:00:00Z",
                chain="demo",
            )
            self.assertEqual(snap_path, out_dir / "demo" / "albany.json.gz")
            self.assertEqual(payload["chain"], "demo")

            idx_path = write_local_index(
                {"albany": {"storeSlug": "albany", "itemCount": 1}},
                out_dir=out_dir,
                updated_at="2026-12-19T00:00:00Z",
                chain="demo",
            )
            self.assertEqual(idx_path, out_dir / "demo" / "index.json")
            manifest = json.loads(idx_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["chain"], "demo")
            self.assertEqual(manifest["storeCount"], 1)


class MultiChainCliAndCiPlanTests(unittest.TestCase):
    def test_list_chains_prints_registered_chains(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["--list-chains"])
        self.assertEqual(rc, 0)
        entries = json.loads(buf.getvalue())
        by_name = {entry["name"]: entry for entry in entries}
        self.assertIn("freshchoice", by_name)
        self.assertEqual(by_name["freshchoice"]["storesFile"], "stores/freshchoice.json")
        self.assertTrue(by_name["freshchoice"]["supportsStoreSync"])
        self.assertIn("newworld", by_name)
        self.assertIn("paknsave", by_name)
        self.assertEqual(by_name["paknsave"]["storesFile"], "stores/paknsave.json")
        self.assertTrue(by_name["paknsave"]["supportsStoreSync"])

    def test_custom_chain_dry_run_merge_and_error_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            stores_path = tmp_path / "demo.json"
            stores_path.write_text(
                json.dumps({"albany": "Demo Albany"}), encoding="utf-8"
            )
            out_dir = tmp_path / "out"

            custom_spec = ChainSpec(
                name="demo",
                display_name="Demo Market",
                stores_file=stores_path,
                scraper_cls=_DummyChainScraper,
                sync_stores_fn=None,
            )

            with (
                patch.dict(CHAINS, {"demo": custom_spec}),
                patch("src.main.DEFAULT_OUT_DIR", out_dir),
            ):
                scraper = create_scraper("demo")
                self.assertIsInstance(scraper, _DummyChainScraper)

                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli_main(["--chain", "demo", "--dry-run"])
                self.assertEqual(rc, 0)

                summary = json.loads(buf.getvalue())
                self.assertEqual(summary["chain"], "demo")
                self.assertEqual(summary["storeSlug"], "albany")
                self.assertEqual(summary["itemCount"], 1)
                self.assertTrue((out_dir / "demo" / "albany.json.gz").exists())
                local_index = json.loads(
                    (out_dir / "demo" / "index.json").read_text(encoding="utf-8")
                )
                self.assertEqual(local_index["chain"], "demo")
                self.assertIn("albany", local_index["stores"])

                # Unsupported --sync-stores returns exit code 2.
                self.assertEqual(cli_main(["--chain", "demo", "--sync-stores"]), 2)

                # Unknown chain returns exit code 2.
                self.assertEqual(cli_main(["--chain", "missing"]), 2)

                # Merge index dir filters entries tagged with a different chain.
                merge_dir = tmp_path / "merge"
                merge_dir.mkdir()
                (merge_dir / "mixed.json").write_text(
                    json.dumps(
                        {
                            "albany": {
                                "chain": "demo",
                                "storeSlug": "albany",
                                "branchName": "Demo Albany",
                                "updatedAt": "2026-12-19T00:00:00Z",
                                "itemCount": 1,
                            },
                            "nelsoncity": {
                                "chain": "freshchoice",
                                "storeSlug": "nelsoncity",
                                "branchName": "FreshChoice Nelson City",
                                "updatedAt": "2026-12-19T00:00:00Z",
                                "itemCount": 5,
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                merge_rc = cli_main(
                    ["--chain", "demo", "--dry-run", "--merge-index-dir", str(merge_dir)]
                )
                self.assertEqual(merge_rc, 0)
                merged_index = json.loads(
                    (out_dir / "demo" / "index.json").read_text(encoding="utf-8")
                )
                self.assertEqual(list(merged_index["stores"].keys()), ["albany"])

    def test_ci_plan_resolves_custom_chain_from_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            stores_path = tmp_path / "demo.json"
            stores_path.write_text(
                json.dumps({"albany": "Demo Albany", "riccarton": "Demo Riccarton"}),
                encoding="utf-8",
            )
            gh_output = tmp_path / "github_output.txt"
            gh_summary = tmp_path / "github_summary.md"

            custom_spec = ChainSpec(
                name="demo",
                display_name="Demo Market",
                stores_file=stores_path,
                scraper_cls=_DummyChainScraper,
            )

            env_updates = {
                "INPUT_CHAIN": "demo",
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
            with (
                patch.dict(CHAINS, {"demo": custom_spec}),
                patch.dict(os.environ, env_updates, clear=False),
                redirect_stdout(buf),
            ):
                rc = ci_plan_main([])

            self.assertEqual(rc, 0)
            plan = json.loads(buf.getvalue())
            self.assertEqual(plan["chain"], "demo")
            self.assertEqual(plan["store_count"], 2)
            self.assertIn("chain=demo", gh_output.read_text(encoding="utf-8"))
            self.assertIn("| Chain | `demo` |", gh_summary.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
