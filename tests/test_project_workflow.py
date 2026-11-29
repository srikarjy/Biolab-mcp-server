"""The project page flow: select, parse, review, ask, download, and stay isolated."""

import os

import pytest
from biolab import auth, fulltext, rag, retrieval_log
from biolab.web import create_app
from starlette.testclient import TestClient

JATS = b"""<article><front><article-meta><title-group><article-title>KRAS trial</article-title></title-group>
<abstract><p>Abstract sentence.</p></abstract></article-meta></front><body>
<sec><title>Materials and methods</title><p>Forty mice were treated.</p></sec>
<sec><title>Results</title><sec><title>Tumours</title><p>Degrader ZX1 shrank KRAS tumours.</p></sec>
<fig><caption><p>Tumour volume over time.</p></caption></fig></sec>
</body></article>"""
LOOKUP = b"<responseWrapper><resultList><result><pmcid>PMC123</pmcid></result></resultList></responseWrapper>"
QUESTION = "Which degrader shrank KRAS tumours?"


def open_access(url):
    return LOOKUP if "/search?" in url else JATS


def not_open(url):
    return b"<responseWrapper><resultList><result/></resultList></responseWrapper>"


def make_paper(app, agent="anonymous", external_id="111", title="KRAS trial"):
    return retrieval_log.write_retrieval(
        app.state.conn, "KRAS", external_id, agent, "pubmed", {}, "raw",
        {"title": title, "abstract": "Only the abstract."},
    )


def make_project(client, name, headers=None):
    return client.post("/v1/projects", json={"name": name}, headers=headers or {}).json()["project_id"]


def select_and_parse(client, project_id, retrieval_id, headers=None):
    base = f"/v1/projects/{project_id}/retrievals"
    assert client.post(base, json={"retrieval_id": retrieval_id}, headers=headers or {}).status_code == 201
    return client.post(f"{base}/{retrieval_id}/parse", json={"full_text": True}, headers=headers or {})


@pytest.fixture
def app(tmp_path):
    return create_app(tmp_path / "workflow.db", require_auth=False)


def test_full_text_is_parsed_once_preserved_and_downloadable(app, monkeypatch):
    monkeypatch.setattr(fulltext, "_get", open_access)
    with TestClient(app) as client:
        project = make_project(client, "A")
        paper = make_paper(app)
        first = select_and_parse(client, project, paper.retrieval_id)
        again = client.post(f"/v1/projects/{project}/retrievals/{paper.retrieval_id}/parse", json={"full_text": True})
        listed = client.get(f"/v1/projects/{project}/retrievals").json()["retrievals"]
        runs = client.get(f"/v1/projects/{project}/parser-runs").json()["parser_runs"]
        url = f"/v1/projects/{project}/retrievals/{paper.retrieval_id}/fulltext"
        text = client.get(url)
        xml = client.get(url + "?format=xml")
        bad_format = client.get(url + "?format=exe")
        ledger = app.state.conn.execute("SELECT count(*) FROM retrievals WHERE source = ?", (fulltext.SOURCE,)).fetchone()[0]
        chain = retrieval_log.verify_chain(app.state.conn)
        recorded = app.state.conn.execute("SELECT count(*) FROM exports").fetchone()[0]

    assert first.status_code == 201 and first.json()["content_level"] == "full_text"
    assert again.status_code == 200 and again.json()["parser_run_id"] == first.json()["parser_run_id"]
    assert len(listed) == 1 and len(runs) == 1
    sections = {b["section_name"] for b in first.json()["blocks"]}
    assert {"title", "abstract", "methods", "results", "figure_caption"} <= sections
    assert "Degrader ZX1 shrank KRAS tumours." in text.text
    assert 'filename="PMC123.txt"' in text.headers["content-disposition"]
    assert xml.content == JATS
    assert bad_format.status_code == 400
    assert ledger == 1
    assert chain == (True, None)
    assert recorded == 2


def test_closed_paper_is_labelled_abstract_only_and_has_no_download(app, monkeypatch):
    monkeypatch.setattr(fulltext, "_get", not_open)
    with TestClient(app) as client:
        project = make_project(client, "A")
        paper = make_paper(app)
        parsed = select_and_parse(client, project, paper.retrieval_id)
        download = client.get(f"/v1/projects/{project}/retrievals/{paper.retrieval_id}/fulltext")

    assert parsed.json()["content_level"] == "abstract_only"
    assert download.status_code == 404


