"""Defects found by driving the project page in a browser."""

import pytest
from biolab import europepmc_client, fulltext, rag, retrieval_log
from biolab.titles import plain_title
from biolab.web import create_app
from starlette.testclient import TestClient

from tests.test_api_hardening import Held, health, live, run_while_held  # noqa: F401
from tests.test_project_workflow import make_paper, make_project, open_access, select_and_parse

# Sentences quoted from open-access papers parsed during the browser test.
XENOGRAFT = (
    "Similar mutant-selective inhibitory effects were also observed in HCC827-2 cells harboring "
    "Del19/T790M/C797S EGFR mutations, in which abemaciclib suppressed EGFR phosphorylation."
)
RESISTANCE = (
    "Nevertheless, resistance may emerge through the C797S mutation (~15% of patients after "
    "osimertinib treatment), which can be detected in plasma DNA."
)
KEYWORDS = "Keywords: EGFR C797S mutation, Osimertinib resistance, Abemaciclib, Drug repurposing"
ABBREVIATED = (
    "One of the most common resistance mechanisms observed following osimertinib exposure is the "
    "acquisition of the EGFR C797X mutation (most commonly C797S; refs. 15, 16)."
)
MUTAGENESIS = (
    "In support of this approach, preclinical mutagenesis experiments have shown that combining osimertinib "
    "and gefitinib in cell lines harboring an EGFR-activating mutation prevents the emergence of resistant clones."
)
C797S_QUESTION = "How does the C797S mutation cause resistance to osimertinib?"


def answer(monkeypatch, question, *texts):
    chunks = [{"chunk_text": text, "citation": {"block_id": str(i)}} for i, text in enumerate(texts)]
    monkeypatch.setattr(rag, "search_parser_context", lambda *args: {"status": "active", "chunks": chunks})
    return rag.answer_parser_context("project", question)


@pytest.mark.parametrize("question", [
    "Does vitamin D prevent EGFR mutations in zebrafish?",
    "What is the capital of France?",
])
def test_two_shared_words_do_not_ground_an_unrelated_question(question, monkeypatch):
    assert answer(monkeypatch, question, XENOGRAFT, RESISTANCE)["grounded"] is False


@pytest.mark.parametrize("question", [
    C797S_QUESTION,
    "Does abemaciclib inhibit EGFR?",
    "Which mutation was observed with abemaciclib?",
    "C797S",
])
def test_related_questions_are_still_answered(question, monkeypatch):
    assert answer(monkeypatch, question, XENOGRAFT, RESISTANCE)["grounded"] is True


@pytest.mark.parametrize("question", [
    "Does vitamin D prevent EGFR mutations in zebrafish?",
    "Does aspirin prevent EGFR mutations in children?",
])
def test_a_question_about_things_the_papers_never_mention_is_refused(question, monkeypatch):
    # This sentence shares three of the question's words, enough to pass on overlap alone.
    assert answer(monkeypatch, question, MUTAGENESIS)["grounded"] is False


def test_a_plural_ending_in_ies_matches_its_singular(monkeypatch):
    result = answer(monkeypatch, "Gefitinib toxicities?", "Gefitinib toxicity occurred in two patients.")

    assert result["grounded"] is True


def test_a_keyword_list_is_not_quoted_as_an_answer(monkeypatch):
    result = answer(monkeypatch, C797S_QUESTION, KEYWORDS, RESISTANCE)

    assert [span["text"] for span in result["answer_spans"]] == [RESISTANCE]


@pytest.mark.parametrize("sentence", [
    ABBREVIATED,
    "Osimertinib resistance through the C797S mutation was shown (Fig. 2) in treated cells.",
    "Smith et al. 2024 linked the C797S mutation to osimertinib resistance.",
])
def test_abbreviations_do_not_cut_a_quoted_sentence(sentence, monkeypatch):
    result = answer(monkeypatch, C797S_QUESTION, f"{sentence} Unrelated text follows.")

    assert result["answer_spans"][0]["text"] == sentence


def test_old_cached_answers_are_not_served_under_the_new_rule():
    assert rag.ANSWER_RULE_VERSION != "content-terms-v1"


def article(query, limit):
    return [europepmc_client.EuropePMCArticle(
        id="1", source="MED", pmid="1", doi="", title=query, author_string="", journal_title="J",
        journal_iso_abbr="J", issn="", pub_year="2026", pub_type="", abstract_text="A", full_text_xml="<result/>",
    )]


def search_body(query):
    return {"query": query, "sources": ["europepmc"], "max_results": 1}


A2A_BODY = {
    "jsonrpc": "2.0", "id": "1", "method": "message/send",
    "params": {"message": {"role": "user", "parts": [{"text": "KRAS"}]}, "metadata": {"sources": ["europepmc"]}},
}


