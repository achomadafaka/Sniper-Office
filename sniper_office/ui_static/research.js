'use strict';

const root = '/investor/research';
const result = document.querySelector('#research-result');
const status = document.querySelector('#research-status');
const access = document.querySelector('#research-access');
const token = document.querySelector('#research-token');
let pending;

async function load(focus = false) {
  if (pending) pending.abort();
  const request = new AbortController();
  pending = request;
  const page = new URL(location.href);
  const tab = page.searchParams.get('view');
  for (const link of document.querySelectorAll('[data-tab]')) {
    if (link.dataset.tab === (tab === 'runs' || tab === 'files' ? tab : 'list')) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
  status.textContent = 'Loading research…';
  try {
    const headers = token.value ? {'X-Office-Token': token.value} : {};
    const response = await fetch('/api' + root + page.search, {headers, signal: request.signal, cache: 'no-store'});
    if (response.status === 401) {
      result.replaceChildren();
      access.hidden = false;
      status.textContent = token.value ? 'The token did not match.' : 'Enter the Office token to open research.';
      token.value = '';
      token.focus();
      return;
    }
    if (!response.headers.get('Content-Type')?.startsWith('text/html')) throw new Error('research unavailable');
    const html = await response.text();
    if (request.signal.aborted) return;
    const fragment = new DOMParser().parseFromString(html, 'text/html');
    access.hidden = true;
    status.textContent = '';
    result.replaceChildren(...fragment.body.childNodes);
    if (focus) result.focus();
  } catch (error) {
    if (error.name !== 'AbortError') status.textContent = 'Research could not be loaded.';
  }
}

document.addEventListener('click', event => {
  const link = event.target.closest('a[href]');
  if (!link || event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  const target = new URL(link.href);
  if (target.origin !== location.origin || target.pathname !== root) return;
  event.preventDefault();
  history.pushState(null, '', target.pathname + target.search);
  load(true);
});

document.addEventListener('submit', event => {
  if (event.target === access) {
    event.preventDefault();
    load(true);
  } else if (event.target.id === 'research-filters') {
    event.preventDefault();
    const params = new URLSearchParams(new FormData(event.target));
    for (const [key, value] of [...params]) if (!value) params.delete(key);
    history.pushState(null, '', root + (params.size ? '?' + params : ''));
    load(true);
  }
});

addEventListener('popstate', () => load(true));
load();
