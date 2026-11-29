"""API behaviour under slow providers, retries, outsiders and concurrent requests."""

import asyncio
import re
import threading

import httpx
import pytest
from biolab import audit, auth, document_parser, fulltext, pubtator, rag, retrieval_log, web
from biolab.web import create_app
from starlette.testclient import TestClient

from tests.test_project_workflow import JATS, LOOKUP, make_paper, make_project, select_and_parse
from tests.test_pubtator import RELATIONS, parsed_paper, response

ACTIVE = {"status": "active", "indexed_blocks": 1}


def open_access(url):
    return LOOKUP if "/search?" in url else JATS


class Held:
    """Stand-in for a slow provider: blocks its thread until the test releases it."""

    def __init__(self, result):
        self.result = result
        self.release = threading.Event()
        self.entered = 0
        self.released_in_time = []

    def __call__(self, *args):
        self.entered += 1
        self.released_in_time.append(self.release.wait(timeout=5))
        return self.result(*args)


@pytest.fixture
def live(tmp_path, monkeypatch):
    """A started app whose connection stays open for async requests."""
    monkeypatch.setattr(fulltext, "_get", open_access)
    app = create_app(tmp_path / "hardening.db", require_auth=False)
    with TestClient(app) as client:
        yield app, client


def run_while_held(app, held, requests, during):
    """Send the slow requests, call ``during`` while they wait, then release them."""

    async def scenario():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            slow = [asyncio.create_task(client.post(path, json=body)) for path, body in requests]
            for _ in range(500):
                if held.entered >= len(slow):
                    break
                await asyncio.sleep(0.01)
            try:
                meanwhile = await during(client)
            finally:
                held.release.set()
            return meanwhile, [await task for task in slow]

    return asyncio.run(scenario())


async def health(client):
    return (await client.get("/health")).status_code


def chains_are_valid(app, project):
    return retrieval_log.verify_chain(app.state.conn)[0] and audit.verify_project(app.state.conn, project)[0]


def selected_paper(app, client):
    project = make_project(client, "A")
    paper = make_paper(app)
    client.post(f"/v1/projects/{project}/retrievals", json={"retrieval_id": paper.retrieval_id})
    return project, paper.retrieval_id


def parsed_run(app, client):
    project = make_project(client, "A")
    return project, select_and_parse(client, project, make_paper(app).retrieval_id).json()


def review_state(app, block_id):
    return app.state.conn.execute("SELECT review_state FROM parsed_blocks WHERE block_id = ?", (block_id,)).fetchone()[0]


def test_slow_full_text_download_does_not_block_other_requests(live, monkeypatch):
    app, client = live
    held = Held(open_access)
    monkeypatch.setattr(fulltext, "_get", held)
    project, paper = selected_paper(app, client)
    path = f"/v1/projects/{project}/retrievals/{paper}/parse"

    status, (parsed,) = run_while_held(app, held, [(path, {"full_text": True})], health)

    assert status == 200 and all(held.released_in_time)
    assert parsed.status_code == 201 and parsed.json()["content_level"] == "full_text"


def test_concurrent_parses_of_one_paper_make_one_run_and_keep_both_chains(live, monkeypatch):
    app, client = live
    held = Held(open_access)
    monkeypatch.setattr(fulltext, "_get", held)
    project, paper = selected_paper(app, client)
    path = f"/v1/projects/{project}/retrievals/{paper}/parse"

    _, responses = run_while_held(app, held, [(path, {"full_text": True})] * 2, health)

    assert sorted(r.status_code for r in responses) == [200, 201]
    assert len({r.json()["parser_run_id"] for r in responses}) == 1
    count = app.state.conn.execute("SELECT count(*) FROM retrievals WHERE source = ?", (fulltext.SOURCE,)).fetchone()[0]
    assert count == 1
    assert chains_are_valid(app, project)


