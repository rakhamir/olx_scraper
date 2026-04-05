from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import re
import sqlite3
from typing import Any

EMAIL_PATTERN = re.compile(
    r"(?P<email>[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,})",
    re.IGNORECASE,
)
PHONE_PATTERN = re.compile(
    r"(?<!\w)(?:\+?\d[\d()\s.-]{6,}\d)(?!\w)",
)
PRICE_TOKEN_PATTERN = re.compile(r"[^\d,.\-\s\u00A0]")
CURRENCY_BY_TOKEN = {
    "$": "USD",
    "usd": "USD",
    "us$": "USD",
    "€": "EUR",
    "eur": "EUR",
    "£": "GBP",
    "gbp": "GBP",
    "uzs": "UZS",
    "сум": "UZS",
    "сумов": "UZS",
    "sum": "UZS",
    "som": "UZS",
    "у.е.": "UYE",
    "у.е": "UYE",
    "уе": "UYE",
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def redact_contact_data(text: str | None) -> str | None:
    if not text:
        return text
    redacted = EMAIL_PATTERN.sub("[redacted-email]", text)
    redacted = PHONE_PATTERN.sub("[redacted-phone]", redacted)
    return redacted


def first_present(mapping: dict[str, Any], keys: list[str]) -> Any:
    for key in keys:
        value = mapping.get(key)
        if value is not None:
            return value
    return None


def infer_currency_from_text(text: str | None) -> str | None:
    if not text:
        return None

    lowered = text.casefold()
    for token, currency in CURRENCY_BY_TOKEN.items():
        if token.casefold() in lowered:
            return currency
    return None


def normalize_decimal_string(raw_value: str) -> str | None:
    cleaned = PRICE_TOKEN_PATTERN.sub("", raw_value)
    cleaned = cleaned.replace("\u00A0", " ").strip()
    if not cleaned:
        return None

    compact = cleaned.replace(" ", "")
    if not compact:
        return None

    comma_count = compact.count(",")
    dot_count = compact.count(".")

    if comma_count and dot_count:
        decimal_separator = "," if compact.rfind(",") > compact.rfind(".") else "."
        thousands_separator = "." if decimal_separator == "," else ","
        compact = compact.replace(thousands_separator, "")
        compact = compact.replace(decimal_separator, ".")
        return compact

    if comma_count:
        separator = ","
    elif dot_count:
        separator = "."
    else:
        return compact

    pieces = compact.split(separator)
    if len(pieces) == 2 and len(pieces[1]) in {1, 2}:
        return f"{pieces[0]}.{pieces[1]}"

    return "".join(pieces)


def coerce_decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    if isinstance(value, str):
        normalized = normalize_decimal_string(value)
        if not normalized:
            return None
        try:
            return Decimal(normalized)
        except InvalidOperation:
            return None
    return None


def extract_price(price_payload: Any) -> tuple[Decimal | None, str | None, str | None]:
    if price_payload is None:
        return None, None, None

    if isinstance(price_payload, dict):
        raw_display = first_present(
            price_payload,
            ["displayValue", "humanized", "formatted", "label"],
        )
        amount = coerce_decimal(
            first_present(price_payload, ["value", "amount", "regular", "price"])
        )
        currency = first_present(
            price_payload,
            ["currency", "currencyName", "symbol"],
        )
        if amount is None and isinstance(raw_display, str):
            amount = coerce_decimal(raw_display)
        if currency is None and isinstance(raw_display, str):
            currency = infer_currency_from_text(raw_display)
        return amount, currency, raw_display

    if isinstance(price_payload, (int, float, Decimal, str)):
        amount = coerce_decimal(price_payload)
        raw_value = str(price_payload)
        return amount, infer_currency_from_text(raw_value), raw_value

    return None, None, str(price_payload)


def has_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict, tuple, set)):
        return bool(value)
    return True


@dataclass(slots=True)
class ListingRecord:
    listing_id: str
    title: str
    url: str
    description: str | None = None
    price_amount: Decimal | None = None
    price_currency: str | None = None
    price_raw: str | None = None
    category_id: str | None = None
    category_type: str | None = None
    city: str | None = None
    district: str | None = None
    region: str | None = None
    location_path: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    seller_name: str | None = None
    seller_id: str | None = None
    seller_type: str | None = None
    is_business: bool | None = None
    is_promoted: bool | None = None
    search_reason: str | None = None
    created_at: str | None = None
    refreshed_at: str | None = None
    valid_to: str | None = None
    image_urls: list[str] = field(default_factory=list)
    attributes: dict[str, Any] = field(default_factory=dict)
    source_page: str | None = None
    scraped_at: str = field(default_factory=utc_now_iso)

    def to_serializable_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["price_amount"] = (
            float(self.price_amount) if self.price_amount is not None else None
        )
        return payload

    def to_flat_dict(self) -> dict[str, Any]:
        payload = self.to_serializable_dict()
        payload["image_urls"] = json.dumps(payload["image_urls"], ensure_ascii=False)
        payload["attributes"] = json.dumps(payload["attributes"], ensure_ascii=False)
        return payload

    @classmethod
    def flat_field_names(cls) -> list[str]:
        return [field_info.name for field_info in fields(cls)]

    @classmethod
    def from_flat_dict(cls, payload: dict[str, Any]) -> "ListingRecord":
        normalized = dict(payload)
        normalized["price_amount"] = coerce_decimal(normalized.get("price_amount"))
        normalized["image_urls"] = parse_json_field(normalized.get("image_urls"), default=[])
        normalized["attributes"] = parse_json_field(normalized.get("attributes"), default={})
        normalized["is_business"] = parse_optional_bool(normalized.get("is_business"))
        normalized["is_promoted"] = parse_optional_bool(normalized.get("is_promoted"))
        return cls(**normalized)

    @classmethod
    def from_db_row(cls, row: sqlite3.Row | dict[str, Any]) -> "ListingRecord":
        return cls.from_flat_dict(dict(row))


def parse_optional_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().casefold()
        if lowered in {"1", "true", "yes"}:
            return True
        if lowered in {"0", "false", "no"}:
            return False
    return None


def parse_json_field(value: Any, *, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, type(default)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return default
    return default


def merge_records(base: ListingRecord, overlay: ListingRecord) -> ListingRecord:
    merged: dict[str, Any] = {}
    for field_info in fields(ListingRecord):
        name = field_info.name
        base_value = getattr(base, name)
        overlay_value = getattr(overlay, name)
        if name == "source_page" and has_value(base_value):
            merged[name] = base_value
            continue
        merged[name] = overlay_value if has_value(overlay_value) else base_value
    return ListingRecord(**merged)
