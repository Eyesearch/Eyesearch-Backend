"""Queue fairness: round-robin dequeue and frontier diversity.

A queue ordered purely by rowid hands every slot in a batch to whichever domain
was queued first. One portal with forty pending URLs takes all ten, and every
other domain waits behind it — the crawl looks busy while it explores one site.

These tests pin the dequeue interleaving, the domain-scoped re-arm, and the
frontier stage that pulls authoritative domains back in when the queue has
drifted elsewhere.
"""

from __future__ import annotations

import pytest

from app.agents import load_agent
from app.database import initialize_database, verify_writable
from app.engine.config import Settings
from app.libsql_http import LocalSqliteClient

FrontierAgent = load_agent("01_frontier_agent").FrontierAgent


async def _queue(client, rows: list[tuple[str, str]], status: str = "pending") -> None:
    await client.batch(
        [
            (
                "INSERT INTO crawl_queue (url, domain, status) VALUES (?, ?, ?)",
                (url, domain, status),
            )
            for url, domain in rows
        ]
    )


# ---------------------------------------------------------------------------
# Round-robin dequeue
# ---------------------------------------------------------------------------


async def test_the_batch_is_interleaved_across_domains(store, client):
    await _queue(client, [(f"https://busy.gov.in/p{i}", "busy.gov.in") for i in range(40)])
    await _queue(
        client,
        [("https://a.gov.in/x", "a.gov.in"), ("https://a.gov.in/y", "a.gov.in")],
    )
    await _queue(
        client,
        [("https://b.gov.in/x", "b.gov.in"), ("https://b.gov.in/y", "b.gov.in")],
    )

    batch = await store.pending_batch(10)

    domains = [item.domain for item in batch]
    assert len(set(domains[:3])) == 3, f"first three should be three domains, got {domains}"
    assert "a.gov.in" in domains
    assert "b.gov.in" in domains


async def test_the_batch_still_fills_to_its_limit(store, client):
    """A per-domain cap on the row number would shrink the batch."""
    await _queue(client, [(f"https://busy.gov.in/p{i}", "busy.gov.in") for i in range(40)])
    await _queue(client, [("https://a.gov.in/x", "a.gov.in")])
    await _queue(client, [("https://b.gov.in/x", "b.gov.in")])

    batch = await store.pending_batch(10)

    assert len(batch) == 10


async def test_a_single_domain_batch_is_unchanged(store, client):
    await _queue(client, [(f"https://one.gov.in/p{i}", "one.gov.in") for i in range(5)])

    batch = await store.pending_batch(10)

    assert len(batch) == 5
    assert [item.url for item in batch] == [f"https://one.gov.in/p{i}" for i in range(5)]


async def test_only_pending_rows_are_returned(store, client):
    await _queue(client, [("https://a.gov.in/1", "a.gov.in")], status="pending")
    await _queue(client, [("https://a.gov.in/2", "a.gov.in")], status="processed")
    await _queue(client, [("https://a.gov.in/3", "a.gov.in")], status="failed")

    batch = await store.pending_batch(10)

    assert [item.url for item in batch] == ["https://a.gov.in/1"]


async def test_the_batch_is_stable_across_calls(store, client):
    await _queue(client, [(f"https://a.gov.in/p{i}", "a.gov.in") for i in range(3)])

    first = await store.pending_batch(2)
    second = await store.pending_batch(2)

    assert [item.url for item in first] == [item.url for item in second]


# ---------------------------------------------------------------------------
# Domain-scoped re-arm and frontier diversity
# ---------------------------------------------------------------------------


async def test_rearm_can_be_limited_to_named_domains(store, client):
    await client.execute(
        "INSERT INTO crawl_queue (url, domain, status, processed_at) VALUES "
        "('https://www.thehindu.com/a', 'thehindu.com', 'processed', now() - interval '7 hours')"
    )
    await client.execute(
        "INSERT INTO crawl_queue (url, domain, status, processed_at) VALUES "
        "('https://randomshop.com/a', 'randomshop.com', 'processed', now() - interval '7 hours')"
    )

    rearmed = await store.rearm_processed(limit=10, cooldown_seconds=0, domains=["thehindu.com"])

    assert rearmed == 1
    pending = await store.pending_domains()
    assert pending == ["thehindu.com"]


async def test_pending_domains_lists_what_is_waiting(store, client):
    await _queue(client, [("https://a.gov.in/1", "a.gov.in"), ("https://b.gov.in/1", "b.gov.in")])

    domains = await store.pending_domains()

    assert sorted(domains) == ["a.gov.in", "b.gov.in"]


