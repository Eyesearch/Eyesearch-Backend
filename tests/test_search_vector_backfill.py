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
