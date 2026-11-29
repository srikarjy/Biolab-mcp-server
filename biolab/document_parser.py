"""Parser-run persistence and disposable parsed-document storage."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from biolab import fulltext, hf_parser, rag, retrieval_log, workspace

SECTION_NAMES = ("title", "abstract", "introduction", "methods", "results", "discussion", "conclusion", "table", "figure_caption", "references", "unknown")
REVIEW_STATES = {"pending", "accepted", "excluded"}


def classify_section(block: dict[str, Any]) -> str:
    block_type = str(block.get("block_type", "")).lower()
    text = str(block.get("text", "")).strip().lower()
    if "caption" in block_type or text.startswith(("figure ", "fig. ")):
        return "figure_caption"
    if "table" in block_type or text.startswith("table "):
        return "table"
    for section in ("abstract", "introduction", "methods", "results", "discussion", "conclusion", "references"):
        if text.rstrip(".:").strip() == section or text.startswith(section + "\n"):
            return section
    if not text:
        return "unknown"
    return "unknown"


def assign_sections(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Propagate explicit section headings to following page blocks."""
    current = "unknown"
    assigned: list[dict[str, Any]] = []
    for block in blocks:
        direct = classify_section(block)
        text = str(block.get("text", "")).strip().lower().rstrip(".:")
        block_type = str(block.get("block_type", "")).lower()
        is_heading = block_type in {"heading", "header", "section"} or text in SECTION_NAMES
        if direct != "unknown":
            current = direct
        elif is_heading:
            current = text if text in SECTION_NAMES else current
        enriched = dict(block)
        enriched["section_name"] = direct if direct != "unknown" else current
        assigned.append(enriched)
    return assigned


def create_parser_run(conn: Any, content: bytes, filename: str, created_by: str, project_id: str | None = None, retrieval_id: str | None = None) -> dict[str, Any]:
    if project_id and not workspace.has_project_access(conn, project_id, created_by):
        raise ValueError("project access denied")
    parsed = hf_parser.parse_document(content, filename)
    parsed["blocks"] = assign_sections(parsed["blocks"])
    return _store_run(conn, parsed, filename, created_by, project_id, retrieval_id)


