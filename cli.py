from __future__ import annotations

import argparse
from collections import OrderedDict
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import sys
from typing import Any, Iterable

import requests

from .http import DEFAULT_USER_AGENT, OlxHttpClient, OlxHttpError
from .models import ListingRecord, merge_records
from .parsers import (
    OlxParseError,
    detect_page_kind,
    parse_detail_page,
    parse_detail_page_fallback,
    parse_listing_page,
    set_page_number,
)
from .storage import SQLiteStore, export_csv, export_jsonl

KNOWN_COMMANDS = {"crawl", "stats", "search"}


def positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("Value must be greater than 0.")
    return parsed


def non_negative_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("Value must be greater than or equal to 0.")
    return parsed


def non_negative_float(value: str) -> float:
    parsed = float(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("Value must be greater than or equal to 0.")
    return parsed


@dataclass(slots=True)
class ListingFilters:
    skip_promoted: bool = False
    seller_type: str = "any"
    city_contains: str | None = None
    title_contains: str | None = None

    def matches(self, record: ListingRecord) -> bool:
        if self.skip_promoted and record.is_promoted:
            return False

        if self.seller_type == "business":
            if record.is_business is not True and normalize_text(record.seller_type) != "business":
                return False
        elif self.seller_type == "private":
            normalized_seller_type = normalize_text(record.seller_type)
            private_markers = {"private", "owner", "person", "individual"}
            if record.is_business is True:
                return False
            if record.is_business is None and normalized_seller_type not in private_markers:
                return False

        if self.city_contains:
            haystack = " ".join(
                value for value in [record.city, record.district, record.region, record.location_path] if value
            )
            if normalize_text(self.city_contains) not in normalize_text(haystack):
                return False

        if self.title_contains:
            haystack = " ".join(value for value in [record.title, record.description] if value)
            if normalize_text(self.title_contains) not in normalize_text(haystack):
                return False

        return True


@dataclass(slots=True)
class RunStats:
    input_urls: int = 0
    listing_pages_fetched: int = 0
    detail_pages_fetched: int = 0
    records_seen: int = 0
    records_kept: int = 0
    records_filtered_out: int = 0
    records_skipped_known: int = 0
    duplicate_detail_fetches_avoided: int = 0
    unique_records_saved: int = 0

    def to_dict(self) -> dict[str, int]:
        return asdict(self)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m olx_scraper",
        description="Robots-aware OLX scraper for public OLX data.",
    )
    subparsers = parser.add_subparsers(dest="command")

    crawl_parser = subparsers.add_parser(
        "crawl",
        help="Scrape OLX listing/detail pages into SQLite, JSONL, or CSV.",
    )
    add_crawl_arguments(crawl_parser)
    crawl_parser.set_defaults(command="crawl")

    stats_parser = subparsers.add_parser(
        "stats",
        help="Inspect an existing scraper SQLite database.",
    )
    add_stats_arguments(stats_parser)
    stats_parser.set_defaults(command="stats")

    search_parser = subparsers.add_parser(
        "search",
        help="Query listings already stored in SQLite.",
    )
    add_search_arguments(search_parser)
    search_parser.set_defaults(command="search")
    return parser


