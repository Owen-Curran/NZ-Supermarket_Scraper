"""Tests for the root-to-leaf ``categoryPath`` added to every scraper item."""

from __future__ import annotations

import json
import unittest
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.scrapers import newworld, paknsave
from src.scrapers.base import (
    merge_category_path,
    normalize_category_path,
    normalize_product,
)
from src.scrapers.freshchoice import (
    MyfoodlinkScraper,
    extract_category_path_from_html,
    parse_products_from_html,
)


API_CASES = (
    (
        "newworld",
        newworld.normalize_newworld_product,
        newworld.NewWorldScraper,
        "Christmas",
    ),
    (
        "paknsave",
        paknsave.normalize_paknsave_product,
        paknsave.PakNSaveScraper,
        "Super Deals Week 1",
    ),
)


def _api_product(
    product_id: str = "5010717-EA-000",
    name: str = "Standard Milk",
) -> Dict[str, Any]:
    return {
        "productId": product_id,
        "name": name,
        "displayName": "2L",
        "saleType": "UNITS",
        "singlePrice": {"price": 399},
    }


def _breadcrumb_items(
    names_and_urls: Sequence[Tuple[str, str]],
) -> List[Dict[str, Any]]:
    return [
        {
            "@type": "ListItem",
            "position": position,
            "item": {"@id": url, "name": name},
        }
        for position, (name, url) in enumerate(names_and_urls, start=1)
    ]


def _freshchoice_html(
    title: str,
    price: str,
    line_id: str,
    breadcrumbs: Optional[Sequence[Tuple[str, str]]] = None,
    *,
    graph: bool = False,
) -> str:
    """Build a minimal Myfoodlink product page with a JSON-LD breadcrumb."""
    parts = ["<!doctype html><html><head><title>FreshChoice</title>"]
    if breadcrumbs is not None:
        breadcrumb = {
            "@context": "https://schema.org",
            "@type": "BreadcrumbList",
            "itemListElement": _breadcrumb_items(breadcrumbs),
        }
        data: Dict[str, Any] = (
            {"@context": "https://schema.org", "@graph": [breadcrumb]}
            if graph
            else breadcrumb
        )
        parts.append(
            '<script type="application/ld+json">'
            + json.dumps(data)
            + "</script>"
        )
    parts.append(
        "<body><div class='TalkerGrid__Item'><div class='talker' id='line_"
        + line_id
        + "'><span class='talker__title'>"
        + title
        + "</span><span class='price__sell'>"
        + price
        + "</span></div></div></body></html>"
    )
    return "".join(parts)


class CategoryPathHelperTests(unittest.TestCase):
    def test_normalizes_and_trims_path_segments(self) -> None:
        self.assertEqual(
            normalize_category_path(
                [" Fridge,   Deli & Eggs ", None, "  ", "Eggs"]
            ),
            ["Fridge, Deli & Eggs", "Eggs"],
        )
        self.assertEqual(normalize_category_path(" Bakery "), ["Bakery"])
        self.assertEqual(normalize_category_path(None), [])
        self.assertEqual(normalize_category_path([]), [])

    def test_merge_keeps_first_path_unless_candidate_is_deeper(self) -> None:
        self.assertEqual(
            merge_category_path(
                ["Fridge, Deli & Eggs", "Eggs"],
                ["Fridge, Deli & Eggs", "Eggs", "Free Range Eggs"],
            ),
            ["Fridge, Deli & Eggs", "Eggs", "Free Range Eggs"],
        )
        self.assertEqual(
            merge_category_path(
                ["Fridge, Deli & Eggs", "Eggs", "Free Range Eggs"],
                ["Fridge, Deli & Eggs", "Eggs"],
            ),
            ["Fridge, Deli & Eggs", "Eggs", "Free Range Eggs"],
        )
        self.assertEqual(
            merge_category_path(["Bakery", "Bread"], ["Fruit", "Apples"]),
            ["Bakery", "Bread"],
        )
        self.assertEqual(merge_category_path(None, ["Bakery"]), ["Bakery"])
        self.assertEqual(merge_category_path(["Bakery"], []), ["Bakery"])
        # Prefix comparison is case-insensitive.
        self.assertEqual(
            merge_category_path(["dairy & eggs"], ["Dairy & Eggs", "Eggs"]),
            ["Dairy & Eggs", "Eggs"],
        )

    def test_normalize_product_always_includes_a_clean_category_path(self) -> None:
        item = normalize_product(
            store_slug="nelsoncity",
            title="Free Range Eggs 12 Pack",
            price=7.5,
            line_id="42",
            category_path=[" Dairy & Eggs ", "", "Free Range Eggs"],
        )
        assert item is not None
        self.assertEqual(
            item["categoryPath"], ["Dairy & Eggs", "Free Range Eggs"]
        )

        no_path = normalize_product(
            store_slug="nelsoncity",
            title="Bread",
            price=1.5,
            line_id="43",
        )
        assert no_path is not None
        self.assertEqual(no_path["categoryPath"], [])


