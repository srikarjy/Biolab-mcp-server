"""Offline tests: what a Europe PMC search result preserves and exposes."""

import io

from biolab import europepmc_client, fulltext, retrieval_log
from biolab.db import connect

RESPONSE = b"""<responseWrapper><resultList><result>
<id>111</id><source>MED</source><pmid>111</pmid><pmcid>PMC999</pmcid><doi>10.1/x</doi>
<title>A title</title><authorString>Smith J, Jones K.</authorString>
<journalInfo><journal><title>Journal of Tests</title><ISOAbbreviation>J Test</ISOAbbreviation>
<ISSN>1234-5678</ISSN></journal></journalInfo><pubYear>2026</pubYear>
<abstractText>&lt;h4&gt;Background&lt;/h4&gt;Risk was &lt;i&gt;low&lt;/i&gt; (p&lt;0.05).&lt;h4&gt;Results&lt;/h4&gt;HbA&lt;sub&gt;1c&lt;/sub&gt; fell.</abstractText>
<pubTypeList><pubType>Journal Article</pubType><pubType>Review</pubType></pubTypeList>
</result></resultList></responseWrapper>"""


def fetch_one(monkeypatch, response=RESPONSE):
    requested = []

    def fake_urlopen(url, *_args, **_kwargs):
        requested.append(url)
        return io.BytesIO(response)

    monkeypatch.setattr(europepmc_client, "urlopen", fake_urlopen)
    return europepmc_client.search_and_fetch("KRAS", 1)[0], requested


def test_search_asks_for_core_results_with_a_single_request(monkeypatch):
    _, requested = fetch_one(monkeypatch)

    assert len(requested) == 1
    assert "resultType=core" in requested[0]


def test_abstract_is_plain_text(monkeypatch):
    article, _ = fetch_one(monkeypatch)

    assert article.abstract_text == "Background: Risk was low (p<0.05). Results: HbA1c fell."


def test_journal_and_publication_types_come_from_the_core_layout(monkeypatch):
    article, _ = fetch_one(monkeypatch)
    snapshot = europepmc_client.paper_to_retrieval_input(article)["snapshot"]

    assert snapshot["journal"] == {
        "title": "Journal of Tests", "iso_abbreviation": "J Test",
        "issn": "1234-5678", "pub_date": "2026",
    }
    assert snapshot["publication_types"] == ["Journal Article", "Review"]


def test_raw_response_preserves_the_source_record(monkeypatch):
    article, _ = fetch_one(monkeypatch)
    raw = europepmc_client.paper_to_retrieval_input(article)["raw_response"]

    assert raw.startswith("<result>")
    assert "<pmid>111</pmid>" in raw
    assert "&lt;h4&gt;Background&lt;/h4&gt;" in raw  # the abstract exactly as sent
    assert fulltext.jats_blocks(raw) == []  # a search record is not an article body


def test_full_text_uses_the_pmcid_in_the_preserved_record(monkeypatch, tmp_path):
    response = RESPONSE.replace(b"<pmid>111</pmid>", b"")  # external id becomes the DOI
    article, _ = fetch_one(monkeypatch, response)
    conn = connect(str(tmp_path / "t.db"))
    record = retrieval_log.write_retrieval(
        conn, query_text="KRAS", agent_id="test:agent", **europepmc_client.paper_to_retrieval_input(article)
    )
    fetched = []

    def fake_get(url):
        fetched.append(url)
        return b"<article><body><p>Body text.</p></body></article>"

    monkeypatch.setattr(fulltext, "_get", fake_get)
    found = fulltext.download(record)
    conn.close()

    assert fetched == [f"{fulltext.API_ROOT}/PMC999/fullTextXML"]
    assert found["pmcid"] == "PMC999" and found["blocks"]
