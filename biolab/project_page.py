"""The second page: one project's papers, questions, knowledge graph and history."""

PROJECT_PAGE_HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Biolab Project Workspace</title>
  <style>
    :root{--ink:#10212b;--muted:#61747d;--line:#d9e4e5;--paper:#f7faf8;--card:#fff;--teal:#087f78;--dark:#075e5a;--soft:#edf8f0}
    *{box-sizing:border-box}[hidden]{display:none!important}body{margin:0;background:radial-gradient(circle at 90% 0%,#dff7e7 0,transparent 30rem),var(--paper);color:var(--ink);font-family:Inter,ui-sans-serif,system-ui,sans-serif}
    .shell{width:min(1080px,calc(100% - 32px));margin:auto;padding:20px 0 96px}
    .top{display:flex;flex-wrap:wrap;gap:12px;justify-content:space-between;align-items:center;padding-bottom:16px;border-bottom:1px solid var(--line)}.brand{font-weight:800}.top-actions{display:flex;flex-wrap:wrap;gap:10px;align-items:center}.new{padding:.55rem .75rem;border:1px solid var(--teal);border-radius:9px;color:var(--dark);font-size:.76rem;font-weight:800;text-decoration:none}
    h1{margin:22px 0 4px;font-size:clamp(1.6rem,3.5vw,2.4rem);letter-spacing:-.03em;line-height:1.1}.meta{color:var(--muted);font-size:.76rem;line-height:1.5}.sub{margin:0 0 14px;color:var(--muted);font-size:.82rem;line-height:1.5}
    .tabs{display:flex;gap:4px;margin:20px 0 0;border-bottom:1px solid var(--line);overflow-x:auto}.tab{padding:.7rem 1rem;border:0;border-bottom:3px solid transparent;border-radius:0;background:none;color:var(--muted);font-size:.85rem}.tab[aria-selected=true]{border-bottom-color:var(--teal);color:var(--ink)}.count{margin-left:6px;padding:.05rem .4rem;border-radius:99px;background:var(--soft);color:var(--dark);font-size:.68rem}
    .view{padding-top:18px}.bar,.actions{display:flex;flex-wrap:wrap;gap:8px;align-items:center}.actions{margin-top:10px}.bar{margin-bottom:12px}.bar label{font-size:.85rem;font-weight:700}
    .list{display:grid;gap:10px}.item{border:1px solid var(--line);border-radius:13px;background:var(--card);font-size:.82rem;line-height:1.5;overflow-wrap:anywhere}.pad{padding:14px}
    .row{display:flex;flex-wrap:wrap;gap:12px;align-items:center;padding:14px}.row .pick{width:18px}.row .name{flex:1 1 320px;min-width:0}.name strong{display:block}.row .state{flex:0 0 auto}.row .do{display:flex;flex-wrap:wrap;gap:8px;justify-content:flex-end;flex:0 0 auto;min-width:180px}.panel{border-top:1px solid var(--line);padding:0 14px 14px}.blocks{max-height:380px;overflow:auto}
    button,summary.button{padding:.55rem .75rem;border:1px solid var(--teal);border-radius:9px;color:#fff;background:var(--teal);font:inherit;font-size:.76rem;font-weight:800;cursor:pointer}button.secondary,summary.button{color:var(--dark);background:var(--soft);border-color:#cde9d6}button:disabled{opacity:.5;cursor:default}
    details.menu{position:relative}summary.button{list-style:none}summary.button::-webkit-details-marker{display:none}details.menu>div{position:absolute;right:0;z-index:3;display:grid;gap:6px;margin-top:6px;padding:8px;border:1px solid var(--line);border-radius:11px;background:var(--card);box-shadow:0 12px 30px #174d3d26;white-space:nowrap}
    input,select{padding:.6rem;border:1px solid var(--line);border-radius:9px;font:inherit;font-size:.82rem;background:#fff}input[type=number]{width:4.5rem}.wideinput{flex:1;min-width:220px}select{max-width:260px}
    .badge{display:inline-block;padding:.15rem .5rem;border-radius:99px;background:var(--soft);color:var(--dark);font-size:.68rem;font-weight:800}.badge.warn{background:#fff3e0;color:#8a5300}.badge.off{background:#eef1f3;color:var(--muted)}
    .empty{padding:18px;border:1px dashed #bfd4cb;border-radius:12px;color:var(--muted);font-size:.82rem}.chunk{padding:10px 0;border-top:1px solid var(--line);font-size:.8rem;line-height:1.5}.chunk:first-child{border-top:0}.chunk strong{display:block}
    .answer{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:12px;align-items:start;margin-top:14px}.answer p{margin:8px 0}h2{margin:0 0 6px;font-size:1rem}h3{margin:22px 0 8px;font-size:.9rem}
    #message:not(:empty){position:fixed;left:50%;bottom:18px;transform:translateX(-50%);z-index:5;width:max-content;max-width:calc(100% - 32px);padding:11px 16px;border:1px solid var(--line);border-radius:11px;background:var(--ink);color:#fff;font-size:.82rem;box-shadow:0 12px 30px #0003}#message.error:not(:empty){background:#8b3328}.error{color:#9b4539}
    @media (max-width:720px){.answer{grid-template-columns:1fr}.row .do{justify-content:flex-start;min-width:0;flex-basis:100%}}
  </style>
</head>
<body><main class="shell">
  <nav class="top"><span class="brand">biolab</span>
    <span class="top-actions"><label class="meta" for="switcher">Project</label><select id="switcher"></select><a class="new" href="/">+ New project</a></span></nav>
  <header><h1 id="title">Loading project…</h1><div id="summary" class="meta"></div><div id="description" class="meta"></div><div id="context" class="meta"></div>
    <details id="key-box"><summary class="meta">API key (only for protected deployments)</summary><div class="actions"><input id="api-key" type="password" class="wideinput" placeholder="blb_…" autocomplete="off"><button id="use-key" type="button">Use key</button></div></details></header>

  <div class="tabs" role="tablist" aria-label="Project sections">
    <button class="tab" type="button" role="tab" data-tab="papers" id="tab-papers" aria-controls="view-papers">Papers<span id="count-papers" class="count">0</span></button>
    <button class="tab" type="button" role="tab" data-tab="ask" id="tab-ask" aria-controls="view-ask">Ask</button>
    <button class="tab" type="button" role="tab" data-tab="graph" id="tab-graph" aria-controls="view-graph">Graph<span id="count-graph" class="count">0</span></button>
    <button class="tab" type="button" role="tab" data-tab="history" id="tab-history" aria-controls="view-history">History</button>
  </div>

  <section class="view" id="view-papers" role="tabpanel" aria-labelledby="tab-papers" hidden>
    <div class="bar"><label for="parse-count">How many papers do you want to parse?</label><input id="parse-count" type="number" min="0" value="0"><span id="parse-hint" class="meta"></span><button id="parse-button" type="button" disabled>Parse</button></div>
    <div id="parse-progress" class="meta" role="status"></div>
    <p class="sub">Open-access papers are parsed in full; for others only the abstract is available. Only passages you accept can be quoted in answers.</p>
    <div id="papers" class="list"><div class="empty">Loading papers…</div></div></section>

  <section class="view" id="view-ask" role="tabpanel" aria-labelledby="tab-ask" hidden>
    <form id="query-form" class="bar"><input id="question" class="wideinput" required aria-label="Your question" placeholder="Ask a question about your ready papers…"><button id="ask-button">Ask</button></form>
    <p class="sub">Answers are quoted sentences from accepted passages, each with its source.</p>
    <div id="rag"></div><div id="notes"></div></section>

  <section class="view" id="view-graph" role="tabpanel" aria-labelledby="tab-graph" hidden>
    <h2>Knowledge graph review</h2><p class="sub">Nothing is used until you accept it. Entities and relationship types come from NCBI PubTator3, which only receives the public paper ID. A shared sentence shows where to check; it does not prove the relationship.</p>
    <div id="extract" class="list"></div>
    <h3>Waiting for review</h3><div id="graph-stats" class="meta">Loading graph status…</div><div id="graph-proposals" class="list"></div></section>

  <section class="view" id="view-history" role="tabpanel" aria-labelledby="tab-history" hidden>
    <h2>Project history</h2><p class="sub">Check that the record of selections, parsing, reviews, questions, downloads and graph decisions is unbroken.</p>
    <div class="bar"><button id="audit-button" type="button">Verify project audit</button></div><div id="audit-status" class="meta">Audit has not been verified in this session.</div><div id="audit-events" class="list"></div></section>
</main>
<div id="message" role="status"></div>
<script>
const projectId = decodeURIComponent(location.pathname.split('/').filter(Boolean).pop());
const base = '/v1/projects/' + encodeURIComponent(projectId);
const $ = id => document.getElementById(id);
const enc = encodeURIComponent;
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const TABS = ['papers', 'ask', 'graph', 'history'];
const openReviews = new Set();
let papers = [], runs = [], lastAnswer = null, messageTimer = 0, showOldProposals = false;
const OLD_EXTRACTOR = 'deterministic-graph-v1';

function storedKey() { try { return sessionStorage.getItem('biolab-api-key') || ''; } catch (e) { return ''; } }
function say(text, isError) {
  clearTimeout(messageTimer);
  $('message').textContent = text;
  $('message').className = isError ? 'error' : '';
  if (text && !isError) messageTimer = setTimeout(() => $('message').textContent = '', 6000);
}
function showTab(name) {
  const chosen = TABS.includes(name) ? name : 'papers';
  TABS.forEach(tab => { $('view-' + tab).hidden = tab !== chosen; $('tab-' + tab).setAttribute('aria-selected', String(tab === chosen)); });
  if (location.hash.slice(1) !== chosen) history.replaceState(null, '', '#' + chosen);
}
async function request(path, options = {}) {
  const headers = {...(options.headers || {})};
  const key = $('api-key').value.trim();
  if (key) headers.Authorization = 'Bearer ' + key;
  const response = await fetch(path, {...options, headers});
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    const error = body.error;
    if (response.status === 401) $('key-box').open = true;
    throw Error((error && (error.message || error)) || 'Request failed ' + response.status);
  }
  return response;
}
const api = async (path, options) => (await request(path, options)).json();
const post = (path, body) => api(path, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
async function download(path, options, fallbackName) {
  const response = await request(path, options);
  const match = /filename="([^"]+)"/.exec(response.headers.get('content-disposition') || '');
  const link = document.createElement('a');
  link.href = URL.createObjectURL(await response.blob());
  link.download = match ? match[1] : fallbackName;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  say('Downloaded ' + link.download);
}

// Some providers return titles with escaped formatting tags. Only the display changes.
const plainTitle = value => String(value ?? '').replace(/(?:<|&lt;)\/?(?:sup|sub|i|b|em|strong)\s*(?:>|&gt;)/gi, '');
const titleOf = paper => plainTitle((paper.snapshot && (paper.snapshot.title || paper.snapshot.name)) || paper.external_id);
const runsFor = id => runs.filter(run => run.retrieval_id === id);
const sum = (list, field) => list.reduce((total, run) => total + run[field], 0);
const levelOf = run => run.content_level === 'full_text' ? 'Full text' : 'Abstract only';
const unparsed = () => papers.filter(paper => !runsFor(paper.retrieval_id).length);
// One row per selected paper, plus one for any document that has no selected paper.
function rows() {
  const selected = papers.map(paper => ({key: paper.retrieval_id, paper, title: titleOf(paper), runs: runsFor(paper.retrieval_id)}));
  const known = new Set(papers.map(paper => paper.retrieval_id));
  return selected.concat(runs.filter(run => !known.has(run.retrieval_id)).map(run => ({key: run.parser_run_id, paper: null, title: plainTitle(run.filename), runs: [run]})));
}
const isReady = row => sum(row.runs, 'accepted_blocks') > 0;

function stateBadge(row) {
  if (!row.runs.length) return '<span class="badge off">Not parsed</span>';
  const pending = sum(row.runs, 'pending_blocks');
  if (isReady(row)) return '<span class="badge">Ready</span>' + (pending ? ' <span class="meta">' + pending + ' unreviewed</span>' : '');
  return pending ? '<span class="badge warn">Needs review</span>' : '<span class="badge off">All excluded</span>';
}
function paperRow(row) {
  const key = esc(row.key), paper = row.paper, full = row.runs.some(run => run.content_level === 'full_text');
  const box = paper && !row.runs.length ? '<input type="checkbox" data-pick="' + key + '" aria-label="Parse this paper">' : '';
  const facts = [paper && paper.source + ' · ' + paper.external_id, row.runs.length && (full ? 'Full text' : 'Abstract only'), row.runs.length && sum(row.runs, 'block_count') + ' passages'].filter(Boolean).join(' · ');
  const doi = paper && paper.snapshot && paper.snapshot.doi;
  let actions = '';
  if (!row.runs.length) actions = '<button type="button" data-parse="' + key + '">Parse</button>';
  else {
    actions = '<button type="button" class="' + (isReady(row) ? 'secondary' : '') + '" data-toggle="' + key + '" aria-expanded="' + openReviews.has(row.key) + '">' + (openReviews.has(row.key) ? 'Close review' : 'Review') + '</button>';
    if (!full && paper) actions += '<button type="button" class="secondary" data-retry="' + key + '">Try full text</button>';
    const files = (full ? '<button type="button" class="secondary" data-full="' + key + '" data-format="txt">Full paper (.txt)</button><button type="button" class="secondary" data-full="' + key + '" data-format="xml">Full paper (XML)</button>' : '')
      + row.runs.map(run => '<button type="button" class="secondary" data-json="' + esc(run.parser_run_id) + '">Parsed passages (JSON)' + (row.runs.length > 1 ? ' · ' + levelOf(run).toLowerCase() : '') + '</button>').join('');
    actions += '<details class="menu"><summary class="button">Download ▾</summary><div>' + files + '</div></details>';
  }
  const link = row.runs.length && !full && doi ? ' · <a href="https://doi.org/' + esc(enc(doi)) + '" target="_blank" rel="noreferrer">Publisher page</a>' : '';
  return '<article class="item" data-row="' + key + '"><div class="row"><span class="pick">' + box + '</span><div class="name"><strong>' + esc(row.title) + '</strong><span class="meta">' + esc(facts) + link + '</span></div><span class="state">' + stateBadge(row) + '</span><div class="do">' + actions + '</div></div>' + (openReviews.has(row.key) ? '<div class="panel">Loading passages…</div>' : '') + '</article>';
}
function renderPapers() {
  const all = rows();
  const boxes = [...document.querySelectorAll('[data-pick]')];
  const shownBefore = boxes.map(box => box.dataset.pick).sort().join();
  const ticked = new Set(boxes.filter(box => box.checked).map(box => box.dataset.pick));
  // Keep open review panels, and the reader's place in them, across the redraw.
  const panels = [...document.querySelectorAll('#papers [data-row] .panel')].map(panel => ({key: panel.parentElement.dataset.row, panel, places: scrollPlaces(panel)}));
  $('papers').innerHTML = all.length ? all.map(paperRow).join('') : '<div class="empty">No papers in this project yet. Use “New project” to search, select papers, and add them here.</div>';
  panels.forEach(({key, panel, places}) => {
    const fresh = document.querySelector('[data-row="' + CSS.escape(key) + '"] .panel');
    if (fresh) { fresh.replaceWith(panel); restorePlaces(panel, places); }
  });
  const waiting = unparsed().length, ready = all.filter(isReady).length;
  $('count-papers').textContent = all.length;
  $('summary').textContent = all.length + (all.length === 1 ? ' paper' : ' papers') + ' · ' + ready + ' ready to query';
  $('parse-count').max = waiting;
  // Keep the reader's own choice unless the set of unparsed papers changed.
  const now = [...document.querySelectorAll('[data-pick]')];
  if (boxes.length && now.map(box => box.dataset.pick).sort().join() === shownBefore) { now.forEach(box => box.checked = ticked.has(box.dataset.pick)); syncCount(); }
  else setPicked(waiting);
  $('parse-hint').textContent = waiting ? 'of ' + waiting + ' not yet parsed' : papers.length ? 'all papers are parsed' : '';
  if (!$('rag').innerHTML || $('rag').querySelector('[data-placeholder]')) $('rag').innerHTML = '<div class="empty" data-placeholder>' + (ready ? 'Ask a question to see an answer with its sources.' : 'No paper is ready yet. In the Papers tab, parse a paper, then accept passages in Review.') + '</div>';
  renderExtract(all);
}
const scrollPlaces = panel => [...panel.querySelectorAll('.blocks')].map(list => list.scrollTop);
const restorePlaces = (panel, places) => panel.querySelectorAll('.blocks').forEach((list, index) => list.scrollTop = places[index] || 0);
async function renderReview(key) {
  const row = rows().find(item => item.key === key);
  const target = document.querySelector('[data-row="' + CSS.escape(key) + '"] .panel');
  if (!row || !target) return;
  const details = await Promise.all(row.runs.map(run => api('/v1/parser/runs/' + enc(run.parser_run_id))));
  const places = scrollPlaces(target);
  target.innerHTML = row.runs.map((run, index) => '<div class="actions"><span class="meta">' + levelOf(run) + ' · ' + run.accepted_blocks + ' accepted · ' + run.pending_blocks + ' unreviewed</span>' + (run.pending_blocks ? '<button type="button" data-accept="' + esc(run.parser_run_id) + '">Accept all ' + run.pending_blocks + ' unreviewed</button>' : '') + '</div><div class="blocks">' +
    details[index].blocks.map(block => '<div class="chunk"><strong>' + esc(block.section_name) + ' · ' + esc(block.review_state) + '</strong>' + esc(block.text) + '<div class="actions">' + ['accepted', 'excluded'].map(state => '<button type="button" class="secondary" data-review="' + state + '" data-key="' + esc(key) + '" data-run-id="' + esc(run.parser_run_id) + '" data-block="' + esc(block.block_id) + '"' + (block.review_state === state ? ' disabled' : '') + '>' + (state === 'accepted' ? 'Accept' : 'Exclude') + '</button>').join('') + '</div></div>').join('') + '</div>').join('');
  restorePlaces(target, places);
}
function setPicked(count) {
  const boxes = [...document.querySelectorAll('[data-pick]')];
  const wanted = Math.max(0, Math.min(Math.floor(Number(count) || 0), boxes.length));
  boxes.forEach((box, index) => box.checked = index < wanted);
  syncCount();
}
function syncCount() {
  const count = document.querySelectorAll('[data-pick]:checked').length;
  $('parse-count').value = count;
  $('parse-button').disabled = !count;
  $('parse-button').textContent = count ? 'Parse ' + count + (count === 1 ? ' paper' : ' papers') : 'Parse';
}
const parseOne = id => post(base + '/retrievals/' + enc(id) + '/parse', {full_text: true});
async function parseMany(ids) {
  $('parse-button').disabled = true;
  document.querySelectorAll('[data-parse],[data-pick]').forEach(control => control.disabled = true);
  let full = 0, abstract = 0; const failed = [];
  for (let i = 0; i < ids.length; i++) {
    const paper = papers.find(p => p.retrieval_id === ids[i]);
    $('parse-progress').textContent = 'Parsing ' + (i + 1) + ' of ' + ids.length + ': ' + titleOf(paper);
    try { const run = await parseOne(ids[i]); run.content_level === 'full_text' ? full++ : abstract++; }
    catch (e) { failed.push(titleOf(paper) + ' (' + e.message + ')'); }
  }
  await refresh();
  $('parse-progress').textContent = 'Done: ' + full + ' full text, ' + abstract + ' abstract only, ' + failed.length + ' failed.' + (failed.length ? ' Failed: ' + failed.join('; ') : '');
}
const indexProblem = status => status.status === 'superseded'
  ? 'Not applied: a newer decision on this passage was saved first.'
  : 'Not accepted: the search index is unavailable (' + (status.reason || status.status) + ').';

function graphFacts(facts) {
  if (!facts || !facts.length) return '';
  return '<div class="chunk"><strong>Accepted graph relationships that mention your terms</strong>' + facts.map(f => '<div>' + esc(f.subject) + ' — ' + esc(String(f.predicate).replace(/_/g, ' ')) + ' — ' + esc(f.object) + '</div>').join('') + '</div>';
}
function sourceList(spans) {
  const offered = new Set();
  return spans.map((span, index) => {
    const run = runs.find(r => r.parser_run_id === span.citation.parser_run_id);
    const paper = run && papers.find(p => p.retrieval_id === run.retrieval_id);
    let button = '';
    if (run && run.content_level === 'full_text' && !offered.has(run.retrieval_id)) { offered.add(run.retrieval_id); button = '<div class="actions"><button type="button" class="secondary" data-full="' + esc(run.retrieval_id) + '" data-format="txt">Download full paper</button></div>'; }
    return '<div class="chunk"><strong>[' + (index + 1) + '] ' + esc(paper ? titleOf(paper) : 'Document') + '</strong><span class="meta">' + esc(span.citation.section_name) + ' · hash ' + esc(String(span.citation.content_hash).slice(0, 12)) + '</span><div>' + esc(span.text) + '</div>' + button + '</div>';
  }).join('');
}
async function ask(event) {
  event.preventDefault();
  const question = $('question').value.trim();
  lastAnswer = null;
  $('ask-button').disabled = true;
  $('rag').innerHTML = '<div class="empty">Searching accepted passages…</div>';
  try {
    const result = await post(base + '/rag/answer', {question, top_k: 8});
    if (result.status === 'disabled') { $('rag').innerHTML = '<div class="empty error">Search is not configured: ' + esc(result.reason) + '</div>'; return; }
    if (!result.grounded) { $('rag').innerHTML = '<div class="empty">' + esc(result.answer || 'No supported answer.') + '</div>'; return; }
    lastAnswer = {question, answer: result.answer, citations: result.citations};
    $('rag').innerHTML = '<div class="answer"><article class="item pad"><h2>Answer</h2>' + (result.answer_spans || []).map((span, index) => '<p>' + esc(span.text) + ' <span class="meta">[' + (index + 1) + ']</span></p>').join('') + (result.answer_spans?.length ? '' : '<p>' + esc(result.answer) + '</p>') + '<div class="actions"><button id="download-answer" type="button">Download insight</button><button id="save-note" class="secondary" type="button">Save as note</button></div>' + graphFacts(result.graph_context) + '</article><article class="item pad"><h2>Sources</h2>' + sourceList(result.answer_spans || []) + '</article></div>';
  } catch (e) { $('rag').innerHTML = '<div class="empty error">' + esc(e.message) + '</div>'; }
  finally { $('ask-button').disabled = false; }
}

async function loadNotes() {
  const notes = (await api(base + '/rag/notes')).notes || [];
  $('notes').innerHTML = notes.length ? '<h3>Saved notes</h3><div class="list">' + notes.map(note => '<article class="item pad"><strong>' + esc(note.question || 'Note') + '</strong><div>' + esc(note.note_text) + '</div></article>').join('') + '</div>' : '';
}
function renderExtract(all) {
  const ready = all.filter(isReady);
  $('extract').innerHTML = ready.length ? ready.map(row => '<article class="item"><div class="row"><div class="name"><strong>' + esc(row.title) + '</strong></div><div class="do">' + row.runs.filter(run => run.accepted_blocks).map(run => '<button type="button" class="secondary" data-extract="' + esc(run.parser_run_id) + '">Extract graph proposals' + (row.runs.length > 1 ? ' (' + levelOf(run).toLowerCase() + ')' : '') + '</button>').join('') + '</div></div></article>').join('') : '<div class="empty">Accept passages from a paper before extracting its graph.</div>';
}
async function loadGraph() {
  const [stats, pending, deferred] = await Promise.all([api(base + '/graph/stats'), api(base + '/graph/proposals?status=pending&limit=500'), api(base + '/graph/proposals?status=deferred&limit=500')]);
  const every = (pending.proposals || []).concat(deferred.proposals || []);
  const old = every.filter(x => x.extractor_version === OLD_EXTRACTOR);
  const all = showOldProposals ? every : every.filter(x => x.extractor_version !== OLD_EXTRACTOR);
  const waitingCount = stats.pending_proposals - (showOldProposals ? 0 : old.filter(x => x.status === 'pending').length);
  $('count-graph').textContent = waitingCount;
  $('graph-stats').textContent = waitingCount + ' awaiting review · ' + all.filter(x => x.status === 'deferred').length + ' deferred · accepted: ' + stats.accepted_nodes + ' entities, ' + stats.accepted_edges + ' relationships';
  const waiting = x => x.awaiting_entities || [];
  const label = x => x.proposal_type === 'edge'
    ? esc(x.subject_name) + ' — ' + esc(x.payload.predicate.replace(/_/g, ' ')) + ' — ' + esc(x.object_name) + (x.payload.confidence == null ? '' : ' <span class="badge">PubTator score ' + esc(Number(x.payload.confidence).toFixed(2)) + '</span>')
    : esc(x.payload.canonical_name) + ' <span class="badge">' + esc(x.payload.node_type.replace('_', ' ')) + '</span>' + (x.payload.external_id ? ' <span class="meta">' + esc(x.payload.namespace) + ' ' + esc(x.payload.external_id.length > 24 ? x.payload.external_id.slice(0, 24) + '…' : x.payload.external_id) + '</span>' : '');
  const card = x => '<article class="item pad"><strong>' + label(x) + '</strong>' + (x.evidence ? '<div>“' + esc(x.evidence) + '”</div>' : '') + (waiting(x).length ? '<div class="meta">Accept ' + esc(waiting(x).join(' and ')) + ' first.</div>' : '') + '<div class="actions"><button type="button" data-graph="accepted"' + (waiting(x).length ? ' disabled' : '') + ' data-proposal="' + esc(x.proposal_id) + '">Accept</button><button type="button" class="secondary" data-graph="rejected" data-proposal="' + esc(x.proposal_id) + '">Reject</button>' + (x.status === 'deferred' ? '' : '<button type="button" class="secondary" data-graph="deferred" data-proposal="' + esc(x.proposal_id) + '">Defer</button>') + '</div></article>';
  const group = (heading, keep) => { const found = all.filter(keep); return found.length ? '<h3>' + heading + ' (' + found.length + ')</h3>' + found.map(card).join('') : ''; };
  const open = type => x => x.status === 'pending' && x.proposal_type === type;
  const listed = group('Entities', open('node')) + group('Relationships', open('edge')) + group('Deferred', x => x.status === 'deferred');
  const toggle = old.length ? '<div class="actions"><span class="meta">' + old.length + ' proposals from the old text-matching extractor are ' + (showOldProposals ? 'shown' : 'hidden') + '.</span><button type="button" class="secondary" id="toggle-old">' + (showOldProposals ? 'Hide them' : 'Show them') + '</button></div>' : '';
  $('graph-proposals').innerHTML = toggle + (listed || '<div class="empty">Nothing is waiting for review.</div>');
}
async function refresh() {
  const [selected, parsed] = await Promise.all([api(base + '/retrievals'), api(base + '/parser-runs')]);
  papers = selected.retrievals || [];
  runs = parsed.parser_runs || [];
  renderPapers();
  await Promise.all([...openReviews].map(renderReview));
}
async function load() {
  try {
    const [report, context, all] = await Promise.all([api(base + '/report'), api(base + '/context'), api('/v1/projects')]);
    const project = report.project || {};
    $('title').textContent = project.name || 'Project workspace';
    $('description').textContent = project.description || '';
    $('context').textContent = [context.objective && 'Objective: ' + context.objective, context.research_question && 'Question: ' + context.research_question, context.scope && 'Scope: ' + context.scope].filter(Boolean).join(' · ');
    $('switcher').innerHTML = (all.projects || []).map(p => '<option value="' + esc(p.project_id) + '"' + (p.project_id === projectId ? ' selected' : '') + '>' + esc(p.name) + '</option>').join('');
    say('');
    await Promise.all([refresh(), loadNotes(), loadGraph()]);
  } catch (e) { $('title').textContent = 'Project unavailable'; say(e.message, true); }
}

document.addEventListener('change', event => {
  if (event.target.matches('[data-pick]')) syncCount();
  if (event.target.id === 'parse-count') setPicked(event.target.value);
  if (event.target.id === 'switcher') location.href = '/projects/' + enc(event.target.value) + location.hash;
});
document.addEventListener('click', async event => {
  document.querySelectorAll('details.menu[open]').forEach(menu => { if (!menu.contains(event.target)) menu.open = false; });
  const button = event.target.closest('button');
  if (!button || button.id === 'ask-button') return;
  const data = button.dataset;
  if (data.tab) { say(''); showTab(data.tab); return; }
  button.disabled = true;
  let keepDisabled = false;
  try {
    if (button.id === 'parse-button') { keepDisabled = true; await parseMany([...document.querySelectorAll('[data-pick]:checked')].map(box => box.dataset.pick)); }
    else if (data.parse) await parseMany([data.parse]);
    else if (button.id === 'use-key') { try { sessionStorage.setItem('biolab-api-key', $('api-key').value.trim()); } catch (e) {} await load(); }
    else if (data.toggle) { openReviews.has(data.toggle) ? openReviews.delete(data.toggle) : openReviews.add(data.toggle); await refresh(); }
    else if (data.retry) { const run = await parseOne(data.retry); await refresh(); say(run.content_level === 'full_text' ? 'Full text parsed.' : 'Open-access full text is still not available for this paper.'); }
    else if (data.json) { const menu = button.closest('details'); if (menu) menu.open = false; await download('/v1/parser/runs/' + enc(data.json) + '/download', {}, 'paper.parsed.json'); }
    else if (data.full) { const menu = button.closest('details'); if (menu) menu.open = false; await download(base + '/retrievals/' + enc(data.full) + '/fulltext?format=' + enc(data.format), {}, 'paper.' + data.format); }
    else if (data.accept) { say('Indexing passages…'); const result = await post('/v1/parser/runs/' + enc(data.accept) + '/accept', {}); await refresh(); result.accepted_blocks ? say('Accepted and indexed ' + result.accepted_blocks + ' passages.') : say(indexProblem(result.vector_status), true); keepDisabled = true; }
    else if (data.review) { const result = await post('/v1/parser/runs/' + enc(data.runId) + '/blocks/' + enc(data.block) + '/review', {review_state: data.review}); await refresh(); result.review_state === data.review ? say('Passage ' + data.review + '.') : say(indexProblem(result.vector_status || {}), true); keepDisabled = true; }
    else if (data.extract) { say('Asking PubTator3…'); const result = await post(base + '/graph/extract', {parser_run_id: data.extract, extractor: 'pubtator3'}); await loadGraph(); say('Proposed ' + result.node_proposals + ' entities and ' + result.edge_proposals + ' relationships. Hidden: ' + result.skipped_methods_only + ' found only in methods. Not proposed: ' + result.relations_without_shared_sentence + ' relationships without a shared sentence.'); }
    else if (button.id === 'toggle-old') { showOldProposals = !showOldProposals; await loadGraph(); }
    else if (data.graph) { await post(base + '/graph/proposals/' + enc(data.proposal) + '/review', {decision: data.graph, reviewer_role: 'owner'}); await loadGraph(); say('Proposal ' + data.graph + '.'); }
    else if (button.id === 'download-answer' && lastAnswer) await download(base + '/rag/answer/export', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({question: lastAnswer.question, top_k: 8})}, 'biolab-answer.md');
    else if (button.id === 'save-note' && lastAnswer) { await post(base + '/rag/notes', {question: lastAnswer.question, note_text: lastAnswer.answer, citations: lastAnswer.citations}); await loadNotes(); say('Note saved.'); }
    else if (button.id === 'audit-button') {
      const result = await api(base + '/audit');
      $('audit-status').textContent = (result.valid ? 'Valid audit chain' : 'Broken audit chain') + ' · ' + result.event_count + ' events' + (result.first_broken_event_id ? ' · first broken event: ' + result.first_broken_event_id : '');
      $('audit-status').className = result.valid ? 'meta' : 'meta error';
      $('audit-events').innerHTML = (result.events || []).slice(0, 30).map(x => '<article class="item pad"><strong>' + esc(x.event_type) + '</strong><div class="meta">' + esc(x.actor_id) + ' · ' + esc(x.created_at) + '</div></article>').join('') || '<div class="empty">No audit events recorded.</div>';
    }
  } catch (e) { say(e.message, true); }
  finally { if (!keepDisabled && button.isConnected) button.disabled = false; }
});
window.addEventListener('hashchange', () => showTab(location.hash.slice(1)));
$('query-form').addEventListener('submit', ask);
$('api-key').value = storedKey();
showTab(location.hash.slice(1));
load();
</script></body></html>"""
