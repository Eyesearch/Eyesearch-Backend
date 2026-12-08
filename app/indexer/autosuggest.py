"""Single-owner autosuggest warmup shared by startup and maintenance."""
from __future__ import annotations

import asyncio
import logging

from app.agents import load_agent

logger = logging.getLogger(__name__)


async def ensure_autosuggest(orchestrator, service=None) -> bool:
    """Build at most one successful trie per orchestrator; retry failed builds.

    The lock is created before any await, within the application's event loop.
    Both callers reuse the same trie and prefer the search pool when available.
    """
    if service is None:
        service = getattr(orchestrator, "search_service", None)
    lock = getattr(orchestrator, "_autosuggest_build_lock", None)
    if lock is None:
        lock = orchestrator._autosuggest_build_lock = asyncio.Lock()
    async with lock:
        existing = getattr(orchestrator, "autosuggest", None)
        if existing is not None:
            if service is not None:
                service.trie = existing
            return True
        client = service._store.client if service is not None else orchestrator.store.client
        words = await client.execute(
            "SELECT word, nentry FROM ts_stat('SELECT search_vector FROM pages') "
            "ORDER BY nentry DESC LIMIT 20000"
        )
        trie = load_agent("39_autosuggest_trie_agent").TrieAutosuggestAgent()
        added = trie.rebuild([(str(row[0]), int(row[1])) for row in words.rows])
        if not added:
            return False  # empty index: maintenance may retry later
        orchestrator.autosuggest = trie
        if service is not None:
            service.trie = trie
        logger.info("shared autosuggest trie built with %d words", added)
        return True