def add_crawl_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "urls",
        nargs="*",
        help="One or more OLX listing or detail URLs to scrape.",
    )
    parser.add_argument(
        "--url-file",
        default=None,
        help="Optional text file containing one URL per line.",
    )
    parser.add_argument(
        "--pages",
        type=positive_int,
        default=1,
        help="How many listing pages to fetch from each starting listing URL.",
    )
    parser.add_argument(
        "--max-ads",
        type=positive_int,
        default=None,
        help="Stop after collecting this many unique ads.",
    )
    parser.add_argument(
        "--fetch-details",
        action="store_true",
        help="Fetch each detail page after parsing listing pages for richer data.",
    )
    parser.add_argument(
        "--only-new",
        action="store_true",
        help="Skip listings that already exist in the target SQLite database.",
    )
    parser.add_argument(
        "--skip-promoted",
        action="store_true",
        help="Drop promoted ads from the result set.",
    )
    parser.add_argument(
        "--seller-type",
        choices=("any", "business", "private"),
        default="any",
        help="Keep all sellers or only business/private listings.",
    )
    parser.add_argument(
        "--city-contains",
        default=None,
        help="Keep only records whose city/location contains this text.",
    )
    parser.add_argument(
        "--title-contains",
        default=None,
        help="Keep only records whose title or description contains this text.",
    )
    parser.add_argument(
        "--db",
        default="data/olx.sqlite",
        help="SQLite database path for upserted results.",
    )
    parser.add_argument(
        "--jsonl",
        default=None,
        help="Optional JSONL export path.",
    )
    parser.add_argument(
        "--csv",
        default=None,
        help="Optional CSV export path.",
    )
    parser.add_argument(
        "--summary-json",
        default=None,
        help="Optional JSON file with crawl summary statistics.",
    )
    parser.add_argument(
        "--delay-min",
        type=non_negative_float,
        default=1.0,
        help="Minimum delay between requests in seconds.",
    )
    parser.add_argument(
        "--delay-max",
        type=non_negative_float,
        default=3.0,
        help="Maximum delay between requests in seconds.",
    )
    parser.add_argument(
        "--timeout",
        type=positive_int,
        default=30,
        help="Per-request timeout in seconds.",
    )
    parser.add_argument(
        "--max-retries",
        type=non_negative_int,
        default=2,
        help="Retry budget for transient HTTP failures like 429 or 503.",
    )
    parser.add_argument(
        "--retry-backoff",
        type=non_negative_float,
        default=2.0,
        help="Base retry backoff in seconds. Each retry doubles it.",
    )
    parser.add_argument(
        "--user-agent",
        default=DEFAULT_USER_AGENT,
        help="User-Agent string used for requests.",
    )
    parser.add_argument(
        "--no-redact-contact",
        action="store_true",
        help="Keep phone/email-like text if it appears inside public descriptions.",
    )


def add_stats_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--db",
        default="data/olx.sqlite",
        help="SQLite database path to inspect.",
    )
    parser.add_argument(
        "--top-cities-limit",
        type=positive_int,
        default=5,
        help="How many top cities to include in the database summary.",
    )
    parser.add_argument(
        "--top-sellers-limit",
        type=positive_int,
        default=5,
        help="How many top sellers to include in the database summary.",
    )
    parser.add_argument(
        "--json-output",
        default=None,
        help="Optional JSON file to write the database summary into.",
    )


def add_search_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--db",
        default="data/olx.sqlite",
        help="SQLite database path to query.",
    )
    parser.add_argument(
        "--text",
        default=None,
        help="Match text in title, description, or location fields.",
    )
    parser.add_argument(
        "--city",
        default=None,
        help="Match city, district, region, or location path.",
    )
    parser.add_argument(
        "--seller",
        default=None,
        help="Match seller name text.",
    )
    parser.add_argument(
        "--seller-type",
        choices=("any", "business", "private"),
        default="any",
        help="Restrict results to business/private sellers.",
    )
    parser.add_argument(
        "--promoted",
        choices=("any", "only", "exclude"),
        default="any",
        help="Keep all, only promoted, or exclude promoted listings.",
    )
    parser.add_argument(
        "--min-price",
        type=float,
        default=None,
        help="Minimum numeric price amount to include.",
    )
    parser.add_argument(
        "--max-price",
        type=float,
        default=None,
        help="Maximum numeric price amount to include.",
    )
    parser.add_argument(
        "--limit",
        type=positive_int,
        default=20,
        help="Maximum number of rows to return.",
    )
    parser.add_argument(
        "--sort-by",
        choices=("created_at", "scraped_at", "price_amount", "title", "city"),
        default="scraped_at",
        help="Field used to sort the result set.",
    )
    parser.add_argument(
        "--ascending",
        action="store_true",
        help="Sort ascending instead of descending.",
    )
    parser.add_argument(
        "--jsonl-output",
        default=None,
        help="Optional JSONL file for the matched results.",
    )
    parser.add_argument(
        "--csv-output",
        default=None,
        help="Optional CSV file for the matched results.",
    )


