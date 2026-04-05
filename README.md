# OLX Scraper

This project implements a small, configurable OLX scraper that follows the guardrails from `Theory.md`: it checks `robots.txt`, keeps request rates low, only collects public listing data, and does not call contact-reveal endpoints.

The implementation was verified against the current `window.__PRERENDERED_STATE__` structure exposed on [OLX Uzbekistan search pages](https://www.olx.uz/list/q-car/), [OLX Uzbekistan detail pages](https://www.olx.uz/d/obyavlenie/suxoy-arenda-spark-suhoy-arenda-spark-ID3UtUp.html), and [OLX Uzbekistan robots.txt](https://www.olx.uz/robots.txt) on April 5, 2026.

## Features

- Parses OLX's embedded prerendered JSON instead of brittle CSS selectors.
- Supports both listing pages and direct detail pages.
- Respects `robots.txt` before each fetch and fails closed if `robots.txt` cannot be fetched.
- Uses low default request rates with randomized delay.
- Retries transient HTTP failures like `429`, `503`, and timeout-like errors with exponential backoff.
- Stores normalized results in SQLite with upsert-on-listing-id deduplication.
- Optionally exports JSONL and CSV.
- Can also read targets from a URL file and write a JSON crawl summary.
- Supports crawl filters so you can keep only private/business ads, skip promoted ads, or narrow by city/title.
- Supports incremental crawls with `--only-new` so repeat runs can skip listings already stored in SQLite.
- Includes a `stats` command for quick reporting on the collected SQLite dataset.
- Includes a `search` command so you can query the SQLite dataset locally by text, city, seller, promoted state, and price range.
- Decodes OLX HTML more carefully so UTF-8 city/title text is preserved instead of turning into mojibake.
- Redacts phone and email-like text inside public descriptions by default.

## Setup

```powershell
python -m pip install -r requirements.txt
```

## Usage

Scrape one listing page, store into SQLite, and also export JSONL:

```powershell
python -m olx_scraper https://www.olx.uz/list/q-car/ --pages 1 --jsonl data\cars.jsonl
```

Scrape two pages and fetch each detail page for richer data:

```powershell
python -m olx_scraper https://www.olx.uz/list/q-car/ --pages 2 --fetch-details --csv data\cars.csv
```

Scrape a single detail page directly:

```powershell
python -m olx_scraper https://www.olx.uz/d/obyavlenie/suxoy-arenda-spark-suhoy-arenda-spark-ID3UtUp.html
```

Keep raw phone or email-like text if it already appears in the public page content:

```powershell
python -m olx_scraper https://www.olx.uz/list/q-car/ --no-redact-contact
```

Use a URL file, skip promoted ads, keep only private sellers in Tashkent, and write a run summary:

```powershell
python -m olx_scraper --url-file inputs\urls.txt --skip-promoted --seller-type private --city-contains tashkent --summary-json data\summary.json
```

Run an incremental crawl that only stores listings not already present in the target SQLite database:

```powershell
python -m olx_scraper https://www.olx.uz/elektronika/telefony/ --pages 20 --only-new --db data\olx.sqlite
```

Inspect the collected database and export a JSON report:

```powershell
python -m olx_scraper stats --db data\olx.sqlite --json-output data\db-stats.json
```

Search the local SQLite dataset without hitting OLX again:

```powershell
python -m olx_scraper search --db data\olx.sqlite --text cobalt --city tashkent --limit 10
```

Export local search results:

```powershell
python -m olx_scraper search --db data\olx.sqlite --seller car24 --promoted exclude --csv-output data\car24.csv
```

## Useful Options

- `--url-file`: Load one URL per line from a text file.
- `--only-new`: Skip listings whose `listing_id` already exists in the target SQLite database.
- `--skip-promoted`: Exclude promoted ads from the saved dataset.
- `--seller-type {any,business,private}`: Narrow the crawl to a seller category.
- `--city-contains TEXT`: Keep only listings whose location contains a string.
- `--title-contains TEXT`: Keep only listings whose title or description contains a string.
- `--max-retries` and `--retry-backoff`: Tune retry behavior for temporary rate limits or upstream failures.
- `--summary-json`: Write crawl stats and active filters to a JSON file.
- `stats --json-output`: Write a database summary report to JSON.
- `search --text/--city/--seller`: Query the local SQLite dataset after scraping.
- `search --min-price/--max-price`: Filter local results by numeric price range.
- `search --jsonl-output/--csv-output`: Export matched local search results.

## Output Schema

Each record contains:

- `listing_id`
- `title`
- `url`
- `description`
- `price_amount`
- `price_currency`
- `price_raw`
- `category_id`
- `category_type`
- `city`
- `district`
- `region`
- `location_path`
- `latitude`
- `longitude`
- `seller_name`
- `seller_id`
- `seller_type`
- `is_business`
- `is_promoted`
- `search_reason`
- `created_at`
- `refreshed_at`
- `valid_to`
- `image_urls`
- `attributes`
- `source_page`
- `scraped_at`

## Notes

- OLX's Terms of Use can still prohibit automated access even if a path is not blocked by `robots.txt`. Use this only for personal research and keep traffic light.
- Different OLX markets may expose slightly different JSON fields. The parser is built around the current live structure observed on `olx.uz`.
- Listing pages already contain rich ad payloads, so `--fetch-details` is optional and off by default to reduce load.
- When `--fetch-details` is enabled, duplicate detail fetches are skipped by listing ID to reduce extra traffic.
- `--only-new` is based on `listing_id` values already present in the target SQLite file, which makes it useful for scheduled repeat crawls.

## Tests

```powershell
python -m unittest discover -s tests -v
```