async def test_refill_pulls_authoritative_domains_back_in(store, client, settings):
    """The queue is busy, but only with domains nobody asked for."""
    await _queue(client, [("https://randomshop.com/a", "randomshop.com")])
    await client.execute(
        "INSERT INTO crawl_queue (url, domain, status, processed_at) VALUES "
        "('https://www.thehindu.com/news/', 'thehindu.com', 'processed', now() - interval '7 hours')"
    )
    frontier = FrontierAgent(store, settings)

    added = await frontier.refill(minimum=1)

    assert added == 1
    assert "thehindu.com" in await store.pending_domains()


async def test_refill_leaves_a_healthy_queue_alone(store, client, settings):
    await _queue(client, [("https://karnataka.gov.in/a", "karnataka.gov.in")])
    await client.execute(
        "INSERT INTO crawl_queue (url, domain, status, processed_at) VALUES "
        "('https://www.thehindu.com/news/', 'thehindu.com', 'processed', now() - interval '7 hours')"
    )
    frontier = FrontierAgent(store, settings)

    added = await frontier.refill(minimum=1)

    assert added == 0


async def test_an_authoritative_domain_counts_even_without_a_public_suffix(store, client, settings):
    await _queue(client, [("https://indiankanoon.org/doc/1", "indiankanoon.org")])
    frontier = FrontierAgent(store, settings)

    assert await frontier.has_authoritative_pending() is True


async def test_a_non_authoritative_queue_reports_no_authoritative_work(store, client, settings):
    await _queue(client, [("https://randomshop.com/a", "randomshop.com")])
    frontier = FrontierAgent(store, settings)

    assert await frontier.has_authoritative_pending() is False


# ---------------------------------------------------------------------------
# The write probe
# ---------------------------------------------------------------------------


async def test_the_write_probe_passes_and_leaves_nothing_behind():
    """Five placeholders, five arguments — this was reported as a mismatch."""
    client = LocalSqliteClient(":memory:")
    try:
        await initialize_database(client)

        assert await verify_writable(client) is True

        rows = await client.execute("SELECT COUNT(*) FROM pages")
        assert int(rows.scalar(0)) == 0
    finally:
        await client.close()


async def test_the_write_probe_is_repeatable():
    client = LocalSqliteClient(":memory:")
    try:
        await initialize_database(client)

        assert await verify_writable(client) is True
        assert await verify_writable(client) is True

        rows = await client.execute("SELECT COUNT(*) FROM pages")
        assert int(rows.scalar(0)) == 0
    finally:
        await client.close()


# ---------------------------------------------------------------------------
# Capped domains must not crowd the batch
# ---------------------------------------------------------------------------


async def _seed_capped_domains(store, count: int, cap: int) -> None:
    from app.engine.store import PageDocument

    documents = []
    for index in range(count):
        for page in range(cap):
            documents.append(
                PageDocument(
                    url=f"https://site{index}.example/p{page}",
                    domain=f"site{index}.example",
                    title=f"t{index}-{page}",
                    description="d",
                    body_text="b" * 90,
                    digest=f"dg{index}-{page}",
                )
            )
    await store.persist_batch(documents)


async def test_a_capped_domain_does_not_fill_the_batch(store, client):
    """Round-robin alone let capped domains take every slot."""
    await _seed_capped_domains(store, 40, 1)
    await _queue(client, [(f"https://site{i}.example/extra", f"site{i}.example") for i in range(40)])
    await _queue(client, [("https://fresh.gov.in/new", "fresh.gov.in")])

    batch = await store.pending_batch(40)
    domains = [item.domain for item in batch]

    assert "fresh.gov.in" in domains
    assert not any(domain.startswith("site") for domain in domains)


async def test_the_batch_is_empty_when_every_domain_is_capped(store, client):
    await _seed_capped_domains(store, 3, 1)
    await _queue(client, [(f"https://site{i}.example/extra", f"site{i}.example") for i in range(3)])

    assert await store.pending_batch(10) == []


async def test_parking_capped_rows_keeps_the_depth_honest(store, client):
    """Pending rows for a capped domain would otherwise look like real work."""
    await _seed_capped_domains(store, 2, 1)
    await _queue(client, [(f"https://site{i}.example/extra", f"site{i}.example") for i in range(2)])
    await _queue(client, [("https://fresh.gov.in/new", "fresh.gov.in")])

    assert await store.queue_depth() == 3

    parked = await store.skip_pending_for_capped_domains()

    assert parked == 2
    assert await store.queue_depth() == 1
    assert await store.pending_domains() == ["fresh.gov.in"]


