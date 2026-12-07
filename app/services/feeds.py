"""Live cards for the home page: news headlines and the gold rate.

Both are fetched here, on the server, rather than in the browser. The browser
cannot: YouTube's feed and the gold quote carry no `Access-Control-Allow-Origin`,
so a `fetch` from the page is refused before it starts. The gateway has no such
problem, and one cached copy serves every reader instead of every reader asking.

Nothing here is invented. If a source is unreachable the caller is told, and the
card says so — a stale headline shown as today's is worse than an empty card.
"""

from __future__ import annotations

import asyncio
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any

import httpx

#: News channels, by YouTube channel id. Every id below was checked by fetching
#: its feed and reading the channel name back, so the label on a card is the
#: channel that actually published the video.
CHANNELS: tuple[dict[str, str], ...] = (
    {"id": "UC16niRr50-MSBwiO3YDb3RA", "name": "BBC News", "lang": "en"},
    {"id": "UCZFMm1mMw0F81Z37aaEzTUA", "name": "NDTV", "lang": "en"},
    {"id": "UCYPvAwZP8pZhSMW8qs7cVCw", "name": "India Today", "lang": "en"},
    {"id": "UC8dnBi4WUErqYQHZ4PfsLTg", "name": "TV9 Kannada", "lang": "kn"},
)

FEED_URL = "https://www.youtube.com/feeds/videos.xml"
GOLD_URL = "https://api.gold-api.com/price/XAU"
# The old host answers 301 to this one; httpx does not follow redirects by
# default, so the card read "Redirect response 301" and showed nothing.
FX_URL = "https://api.frankfurter.dev/v1/latest?from=USD&to=INR"

#: YouTube's feed is a few minutes behind at worst; the gold quote moves during
#: the day, so it is re-read more often.
NEWS_TTL_SECONDS = 300
GOLD_TTL_SECONDS = 600

OUNCE_GRAMS = 31.1034768
TEN_GRAMS = 10.0
PURITY_24 = 0.999
PURITY_22 = 0.916

_ATOM = "{http://www.w3.org/2005/Atom}"
_MEDIA = "{http://search.yahoo.com/mrss/}"
_YT = "{http://www.youtube.com/xml/schemas/2015}"


@dataclass
class _Cache:
    """One value with an expiry. Deliberately not a general-purpose cache."""

    value: Any = None
    expires_at: float = 0.0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def fresh(self) -> bool:
        return self.value is not None and time.monotonic() < self.expires_at


_news_cache = _Cache()
_gold_cache = _Cache()
_client: httpx.AsyncClient | None = None


def _http() -> httpx.AsyncClient:
    """One client for the process: a connection pool per request is a leak."""
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(8.0),
            # A source that moves is a source that 301s, and a redirect that is
            # not followed reads as an outage.
            follow_redirects=True,
            headers={"User-Agent": "Eyesearch/1.0 (+https://eyesearch.github.io/Eyesearch/)"},
        )
    return _client


async def close() -> None:
    global _client
    if _client is not None and not _client.is_closed:
        await _client.aclose()
    _client = None


def parse_feed(xml_text: str, channel_name: str) -> list[dict[str, str]]:
    """Entries from one YouTube Atom feed.

    A malformed feed raises: the caller decides whether that is an outage or a
    quiet channel, and it is not this function's place to guess.
    """
    root = ET.fromstring(xml_text)
    published_name = root.findtext(f"{_ATOM}title") or channel_name
    items: list[dict[str, str]] = []

    for entry in root.findall(f"{_ATOM}entry"):
        title = (entry.findtext(f"{_ATOM}title") or "").strip()
        link_el = entry.find(f"{_ATOM}link")
        link = link_el.get("href") if link_el is not None else ""
        video_id = entry.findtext(f"{_YT}videoId") or ""
        if not link and video_id:
            link = f"https://www.youtube.com/watch?v={video_id}"
        if not title or not link:
            continue

        thumbnail = ""
        group = entry.find(f"{_MEDIA}group")
        if group is not None:
            thumb = group.find(f"{_MEDIA}thumbnail")
            if thumb is not None:
                thumbnail = thumb.get("url") or ""

        items.append(
            {
                "title": title,
                "url": link,
                "thumbnail": thumbnail,
                "channel": published_name,
                "published": entry.findtext(f"{_ATOM}published") or "",
            }
        )
    return items


