"""Graph proposals from NCBI PubTator3, cited to this project's own passages.

PubTator says which entities and relations a published paper contains. Biolab
decides what can be cited: an entity must appear in an accepted passage, and a
relation needs both of its entities in one sentence. Everything stays pending
until a person reviews it. Only public paper identifiers are ever sent.
"""

from __future__ import annotations

import json
import re
import threading
import time
import unicodedata
import uuid
from collections import Counter
from datetime import UTC, datetime
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen

from biolab import audit, graph, retrieval_log
from biolab.http_retry import urlopen_with_retry

API_URL = "https://www.ncbi.nlm.nih.gov/research/pubtator3-api/publications/export/biocjson"
SOURCE = "pubtator3"
EXTRACTOR_VERSION = "pubtator3-v1"
TIMEOUT_SECONDS = 30.0
MAX_BYTES = 10 * 1024 * 1024
MIN_INTERVAL_SECONDS = 0.34  # NCBI asks for at most three requests per second.
MAX_EVIDENCE = 3
_PMID = re.compile(r"\d{1,10}")
_NODE_TYPES = {"Gene": "gene", "Disease": "disease", "Chemical": "chemical", "Variant": "variant", "CellLine": "cell_line"}
_GREEK = str.maketrans({
    "α": "alpha", "β": "beta", "γ": "gamma", "δ": "delta", "ε": "epsilon",
    "κ": "kappa", "λ": "lambda", "μ": "mu", "ω": "omega",
    "‐": "-", "‑": "-", "‒": "-", "–": "-", "−": "-",
})
_throttle = threading.Lock()
_last_request = 0.0


class PubTatorUnavailableError(RuntimeError):
    """PubTator could not be reached, so nothing is known about the paper."""


def _wait_turn() -> None:
    global _last_request
    with _throttle:
        delay = _last_request + MIN_INTERVAL_SECONDS - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        _last_request = time.monotonic()


def _get(url: str) -> bytes:
    _wait_turn()
    try:
        with urlopen_with_retry(urlopen, url, timeout=TIMEOUT_SECONDS, retries=2) as response:
            body = response.read(MAX_BYTES + 1)
    except HTTPError as exc:
        if exc.code in {400, 404}:
            raise ValueError("PubTator3 has no annotation for this paper") from exc
        raise PubTatorUnavailableError(f"PubTator3 returned HTTP {exc.code}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise PubTatorUnavailableError(f"PubTator3 request failed: {exc}") from exc
    if len(body) > MAX_BYTES:
        raise PubTatorUnavailableError("PubTator3 response exceeds the size limit")
    return body


def _document(raw: str, pmid: str) -> dict[str, Any]:
    try:
        documents = json.loads(raw)["PubTator3"]
        return next(item for item in documents if str(item.get("pmid")) == pmid)
    except (json.JSONDecodeError, KeyError, TypeError, AttributeError, StopIteration) as exc:
        raise ValueError("PubTator3 returned no usable annotation for this paper") from exc


def _preserved(conn: Any, parent_id: str, pmid: str, mode: str) -> tuple[str, str] | None:
    """(retrieval_id, raw response) already in the ledger for this paper and mode."""
    rows = conn.execute(
        "SELECT retrieval_id, raw_response, source_metadata FROM retrievals WHERE source = ? AND external_id = ?",
        (SOURCE, pmid),
    ).fetchall()
    for retrieval_id, raw, metadata in rows:
        saved = json.loads(metadata)
        if saved.get("parent_retrieval_id") == parent_id and saved.get("mode") == mode:
            return retrieval_id, raw
    return None


def _url(pmid: str, mode: str) -> str:
    query = {"pmids": pmid} | ({"full": "true"} if mode == "full" else {})
    return f"{API_URL}?{urlencode(query)}"


def download(urls: dict[str, str]) -> dict[str, str]:
    """Fetch raw responses by mode. Touches no database, so it can run in a worker thread."""
    return {mode: _get(url).decode("utf-8", "replace") for mode, url in urls.items()}


def _load(conn: Any, parent_id: str, pmid: str, full: bool, agent_id: str, fetched: dict[str, str]) -> tuple[dict[str, Any], str]:
    """Return one annotation document, preserving the raw response in the ledger first."""
    mode = "full" if full else "abstract"
    saved = _preserved(conn, parent_id, pmid, mode)
    if saved:
        return _document(saved[1], pmid), saved[0]
    raw = fetched[mode] if mode in fetched else download({mode: _url(pmid, mode)})[mode]
    document = _document(raw, pmid)
    record = retrieval_log.write_retrieval(
        conn, query_text=f"PubTator3 {mode} annotation for {pmid}", external_id=pmid, agent_id=agent_id,
        source=SOURCE, source_metadata={"parent_retrieval_id": parent_id, "mode": mode},
        raw_response=raw, snapshot={"title": f"PubTator3 {mode} annotation", "pmid": pmid},
    )
    return document, record.retrieval_id


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).translate(_GREEK)


