"""Serve the prototype browser interface using the same API as other clients."""

PAGE = '''<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Experiment Catalog</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#eff4f8;color:#132842;font:1rem/1.55 system-ui,sans-serif}header{background:#122c45;color:#fff;padding:2rem max(1rem,calc((100% - 72rem)/2))}header p{color:#bbd3e2;margin:.3rem 0}h1,h2{margin:0;line-height:1.2}main{max-width:74rem;margin:auto;padding:1rem;display:grid;grid-template-columns:minmax(0,1fr) minmax(0,22rem);gap:1.25rem;align-items:start}.panel{background:#fff;border:1px solid #d8e2eb;border-radius:12px;padding:1.35rem}label{display:block;font-weight:600;margin-top:.8rem}input,select,textarea{display:block;width:100%;margin:.25rem 0 .65rem;padding:.65rem;border:1px solid #8399ad;border-radius:6px;background:#fff;color:inherit;font:inherit}textarea{min-height:5rem;resize:vertical}button{font:600 .9rem system-ui;padding:.65rem .9rem;color:#fff;background:#15596d;border:0;border-radius:6px;cursor:pointer}button:disabled{opacity:.55;cursor:wait}a{color:#10576a}article{border-top:1px solid #d8e2eb;padding:1rem 0;overflow-wrap:anywhere}small{display:block;color:#475e73}blockquote{margin:1rem 0;padding:.75rem 1rem;background:#eef6f8;border-radius:6px}[hidden]{display:none!important}:focus-visible{outline:3px solid #b27713;outline-offset:2px}.actions{display:flex;gap:.5rem;flex-wrap:wrap}.eyebrow{font-size:.75rem;font-weight:700;letter-spacing:.12em;text-transform:uppercase}@media(max-width:760px){main{grid-template-columns:1fr}}
</style>
<header><p class="eyebrow">Research workspace</p><h1>Experiment Catalog</h1><p>Ask a question and trace matches back to reviewed evidence.</p></header>
<main><section class="panel"><h2>Catalog chat</h2>
<form id="chat"><label>Catalog token<input id="token" type="password" autocomplete="off" required></label><label>Question <textarea id="question" maxlength="500" required placeholder="What does the latest maintenance record say?"></textarea></label><button>Ask catalog</button></form>
<p id="status" role="status"></p><div class="actions"><button id="deep" hidden>Search deeper</button><button id="cancel" hidden>Cancel deep search</button></div><div id="results"></div></section>
<aside class="panel"><h2>Workspace</h2><p><a href="docs">OpenAPI documentation</a></p><p id="session-status" role="status"></p><button id="check-access">Check access</button>
<form id="upload" hidden><h3>Publish reviewed evidence</h3><label>Collection scope<select id="scope" required></select></label><label>Source ID<input id="source" maxlength="128" pattern="[A-Za-z0-9_.\\-]+" required></label><label>Document title<input id="title" maxlength="300" required></label><label>Original file<input id="original" type="file" required></label><small>Up to 4 MiB. Only the excerpt below becomes searchable.</small><label>Locator<input id="locator" maxlength="300" required placeholder="Page 4, paragraph 2"></label><label>Reviewed excerpt<textarea id="excerpt" maxlength="4000" required></textarea></label><label><input id="approval" type="checkbox" required style="display:inline;width:auto"> Approved for storage and this scope</label><button>Publish evidence</button><p id="upload-status" role="status"></p></form></aside></main>
<script>
const $ = id => document.getElementById(id);
const form = $('chat'), status = $('status'), results = $('results');
const upload = $('upload'), sessionStatus = $('session-status'), uploadStatus = $('upload-status');
let uploadLimit = 0;
const deep = document.getElementById('deep'), cancel = document.getElementById('cancel');
let offer, active, followUp, credentialRevision = 0;
document.getElementById('token')?.addEventListener('input', () => {
  credentialRevision++;
  cancel.hidden = true;
  followUp = undefined;
  offer = undefined;
  deep.hidden = true;
  results.replaceChildren();
  status.textContent = '';
  upload.hidden = true;
  upload.reset();
  uploadStatus.textContent = '';
  sessionStatus.textContent = '';
});
async function request(path, token, method, payload) {
  const headers = {'Content-Type': 'application/json'};
  if (token) headers.Authorization = 'Bearer ' + token;
  const response = await fetch(new URL(path, document.baseURI), {method, headers, body: payload === undefined ? undefined : JSON.stringify(payload)});
  const body = await response.json();
  if (!response.ok) throw new Error(typeof body.detail === 'string' ? body.detail : `Request failed (${response.status}).`);
  return body;
}
async function checkAccess() {
  const revision = credentialRevision;
  try {
    const info = await request('api/v1/session', $('token')?.value, 'GET');
    if (revision !== credentialRevision) return;
    uploadLimit = info.max_upload_bytes;
    $('scope').replaceChildren(...info.upload_scopes.map(scope => new Option(scope, scope)));
    upload.hidden = !info.upload_scopes.length;
    sessionStatus.textContent = upload.hidden ? 'Search access' : 'Operator access';
  } catch (error) {
    if (revision === credentialRevision) { upload.hidden = true; sessionStatus.textContent = error.message; }
  }
}
$('check-access').addEventListener('click', checkAccess);
if (!$('token')) checkAccess();
upload.addEventListener('submit', async event => {
  event.preventDefault();
  const revision = credentialRevision, token = $('token')?.value;
  const button = upload.querySelector('button'), file = $('original').files[0];
  const body = {source_id: $('source').value, scope: $('scope').value, title: $('title').value,
    filename: file.name, approved: $('approval').checked,
    evidence: [{locator: $('locator').value, text: $('excerpt').value}]};
  button.disabled = true;
  try {
    if (!file.size || file.size > uploadLimit) throw new Error('Select a nonempty file up to 4 MiB.');
    uploadStatus.textContent = 'Uploading…';
    const data = new Uint8Array(await file.arrayBuffer());
    const pieces = [];
    for (let i = 0; i < data.length; i += 16384) pieces.push(String.fromCharCode(...data.subarray(i, i + 16384)));
    body.original_base64 = btoa(pieces.join(''));
    if (revision !== credentialRevision) return;
    let result = await request('api/v1/operator/uploads', token, 'POST', body);
    for (let i = 0; revision === credentialRevision; i++) {
      uploadStatus.textContent = `Source ${result.source_id}: ${result.status}.`;
      if (!result.job_id || !['queued', 'uploading'].includes(result.status) || i >= 30) break;
      await new Promise(resolve => setTimeout(resolve, 1000));
      if (revision !== credentialRevision) return;
      result = await request('api/v1/operator/uploads/' + encodeURIComponent(result.job_id), token, 'GET');
    }
  } catch (error) { if (revision === credentialRevision) uploadStatus.textContent = error.message; }
  finally { button.disabled = false; }
});
function render(citations, answer = []) {
  results.replaceChildren();
  for (const passage of answer) {
    const index = citations.findIndex(citation => citation.id === passage.evidence_id);
    if (index < 0) continue;
    const quote = document.createElement('blockquote');
    quote.textContent = passage.quote + ' ';
    const link = document.createElement('a');
    link.href = '#citation-' + (index + 1);
    link.textContent = '[' + (index + 1) + ']';
    quote.append(link);
    results.append(quote);
  }
  for (const [index, citation] of citations.entries()) {
    const article = document.createElement('article');
    article.id = 'citation-' + (index + 1);
    for (const [tag, value] of [['strong', citation.title], ['small', citation.locator], ['p', citation.excerpt]]) {
      const element = document.createElement(tag); element.textContent = value; article.append(element);
    }
    const verify = document.createElement('button');
    verify.type = 'button';
    verify.textContent = 'Verify citation';
    const note = document.createElement('small');
    verify.addEventListener('click', async () => {
      const revision = credentialRevision;
      try {
        const current = await request('api/v1/evidence/' + encodeURIComponent(citation.id), $('token')?.value, 'GET');
        if (revision === credentialRevision) note.textContent = 'Active version: ' + current.version_id.slice(0, 12);
      } catch (error) { if (revision === credentialRevision) { article.replaceChildren(); note.textContent = error.message; article.append(note); } }
    });
    article.append(verify, note);
    results.append(article);
  }
}
deep.addEventListener('click', async () => {
  if (!offer || active) return;
  const job = active = {...offer};
  const submit = form.querySelector('button');
  deep.hidden = true;
  submit.disabled = true;
  status.textContent = 'Starting deep search…';
  try {
    const started = await request('api/v1/deep-searches', job.token, 'POST', job.payload);
    job.path = 'api/v1/deep-searches/' + encodeURIComponent(started.id);
    if (job.revision !== credentialRevision) return;
    cancel.hidden = false;
    while (job.revision === credentialRevision) {
      const result = await request(job.path, job.token, 'GET');
      if (job.revision !== credentialRevision) break;
      if (!['queued', 'running'].includes(result.state)) {
        status.textContent = result.state === 'complete'
          ? (result.citations.length ? 'Deep search matches (approved sources only).' : 'Deep search found no matches in the approved sources it searched.') + (result.scope_limited ? ' Results were limited by the search budget or retrieval availability.' : '')
          : 'Deep search: ' + result.state.replaceAll('_', ' ') + '.';
        if (result.citations.length) render(result.citations);
        break;
      }
      status.textContent = 'Deep search: ' + result.state + '…';
      await new Promise(resolve => setTimeout(resolve, 750));
    }
  } catch (error) { if (job.revision === credentialRevision) status.textContent = error.message; }
  finally { active = undefined; cancel.hidden = true; submit.disabled = false; }
});
cancel.addEventListener('click', async () => {
  const job = active;
  if (!job?.path) return;
  cancel.disabled = true;
  try { await request(job.path, job.token, 'DELETE'); }
  catch (error) { if (active === job) status.textContent = error.message; }
  finally { cancel.disabled = false; }
});
form.addEventListener('submit', async (event) => {
  event.preventDefault();
  const button = form.querySelector('button');
  button.disabled = true;
  results.replaceChildren();
  offer = undefined;
  deep.hidden = true;
  const token = document.getElementById('token')?.value;
  const payload = {question: document.getElementById('question').value, follow_up_run_id: followUp};
  const revision = credentialRevision;
  followUp = undefined;
  status.textContent = 'Searching…';
  try {
    const body = await request('api/v1/chat', token, 'POST', payload);
    if (revision !== credentialRevision) return;
    status.textContent = body.message + (body.retried ? ' Search also tried related terms.' : '');
    followUp = body.follow_up_run_id || undefined;
    render(body.citations, body.answer);
    if (body.deep_search_available) {
      offer = {token, payload, revision};
      deep.hidden = false;
    }
  } catch (error) { if (revision === credentialRevision) status.textContent = error.message; }
  finally { button.disabled = false; }
});
</script></html>'''

GATEWAY_PAGE = PAGE.replace('<label>Catalog token<input id="token" type="password" autocomplete="off" required></label>', '')