def test_abstract_run_upgrades_when_full_text_appears(app, monkeypatch):
    monkeypatch.setattr(fulltext, "_get", not_open)
    with TestClient(app) as client:
        project = make_project(client, "A")
        paper = make_paper(app)
        first = select_and_parse(client, project, paper.retrieval_id)
        monkeypatch.setattr(fulltext, "_get", open_access)
        second = client.post(f"/v1/projects/{project}/retrievals/{paper.retrieval_id}/parse", json={"full_text": True})

    assert first.json()["content_level"] == "abstract_only"
    assert second.json()["content_level"] == "full_text"


def test_provider_outage_is_an_error_not_a_silent_abstract(app, monkeypatch):
    def outage(url):
        raise fulltext.FullTextUnavailableError("Europe PMC returned HTTP 503")

    monkeypatch.setattr(fulltext, "_get", outage)
    with TestClient(app) as client:
        project = make_project(client, "A")
        paper = make_paper(app)
        parsed = select_and_parse(client, project, paper.retrieval_id)
        runs = client.get(f"/v1/projects/{project}/parser-runs").json()["parser_runs"]

    assert parsed.status_code == 503
    assert runs == []


@pytest.mark.parametrize("external_id", ["../etc/passwd", "123 OR 1", "PMC1/../..", "10.1000/x", ""])
def test_hostile_identifiers_never_reach_the_network(external_id, monkeypatch):
    monkeypatch.setattr(fulltext, "_get", lambda url: pytest.fail(f"fetched {url}"))
    assert fulltext.resolve_pmcid(external_id) is None


def test_entity_expansion_xml_is_rejected():
    bomb = '<!DOCTYPE a [<!ENTITY x "xxxx">]><article><body><p>&x;</p></body></article>'
    assert fulltext.jats_blocks(bomb) == []


def test_oversized_paragraphs_are_split_without_losing_text():
    long = " ".join(f"Sentence number {i}." for i in range(300))
    blocks = fulltext.jats_blocks(f"<article><body><p>{long}</p></body></article>")
    assert len(blocks) > 1
    assert max(len(b["text"]) for b in blocks) <= fulltext.MAX_BLOCK_CHARS
    assert " ".join(b["text"] for b in blocks) == long


def test_accept_all_only_marks_blocks_the_index_confirmed(app, monkeypatch):
    monkeypatch.setattr(fulltext, "_get", open_access)
    monkeypatch.setattr(rag, "index_parser_blocks", lambda *a: {"status": "disabled", "reason": "no index", "indexed_blocks": 0})
    monkeypatch.setattr(rag, "flush_parser_block", lambda block_id: 0)
    with TestClient(app) as client:
        project = make_project(client, "A")
        paper = make_paper(app)
        run = select_and_parse(client, project, paper.retrieval_id).json()
        excluded = run["blocks"][0]["block_id"]
        client.post(f"/v1/parser/runs/{run['parser_run_id']}/blocks/{excluded}/review", json={"review_state": "excluded"})
        accept = f"/v1/parser/runs/{run['parser_run_id']}/accept"
        refused = client.post(accept)
        monkeypatch.setattr(rag, "index_parser_blocks", lambda *a: {"status": "active", "indexed_blocks": len(a[3])})
        accepted = client.post(accept)
        listed = client.get(f"/v1/projects/{project}/parser-runs").json()["parser_runs"][0]

    assert refused.json()["accepted_blocks"] == 0
    assert refused.json()["vector_status"]["status"] == "disabled"
    assert accepted.json()["accepted_blocks"] == run["block_count"] - 1
    assert listed["pending_blocks"] == 0
    assert listed["accepted_blocks"] == run["block_count"] - 1


def test_projects_do_not_share_papers_or_downloads(app, monkeypatch):
    monkeypatch.setattr(fulltext, "_get", open_access)
    with TestClient(app) as client:
        first, second = make_project(client, "A"), make_project(client, "B")
        paper = make_paper(app)
        select_and_parse(client, first, paper.retrieval_id)
        papers = client.get(f"/v1/projects/{second}/retrievals").json()["retrievals"]
        runs = client.get(f"/v1/projects/{second}/parser-runs").json()["parser_runs"]
        download = client.get(f"/v1/projects/{second}/retrievals/{paper.retrieval_id}/fulltext")

    assert papers == [] and runs == []
    assert download.status_code == 404


