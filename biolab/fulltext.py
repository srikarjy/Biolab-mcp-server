"""Open-access full text from Europe PMC, preserved in the ledger and split into blocks.

Only the open-access subset has full text. Everything else stays abstract-only,
and callers must say so rather than present an abstract as the paper.
"""

from __future__ import annotations

import json
import re
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen

import defusedxml.ElementTree as SafeET
from defusedxml.common import DefusedXmlException

from biolab import retrieval_log
from biolab.http_retry import urlopen_with_retry
from biolab.models import RetrievalRecord

API_ROOT = "https://www.ebi.ac.uk/europepmc/webservices/rest"
SOURCE = "europepmc_fulltext"
PARSER_MODEL = "jats-fulltext-v1"
TIMEOUT_SECONDS = 20.0
MAX_XML_BYTES = 10 * 1024 * 1024
MAX_BLOCK_CHARS = 1200
_PMCID = re.compile(r"PMC\d{1,10}")
_PMID = re.compile(r"\d{1,10}")
_SECTION_KEYWORDS = (
    ("introduction", ("introduction", "background")),
    ("methods", ("method", "materials")),
    ("results", ("result",)),
    ("discussion", ("discussion",)),
    ("conclusion", ("conclusion",)),
)


class FullTextUnavailableError(RuntimeError):
    """The provider could not be reached, so availability is unknown."""


