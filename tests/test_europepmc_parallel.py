import threading
import xml.etree.ElementTree as ET

from biolab import europepmc_client


def test_full_texts_are_fetched_concurrently_and_stay_in_order(monkeypatch):
    results = [ET.fromstring(f"<result><id>{i}</id></result>") for i in range(5)]
    monkeypatch.setattr(europepmc_client, "search", lambda q, n: results)
    # Every fetch waits for the other four, so a one-at-a-time loop breaks the barrier.
    barrier = threading.Barrier(5, timeout=2)

    def fetch(article_id):
        barrier.wait()
        return f"text-{article_id}"

    monkeypatch.setattr(europepmc_client, "fetch_full_text", fetch)
    articles = europepmc_client.search_and_fetch("q", 5)
    assert [(a.id, a.full_text_xml) for a in articles] == [(str(i), f"text-{i}") for i in range(5)]


def test_no_results(monkeypatch):
    monkeypatch.setattr(europepmc_client, "search", lambda q, n: [])
    assert europepmc_client.search_and_fetch("q", 5) == []