def test_another_api_key_cannot_reach_any_project_route(tmp_path, monkeypatch):
    monkeypatch.setattr(fulltext, "_get", open_access)
    app = create_app(tmp_path / "tenants.db", require_auth=True)
    with TestClient(app) as client:
        alice = {"Authorization": f"Bearer {auth.create_api_key(app.state.conn, 'alice', 'user:alice')}"}
        bob = {"Authorization": f"Bearer {auth.create_api_key(app.state.conn, 'bob', 'user:bob')}"}
        project = make_project(client, "Alice secret", alice)
        bobs = make_project(client, "Bob", bob)
        paper = make_paper(app, "user:alice")
        run = select_and_parse(client, project, paper.retrieval_id, alice).json()
        base = f"/v1/projects/{project}"
        run_url = f"/v1/parser/runs/{run['parser_run_id']}"
        question = {"question": "KRAS?"}
        attempts = {
            path: client.get(path, headers=bob).status_code
            for path in (
                f"{base}/report", f"{base}/context", f"{base}/retrievals", f"{base}/parser-runs",
                f"{base}/rag/notes", f"{base}/audit", f"{base}/retrievals/{paper.retrieval_id}/fulltext",
                run_url, f"{run_url}/download",
            )
        }
        for path, body in (
            (f"{run_url}/accept", {}), (f"{base}/rag/search", question), (f"{base}/rag/answer", question),
            (f"{base}/rag/answer/export", question), (f"{base}/retrievals/{paper.retrieval_id}/parse", {}),
        ):
            attempts[path] = client.post(path, json=body, headers=bob).status_code
        stolen = client.post(f"/v1/projects/{bobs}/retrievals/{paper.retrieval_id}/parse", json={}, headers=bob)
        listed = client.get("/v1/projects", headers=bob).json()["projects"]
        anonymous = client.get(f"{base}/retrievals")
        shell = client.get(f"/projects/{project}")
        owner = client.get(f"{base}/retrievals/{paper.retrieval_id}/fulltext", headers=alice)

    assert {path: code for path, code in attempts.items() if code != 404} == {}
    assert stolen.status_code == 404
    assert [p["project_id"] for p in listed] == [bobs]
    assert anonymous.status_code == 401
    assert shell.status_code == 200 and "Degrader" not in shell.text and "Alice secret" not in shell.text
    assert owner.status_code == 200


def test_ungrounded_answers_cannot_be_downloaded(app, monkeypatch):
    monkeypatch.setattr(rag, "answer_parser_context", lambda *a: {"status": "active", "grounded": False, "answer": "", "citations": [], "chunks": []})
    with TestClient(app) as client:
        project = make_project(client, "A")
        response = client.post(f"/v1/projects/{project}/rag/answer/export", json={"question": "Anything?"})

    assert response.status_code == 409


@pytest.mark.integration
@pytest.mark.skipif(os.environ.get("BIOLAB_PGVECTOR_INTEGRATION") != "1", reason="needs local pgvector")
def test_real_index_answers_per_project_and_exports_citations(app, monkeypatch):
    monkeypatch.setattr(fulltext, "_get", open_access)
    with TestClient(app) as client:
        first, second = make_project(client, "A"), make_project(client, "B")
        paper = make_paper(app)
        run = select_and_parse(client, first, paper.retrieval_id).json()
        ask = f"/v1/projects/{first}/rag/answer"
        try:
            before = client.post(ask, json={"question": QUESTION}).json()
            accepted = client.post(f"/v1/parser/runs/{run['parser_run_id']}/accept").json()
            answer = client.post(ask, json={"question": QUESTION}).json()
            other = client.post(f"/v1/projects/{second}/rag/answer", json={"question": QUESTION}).json()
            export = client.post(f"{ask}/export", json={"question": QUESTION})
        finally:
            rag.flush_parser_context(run["parser_run_id"])

    assert before["grounded"] is False
    assert accepted["accepted_blocks"] == run["block_count"]
    assert answer["grounded"] is True and "ZX1" in answer["answer"]
    assert other["grounded"] is False and other["chunks"] == []
    assert export.status_code == 200
    assert paper.retrieval_id in export.text and "Content hash" in export.text