def _get(url: str) -> bytes | None:
    """Fetch a Europe PMC URL. None means the provider says it does not exist."""
    try:
        with urlopen_with_retry(urlopen, url, timeout=TIMEOUT_SECONDS, retries=2) as response:
            body = response.read(MAX_XML_BYTES + 1)
    except HTTPError as exc:
        if exc.code == 404:
            return None
        raise FullTextUnavailableError(f"Europe PMC returned HTTP {exc.code}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise FullTextUnavailableError(f"Europe PMC request failed: {exc}") from exc
    if len(body) > MAX_XML_BYTES:
        raise FullTextUnavailableError("full text exceeds the size limit")
    return body


def _parse_xml(payload: bytes | str) -> ET.Element | None:
    try:
        return SafeET.fromstring(payload)
    except (ET.ParseError, DefusedXmlException):
        return None


def resolve_pmcid(external_id: str) -> str | None:
    """Map a PMID (or an existing PMCID) to a PMCID. Identifiers are validated."""
    if _PMCID.fullmatch(external_id):
        return external_id
    if not _PMID.fullmatch(external_id):
        return None
    query = urlencode({"query": f"EXT_ID:{external_id} AND SRC:MED", "format": "xml", "resultType": "lite"})
    body = _get(f"{API_ROOT}/search?{query}")
    root = _parse_xml(body) if body else None
    if root is None:
        raise FullTextUnavailableError("Europe PMC lookup returned an unreadable response")
    pmcid = root.findtext(".//resultList/result/pmcid") or ""
    return pmcid if _PMCID.fullmatch(pmcid) else None


def _preserved_pmcid(raw_response: str) -> str | None:
    """The PMCID listed in a preserved Europe PMC search record, if any."""
    root = _parse_xml(raw_response) if raw_response else None
    pmcid = (root.findtext("pmcid") or "") if root is not None else ""
    return pmcid if _PMCID.fullmatch(pmcid) else None


def _text(element: ET.Element) -> str:
    return " ".join("".join(element.itertext()).split())


def _split(text: str) -> list[str]:
    """Keep paragraphs whole unless oversized, then split on sentence boundaries."""
    if len(text) <= MAX_BLOCK_CHARS:
        return [text]
    pieces: list[str] = []
    current = ""
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        if current and len(current) + len(sentence) + 1 > MAX_BLOCK_CHARS:
            pieces.append(current)
            current = ""
        current = f"{current} {sentence}".strip()
        while len(current) > MAX_BLOCK_CHARS:
            pieces.append(current[:MAX_BLOCK_CHARS])
            current = current[MAX_BLOCK_CHARS:]
    if current:
        pieces.append(current)
    return pieces


def _section_for(title: str, inherited: str) -> str:
    lowered = title.lower()
    for section, keywords in _SECTION_KEYWORDS:
        if any(keyword in lowered for keyword in keywords):
            return section
    return inherited


def jats_blocks(xml: str) -> list[dict[str, Any]]:
    """Turn JATS XML into section-labelled blocks. Empty when there is no article body."""
    root = _parse_xml(xml)
    if root is None:
        return []
    body = root.find(".//body")
    if body is None:
        return []
    found: list[tuple[str, str, str]] = []

    def walk(element: ET.Element, section: str) -> None:
        for child in element:
            if child.tag == "sec":
                walk(child, _section_for(child.findtext("title") or "", section))
            elif child.tag == "p":
                found.append((section, "paragraph", _text(child)))
            elif child.tag in {"fig", "table-wrap"}:
                caption = child.find("caption")
                if caption is not None:
                    kind = "figure_caption" if child.tag == "fig" else "table"
                    found.append((kind, "caption", _text(caption)))
            elif child.tag != "title":
                walk(child, section)

    title = root.find(".//article-title")
    if title is not None:
        found.append(("title", "heading", _text(title)))
    for paragraph in root.findall(".//front//abstract//p"):
        found.append(("abstract", "paragraph", _text(paragraph)))
    walk(body, "unknown")

    blocks: list[dict[str, Any]] = []
    for section, block_type, text in found:
        for piece in _split(text) if text else []:
            blocks.append({
                "block_id": str(uuid.uuid4()), "page_number": 0, "block_index": len(blocks),
                "block_type": block_type, "section_name": section, "text": piece,
                "bbox": None, "metadata": {},
            })
    return blocks


def preserved_full_text(conn: Any, retrieval_id: str) -> str:
    """Return the stored raw XML for a full-text ledger record."""
    row = conn.execute(
        "SELECT raw_response FROM retrievals WHERE retrieval_id = ?", (retrieval_id,)
    ).fetchone()
    return row[0] if row else ""


def download(record: RetrievalRecord) -> dict[str, Any] | None:
    """Find and fetch the open-access full text of a preserved paper.

    Touches no database, so it is safe to run in a worker thread. Returns None
    when no full text is openly available, and raises FullTextUnavailableError
    when that cannot be determined.
    """
    if record.source not in {"pubmed", "europepmc"}:
        return None
    blocks = jats_blocks(record.raw_response) if record.source == "europepmc" and record.raw_response else []
    if blocks:
        return {"pmcid": record.external_id, "xml": record.raw_response, "blocks": blocks, "preserved": True}
    listed = _preserved_pmcid(record.raw_response) if record.source == "europepmc" else None
    pmcid = listed or resolve_pmcid(record.external_id)
    if pmcid is None:
        return None
    body = _get(f"{API_ROOT}/{pmcid}/fullTextXML")
    if body is None:
        return None
    xml = body.decode("utf-8", "replace")
    blocks = jats_blocks(xml)
    return {"pmcid": pmcid, "xml": xml, "blocks": blocks, "preserved": False} if blocks else None


def preserve(conn: Any, record: RetrievalRecord, found: dict[str, Any], agent_id: str) -> dict[str, Any]:
    """Write fetched XML to the ledger, so parsed text is always traceable."""
    pmcid, xml = found["pmcid"], found["xml"]
    if found["preserved"]:
        ledger_id = record.retrieval_id
    else:
        snapshot = json.loads(record.snapshot)
        ledger_id = retrieval_log.write_retrieval(
            conn, query_text=f"full text for {record.source}:{record.external_id}",
            external_id=pmcid, agent_id=agent_id, source=SOURCE,
            source_metadata={"parent_retrieval_id": record.retrieval_id, "pmcid": pmcid},
            raw_response=xml, snapshot={"title": snapshot.get("title", ""), "pmcid": pmcid},
        ).retrieval_id
    blocks = found["blocks"]
    for block in blocks:
        block["metadata"] = {"pmcid": pmcid, "fulltext_retrieval_id": ledger_id}
    return {"pmcid": pmcid, "fulltext_retrieval_id": ledger_id, "xml": xml, "blocks": blocks}


def acquire(
    conn: Any, retrieval_id: str, agent_id: str,
    fetch: Callable[[RetrievalRecord], dict[str, Any] | None] = download,
) -> dict[str, Any] | None:
    """Return preserved, parsed full text for a paper, or None if not openly available."""
    record = retrieval_log.get_retrieval(conn, retrieval_id)
    if record is None:
        return None
    found = fetch(record)
    return preserve(conn, record, found, agent_id) if found else None


def plain_text(xml: str) -> str:
    """Readable rendering of preserved XML for download."""
    lines: list[str] = []
    section = ""
    for block in jats_blocks(xml):
        if block["section_name"] != section:
            section = block["section_name"]
            lines.append(f"\n## {section.replace('_', ' ').title()}\n")
        lines.append(block["text"] + "\n")
    return "\n".join(lines).strip() + "\n"