def _pattern(alias: str) -> re.Pattern[str]:
    # Short symbols are case-sensitive so that "SE" does not match "se".
    flags = 0 if len(alias) <= 4 else re.IGNORECASE
    return re.compile(rf"(?<![A-Za-z0-9]){re.escape(alias)}(?![A-Za-z0-9])", flags)


def _namespace(kind: str, identifier: str) -> tuple[str, str]:
    for prefix, namespace in (("MESH:", "mesh"), ("OMIM:", "omim"), ("CVCL:", "cellosaurus")):
        if identifier.startswith(prefix):
            return namespace, identifier.removeprefix(prefix) if namespace != "cellosaurus" else identifier
    return ({"gene": "ncbi_gene", "variant": "litvar"}.get(kind, "pubtator"), identifier)


def _entities(documents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for document in documents:
        for passage in document.get("passages", []):
            for annotation in passage.get("annotations", []):
                info = annotation.get("infons", {})
                kind = _NODE_TYPES.get(info.get("type"))
                identifier = str(info.get("identifier") or "")
                text = str(annotation.get("text") or "").strip()
                if not kind or identifier in {"", "-", "None"} or len(text) < 2:
                    continue
                entity = found.setdefault((kind, identifier), {
                    "kind": kind, "keys": {identifier}, "identifier": identifier, "names": Counter(), "aliases": Counter(),
                })
                entity["aliases"][_normalize(text)] += 1
                if info.get("accession"):
                    entity["keys"].add(str(info["accession"]))
                # Cell lines and some others are "named" by their bare identifier.
                name = str(info.get("name") or "")
                if name and name != "None" and not identifier.endswith(name):
                    entity["names"][name] += 1
    return list(found.values())


def _sentences(blocks: list[tuple]) -> list[dict[str, Any]]:
    result = []
    for block_id, page_number, section, text, content_hash in blocks:
        for sentence in re.split(r"(?<=[.!?])\s+", text):
            if sentence.strip():
                result.append({
                    "block_id": block_id, "page_number": page_number, "section": section,
                    "content_hash": content_hash, "excerpt": sentence.strip(), "search": _normalize(sentence),
                })
    # Findings first, methods last, so the stored evidence is the informative kind.
    return sorted(result, key=lambda item: item["section"] == "methods")


def _provenance(sentences: list[dict[str, Any]], parser_run_id: str, ledger_id: str) -> list[dict[str, Any]]:
    return [{
        "block_id": item["block_id"], "parser_run_id": parser_run_id, "page_number": item["page_number"],
        "content_hash": item["content_hash"], "excerpt": item["excerpt"][:500],
        "locator": {"section": item["section"], "pubtator_retrieval_id": ledger_id},
        "extractor_version": EXTRACTOR_VERSION,
    } for item in sentences[:MAX_EVIDENCE]]


def _eligible_paper(conn: Any, parser_run_id: str, owner_id: str) -> tuple[str, str, str]:
    """Return (project_id, retrieval_id, pmid) for a run whose identifier is safe to send."""
    run = conn.execute(
        """SELECT r.project_id, r.retrieval_id, x.source, x.external_id, x.snapshot
           FROM parser_runs r LEFT JOIN retrievals x ON x.retrieval_id = r.retrieval_id
           WHERE r.parser_run_id = ?""",
        (parser_run_id,),
    ).fetchone()
    if run is None or not run[0]:
        raise ValueError("parser run not found")
    project_id, retrieval_id, source, external_id, snapshot = run
    graph._require_access(conn, project_id, owner_id)
    pmid = ""
    if source in {"pubmed", "europepmc"}:
        pmid = str(external_id if _PMID.fullmatch(str(external_id)) else json.loads(snapshot or "{}").get("pmid", ""))
    if not _PMID.fullmatch(pmid):
        raise ValueError("graph extraction needs a PubMed paper; other documents are never sent to PubTator3")
    return project_id, retrieval_id, pmid


def _accepted_blocks(conn: Any, parser_run_id: str) -> list[tuple]:
    blocks = conn.execute(
        """SELECT block_id, page_number, section_name, text, content_hash
           FROM parsed_blocks WHERE parser_run_id = ? AND review_state = 'accepted'
           ORDER BY page_number, block_index""",
        (parser_run_id,),
    ).fetchall()
    if not blocks:
        raise ValueError("no accepted parser blocks available for extraction")
    return blocks


def pending_requests(conn: Any, parser_run_id: str, owner_id: str) -> dict[str, str]:
    """URLs by mode still to be fetched for a run that passes every check."""
    _, retrieval_id, pmid = _eligible_paper(conn, parser_run_id, owner_id)
    _accepted_blocks(conn, parser_run_id)
    return {mode: _url(pmid, mode) for mode in ("full", "abstract") if not _preserved(conn, retrieval_id, pmid, mode)}


def extract_parser_run(conn: Any, parser_run_id: str, *, owner_id: str, fetched: dict[str, str] | None = None) -> dict[str, Any]:
    """Create pending, cited proposals for one parsed PubMed paper."""
    project_id, retrieval_id, pmid = _eligible_paper(conn, parser_run_id, owner_id)
    blocks = _accepted_blocks(conn, parser_run_id)

    full, full_ledger = _load(conn, retrieval_id, pmid, True, owner_id, fetched or {})
    abstract, abstract_ledger = _load(conn, retrieval_id, pmid, False, owner_id, fetched or {})

    extraction = _Extraction(conn, project_id, parser_run_id, str(uuid.uuid4()), owner_id)
    conn.execute(
        """INSERT INTO graph_extraction_runs
           (extraction_run_id, project_id, parser_run_id, extractor_type, extractor_version,
            input_block_hashes, output_schema_version, status, created_at)
           VALUES (?, ?, ?, 'pubtator3', ?, ?, 'graph-v1', 'pending', ?)""",
        (extraction.run_id, project_id, parser_run_id, EXTRACTOR_VERSION,
         json.dumps([row[4] for row in blocks]), datetime.now(UTC).isoformat()),
    )
    try:
        nodes = extraction.entities(_entities([full, abstract]), _sentences(blocks), full_ledger)
        extraction.relations(abstract.get("relations", []), nodes, abstract_ledger)
        conn.execute("UPDATE graph_extraction_runs SET status = 'completed' WHERE extraction_run_id = ?", (extraction.run_id,))
        audit.record(conn, project_id, "graph_extraction_completed", "graph_extraction_run", extraction.run_id, owner_id, extraction.counts)
        conn.commit()
    except Exception as exc:
        conn.execute("UPDATE graph_extraction_runs SET status = 'failed', failure_reason = ? WHERE extraction_run_id = ?", (str(exc), extraction.run_id))
        conn.commit()
        raise
    return {"extraction_run_id": extraction.run_id, "parser_run_id": parser_run_id, "status": "completed",
            "extractor": EXTRACTOR_VERSION, "block_count": len(blocks), **extraction.counts}


class _Extraction:
    """One run's proposals and the counts of what was deliberately left out."""

    def __init__(self, conn: Any, project_id: str, parser_run_id: str, run_id: str, owner_id: str) -> None:
        self.conn = conn
        self.project_id = project_id
        self.parser_run_id = parser_run_id
        self.run_id = run_id
        self.owner_id = owner_id
        self.counts = {"node_proposals": 0, "edge_proposals": 0, "skipped_methods_only": 0,
                       "skipped_not_in_accepted_text": 0, "relations_without_shared_sentence": 0}

    def entities(self, entities: list[dict[str, Any]], sentences: list[dict[str, Any]], ledger_id: str) -> dict[str, dict[str, Any]]:
        """Propose entities found in accepted text. Returns usable nodes by PubTator key."""
        by_key: dict[str, dict[str, Any]] = {}
        for entity in entities:
            patterns = [_pattern(alias) for alias in entity["aliases"]]
            mentions = [s for s in sentences if any(p.search(s["search"]) for p in patterns)]
            if not mentions:
                self.counts["skipped_not_in_accepted_text"] += 1
            elif all(s["section"] == "methods" for s in mentions):
                self.counts["skipped_methods_only"] += 1
            else:
                node_id = self._node(entity, _provenance(mentions, self.parser_run_id, ledger_id))
                if node_id:
                    for key in entity["keys"]:
                        by_key[key] = {"node_id": node_id, "mentions": mentions}
        return by_key

    def relations(self, relations: list[dict[str, Any]], nodes: dict[str, dict[str, Any]], ledger_id: str) -> None:
        """Propose a relation only where one accepted sentence names both ends."""
        for relation in relations:
            info = relation.get("infons", {})
            ends = []
            for role in ("role1", "role2"):
                value = info.get(role, {})
                ends.append(nodes.get(str(value.get("identifier"))) or nodes.get(str(value.get("accession"))))
            subject, target = ends
            if not subject or not target or subject["node_id"] == target["node_id"]:
                continue
            target_sentences = {id(s) for s in target["mentions"]}
            shared = [s for s in subject["mentions"] if id(s) in target_sentences and s["section"] != "methods"]
            if not shared:
                self.counts["relations_without_shared_sentence"] += 1
                continue
            self._edge(subject["node_id"], target["node_id"], info, _provenance(shared, self.parser_run_id, ledger_id))

    def _node(self, entity: dict[str, Any], sources: list[dict[str, Any]]) -> str | None:
        """Reuse the node for a known identifier. None if a person already rejected it."""
        namespace, external_id = _namespace(entity["kind"], entity["identifier"])
        existing = self.conn.execute(
            """SELECT node_id, status FROM graph_nodes
               WHERE project_id = ? AND node_type = ? AND namespace = ? AND external_id = ?""",
            (self.project_id, entity["kind"], namespace, external_id),
        ).fetchone()
        if existing:
            graph.add_evidence(self.conn, self.project_id, sources, node_id=existing[0])
            return None if existing[1] == "rejected" else existing[0]
        name = (entity["names"] or entity["aliases"]).most_common(1)[0][0]
        proposal = graph.create_node_proposal(
            self.conn, self.project_id, entity["kind"], name, owner_id=self.owner_id, namespace=namespace,
            external_id=external_id, properties={"extraction": "pubtator3"}, extraction_run_id=self.run_id,
            provenance=sources, created_by=self.owner_id,
        )
        self.counts["node_proposals"] += 1
        return proposal["node_id"]

    def _edge(self, subject_id: str, object_id: str, info: dict[str, Any], sources: list[dict[str, Any]]) -> None:
        predicate = str(info.get("type") or "association").lower()
        # PubTator lists the two ends in sorted order, which says nothing about direction.
        subject_id, object_id = sorted((subject_id, object_id))
        existing = self.conn.execute(
            """SELECT edge_id FROM graph_edges
               WHERE project_id = ? AND subject_node_id = ? AND predicate = ? AND object_node_id = ?""",
            (self.project_id, subject_id, predicate, object_id),
        ).fetchone()
        if existing:
            graph.add_evidence(self.conn, self.project_id, sources, edge_id=existing[0])
            return
        try:
            score = float(info.get("score", ""))
        except (TypeError, ValueError):
            score = None
        graph.create_edge_proposal(
            self.conn, self.project_id, subject_id, predicate, object_id, owner_id=self.owner_id, confidence=score,
            properties={"extraction": "pubtator3", "relation_scope": "abstract", "evidence_basis": "same_sentence", "directed": False},
            extraction_run_id=self.run_id, provenance=sources, created_by=self.owner_id,
        )
        self.counts["edge_proposals"] += 1
