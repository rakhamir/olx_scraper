from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup

from .models import ListingRecord, extract_price, redact_contact_data

PRERENDERED_STATE_MARKER = "window.__PRERENDERED_STATE__="
DETAIL_URL_ID_PATTERN = re.compile(r"-ID([A-Za-z0-9]+)\.html")


class OlxParseError(ValueError):
    """Raised when an OLX page cannot be parsed."""


@dataclass(slots=True)
class ListingPageResult:
    records: list[ListingRecord]
    current_page: int
    total_pages: int


def extract_js_string_assignment(document: str, marker: str) -> str:
    start = document.find(marker)
    if start == -1:
        raise OlxParseError(f"Could not find marker {marker!r} in document.")

    cursor = start + len(marker)
    while cursor < len(document) and document[cursor].isspace():
        cursor += 1

    if cursor >= len(document) or document[cursor] not in {"'", '"'}:
        snippet = document[cursor : cursor + 32]
        raise OlxParseError(f"Marker {marker!r} does not point at a JS string: {snippet!r}")

    quote = document[cursor]
    cursor += 1
    chunks: list[str] = []
    escaped = False

    while cursor < len(document):
        char = document[cursor]
        if escaped:
            chunks.append("\\" + char)
            escaped = False
        else:
            if char == "\\":
                escaped = True
            elif char == quote:
                return quote + "".join(chunks) + quote
            else:
                chunks.append(char)
        cursor += 1

    raise OlxParseError(f"Marker {marker!r} points to an unterminated JS string.")


def parse_prerendered_state(document: str) -> dict[str, Any]:
    encoded_state = extract_js_string_assignment(document, PRERENDERED_STATE_MARKER)
    state_as_text = json.loads(encoded_state)
    return json.loads(state_as_text)


def detect_page_kind(document: str) -> str:
    state = parse_prerendered_state(document)
    if "listing" in state:
        return "listing"
    if "ad" in state:
        return "detail"
    return "unknown"


def html_to_text(value: str | None) -> str | None:
    if not value:
        return None
    soup = BeautifulSoup(value, "html.parser")
    text = soup.get_text("\n")
    lines = [line.strip() for line in text.splitlines()]
    compact_lines = [line for line in lines if line]
    return "\n".join(compact_lines) or None


def extract_listing_id(url: str) -> str:
    match = DETAIL_URL_ID_PATTERN.search(url)
    if match:
        return match.group(1)
    return url.rstrip("/").rsplit("/", 1)[-1]


def parse_attributes(params: list[dict[str, Any]] | None) -> dict[str, Any]:
    attributes: dict[str, Any] = {}
    for item in params or []:
        key = item.get("key") or item.get("name")
        if not key:
            continue
        normalized_value = item.get("normalizedValue")
        attributes[str(key)] = normalized_value if normalized_value is not None else item.get("value")
    return attributes


def parse_listing_record(
    ad_payload: dict[str, Any],
    source_page: str,
    *,
    redact_contact: bool = True,
) -> ListingRecord:
    listing_url = urljoin(source_page, ad_payload.get("url") or ad_payload.get("urlPath") or "")
    listing_id = str(ad_payload.get("id") or extract_listing_id(listing_url))
    category = ad_payload.get("category") or {}
    location = ad_payload.get("location") or {}
    user = ad_payload.get("user") or {}
    price_payload = ad_payload.get("price")
    if price_payload is None:
        price_payload = ad_payload.get("salary")
    price_amount, price_currency, price_raw = extract_price(price_payload)
    description = html_to_text(ad_payload.get("description"))
    if redact_contact:
        description = redact_contact_data(description)

    seller_type = user.get("sellerType")
    if not seller_type and ad_payload.get("isBusiness") is True:
        seller_type = "business"

    return ListingRecord(
        listing_id=listing_id,
        title=(ad_payload.get("title") or "").strip(),
        url=listing_url,
        description=description,
        price_amount=price_amount,
        price_currency=price_currency,
        price_raw=price_raw,
        category_id=str(category["id"]) if category.get("id") is not None else None,
        category_type=category.get("type"),
        city=location.get("cityName"),
        district=location.get("districtName"),
        region=location.get("regionName"),
        location_path=location.get("pathName"),
        latitude=(ad_payload.get("map") or {}).get("lat"),
        longitude=(ad_payload.get("map") or {}).get("lon"),
        seller_name=user.get("company_name") or user.get("name"),
        seller_id=str(user["id"]) if user.get("id") is not None else None,
        seller_type=seller_type,
        is_business=ad_payload.get("isBusiness"),
        is_promoted=ad_payload.get("isPromoted"),
        search_reason=ad_payload.get("searchReason"),
        created_at=ad_payload.get("createdTime"),
        refreshed_at=ad_payload.get("lastRefreshTime") or ad_payload.get("pushupTime"),
        valid_to=ad_payload.get("validToTime"),
        image_urls=list(ad_payload.get("photos") or []),
        attributes=parse_attributes(ad_payload.get("params")),
        source_page=source_page,
    )


def parse_listing_page(
    document: str,
    source_page: str,
    *,
    redact_contact: bool = True,
) -> ListingPageResult:
    state = parse_prerendered_state(document)
    listing_root = ((state.get("listing") or {}).get("listing")) or {}
    ads = listing_root.get("ads")
    if not isinstance(ads, list):
        raise OlxParseError("Listing page did not contain an ads array.")

    records = [
        parse_listing_record(ad_payload, source_page, redact_contact=redact_contact)
        for ad_payload in ads
        if isinstance(ad_payload, dict)
    ]
    current_page = int(listing_root.get("pageNumber", 0)) + 1
    total_pages = int(listing_root.get("totalPages", current_page or 1))
    return ListingPageResult(records=records, current_page=current_page, total_pages=total_pages)


def parse_detail_page(
    document: str,
    page_url: str,
    *,
    redact_contact: bool = True,
) -> ListingRecord:
    state = parse_prerendered_state(document)
    ad_payload = ((state.get("ad") or {}).get("ad")) or {}
    if not isinstance(ad_payload, dict) or not ad_payload:
        raise OlxParseError("Detail page did not contain an ad payload.")
    return parse_listing_record(ad_payload, page_url, redact_contact=redact_contact)


def parse_detail_page_fallback(
    document: str,
    page_url: str,
    *,
    redact_contact: bool = True,
) -> ListingRecord:
    soup = BeautifulSoup(document, "html.parser")
    title = soup.title.get_text(strip=True) if soup.title else extract_listing_id(page_url)
    meta_description = soup.find("meta", attrs={"name": "description"})
    description = meta_description.get("content") if meta_description else None
    if redact_contact:
        description = redact_contact_data(description)

    og_image = soup.find("meta", attrs={"property": "og:image"})
    image_urls = [og_image.get("content")] if og_image and og_image.get("content") else []

    return ListingRecord(
        listing_id=extract_listing_id(page_url),
        title=title,
        url=page_url,
        description=description,
        image_urls=image_urls,
        source_page=page_url,
    )


def set_page_number(url: str, page_number: int) -> str:
    parts = urlsplit(url)
    query_pairs = parse_qsl(parts.query, keep_blank_values=True)
    query_map: dict[str, str] = {key: value for key, value in query_pairs}
    if page_number <= 1:
        query_map.pop("page", None)
    else:
        query_map["page"] = str(page_number)
    new_query = urlencode(query_map)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))
