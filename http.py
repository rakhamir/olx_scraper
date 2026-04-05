from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import random
import re
import time
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import requests


DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/135.0.0.0 Safari/537.36"
)
RETRYABLE_STATUS_CODES = {408, 425, 429, 500, 502, 503, 504}
HTML_CHARSET_PATTERN = re.compile(
    br"<meta[^>]+charset=['\"]?\s*([A-Za-z0-9._-]+)",
    re.IGNORECASE,
)


class OlxHttpError(RuntimeError):
    """Base HTTP error for scraper failures."""


class RobotsDeniedError(OlxHttpError):
    """Raised when robots.txt denies a requested URL."""


class RobotsUnavailableError(OlxHttpError):
    """Raised when robots.txt cannot be fetched in strict mode."""


class RetryLimitExceededError(OlxHttpError):
    """Raised when a request keeps failing after the retry budget is exhausted."""


@dataclass(slots=True)
class RobotsPolicy:
    parser: RobotFileParser
    crawl_delay: float | None


class OlxHttpClient:
    def __init__(
        self,
        *,
        min_delay: float = 1.0,
        max_delay: float = 3.0,
        timeout: float = 30.0,
        user_agent: str = DEFAULT_USER_AGENT,
        obey_robots: bool = True,
        strict_robots: bool = True,
        max_retries: int = 2,
        retry_backoff: float = 2.0,
    ) -> None:
        if max_delay < min_delay:
            raise ValueError("max_delay must be greater than or equal to min_delay.")
        if max_retries < 0:
            raise ValueError("max_retries must be greater than or equal to 0.")
        if retry_backoff < 0:
            raise ValueError("retry_backoff must be greater than or equal to 0.")

        self.min_delay = min_delay
        self.max_delay = max_delay
        self.timeout = timeout
        self.user_agent = user_agent
        self.obey_robots = obey_robots
        self.strict_robots = strict_robots
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self._last_request_at: float | None = None
        self._robots_cache: dict[str, RobotsPolicy] = {}

        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": self.user_agent,
                "Accept-Language": "en-US,en;q=0.9",
            }
        )

    def get_text(self, url: str) -> str:
        crawl_delay = None
        if self.obey_robots:
            crawl_delay = self.ensure_allowed(url)

        last_exception: Exception | None = None
        for attempt in range(self.max_retries + 1):
            self._sleep_before_request(crawl_delay)
            try:
                response = self.session.get(url, timeout=self.timeout)
            except requests.RequestException as exc:
                self._last_request_at = time.monotonic()
                last_exception = exc
                if attempt >= self.max_retries:
                    break
                self._sleep_retry_backoff(attempt, response=None)
                continue

            self._last_request_at = time.monotonic()
            if response.status_code in RETRYABLE_STATUS_CODES:
                last_exception = requests.HTTPError(
                    f"HTTP {response.status_code} for {url}",
                    response=response,
                )
                if attempt >= self.max_retries:
                    break
                self._sleep_retry_backoff(attempt, response=response)
                continue

            response.raise_for_status()
            return self._decode_response_text(response)

        if isinstance(last_exception, requests.RequestException):
            raise RetryLimitExceededError(str(last_exception)) from last_exception
        raise RetryLimitExceededError(f"Request failed for {url}")

    def ensure_allowed(self, url: str) -> float | None:
        parsed = urlsplit(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        policy = self._robots_cache.get(origin)
        if policy is None:
            policy = self._load_robots(origin)
            self._robots_cache[origin] = policy

        if not policy.parser.can_fetch(self.user_agent, url):
            raise RobotsDeniedError(f"robots.txt disallows scraping {url}")
        return policy.crawl_delay

    def _load_robots(self, origin: str) -> RobotsPolicy:
        robots_url = f"{origin}/robots.txt"
        parser = RobotFileParser()
        parser.set_url(robots_url)

        try:
            response = self.session.get(robots_url, timeout=self.timeout)
            response.raise_for_status()
        except requests.RequestException as exc:
            if self.strict_robots:
                raise RobotsUnavailableError(
                    f"Failed to fetch robots.txt from {robots_url}"
                ) from exc
            parser.parse(["User-agent: *", "Allow: /"])
            return RobotsPolicy(parser=parser, crawl_delay=None)

        parser.parse(response.text.splitlines())
        crawl_delay = parser.crawl_delay(self.user_agent)
        if crawl_delay is None:
            crawl_delay = parser.crawl_delay("*")
        return RobotsPolicy(parser=parser, crawl_delay=crawl_delay)

    def _sleep_before_request(self, crawl_delay: float | None) -> None:
        if self._last_request_at is None:
            return
        desired_delay = random.uniform(self.min_delay, self.max_delay)
        if crawl_delay is not None:
            desired_delay = max(desired_delay, float(crawl_delay))
        elapsed = time.monotonic() - self._last_request_at
        remaining = desired_delay - elapsed
        if remaining > 0:
            time.sleep(remaining)

    def _decode_response_text(self, response: requests.Response) -> str:
        response.encoding = self._detect_response_encoding(response)
        return response.text

    def _detect_response_encoding(self, response: requests.Response) -> str:
        current_encoding = (response.encoding or "").strip().lower()
        if current_encoding and current_encoding not in {"iso-8859-1", "latin-1"}:
            return response.encoding or "utf-8"

        content = response.content
        if content.startswith(b"\xef\xbb\xbf"):
            return "utf-8-sig"

        meta_encoding = self._extract_html_meta_encoding(content)
        if meta_encoding:
            return meta_encoding

        apparent_encoding = getattr(response, "apparent_encoding", None)
        if apparent_encoding:
            return apparent_encoding

        return "utf-8"

    def _extract_html_meta_encoding(self, content: bytes) -> str | None:
        match = HTML_CHARSET_PATTERN.search(content[:4096])
        if match:
            return match.group(1).decode("ascii", errors="ignore")
        return None

    def _sleep_retry_backoff(
        self,
        attempt: int,
        *,
        response: requests.Response | None,
    ) -> None:
        retry_after = self._parse_retry_after(response.headers.get("Retry-After")) if response else None
        exponential_backoff = self.retry_backoff * (2**attempt)
        desired_sleep = retry_after if retry_after is not None else exponential_backoff
        if desired_sleep > 0:
            time.sleep(desired_sleep)

    def _parse_retry_after(self, raw_value: str | None) -> float | None:
        if not raw_value:
            return None

        try:
            return max(0.0, float(raw_value))
        except ValueError:
            pass

        try:
            retry_at = parsedate_to_datetime(raw_value)
        except (TypeError, ValueError):
            return None

        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        return max(0.0, (retry_at - now).total_seconds())