def log(message: str) -> None:
    print(message, file=sys.stderr)


def normalize_text(value: str | None) -> str:
    return (value or "").casefold()


def normalize_argv(argv: list[str]) -> list[str]:
    if not argv:
        return argv
    if argv[0] in KNOWN_COMMANDS or argv[0] in {"-h", "--help"}:
        return argv
    return ["crawl", *argv]


def resolve_input_urls(cli_urls: Iterable[str], url_file: str | None) -> list[str]:
    ordered_urls: OrderedDict[str, None] = OrderedDict()
    for url in cli_urls:
        cleaned = url.strip()
        if cleaned:
            ordered_urls[cleaned] = None

    if url_file:
        path = Path(url_file)
        with path.open("r", encoding="utf-8-sig") as handle:
            for line in handle:
                cleaned = line.strip()
                if cleaned and not cleaned.startswith("#"):
                    ordered_urls[cleaned] = None

    return list(ordered_urls.keys())


def write_json_file(output_path: str, payload: dict[str, Any]) -> None:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)


def write_summary_json(
    output_path: str,
    stats: RunStats,
    filters: ListingFilters,
) -> None:
    write_json_file(
        output_path,
        {
            "stats": stats.to_dict(),
            "filters": asdict(filters),
        },
    )


def save_record(records: OrderedDict[str, ListingRecord], record: ListingRecord) -> bool:
    existing = records.get(record.listing_id)
    if existing is None:
        records[record.listing_id] = record
        return True
    records[record.listing_id] = merge_records(existing, record)
    return False


def should_stop(records: OrderedDict[str, ListingRecord], max_ads: int | None) -> bool:
    return max_ads is not None and len(records) >= max_ads


def fetch_detail_record(
    client: OlxHttpClient,
    page_url: str,
    *,
    redact_contact: bool,
) -> ListingRecord:
    html = client.get_text(page_url)
    try:
        return parse_detail_page(html, page_url, redact_contact=redact_contact)
    except OlxParseError:
        return parse_detail_page_fallback(html, page_url, redact_contact=redact_contact)


def accept_record(
    record: ListingRecord,
    records: OrderedDict[str, ListingRecord],
    filters: ListingFilters,
    stats: RunStats,
    *,
    only_new: bool,
    preexisting_ids: set[str],
) -> bool:
    stats.records_seen += 1

    if only_new and record.listing_id in preexisting_ids:
        stats.records_skipped_known += 1
        return False

    if not filters.matches(record):
        stats.records_filtered_out += 1
        return False

    stats.records_kept += 1
    save_record(records, record)
    return True


def load_preexisting_ids(db_path: str, *, only_new: bool) -> set[str]:
    if not only_new:
        return set()
    with SQLiteStore(db_path) as store:
        return store.load_existing_ids()