@pytest.mark.parametrize(("path", "body"), [("/v1/evidence/search", search_body("KRAS")), ("/a2a", A2A_BODY)])
def test_slow_evidence_search_does_not_block_other_requests(live, monkeypatch, path, body):  # noqa: F811
    app, _ = live
    held = Held(article)
    monkeypatch.setattr(europepmc_client, "search_and_fetch", held)

    status, (searched,) = run_while_held(app, held, [(path, body)], health)

    assert status == 200 and all(held.released_in_time)
    assert searched.status_code == 200
    assert app.state.conn.execute("SELECT count(*) FROM retrievals").fetchone()[0] == 1


def test_concurrent_searches_keep_one_valid_ledger(live, monkeypatch):  # noqa: F811
    app, _ = live
    held = Held(article)
    monkeypatch.setattr(europepmc_client, "search_and_fetch", held)
    requests = [("/v1/evidence/search", search_body(query)) for query in ("KRAS", "EGFR")]

    _, responses = run_while_held(app, held, requests, health)

    assert all(held.released_in_time)
    assert [r.json()["retrieval_count"] for r in responses] == [1, 1]
    assert retrieval_log.verify_chain(app.state.conn)[0]


def test_one_failing_source_keeps_the_others_and_is_reported(live, monkeypatch):  # noqa: F811
    _, client = live
    monkeypatch.setattr(europepmc_client, "search_and_fetch", article)
    body = {"query": "KRAS", "sources": ["nope", "europepmc"], "max_results": 1}

    result = client.post("/v1/evidence/search", json=body).json()

    assert result["retrieval_count"] == 1 and "unsupported source" in result["errors"]["nope"]
    assert client.post("/v1/evidence/search", json=search_body(" ")).status_code == 400


@pytest.fixture
def anonymous(tmp_path):
    app = create_app(tmp_path / "findings.db", require_auth=False)
    with TestClient(app) as client:
        yield app, client


def test_unknown_paper_is_not_reported_as_an_unknown_project(anonymous):
    _, client = anonymous
    project = make_project(client, "A")

    result = client.post(f"/v1/projects/{project}/retrievals", json={"retrieval_id": "nope"})

    assert result.status_code == 404 and result.json() == {"error": "retrieval not found"}


@pytest.mark.parametrize("body", [
    {"question": 123},
    {"question": "KRAS?", "top_k": "abc"},
    {"question": "KRAS?", "top_k": None},
])
@pytest.mark.parametrize("route", ["rag/answer", "rag/answer/export", "rag/search"])
def test_bad_question_input_is_rejected_in_plain_words(anonymous, route, body):
    _, client = anonymous
    project = make_project(client, "A")

    result = client.post(f"/v1/projects/{project}/{route}", json=body)

    assert result.status_code == 400
    assert result.json()["error"] in {"question must be a string", "top_k must be a whole number"}


def test_graph_review_data_names_the_extractor_and_counts_accepted(anonymous, monkeypatch):
    monkeypatch.setattr(fulltext, "_get", open_access)
    app, client = anonymous
    project = make_project(client, "A")
    run = select_and_parse(client, project, make_paper(app).retrieval_id).json()
    block = run["blocks"][0]
    proposals = f"/v1/projects/{project}/graph/proposals"
    manual = client.post(proposals, json={
        "node_type": "gene", "canonical_name": "KRAS",
        "provenance": [{"block_id": block["block_id"], "content_hash": block["content_hash"], "parser_run_id": run["parser_run_id"]}],
    }).json()
    review = f"{proposals}/{manual['proposal_id']}/review"
    before = client.get(f"/v1/projects/{project}/graph/stats").json()
    client.post(review, json={"decision": "deferred"})
    deferred = client.get(f"{proposals}?status=deferred").json()["proposals"]
    client.post(review, json={"decision": "accepted"})
    after = client.get(f"/v1/projects/{project}/graph/stats").json()

    assert deferred[0]["extractor_version"] == ""
    assert (before["accepted_nodes"], after["accepted_nodes"], after["accepted_edges"]) == (0, 1, 0)


@pytest.mark.parametrize("stored", ["EGFR &lt;sup&gt;C797S&lt;/sup&gt; inhibitor", "EGFR <i>C797S</i> inhibitor"])
def test_titles_are_shown_without_formatting_tags(stored):
    assert plain_title(stored) == "EGFR C797S inhibitor"


def test_titles_keep_comparisons_that_are_not_tags():
    assert plain_title("Response when p < 0.05 &amp; n > 3") == "Response when p < 0.05 &amp; n > 3"