def _store_run(conn: Any, parsed: dict[str, Any], filename: str, created_by: str, project_id: str | None, retrieval_id: str | None) -> dict[str, Any]:
    document_id = str(uuid.uuid4())
    run_id = str(uuid.uuid4())
    created_at = datetime.now(UTC).isoformat()
    conn.execute(
        """INSERT INTO parser_runs
           (parser_run_id, project_id, document_id, filename, parser_model, source_hash, retrieval_id, status, block_count, created_by, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (run_id, project_id, document_id, filename, parsed["parser_model"], parsed["source_hash"], retrieval_id, parsed["status"], parsed["block_count"], created_by, created_at),
    )
    for block in parsed["blocks"]:
        block["content_hash"] = hashlib.sha256(block["text"].encode()).hexdigest()
        conn.execute(
            """INSERT INTO parsed_blocks
               (block_id, parser_run_id, page_number, block_index, block_type, section_name, text, bbox, metadata, content_hash, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (block["block_id"], run_id, block["page_number"], block["block_index"], block["block_type"], block["section_name"], block["text"], json.dumps(block["bbox"]), json.dumps(block.get("metadata", {}), sort_keys=True), block["content_hash"], created_at),
        )
    conn.commit()
    vector_status = {"status": "pending_review", "indexed_blocks": 0}
    return {"parser_run_id": run_id, "project_id": project_id, "document_id": document_id, "retrieval_id": retrieval_id, "filename": filename, "parser_model": parsed["parser_model"], "source_hash": parsed["source_hash"], "status": parsed["status"], "block_count": parsed["block_count"], "created_by": created_by, "created_at": created_at, "blocks": parsed["blocks"], "vector_status": vector_status}


def _parse_preflight(conn: Any, project_id: str, retrieval_id: str, created_by: str) -> tuple[Any, Any]:
    """Check access and return (preserved record, newest run of it in this project)."""
    if not workspace.has_project_access(conn, project_id, created_by):
        raise ValueError("project access denied")
    record = conn.execute(
        "SELECT source, external_id, snapshot, agent_id FROM retrievals WHERE retrieval_id = ?", (retrieval_id,)
    ).fetchone()
    if record is None:
        raise ValueError("retrieval not found")
    # A bare ID must not pull another caller's record into this project.
    if created_by != "anonymous" and record[3] != created_by and not conn.execute(
        """SELECT 1 FROM collection_items ci JOIN evidence_collections ec ON ec.collection_id = ci.collection_id
           WHERE ec.project_id = ? AND ci.retrieval_id = ?""",
        (project_id, retrieval_id),
    ).fetchone():
        raise ValueError("retrieval access denied")
    existing = conn.execute(
        """SELECT parser_run_id, parser_model FROM parser_runs WHERE project_id = ? AND retrieval_id = ?
           ORDER BY parser_model = ? DESC, created_at DESC LIMIT 1""",
        (project_id, retrieval_id, fulltext.PARSER_MODEL),
    ).fetchone()
    return record, existing


def _reusable(existing: Any, full_text: bool) -> bool:
    return bool(existing) and (not full_text or existing[1] == fulltext.PARSER_MODEL)


def pending_download(conn: Any, project_id: str, retrieval_id: str, created_by: str) -> Any:
    """The record whose full text must be fetched before parsing, or None.

    Lets a server fetch outside its database thread and pass the result back to
    ``create_parser_run_from_retrieval``, which repeats every check.
    """
    _, existing = _parse_preflight(conn, project_id, retrieval_id, created_by)
    return None if _reusable(existing, True) else retrieval_log.get_retrieval(conn, retrieval_id)


def create_parser_run_from_retrieval(
    conn: Any, project_id: str, retrieval_id: str, created_by: str, full_text: bool = False,
    fetch: Callable[[Any], dict[str, Any] | None] = fulltext.download,
) -> dict[str, Any]:
    """Parse a preserved retrieval into a project, once.

    With ``full_text`` the open-access article is parsed when one exists. The
    result's ``content_level`` says what was actually parsed, and ``reused``
    says an earlier run was returned instead of creating a duplicate.
    """
    record, existing = _parse_preflight(conn, project_id, retrieval_id, created_by)
    if _reusable(existing, full_text):
        return _reused_run(conn, existing[0])
    article = fulltext.acquire(conn, retrieval_id, created_by, fetch) if full_text else None
    if article:
        parsed = {
            "parser_model": fulltext.PARSER_MODEL, "status": "succeeded-local",
            "source_hash": hashlib.sha256(article["xml"].encode()).hexdigest(),
            "block_count": len(article["blocks"]), "blocks": article["blocks"],
        }
        result = _store_run(conn, parsed, f"{article['pmcid']}.xml", created_by, project_id, retrieval_id)
        return result | {"content_level": "full_text", "reused": False}
    if existing:
        return _reused_run(conn, existing[0])
    snapshot = json.loads(record[2])
    fields = [snapshot.get(name) for name in ("title", "abstract", "summary", "description", "name")]
    text = "\n\n".join(str(value).strip() for value in fields if value and str(value).strip())
    if not text:
        raise ValueError("retrieval has no parseable title, abstract, summary, description, or name")
    safe_external = re.sub(r"[^A-Za-z0-9._-]+", "-", record[1]).strip("-") or "paper"
    result = create_parser_run(conn, text.encode("utf-8"), f"{record[0]}-{safe_external}.txt", created_by, project_id, retrieval_id)
    return result | {"content_level": "abstract_only", "reused": False}


def content_level(parser_model: str) -> str:
    return "full_text" if parser_model == fulltext.PARSER_MODEL else "abstract_only"


def _reused_run(conn: Any, parser_run_id: str) -> dict[str, Any]:
    run = get_parser_run(conn, parser_run_id)
    if run is None:
        raise ValueError("parser run not found")
    return run | {"content_level": content_level(run["parser_model"]), "reused": True}


def pending_index(conn: Any, parser_run_id: str, reviewed_by: str) -> tuple[Any, ...] | None:
    """Arguments for indexing every still-pending block, or None if there are none."""
    run = assert_run_access(conn, parser_run_id, reviewed_by)
    if not run["project_id"]:
        raise ValueError("project required for project-scoped RAG")
    pending = [block | {"review_state": "accepted"} for block in run["blocks"] if block["review_state"] == "pending"]
    if not pending:
        return None
    return run["project_id"], run["document_id"] or parser_run_id, parser_run_id, pending


def accept_pending_blocks(
    conn: Any, parser_run_id: str, reviewed_by: str,
    index: Callable[..., dict[str, Any]] | None = None, job: tuple[Any, ...] | None = None,
) -> dict[str, Any]:
    """Accept every still-pending block of one paper in a single reviewer action.

    Excluded blocks stay excluded, including ones excluded while ``index`` was
    running. Blocks are marked accepted only after the vector index confirms them.
    ``job`` is what ``pending_index`` returned before ``index`` ran elsewhere.
    """
    if job is None:
        job = pending_index(conn, parser_run_id, reviewed_by)
    else:
        assert_run_access(conn, parser_run_id, reviewed_by)
    nothing = {"parser_run_id": parser_run_id, "accepted_blocks": 0, "vector_status": {"status": "nothing_pending", "indexed_blocks": 0}}
    if job is None:
        return nothing
    vector_status = (index or rag.index_parser_blocks)(*job)
    if vector_status.get("status") != "active":
        return {"parser_run_id": parser_run_id, "accepted_blocks": 0, "vector_status": vector_status}
    accepted = 0
    for block in job[3]:
        accepted += conn.execute(
            "UPDATE parsed_blocks SET review_state = 'accepted' WHERE block_id = ? AND review_state = 'pending'",
            (block["block_id"],),
        ).rowcount
    conn.commit()
    # A block excluded during indexing must not keep the vector written afterwards.
    for block in job[3]:
        if _review_state(conn, block["block_id"]) == "excluded":
            rag.flush_parser_block(block["block_id"])
    if not accepted:
        return nothing
    return {"parser_run_id": parser_run_id, "accepted_blocks": accepted, "vector_status": vector_status}


def _review_state(conn: Any, block_id: str) -> str:
    row = conn.execute("SELECT review_state FROM parsed_blocks WHERE block_id = ?", (block_id,)).fetchone()
    return row[0] if row else ""


def get_parser_run(conn: Any, parser_run_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT parser_run_id, project_id, document_id, filename, parser_model, source_hash, retrieval_id, status, block_count, created_by, created_at FROM parser_runs WHERE parser_run_id = ?", (parser_run_id,)).fetchone()
    if row is None:
        return None
    blocks = conn.execute("SELECT block_id, page_number, block_index, block_type, section_name, text, bbox, metadata, content_hash, review_state, review_note FROM parsed_blocks WHERE parser_run_id = ? ORDER BY page_number, block_index", (parser_run_id,)).fetchall()
    return {"parser_run_id": row[0], "project_id": row[1], "document_id": row[2], "filename": row[3], "parser_model": row[4], "source_hash": row[5], "retrieval_id": row[6], "status": row[7], "block_count": row[8], "created_by": row[9], "created_at": row[10], "blocks": [{"block_id": item[0], "page_number": item[1], "block_index": item[2], "block_type": item[3], "section_name": item[4], "text": item[5], "bbox": json.loads(item[6]) if item[6] != "null" else None, "metadata": json.loads(item[7] or "{}"), "content_hash": item[8], "review_state": item[9], "review_note": item[10]} for item in blocks]}


def validate_citations(conn: Any, project_id: str, citations: list[dict[str, Any]]) -> None:
    """Fail closed unless every citation matches an accepted project block."""
    for citation in citations:
        block_id = str(citation.get("block_id", ""))
        row = conn.execute(
            """SELECT p.page_number, p.block_type, p.section_name, p.content_hash
               FROM parsed_blocks p JOIN parser_runs r ON r.parser_run_id = p.parser_run_id
               WHERE p.block_id = ? AND r.project_id = ? AND p.review_state = 'accepted'""",
            (block_id, project_id),
        ).fetchone()
        if row is None:
            raise ValueError("citation does not identify an accepted block in this project")
        if citation.get("content_hash") != row[3] or citation.get("page_number") != row[0]:
            raise ValueError("citation does not match the current parsed block")


def validate_rag_result(conn: Any, project_id: str, result: dict[str, Any]) -> None:
    """Validate answer citations and exact extractive spans before delivery."""
    citations = result.get("citations", [])
    if not isinstance(citations, list):
        raise TypeError("RAG citations must be a list")
    validate_citations(conn, project_id, citations)
    chunks_by_block = {str(chunk.get("block_id")): str(chunk.get("chunk_text", "")) for chunk in result.get("chunks", [])}
    for span in result.get("answer_spans", []):
        citation = span.get("citation", {})
        block_text = chunks_by_block.get(str(citation.get("block_id")))
        if block_text is None or str(span.get("text", "")) not in block_text:
            raise ValueError("answer span is not present in its cited retrieved block")


def project_corpus_fingerprint(conn: Any, project_id: str) -> str:
    """Hash the accepted project corpus used to make cached answers."""
    rows = conn.execute(
        """SELECT p.block_id, p.content_hash, p.review_state, r.source_hash
           FROM parsed_blocks p JOIN parser_runs r ON r.parser_run_id = p.parser_run_id
           WHERE r.project_id = ? ORDER BY p.block_id""",
        (project_id,),
    ).fetchall()
    payload = [{"block_id": row[0], "content_hash": row[1], "review_state": row[2], "source_hash": row[3]} for row in rows]
    payload.append({"serialization": "project-corpus-v1"})
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _review_target(conn: Any, parser_run_id: str, block_id: str, review_state: str, reviewed_by: str) -> tuple[dict[str, Any], Any]:
    if review_state not in REVIEW_STATES - {"pending"}:
        raise ValueError("review_state must be accepted or excluded")
    run = assert_run_access(conn, parser_run_id, reviewed_by)
    row = conn.execute("SELECT block_id, page_number, block_type, section_name, text, metadata, content_hash, review_state, review_note FROM parsed_blocks WHERE parser_run_id = ? AND block_id = ?", (parser_run_id, block_id)).fetchone()
    if row is None:
        raise ValueError("parsed block not found")
    return run, row


def _block_index_args(run: dict[str, Any], row: Any) -> tuple[Any, ...]:
    block = {"block_id": row[0], "page_number": row[1], "block_type": row[2], "section_name": row[3], "text": row[4], "metadata": json.loads(row[5] or "{}"), "content_hash": row[6]}
    return run["project_id"], run["document_id"] or run["parser_run_id"], run["parser_run_id"], [block]


def pending_block_index(conn: Any, parser_run_id: str, block_id: str, review_state: str, reviewed_by: str) -> tuple[tuple[Any, ...], str] | None:
    """(indexing arguments, current state) if this review needs the vector index."""
    run, row = _review_target(conn, parser_run_id, block_id, review_state, reviewed_by)
    if review_state != "accepted" or not run["project_id"]:
        return None
    return _block_index_args(run, row), row[7]


def review_block(
    conn: Any, parser_run_id: str, block_id: str, review_state: str, reviewed_by: str, note: str = "",
    index: Callable[..., dict[str, Any]] | None = None, seen_state: str | None = None,
) -> dict[str, Any]:
    """Accept or exclude one block.

    ``seen_state`` is the state observed before ``index`` ran elsewhere. If the
    block has been reviewed since, the newer decision stands.
    """
    run, row = _review_target(conn, parser_run_id, block_id, review_state, reviewed_by)
    vector_status = {"status": "not_indexed", "indexed_blocks": 0}
    if seen_state is not None and row[7] not in {seen_state, review_state}:
        if row[7] == "excluded":
            rag.flush_parser_block(block_id)
        superseded = {"status": "superseded", "reason": "the passage was reviewed again while it was being indexed", "indexed_blocks": 0}
        return {"parser_run_id": parser_run_id, "block_id": block_id, "review_state": row[7], "review_note": row[8], "vector_status": superseded}
    if review_state == "accepted" and run["project_id"]:
        vector_status = (index or rag.index_parser_blocks)(*_block_index_args(run, row))
        if vector_status.get("status") != "active":
            return {"parser_run_id": parser_run_id, "block_id": block_id, "review_state": "pending", "review_note": "", "vector_status": vector_status}
    elif review_state == "accepted":
        vector_status = {"status": "not_indexed", "reason": "project required for project-scoped RAG", "indexed_blocks": 0}
    else:
        rag.flush_parser_block(block_id)
    conn.execute("UPDATE parsed_blocks SET review_state = ?, review_note = ? WHERE block_id = ?", (review_state, note.strip(), block_id))
    conn.commit()
    return {"parser_run_id": parser_run_id, "block_id": block_id, "review_state": review_state, "review_note": note.strip(), "vector_status": vector_status}


def list_parser_runs(conn: Any, project_id: str, owner_id: str) -> list[dict[str, Any]]:
    if not workspace.has_project_access(conn, project_id, owner_id):
        raise ValueError("project access denied")
    rows = conn.execute(
        """SELECT r.parser_run_id, r.project_id, r.filename, r.parser_model, r.source_hash, r.retrieval_id, r.status,
                  r.block_count, r.created_by, r.created_at,
                  (SELECT count(*) FROM parsed_blocks b WHERE b.parser_run_id = r.parser_run_id AND b.review_state = 'accepted'),
                  (SELECT count(*) FROM parsed_blocks b WHERE b.parser_run_id = r.parser_run_id AND b.review_state = 'pending')
           FROM parser_runs r WHERE r.project_id = ? ORDER BY r.created_at DESC""",
        (project_id,),
    ).fetchall()
    return [{"parser_run_id": row[0], "project_id": row[1], "filename": row[2], "parser_model": row[3], "source_hash": row[4], "retrieval_id": row[5], "status": row[6], "block_count": row[7], "created_by": row[8], "created_at": row[9], "content_level": content_level(row[3]), "accepted_blocks": row[10], "pending_blocks": row[11]} for row in rows]


def assert_run_access(conn: Any, parser_run_id: str, owner_id: str) -> dict[str, Any]:
    result = get_parser_run(conn, parser_run_id)
    if result is None or result["created_by"] != owner_id and not (result["project_id"] and workspace.has_project_access(conn, result["project_id"], owner_id)):
        raise ValueError("parser run not found")
    return result


def flush_parser_run(conn: Any, parser_run_id: str) -> dict[str, Any]:
    if conn.execute("SELECT 1 FROM parser_runs WHERE parser_run_id = ?", (parser_run_id,)).fetchone() is None:
        raise ValueError("parser run not found")
    count = conn.execute("SELECT count(*) FROM parsed_blocks WHERE parser_run_id = ?", (parser_run_id,)).fetchone()[0]
    vector_count = rag.flush_parser_context(parser_run_id)
    return {"parser_run_id": parser_run_id, "preserved_parsed_blocks": count, "flushed_vector_blocks": vector_count, "claims_preserved": True}


def rebuild_parser_index(conn: Any, parser_run_id: str, owner_id: str) -> dict[str, Any]:
    run = assert_run_access(conn, parser_run_id, owner_id)
    if not run["project_id"]:
        return {"status": "not_indexed", "reason": "project required for project-scoped RAG", "indexed_blocks": 0}
    rows = conn.execute(
        """SELECT block_id, page_number, block_type, section_name, text, metadata, content_hash
           FROM parsed_blocks WHERE parser_run_id = ? AND review_state = 'accepted'
           ORDER BY page_number, block_index""",
        (parser_run_id,),
    ).fetchall()
    status = rag.index_parser_blocks(
        run["project_id"], run["document_id"] or parser_run_id, parser_run_id,
        [{"block_id": row[0], "page_number": row[1], "block_type": row[2], "section_name": row[3], "text": row[4], "metadata": json.loads(row[5] or "{}"), "content_hash": row[6]} for row in rows],
    )
    status["accepted_blocks"] = len(rows)
    return status