def run_crawl(args: argparse.Namespace) -> int:
    redact_contact = not args.no_redact_contact
    filters = ListingFilters(
        skip_promoted=args.skip_promoted,
        seller_type=args.seller_type,
        city_contains=args.city_contains,
        title_contains=args.title_contains,
    )
    stats = RunStats()
    records: OrderedDict[str, ListingRecord] = OrderedDict()
    fetched_detail_ids: set[str] = set()
    preexisting_ids = load_preexisting_ids(args.db, only_new=args.only_new)
    input_urls = resolve_input_urls(args.urls, args.url_file)
    stats.input_urls = len(input_urls)

    if not input_urls:
        raise OlxHttpError("Provide at least one OLX URL or a --url-file.")

    client = OlxHttpClient(
        min_delay=args.delay_min,
        max_delay=args.delay_max,
        timeout=args.timeout,
        user_agent=args.user_agent,
        max_retries=args.max_retries,
        retry_backoff=args.retry_backoff,
    )

    try:
        for url in input_urls:
            html = client.get_text(url)
            page_kind = detect_page_kind(html)
            if page_kind == "listing":
                page_result = parse_listing_page(html, url, redact_contact=redact_contact)
                last_page = min(page_result.total_pages, page_result.current_page + args.pages - 1)
                for page_number in range(page_result.current_page, last_page + 1):
                    page_url = url if page_number == page_result.current_page else set_page_number(url, page_number)
                    current_result = (
                        page_result
                        if page_number == page_result.current_page
                        else parse_listing_page(
                            client.get_text(page_url),
                            page_url,
                            redact_contact=redact_contact,
                        )
                    )
                    stats.listing_pages_fetched += 1
                    log(
                        f"[listing] page {current_result.current_page}/{current_result.total_pages} "
                        f"from {page_url} -> {len(current_result.records)} ads"
                    )
                    for record in current_result.records:
                        accepted = accept_record(
                            record,
                            records,
                            filters,
                            stats,
                            only_new=args.only_new,
                            preexisting_ids=preexisting_ids,
                        )
                        if not accepted:
                            continue

                        if args.fetch_details:
                            if record.listing_id in fetched_detail_ids:
                                stats.duplicate_detail_fetches_avoided += 1
                            else:
                                fetched_detail_ids.add(record.listing_id)
                                detail_record = fetch_detail_record(
                                    client,
                                    record.url,
                                    redact_contact=redact_contact,
                                )
                                save_record(records, detail_record)
                                stats.detail_pages_fetched += 1
                                log(f"[detail] saved listing {detail_record.listing_id} from {record.url}")

                        if should_stop(records, args.max_ads):
                            break
                    if should_stop(records, args.max_ads):
                        break
            elif page_kind == "detail":
                detail_record = fetch_detail_record(client, url, redact_contact=redact_contact)
                stats.detail_pages_fetched += 1
                accepted = accept_record(
                    detail_record,
                    records,
                    filters,
                    stats,
                    only_new=args.only_new,
                    preexisting_ids=preexisting_ids,
                )
                if accepted:
                    fetched_detail_ids.add(detail_record.listing_id)
                    log(f"[detail] saved listing {detail_record.listing_id} from {url}")
            else:
                raise OlxParseError(f"Could not determine page type for {url}")

            if should_stop(records, args.max_ads):
                break
    finally:
        client.session.close()

    if not records:
        log("No listings were collected after applying the crawl filters.")
        return 1

    final_records = list(records.values())
    stats.unique_records_saved = len(final_records)
    with SQLiteStore(args.db) as store:
        store.upsert_many(final_records)

    if args.jsonl:
        export_jsonl(final_records, args.jsonl)
    if args.csv:
        export_csv(final_records, args.csv)
    if args.summary_json:
        write_summary_json(args.summary_json, stats, filters)

    log(f"Saved {len(final_records)} unique listings to {args.db}")
    if args.jsonl:
        log(f"Wrote JSONL export to {args.jsonl}")
    if args.csv:
        log(f"Wrote CSV export to {args.csv}")
    if args.summary_json:
        log(f"Wrote summary JSON to {args.summary_json}")
    log(
        "Summary: "
        f"{stats.listing_pages_fetched} listing pages, "
        f"{stats.detail_pages_fetched} detail pages, "
        f"{stats.records_seen} seen, "
        f"{stats.records_kept} kept before dedupe/filter merge, "
        f"{stats.records_filtered_out} filtered out, "
        f"{stats.records_skipped_known} skipped as known, "
        f"{stats.duplicate_detail_fetches_avoided} duplicate detail fetches avoided."
    )
    return 0


