"""Local scientist dashboard and REST API.

This surface deliberately defaults to loopback-only operation. It reuses the
same evidence and retrieval services as the CLI and MCP server.
"""

import base64
import hashlib
import json
import re
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from biolab import (
    a2a,
    audit,
    auth,
    db,
    document_parser,
    evidence,
    exports,
    fulltext,
    graph,
    hf_parser,
    inference,
    jobs,
    papers,
    pubtator,
    rag,
    ranking,
    rate_limit,
    retrieval_log,
    workspace,
    zotero,
)
from biolab.project_page import PROJECT_PAGE_HTML

MAX_ENCODED_DOCUMENT_CHARS = ((hf_parser.MAX_DOCUMENT_BYTES + 2) // 3) * 4
IDEMPOTENCY_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


async def _read_body(receive):
    """Read and replay an ASGI request body when idempotency is requested."""
    messages = []
    chunks = []
    while True:
        message = await receive()
        messages.append(message)
        if message["type"] != "http.request":
            break
        chunks.append(message.get("body", b""))
        if not message.get("more_body", False):
            break
    body = b"".join(chunks)
    replay_index = 0

    async def replay():
        nonlocal replay_index
        if replay_index < len(messages):
            message = messages[replay_index]
            replay_index += 1
            return message
        return {"type": "http.request", "body": b"", "more_body": False}

    return body, replay


def _decode_document_payload(encoded: object) -> bytes:
    if not isinstance(encoded, str) or not encoded:
        raise ValueError("content_base64 is required")
    if len(encoded) > MAX_ENCODED_DOCUMENT_CHARS:
        raise ValueError("encoded document exceeds maximum size")
    return base64.b64decode(encoded, validate=True)

OPENAPI_SCHEMA = {
    "openapi": "3.1.0",
    "info": {
        "title": "Biolab Evidence API",
        "version": "0.5.0",
        "description": "Auditable scientific retrieval, projects, monitoring, and claim provenance.",
    },
    "paths": {
        "/health": {"get": {"summary": "Health check"}},
        "/metrics": {"get": {"summary": "Local service counters and chain status"}},
        "/v1/storage": {"get": {"summary": "Report metadata and vector storage durability"}},
        "/v1/evidence/search": {"post": {"summary": "Search and preserve evidence"}},
        "/v1/rankings": {"post": {"summary": "Rank preserved retrievals with explanations"}},
        "/v1/rankings/{ranking_run_id}": {"get": {"summary": "Get a ranking run"}},
        "/v1/rankings/{ranking_run_id}/candidates/{ranking_candidate_id}/review": {"post": {"summary": "Review a ranked candidate"}},
        "/v1/inferences": {"post": {"summary": "Create citation-safe grounded insights"}},
        "/v1/inferences/{inference_run_id}": {"get": {"summary": "Get grounded insights and citations"}},
        "/v1/inferences/{inference_run_id}/flush": {"post": {"summary": "Flush disposable parser chunks"}},
        "/v1/parser/parse": {"post": {"summary": "Parse a PDF through the configured Hugging Face parser"}},
        "/v1/projects/{project_id}/parser-runs": {"get": {"summary": "List parsed documents in a project folder"}},
        "/v1/projects/{project_id}/retrievals": {"get": {"summary": "List MCP papers selected for a project"}, "post": {"summary": "Select a preserved paper for a project"}},
        "/v1/projects/{project_id}/retrievals/{retrieval_id}/fulltext": {"get": {"summary": "Download preserved open-access full text", "parameters": [{"name": "format", "in": "query", "required": False, "schema": {"type": "string", "enum": ["txt", "xml"], "default": "txt"}}]}},
        "/v1/parser/runs/{parser_run_id}/accept": {"post": {"summary": "Accept and index every unreviewed passage of a parsed paper"}},
        "/v1/projects/{project_id}/rag/answer/export": {"post": {"summary": "Download one grounded answer with its cited passages"}},
        "/v1/projects/{project_id}/audit": {"get": {"summary": "Verify and list the project audit chain"}},
        "/v1/projects/{project_id}/retrievals/{retrieval_id}/parse": {"post": {"summary": "Parse a selected MCP paper into the project", "requestBody": {"content": {"application/json": {"schema": {"type": "object", "properties": {"full_text": {"type": "boolean", "default": False}}}}}}}},
        "/v1/projects/{project_id}/rag/search": {"post": {"summary": "Search project-scoped parsed RAG chunks"}},
        "/v1/projects/{project_id}/rag/answer": {"post": {"summary": "Return an extractive answer grounded in project RAG chunks"}},
        "/v1/projects/{project_id}/rag/notes": {"get": {"summary": "List saved project RAG notes"}, "post": {"summary": "Save an important RAG note"}},
        "/v1/projects/{project_id}/context": {"get": {"summary": "Get project research context"}, "patch": {"summary": "Update project research context"}},
        "/v1/projects/{project_id}/query-history": {"get": {"summary": "List project-scoped RAG query history"}},
        "/v1/parser/runs/{parser_run_id}": {"get": {"summary": "Inspect parsed document blocks"}},
        "/v1/parser/runs/{parser_run_id}/rebuild-index": {"post": {"summary": "Rebuild project RAG vectors from accepted blocks"}},
        "/v1/parser/runs/{parser_run_id}/rebuild-index-job": {"post": {"summary": "Queue a bounded RAG index rebuild job"}},
        "/v1/jobs/{job_id}": {"get": {"summary": "Get a background job"}},
        "/v1/jobs/{job_id}/run": {"post": {"summary": "Run one queued background job attempt"}},
        "/v1/parser/runs/{parser_run_id}/blocks/{block_id}/review": {"post": {"summary": "Accept or exclude a parsed block for RAG"}},
        "/v1/parser/runs/{parser_run_id}/flush": {"post": {"summary": "Flush parsed document blocks"}},
        "/v1/parser/runs/{parser_run_id}/download": {"get": {"summary": "Download parsed document JSON"}},
        "/v1/retrievals/{retrieval_id}": {"get": {"summary": "Fetch a preserved retrieval"}},
        "/v1/verify": {"get": {"summary": "Verify the audit hash chain"}},
        "/v1/projects": {
            "get": {"summary": "List projects"},
            "post": {"summary": "Create a project"},
        },
        "/v1/projects/{project_id}/report": {"get": {"summary": "Export a project report as JSON, Markdown, or PDF"}},
        "/v1/projects/{project_id}/notebook": {"get": {"summary": "Export a cited Jupyter notebook for the project"}},
        "/v1/projects/{project_id}/imports/zotero": {"post": {"summary": "Import Zotero JSON metadata into a project"}},
        "/v1/projects/{project_id}/github-export": {"get": {"summary": "Export a GitHub-ready research artifact bundle"}},
        "/v1/projects/{project_id}/notes-export": {"get": {"summary": "Export cited Markdown notes for Notion or Obsidian"}},
        "/v1/projects/{project_id}/audit/export": {"post": {"summary": "Export the verified project audit ledger"}},
        "/v1/projects/{project_id}/graph/proposals": {"get": {"summary": "List graph proposals"}, "post": {"summary": "Create a provenance-backed graph proposal"}},
        "/v1/projects/{project_id}/graph/proposals/{proposal_id}/review": {"post": {"summary": "Review a graph proposal"}},
        "/v1/projects/{project_id}/graph/nodes/{node_id}/expand": {"get": {"summary": "Expand an accepted graph node"}},
        "/v1/projects/{project_id}/graph/entities/{entity_id}/trace": {"get": {"summary": "Trace graph provenance"}},
        "/v1/projects/{project_id}/graph/stats": {"get": {"summary": "Get graph counts and fingerprint"}},
        "/v1/projects/{project_id}/graph/extract": {"post": {"summary": "Extract cited pending graph proposals from an accepted parser run", "requestBody": {"required": True, "content": {"application/json": {"schema": {"type": "object", "required": ["parser_run_id"], "properties": {"parser_run_id": {"type": "string"}, "extractor": {"type": "string", "enum": ["deterministic", "pubtator3"], "default": "deterministic"}}}}}}}},
        "/v1/projects/{project_id}/save-reviewed": {"post": {"summary": "Save accepted ranking candidates to project evidence"}},
        "/v1/collections": {
            "get": {"summary": "List evidence collections"},
            "post": {"summary": "Create an evidence collection"},
        },
        "/v1/collections/{collection_id}": {"get": {"summary": "Get a collection"}},
        "/v1/collections/{collection_id}/items": {
            "post": {"summary": "Add or assess collection evidence"}
        },
        "/v1/watches": {
            "get": {"summary": "List evidence watches"},
            "post": {"summary": "Create an evidence watch"},
        },
        "/v1/watches/run-all": {"post": {"summary": "Run all active watches"}},
        "/v1/watches/{watch_id}/run": {"post": {"summary": "Run one evidence watch"}},
        "/v1/watches/{watch_id}/events": {"get": {"summary": "List watch events"}},
        "/v1/claims": {"post": {"summary": "Create a scientific claim"}},
        "/v1/claims/{claim_id}/evidence": {"post": {"summary": "Link evidence to a claim"}},
        "/v1/claims/{claim_id}": {"get": {"summary": "Trace a claim to evidence"}},
        "/.well-known/agent-card.json": {"get": {"summary": "A2A Agent Card"}},
        "/a2a": {"post": {"summary": "A2A JSON-RPC endpoint"}},
    },
}

DASHBOARD_HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Biolab Evidence Workspace</title>
  <style>
    :root { --ink: #10212b; --muted: #61747d; --line: #d9e4e5; --paper: #f7faf8;
      --card: #fff; --teal: #087f78; --teal-dark: #075e5a;
      color: var(--ink); background: var(--paper); font-family: Inter, ui-sans-serif, system-ui, -apple-system, sans-serif; }
    * { box-sizing: border-box; }
    body { margin: 0; min-height: 100vh; background: var(--paper); }
    .shell { width: min(880px, calc(100% - 32px)); margin: 0 auto; padding: 22px 0 190px; }
    .topbar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; padding-bottom: 16px; border-bottom: 1px solid var(--line); }
    .brand { font-weight: 800; }
    h1 { margin: 28px 0 6px; font-size: 1.7rem; letter-spacing: -.03em; }
    h2 { margin: 30px 0 4px; font-size: 1.15rem; }
    h3 { margin: 0 0 6px; font-size: .98rem; line-height: 1.4; }
    .muted { color: var(--muted); font-size: .82rem; line-height: 1.5; margin: 0; }
    input, select, button { min-height: 42px; padding: .6rem .8rem; border: 1px solid var(--line); border-radius: 10px; font: inherit; font-size: .88rem; background: #fff; color: var(--ink); }
    input:focus, select:focus { outline: 2px solid var(--teal); outline-offset: 1px; }
    button { cursor: pointer; color: #fff; background: var(--teal); border-color: var(--teal); font-weight: 700; }
    button:hover { background: var(--teal-dark); }
    button.secondary { color: var(--teal-dark); background: #edf8f0; border-color: #cde9d6; }
    button:disabled { cursor: default; opacity: .55; }
    label { display: grid; gap: 6px; font-size: .8rem; font-weight: 700; }
    .search-row { display: flex; gap: 8px; margin-top: 16px; }
    .search-row input { flex: 1; min-width: 0; }
    details { margin-top: 10px; }
    summary { cursor: pointer; color: var(--muted); font-size: .82rem; }
    .options { display: grid; grid-template-columns: 3fr 1fr; gap: 10px; margin-top: 10px; }
    .cards { display: grid; gap: 10px; margin-top: 12px; }
    .card { padding: 15px 16px; border: 1px solid var(--line); border-radius: 14px; background: var(--card); }
    .card.selected { border-color: var(--teal); box-shadow: 0 0 0 1px var(--teal); }
    .card-meta { display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 8px; color: var(--muted); font-size: .76rem; }
    .card-meta strong { color: var(--teal-dark); }
    .card-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 14px; margin-top: 8px; }
    .card-actions a { color: var(--teal-dark); font-size: .82rem; font-weight: 700; text-decoration: none; }
    .why p { margin: 6px 0; color: var(--muted); font-size: .78rem; line-height: 1.5; }
    .empty { padding: 22px; border: 1px dashed var(--line); border-radius: 14px; color: var(--muted); text-align: center; font-size: .85rem; }
    #selection-bar { position: fixed; left: 0; right: 0; bottom: 0; padding: 12px 16px; border-top: 1px solid var(--line); background: #fff; box-shadow: 0 -8px 30px #174d3d1a; }
    #selection-bar[hidden] { display: none; }
    .bar { width: min(880px, 100%); margin: 0 auto; display: grid; gap: 8px; }
    .bar-row { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
    .bar-row input { flex: 1; min-width: 180px; }
    #project-form { display: flex; flex: 1; flex-wrap: wrap; gap: 8px; margin: 0; }
    #selected-details { flex: 1; min-width: 0; margin: 0; }
    #selected-titles { max-height: 30vh; overflow-y: auto; margin: 6px 0 0; padding-left: 18px; font-size: .82rem; line-height: 1.5; }
    #bar-error:empty { display: none; }
    #bar-error { color: #9b4539; font-size: .82rem; }
    footer { margin-top: 34px; padding-top: 14px; border-top: 1px solid var(--line); }
    #audit.bad { color: #9b4539; }
    @media (max-width: 560px) { .options { grid-template-columns: 1fr; } .search-row { flex-direction: column; } }
  </style>
</head>
<body>
  <main class="shell">
    <nav class="topbar" aria-label="Workspace navigation">
      <span class="brand">biolab</span>
      <select id="open-project" aria-label="Open a project"><option value="">Open a project…</option></select>
    </nav>
    <h1>Find papers</h1>
    <p class="muted">Search, pick papers from the ranked list, then create a project from them.</p>
    <form id="search-form">
      <div class="search-row">
        <input id="query" required aria-label="Scientific question" placeholder="e.g. KRAS variants in pancreatic cancer" autocomplete="off">
        <button type="submit" id="search-button">Search</button>
      </div>
      <details>
        <summary>Search options</summary>
        <div class="options">
          <label for="sources">Sources<input id="sources" value="pubmed,europepmc,clinicaltrials,uniprot,opentargets"></label>
          <label for="max-results">Results per source<input id="max-results" type="number" min="1" max="50" value="3"></label>
        </div>
      </details>
    </form>
    <section id="results-section" hidden aria-labelledby="results-title">
      <h2 id="results-title">Ranked papers</h2>
      <p id="summary" class="muted" role="status"></p>
      <div id="ranking-results" class="cards"></div>
      <details id="all-records" hidden>
        <summary id="all-records-title">All preserved records</summary>
        <div id="records" class="cards"></div>
      </details>
    </section>
    <footer>
      <p class="muted">Ranking orders search results; it does not validate them. Read the source before relying on a paper.</p>
      <p id="audit" class="muted">Checking the audit chain…</p>
      <details id="key-box">
        <summary>API key (only for protected deployments)</summary>
        <input id="api-key" type="password" aria-label="API key" placeholder="blb_…" autocomplete="off">
      </details>
    </footer>
  </main>
  <div id="selection-bar" hidden>
    <div class="bar">
      <div class="bar-row"><details id="selected-details"><summary><strong id="selection-count" role="status"></strong> · show titles</summary><ul id="selected-titles"></ul></details>
        <button type="button" class="secondary" id="clear-selection">Clear</button></div>
      <div class="bar-row">
        <form id="project-form">
          <input id="project-name" required aria-label="New project name" placeholder="New project name">
          <button type="submit" id="create-project">Create project</button>
        </form>
        <select id="add-target" aria-label="Existing project"><option value="">or add to existing…</option></select>
        <button type="button" class="secondary" id="add-selected" disabled>Add</button>
      </div>
      <div id="bar-error" role="alert"></div>
    </div>
  </div>
  <script>
    const $ = id => document.getElementById(id);
    const selectedPapers = new Map();  // retrieval ID -> title
    const apiBase = window.location.pathname.startsWith('/api') ? '/api' : '';
    const apiFetch = async (url, options = {}) => {
      const key = $('api-key').value.trim();
      const headers = {...(options.headers || {})};
      if (key) headers.Authorization = `Bearer ${key}`;
      const response = await fetch(`${apiBase}${url}`, {...options, headers});
      if (response.status === 401) $('key-box').open = true;
      return response;
    };
    // Resolves to the JSON body, or throws the server's own error message.
    const api = async (url, body) => {
      const response = await apiFetch(url, body === undefined ? {} : {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
      const result = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(result.error?.message || result.error || `Request returned ${response.status}`);
      return result;
    };
    const plainTitle = value => String(value ?? '').replace(/(?:<|&lt;)\/?(?:sup|sub|i|b|em|strong)\s*(?:>|&gt;)/gi, '');
    const escapeHtml = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[c]));
    const selectLabel = id => selectedPapers.has(id) ? 'Selected ✓ (click to remove)' : 'Select for project';

    function paperCard(record, ranked) {
      const snap = record.snapshot || {};
      const id = record.retrieval_id;
      const title = plainTitle(snap.title || snap.name || snap.primary_accession || record.external_id);
      const pmid = ['pubmed', 'europepmc'].includes(record.source) && /^\d+$/.test(record.external_id) ? record.external_id : '';
      const trial = record.source === 'clinicaltrials' && /^NCT\d{8}$/.test(record.external_id)
        ? `https://clinicaltrials.gov/study/${record.external_id}` : '';
      const openArticle = record.source === 'europepmc' && /^PMC\d+$/.test(record.external_id)
        ? `https://europepmc.org/articles/${record.external_id}` : '';
      const link = snap.url || snap.canonical_url || trial || openArticle
        || (pmid ? `https://pubmed.ncbi.nlm.nih.gov/${pmid}/` : snap.doi ? `https://doi.org/${encodeURIComponent(snap.doi)}` : '');
      const rank = ranked ? `<strong>Rank ${ranked.rank} · ${(Number(ranked.score_total) * 100).toFixed(0)}% fit</strong>` : '';
      const list = values => values?.length ? values.map(value => escapeHtml(value.replaceAll('_', ' '))).join(', ') : 'none';
      const why = ranked ? `<details class="why"><summary>Why this rank</summary>
          <p>${list(ranked.reason_codes)}</p>
          <p>${Object.entries(ranked.score_components).map(([name, value]) => `${escapeHtml(name.replaceAll('_', ' '))} ${(Number(value) * 100).toFixed(0)}%`).join(' · ')}</p>
          <p>Matched: ${list(ranked.matched_terms)}<br>Missing: ${list(ranked.missing_facets)}</p></details>` : '';
      return `<article class="card${selectedPapers.has(id) ? ' selected' : ''}" data-card="${escapeHtml(id)}">
        <div class="card-meta">${rank}<span>${escapeHtml(record.source)} · ${escapeHtml(record.external_id)}</span></div>
        <h3>${escapeHtml(title)}</h3>
        <div class="card-actions"><button type="button" class="secondary" data-select-retrieval="${escapeHtml(id)}" aria-pressed="${selectedPapers.has(id)}">${selectLabel(id)}</button>
          ${/^https?:\/\//i.test(link) ? `<a href="${escapeHtml(link)}" target="_blank" rel="noreferrer">Open source ↗</a>` : ''}</div>
        ${why}</article>`;
    }

    function renderSelection() {
      const count = selectedPapers.size;
      $('selection-bar').hidden = !count;
      $('selection-count').textContent = `${count} paper${count === 1 ? '' : 's'} selected`;
      $('selected-titles').innerHTML = [...selectedPapers.values()].map(title => `<li>${escapeHtml(title)}</li>`).join('');
      $('add-selected').disabled = !(count && $('add-target').value);
      for (const card of document.querySelectorAll('[data-card]')) {
        const id = card.dataset.card;
        card.classList.toggle('selected', selectedPapers.has(id));
        const button = card.querySelector('[data-select-retrieval]');
        button.textContent = selectLabel(id);
        button.setAttribute('aria-pressed', selectedPapers.has(id));
      }
    }
    async function addSelectionTo(projectId) {
      for (const retrievalId of [...selectedPapers.keys()]) {
        await api(`/v1/projects/${encodeURIComponent(projectId)}/retrievals`, {retrieval_id: retrievalId});
        selectedPapers.delete(retrievalId);
      }
      window.location.href = `/projects/${encodeURIComponent(projectId)}`;
    }
    async function loadProjects() {
      try {
        const {projects} = await api('/v1/projects');
        const options = projects.map(p => `<option value="${escapeHtml(p.project_id)}">${escapeHtml(p.name)}</option>`).join('');
        for (const [id, first] of [['open-project', 'Open a project…'], ['add-target', 'or add to existing…']]) {
          const chosen = $(id).value;
          $(id).innerHTML = `<option value="">${first}</option>${options}`;
          $(id).value = chosen;
        }
      } catch (error) { $('open-project').options[0].textContent = `Projects unavailable: ${error.message}`; }
      renderSelection();
    }
    async function verify() {
      try {
        const result = await api('/v1/verify');
        $('audit').className = result.valid ? 'muted' : 'muted bad';
        $('audit').textContent = result.valid
          ? `Audit chain valid · ${result.record_count} preserved retrievals`
          : `Audit chain broken at ${result.first_broken_retrieval_id}`;
      } catch (error) { $('audit').textContent = 'Audit status unavailable'; }
    }

    $('search-form').addEventListener('submit', async event => {
      event.preventDefault();
      const query = $('query').value;
      $('search-button').disabled = true;
      $('search-button').textContent = 'Searching…';
      $('results-section').hidden = false;
      $('all-records').hidden = true;
      $('all-records').open = false;
      $('ranking-results').innerHTML = '';
      $('records').innerHTML = '';
      $('summary').textContent = 'Searching sources and preserving returned records…';
      try {
        const found = await api('/v1/evidence/search', {
          query, agent_id: 'web:local', max_results: Number($('max-results').value),
          sources: $('sources').value.split(',').map(source => source.trim()).filter(Boolean),
        });
        const records = Object.values(found.sources).flat();
        const failed = Object.entries(found.errors).map(([source, reason]) => `${source} failed: ${reason}`).join('; ');
        const note = failed ? ` ${failed}` : '';
        verify();
        if (!records.length) {
          $('summary').textContent = `No records returned.${note}`;
          return;
        }
        $('records').innerHTML = records.map(record => paperCard(record)).join('');
        $('all-records-title').textContent = `All ${records.length} preserved records`;
        $('all-records').hidden = false;
        $('summary').textContent = 'Ranking preserved results…';
        try {
          const run = await api('/v1/rankings', {question: query, retrieval_ids: records.map(record => record.retrieval_id), requested_limit: Math.min(records.length, 50), created_by: 'web:local'});
          const byId = Object.fromEntries(records.map(record => [record.retrieval_id, record]));
          $('ranking-results').innerHTML = run.candidates.map(candidate => paperCard(byId[candidate.retrieval_id], candidate)).join('');
          $('summary').textContent = `${run.candidates.length} of ${records.length} preserved records ranked with ${run.algorithm_version}.${note}`;
        } catch (error) {
          $('all-records').open = true;
          $('summary').textContent = `Ranking failed: ${error.message}. Select from the records below.${note}`;
        }
      } catch (error) {
        $('summary').textContent = `Search failed: ${error.message}`;
      } finally {
        $('search-button').disabled = false;
        $('search-button').textContent = 'Search';
      }
    });
    $('results-section').addEventListener('click', event => {
      const button = event.target.closest('[data-select-retrieval]');
      if (!button) return;
      const id = button.dataset.selectRetrieval;
      if (!selectedPapers.delete(id)) selectedPapers.set(id, button.closest('[data-card]').querySelector('h3').textContent);
      $('bar-error').textContent = '';
      renderSelection();
    });
    $('clear-selection').addEventListener('click', () => { selectedPapers.clear(); renderSelection(); });
    $('project-form').addEventListener('submit', async event => {
      event.preventDefault();
      const name = $('project-name').value.trim();
      if (!name || !selectedPapers.size) return;
      $('create-project').disabled = true;
      $('bar-error').textContent = '';
      try {
        const created = await api('/v1/projects', {name});
        await loadProjects();
        // If adding fails, "Add" retries against this project instead of creating another.
        $('add-target').value = created.project_id;
        $('project-name').value = '';
        renderSelection();
        await addSelectionTo(created.project_id);
      } catch (error) { renderSelection(); $('bar-error').textContent = error.message; }
      finally { $('create-project').disabled = false; }
    });
    $('add-target').addEventListener('change', renderSelection);
    $('add-selected').addEventListener('click', async () => {
      $('add-selected').disabled = true;
      $('bar-error').textContent = '';
      try { await addSelectionTo($('add-target').value); }
      catch (error) { renderSelection(); $('bar-error').textContent = error.message; }
    });
    $('open-project').addEventListener('change', event => {
      if (event.target.value) window.location.href = `/projects/${encodeURIComponent(event.target.value)}`;
    });
    try { $('api-key').value = sessionStorage.getItem('biolab-api-key') || ''; } catch (error) {}
    $('api-key').addEventListener('change', () => {
      try { sessionStorage.setItem('biolab-api-key', $('api-key').value.trim()); } catch (error) {}
      verify(); loadProjects();
    });
    // Going back to this page must not leave the last chosen project selected.
    window.addEventListener('pageshow', event => {
      $('open-project').value = '';
      if (event.persisted) { $('add-target').value = ''; loadProjects(); }  // redraws the selection too
    });
    verify(); loadProjects();
  </script>
</body>
</html>
"""


def _record_payload(record) -> dict:
    return {
        "retrieval_id": record.retrieval_id,
        "source": record.source,
        "external_id": record.external_id,
        "query_text": record.query_text,
        "retrieved_at": record.retrieved_at,
        "agent_id": record.agent_id,
        "source_metadata": json.loads(record.source_metadata),
        "raw_response": record.raw_response,
        "snapshot": json.loads(record.snapshot),
        "response_hash": record.response_hash,
        "prev_hash": record.prev_hash,
    }


def _hidden_project(request: Request, project_id: str) -> JSONResponse | None:
    """404 for a project the caller cannot access, so its existence is not revealed."""
    if workspace.has_project_access(request.app.state.conn, project_id, auth.request_identity(request)):
        return None
    return JSONResponse({"error": "project not found"}, status_code=404)


async def dashboard(_request: Request) -> HTMLResponse:
    return HTMLResponse(DASHBOARD_HTML)


async def project_page(request: Request) -> HTMLResponse:
    project_id = request.path_params["project_id"]
    exists = request.app.state.conn.execute("SELECT 1 FROM projects WHERE project_id = ?", (project_id,)).fetchone()
    if exists is None:
        return HTMLResponse("Project not found", status_code=404)
    return HTMLResponse(PROJECT_PAGE_HTML)


async def health(request: Request) -> JSONResponse:
    request.app.state.conn.execute("SELECT 1").fetchone()
    return JSONResponse({"status": "ok", "service": "biolab"})


async def storage(request: Request) -> JSONResponse:
    return JSONResponse({"metadata": db.storage_status(request.app.state.conn), "vectors": rag.storage_status()})


async def openapi(_request: Request) -> JSONResponse:
    return JSONResponse(OPENAPI_SCHEMA)


async def metrics(request: Request) -> JSONResponse:
    conn = request.app.state.conn
    valid, broken_id = retrieval_log.verify_chain(conn)
    tables = ("retrievals", "projects", "evidence_watches", "evidence_events", "claims", "parser_runs", "background_jobs", "audit_events")
    counts = {table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in tables}
    runtime = getattr(request.app.state, "runtime_metrics", {})
    return JSONResponse({
        "counts": counts,
        "audit_chain_valid": valid,
        "first_broken_retrieval_id": broken_id,
        "runtime": dict(runtime),
    })


async def search(request: Request) -> JSONResponse:
    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            return JSONResponse({"error": "request body must be a JSON object"}, status_code=400)
        agent_id = auth.bind_agent_id(str(payload.get("agent_id", "api:user")), request)
        result = await evidence.search_evidence_offloaded(
            request.app.state.conn,
            query=str(payload.get("query", "")),
            agent_id=agent_id,
            sources=payload.get("sources", list(evidence.SUPPORTED_SOURCES)),
            max_results=int(payload.get("max_results", 5)),
            offload=run_in_threadpool,
        )
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse(result)


async def get_retrieval(request: Request) -> JSONResponse:
    retrieval_id = request.path_params["retrieval_id"]
    record = retrieval_log.get_retrieval(request.app.state.conn, retrieval_id)
    if record is None:
        return JSONResponse({"error": "retrieval not found"}, status_code=404)
    if auth.is_authenticated(request) and record.agent_id != auth.request_identity(request):
        return JSONResponse({"error": "retrieval not found"}, status_code=404)
    return JSONResponse(_record_payload(record))


async def rankings(request: Request) -> JSONResponse:
    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            return JSONResponse({"error": "request body must be a JSON object"}, status_code=400)
        retrieval_ids = payload.get("retrieval_ids", [])
        if not isinstance(retrieval_ids, list) or not all(isinstance(item, str) for item in retrieval_ids):
            return JSONResponse({"error": "retrieval_ids must be a list of strings"}, status_code=400)
        project_id = str(payload["project_id"]) if payload.get("project_id") else None
        if project_id and not workspace.has_project_access(request.app.state.conn, project_id, auth.request_identity(request)):
            return JSONResponse({"error": "project not found"}, status_code=404)
        if auth.is_authenticated(request):
            identity = auth.request_identity(request)
            inaccessible = [item for item in retrieval_ids if (record := retrieval_log.get_retrieval(request.app.state.conn, item)) is None or record.agent_id != identity]
            if inaccessible:
                return JSONResponse({"error": "retrieval access denied"}, status_code=404)
        created_by = auth.bind_agent_id(str(payload.get("created_by", "api:ranking")), request)
        result = ranking.rank_retrievals(
            request.app.state.conn,
            str(payload.get("question", "")),
            retrieval_ids,
            created_by=created_by,
            project_id=project_id,
            requested_limit=int(payload.get("requested_limit", 5)),
            as_of=str(payload["as_of"]) if payload.get("as_of") else None,
        )
    except (AttributeError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse(result, status_code=201)


async def ranking_detail(request: Request) -> JSONResponse:
    result = ranking.get_ranking(
        request.app.state.conn, request.path_params["ranking_run_id"]
    )
    if result is None:
        return JSONResponse({"error": "ranking run not found"}, status_code=404)
    if result.get("project_id") and not workspace.has_project_access(request.app.state.conn, result["project_id"], auth.request_identity(request)):
        return JSONResponse({"error": "ranking run not found"}, status_code=404)
    return JSONResponse(result)


async def ranking_review(request: Request) -> JSONResponse:
    try:
        payload = await request.json()
        ranking_run = ranking.get_ranking(request.app.state.conn, request.path_params["ranking_run_id"])
        if ranking_run is None or (ranking_run.get("project_id") and not workspace.has_project_access(request.app.state.conn, ranking_run["project_id"], auth.request_identity(request))):
            return JSONResponse({"error": "ranking run not found"}, status_code=404)
        result = ranking.review_candidate(
            request.app.state.conn,
            request.path_params["ranking_run_id"],
            request.path_params["ranking_candidate_id"],
            review_state=str(payload.get("review_state", "")),
            reviewed_by=auth.bind_agent_id(str(payload.get("reviewed_by", "api:review")), request),
            review_note=str(payload.get("review_note", "")),
        )
    except (AttributeError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse(result)


async def inferences(request: Request) -> JSONResponse:
    try:
        payload = await request.json()
        retrieval_ids = payload.get("retrieval_ids", [])
        if not isinstance(retrieval_ids, list) or not all(isinstance(item, str) for item in retrieval_ids):
            return JSONResponse({"error": "retrieval_ids must be a list of strings"}, status_code=400)
        project_id = str(payload["project_id"]) if payload.get("project_id") else None
        if project_id and not workspace.has_project_access(request.app.state.conn, project_id, auth.request_identity(request)):
            return JSONResponse({"error": "project not found"}, status_code=404)
        if auth.is_authenticated(request):
            identity = auth.request_identity(request)
            if any((record := retrieval_log.get_retrieval(request.app.state.conn, item)) is None or record.agent_id != identity for item in retrieval_ids):
                return JSONResponse({"error": "retrieval access denied"}, status_code=404)
        result = inference.create_inference(
            request.app.state.conn,
            str(payload.get("question", "")),
            retrieval_ids,
            created_by=auth.bind_agent_id(str(payload.get("created_by", "api:inference")), request),
            project_id=project_id,
            ranking_run_id=str(payload["ranking_run_id"]) if payload.get("ranking_run_id") else None,
            max_insights=int(payload.get("max_insights", 10)),
            evidence_records=payload.get("evidence_records") if isinstance(payload.get("evidence_records"), list) else None,
        )
    except (AttributeError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse(result, status_code=201)


async def inference_detail(request: Request) -> JSONResponse:
    result = inference.get_inference(request.app.state.conn, request.path_params["inference_run_id"])
    if result is None:
        return JSONResponse({"error": "inference run not found"}, status_code=404)
    if result.get("project_id") and not workspace.has_project_access(request.app.state.conn, result["project_id"], auth.request_identity(request)):
        return JSONResponse({"error": "inference run not found"}, status_code=404)
    return JSONResponse(result)


async def inference_flush(request: Request) -> JSONResponse:
    try:
        existing = inference.get_inference(request.app.state.conn, request.path_params["inference_run_id"])
        if existing is None or (existing.get("project_id") and not workspace.has_project_access(request.app.state.conn, existing["project_id"], auth.request_identity(request))):
            return JSONResponse({"error": "inference run not found"}, status_code=404)
        result = inference.flush_parser_chunks(
            request.app.state.conn, request.path_params["inference_run_id"]
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    return JSONResponse(result)


async def parser_parse(request: Request) -> JSONResponse:
    try:
        payload = await request.json()
        if isinstance(payload, dict) and payload.get("project_id") and (hidden := _hidden_project(request, str(payload["project_id"]))):
            return hidden
        result = document_parser.create_parser_run(
            request.app.state.conn, _decode_document_payload(payload.get("content_base64", "")),
            str(payload.get("filename", "document.pdf")), auth.request_identity(request), str(payload.get("project_id")) if payload.get("project_id") else None,
        )
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except RuntimeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)
    return JSONResponse(result, status_code=201)


async def parser_detail(request: Request) -> JSONResponse:
    try:
        result = document_parser.assert_run_access(request.app.state.conn, request.path_params["parser_run_id"], auth.request_identity(request))
    except ValueError:
        return JSONResponse({"error": "parser run not found"}, status_code=404)
    return JSONResponse(result)


async def project_parser_runs(request: Request) -> JSONResponse:
    try:
        result = document_parser.list_parser_runs(request.app.state.conn, request.path_params["project_id"], auth.request_identity(request))
    except ValueError:
        return JSONResponse({"error": "project not found"}, status_code=404)
    return JSONResponse({"parser_runs": result})


async def project_retrievals(request: Request) -> JSONResponse:
    try:
        if request.method == "POST":
            payload = await request.json()
            saved = workspace.save_retrieval_to_project(request.app.state.conn, request.path_params["project_id"], str(payload.get("retrieval_id", "")), auth.request_identity(request))
            return JSONResponse(saved, status_code=201)
        result = workspace.list_project_retrievals(request.app.state.conn, request.path_params["project_id"], auth.request_identity(request))
    except ValueError as exc:
        # Another caller's paper reads the same as a missing one.
        missing_paper = str(exc) in {"retrieval not found", "retrieval access denied"}
        return JSONResponse({"error": "retrieval not found" if missing_paper else "project not found"}, status_code=404)
    return JSONResponse({"retrievals": result})


async def parse_project_retrieval(request: Request) -> JSONResponse:
    project_id = request.path_params["project_id"]
    retrieval_id = request.path_params["retrieval_id"]
    owner_id = auth.request_identity(request)
    try:
        body = await request.body()
        payload = json.loads(body) if body else {}
        if not isinstance(payload, dict):
            return JSONResponse({"error": "request body must be a JSON object"}, status_code=400)
        full_text = payload.get("full_text") is True
        options = {}
        record = document_parser.pending_download(request.app.state.conn, project_id, retrieval_id, owner_id) if full_text else None
        if record is not None:
            # Only the download leaves this thread; every database statement stays on it.
            found = await run_in_threadpool(fulltext.download, record)
            options["fetch"] = lambda _record: found
        result = document_parser.create_parser_run_from_retrieval(
            request.app.state.conn, project_id, retrieval_id, owner_id, full_text=full_text, **options
        )
        if not result["reused"]:
            audit.record(request.app.state.conn, project_id, "paper_parsed", "parser_run", result["parser_run_id"], owner_id, {"retrieval_id": retrieval_id, "block_count": result.get("block_count", 0), "content_level": result["content_level"]})
            request.app.state.conn.commit()
    except json.JSONDecodeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    except RuntimeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)
    return JSONResponse(result, status_code=200 if result["reused"] else 201)


async def parser_accept_pending(request: Request) -> JSONResponse:
    parser_run_id = request.path_params["parser_run_id"]
    owner_id = auth.request_identity(request)
    try:
        job = document_parser.pending_index(request.app.state.conn, parser_run_id, owner_id)
        options: dict = {}
        if job is not None:
            status = await run_in_threadpool(rag.index_parser_blocks, *job)
            options = {"job": job, "index": lambda *_args: status}
        result = document_parser.accept_pending_blocks(request.app.state.conn, parser_run_id, owner_id, **options)
    except ValueError:
        return JSONResponse({"error": "parser run not found"}, status_code=404)
    run = document_parser.get_parser_run(request.app.state.conn, parser_run_id)
    if run and result["accepted_blocks"]:
        audit.record(request.app.state.conn, run["project_id"], "parser_run_accepted", "parser_run", parser_run_id, owner_id, {"accepted_blocks": result["accepted_blocks"]})
        request.app.state.conn.commit()
    return JSONResponse(result)


async def project_full_paper(request: Request) -> Response:
    project_id = request.path_params["project_id"]
    retrieval_id = request.path_params["retrieval_id"]
    owner_id = auth.request_identity(request)
    format_name = request.query_params.get("format", "txt")
    if format_name not in {"txt", "xml"}:
        return JSONResponse({"error": "format must be txt or xml"}, status_code=400)
    if not workspace.has_project_access(request.app.state.conn, project_id, owner_id):
        return JSONResponse({"error": "project not found"}, status_code=404)
    paper = papers.full_paper(request.app.state.conn, project_id, retrieval_id)
    if paper is None:
        return JSONResponse({"error": "no open-access full text has been parsed for this paper"}, status_code=404)
    text = paper["xml"] if format_name == "xml" else fulltext.plain_text(paper["xml"])
    content = text.encode("utf-8")
    exports.record_export(request.app.state.conn, project_id, f"fulltext-{format_name}", content, owner_id)
    audit.record(request.app.state.conn, project_id, "full_paper_downloaded", "retrieval", retrieval_id, owner_id, {"pmcid": paper["pmcid"], "format": format_name, "fulltext_retrieval_id": paper["fulltext_retrieval_id"]})
    request.app.state.conn.commit()
    media_type = "application/xml" if format_name == "xml" else "text/plain; charset=utf-8"
    return Response(content, media_type=media_type, headers={"Content-Disposition": f'attachment; filename="{paper["pmcid"]}.{format_name}"'})


async def project_rag_search(request: Request) -> JSONResponse:
    project_id = request.path_params["project_id"]
    if not workspace.has_project_access(request.app.state.conn, project_id, auth.request_identity(request)):
        return JSONResponse({"error": "project not found"}, status_code=404)
    try:
        payload = await request.json()
        question, top_k = _question_input(payload)
        sections = payload.get("sections")
        if sections is not None and (not isinstance(sections, list) or not all(isinstance(section, str) for section in sections)):
            return JSONResponse({"error": "sections must be a list of strings"}, status_code=400)
        corpus_fingerprint = document_parser.project_corpus_fingerprint(request.app.state.conn, project_id)
        context_fingerprint = workspace.project_context_fingerprint(request.app.state.conn, project_id) + ":" + graph.accepted_fingerprint(request.app.state.conn, project_id, owner_id=auth.request_identity(request))
        question_key = rag.query_key(question, top_k, sections, "search", corpus_fingerprint, context_fingerprint=context_fingerprint)
        cached = request.app.state.conn.execute("SELECT result_json FROM rag_query_cache WHERE project_id = ? AND question_key = ?", (project_id, question_key)).fetchone()
        if cached:
            result = json.loads(cached[0])
            result["cached"] = True
        else:
            result = rag.search_parser_context(project_id, question, top_k, sections)
            result["graph_context"] = graph.query_context(request.app.state.conn, project_id, question, owner_id=auth.request_identity(request), limit=top_k)
            result["cached"] = False
            if result.get("status") == "active":
                request.app.state.conn.execute("INSERT OR REPLACE INTO rag_query_cache (project_id, question_key, question, result_json, created_at, embedding_model) VALUES (?, ?, ?, ?, datetime('now'), ?)", (project_id, question_key, question, json.dumps(result), result.get("embedding_model", rag.embedding_client.model_name()),))
        audit.record(request.app.state.conn, project_id, "rag_queried", "project", project_id, auth.request_identity(request), {"question": question, "status": result.get("status", ""), "cached": bool(cached), "graph_edge_ids": [item.get("edge_id") for item in result.get("graph_context", [])]})
        workspace.record_query(request.app.state.conn, project_id, question, "search", bool(cached), result.get("status", ""), auth.request_identity(request))
        request.app.state.conn.commit()
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except RuntimeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)
    return JSONResponse(result)


def _question_input(payload: object) -> tuple[str, int]:
    """Read the question and result count, rejecting wrong types in plain words."""
    if not isinstance(payload, dict):
        raise TypeError("request body must be a JSON object")
    question = payload.get("question", "")
    if not isinstance(question, str):
        raise TypeError("question must be a string")
    top_k = payload.get("top_k", 8)
    if isinstance(top_k, str) and top_k.strip().isdecimal():
        top_k = int(top_k)
    if not isinstance(top_k, int) or isinstance(top_k, bool):
        raise TypeError("top_k must be a whole number")
    return question.strip(), top_k


def _answer_question(conn, project_id: str, owner_id: str, payload: dict, *, log_question: bool = True) -> dict:
    """Answer from reviewed blocks, cache it and, unless told otherwise, log the question."""
    question, top_k = _question_input(payload)
    sections = payload.get("sections")
    if sections is not None and (not isinstance(sections, list) or not all(isinstance(section, str) for section in sections)):
        raise ValueError("sections must be a list of strings")
    corpus_fingerprint = document_parser.project_corpus_fingerprint(conn, project_id)
    context_fingerprint = workspace.project_context_fingerprint(conn, project_id) + ":" + graph.accepted_fingerprint(conn, project_id, owner_id=owner_id)
    question_key = rag.query_key(question, top_k, sections, "answer", corpus_fingerprint, context_fingerprint=context_fingerprint)
    cached = conn.execute("SELECT result_json FROM rag_query_cache WHERE project_id = ? AND question_key = ?", (project_id, question_key)).fetchone()
    if cached:
        result = json.loads(cached[0])
        try:
            document_parser.validate_rag_result(conn, project_id, result)
        except ValueError:
            conn.execute("DELETE FROM rag_query_cache WHERE project_id = ? AND question_key = ?", (project_id, question_key))
            cached = None
    if not cached:
        result = rag.answer_parser_context(project_id, question, top_k, sections)
        result["graph_context"] = graph.query_context(conn, project_id, question, owner_id=owner_id, limit=top_k)
        document_parser.validate_rag_result(conn, project_id, result)
        result["cached"] = False
        if result.get("status") == "active":
            conn.execute("INSERT OR REPLACE INTO rag_query_cache (project_id, question_key, question, result_json, created_at, embedding_model) VALUES (?, ?, ?, ?, datetime('now'), ?)", (project_id, question_key, question, json.dumps(result), rag.embedding_client.model_name()))
    else:
        result["cached"] = True
    if log_question:
        audit.record(conn, project_id, "rag_answered", "project", project_id, owner_id, {"question": question, "grounded": result.get("grounded", False), "cached": bool(cached), "graph_edge_ids": [item.get("edge_id") for item in result.get("graph_context", [])]})
        workspace.record_query(conn, project_id, question, "answer", bool(cached), result.get("status", ""), owner_id)
    conn.commit()
    return result


async def project_rag_answer(request: Request) -> JSONResponse:
    project_id = request.path_params["project_id"]
    owner_id = auth.request_identity(request)
    if not workspace.has_project_access(request.app.state.conn, project_id, owner_id):
        return JSONResponse({"error": "project not found"}, status_code=404)
    try:
        result = _answer_question(request.app.state.conn, project_id, owner_id, await request.json())
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except RuntimeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)
    return JSONResponse(result)


async def project_rag_answer_export(request: Request) -> Response:
    project_id = request.path_params["project_id"]
    owner_id = auth.request_identity(request)
    if not workspace.has_project_access(request.app.state.conn, project_id, owner_id):
        return JSONResponse({"error": "project not found"}, status_code=404)
    try:
        payload = await request.json()
        result = _answer_question(request.app.state.conn, project_id, owner_id, payload, log_question=False)
        if not result.get("grounded"):
            return JSONResponse({"error": "there is no grounded answer to download for this question"}, status_code=409)
        content = papers.render_answer(request.app.state.conn, project_id, str(payload.get("question", "")).strip(), result).encode("utf-8")
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except RuntimeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)
    exports.record_export(request.app.state.conn, project_id, "answer-markdown", content, owner_id)
    audit.record(request.app.state.conn, project_id, "answer_downloaded", "project", project_id, owner_id, {
        "question": str(payload.get("question", "")).strip(), "size_bytes": len(content), "cached": result["cached"],
        "block_ids": [citation.get("block_id") for citation in result.get("citations", [])],
        "graph_edge_ids": [item.get("edge_id") for item in result.get("graph_context", [])],
    })
    request.app.state.conn.commit()
    return Response(content, media_type="text/markdown; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="biolab-answer.md"'})


async def project_rag_notes(request: Request) -> JSONResponse:
    project_id = request.path_params["project_id"]
    owner_id = auth.request_identity(request)
    try:
        if request.method == "GET":
            return JSONResponse({"notes": workspace.list_project_notes(request.app.state.conn, project_id, owner_id)})
        payload = await request.json()
        citations = payload.get("citations", []) if isinstance(payload.get("citations", []), list) else []
        document_parser.validate_citations(request.app.state.conn, project_id, citations)
        note = workspace.save_project_note(request.app.state.conn, project_id, str(payload.get("question", "")), str(payload.get("note_text", "")), citations, owner_id)
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse(note, status_code=201)


async def parser_download(request: Request) -> Response:
    try:
        result = document_parser.assert_run_access(request.app.state.conn, request.path_params["parser_run_id"], auth.request_identity(request))
    except ValueError:
        return JSONResponse({"error": "parser run not found"}, status_code=404)
    if result.get("project_id"):
        audit.record(
            request.app.state.conn,
            result["project_id"],
            "parser_downloaded",
            "parser_run",
            request.path_params["parser_run_id"],
            auth.request_identity(request),
            {"filename": result.get("filename", "")},
        )
        request.app.state.conn.commit()
    payload = json.dumps(result, indent=2, sort_keys=True).encode("utf-8")
    filename = result["filename"].rsplit(".", 1)[0] + ".parsed.json"
    return Response(payload, media_type="application/json", headers={"Content-Disposition": f'attachment; filename="{filename}"'})


async def parser_block_review(request: Request) -> JSONResponse:
    try:
        payload = await request.json()
        target = (request.path_params["parser_run_id"], request.path_params["block_id"], str(payload.get("review_state", "")), auth.request_identity(request))
        options: dict = {}
        job = document_parser.pending_block_index(request.app.state.conn, *target)
        if job is not None:
            status = await run_in_threadpool(rag.index_parser_blocks, *job[0])
            options = {"index": lambda *_args: status, "seen_state": job[1]}
        result = document_parser.review_block(request.app.state.conn, *target, str(payload.get("note", "")), **options)
        run = document_parser.get_parser_run(request.app.state.conn, request.path_params["parser_run_id"])
        if run and run.get("project_id"):
            audit.record(request.app.state.conn, run["project_id"], "parser_block_reviewed", "parsed_block", request.path_params["block_id"], auth.request_identity(request), {"review_state": result.get("review_state", "")})
            request.app.state.conn.commit()
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400 if "review_state" in str(exc) else 404)
    except rag.VectorStoreUnavailable as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)
    return JSONResponse(result)


async def parser_flush(request: Request) -> JSONResponse:
    try:
        result = document_parser.flush_parser_run(request.app.state.conn, document_parser.assert_run_access(request.app.state.conn, request.path_params["parser_run_id"], auth.request_identity(request))["parser_run_id"])
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    return JSONResponse(result)


async def parser_rebuild_index(request: Request) -> JSONResponse:
    try:
        result = document_parser.rebuild_parser_index(
            request.app.state.conn, request.path_params["parser_run_id"], auth.request_identity(request)
        )
        run = document_parser.get_parser_run(request.app.state.conn, request.path_params["parser_run_id"])
        if run and run.get("project_id"):
            audit.record(request.app.state.conn, run["project_id"], "rag_index_rebuilt", "parser_run", request.path_params["parser_run_id"], auth.request_identity(request), {"indexed_blocks": result.get("indexed_blocks", 0)})
            request.app.state.conn.commit()
    except ValueError:
        return JSONResponse({"error": "parser run not found"}, status_code=404)
    except RuntimeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)
    return JSONResponse(result)


async def parser_rebuild_index_job(request: Request) -> JSONResponse:
    owner_id = auth.request_identity(request)
    try:
        run = document_parser.assert_run_access(request.app.state.conn, request.path_params["parser_run_id"], owner_id)
        if not run.get("project_id"):
            return JSONResponse({"error": "project required for project-scoped RAG"}, status_code=422)
        payload = await request.json() if request.method == "POST" else {}
        job = jobs.enqueue(
            request.app.state.conn, project_id=run["project_id"], kind="parser_index_rebuild",
            payload={"parser_run_id": request.path_params["parser_run_id"]}, created_by=owner_id,
            idempotency_key=str(payload.get("idempotency_key")) if payload.get("idempotency_key") else None,
        )
    except ValueError:
        return JSONResponse({"error": "parser run not found"}, status_code=404)
    except (TypeError, json.JSONDecodeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse(job, status_code=202)


async def job_detail(request: Request) -> JSONResponse:
    try:
        result = jobs.get(request.app.state.conn, request.path_params["job_id"], auth.request_identity(request))
    except ValueError:
        result = None
    return JSONResponse(result or {"error": "job not found"}, status_code=200 if result else 404)


async def job_run(request: Request) -> JSONResponse:
    try:
        result = jobs.run_once(request.app.state.conn, request.path_params["job_id"], auth.request_identity(request))
    except ValueError as exc:
        message = str(exc)
        return JSONResponse({"error": message}, status_code=409 if "already" in message else 404)
    return JSONResponse(result)


async def verify(request: Request) -> JSONResponse:
    valid, broken_id = retrieval_log.verify_chain(request.app.state.conn)
    count = request.app.state.conn.execute("SELECT count(*) FROM retrievals").fetchone()[0]
    return JSONResponse(
        {"valid": valid, "record_count": count, "first_broken_retrieval_id": broken_id},
        status_code=200 if valid else 409,
    )


async def project_audit(request: Request) -> JSONResponse:
    project_id = request.path_params["project_id"]
    owner_id = auth.request_identity(request)
    if not workspace.has_project_access(request.app.state.conn, project_id, owner_id):
        return JSONResponse({"error": "project not found"}, status_code=404)
    valid, broken_id = audit.verify_project(request.app.state.conn, project_id)
    events = audit.list_events(request.app.state.conn, project_id)
    return JSONResponse({"project_id": project_id, "valid": valid, "event_count": len(events), "first_broken_event_id": broken_id, "events": events}, status_code=200 if valid else 409)


async def project_audit_export(request: Request) -> Response:
    project_id = request.path_params["project_id"]
    owner_id = auth.request_identity(request)
    if not workspace.has_project_access(request.app.state.conn, project_id, owner_id):
        return JSONResponse({"error": "project not found"}, status_code=404)
    valid, broken_id = audit.verify_project(request.app.state.conn, project_id)
    if not valid:
        return JSONResponse(
            {"project_id": project_id, "valid": False, "first_broken_event_id": broken_id},
            status_code=409,
        )
    event = audit.record(
        request.app.state.conn,
        project_id,
        "audit_exported",
        "project",
        project_id,
        owner_id,
        {"format": "json"},
    )
    request.app.state.conn.commit()
    valid, broken_id = audit.verify_project(request.app.state.conn, project_id)
    payload = json.dumps(
        {
            "project_id": project_id,
            "valid": valid,
            "event_count": len(audit.list_events(request.app.state.conn, project_id)),
            "first_broken_event_id": broken_id,
            "export_event_id": event["event_id"],
            "events": audit.list_events(request.app.state.conn, project_id),
        },
        indent=2,
        sort_keys=True,
    ).encode("utf-8")
    return Response(
        payload,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{project_id}.audit.json"'},
    )


async def project_graph_proposals(request: Request) -> JSONResponse:
    project_id = request.path_params["project_id"]
    owner_id = auth.request_identity(request)
    try:
        if request.method == "GET":
            return JSONResponse({"proposals": graph.list_proposals(
                request.app.state.conn, project_id, owner_id=owner_id,
                status=request.query_params.get("status"),
                limit=int(request.query_params.get("limit", "100")),
            )})
        payload = await request.json()
        provenance = payload.get("provenance")
        if payload.get("proposal_type", "node") == "edge":
            proposal = graph.create_edge_proposal(
                request.app.state.conn, project_id,
                str(payload.get("subject_node_id", "")), str(payload.get("predicate", "")),
                str(payload.get("object_node_id", "")), owner_id=owner_id,
                properties=payload.get("properties") or {}, confidence=payload.get("confidence"),
                extraction_run_id=payload.get("extraction_run_id"), provenance=provenance,
                created_by=owner_id,
            )
        else:
            proposal = graph.create_node_proposal(
                request.app.state.conn, project_id, str(payload.get("node_type", "")),
                str(payload.get("canonical_name", "")), owner_id=owner_id,
                namespace=str(payload.get("namespace", "")), external_id=str(payload.get("external_id", "")),
                properties=payload.get("properties") or {}, extraction_run_id=payload.get("extraction_run_id"),
                provenance=provenance, created_by=owner_id,
            )
        return JSONResponse(proposal, status_code=201)
    except (AttributeError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


async def project_graph_review(request: Request) -> JSONResponse:
    if not graph.proposal_in_project(request.app.state.conn, request.path_params["proposal_id"], request.path_params["project_id"]):
        return JSONResponse({"error": "graph proposal not found"}, status_code=404)
    try:
        payload = await request.json()
        result = graph.review_proposal(
            request.app.state.conn, request.path_params["proposal_id"],
            owner_id=auth.request_identity(request), decision=str(payload.get("decision", "")),
            reviewer_role=str(payload.get("reviewer_role", "owner")),
            reason=str(payload.get("reason", "")), edited_value=payload.get("edited_value") or {},
        )
    except (AttributeError, TypeError, ValueError, json.JSONDecodeError) as exc:
        status = 404 if "not found" in str(exc) else 400
        return JSONResponse({"error": str(exc)}, status_code=status)
    return JSONResponse(result)


async def project_graph_expand(request: Request) -> JSONResponse:
    try:
        result = graph.expand_node(
            request.app.state.conn, request.path_params["project_id"], request.path_params["node_id"],
            owner_id=auth.request_identity(request), limit=int(request.query_params.get("limit", "50")),
        )
    except (AttributeError, TypeError, ValueError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    return JSONResponse(result)


async def project_graph_trace(request: Request) -> JSONResponse:
    try:
        result = graph.trace_entity(
            request.app.state.conn, request.path_params["project_id"], request.path_params["entity_id"],
            owner_id=auth.request_identity(request),
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    return JSONResponse({"provenance": result})


async def project_graph_stats(request: Request) -> JSONResponse:
    try:
        result = graph.stats(request.app.state.conn, request.path_params["project_id"], owner_id=auth.request_identity(request))
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    return JSONResponse(result)


def _extract_graph(conn, project_id: str, owner_id: str, payload: dict, fetched: dict | None = None) -> dict:
    """Run the chosen extractor on a parser run that belongs to this project."""
    extractors = {"deterministic": graph.extract_parser_run, "pubtator3": pubtator.extract_parser_run}
    extract = extractors.get(str(payload.get("extractor", "deterministic")))
    if extract is None:
        raise ValueError("extractor must be deterministic or pubtator3")
    parser_run_id = str(payload.get("parser_run_id", ""))
    run = conn.execute("SELECT project_id FROM parser_runs WHERE parser_run_id = ?", (parser_run_id,)).fetchone()
    if run is None or run[0] != project_id:
        raise ValueError("parser run not found")
    options = {"fetched": fetched} if fetched is not None else {}
    return extract(conn, parser_run_id, owner_id=owner_id, **options)


async def project_graph_extract(request: Request) -> JSONResponse:
    project_id = request.path_params["project_id"]
    owner_id = auth.request_identity(request)
    try:
        payload = await request.json()
        conn = request.app.state.conn
        fetched = None
        parser_run_id = str(payload.get("parser_run_id", ""))
        run = conn.execute("SELECT project_id FROM parser_runs WHERE parser_run_id = ?", (parser_run_id,)).fetchone()
        if payload.get("extractor") == "pubtator3" and run is not None and run[0] == project_id:
            urls = pubtator.pending_requests(conn, parser_run_id, owner_id)
            fetched = await run_in_threadpool(pubtator.download, urls)
        result = _extract_graph(conn, project_id, owner_id, payload, fetched)
    except (AttributeError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except RuntimeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)
    return JSONResponse(result, status_code=201)


async def project_context(request: Request) -> JSONResponse:
    project_id = request.path_params["project_id"]
    owner_id = auth.request_identity(request)
    try:
        if request.method == "GET":
            context = workspace.get_project_context(request.app.state.conn, project_id, owner_id)
            if context is None:
                return JSONResponse({"error": "project not found"}, status_code=404)
            return JSONResponse(context)
        payload = await request.json()
        context = workspace.update_project_context(request.app.state.conn, project_id, owner_id, str(payload.get("objective", "")), str(payload.get("research_question", "")), str(payload.get("scope", "")))
        return JSONResponse(context)
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


async def project_query_history(request: Request) -> JSONResponse:
    try:
        history = workspace.list_query_history(request.app.state.conn, request.path_params["project_id"], auth.request_identity(request))
    except ValueError:
        return JSONResponse({"error": "project not found"}, status_code=404)
    return JSONResponse({"queries": history})


async def projects(request: Request) -> JSONResponse:
    owner_id = auth.bind_agent_id("anonymous", request)
    if request.method == "GET":
        return JSONResponse({"projects": workspace.list_projects(request.app.state.conn, owner_id)})
    try:
        payload = await request.json()
        project = workspace.create_project(
            request.app.state.conn, str(payload.get("name", "")), str(payload.get("description", "")), owner_id,
            str(payload.get("objective", "")), str(payload.get("research_question", "")), str(payload.get("scope", ""))
        )
    except (AttributeError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse(project, status_code=201)


async def project_report(request: Request):
    report = workspace.get_project_report(
        request.app.state.conn, request.path_params["project_id"], auth.bind_agent_id("anonymous", request)
    )
    if report is None:
        return JSONResponse({"error": "project not found"}, status_code=404)
    format_name = request.query_params.get("format", "json").lower()
    if format_name == "markdown":
        markdown = workspace.render_project_markdown(report)
        exports.record_export(request.app.state.conn, request.path_params["project_id"], format_name, markdown.encode(), auth.bind_agent_id("api:export", request))
        return PlainTextResponse(markdown, media_type="text/markdown", headers={"Content-Disposition": "attachment; filename=biolab-report.md"})
    if format_name == "pdf":
        content = exports.markdown_to_pdf(workspace.render_project_markdown(report))
        exports.record_export(request.app.state.conn, request.path_params["project_id"], format_name, content, auth.bind_agent_id("api:export", request))
        return Response(content, media_type="application/pdf", headers={"Content-Disposition": "attachment; filename=biolab-report.pdf"})
    return JSONResponse(report)


async def project_notebook(request: Request) -> Response:
    project_id = request.path_params["project_id"]
    owner_id = auth.bind_agent_id("anonymous", request)
    report = workspace.get_project_report(request.app.state.conn, project_id, owner_id)
    if report is None:
        return JSONResponse({"error": "project not found"}, status_code=404)
    try:
        query_history = workspace.list_query_history(request.app.state.conn, project_id, owner_id)
        notes = workspace.list_project_notes(request.app.state.conn, project_id, owner_id)
    except ValueError:
        return JSONResponse({"error": "project not found"}, status_code=404)
    valid, broken_id = audit.verify_project(request.app.state.conn, project_id)
    audit_status = {"valid": valid, "event_count": len(audit.list_events(request.app.state.conn, project_id)), "first_broken_event_id": broken_id}
    content = exports.project_notebook(report, query_history, notes, audit_status)
    exports.record_export(request.app.state.conn, project_id, "ipynb", content, auth.bind_agent_id("api:notebook", request))
    audit.record(request.app.state.conn, project_id, "notebook_exported", "project", project_id, owner_id, {"format": "ipynb", "size_bytes": len(content)})
    request.app.state.conn.commit()
    return Response(content, media_type="application/x-ipynb+json", headers={"Content-Disposition": f'attachment; filename="{project_id}.ipynb"'})


async def project_zotero_import(request: Request) -> JSONResponse:
    project_id = request.path_params["project_id"]
    owner_id = auth.request_identity(request)
    try:
        payload = await request.json()
        items = payload.get("items") if isinstance(payload, dict) else None
        result = zotero.import_items(request.app.state.conn, project_id, items if isinstance(items, list) else [], owner_id)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    audit.record(request.app.state.conn, project_id, "zotero_imported", "project", project_id, owner_id, {"imported_count": result["imported_count"], "duplicate_count": result["duplicate_count"], "metadata_only": True})
    request.app.state.conn.commit()
    return JSONResponse(result, status_code=201)


async def project_github_export(request: Request) -> Response:
    project_id = request.path_params["project_id"]
    owner_id = auth.bind_agent_id("anonymous", request)
    report = workspace.get_project_report(request.app.state.conn, project_id, owner_id)
    if report is None:
        return JSONResponse({"error": "project not found"}, status_code=404)
    query_history = workspace.list_query_history(request.app.state.conn, project_id, owner_id)
    notes = workspace.list_project_notes(request.app.state.conn, project_id, owner_id)
    valid, broken_id = audit.verify_project(request.app.state.conn, project_id)
    audit_status = {"valid": valid, "event_count": len(audit.list_events(request.app.state.conn, project_id)), "first_broken_event_id": broken_id}
    notebook = exports.project_notebook(report, query_history, notes, audit_status)
    audit_json = json.dumps({"project_id": project_id, **audit_status, "events": audit.list_events(request.app.state.conn, project_id)}, indent=2, sort_keys=True).encode()
    files = {
        "README.md": f"# {report['project'].get('name', 'Biolab project')}\n\nGenerated by Biolab. This bundle contains provenance-preserving research artifacts; it is not a scientific validation certificate.\n".encode(),
        "biolab-project.json": json.dumps(report, indent=2, sort_keys=True).encode(),
        "project-notebook.ipynb": notebook,
        "audit.json": audit_json,
        "query-history.json": json.dumps(query_history, indent=2, sort_keys=True).encode(),
        "notes.json": json.dumps(notes, indent=2, sort_keys=True).encode(),
    }
    content = exports.github_bundle(files)
    exports.record_export(request.app.state.conn, project_id, "github-bundle", content, auth.bind_agent_id("api:github-export", request))
    audit.record(request.app.state.conn, project_id, "github_bundle_exported", "project", project_id, owner_id, {"format": "zip", "size_bytes": len(content), "file_count": len(files)})
    request.app.state.conn.commit()
    return Response(content, media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="{project_id}-research-bundle.zip"'})


async def project_notes_export(request: Request) -> Response:
    project_id = request.path_params["project_id"]
    owner_id = auth.bind_agent_id("anonymous", request)
    report = workspace.get_project_report(request.app.state.conn, project_id, owner_id)
    if report is None:
        return JSONResponse({"error": "project not found"}, status_code=404)
    target = request.query_params.get("target", "obsidian")
    query_history = workspace.list_query_history(request.app.state.conn, project_id, owner_id)
    notes = workspace.list_project_notes(request.app.state.conn, project_id, owner_id)
    valid, broken_id = audit.verify_project(request.app.state.conn, project_id)
    audit_status = {"valid": valid, "event_count": len(audit.list_events(request.app.state.conn, project_id)), "first_broken_event_id": broken_id}
    try:
        content = exports.cited_notes_markdown(report, notes, query_history, audit_status, target)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    exports.record_export(request.app.state.conn, project_id, f"{target}-notes", content, auth.bind_agent_id("api:notes-export", request))
    audit.record(request.app.state.conn, project_id, "cited_notes_exported", "project", project_id, owner_id, {"target": target, "format": "markdown", "size_bytes": len(content)})
    request.app.state.conn.commit()
    return Response(content, media_type="text/markdown", headers={"Content-Disposition": f'attachment; filename="{project_id}-{target}-notes.md"'})


async def save_reviewed_project_evidence(request: Request) -> JSONResponse:
    try:
        payload = await request.json()
        candidate_ids = payload.get("candidate_ids", [])
        if not isinstance(candidate_ids, list) or not all(isinstance(item, str) for item in candidate_ids):
            return JSONResponse({"error": "candidate_ids must be a list of strings"}, status_code=400)
        result = workspace.save_reviewed_candidates(
            request.app.state.conn, request.path_params["project_id"],
            str(payload.get("ranking_run_id", "")), candidate_ids,
            auth.bind_agent_id("anonymous", request), str(payload.get("override_note", "")),
        )
    except (AttributeError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse(result, status_code=201)


async def collections(request: Request) -> JSONResponse:
    if request.method == "GET":
        project_id = request.query_params.get("project_id")
        if project_id and not workspace.has_project_access(request.app.state.conn, project_id, auth.request_identity(request)):
            return JSONResponse({"error": "project not found"}, status_code=404)
        return JSONResponse({
            "collections": workspace.list_collections(
                request.app.state.conn, project_id, auth.request_identity(request)
            )
        })
    try:
        payload = await request.json()
        collection = workspace.create_collection(
            request.app.state.conn,
            str(payload.get("project_id", "")),
            str(payload.get("name", "")),
            str(payload.get("description", "")),
            auth.request_identity(request),
        )
    except (AttributeError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse(collection, status_code=201)


async def collection_detail(request: Request) -> JSONResponse:
    collection = workspace.get_collection(
        request.app.state.conn, request.path_params["collection_id"], auth.request_identity(request)
    )
    if collection is None:
        return JSONResponse({"error": "collection not found"}, status_code=404)
    return JSONResponse(collection)


async def collection_items(request: Request) -> JSONResponse:
    try:
        payload = await request.json()
        collection = workspace.get_collection(request.app.state.conn, request.path_params["collection_id"], auth.request_identity(request))
        if collection is None:
            return JSONResponse({"error": "collection not found"}, status_code=404)
        item = workspace.add_collection_item(
            request.app.state.conn,
            request.path_params["collection_id"],
            str(payload.get("retrieval_id", "")),
            str(payload.get("note", "")),
            str(payload.get("relevance", "unreviewed")),
            auth.request_identity(request),
        )
    except (AttributeError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse(item, status_code=201)


async def watches(request: Request) -> JSONResponse:
    if request.method == "GET":
        project_id = request.query_params.get("project_id")
        if project_id and not workspace.has_project_access(request.app.state.conn, project_id, auth.request_identity(request)):
            return JSONResponse({"error": "project not found"}, status_code=404)
        return JSONResponse({
            "watches": workspace.list_watches(
                request.app.state.conn, project_id, auth.request_identity(request)
            )
        })
    try:
        payload = await request.json()
        agent_id = auth.bind_agent_id(str(payload.get("agent_id", "api:watch")), request)
        if not workspace.has_project_access(request.app.state.conn, str(payload.get("project_id", "")), auth.request_identity(request)):
            return JSONResponse({"error": "project not found"}, status_code=404)
        watch = workspace.create_watch(
            request.app.state.conn,
            str(payload.get("project_id", "")),
            str(payload.get("source", "")),
            str(payload.get("query", "")),
            agent_id,
            int(payload.get("max_results", 10)),
        )
    except (AttributeError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse(watch, status_code=201)


async def run_all_watches(request: Request) -> JSONResponse:
    owner_id = auth.request_identity(request) if auth.is_authenticated(request) else None
    result = workspace.run_active_watches(request.app.state.conn, owner_id) if owner_id is not None else workspace.run_active_watches(request.app.state.conn)
    return JSONResponse(result, status_code=200 if not result["errors"] else 207)


async def run_watch(request: Request) -> JSONResponse:
    try:
        result = workspace.run_watch(request.app.state.conn, request.path_params["watch_id"], auth.request_identity(request))
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    return JSONResponse(result)


async def watch_events(request: Request) -> JSONResponse:
    events = workspace.list_watch_events(request.app.state.conn, request.path_params["watch_id"], auth.request_identity(request))
    return JSONResponse({"events": events})


async def claims(request: Request) -> JSONResponse:
    try:
        payload = await request.json()
        if not workspace.has_project_access(request.app.state.conn, str(payload.get("project_id", "")), auth.request_identity(request)):
            return JSONResponse({"error": "project not found"}, status_code=404)
        claim = workspace.create_claim(
            request.app.state.conn,
            str(payload.get("project_id", "")),
            str(payload.get("claim", "")), auth.request_identity(request),
        )
    except (AttributeError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse(claim, status_code=201)


async def claim_evidence(request: Request) -> JSONResponse:
    try:
        payload = await request.json()
        claim = workspace.trace_claim(request.app.state.conn, request.path_params["claim_id"])
        if claim is None or not workspace.has_project_access(request.app.state.conn, claim["project_id"], auth.request_identity(request)):
            return JSONResponse({"error": "claim not found"}, status_code=404)
        link = workspace.link_claim_evidence(
            request.app.state.conn,
            request.path_params["claim_id"],
            str(payload.get("retrieval_id", "")),
            str(payload.get("stance", "")),
            str(payload.get("assessment", "unreviewed")),
            str(payload.get("note", "")), auth.request_identity(request),
        )
    except (AttributeError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse(link, status_code=201)


async def claim_trace(request: Request) -> JSONResponse:
    result = workspace.trace_claim(request.app.state.conn, request.path_params["claim_id"])
    if result is None:
        return JSONResponse({"error": "claim not found"}, status_code=404)
    if not workspace.has_project_access(request.app.state.conn, result["project_id"], auth.request_identity(request)):
        return JSONResponse({"error": "claim not found"}, status_code=404)
    return JSONResponse(result)


class RestApiKeyAuthMiddleware:
    """Resolve API-key identity and optionally require it for every REST request."""

    def __init__(self, app, require_auth: bool = False):
        self.app = app
        self.require_auth = require_auth
        self.limiter = rate_limit.SlidingWindowRateLimiter.from_env()

    @staticmethod
    def _record_runtime(scope, status: int) -> None:
        metrics = getattr(scope["app"].state, "runtime_metrics", None)
        if metrics is None:
            metrics = {"requests_total": 0, "responses_2xx": 0, "responses_4xx": 0, "responses_5xx": 0, "rate_limit_rejections": 0}
            scope["app"].state.runtime_metrics = metrics
        metrics["requests_total"] += 1
        bucket = "responses_2xx" if status < 300 else "responses_4xx" if status < 500 else "responses_5xx"
        metrics[bucket] += 1
        if status == 429:
            metrics["rate_limit_rejections"] += 1

    async def __call__(self, scope, receive, send):  # noqa: PLR0911, PLR0915 - auth and idempotency are one ASGI boundary
        response: Response
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        request_id = uuid.uuid4().hex
        scope["biolab_request_id"] = request_id

        async def send_with_request_id(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(raw=message.setdefault("headers", []))
                headers.append("x-request-id", request_id)
                RestApiKeyAuthMiddleware._record_runtime(scope, message["status"])
                decision = scope.get("biolab_rate_limit")
                if decision is not None and decision.limit:
                    headers.append("x-ratelimit-limit", str(decision.limit))
                    headers.append("x-ratelimit-remaining", str(decision.remaining))
                    if not decision.allowed:
                        headers.append("retry-after", str(decision.retry_after))
            await send(message)

        public_page = scope.get("method") == "GET" and re.fullmatch(r"/projects/[^/]+", path)
        if path in {"/", "/health", "/openapi.json", "/.well-known/agent-card.json"} or public_page:
            await self.app(scope, receive, send_with_request_id)
            return

        headers = dict(scope.get("headers") or [])
        auth_header = headers.get(b"authorization", b"").decode("latin-1")
        identity = "anonymous"
        if auth_header.startswith("Bearer "):
            raw_key = auth_header.removeprefix("Bearer ").strip()
            identity = auth.verify_api_key(scope["app"].state.conn, raw_key) or ""
            if not identity:
                response = JSONResponse(
                    {"error": {"code": "invalid_api_key", "message": "invalid or revoked API key"}, "request_id": request_id},
                    status_code=401,
                )
                await response(scope, receive, send_with_request_id)
                return
        elif self.require_auth:
            response = JSONResponse(
                {"error": {"code": "authentication_required", "message": "API key required"}, "request_id": request_id},
                status_code=401,
            )
            await response(scope, receive, send_with_request_id)
            return

        scope["biolab_identity"] = identity
        decision = self.limiter.check(identity)
        scope["biolab_rate_limit"] = decision
        if not decision.allowed:
            response = JSONResponse(
                {"error": {"code": "rate_limit_exceeded", "message": "request quota exceeded", "retry_after_seconds": decision.retry_after}, "request_id": request_id},
                status_code=429,
            )
            await response(scope, receive, send_with_request_id)
            return
        idempotency_key = headers.get(b"idempotency-key", b"").decode("latin-1").strip()
        replay_receive = receive
        request_body = b""
        request_hash = ""
        captured_status = None
        captured_headers = []
        captured_body = bytearray()
        if scope.get("method", "GET").upper() in IDEMPOTENCY_METHODS and idempotency_key:
            if len(idempotency_key) > 200:
                response = JSONResponse(
                    {"error": {"code": "invalid_idempotency_key", "message": "Idempotency-Key is too long"}, "request_id": request_id},
                    status_code=400,
                )
                await response(scope, receive, send_with_request_id)
                return
            request_body, replay_receive = await _read_body(receive)
            request_hash = hashlib.sha256(request_body).hexdigest()
            existing = scope["app"].state.conn.execute(
                "SELECT method, path, request_hash, status_code, response_headers, response_body "
                "FROM idempotency_keys WHERE actor_id = ? AND idempotency_key = ?",
                (identity, idempotency_key),
            ).fetchone()
            if existing:
                if existing[0] != scope["method"] or existing[1] != scope.get("path", "") or existing[2] != request_hash:
                    response = JSONResponse(
                        {"error": {"code": "idempotency_conflict", "message": "Idempotency-Key was reused with a different request"}, "request_id": request_id},
                        status_code=409,
                    )
                    await response(scope, replay_receive, send_with_request_id)
                    return
                response_headers = json.loads(existing[4])
                response = Response(existing[5], status_code=existing[3], headers=dict(response_headers))
                await response(scope, replay_receive, send_with_request_id)
                return

        async def send_capture(message):
            nonlocal captured_status, captured_headers
            if message["type"] == "http.response.start":
                captured_status = message["status"]
                captured_headers = [
                    [name.decode("latin-1"), value.decode("latin-1")]
                    for name, value in message.get("headers", [])
                    if name.lower() != b"x-request-id"
                ]
            elif message["type"] == "http.response.body":
                captured_body.extend(message.get("body", b""))
            await send_with_request_id(message)

        token = auth.current_identity.set(identity)
        try:
            await self.app(scope, replay_receive, send_capture)
            # Server errors are not preserved, so a retry with the same key runs again.
            if idempotency_key and request_hash and captured_status is not None and captured_status < 500:
                scope["app"].state.conn.execute(
                    "INSERT OR IGNORE INTO idempotency_keys "
                    "(actor_id, idempotency_key, method, path, request_hash, status_code, response_headers, response_body, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        identity,
                        idempotency_key,
                        scope["method"],
                        scope.get("path", ""),
                        request_hash,
                        captured_status,
                        json.dumps(captured_headers),
                        bytes(captured_body),
                        datetime.now(UTC).isoformat(),
                    ),
                )
                scope["app"].state.conn.commit()
        finally:
            auth.current_identity.reset(token)


def _project_scoped(route: Route) -> Route:
    """Apply the project access check to every route under one project."""
    if not route.path.startswith("/v1/projects/{project_id}"):
        return route
    handler = route.endpoint

    async def endpoint(request: Request) -> Response:
        return _hidden_project(request, request.path_params["project_id"]) or await handler(request)

    return Route(route.path, endpoint, methods=sorted(route.methods or {"GET"}), name=route.name)


def api_routes() -> list[Route]:
    """Return dashboard and REST routes for standalone or MCP-hosted use."""
    routes = [
        *a2a.a2a_routes(),
        Route("/", dashboard),
        Route("/projects/{project_id}", project_page),
        Route("/health", health),
        Route("/v1/storage", storage),
        Route("/openapi.json", openapi),
        Route("/metrics", metrics),
        Route("/v1/evidence/search", search, methods=["POST"]),
        Route("/v1/rankings", rankings, methods=["POST"]),
        Route("/v1/rankings/{ranking_run_id}", ranking_detail),
        Route("/v1/rankings/{ranking_run_id}/candidates/{ranking_candidate_id}/review", ranking_review, methods=["POST"]),
        Route("/v1/inferences", inferences, methods=["POST"]),
        Route("/v1/inferences/{inference_run_id}", inference_detail),
        Route("/v1/inferences/{inference_run_id}/flush", inference_flush, methods=["POST"]),
        Route("/v1/parser/parse", parser_parse, methods=["POST"]),
        Route("/v1/projects/{project_id}/parser-runs", project_parser_runs),
        Route("/v1/projects/{project_id}/retrievals", project_retrievals, methods=["GET", "POST"]),
        Route("/v1/projects/{project_id}/retrievals/{retrieval_id}/parse", parse_project_retrieval, methods=["POST"]),
        Route("/v1/projects/{project_id}/rag/search", project_rag_search, methods=["POST"]),
        Route("/v1/projects/{project_id}/rag/answer", project_rag_answer, methods=["POST"]),
        Route("/v1/projects/{project_id}/rag/answer/export", project_rag_answer_export, methods=["POST"]),
        Route("/v1/projects/{project_id}/retrievals/{retrieval_id}/fulltext", project_full_paper),
        Route("/v1/parser/runs/{parser_run_id}/accept", parser_accept_pending, methods=["POST"]),
        Route("/v1/projects/{project_id}/rag/notes", project_rag_notes, methods=["GET", "POST"]),
        Route("/v1/parser/runs/{parser_run_id}", parser_detail),
        Route("/v1/parser/runs/{parser_run_id}/blocks/{block_id}/review", parser_block_review, methods=["POST"]),
        Route("/v1/parser/runs/{parser_run_id}/flush", parser_flush, methods=["POST"]),
        Route("/v1/parser/runs/{parser_run_id}/rebuild-index", parser_rebuild_index, methods=["POST"]),
        Route("/v1/parser/runs/{parser_run_id}/rebuild-index-job", parser_rebuild_index_job, methods=["POST"]),
        Route("/v1/jobs/{job_id}", job_detail),
        Route("/v1/jobs/{job_id}/run", job_run, methods=["POST"]),
        Route("/v1/parser/runs/{parser_run_id}/download", parser_download),
        Route("/v1/retrievals/{retrieval_id}", get_retrieval),
        Route("/v1/verify", verify),
        Route("/v1/projects", projects, methods=["GET", "POST"]),
        Route("/v1/projects/{project_id}/report", project_report),
        Route("/v1/projects/{project_id}/notebook", project_notebook),
        Route("/v1/projects/{project_id}/imports/zotero", project_zotero_import, methods=["POST"]),
        Route("/v1/projects/{project_id}/github-export", project_github_export),
        Route("/v1/projects/{project_id}/notes-export", project_notes_export),
        Route("/v1/projects/{project_id}/audit", project_audit),
        Route("/v1/projects/{project_id}/audit/export", project_audit_export, methods=["POST"]),
        Route("/v1/projects/{project_id}/graph/proposals", project_graph_proposals, methods=["GET", "POST"]),
        Route("/v1/projects/{project_id}/graph/proposals/{proposal_id}/review", project_graph_review, methods=["POST"]),
        Route("/v1/projects/{project_id}/graph/nodes/{node_id}/expand", project_graph_expand),
        Route("/v1/projects/{project_id}/graph/entities/{entity_id}/trace", project_graph_trace),
        Route("/v1/projects/{project_id}/graph/stats", project_graph_stats),
        Route("/v1/projects/{project_id}/graph/extract", project_graph_extract, methods=["POST"]),
        Route("/v1/projects/{project_id}/context", project_context, methods=["GET", "PATCH"]),
        Route("/v1/projects/{project_id}/query-history", project_query_history),
        Route("/v1/projects/{project_id}/save-reviewed", save_reviewed_project_evidence, methods=["POST"]),
        Route("/v1/collections", collections, methods=["GET", "POST"]),
        Route("/v1/collections/{collection_id}", collection_detail),
        Route("/v1/collections/{collection_id}/items", collection_items, methods=["POST"]),
        Route("/v1/watches", watches, methods=["GET", "POST"]),
        Route("/v1/watches/run-all", run_all_watches, methods=["POST"]),
        Route("/v1/watches/{watch_id}/run", run_watch, methods=["POST"]),
        Route("/v1/watches/{watch_id}/events", watch_events),
        Route("/v1/claims", claims, methods=["POST"]),
        Route("/v1/claims/{claim_id}/evidence", claim_evidence, methods=["POST"]),
        Route("/v1/claims/{claim_id}", claim_trace),
    ]
    return [_project_scoped(route) for route in routes]


def create_app(db_path: str | Path = "biolab.db", require_auth: bool = True) -> Starlette:
    """Create an isolated dashboard/API application for one audit database."""

    @asynccontextmanager
    async def lifespan(app: Starlette):
        app.state.conn = db.connect(str(db_path))
        app.state.a2a_tasks = a2a.A2ATaskStore()
        try:
            yield
        finally:
            app.state.conn.close()

    app = Starlette(
        routes=api_routes(),
        lifespan=lifespan,
    )
    app.add_middleware(RestApiKeyAuthMiddleware, require_auth=require_auth)
    return app