def test_passage_excluded_during_indexing_stays_excluded(live, monkeypatch):
    app, client = live
    flushed = []
    monkeypatch.setattr(rag, "flush_parser_block", flushed.append)
    project, run = parsed_run(app, client)
    held = Held(lambda *args: {"status": "active", "indexed_blocks": len(args[3])})
    monkeypatch.setattr(rag, "index_parser_blocks", held)
    block = run["blocks"][0]["block_id"]
    run_url = f"/v1/parser/runs/{run['parser_run_id']}"

    async def exclude(api):
        return (await api.post(f"{run_url}/blocks/{block}/review", json={"review_state": "excluded"})).status_code

    status, (accepted,) = run_while_held(app, held, [(f"{run_url}/accept", {})], exclude)

    assert status == 200 and all(held.released_in_time)
    assert review_state(app, block) == "excluded"
    assert accepted.json()["accepted_blocks"] == run["block_count"] - 1
    assert flushed.count(block) == 2  # once for the exclusion, once for the late vector
    assert chains_are_valid(app, project)


def test_single_passage_review_does_not_overwrite_a_newer_decision(live, monkeypatch):
    app, client = live
    flushed = []
    monkeypatch.setattr(rag, "flush_parser_block", flushed.append)
    _, run = parsed_run(app, client)
    held = Held(lambda *args: ACTIVE)
    monkeypatch.setattr(rag, "index_parser_blocks", held)
    block = run["blocks"][0]["block_id"]
    review = f"/v1/parser/runs/{run['parser_run_id']}/blocks/{block}/review"

    async def exclude(api):
        return (await api.post(review, json={"review_state": "excluded"})).status_code

    status, (late,) = run_while_held(app, held, [(review, {"review_state": "accepted"})], exclude)

    assert status == 200 and all(held.released_in_time)
    assert late.json()["review_state"] == "excluded"
    assert late.json()["vector_status"]["status"] == "superseded"
    assert review_state(app, block) == "excluded"
    assert flushed.count(block) == 2


def test_slow_pubtator_download_does_not_block_other_requests(live, monkeypatch):
    app, _ = live
    held = Held(lambda url: response() if "full=true" in url else response(RELATIONS))
    monkeypatch.setattr(pubtator, "_get", held)
    project, run, _ = parsed_paper(app)
    body = {"parser_run_id": run, "extractor": "pubtator3"}

    status, (extracted,) = run_while_held(app, held, [(f"/v1/projects/{project}/graph/extract", body)], health)

    assert status == 200 and all(held.released_in_time)
    assert extracted.status_code == 201 and extracted.json()["node_proposals"] > 0
    assert chains_are_valid(app, project)


def test_server_errors_are_not_replayed_for_an_idempotency_key(live, monkeypatch):
    app, client = live

    def outage(url):
        raise fulltext.FullTextUnavailableError("Europe PMC returned HTTP 503")

    monkeypatch.setattr(fulltext, "_get", outage)
    project, paper = selected_paper(app, client)
    path = f"/v1/projects/{project}/retrievals/{paper}/parse"
    headers = {"Idempotency-Key": "retry-me"}
    first = client.post(path, json={"full_text": True}, headers=headers)
    monkeypatch.setattr(fulltext, "_get", open_access)
    second = client.post(path, json={"full_text": True}, headers=headers)
    third = client.post(path, json={"full_text": True}, headers=headers)

    assert first.status_code == 503
    assert second.status_code == 201
    assert third.status_code == 201 and third.json() == second.json()


def project_routes():
    for route in web.api_routes():
        if route.path.startswith("/v1/projects/{project_id}"):
            for method in sorted(route.methods - {"HEAD"}):
                yield method, route.path


