"""PubTator graph extraction: tied to our passages, preserved, and never trusted unreviewed."""

import json
from urllib.error import HTTPError

import pytest
from biolab import auth, document_parser, graph, pubtator, retrieval_log, workspace
from biolab.web import create_app
from starlette.testclient import TestClient


def mention(kind, identifier, name, text):
    return {"text": text, "infons": {"type": kind, "identifier": identifier, "name": name, "accession": f"@{kind.upper()}_{name}"}}


MENTIONS = [
    mention("Gene", "3091", "HIF1A", "HIF1alpha"),
    mention("Gene", "7157", "TP53", "p53"),
    mention("Gene", "3845", "KRAS", "KRAS"),
    mention("Chemical", "MESH:D004121", "Dimethyl Sulfoxide", "DMSO"),
    mention("Species", "9606", "9606", "patients"),
    mention("Chemical", "-", "None", "buffer"),
    mention("Gene", "1956", "EGFR", "EGFR"),
]


def relation(first, second, kind="Association", score="0.9"):
    roles = [next(m for m in MENTIONS if m["infons"]["identifier"] == i)["infons"] for i in (first, second)]
    return {"infons": {"type": kind, "score": score, "role1": roles[0], "role2": roles[1]}}


def response(relations=(), mentions=MENTIONS, pmid=111):
    return json.dumps({"PubTator3": [{
        "pmid": pmid, "passages": [{"text": "", "annotations": list(mentions)}], "relations": list(relations),
    }]}).encode()


BLOCKS = [
    ("results", "Loss of HIF1α reduced p53 degradation. KRAS was unchanged."),
    ("methods", "Cells from patients were frozen in DMSO and buffer."),
    ("discussion", "This unreviewed passage names EGFR."),
]
RELATIONS = [relation("3091", "7157"), relation("3091", "3845")]


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path / "pubtator.db", require_auth=False)) as running:
        yield running


@pytest.fixture
def app(client):
    return client.app


@pytest.fixture
def calls(monkeypatch):
    seen = []

    def fake(url):
        seen.append(url)
        return response() if "full=true" in url else response(RELATIONS)

    monkeypatch.setattr(pubtator, "_get", fake)
    return seen


def parsed_paper(app, owner="anonymous", project_id=None, external_id="111", source="pubmed", blocks=BLOCKS):
    conn = app.state.conn
    project_id = project_id or workspace.create_project(conn, "Graph", owner_id=owner)["project_id"]
    record = retrieval_log.write_retrieval(conn, "q", external_id, owner, source, {}, "raw", {"title": "Paper"})
    run = document_parser._store_run(
        conn,
        {"parser_model": "test", "blocks": [
            {"block_id": f"{record.retrieval_id}-{i}", "page_number": 0, "block_index": i, "block_type": "paragraph",
             "section_name": section, "text": text, "bbox": None, "metadata": {}}
            for i, (section, text) in enumerate(blocks)
        ], "source_hash": record.retrieval_id, "status": "completed", "block_count": len(blocks)},
        "paper.txt", owner, project_id, record.retrieval_id,
    )
    conn.execute(
        "UPDATE parsed_blocks SET review_state = 'accepted' WHERE parser_run_id = ? AND text NOT LIKE '%unreviewed%'",
        (run["parser_run_id"],),
    )
    conn.commit()
    return project_id, run["parser_run_id"], record.retrieval_id


def proposals(app, project_id, owner="anonymous"):
    return graph.list_proposals(app.state.conn, project_id, owner_id=owner, limit=500)


def nodes(items):
    return {p["payload"]["canonical_name"]: p for p in items if p["proposal_type"] == "node"}


def test_mentions_are_cited_to_our_accepted_passages_with_standard_ids(app, calls):
    project, run, _ = parsed_paper(app)
    result = pubtator.extract_parser_run(app.state.conn, run, owner_id="anonymous")
    found = nodes(proposals(app, project))
    trace = graph.trace_entity(app.state.conn, project, found["HIF1A"]["node_id"], owner_id="anonymous")
    block = app.state.conn.execute(
        "SELECT block_id, content_hash FROM parsed_blocks WHERE parser_run_id = ? AND block_index = 0", (run,)
    ).fetchone()

    assert set(found) == {"HIF1A", "TP53", "KRAS"}
    assert found["HIF1A"]["payload"]["namespace"] == "ncbi_gene"
    assert found["HIF1A"]["payload"]["external_id"] == "3091"
    assert (trace[0]["block_id"], trace[0]["content_hash"]) == tuple(block)
    assert trace[0]["excerpt"] == "Loss of HIF1α reduced p53 degradation."
    assert result["skipped_methods_only"] == 1
    assert all(p["status"] == "pending" for p in proposals(app, project))


