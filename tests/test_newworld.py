"""Unit tests for the New World guest API scraper."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import httpx

from src.config import get_stores_file, sync_newworld_stores_file
from src.scrapers import get_chain, list_chains
from src.scrapers.newworld import (
    NewWorldAPIClient,
    NewWorldBackoffError,
    NewWorldScraper,
    build_newworld_store_index,
    newworld_store_slug,
    normalize_newworld_product,
    sync_newworld_stores_file as sync_newworld_file,
)


def _product(
    product_id: str,
    name: str,
    *,
    price: int = 399,
    brand: Optional[str] = None,
    display_name: str = "250g",
    sale_type: str = "UNITS",
    comparative: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    product: Dict[str, Any] = {
        "productId": product_id,
        "name": name,
        "displayName": display_name,
        "saleType": sale_type,
        "singlePrice": {"price": price},
    }
    if brand:
        product["brand"] = brand
    if comparative is not None:
        product["singlePrice"]["comparativePrice"] = comparative
    return product


class NewWorldProductNormalizerTests(unittest.TestCase):
    def test_branded_product_maps_to_canonical_schema(self) -> None:
        product = _product(
            "5010717-EA-000",
            "Originals Ready Salted Potato Chips",
            price=309,
            brand="Bluebird",
            display_name="150g",
            comparative={
                "pricePerUnit": 206,
                "unitQuantity": 100,
                "unitQuantityUom": "g",
                "measureDescription": "100g",
            },
        )

        item = normalize_newworld_product(product, "papakura")

        self.assertEqual(
            item,
            {
                "id": "papakura_5010717-EA-000",
                "title": "Bluebird Originals Ready Salted Potato Chips 150g",
                "price": 3.09,
                "unitText": "each",
                "unitPriceText": "$2.06/100g",
                "imageUrl": (
                    "https://a.fsimg.co.nz/product/retail/fan/image/400x400/5010717.png"
                ),
                "categoryPath": [],
                "searchTokens": [
                    "bluebird",
                    "originals",
                    "ready",
                    "salted",
                    "potato",
                    "chips",
                    "150g",
                ],
            },
        )

    def test_weighted_product_uses_per_kg_pricing_and_unit(self) -> None:
        product = _product(
            "5046542-KGM-000",
            "Bananas",
            price=399,
            display_name="kg",
            sale_type="BOTH",
            comparative={
                "pricePerUnit": 399,
                "unitQuantity": 1,
                "unitQuantityUom": "kg",
                "measureDescription": "1kg",
            },
        )
        product["variableWeight"] = {"unitOfMeasure": "g"}

        item = normalize_newworld_product(product, "papakura")

        self.assertIsNotNone(item)
        assert item is not None
        self.assertEqual(item["title"], "Bananas kg")
        self.assertEqual(item["price"], 3.99)
        self.assertEqual(item["unitText"], "per kg")
        self.assertEqual(item["unitPriceText"], "$3.99/1kg")

    def test_does_not_repeat_brand_or_size_already_in_name(self) -> None:
        product = _product(
            "5000001-EA-000",
            "Anchor Blue Milk 2L",
            brand="Anchor",
            display_name="2L",
        )
        item = normalize_newworld_product(product, "papakura")
        assert item is not None
        self.assertEqual(item["title"], "Anchor Blue Milk 2L")

    def test_requires_a_name_and_price(self) -> None:
        product = _product("5000001-EA-000", "Milk")
        product["singlePrice"] = {}
        self.assertIsNone(normalize_newworld_product(product, "papakura"))
        self.assertIsNone(
            normalize_newworld_product(
                _product("5000001-EA-000", " "),
                "papakura",
            )
        )

    def test_uses_api_image_when_present(self) -> None:
        product = _product("abc", "Milk")
        product["images"] = {"md": "https://cdn.example.test/milk.png"}
        item = normalize_newworld_product(product, "papakura")
        assert item is not None
        self.assertEqual(item["imageUrl"], "https://cdn.example.test/milk.png")


class NewWorldStoreDirectoryTests(unittest.TestCase):
    def test_slug_strips_banner_and_punctuation(self) -> None:
        self.assertEqual(
            newworld_store_slug("New World Mount Maunganui"), "mountmaunganui"
        )
        self.assertEqual(newworld_store_slug("New World Te Puke"), "tepuke")
        self.assertEqual(
            newworld_store_slug("New World Metro Queen St"), "metroqueenst"
        )

    def test_store_index_disambiguates_duplicate_names(self) -> None:
        index = build_newworld_store_index(
            [
                {"id": "one", "name": "New World Test"},
                {"id": "two", "name": "New World Test"},
                {"id": "three", "name": "New World Another"},
            ]
        )
        self.assertEqual(set(index), {"another", "test", "test-2"})
        self.assertEqual(index["test"]["id"], "one")
        self.assertEqual(index["test-2"]["id"], "two")

    def test_sync_filters_inactive_stores_and_writes_json(self) -> None:
        class StoreClient:
            def get_stores(self) -> List[Dict[str, Any]]:
                return [
                    {"id": "one", "name": "New World Test", "onlineActive": True},
                    {"id": "two", "name": "New World Test", "onlineActive": True},
                    {
                        "id": "three",
                        "name": "New World Closed",
                        "onlineActive": False,
                    },
                    {"id": "four", "name": "New World No Flag"},
                ]

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "newworld.json"
            stores = sync_newworld_file(path, client=StoreClient())  # type: ignore[arg-type]
            self.assertEqual(
                stores,
                {
                    "test": "New World Test",
                    "test-2": "New World Test",
                },
            )
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8")), stores
            )

    def test_chain_registry_and_checked_in_directory(self) -> None:
        self.assertIn("newworld", list_chains())
        spec = get_chain(" NewWorld ")
        self.assertEqual(spec.name, "newworld")
        self.assertEqual(spec.display_name, "New World")
        self.assertEqual(spec.stores_file, get_stores_file("newworld"))
        self.assertIsNotNone(spec.sync_stores_fn)
        self.assertIs(spec.sync_stores_fn, sync_newworld_stores_file)

        stores = json.loads(spec.stores_file.read_text(encoding="utf-8"))
        self.assertEqual(len(stores), 149)
        self.assertEqual(stores["papakura"], "New World Papakura")
        self.assertEqual(stores["metrowillisst"], "New World Metro Willis St")
        self.assertTrue(all(name.startswith("New World ") for name in stores.values()))


class _FakeNewWorldClient:
    """In-memory stand-in for NewWorldAPIClient used by crawler tests."""

    def __init__(
        self,
        *,
        stores: List[Dict[str, Any]],
        categories: List[Dict[str, Any]],
        catalogue: Dict[str, List[Dict[str, Any]]],
        result_cap: int = 1000,
    ) -> None:
        self.stores = stores
        self.categories = categories
        self.catalogue = catalogue
        self.result_cap = result_cap
        self.calls: List[tuple[Any, ...]] = []
        self.closed = False

    def get_stores(self) -> List[Dict[str, Any]]:
        self.calls.append(("stores",))
        return self.stores

    def get_categories(self, store_id: str) -> List[Dict[str, Any]]:
        self.calls.append(("categories", store_id))
        return self.categories

    def search_products(
        self,
        store_id: str,
        *,
        filters: str = "",
        page: int = 0,
        hits_per_page: int = 50,
        facets: Optional[Sequence[str]] = None,
        query: str = "",
    ) -> Dict[str, Any]:
        self.calls.append(
            ("search", filters, page, hits_per_page, tuple(facets or ()))
        )
        items = self.catalogue.get(filters, [])
        total = min(len(items), self.result_cap)
        total_pages = (total + hits_per_page - 1) // hits_per_page if total else 0
        start = page * hits_per_page
        products = items[start : start + hits_per_page] if start < total else []
        response: Dict[str, Any] = {
            "products": products,
            "totalHits": total,
            "page": page,
            "totalPages": total_pages,
            "hitsPerPage": hits_per_page,
        }
        if facets and "brand" in facets:
            brand_counts: Dict[str, int] = {}
            for item in items:
                brand = item.get("brand")
                if brand:
                    brand_counts[brand] = brand_counts.get(brand, 0) + 1
            response["algoliaSearchResult"] = {"facets": {"brand": brand_counts}}
        return response

    def close(self) -> None:
        self.closed = True


class NewWorldScraperTests(unittest.TestCase):
    def build_scraper(
        self,
        client: _FakeNewWorldClient,
        *,
        page_size: int = 50,
        result_cap: int = 1000,
    ) -> NewWorldScraper:
        return NewWorldScraper(
            client=client,  # type: ignore[arg-type]
            page_size=page_size,
            result_cap=result_cap,
            min_delay=0,
            max_delay=0,
            sleep_fn=lambda _seconds: None,
        )

    @staticmethod
    def active_store() -> Dict[str, Any]:
        return {
            "id": "store-1",
            "name": "New World Papakura",
            "onlineActive": True,
        }

    def test_paginates_deduplicates_and_puts_promos_last(self) -> None:
        product_a = _product("1-EA-000", "Apples")
        product_b = _product("2-EA-000", "Bread")
        product_c = _product("3-EA-000", "Christmas Cake")
        product_d = _product("4-EA-000", "Mince Pies")
        categories = [
            {"name": "Christmas", "children": []},
            {"name": "Fruit & Vegetables", "children": []},
        ]
        fruit_filter = 'stores:store-1 AND category0NI:"Fruit & Vegetables"'
        christmas_filter = 'stores:store-1 AND category0NI:"Christmas"'
        client = _FakeNewWorldClient(
            stores=[self.active_store()],
            categories=categories,
            catalogue={
                fruit_filter: [product_a, product_b, product_c],
                christmas_filter: [product_c, product_d],
            },
        )
        scraper = self.build_scraper(client, page_size=2)

        result = scraper.scrape_store("papakura")

        self.assertIsNone(result.error)
        self.assertEqual(result.aisles_discovered, 2)
        self.assertEqual(result.aisles_crawled, 2)
        self.assertEqual(len(result.items), 4)
        self.assertEqual(
            {item["id"] for item in result.items},
            {
                "papakura_1-EA-000",
                "papakura_2-EA-000",
                "papakura_3-EA-000",
                "papakura_4-EA-000",
            },
        )
        search_calls = [call for call in client.calls if call[0] == "search"]
        self.assertEqual(search_calls[0][1], fruit_filter)
        self.assertEqual(search_calls[0][2], 0)
        self.assertEqual(search_calls[1][1], fruit_filter)
        self.assertEqual(search_calls[1][2], 1)
        self.assertIn(christmas_filter, [call[1] for call in search_calls])
        self.assertLess(
            search_calls.index(search_calls[0]),
            next(
                idx
                for idx, call in enumerate(search_calls)
                if call[1] == christmas_filter
            ),
        )

    def test_max_aisles_limits_crawled_departments(self) -> None:
        fruit_filter = 'stores:store-1 AND category0NI:"Fruit & Vegetables"'
        christmas_filter = 'stores:store-1 AND category0NI:"Christmas"'
        client = _FakeNewWorldClient(
            stores=[self.active_store()],
            categories=[
                {"name": "Christmas", "children": []},
                {"name": "Fruit & Vegetables", "children": []},
            ],
            catalogue={
                fruit_filter: [_product("1-EA-000", "Apples")],
                christmas_filter: [_product("2-EA-000", "Mince Pies")],
            },
        )
        scraper = self.build_scraper(client)

        result = scraper.scrape_store("papakura", max_aisles=1)

        self.assertEqual(result.aisles_discovered, 2)
        self.assertEqual(result.aisles_crawled, 1)
        self.assertEqual([item["title"] for item in result.items], ["Apples 250g"])
        searched = [call[1] for call in client.calls if call[0] == "search"]
        self.assertIn(fruit_filter, searched)
        self.assertNotIn(christmas_filter, searched)

    def test_capped_category_is_split_into_child_categories(self) -> None:
        top_filter = 'stores:store-1 AND category0NI:"Fridge, Deli & Eggs"'
        milk_filter = (
            'stores:store-1 AND category0NI:"Fridge, Deli & Eggs"'
            ' AND category1NI:"Milk"'
        )
        cheese_filter = (
            'stores:store-1 AND category0NI:"Fridge, Deli & Eggs"'
            ' AND category1NI:"Cheese"'
        )
        milk = [_product("10-EA-000", "Milk A"), _product("11-EA-000", "Milk B")]
        cheese = [
            _product("20-EA-000", "Cheese A"),
            _product("21-EA-000", "Cheese B"),
        ]
        client = _FakeNewWorldClient(
            stores=[self.active_store()],
            categories=[
                {
                    "name": "Fridge, Deli & Eggs",
                    "children": [
                        {"name": "Milk", "children": []},
                        {"name": "Cheese", "children": []},
                    ],
                }
            ],
            catalogue={
                top_filter: milk + cheese,
                milk_filter: milk,
                cheese_filter: cheese,
            },
            result_cap=3,
        )
        scraper = self.build_scraper(client, page_size=2, result_cap=3)

        result = scraper.scrape_store("papakura")

        self.assertIsNone(result.error)
        self.assertEqual(result.aisles_crawled, 1)
        self.assertEqual(len(result.items), 4)
        searched = [call[1] for call in client.calls if call[0] == "search"]
        self.assertIn(milk_filter, searched)
        self.assertIn(cheese_filter, searched)
        # The capped parent must not be paged as though its reported total were real.
        parent_pages = [
            call[2]
            for call in client.calls
            if call[0] == "search" and call[1] == top_filter
        ]
        self.assertEqual(parent_pages, [0])

    def test_capped_leaf_is_split_by_brand_facet(self) -> None:
        top_filter = 'stores:store-1 AND category0NI:"Pantry"'
        brand_a_filter = top_filter + ' AND brand:"Brand A"'
        brand_b_filter = top_filter + ' AND brand:"Brand B"'
        products = [
            _product("30-EA-000", "Pasta A", brand="Brand A"),
            _product("31-EA-000", "Pasta B", brand="Brand A"),
            _product("32-EA-000", "Sauce A", brand="Brand B"),
            _product("33-EA-000", "Sauce B", brand="Brand B"),
        ]
        client = _FakeNewWorldClient(
            stores=[self.active_store()],
            categories=[{"name": "Pantry", "children": []}],
            catalogue={top_filter: products},
            result_cap=2,
        )
        # The fake computes brand filters from the individual products.
        client.catalogue[brand_a_filter] = products[:2]
        client.catalogue[brand_b_filter] = products[2:]
        scraper = self.build_scraper(client, page_size=2, result_cap=2)

        result = scraper.scrape_store("papakura")

        self.assertIsNone(result.error)
        self.assertEqual(len(result.items), 4)
        searched = [call[1] for call in client.calls if call[0] == "search"]
        self.assertIn(brand_a_filter, searched)
        self.assertIn(brand_b_filter, searched)
        facet_calls = [
            call
            for call in client.calls
            if call[0] == "search" and "brand" in call[4]
        ]
        self.assertEqual(len(facet_calls), 1)

    def test_full_run_adds_uncategorised_and_tobacco_products(self) -> None:
        fruit_filter = 'stores:store-1 AND category0NI:"Fruit & Vegetables"'
        uncategorized_filter = (
            'stores:store-1 AND NOT category0NI:"Fruit & Vegetables"'
        )
        tobacco_filter = "stores:store-1 AND tobacco:true"
        fruit = _product("1-EA-000", "Apples")
        uncategorized = _product("2-EA-000", "Yellow Papers")
        tobacco = _product("3-EA-000", "Rolling Tobacco")
        tobacco["tobaccoFlag"] = True
        client = _FakeNewWorldClient(
            stores=[self.active_store()],
            categories=[{"name": "Fruit & Vegetables", "children": []}],
            catalogue={
                fruit_filter: [fruit],
                uncategorized_filter: [uncategorized],
                tobacco_filter: [tobacco],
            },
        )
        scraper = self.build_scraper(client)

        result = scraper.scrape_store("papakura")

        self.assertIsNone(result.error)
        self.assertEqual(
            {item["id"] for item in result.items},
            {
                "papakura_1-EA-000",
                "papakura_2-EA-000",
                "papakura_3-EA-000",
            },
        )
        self.assertEqual(result.aisles_discovered, 1)
        self.assertEqual(result.aisles_crawled, 1)
        searched = [call[1] for call in client.calls if call[0] == "search"]
        self.assertIn(uncategorized_filter, searched)
        self.assertIn(tobacco_filter, searched)

    def test_partial_max_aisles_run_skips_supplemental_sweeps(self) -> None:
        client = _FakeNewWorldClient(
            stores=[self.active_store()],
            categories=[
                {"name": "Fruit & Vegetables", "children": []},
                {"name": "Bakery", "children": []},
            ],
            catalogue={
                'stores:store-1 AND category0NI:"Fruit & Vegetables"': [
                    _product("1-EA-000", "Apples")
                ],
                'stores:store-1 AND category0NI:"Bakery"': [
                    _product("2-EA-000", "Bread")
                ],
            },
        )
        scraper = self.build_scraper(client)

        result = scraper.scrape_store("papakura", max_aisles=1)

        self.assertEqual(len(result.items), 1)
        searched = [call[1] for call in client.calls if call[0] == "search"]
        self.assertFalse(any("NOT category0NI" in item for item in searched))
        self.assertFalse(any("tobacco:true" in item for item in searched))

    def test_backoff_is_reported_on_the_store_result(self) -> None:
        class BackoffClient(_FakeNewWorldClient):
            def search_products(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
                raise NewWorldBackoffError(429, "https://api.example.test/search")

        client = BackoffClient(
            stores=[self.active_store()],
            categories=[{"name": "Pantry", "children": []}],
            catalogue={},
        )
        scraper = self.build_scraper(client)

        result = scraper.scrape_store("papakura")

        self.assertTrue(result.backed_off)
        self.assertEqual(result.backoff_status, 429)
        self.assertIn("429", result.error or "")
        self.assertEqual(result.items, [])
        self.assertEqual(result.aisles_crawled, 0)

    def test_unknown_or_inactive_store_is_an_error_not_an_exception(self) -> None:
        client = _FakeNewWorldClient(
            stores=[
                self.active_store(),
                {"id": "store-2", "name": "New World Closed", "onlineActive": False},
            ],
            categories=[],
            catalogue={},
        )
        scraper = self.build_scraper(client)

        missing = scraper.scrape_store("doesnotexist")
        inactive = scraper.scrape_store("closed")

        self.assertIn("not found", missing.error or "")
        self.assertIn("not found", inactive.error or "")
        self.assertFalse(missing.backed_off)

    def test_injected_client_is_not_closed_by_the_scraper(self) -> None:
        client = _FakeNewWorldClient(
            stores=[self.active_store()], categories=[], catalogue={}
        )
        scraper = self.build_scraper(client)
        scraper.close()
        self.assertFalse(client.closed)


class NewWorldAPIClientTests(unittest.TestCase):
    @staticmethod
    def _token_response(token: str = "token-1") -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "access_token": token,
                "expires_time": "2099-01-01T00:00:00Z",
            },
        )

    def test_guest_token_is_cached_and_used_for_store_and_search(self) -> None:
        requests: List[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path == "/api/user/get-current-user":
                self.assertEqual(request.method, "POST")
                body = json.loads(request.content)
                self.assertEqual(body["fingerprintUser"], "nz-supermarket-scraper")
                return self._token_response()
            self.assertEqual(request.headers["Authorization"], "Bearer token-1")
            if request.url.path.endswith("/store"):
                return httpx.Response(
                    200,
                    json={
                        "stores": [
                            {
                                "id": "store-1",
                                "name": "New World Papakura",
                                "onlineActive": True,
                            }
                        ]
                    },
                )
            if request.url.path.endswith("/search/paginated/products"):
                body = json.loads(request.content)
                self.assertEqual(body["storeId"], "store-1")
                self.assertEqual(body["hitsPerPage"], 50)
                self.assertEqual(body["page"], 0)
                self.assertEqual(
                    body["algoliaQuery"]["filters"], "stores:store-1"
                )
                return httpx.Response(
                    200,
                    json={
                        "products": [_product("1-EA-000", "Apples")],
                        "totalHits": 1,
                        "totalPages": 1,
                        "page": 0,
                        "hitsPerPage": 50,
                    },
                )
            self.fail(f"Unexpected request: {request.url}")

        client = NewWorldAPIClient(
            transport=httpx.MockTransport(handler),
            proxy_server="",
            clock_fn=lambda: 1000.0,
        )
        with client:
            stores = client.get_stores()
            result = client.search_products(
                "store-1", filters="stores:store-1"
            )

        self.assertEqual(stores[0]["id"], "store-1")
        self.assertEqual(result["products"][0]["productId"], "1-EA-000")
        token_requests = [
            request
            for request in requests
            if request.url.path == "/api/user/get-current-user"
        ]
        self.assertEqual(len(token_requests), 1)

    def test_401_refreshes_the_guest_token_and_retries_once(self) -> None:
        token_count = 0
        search_tokens: List[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal token_count
            if request.url.path == "/api/user/get-current-user":
                token_count += 1
                return self._token_response(f"token-{token_count}")
            authorization = request.headers["Authorization"]
            search_tokens.append(authorization)
            if authorization == "Bearer token-1":
                return httpx.Response(401, json={"message": "expired"})
            return httpx.Response(
                200,
                json={
                    "products": [],
                    "totalHits": 0,
                    "totalPages": 0,
                    "page": 0,
                    "hitsPerPage": 50,
                },
            )

        client = NewWorldAPIClient(
            transport=httpx.MockTransport(handler),
            proxy_server="",
            clock_fn=lambda: 1000.0,
        )
        with client:
            result = client.search_products("store-1")

        self.assertEqual(result["products"], [])
        self.assertEqual(token_count, 2)
        self.assertEqual(search_tokens, ["Bearer token-1", "Bearer token-2"])

    def test_backoff_statuses_raise_a_typed_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/user/get-current-user":
                return self._token_response()
            return httpx.Response(429, json={"message": "slow down"})

        client = NewWorldAPIClient(
            transport=httpx.MockTransport(handler),
            proxy_server="",
            clock_fn=lambda: 1000.0,
        )
        with client:
            with self.assertRaises(NewWorldBackoffError) as caught:
                client.search_products("store-1")

        self.assertEqual(caught.exception.status_code, 429)

    def test_page_size_above_the_storefront_limit_is_rejected(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.fail("invalid page size must be rejected before any request")

        client = NewWorldAPIClient(
            transport=httpx.MockTransport(handler),
            proxy_server="",
        )
        with client:
            with self.assertRaises(ValueError):
                client.search_products("store-1", hits_per_page=51)


if __name__ == "__main__":
    unittest.main()