async def test_parking_a_single_domain_leaves_others_alone(store, client):
    await _seed_capped_domains(store, 1, 1)
    await _queue(client, [("https://site0.gov.in/extra", "site0.gov.in")])
    await _queue(client, [("https://fresh.gov.in/new", "fresh.gov.in")])

    parked = await store.skip_pending_for_domain("site0.gov.in")

    assert parked == 1
    assert await store.pending_domains() == ["fresh.gov.in"]


# ---------------------------------------------------------------------------
# Bounded enqueue
# ---------------------------------------------------------------------------


class _CountingClient:
    """Wraps a client and records how large each pipeline request was."""

    def __init__(self, inner):
        self.inner = inner
        self.sizes: list[int] = []

    async def execute(self, sql, args=()):
        return await self.inner.execute(sql, args)

    async def batch(self, statements):
        self.sizes.append(len(statements))
        return await self.inner.batch(statements)

    async def close(self):
        await self.inner.close()


async def test_discovered_urls_are_enqueued_in_bounded_chunks(client):
    """One request carrying hundreds of INSERTs overruns Turso's window."""
    from app.engine.store import IndexStore

    counting = _CountingClient(client)
    store = IndexStore(counting, Settings(environment="test", crawl_enqueue_chunk_size=50))

    pairs = [(f"https://site{i}.gov.in/p", f"site{i}.gov.in") for i in range(120)]
    added = await store.enqueue_urls(pairs)

    assert added == 120
    assert counting.sizes == [50, 50, 20]


async def test_chunking_does_not_change_the_added_count(client):
    from app.engine.store import IndexStore

    store = IndexStore(client, Settings(environment="test", crawl_enqueue_chunk_size=7))
    pairs = [(f"https://site{i}.gov.in/p", f"site{i}.gov.in") for i in range(20)]

    first = await store.enqueue_urls(pairs)
    second = await store.enqueue_urls(pairs)

    assert first == 20
    assert second == 0  # INSERT OR IGNORE: the second pass adds nothing


async def test_a_single_chunk_when_everything_fits(client):
    from app.engine.store import IndexStore

    counting = _CountingClient(client)
    store = IndexStore(counting, Settings(environment="test", crawl_enqueue_chunk_size=50))

    await store.enqueue_urls([("https://a.gov.in/1", "a.gov.in")])

    assert counting.sizes == [1]


# ---------------------------------------------------------------------------
# Queue retention
# ---------------------------------------------------------------------------


async def test_pruning_removes_only_old_terminal_rows(client):
    from app.engine.store import IndexStore

    store = IndexStore(client, Settings(environment="test"))
    await store.enqueue_urls(
        [(f"https://a.gov.in/{i}", "a.gov.in") for i in range(4)]
    )
    await client.execute("UPDATE crawl_queue SET status = 'skipped' WHERE id <= 2")
    await client.execute("UPDATE crawl_queue SET status = 'failed' WHERE id = 3")
    await client.execute(
        "UPDATE crawl_queue SET processed_at = now() - interval '90 days' WHERE id <= 3"
    )

    pruned = await store.prune_queue(retain_days=30, limit=100)

    assert pruned == 3
    remaining = await client.execute("SELECT status FROM crawl_queue")
    statuses = [str(row[0]) for row in remaining.rows]
    assert statuses == ["pending"], "the pending row must survive"


async def test_pruning_keeps_recent_terminal_rows(client):
    from app.engine.store import IndexStore

    store = IndexStore(client, Settings(environment="test"))
    await store.enqueue_urls([("https://a.gov.in/1", "a.gov.in")])
    await client.execute("UPDATE crawl_queue SET status = 'skipped'")
    await client.execute("UPDATE crawl_queue SET processed_at = now()")

    assert await store.prune_queue(retain_days=30, limit=100) == 0


async def test_pruning_is_bounded_by_the_limit(client):
    from app.engine.store import IndexStore

    store = IndexStore(client, Settings(environment="test"))
    await store.enqueue_urls(
        [(f"https://a.gov.in/{i}", "a.gov.in") for i in range(20)]
    )
    await client.execute("UPDATE crawl_queue SET status = 'skipped'")
    await client.execute("UPDATE crawl_queue SET processed_at = now() - interval '90 days'")

    assert await store.prune_queue(retain_days=30, limit=5) == 5
    remaining = await client.execute("SELECT COUNT(*) FROM crawl_queue")
    assert int(remaining.scalar(0)) == 15


