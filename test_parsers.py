from __future__ import annotations

import json
import tempfile
import unittest

from olx_scraper.models import ListingRecord, extract_price, redact_contact_data
from olx_scraper.parsers import parse_detail_page, parse_listing_page, set_page_number
from olx_scraper.storage import SQLiteStore


def wrap_state(state: dict) -> str:
    encoded = json.dumps(json.dumps(state, ensure_ascii=False), ensure_ascii=False)
    return f"<html><script>window.__PRERENDERED_STATE__= {encoded};</script></html>"


class ParserTests(unittest.TestCase):
    def test_parse_listing_page(self) -> None:
        state = {
            "listing": {
                "listing": {
                    "pageNumber": 0,
                    "totalPages": 3,
                    "ads": [
                        {
                            "id": 123,
                            "title": "Chevrolet Cobalt",
                            "description": "Fresh car<br />Call +998 90 123 45 67",
                            "category": {"id": 1, "type": "transport"},
                            "map": {"lat": 41.3, "lon": 69.2},
                            "isBusiness": False,
                            "url": "https://www.olx.uz/d/obyavlenie/test-IDabc123.html",
                            "isPromoted": True,
                            "createdTime": "2026-04-05T12:00:00+05:00",
                            "lastRefreshTime": "2026-04-05T13:00:00+05:00",
                            "validToTime": "2026-04-12T13:00:00+05:00",
                            "price": {"value": 10000, "currency": "USD", "displayValue": "$10,000"},
                            "photos": ["https://img.example/1.jpg"],
                            "location": {
                                "cityName": "Tashkent",
                                "districtName": "Mirabad",
                                "regionName": "Tashkent Region",
                                "pathName": "Tashkent Region, Tashkent, Mirabad",
                            },
                            "params": [{"key": "year", "value": "2023"}],
                            "user": {"id": 7, "name": "Seller"},
                            "searchReason": "organic",
                        }
                    ],
                }
            }
        }
        html = wrap_state(state)
        result = parse_listing_page(html, "https://www.olx.uz/list/q-cobalt/")
        self.assertEqual(result.current_page, 1)
        self.assertEqual(result.total_pages, 3)
        self.assertEqual(len(result.records), 1)
        record = result.records[0]
        self.assertEqual(record.listing_id, "123")
        self.assertEqual(record.price_currency, "USD")
        self.assertIn("[redacted-phone]", record.description or "")
        self.assertEqual(record.attributes["year"], "2023")

    def test_parse_detail_page(self) -> None:
        state = {
            "ad": {
                "ad": {
                    "id": 777,
                    "title": "BYD Seagull",
                    "description": "Electric hatchback",
                    "category": {"id": 2, "type": "transport"},
                    "map": {"lat": 41.31, "lon": 69.28},
                    "isBusiness": True,
                    "url": "https://www.olx.uz/d/obyavlenie/byd-IDseagull.html",
                    "isPromoted": False,
                    "createdTime": "2026-04-05T10:00:00+05:00",
                    "lastRefreshTime": "2026-04-05T10:30:00+05:00",
                    "validToTime": "2026-04-12T10:30:00+05:00",
                    "price": {"value": 487500, "currency": "UZS", "displayValue": "487 500 сум"},
                    "photos": ["https://img.example/byd.jpg"],
                    "location": {
                        "cityName": "Tashkent",
                        "districtName": "Mirabad",
                        "regionName": "Tashkent Region",
                        "pathName": "Tashkent Region, Tashkent, Mirabad",
                    },
                    "params": [{"key": "fuel", "normalizedValue": "electric"}],
                    "user": {"id": 11, "name": "CAR24.UZ"},
                }
            }
        }
        html = wrap_state(state)
        record = parse_detail_page(html, "https://www.olx.uz/d/obyavlenie/byd-IDseagull.html")
        self.assertEqual(record.listing_id, "777")
        self.assertEqual(record.seller_name, "CAR24.UZ")
        self.assertTrue(record.is_business)
        self.assertEqual(record.attributes["fuel"], "electric")

    def test_set_page_number(self) -> None:
        self.assertEqual(
            set_page_number("https://www.olx.uz/list/q-car/", 2),
            "https://www.olx.uz/list/q-car/?page=2",
        )
        self.assertEqual(
            set_page_number("https://www.olx.uz/list/q-car/?page=4&currency=usd", 1),
            "https://www.olx.uz/list/q-car/?currency=usd",
        )

    def test_redact_contact_data(self) -> None:
        redacted = redact_contact_data("Phone +998 90 111 22 33 and me@example.com")
        self.assertEqual(redacted, "Phone [redacted-phone] and [redacted-email]")

    def test_extract_price_infers_amount_and_currency_from_display_text(self) -> None:
        amount, currency, raw_value = extract_price({"displayValue": "$10,000"})
        self.assertEqual(raw_value, "$10,000")
        self.assertEqual(str(amount), "10000")
        self.assertEqual(currency, "USD")

        amount_uzs, currency_uzs, _ = extract_price("487 500 сум")
        self.assertEqual(str(amount_uzs), "487500")
        self.assertEqual(currency_uzs, "UZS")


class StorageTests(unittest.TestCase):
    def test_sqlite_upsert(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SQLiteStore(f"{temp_dir}/olx.sqlite")
            try:
                first = ListingRecord(
                    listing_id="1",
                    title="First title",
                    url="https://example.com/a",
                )
                second = ListingRecord(
                    listing_id="1",
                    title="Updated title",
                    url="https://example.com/a",
                )
                store.upsert_many([first])
                store.upsert_many([second])
                row = store.connection.execute(
                    "SELECT title FROM listings WHERE listing_id = ?",
                    ("1",),
                ).fetchone()
                self.assertEqual(row[0], "Updated title")
            finally:
                store.close()

    def test_storage_summary_and_existing_ids(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            with SQLiteStore(f"{temp_dir}/olx.sqlite") as store:
                store.upsert_many(
                    [
                        ListingRecord(
                            listing_id="1",
                            title="First",
                            url="https://example.com/1",
                            city="Tashkent",
                            seller_name="Alice",
                            is_business=True,
                            is_promoted=False,
                            created_at="2026-04-01T12:00:00+05:00",
                            price_amount=None,
                        ),
                        ListingRecord(
                            listing_id="2",
                            title="Second",
                            url="https://example.com/2",
                            city="Samarkand",
                            seller_name="Bob",
                            is_business=False,
                            is_promoted=True,
                            created_at="2026-04-02T12:00:00+05:00",
                        ),
                    ]
                )
                self.assertEqual(store.load_existing_ids(), {"1", "2"})
                summary = store.summarize_database(top_cities_limit=2, top_sellers_limit=2)
                self.assertEqual(summary["total_listings"], 2)
                self.assertEqual(summary["promoted_listings"], 1)
                self.assertEqual(summary["business_listings"], 1)
                self.assertEqual(summary["private_listings"], 1)
                self.assertEqual(len(summary["top_cities"]), 2)


if __name__ == "__main__":
    unittest.main()
