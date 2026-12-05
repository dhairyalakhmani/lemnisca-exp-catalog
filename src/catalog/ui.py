"""Serve the prototype browser interface using the same API as other clients."""

PAGE = '''<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Experiment Catalog</title>
<style>body{font:1rem system-ui;max-width:48rem;margin:3rem auto;padding:0 1rem}label{display:block;margin:1rem 0}input{display:block;width:95%;padding:.5rem}button{padding:.45rem .8rem}article{border-top:1px solid #888;padding:1rem 0}small{display:block}</style>
<h1>Experiment Catalog</h1><p>Ask a question or search approved source excerpts.</p>
<form><label>Catalog token<input id="token" type="password" autocomplete="off" required></label><label>Question<input id="question" maxlength="500" required></label><button>Find evidence</button></form>
<p id="status" role="status"></p><button id="deep" hidden>Search deeper</button><button id="cancel" hidden>Cancel deep search</button><div id="results"></div><p><a href="docs">API documentation</a></p>
<script>
const form = document.querySelector('form'), status = document.getElementById('status'), results = document.getElementById('results');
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
});
async function request(path, token, method, payload) {
  const headers = {'Content-Type': 'application/json'};
  if (token) headers.Authorization = 'Bearer ' + token;
  const response = await fetch(new URL(path, document.baseURI), {method, headers, body: payload === undefined ? undefined : JSON.stringify(payload)});
  if (!response.ok) throw new Error(response.status === 429 ? 'Deep search is busy; try again later.' : 'Deep search request failed.');
  return response.json();
}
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