class ApiCategoryPathTests(unittest.TestCase):
    def test_category_trees_are_sorted_and_promo_trees_skipped(self) -> None:
        for name, normalizer, _scraper, promo in API_CASES:
            with self.subTest(chain=name):
                product = _api_product()
                product["categoryTrees"] = [
                    {
                        "level0": promo,
                        "level1": promo,
                        "level2": "Promotional aisle",
                        "badgeSmallUrl": "https://cdn.example.test/badge.png",
                    },
                    {
                        # Deliberately not in level order: response key order
                        # must not determine the path order.
                        "level2": "Fresh Milk",
                        "level0": " Fridge,   Deli & Eggs ",
                        "level1": "Milk",
                        "brand": {"nested": "ignored"},
                    },
                ]

                item = normalizer(product, "papakura")

                assert item is not None
                self.assertEqual(
                    item["categoryPath"],
                    ["Fridge, Deli & Eggs", "Milk", "Fresh Milk"],
                )

    def test_flat_category_fields_are_used_without_category_trees(self) -> None:
        for name, normalizer, _scraper, _promo in API_CASES:
            with self.subTest(chain=name):
                product = _api_product()
                product["category0NI"] = "Fridge, Deli & Eggs"
                product["category1NI"] = "Milk"
                product["category2NI"] = "Fresh Milk"

                item = normalizer(product, "papakura")

                assert item is not None
                self.assertEqual(
                    item["categoryPath"],
                    ["Fridge, Deli & Eggs", "Milk", "Fresh Milk"],
                )

    def test_missing_or_blank_category_data_gives_an_empty_path(self) -> None:
        for name, normalizer, _scraper, _promo in API_CASES:
            with self.subTest(chain=name):
                product = _api_product()
                product["categoryTrees"] = [
                    None,
                    {},
                    {"level0": "  ", "level1": None},
                ]

                item = normalizer(product, "papakura")

                assert item is not None
                self.assertEqual(item["categoryPath"], [])

    def test_crawl_path_fills_products_without_category_data(self) -> None:
        for name, _normalizer, scraper_cls, _promo in API_CASES:
            with self.subTest(chain=name):
                collected: Dict[str, Dict[str, Any]] = {}
                scraper_cls._add_products(
                    [_api_product()],
                    "papakura",
                    collected,
                    category_path=[" Fridge, Deli & Eggs ", "Milk"],
                )

                self.assertEqual(
                    collected["papakura_5010717-EA-000"]["categoryPath"],
                    ["Fridge, Deli & Eggs", "Milk"],
                )

    def test_a_deeper_crawl_path_refines_a_duplicate(self) -> None:
        for name, _normalizer, scraper_cls, _promo in API_CASES:
            with self.subTest(chain=name):
                collected: Dict[str, Dict[str, Any]] = {}
                product = _api_product()

                scraper_cls._add_products(
                    [product],
                    "papakura",
                    collected,
                    category_path=["Fridge, Deli & Eggs", "Eggs"],
                )
                scraper_cls._add_products(
                    [product],
                    "papakura",
                    collected,
                    category_path=[
                        "Fridge, Deli & Eggs",
                        "Eggs",
                        "Free Range Eggs",
                    ],
                )
                # A later, shallower listing must not overwrite the leaf path.
                scraper_cls._add_products(
                    [product],
                    "papakura",
                    collected,
                    category_path=["Fridge, Deli & Eggs"],
                )

                self.assertEqual(len(collected), 1)
                self.assertEqual(
                    collected["papakura_5010717-EA-000"]["categoryPath"],
                    [
                        "Fridge, Deli & Eggs",
                        "Eggs",
                        "Free Range Eggs",
                    ],
                )

    def test_product_category_tree_takes_precedence_over_crawl_path(self) -> None:
        for name, _normalizer, scraper_cls, _promo in API_CASES:
            with self.subTest(chain=name):
                product = _api_product()
                product["categoryTrees"] = [
                    {
                        "level0": "Fridge, Deli & Eggs",
                        "level1": "Milk",
                        "level2": "Fresh Milk",
                    }
                ]
                collected: Dict[str, Dict[str, Any]] = {}

                scraper_cls._add_products(
                    [product],
                    "papakura",
                    collected,
                    category_path=["Bakery"],
                )

                self.assertEqual(
                    collected["papakura_5010717-EA-000"]["categoryPath"],
                    ["Fridge, Deli & Eggs", "Milk", "Fresh Milk"],
                )