def test_every_project_route_hides_the_project_from_another_key(tmp_path, monkeypatch):
    monkeypatch.setattr(fulltext, "_get", open_access)
    app = create_app(tmp_path / "outsider.db", require_auth=True)
    with TestClient(app) as client:
        alice = {"Authorization": f"Bearer {auth.create_api_key(app.state.conn, 'alice', 'user:alice')}"}
        bob = {"Authorization": f"Bearer {auth.create_api_key(app.state.conn, 'bob', 'user:bob')}"}
        project = make_project(client, "Alice secret", alice)
        bobs = make_project(client, "Bob", bob)
        paper = make_paper(app, "user:alice")
        run = select_and_parse(client, project, paper.retrieval_id, alice).json()
        first = run["blocks"][0]
        node = client.post(f"/v1/projects/{project}/graph/proposals", headers=alice, json={
            "node_type": "gene", "canonical_name": "KRAS",
            "provenance": [{"block_id": first["block_id"], "content_hash": first["content_hash"], "parser_run_id": run["parser_run_id"]}],
        }).json()
        ids = {"project_id": project, "retrieval_id": paper.retrieval_id, "proposal_id": node["proposal_id"],
               "node_id": node["node_id"], "entity_id": node["node_id"]}
        body = {"question": "KRAS?", "note_text": "n", "citations": [], "retrieval_id": paper.retrieval_id,
                "parser_run_id": run["parser_run_id"], "extractor": "deterministic", "decision": "accepted",
                "node_type": "gene", "canonical_name": "X", "items": [{"title": "t"}], "ranking_run_id": "x"}
        results = {}
        for method, template in project_routes():
            path = re.sub(r"\{(\w+)\}", lambda m: ids[m.group(1)], template)
            result = client.request(method, path, headers=bob, json=None if method == "GET" else body)
            results[f"{method} {template}"] = result.status_code
        # A caller's own project in the path must not unlock someone else's proposal or upload.
        review = f"/v1/projects/{bobs}/graph/proposals/{node['proposal_id']}/review"
        borrowed = client.post(review, headers=bob, json={"decision": "accepted"})
        uploaded = client.post("/v1/parser/parse", headers=bob, json={"project_id": project, "content_base64": "aGk=", "filename": "a.txt"})

    assert {name: code for name, code in results.items() if code != 404} == {}
    assert borrowed.status_code == 404 and uploaded.status_code == 404


def test_every_rest_route_is_described_in_openapi():
    described = {(method.upper(), path) for path, operations in web.OPENAPI_SCHEMA["paths"].items() for method in operations}
    routed = {
        (method, route.path)
        for route in web.api_routes()
        if route.path.startswith("/v1/") or route.path in {"/health", "/metrics"}
        for method in route.methods - {"HEAD"}
    }
    assert sorted(routed - described) == []
    assert sorted((m, p) for m, p in described - routed if p.startswith("/v1/")) == []


def test_downloading_an_answer_does_not_log_a_second_question(live, monkeypatch):
    app, client = live
    monkeypatch.setattr(rag, "index_parser_blocks", lambda *args: {"status": "active", "indexed_blocks": len(args[3])})
    project, run = parsed_run(app, client)
    client.post(f"/v1/parser/runs/{run['parser_run_id']}/accept")
    block = document_parser.get_parser_run(app.state.conn, run["parser_run_id"])["blocks"][0]
    citation = {"block_id": block["block_id"], "content_hash": block["content_hash"], "page_number": block["page_number"],
                "section_name": block["section_name"], "parser_run_id": run["parser_run_id"]}
    monkeypatch.setattr(rag, "answer_parser_context", lambda *args: {
        "status": "active", "grounded": True, "answer": block["text"], "citations": [citation],
        "chunks": [{"block_id": block["block_id"], "chunk_text": block["text"]}],
        "answer_spans": [{"text": block["text"], "citation": citation}],
    })

    client.post(f"/v1/projects/{project}/rag/answer", json={"question": "KRAS?"})
    download = client.post(f"/v1/projects/{project}/rag/answer/export", json={"question": "KRAS?"})

    events = audit.list_events(app.state.conn, project)
    history = client.get(f"/v1/projects/{project}/query-history").json()
    downloaded = next(e for e in events if e["event_type"] == "answer_downloaded")
    assert download.status_code == 200
    assert [e["event_type"] for e in events].count("rag_answered") == 1
    assert str(history).count("KRAS?") == 1
    assert downloaded["payload"]["question"] == "KRAS?"
    assert downloaded["payload"]["block_ids"] == [block["block_id"]]
    assert chains_are_valid(app, project)
