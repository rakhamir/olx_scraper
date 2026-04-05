from __future__ import annotations

import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

from olx_scraper.cli import ListingFilters, main, normalize_argv, resolve_input_urls
from olx_scraper.http import OlxHttpClient, RetryLimitExceededError
from olx_scraper.models import ListingRecord


class FakeResponse:
    def __init__(
        self,
        status_code: int,
        text: str = "",
        headers: dict[str, str] | None = None,
        *,
        content: bytes | None = None,
        encoding: str | None = None,
        apparent_encoding: str | None = None,
    ) -> None:
        self.status_code = status_code
        self.headers = headers or {}
        self._content = content if content is not None else text.encode(encoding or "utf-8")
        self.encoding = encoding
        self.apparent_encoding = apparent_encoding or "utf-8"

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)

    @property
    def content(self) -> bytes:
        return self._content

    @property
    def text(self) -> str:
        return self._content.decode(self.encoding or "utf-8", errors="replace")


class CliHelperTests(unittest.TestCase):
    def test_normalize_argv_preserves_legacy_crawl_usage(self) -> None:
        self.assertEqual(
            normalize_argv(["https://www.olx.uz/list/q-car/"]),
            ["crawl", "https://www.olx.uz/list/q-car/"],
        )
        self.assertEqual(normalize_argv(["stats", "--db", "data/olx.sqlite"]), ["stats", "--db", "data/olx.sqlite"])

    def test_resolve_input_urls_merges_cli_and_file_urls(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            url_file = Path(temp_dir) / "urls.txt"
            url_file.write_text(
                "# comments are ignored\n"
                "https://www.olx.uz/list/q-car/\n"
                "https://www.olx.uz/d/obyavlenie/test-IDabc123.html\n",
                encoding="utf-8",
            )
            resolved = resolve_input_urls(
                ["https://www.olx.uz/list/q-car/", "https://www.olx.uz/list/q-phone/"],
                str(url_file),
            )
            self.assertEqual(
                resolved,
                [
                    "https://www.olx.uz/list/q-car/",
                    "https://www.olx.uz/list/q-phone/",
                    "https://www.olx.uz/d/obyavlenie/test-IDabc123.html",
                ],
            )

    def test_listing_filters_apply_promoted_seller_city_and_text_rules(self) -> None:
        record = ListingRecord(
            listing_id="1",
            title="Chevrolet Cobalt in Tashkent",
            url="https://example.com/1",
            description="Private owner sale",
            city="Tashkent",
            seller_type="private",
            is_business=False,
            is_promoted=False,
        )
        matching_filters = ListingFilters(
            skip_promoted=True,
            seller_type="private",
            city_contains="tash",
            title_contains="cobalt",
        )
        self.assertTrue(matching_filters.matches(record))

        non_matching_filters = ListingFilters(skip_promoted=False, seller_type="business")
        self.assertFalse(non_matching_filters.matches(record))

    def test_main_stats_command_writes_json_summary(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "olx.sqlite"
            json_path = Path(temp_dir) / "stats.json"
            from olx_scraper.storage import SQLiteStore

            with SQLiteStore(db_path) as store:
                store.upsert_many(
                    [
                        ListingRecord(
                            listing_id="1",
                            title="First",
                            url="https://example.com/1",
                            city="Tashkent",
                            seller_name="Alice",
                            is_business=True,
                        )
                    ]
                )

            exit_code = main(["stats", "--db", str(db_path), "--json-output", str(json_path)])
            self.assertEqual(exit_code, 0)
            self.assertTrue(json_path.exists())
            self.assertIn("total_listings", json_path.read_text(encoding="utf-8"))

    def test_main_crawl_only_new_skips_preexisting_records(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "olx.sqlite"
            summary_path = Path(temp_dir) / "summary.json"
            from olx_scraper.storage import SQLiteStore

            with SQLiteStore(db_path) as store:
                store.upsert_many(
                    [
                        ListingRecord(
                            listing_id="123",
                            title="Known listing",
                            url="https://example.com/known",
                        )
                    ]
                )

            listing_html = wrap_state(
                {
                    "listing": {
                        "listing": {
                            "pageNumber": 0,
                            "totalPages": 1,
                            "ads": [
                                {
                                    "id": 123,
                                    "title": "Known listing",
                                    "description": "Existing",
                                    "url": "https://www.olx.uz/d/obyavlenie/known-IDknown123.html",
                                    "isPromoted": False,
                                    "isBusiness": False,
                                    "location": {"cityName": "Tashkent"},
                                    "user": {"id": 1, "name": "Known"},
                                },
                                {
                                    "id": 456,
                                    "title": "New listing",
                                    "description": "Fresh",
                                    "url": "https://www.olx.uz/d/obyavlenie/new-IDnew456.html",
                                    "isPromoted": False,
                                    "isBusiness": False,
                                    "location": {"cityName": "Tashkent"},
                                    "user": {"id": 2, "name": "New"},
                                },
                            ],
                        }
                    }
                }
            )

            with patch("olx_scraper.cli.OlxHttpClient.get_text", return_value=listing_html):
                exit_code = main(
                    [
                        "crawl",
                        "https://www.olx.uz/list/q-car/",
                        "--db",
                        str(db_path),
                        "--only-new",
                        "--summary-json",
                        str(summary_path),
                    ]
                )

            self.assertEqual(exit_code, 0)
            self.assertTrue(summary_path.exists())
            summary_text = summary_path.read_text(encoding="utf-8")
            self.assertIn('"records_skipped_known": 1', summary_text)

            with SQLiteStore(db_path) as store:
                self.assertEqual(store.load_existing_ids(), {"123", "456"})

    def test_main_search_command_outputs_matching_listing(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "olx.sqlite"
            jsonl_path = Path(temp_dir) / "search.jsonl"
            from olx_scraper.storage import SQLiteStore

            with SQLiteStore(db_path) as store:
                store.upsert_many(
                    [
                        ListingRecord(
                            listing_id="1",
                            title="Chevrolet Cobalt",
                            url="https://example.com/1",
                            city="Tashkent",
                            seller_name="Alice",
                            price_raw="$10,000",
                            description="Fresh sedan",
                        ),
                        ListingRecord(
                            listing_id="2",
                            title="BYD Seagull",
                            url="https://example.com/2",
                            city="Samarkand",
                            seller_name="Bob",
                            description="Electric hatchback",
                        ),
                    ]
                )

            with patch("sys.stdout", new_callable=io.StringIO) as stdout:
                exit_code = main(
                    [
                        "search",
                        "--db",
                        str(db_path),
                        "--text",
                        "cobalt",
                        "--city",
                        "tash",
                        "--jsonl-output",
                        str(jsonl_path),
                    ]
                )

            self.assertEqual(exit_code, 0)
            self.assertIn("Chevrolet Cobalt", stdout.getvalue())
            self.assertTrue(jsonl_path.exists())


class HttpClientTests(unittest.TestCase):
    def test_get_text_retries_transient_http_status(self) -> None:
        client = OlxHttpClient(
            obey_robots=False,
            min_delay=0,
            max_delay=0,
            max_retries=1,
            retry_backoff=0,
        )
        client.session.get = Mock(
            side_effect=[
                FakeResponse(429, text="busy", headers={"Retry-After": "0"}),
                FakeResponse(200, text="ok"),
            ]
        )

        with patch("olx_scraper.http.time.sleep"):
            text = client.get_text("https://www.olx.uz/list/q-car/")

        self.assertEqual(text, "ok")
        self.assertEqual(client.session.get.call_count, 2)
        client.session.close()

    def test_get_text_raises_after_retry_budget_exhausted(self) -> None:
        client = OlxHttpClient(
            obey_robots=False,
            min_delay=0,
            max_delay=0,
            max_retries=1,
            retry_backoff=0,
        )
        client.session.get = Mock(side_effect=[FakeResponse(503, text="busy"), FakeResponse(503, text="still busy")])

        with patch("olx_scraper.http.time.sleep"):
            with self.assertRaises(RetryLimitExceededError):
                client.get_text("https://www.olx.uz/list/q-car/")

        self.assertEqual(client.session.get.call_count, 2)
        client.session.close()

    def test_get_text_redecodes_utf8_html_when_server_declares_latin1(self) -> None:
        client = OlxHttpClient(
            obey_robots=False,
            min_delay=0,
            max_delay=0,
            max_retries=0,
        )
        html = '<html><head><meta charset="utf-8"></head><body>Ташкент</body></html>'
        client.session.get = Mock(
            return_value=FakeResponse(
                200,
                headers={"Content-Type": "text/html"},
                content=html.encode("utf-8"),
                encoding="ISO-8859-1",
                apparent_encoding="utf-8",
            )
        )

        text = client.get_text("https://www.olx.uz/list/q-car/")
        self.assertIn("Ташкент", text)
        client.session.close()


if __name__ == "__main__":
    unittest.main()


def wrap_state(state: dict) -> str:
    import json

    encoded = json.dumps(json.dumps(state, ensure_ascii=False), ensure_ascii=False)
    return f"<html><script>window.__PRERENDERED_STATE__= {encoded};</script></html>"