class FreshChoiceCategoryPathTests(unittest.TestCase):
    def test_json_ld_breadcrumb_keeps_category_children_only(self) -> None:
        breadcrumbs = [
            ("FreshChoice Nelson City", "https://nelsoncity.store.freshchoice.co.nz/"),
            ("All Products", "https://nelsoncity.store.freshchoice.co.nz/browse"),
            (
                "Dairy & Eggs",
                "https://nelsoncity.store.freshchoice.co.nz/category/dairy-eggs",
            ),
            (
                "Free Range Eggs",
                "https://nelsoncity.store.freshchoice.co.nz/category/dairy-eggs/eggs",
            ),
        ]
        html = (
            "<html><head><script type='application/ld+json'>"
            + json.dumps(
                {
                    "@context": "https://schema.org",
                    "@type": "BreadcrumbList",
                    "itemListElement": _breadcrumb_items(breadcrumbs),
                }
            )
            + "</script></head></html>"
        )

        self.assertEqual(
            extract_category_path_from_html(html),
            ["Dairy & Eggs", "Free Range Eggs"],
        )

    def test_json_ld_graph_is_flattened(self) -> None:
        html = _freshchoice_html(
            "Free Range Eggs 12 Pack",
            "$7.50",
            "42",
            [
                ("Home", "https://nelsoncity.store.freshchoice.co.nz/"),
                ("All Products", "https://nelsoncity.store.freshchoice.co.nz/browse"),
                (
                    "Dairy & Eggs",
                    "https://nelsoncity.store.freshchoice.co.nz/category/dairy-eggs",
                ),
                (
                    "Eggs",
                    "https://nelsoncity.store.freshchoice.co.nz/category/dairy-eggs/eggs",
                ),
            ],
            graph=True,
        )

        self.assertEqual(
            extract_category_path_from_html(html),
            ["Dairy & Eggs", "Eggs"],
        )

    def test_json_ld_list_item_with_name_and_string_url(self) -> None:
        base = "https://nelsoncity.store.freshchoice.co.nz"
        html = (
            "<html><head><script type='application/ld+json'>"
            + json.dumps(
                {
                    "@context": "https://schema.org",
                    "@type": "BreadcrumbList",
                    "itemListElement": [
                        {
                            "@type": "ListItem",
                            "position": index,
                            "name": name,
                            "item": url,
                        }
                        for index, (name, url) in enumerate(
                            [
                                ("Home", base + "/"),
                                ("All Products", base + "/browse"),
                                ("Dairy & Eggs", base + "/category/dairy-eggs"),
                                (
                                    "Free Range Eggs",
                                    base + "/category/dairy-eggs/eggs",
                                ),
                            ],
                            start=1,
                        )
                    ],
                }
            )
            + "</script></head></html>"
        )

        self.assertEqual(
            extract_category_path_from_html(html),
            ["Dairy & Eggs", "Free Range Eggs"],
        )

    def test_json_ld_names_are_used_when_urls_are_not_category_links(self) -> None:
        html = _freshchoice_html(
            "White Bread",
            "$2.50",
            "43",
            [
                ("Home - Nelson City", "https://nelsoncity.store.freshchoice.co.nz/"),
                ("All Products", "https://nelsoncity.store.freshchoice.co.nz/"),
                ("Bakery", "https://nelsoncity.store.freshchoice.co.nz/"),
                ("Bread", "https://nelsoncity.store.freshchoice.co.nz/"),
            ],
        )

        self.assertEqual(
            extract_category_path_from_html(html), ["Bakery", "Bread"]
        )

    def test_visible_breadcrumb_is_the_fallback_without_json_ld(self) -> None:
        html = (
            "<html><body><ol class='Breadcrumb__List'>"
            "<li class='Breadcrumb__Item'><a href='/'>Home</a></li>"
            "<li class='Breadcrumb__Item'><a href='/browse'>All Products</a></li>"
            "<li class='Breadcrumb__Item'>"
            "<a href='/category/dairy-eggs'>Dairy &amp; Eggs</a></li>"
            "<li class='Breadcrumb__Item'>"
            "<a href='/category/dairy-eggs/eggs'>Eggs</a></li>"
            "</ol></body></html>"
        )

        self.assertEqual(
            extract_category_path_from_html(html), ["Dairy & Eggs", "Eggs"]
        )

    def test_parse_products_reads_the_page_breadcrumb(self) -> None:
        html = _freshchoice_html(
            "Free Range Eggs 12 Pack",
            "$7.50",
            "42",
            [
                ("Home", "https://nelsoncity.store.freshchoice.co.nz/"),
                ("All Products", "https://nelsoncity.store.freshchoice.co.nz/browse"),
                (
                    "Dairy & Eggs",
                    "https://nelsoncity.store.freshchoice.co.nz/category/dairy-eggs",
                ),
                (
                    "Eggs",
                    "https://nelsoncity.store.freshchoice.co.nz/category/dairy-eggs/eggs",
                ),
            ],
        )

        items = parse_products_from_html(
            html, "nelsoncity", "https://nelsoncity.store.freshchoice.co.nz"
        )

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["categoryPath"], ["Dairy & Eggs", "Eggs"])

    def test_parse_products_accepts_an_explicit_cleaned_path(self) -> None:
        html = _freshchoice_html("White Bread", "$2.50", "43", None)

        items = parse_products_from_html(
            html,
            "nelsoncity",
            "https://nelsoncity.store.freshchoice.co.nz",
            category_path=[" Bakery ", "", "Bread"],
        )

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["categoryPath"], ["Bakery", "Bread"])

    def test_scrape_store_refines_a_duplicate_to_its_deeper_path(self) -> None:
        base = MyfoodlinkScraper.store_base_url("nelsoncity")
        sitemap_url = base + "/sitemap.xml"
        shallow_url = base + "/category/eggs"
        deep_url = base + "/category/free-range-eggs"
        sitemap = (
            "<?xml version='1.0' encoding='UTF-8'?>"
            "<urlset xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'>"
            f"<url><loc>{shallow_url}</loc></url>"
            f"<url><loc>{deep_url}</loc></url>"
            "</urlset>"
        )
        shallow = _freshchoice_html(
            "Free Range Eggs 12 Pack",
            "$7.50",
            "42",
            [
                ("Home", base + "/"),
                ("All Products", base + "/browse"),
                ("Dairy & Eggs", base + "/category/dairy-eggs"),
                ("Eggs", shallow_url),
            ],
        )
        deep = _freshchoice_html(
            "Free Range Eggs 12 Pack",
            "$7.50",
            "42",
            [
                ("Home", base + "/"),
                ("All Products", base + "/browse"),
                ("Dairy & Eggs", base + "/category/dairy-eggs"),
                ("Eggs", shallow_url),
                ("Free Range Eggs", deep_url),
            ],
        )
        responses = {
            sitemap_url: (200, sitemap, sitemap_url),
            shallow_url: (200, shallow, shallow_url),
            deep_url: (200, deep, deep_url),
        }

        def fetch_url(
            _store_slug: str, url: str, _is_xml: bool
        ) -> Tuple[int, str, str]:
            return responses[url]

        scraper = MyfoodlinkScraper(
            min_delay=0,
            max_delay=0,
            fetch_fn=fetch_url,
            sleep_fn=lambda _seconds: None,
        )

        result = scraper.scrape_store("nelsoncity")

        self.assertIsNone(result.error)
        self.assertEqual(result.aisles_crawled, 2)
        self.assertEqual(len(result.items), 1)
        self.assertEqual(
            result.items[0]["categoryPath"],
            ["Dairy & Eggs", "Eggs", "Free Range Eggs"],
        )


if __name__ == "__main__":
    unittest.main()
