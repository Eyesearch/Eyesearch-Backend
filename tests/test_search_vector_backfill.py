"""The search vector has to be filled for rows that predate the trigger.

A single UPDATE over the whole table can run past the statement timeout, and the
old code caught that, logged it at debug and returned — leaving every old row
unsearchable while the process reported itself healthy. That is how a 320k-page
index came to answer every query with nothing.
"""

import pytest

from app import database


@pytest.mark.asyncio
async def test_the_backfill_is_batched_and_can_repair_a_whole_table(client):
    await client.execute("DELETE FROM pages")
    await client.execute("INSERT INTO sites (domain) VALUES ('old.in') ON CONFLICT DO NOTHING")
    site = (await client.execute("SELECT site_id FROM sites WHERE domain = 'old.in'")).scalar(0)

    rows = 5
    for index in range(rows):
        await client.execute(
            "INSERT INTO pages (site_id, url, title, description, body_text, digest) "
            "VALUES (?,?,?,?,?,?)",
            (site, f"https://old.in/{index}", f"Page {index}", "d", "body", f"d{index}"),
        )

    # Simulate rows written before the trigger existed.
    await client.execute("UPDATE pages SET search_vector = NULL")

    repaired = await database.resync_fts(client)

    assert repaired is True
    remaining = (await client.execute("SELECT COUNT(*) FROM pages WHERE search_vector IS NULL")).scalar(0)
    assert remaining == 0
    matches = (await client.execute("SELECT COUNT(*) FROM pages WHERE search_vector IS NOT NULL")).scalar(0)
    assert matches == rows


@pytest.mark.asyncio
async def test_nothing_to_do_reports_nothing(client):
    await client.execute("DELETE FROM pages")
    await client.execute("INSERT INTO sites (domain) VALUES ('fine.in') ON CONFLICT DO NOTHING")
    site = (await client.execute("SELECT site_id FROM sites WHERE domain = 'fine.in'")).scalar(0)
    await client.execute(
        "INSERT INTO pages (site_id, url, title, description, body_text, digest) "
        "VALUES (?,?,?,?,?,?)",
        (site, "https://fine.in/1", "Fine", "d", "body", "d1"),
    )
    assert await database.resync_fts(client) is False


@pytest.mark.asyncio
async def test_the_fallback_does_not_sort_the_whole_match_set(client):
    """`ORDER BY page_id` reads and sorts every match before the LIMIT applies.

    On a common word that is 115k rows, which is the timeout the fallback exists
    to avoid — so the fallback must not carry an ORDER BY at all.
    """
    captured = {}

    class Recorder:
        def __init__(self, inner):
            self._inner = inner

        async def execute(self, sql, args=()):
            if "ts_headline" not in sql and "search_vector @@ to_tsquery" in sql:
                captured["sql"] = sql
            return await self._inner.execute(sql, args)

    from app.engine.store import IndexStore

    store = IndexStore(Recorder(client))
    await store._fast_search("india", "", [], 3, 0, ["india"])

    sql = captured["sql"]
    assert "ORDER BY p.page_id" not in sql
    assert "LIMIT" in sql


def test_the_candidate_window_is_small_enough_for_this_disk():
    """A candidate costs about 3.5 ms on the production box: one page read.

    At 800 the scan alone was ~9 s, which is the whole search budget spent
    before anything is ranked. The window is bounded at 200 — still 20x the
    page size — so the ranking has something to choose between.
    """
    from app.engine import store

    assert store.RANK_SCAN_LIMIT <= 200
    assert store.RANK_CANDIDATE_LIMIT <= 120
    assert store.FAST_CANDIDATE_LIMIT <= 200
    assert store.RANK_CANDIDATE_LIMIT <= store.RANK_SCAN_LIMIT