@pytest.mark.parametrize(("question", "grounded"), [
    ("What is the best recipe for chocolate cake?", False),
    ("How was the weather in the study?", False),
    ("Which degrader shrank KRAS tumours?", True),
    ("What about KRAS?", True),
])
def test_filler_words_alone_do_not_ground_an_answer(question, grounded, monkeypatch):
    sentence = "The best degrader shrank KRAS tumours in the cells for a week of the study."
    monkeypatch.setattr(rag, "search_parser_context", lambda *a: {
        "status": "active", "chunks": [{"block_id": "b", "chunk_text": sentence, "citation": {"block_id": "b"}}],
    })
    assert rag.answer_parser_context("project", question)["grounded"] is grounded


def test_changing_the_answer_rule_does_not_serve_answers_cached_under_the_old_one(app, monkeypatch):
    answers = iter([True, False])
    monkeypatch.setattr(rag, "answer_parser_context", lambda *a: {
        "status": "active", "grounded": next(answers), "answer": "", "citations": [], "chunks": [],
    })
    with TestClient(app) as client:
        path = f"/v1/projects/{make_project(client, 'A')}/rag/answer"
        old = client.post(path, json={"question": "Cake?"}).json()
        same_rule = client.post(path, json={"question": "Cake?"}).json()
        monkeypatch.setattr(rag, "ANSWER_RULE_VERSION", "next-rule", raising=False)
        new_rule = client.post(path, json={"question": "Cake?"}).json()

    assert same_rule["cached"] is True and same_rule["grounded"] is old["grounded"] is True
    assert new_rule["cached"] is False and new_rule["grounded"] is False


def test_downloaded_answer_numbers_each_sentence_like_the_page(app, monkeypatch):
    monkeypatch.setattr(fulltext, "_get", open_access)
    monkeypatch.setattr(rag, "index_parser_blocks", lambda *a: {"status": "active", "indexed_blocks": len(a[3])})
    with TestClient(app) as client:
        project = make_project(client, "A")
        run = select_and_parse(client, project, make_paper(app).retrieval_id).json()
        client.post(f"/v1/parser/runs/{run['parser_run_id']}/accept")
        blocks = run["blocks"][:2]
        citations = [{"block_id": b["block_id"], "parser_run_id": run["parser_run_id"], "content_hash": b["content_hash"], "section_name": b["section_name"], "page_number": b["page_number"]} for b in blocks]
        spans = [{"text": b["text"], "citation": c} for b, c in zip(blocks, citations, strict=True)]
        result = {
            "status": "active", "grounded": True, "answer": " ".join(b["text"] for b in blocks), "answer_spans": spans, "citations": citations,
            "chunks": [{"block_id": b["block_id"], "chunk_text": b["text"], "citation": c} for b, c in zip(blocks, citations, strict=True)],
        }
        monkeypatch.setattr(rag, "answer_parser_context", lambda *a: result)
        response = client.post(f"/v1/projects/{project}/rag/answer/export", json={"question": "Findings?"})

    assert response.status_code == 200, response.text
    answer = response.text.split("## Answer")[1].split("## Cited passages")[0]
    assert f"{blocks[0]['text']} [1]" in answer and f"{blocks[1]['text']} [2]" in answer


def test_excluding_a_passage_during_a_vector_outage_says_so(app, monkeypatch):
    def down(block_id):
        raise rag.VectorStoreUnavailable("vector database is unavailable")

    monkeypatch.setattr(fulltext, "_get", open_access)
    monkeypatch.setattr(rag, "flush_parser_block", down)
    with TestClient(app) as client:
        project = make_project(client, "A")
        run = select_and_parse(client, project, make_paper(app).retrieval_id).json()
        block = run["blocks"][0]["block_id"]
        response = client.post(f"/v1/parser/runs/{run['parser_run_id']}/blocks/{block}/review", json={"review_state": "excluded"})

    assert response.status_code == 503
    assert response.json()["error"] == "vector database is unavailable"