def test_edge_needs_both_entities_in_one_of_our_sentences(app, calls):
    project, run, _ = parsed_paper(app)
    result = pubtator.extract_parser_run(app.state.conn, run, owner_id="anonymous")
    items = proposals(app, project)
    edges = [p for p in items if p["proposal_type"] == "edge"]
    found = nodes(items)

    assert result["edge_proposals"] == 1 and len(edges) == 1
    assert result["relations_without_shared_sentence"] == 1
    ends = {edges[0]["payload"]["subject_node_id"], edges[0]["payload"]["object_node_id"]}
    assert ends == {found["HIF1A"]["node_id"], found["TP53"]["node_id"]}
    assert edges[0]["payload"]["predicate"] == "association"
    assert edges[0]["payload"]["confidence"] == 0.9
    assert {edges[0]["subject_name"], edges[0]["object_name"]} == {"HIF1A", "TP53"}
    assert edges[0]["evidence"] == "Loss of HIF1α reduced p53 degradation."


def test_raw_responses_are_preserved_once_and_rerun_adds_nothing(app, calls):
    project, run, retrieval_id = parsed_paper(app)
    pubtator.extract_parser_run(app.state.conn, run, owner_id="anonymous")
    first = {p["proposal_id"] for p in proposals(app, project)}
    again = pubtator.extract_parser_run(app.state.conn, run, owner_id="anonymous")
    saved = app.state.conn.execute(
        "SELECT raw_response, source_metadata FROM retrievals WHERE source = ?", (pubtator.SOURCE,)
    ).fetchall()

    assert len(calls) == 2 and len(saved) == 2
    assert all(json.loads(row[1])["parent_retrieval_id"] == retrieval_id for row in saved)
    assert json.loads(saved[0][0])["PubTator3"]
    assert retrieval_log.verify_chain(app.state.conn) == (True, None)
    assert {p["proposal_id"] for p in proposals(app, project)} == first
    assert again["node_proposals"] == 0 and again["edge_proposals"] == 0


def test_second_paper_adds_evidence_to_the_same_proposal(app, calls, monkeypatch):
    project, run, _ = parsed_paper(app)
    pubtator.extract_parser_run(app.state.conn, run, owner_id="anonymous")
    monkeypatch.setattr(pubtator, "_get", lambda url: response([] if "full=true" in url else RELATIONS, pmid=222))
    _, second, _ = parsed_paper(app, project_id=project, external_id="222")
    pubtator.extract_parser_run(app.state.conn, second, owner_id="anonymous")
    items = proposals(app, project)

    assert len([p for p in items if p["proposal_type"] == "edge"]) == 1
    assert len(nodes(items)) == 3
    node_id = nodes(items)["HIF1A"]["node_id"]
    trace = graph.trace_entity(app.state.conn, project, node_id, owner_id="anonymous")
    assert {row["parser_run_id"] for row in trace} == {run, second}


def test_rejected_entity_is_not_proposed_again(app, calls):
    project, run, _ = parsed_paper(app)
    pubtator.extract_parser_run(app.state.conn, run, owner_id="anonymous")
    rejected = nodes(proposals(app, project))["TP53"]
    graph.review_proposal(app.state.conn, rejected["proposal_id"], owner_id="anonymous", decision="rejected", reviewer_role="owner")
    result = pubtator.extract_parser_run(app.state.conn, run, owner_id="anonymous")

    assert result["node_proposals"] == 0 and result["edge_proposals"] == 0
    assert nodes(proposals(app, project))["TP53"]["status"] == "rejected"


@pytest.mark.parametrize(("source", "external_id"), [("upload", "111"), ("pubmed", "111&full=true"), ("uniprot", "111")])
def test_nothing_but_a_public_paper_id_is_ever_sent(app, source, external_id, monkeypatch):
    monkeypatch.setattr(pubtator, "_get", lambda url: pytest.fail(f"fetched {url}"))
    _, run, _ = parsed_paper(app, source=source, external_id=external_id)
    with pytest.raises(ValueError, match="PubMed"):
        pubtator.extract_parser_run(app.state.conn, run, owner_id="anonymous")


