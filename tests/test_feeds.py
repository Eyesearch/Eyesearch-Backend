"""The home cards' two sources: the news feed and the gold rate."""

import pytest

from app.services import feeds

FEED_XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:media="http://search.yahoo.com/mrss/"
      xmlns:yt="http://www.youtube.com/xml/schemas/2015">
  <title>TV9 Kannada</title>
  <entry>
    <id>yt:video:abc</id>
    <yt:videoId>abc</yt:videoId>
    <title>ಒಂದು ಸುದ್ದಿ</title>
    <link rel="alternate" href="https://www.youtube.com/watch?v=abc"/>
    <published>2026-12-07T10:00:00+00:00</published>
    <media:group>
      <media:thumbnail url="https://i.ytimg.com/vi/abc/hq.jpg" width="480" height="360"/>
    </media:group>
  </entry>
  <entry>
    <id>yt:video:def</id>
    <yt:videoId>def</yt:videoId>
    <title>Second story</title>
    <link rel="alternate" href="https://www.youtube.com/watch?v=def"/>
    <published>2026-12-07T11:00:00+00:00</published>
  </entry>
  <entry>
    <title>no link, no entry</title>
  </entry>
</feed>
"""


def test_an_entry_becomes_a_card_with_its_thumbnail():
    items = feeds.parse_feed(FEED_XML, "TV9 Kannada")
    assert len(items) == 2
    assert items[0]["title"] == "ಒಂದು ಸುದ್ದಿ"
    assert items[0]["url"] == "https://www.youtube.com/watch?v=abc"
    assert items[0]["thumbnail"] == "https://i.ytimg.com/vi/abc/hq.jpg"
    assert items[0]["channel"] == "TV9 Kannada"
    assert items[0]["published"] == "2026-12-07T10:00:00+00:00"


def test_an_entry_without_a_thumbnail_still_has_a_title():
    items = feeds.parse_feed(FEED_XML, "TV9 Kannada")
    assert items[1]["title"] == "Second story"
    assert items[1]["thumbnail"] == ""


def test_an_entry_with_no_link_is_dropped():
    items = feeds.parse_feed(FEED_XML, "TV9 Kannada")
    assert all(item["title"] != "no link, no entry" for item in items)


def test_a_link_is_built_from_the_video_id_when_the_alternate_is_missing():
    xml = FEED_XML.replace('<link rel="alternate" href="https://www.youtube.com/watch?v=abc"/>', "")
    items = feeds.parse_feed(xml, "TV9 Kannada")
    assert items[0]["url"] == "https://www.youtube.com/watch?v=abc"


def test_gold_is_computed_from_a_quote_and_a_rate():
    rate = feeds.compute_gold(3778.27002, 92.73, "2026-12-07T21:41:23Z")
    # 3778.27002 USD/oz × 92.73 / 31.1034768 = ₹11,264 per gram
    assert rate.per_10g_24k == 112530
    assert rate.per_10g_22k == 103181
    assert rate.as_of == "2026-12-07T21:41:23Z"


def test_the_rate_is_dated_by_the_quote_not_by_the_clock():
    payload = feeds.compute_gold(1000.0, 80.0, "2026-01-01T00:00:00Z").as_dict()
    assert payload["as_of"] == "2026-01-01T00:00:00Z"


def test_every_channel_is_labelled_with_its_language():
    assert {channel["lang"] for channel in feeds.CHANNELS} == {"en", "kn"}
    for channel in feeds.CHANNELS:
        assert channel["id"].startswith("UC")


@pytest.mark.asyncio
async def test_a_cached_value_is_not_fetched_twice(monkeypatch):
    feeds.reset_cache()
    calls = {"n": 0}

    async def fake_fetch(channel):
        calls["n"] += 1
        return [
            {
                "title": f"{channel['name']} story",
                "url": "https://example.invalid/1",
                "thumbnail": "",
                "channel": channel["name"],
                "published": "2026-12-07T00:00:00+00:00",
                "lang": channel["lang"],
            }
        ]

    monkeypatch.setattr(feeds, "_fetch_channel", fake_fetch)
    first = await feeds.news(limit=10)
    second = await feeds.news(limit=10)
    assert calls["n"] == len(feeds.CHANNELS), "the second call refetched"
    assert first == second
    feeds.reset_cache()


@pytest.mark.asyncio
async def test_the_gold_source_is_the_one_that_does_not_redirect():
    """frankfurter.app answers 301; a redirect that is not followed is an outage."""
    assert "api.frankfurter.dev" in feeds.FX_URL
    assert "/v1/latest" in feeds.FX_URL
