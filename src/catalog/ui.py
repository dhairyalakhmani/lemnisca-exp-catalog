"""Serve the prototype browser interface using the same API as other clients."""

PAGE = '''<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Experiment Catalog</title>
<style>body{font:1rem system-ui;max-width:48rem;margin:3rem auto;padding:0 1rem}label{display:block;margin:1rem 0}input{display:block;width:95%;padding:.5rem}button{padding:.45rem .8rem}article{border-top:1px solid #888;padding:1rem 0}small{display:block}</style>
<h1>Experiment Catalog</h1><p>Search approved source excerpts. This preview does not generate answers.</p>
<form><label>Catalog token<input id="token" type="password" autocomplete="off" required></label><label>Question<input id="question" maxlength="500" required></label><button>Find evidence</button></form>
<p id="status" role="status"></p><div id="results"></div><p><a href="docs">API documentation</a></p>
<script>
const form = document.querySelector('form'), status = document.getElementById('status'), results = document.getElementById('results');
form.addEventListener('submit', async (event) => {
  event.preventDefault();
  const button = form.querySelector('button');
  button.disabled = true;
  results.replaceChildren();
  status.textContent = 'Searching…';
  try {
    const response = await fetch(new URL('api/v1/chat', document.baseURI), {method: 'POST', headers: {'Content-Type': 'application/json', Authorization: 'Bearer ' + document.getElementById('token').value}, body: JSON.stringify({question: document.getElementById('question').value})});
    if (!response.ok) throw new Error(response.status === 401 ? 'Check your catalog token.' : 'Search failed.');
    const body = await response.json();
    status.textContent = body.message;
    for (const citation of body.citations) {
      const article = document.createElement('article');
      for (const [tag, value] of [['strong', citation.title], ['small', citation.locator], ['p', citation.excerpt]]) {
        const element = document.createElement(tag); element.textContent = value; article.append(element);
      }
      results.append(article);
    }
  } catch (error) { status.textContent = error.message; }
  finally { button.disabled = false; }
});
</script></html>'''