async def test_pruning_can_be_disabled(client):
    from app.engine.store import IndexStore

    store = IndexStore(client, Settings(environment="test"))
    await store.enqueue_urls([("https://a.gov.in/1", "a.gov.in")])
    await client.execute("UPDATE crawl_queue SET status = 'skipped'")
    await client.execute("UPDATE crawl_queue SET processed_at = now() - interval '900 days'")

    assert await store.prune_queue(retain_days=0, limit=100) == 0


async def test_a_parked_row_says_why_it_was_parked(store, client):
    """`pending` must not read as work that can never run.

    The sweep used to leave `last_error` empty, so a row parked by the page
    ceiling was indistinguishable from one that had failed a fetch — and the
    only visible symptom was a backlog that never moved.
    """
    await _seed_capped_domains(store, 1, 1)
    await _queue(client, [("https://site0.example/extra", "site0.example")])

    await store.skip_pending_for_capped_domains()

    row = (await client.execute(
        "SELECT status, last_error, processed_at FROM crawl_queue "
        "WHERE url = 'https://site0.example/extra'"
    )).rows[0]

    assert str(row[0]) == "skipped"
    assert str(row[1]) == "domain_cap"
    assert row[2] is not None


async def test_a_government_domain_gets_three_slots_a_round(store, client):
    """Round-robin at one slot each starves a two-thousand-domain frontier.

    A fresh portal reached its ceiling in 55 days at the crawl rate we run, so
    a government domain now takes three slots a round and everybody else takes
    one. The first batch after this change should hold three URLs from the
    government site for every one from the others.
    """
    await _queue(
        client,
        [(f"https://karnataka.gov.in/p{i}", "karnataka.gov.in") for i in range(6)]
        + [(f"https://shop{i}.in/p", f"shop{i}.in") for i in range(3)],
    )

    batch = await store.pending_batch(6)
    domains = [item.domain for item in batch]

    assert domains.count("karnataka.gov.in") == 3
    assert len([d for d in domains if d != "karnataka.gov.in"]) == 3


def test_the_slots_a_domain_gets_come_from_its_suffix():
    from app.engine.store import _domain_slots

    assert _domain_slots("karnataka.gov.in") == 3
    assert _domain_slots("negd.gov.in") == 3
    assert _domain_slots("mgnrega.nic.in") == 3
    assert _domain_slots("iitk.ac.in") == 1
    assert _domain_slots("flipkart.com") == 1


@pytest.mark.asyncio
async def test_a_batch_is_not_empty_when_the_first_domains_have_nothing_eligible(
    client, store
):
    """The window must be walked, not taken once.

    `DISTINCT domain ORDER BY domain LIMIT 40` returns the alphabetically first
    forty. When those forty have no eligible rows — their pending URLs are all
    already indexed — the batch came back empty while thousands of eligible rows
    sat further down the alphabet. The crawl looked alive, logged no error, and
    indexed nothing for two days.
    """
    from app.engine.store import PageDocument

    # Sixty domains whose only pending row is already indexed, all sorting
    # before the domain that has real work.
    blocked = [f"aaa{i:02d}.example.in" for i in range(60)]
    await store.persist_batch(
        [
            PageDocument(
                url=f"https://{domain}/page",
                domain=domain,
                title="T",
                description="d",
                body_text="body text for the page " * 10,
                digest=f"digest-{domain}",
            )
            for domain in blocked
        ]
    )
    for domain in blocked:
        await client.execute(
            "INSERT INTO crawl_queue (url, domain, status, priority) "
            "VALUES (?, ?, 'pending', 5)",
            (f"https://{domain}/page", domain),
        )
    await client.execute(
        "INSERT INTO crawl_queue (url, domain, status, priority) "
        "VALUES ('https://zzz.example.in/fresh', 'zzz.example.in', 'pending', 5)"
    )

    batch = await store.pending_batch(limit=5)

    assert [item.url for item in batch] == ["https://zzz.example.in/fresh"]


@pytest.mark.asyncio
async def test_each_result_carries_the_date_it_was_crawled(client, store):
    """A card that says nothing about its age asks the reader to assume it is current."""
    from app.engine.store import PageDocument

    await store.persist_batch([
        PageDocument(
            url="https://age.example.in/page",
            domain="age.example.in",
            title="Age",
            description="d",
            body_text="body text for the page " * 10,
            digest="age-digest",
        )
    ])

    stamps = await store.indexed_at_for(["https://age.example.in/page"])

    assert "https://age.example.in/page" in stamps
    assert stamps["https://age.example.in/page"][:2] == "20"


@pytest.mark.asyncio
async def test_a_url_that_is_not_indexed_has_no_date(client, store):
    assert await store.indexed_at_for(["https://nothing.example.in/x"]) == {}
