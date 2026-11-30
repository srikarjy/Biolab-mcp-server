"""Thin wrapper over the Europe PMC REST API. No logging, no DB access — see retrieval_log.py."""

import hashlib
import re
import time
import xml.etree.ElementTree as ET  # serializes already-parsed elements; parsing uses SafeET
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen

import defusedxml.ElementTree as SafeET  # parses untrusted network XML; guards against entity-expansion ("billion laughs") attacks

SEARCH_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
TIMEOUT_SECONDS = 15
RETRIES = 3
RETRY_BACKOFF_SECONDS = 1.0
# Abstracts carry a little HTML. Only known tags are removed, so "p<0.05" survives.
_BLOCK_TAGS = re.compile(r"</?(?:p|br|div|ul|ol|li)\b[^<>]*>", re.IGNORECASE)
_HEADING_END = re.compile(r"\s*:?\s*</h\d>", re.IGNORECASE)
_HEADING_START = re.compile(r"<h\d\b[^<>]*>", re.IGNORECASE)
_INLINE_TAGS = re.compile(r"</?(?:i|b|u|em|strong|sup|sub|sc|span)\b[^<>]*>", re.IGNORECASE)


def _urlopen_with_retry(url: str):
    """Retry transient Europe PMC timeouts and 429/5xx service responses."""
    for attempt in range(RETRIES + 1):
        try:
            return urlopen(url, timeout=TIMEOUT_SECONDS)
        except (TimeoutError, URLError, HTTPError) as exc:
            retryable = not isinstance(exc, HTTPError) or exc.code == 429 or exc.code >= 500
            if not retryable or attempt == RETRIES:
                raise
            time.sleep(RETRY_BACKOFF_SECONDS * (attempt + 1))
    raise RuntimeError("unreachable")


@dataclass
class EuropePMCArticle:
    id: str
    source: str
    pmid: str
    doi: str
    title: str
    author_string: str
    journal_title: str
    journal_iso_abbr: str
    issn: str
    pub_year: str
    pub_type: str
    abstract_text: str
    raw_xml: str  # this article's <result> element, as returned by the search


def search(query: str, max_results: int) -> list:
    """Europe PMC search: query string -> list of <result> elements."""
    params = urlencode({
        "query": query,
        "format": "xml",
        "pageSize": max_results,
        "resultType": "core",  # "lite" omits abstracts
    })
    with _urlopen_with_retry(f"{SEARCH_URL}?{params}") as resp:
        root = SafeET.fromstring(resp.read())
    return root.findall(".//resultList/result")


def _plain_text(markup: str) -> str:
    text = _HEADING_END.sub(": ", markup)
    text = _HEADING_START.sub(" ", text)
    text = _BLOCK_TAGS.sub(" ", text)
    return " ".join(_INLINE_TAGS.sub("", text).split())


def search_and_fetch(query: str, max_results: int) -> list[EuropePMCArticle]:
    results = search(query, max_results)
    articles = []
    for result in results:
        article_id = result.findtext("id") or ""
        articles.append(EuropePMCArticle(
            id=article_id,
            source=result.findtext("source") or "",
            pmid=result.findtext("pmid") or "",
            doi=result.findtext("doi") or "",
            title=result.findtext("title") or "",
            author_string=result.findtext("authorString") or "",
            journal_title=result.findtext("journalInfo/journal/title") or "",
            journal_iso_abbr=result.findtext("journalInfo/journal/ISOAbbreviation") or "",
            issn=result.findtext("journalInfo/journal/ISSN") or "",
            pub_year=result.findtext("pubYear") or "",
            pub_type="; ".join(e.text for e in result.findall("pubTypeList/pubType") if e.text),
            abstract_text=_plain_text(result.findtext("abstractText") or ""),
            raw_xml=ET.tostring(result, encoding="unicode").strip(),
        ))
    return articles


def _parse_authors(author_string: str) -> list[dict]:
    """Author string format: "Smith J, Jones K, Brown L"."""
    if not author_string:
        return []
    authors = []
    for raw_part in author_string.split(", "):
        part = raw_part.strip()
        if not part:
            continue
        fields = part.split()
        if len(fields) >= 2:
            authors.append({"lastname": fields[0], "initials": " ".join(fields[1:])})
        else:
            authors.append({"lastname": part})
    return authors


def _parse_pub_types(pub_type: str) -> list[str]:
    """Split on ';' and ',', which Europe PMC uses as separators."""
    if not pub_type:
        return []
    result = []
    for chunk in pub_type.split(";"):
        for raw_sub in chunk.split(","):
            sub = raw_sub.strip()
            if sub:
                result.append(sub)
    return result


def paper_to_retrieval_input(article: EuropePMCArticle) -> dict:
    """Convert EuropePMCArticle to the input format expected by retrieval_log.write_retrieval."""
    external_id = article.pmid or article.doi or article.id

    snapshot = {
        "title": article.title,
        "abstract": article.abstract_text,
        "authors": _parse_authors(article.author_string),
        "journal": {
            "title": article.journal_title,
            "iso_abbreviation": article.journal_iso_abbr,
            "issn": article.issn,
            "pub_date": article.pub_year,
        },
        "publication_types": _parse_pub_types(article.pub_type),
        "doi": article.doi,
    }

    # Europe PMC has no PubMed-style pub_status field; a hash of the raw response
    # stands in, so the source_metadata shape stays consistent across sources.
    raw_hash = hashlib.sha256(article.raw_xml.encode("utf-8")).hexdigest()
    source_metadata = {
        "medline_status": article.source,
        "pub_status": raw_hash[:32],
    }

    return {
        "source": "europepmc",
        "external_id": external_id,
        "source_metadata": source_metadata,
        "raw_response": article.raw_xml,
        "snapshot": snapshot,
    }