def render_database_summary(summary: dict[str, Any]) -> str:
    lines = [
        f"Total listings: {summary['total_listings']}",
        f"Listings with price: {summary['listings_with_price']}",
        f"Promoted listings: {summary['promoted_listings']}",
        f"Business listings: {summary['business_listings']}",
        f"Private listings: {summary['private_listings']}",
        f"Unique cities: {summary['unique_cities']}",
        f"First created_at: {summary['first_created_at']}",
        f"Last created_at: {summary['last_created_at']}",
        f"Last scraped_at: {summary['last_scraped_at']}",
        "Top cities:",
    ]
    top_cities = summary.get("top_cities") or []
    if top_cities:
        lines.extend([f"  - {row['city']}: {row['listing_count']}" for row in top_cities])
    else:
        lines.append("  - none")

    lines.append("Top sellers:")
    top_sellers = summary.get("top_sellers") or []
    if top_sellers:
        lines.extend([f"  - {row['seller_name']}: {row['listing_count']}" for row in top_sellers])
    else:
        lines.append("  - none")
    return "\n".join(lines)


def format_listing_price(record: ListingRecord) -> str:
    if record.price_raw:
        return record.price_raw
    if record.price_amount is not None and record.price_currency:
        return f"{record.price_amount} {record.price_currency}"
    if record.price_amount is not None:
        return str(record.price_amount)
    return "n/a"


def render_search_results(records: list[ListingRecord]) -> str:
    if not records:
        return "No matching listings found."

    lines: list[str] = []
    for index, record in enumerate(records, start=1):
        lines.append(f"{index}. [{record.listing_id}] {record.title}")
        lines.append(
            "   "
            f"price={format_listing_price(record)} | "
            f"city={record.city or record.location_path or 'n/a'} | "
            f"seller={record.seller_name or 'n/a'} | "
            f"created_at={record.created_at or 'n/a'}"
        )
        lines.append(f"   {record.url}")
    return "\n".join(lines)


def run_stats(args: argparse.Namespace) -> int:
    db_path = Path(args.db)
    if not db_path.exists():
        raise OlxHttpError(f"Database file does not exist: {args.db}")

    with SQLiteStore(args.db) as store:
        summary = store.summarize_database(
            top_cities_limit=args.top_cities_limit,
            top_sellers_limit=args.top_sellers_limit,
        )

    print(render_database_summary(summary))
    if args.json_output:
        write_json_file(args.json_output, summary)
        log(f"Wrote database summary JSON to {args.json_output}")
    return 0


def run_search(args: argparse.Namespace) -> int:
    db_path = Path(args.db)
    if not db_path.exists():
        raise OlxHttpError(f"Database file does not exist: {args.db}")
    if args.min_price is not None and args.max_price is not None and args.min_price > args.max_price:
        raise OlxHttpError("--min-price cannot be greater than --max-price.")

    with SQLiteStore(args.db) as store:
        records = store.query_listings(
            text_query=args.text,
            city_contains=args.city,
            seller_contains=args.seller,
            seller_type=args.seller_type,
            promoted=args.promoted,
            min_price=args.min_price,
            max_price=args.max_price,
            limit=args.limit,
            sort_by=args.sort_by,
            descending=not args.ascending,
        )

    print(render_search_results(records))
    if args.jsonl_output:
        export_jsonl(records, args.jsonl_output)
        log(f"Wrote search results JSONL to {args.jsonl_output}")
    if args.csv_output:
        export_csv(records, args.csv_output)
        log(f"Wrote search results CSV to {args.csv_output}")
    return 0


def dispatch(args: argparse.Namespace) -> int:
    if args.command == "crawl":
        return run_crawl(args)
    if args.command == "stats":
        return run_stats(args)
    if args.command == "search":
        return run_search(args)
    raise OlxHttpError("Unknown command.")


def main(argv: Iterable[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    normalized_argv = normalize_argv(raw_argv)
    parser = build_parser()
    args = parser.parse_args(normalized_argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 1
    try:
        return dispatch(args)
    except (OlxHttpError, OlxParseError, requests.RequestException, OSError) as exc:
        log(f"Error: {exc}")
        return 1