def test_uploaded_document_never_calls_pubtator(app, monkeypatch):
    monkeypatch.setattr(pubtator, "_get", lambda url: pytest.fail(f"fetched {url}"))
    project = workspace.create_project(app.state.conn, "Uploads", owner_id="anonymous")["project_id"]
    run = document_parser.create_parser_run(app.state.conn, b"Private notes on KRAS.", "notes.txt", "anonymous", project)
    app.state.conn.execute("UPDATE parsed_blocks SET review_state = 'accepted'")
    with pytest.raises(ValueError, match="PubMed"):
        pubtator.extract_parser_run(app.state.conn, run["parser_run_id"], owner_id="anonymous")


def test_response_for_a_different_paper_is_refused(app, monkeypatch):
    monkeypatch.setattr(pubtator, "_get", lambda url: response(pmid=999))
    project, run, _ = parsed_paper(app)
    with pytest.raises(ValueError, match="annotation"):
        pubtator.extract_parser_run(app.state.conn, run, owner_id="anonymous")
    assert proposals(app, project) == []


@pytest.mark.parametrize(("code", "expected"), [(400, 400), (503, 503)])
def test_rest_reports_unknown_paper_and_outage_differently(client, app, monkeypatch, code, expected):
    def fail(url, timeout):
        raise HTTPError(url, code, "nope", {}, None)

    monkeypatch.setattr(pubtator, "urlopen", fail)
    monkeypatch.setattr(pubtator, "_wait_turn", lambda: None)
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    project, run, _ = parsed_paper(app)
    reply = client.post(f"/v1/projects/{project}/graph/extract", json={"parser_run_id": run, "extractor": "pubtator3"})
    assert reply.status_code == expected


def test_rest_rejects_another_owner_and_another_project(tmp_path, monkeypatch):
    monkeypatch.setattr(pubtator, "_get", lambda url: pytest.fail(f"fetched {url}"))
    with TestClient(create_app(tmp_path / "owners.db", require_auth=True)) as client:
        app = client.app
        auth.create_api_key(app.state.conn, "alice", "user:alice")
        bob = {"Authorization": f"Bearer {auth.create_api_key(app.state.conn, 'bob', 'user:bob')}"}
        project, run, _ = parsed_paper(app, owner="user:alice")
        bobs = workspace.create_project(app.state.conn, "Bob", owner_id="user:bob")["project_id"]
        body = {"parser_run_id": run, "extractor": "pubtator3"}
        direct = client.post(f"/v1/projects/{project}/graph/extract", json=body, headers=bob)
        smuggled = client.post(f"/v1/projects/{bobs}/graph/extract", json=body, headers=bob)

    assert direct.status_code in {400, 404}
    assert smuggled.status_code in {400, 404}


def test_unknown_extractor_is_an_error(client, app):
    project, run, _ = parsed_paper(app)
    reply = client.post(f"/v1/projects/{project}/graph/extract", json={"parser_run_id": run, "extractor": "magic"})
    assert reply.status_code == 400


def test_relations_are_undirected_so_swapped_roles_are_one_edge(app, calls, monkeypatch):
    project, run, _ = parsed_paper(app)
    pubtator.extract_parser_run(app.state.conn, run, owner_id="anonymous")
    swapped = [relation("7157", "3091")]
    monkeypatch.setattr(pubtator, "_get", lambda url: response([] if "full=true" in url else swapped, pmid=222))
    _, second, _ = parsed_paper(app, project_id=project, external_id="222")
    result = pubtator.extract_parser_run(app.state.conn, second, owner_id="anonymous")
    edges = [p for p in proposals(app, project) if p["proposal_type"] == "edge"]

    assert result["edge_proposals"] == 0 and len(edges) == 1
    assert edges[0]["payload"]["properties"]["directed"] is False


def test_review_list_says_when_an_edge_cannot_be_accepted_yet(app, calls):
    project, run, _ = parsed_paper(app)
    pubtator.extract_parser_run(app.state.conn, run, owner_id="anonymous")

    def edge():
        return next(p for p in proposals(app, project) if p["proposal_type"] == "edge")

    assert sorted(edge()["awaiting_entities"]) == ["HIF1A", "TP53"]
    for name in ("HIF1A", "TP53"):
        graph.review_proposal(app.state.conn, nodes(proposals(app, project))[name]["proposal_id"],
                              owner_id="anonymous", decision="accepted", reviewer_role="owner")
    assert edge()["awaiting_entities"] == []
