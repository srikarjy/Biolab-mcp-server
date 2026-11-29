"""Project paper downloads: the preserved full text, or one cited answer."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from biolab import fulltext
from biolab.titles import plain_title


def full_paper(conn: Any, project_id: str, retrieval_id: str) -> dict[str, str] | None:
    """Preserved XML for a paper whose full text was parsed into this project."""
    row = conn.execute(
        """SELECT b.metadata FROM parser_runs r JOIN parsed_blocks b ON b.parser_run_id = r.parser_run_id
           WHERE r.project_id = ? AND r.retrieval_id = ? AND r.parser_model = ?
           ORDER BY r.created_at DESC, b.block_index LIMIT 1""",
        (project_id, retrieval_id, fulltext.PARSER_MODEL),
    ).fetchone()
    if row is None:
        return None
    metadata = json.loads(row[0] or "{}")
    ledger_id = str(metadata.get("fulltext_retrieval_id", ""))
    xml = fulltext.preserved_full_text(conn, ledger_id)
    if not xml:
        return None
    return {"pmcid": str(metadata.get("pmcid", "paper")), "fulltext_retrieval_id": ledger_id, "xml": xml}


def render_answer(conn: Any, project_id: str, question: str, result: dict[str, Any]) -> str:
    """Markdown for one grounded answer with every quoted passage traceable."""
    # Number each sentence the way the project page does, so it can be traced below.
    numbered = [f"{span.get('text', '')} [{number}]" for number, span in enumerate(result.get("answer_spans", []), start=1)]
    lines = [
        "# Biolab answer", "",
        f"**Question:** {question}", "",
        f"**Generated:** {datetime.now(UTC).isoformat()}", "",
        "## Answer", "",
        "\n\n".join(numbered) or str(result.get("answer", "")), "",
        "_Extractive answer: sentences quoted from reviewed passages. This is not scientific validation._", "",
        "## Cited passages", "",
    ]
    chunks = {str(chunk.get("block_id")): chunk for chunk in result.get("chunks", [])}
    for number, span in enumerate(result.get("answer_spans", []), start=1):
        citation = span.get("citation", {})
        paper = conn.execute(
            """SELECT x.source, x.external_id, x.retrieval_id, x.snapshot
               FROM parsed_blocks b JOIN parser_runs r ON r.parser_run_id = b.parser_run_id
               JOIN retrievals x ON x.retrieval_id = r.retrieval_id
               WHERE b.block_id = ? AND r.project_id = ?""",
            (str(citation.get("block_id", "")), project_id),
        ).fetchone()
        title = plain_title(json.loads(paper[3]).get("title", paper[1])) if paper else "Uploaded document"
        passage = chunks.get(str(citation.get("block_id")), {}).get("chunk_text", "")
        lines += [f"### [{number}] {title}", ""]
        if paper:
            lines += [f"- Source: {paper[0]}:{paper[1]}", f"- Retrieval ID: `{paper[2]}`"]
        lines += [
            f"- Section: {citation.get('section_name', 'unknown')}",
            f"- Block ID: `{citation.get('block_id', '')}`",
            f"- Content hash: `{citation.get('content_hash', '')}`", "",
            f"> {span.get('text', '')}", "",
            "Passage:", "",
            str(passage), "",
        ]
    return "\n".join(lines)
