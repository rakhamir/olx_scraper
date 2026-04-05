from __future__ import annotations

import csv
import json
from pathlib import Path
import sqlite3
from typing import Any, Iterable

from .models import ListingRecord


SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
    listing_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    description TEXT,
    price_amount REAL,
    price_currency TEXT,
    price_raw TEXT,
    category_id TEXT,
    category_type TEXT,
    city TEXT,
    district TEXT,
    region TEXT,
    location_path TEXT,
    latitude REAL,
    longitude REAL,
    seller_name TEXT,
    seller_id TEXT,
    seller_type TEXT,
    is_business INTEGER,
    is_promoted INTEGER,
    search_reason TEXT,
    created_at TEXT,
    refreshed_at TEXT,
    valid_to TEXT,
    image_urls TEXT NOT NULL,
    attributes TEXT NOT NULL,
    source_page TEXT,
    scraped_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_listings_city ON listings(city);
CREATE INDEX IF NOT EXISTS idx_listings_created_at ON listings(created_at);
CREATE INDEX IF NOT EXISTS idx_listings_is_promoted ON listings(is_promoted);
CREATE INDEX IF NOT EXISTS idx_listings_seller_type ON listings(seller_type);
"""


class SQLiteStore:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.db_path)
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(SCHEMA)
        self.connection.commit()

    def __enter__(self) -> "SQLiteStore":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def upsert_many(self, records: Iterable[ListingRecord]) -> None:
        field_names = ListingRecord.flat_field_names()
        placeholders = ", ".join([f":{field_name}" for field_name in field_names])
        assignments = ", ".join(
            [f"{field_name}=excluded.{field_name}" for field_name in field_names if field_name != "listing_id"]
        )
        statement = (
            f"INSERT INTO listings ({', '.join(field_names)}) "
            f"VALUES ({placeholders}) "
            f"ON CONFLICT(listing_id) DO UPDATE SET {assignments};"
        )

        with self.connection:
            self.connection.executemany(
                statement,
                [record.to_flat_dict() for record in records],
            )

    def load_existing_ids(self) -> set[str]:
        rows = self.connection.execute("SELECT listing_id FROM listings")
        return {row[0] for row in rows}

    def summarize_database(
        self,
        *,
        top_cities_limit: int = 5,
        top_sellers_limit: int = 5,
    ) -> dict[str, Any]:
        summary = {
            "total_listings": self._fetch_scalar("SELECT COUNT(*) FROM listings"),
            "promoted_listings": self._fetch_scalar(
                "SELECT COUNT(*) FROM listings WHERE is_promoted = 1"
            ),
            "business_listings": self._fetch_scalar(
                "SELECT COUNT(*) FROM listings WHERE is_business = 1"
            ),
            "private_listings": self._fetch_scalar(
                "SELECT COUNT(*) FROM listings WHERE is_business = 0"
            ),
            "listings_with_price": self._fetch_scalar(
                "SELECT COUNT(*) FROM listings WHERE price_amount IS NOT NULL"
            ),
            "unique_cities": self._fetch_scalar(
                "SELECT COUNT(DISTINCT city) FROM listings WHERE city IS NOT NULL AND TRIM(city) != ''"
            ),
            "first_created_at": self._fetch_scalar(
                "SELECT MIN(created_at) FROM listings WHERE created_at IS NOT NULL"
            ),
            "last_created_at": self._fetch_scalar(
                "SELECT MAX(created_at) FROM listings WHERE created_at IS NOT NULL"
            ),
            "last_scraped_at": self._fetch_scalar(
                "SELECT MAX(scraped_at) FROM listings WHERE scraped_at IS NOT NULL"
            ),
            "top_cities": self._fetch_ranked_rows(
                """
                SELECT city, COUNT(*) AS listing_count
                FROM listings
                WHERE city IS NOT NULL AND TRIM(city) != ''
                GROUP BY city
                ORDER BY listing_count DESC, city ASC
                LIMIT ?
                """,
                top_cities_limit,
                label_key="city",
            ),
            "top_sellers": self._fetch_ranked_rows(
                """
                SELECT seller_name, COUNT(*) AS listing_count
                FROM listings
                WHERE seller_name IS NOT NULL AND TRIM(seller_name) != ''
                GROUP BY seller_name
                ORDER BY listing_count DESC, seller_name ASC
                LIMIT ?
                """,
                top_sellers_limit,
                label_key="seller_name",
            ),
        }
        return summary

    def query_listings(
        self,
        *,
        text_query: str | None = None,
        city_contains: str | None = None,
        seller_contains: str | None = None,
        seller_type: str = "any",
        promoted: str = "any",
        min_price: float | None = None,
        max_price: float | None = None,
        limit: int = 20,
        sort_by: str = "scraped_at",
        descending: bool = True,
    ) -> list[ListingRecord]:
        sort_fields = {
            "created_at": "created_at",
            "scraped_at": "scraped_at",
            "price_amount": "price_amount",
            "title": "title",
            "city": "city",
        }
        if sort_by not in sort_fields:
            raise ValueError(f"Unsupported sort field: {sort_by}")

        query = f"SELECT {', '.join(ListingRecord.flat_field_names())} FROM listings WHERE 1 = 1"
        params: list[Any] = []

        if text_query:
            pattern = f"%{text_query}%"
            query += (
                " AND (title LIKE ? COLLATE NOCASE "
                "OR description LIKE ? COLLATE NOCASE "
                "OR location_path LIKE ? COLLATE NOCASE)"
            )
            params.extend([pattern, pattern, pattern])

        if city_contains:
            pattern = f"%{city_contains}%"
            query += (
                " AND (city LIKE ? COLLATE NOCASE "
                "OR district LIKE ? COLLATE NOCASE "
                "OR region LIKE ? COLLATE NOCASE "
                "OR location_path LIKE ? COLLATE NOCASE)"
            )
            params.extend([pattern, pattern, pattern, pattern])

        if seller_contains:
            pattern = f"%{seller_contains}%"
            query += " AND seller_name LIKE ? COLLATE NOCASE"
            params.append(pattern)

        if seller_type == "business":
            query += " AND (is_business = 1 OR seller_type = 'business')"
        elif seller_type == "private":
            query += (
                " AND (is_business = 0 OR seller_type IN ('private', 'owner', 'person', 'individual'))"
            )

        if promoted == "only":
            query += " AND is_promoted = 1"
        elif promoted == "exclude":
            query += " AND (is_promoted = 0 OR is_promoted IS NULL)"

        if min_price is not None:
            query += " AND price_amount >= ?"
            params.append(min_price)

        if max_price is not None:
            query += " AND price_amount <= ?"
            params.append(max_price)

        direction = "DESC" if descending else "ASC"
        sort_field = sort_fields[sort_by]
        query += f" ORDER BY {sort_field} IS NULL ASC, {sort_field} {direction}, listing_id ASC LIMIT ?"
        params.append(limit)

        rows = self.connection.execute(query, params).fetchall()
        return [ListingRecord.from_db_row(row) for row in rows]

    def _fetch_scalar(self, query: str) -> Any:
        row = self.connection.execute(query).fetchone()
        if row is None:
            return None
        if isinstance(row, sqlite3.Row):
            return row[0]
        return row[0]

    def _fetch_ranked_rows(
        self,
        query: str,
        limit: int,
        *,
        label_key: str,
    ) -> list[dict[str, Any]]:
        rows = self.connection.execute(query, (limit,)).fetchall()
        return [
            {label_key: row[0], "listing_count": row[1]}
            for row in rows
        ]

    def close(self) -> None:
        self.connection.close()


def export_jsonl(records: Iterable[ListingRecord], output_path: str | Path) -> None:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record.to_serializable_dict(), ensure_ascii=False))
            handle.write("\n")


def export_csv(records: Iterable[ListingRecord], output_path: str | Path) -> None:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    field_names = ListingRecord.flat_field_names()
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=field_names)
        writer.writeheader()
        for record in records:
            writer.writerow(record.to_flat_dict())
