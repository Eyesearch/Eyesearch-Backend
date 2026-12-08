"""Regression coverage for shared autosuggest and current Linux RSS."""
import asyncio
from types import SimpleNamespace
from unittest.mock import mock_open

import pytest

from app.agents import load_agent
from app.indexer import autosuggest


class FakeClient:
    def __init__(self, fail=False):
        self.calls = 0
        self.fail = fail

    async def execute(self, _sql):
        self.calls += 1
        await asyncio.sleep(0)
        if self.fail:
            self.fail = False
            raise RuntimeError("temporary database failure")
        return SimpleNamespace(rows=[("bank", 3)])


@pytest.mark.asyncio
async def test_startup_and_maintenance_share_one_trie():
    client = FakeClient()
    service = SimpleNamespace(_store=SimpleNamespace(client=client))
    orchestrator = SimpleNamespace(search_service=service, autosuggest=None)
    assert await asyncio.gather(
        autosuggest.ensure_autosuggest(orchestrator, service),
        autosuggest.ensure_autosuggest(orchestrator),
    ) == [True, True]
    assert client.calls == 1
    assert service.trie is orchestrator.autosuggest
    assert service.trie.suggest("ba") == ["bank"]


@pytest.mark.asyncio
async def test_failed_build_can_retry():
    client = FakeClient(fail=True)
    service = SimpleNamespace(_store=SimpleNamespace(client=client))
    orchestrator = SimpleNamespace(search_service=service, autosuggest=None)
    with pytest.raises(RuntimeError):
        await autosuggest.ensure_autosuggest(orchestrator)
    assert orchestrator.autosuggest is None
    assert await autosuggest.ensure_autosuggest(orchestrator)
    assert client.calls == 2


def test_linux_rss_reads_current_resident_pages(monkeypatch):
    janitor = load_agent("29_memory_janitor_agent")
    monkeypatch.setattr(janitor.os, "uname", lambda: SimpleNamespace(sysname="Linux"))
    monkeypatch.setattr(janitor.os, "sysconf", lambda _key: 4096)
    monkeypatch.setattr(janitor, "open", mock_open(read_data="1000 100 0 0 0 0 0"), raising=False)
    assert janitor.resident_bytes() == 100 * 4096
    monkeypatch.setattr(janitor, "open", mock_open(read_data="1000 50 0 0 0 0 0"), raising=False)
    assert janitor.resident_bytes() == 50 * 4096
