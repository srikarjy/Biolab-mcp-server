"""MCP search tools must not hold the event loop while a provider is slow."""

import asyncio
from types import SimpleNamespace

import pytest
from biolab import (
    auth,
    biorxiv_client,
    clinicaltrials_client,
    db,
    europepmc_client,
    evidence,
    pubmed_client,
    retrieval_log,
    server,
)

from tests.test_api_hardening import Held

SEARCHES = [
    ("search_evidence", {"query": "KRAS", "agent_id": "test:agent", "sources": ["europepmc"]}),
    ("search", {"query": "KRAS"}),
    ("search_pubmed", {"query": "KRAS", "agent_id": "test:agent"}),
    ("search_europepmc", {"query": "KRAS", "agent_id": "test:agent"}),
    ("search_clinicaltrials", {"query": "KRAS", "agent_id": "test:agent"}),
    ("search_biorxiv", {"category": "neuroscience", "agent_id": "test:agent"}),
]
PAPER = SimpleNamespace(
    pmid="1", id="1", nct_id="NCT1", doi="10.1/x", title="T", brief_title="T", abstract="A", abstract_text="A",
    overall_status="", phase="", date="", category="",
)


def retrieval_input(*args):
    return {"external_id": "1", "source": "stub", "source_metadata": {}, "raw_response": "{}", "snapshot": {"title": "T"}}


@pytest.fixture
def provider(tmp_path, monkeypatch):
    """Point the MCP server at a scratch database and make every provider slow."""
    monkeypatch.setattr(db, "_current_target", None)  # restored afterwards
    conn = db.connect(str(tmp_path / "mcp.db"))
    monkeypatch.setattr(server, "_conn", conn)
    monkeypatch.setattr(evidence, "SUPPORTED_SOURCES", ("europepmc",))
    held = Held(lambda *args: [PAPER])
    held.identities = []

    def search(*args):
        held.identities.append(auth.current_identity.get())
        return held(*args)

    for client in (pubmed_client, europepmc_client, clinicaltrials_client, biorxiv_client):
        monkeypatch.setattr(client, "list_and_fetch" if client is biorxiv_client else "search_and_fetch", search)
        monkeypatch.setattr(client, "paper_to_retrieval_input", retrieval_input)
    yield held
    conn.close()


def call_while_held(held, calls, identity=None):
    """Start the slow tool calls, run a cheap tool while they wait, then release them."""

    async def scenario():
        if identity:
            auth.current_identity.set(identity)
        slow = [asyncio.create_task(server.mcp.call_tool(name, args)) for name, args in calls]
        for _ in range(500):
            if held.entered >= len(slow):
                break
            await asyncio.sleep(0.01)
        try:
            await server.mcp.call_tool("list_execution_tools", {})
        finally:
            held.release.set()
        await asyncio.gather(*slow)

    asyncio.run(scenario())


def ledger():
    return server._conn.execute("SELECT agent_id FROM retrievals").fetchall()


@pytest.mark.parametrize(("name", "arguments"), SEARCHES)
def test_slow_mcp_search_does_not_block_other_calls(provider, name, arguments):
    call_while_held(provider, [(name, arguments)])

    assert provider.released_in_time == [True]
    assert len(ledger()) == 1


def test_concurrent_mcp_searches_keep_one_valid_ledger(provider):
    call_while_held(provider, [SEARCHES[0], SEARCHES[2], SEARCHES[3]])

    assert all(provider.released_in_time)
    assert len(ledger()) == 3
    assert retrieval_log.verify_chain(server._conn)[0]


@pytest.mark.parametrize(("name", "arguments"), SEARCHES)
def test_caller_identity_reaches_the_provider_thread_and_the_ledger(provider, name, arguments):
    call_while_held(provider, [(name, arguments)], identity="user:alice")

    assert provider.identities == ["user:alice"]  # per-caller rate limits depend on this
    assert [row[0] for row in ledger()] == ["user:alice"]