async def _fetch_channel(channel: dict[str, str]) -> list[dict[str, str]]:
    response = await _http().get(FEED_URL, params={"channel_id": channel["id"]})
    response.raise_for_status()
    items = parse_feed(response.text, channel["name"])
    for item in items:
        item["lang"] = channel["lang"]
    return items


async def news(lang: str | None = None, limit: int = 6) -> list[dict[str, str]]:
    """The newest videos across the channels, newest first.

    One channel failing does not empty the card: the others are still news.
    """
    if not _news_cache.fresh():
        async with _news_cache.lock:
            if not _news_cache.fresh():
                results = await asyncio.gather(
                    *(_fetch_channel(channel) for channel in CHANNELS),
                    return_exceptions=True,
                )
                merged: list[dict[str, str]] = []
                failures = 0
                for result in results:
                    if isinstance(result, BaseException):
                        failures += 1
                        continue
                    merged.extend(result)
                if failures == len(CHANNELS):
                    raise RuntimeError("every news feed failed")
                merged.sort(key=lambda item: item.get("published", ""), reverse=True)
                _news_cache.value = merged
                _news_cache.expires_at = time.monotonic() + NEWS_TTL_SECONDS

    items = list(_news_cache.value or [])
    if lang:
        preferred = [item for item in items if item.get("lang") == lang]
        others = [item for item in items if item.get("lang") != lang]
        items = preferred + others
    return items[:limit]


@dataclass(frozen=True)
class GoldRate:
    per_10g_24k: int
    per_10g_22k: int
    usd_per_ounce: float
    usd_to_inr: float
    as_of: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "per_10g_24k": self.per_10g_24k,
            "per_10g_22k": self.per_10g_22k,
            "usd_per_ounce": self.usd_per_ounce,
            "usd_to_inr": self.usd_to_inr,
            "as_of": self.as_of,
        }


def compute_gold(usd_per_ounce: float, usd_to_inr: float, as_of: str) -> GoldRate:
    """Rupees per 10 grams, at 24K and 22K, from a dollar quote and a rate."""
    inr_per_gram = (usd_per_ounce * usd_to_inr) / OUNCE_GRAMS
    return GoldRate(
        per_10g_24k=round(inr_per_gram * TEN_GRAMS * PURITY_24),
        per_10g_22k=round(inr_per_gram * TEN_GRAMS * PURITY_22),
        usd_per_ounce=usd_per_ounce,
        usd_to_inr=usd_to_inr,
        as_of=as_of,
    )


async def gold() -> GoldRate:
    if _gold_cache.fresh():
        return _gold_cache.value

    async with _gold_cache.lock:
        if _gold_cache.fresh():
            return _gold_cache.value

        quote_response, fx_response = await asyncio.gather(
            _http().get(GOLD_URL),
            _http().get(FX_URL),
        )
        quote_response.raise_for_status()
        fx_response.raise_for_status()

        quote = quote_response.json()
        fx = fx_response.json()
        usd_per_ounce = float(quote["price"])
        usd_to_inr = float(fx["rates"]["INR"])
        as_of = str(quote.get("updatedAt") or fx.get("date") or "")

        rate = compute_gold(usd_per_ounce, usd_to_inr, as_of)
        _gold_cache.value = rate
        _gold_cache.expires_at = time.monotonic() + GOLD_TTL_SECONDS
        return rate


def reset_cache() -> None:
    """For tests, and for a deploy that must not serve the previous build's data."""
    _news_cache.value = None
    _news_cache.expires_at = 0.0
    _gold_cache.value = None
    _gold_cache.expires_at = 0.0
