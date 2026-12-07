(() => {
  const searchInput = document.getElementById('search-input');
  const searchBtn = document.getElementById('search-btn');
  const resultsContainer = document.getElementById('results-container');
  const loadingEl = document.getElementById('loading');
  const errorEl = document.getElementById('error');
  const chatCtaBtn = document.getElementById('help-chat-cta');

  const BACKEND_URL = (["3000", "5173", "8001", "8002", "8080"].includes(window.location.port) || window.location.protocol === 'file:')
    ? `${window.location.protocol === 'https:' ? 'https:' : 'http:'}//${window.location.hostname || 'localhost'}:8000`
    : window.location.origin;

  function portalSlugParam() {
    const m = window.location.pathname.match(/^\/portal\/([^/]+)/);
    return m ? `tenant_slug=${encodeURIComponent(m[1])}` : '';
  }

  function renderDynamicArticles(items) {
    if (!resultsContainer || !Array.isArray(items) || !items.length) return;
    const heading = document.createElement('h3');
    heading.textContent = 'Published Help Articles';
    heading.style.margin = '0 0 12px 0';
    resultsContainer.appendChild(heading);

    items.forEach((art) => {
      const card = document.createElement('div');
      card.className = 'result-card';

      const title = document.createElement('h4');
      title.style.margin = '0 0 6px 0';
      title.textContent = `${art.title} [${art.category}]`;

      const body = document.createElement('p');
      body.style.margin = '0 0 10px 0';
      body.textContent = String(art.body_md || art.summary || '');

      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'topic-chip';
      btn.textContent = `Helpful (${Number(art.helpful_count || 0)})`;
      btn.addEventListener('click', async () => {
        const sp = portalSlugParam();
        const qs = sp ? `?${sp}` : '';
        const r = await fetch(`${BACKEND_URL}/api/public/help/articles/${encodeURIComponent(art.slug)}/helpful${qs}`, { method: 'POST' });
        if (r.ok) {
          const d = await r.json();
          btn.textContent = `Helpful (${d.helpful_count})`;
          btn.disabled = true;
        }
      });

      card.appendChild(title);
      card.appendChild(body);
      card.appendChild(btn);
      resultsContainer.appendChild(card);
    });
  }

  async function loadInitialArticles() {
    if (!resultsContainer) return;
    const sp = portalSlugParam();
    const qs = sp ? `?${sp}` : '';
    try {
      const res = await fetch(`${BACKEND_URL}/api/public/help/articles${qs}`);
      if (!res.ok) return;
      const data = await res.json();
      renderDynamicArticles(data.items || []);
    } catch (_) {}
  }

  async function performSearch() {
    if (!searchInput || !resultsContainer || !loadingEl || !errorEl) return;
    const q = searchInput.value.trim();
    if (q.length < 2) return;

    resultsContainer.innerHTML = '';
    errorEl.style.display = 'none';
    loadingEl.style.display = 'block';
    resultsContainer.setAttribute('aria-busy', 'true');

    try {
      const sp = portalSlugParam();
      const artQs = sp ? `?${sp}&q=${encodeURIComponent(q)}` : `?q=${encodeURIComponent(q)}`;
      const [kbRes, artRes] = await Promise.all([
        fetch(`${BACKEND_URL}/api/public/kb/search?q=${encodeURIComponent(q)}`),
        fetch(`${BACKEND_URL}/api/public/help/articles${artQs}`),
      ]);
      loadingEl.style.display = 'none';
      resultsContainer.setAttribute('aria-busy', 'false');

      const artData = artRes.ok ? await artRes.json() : { items: [] };
      renderDynamicArticles(artData.items || []);

      if (!kbRes.ok) {
        if (kbRes.status === 429) throw new Error('Too many requests. Please try again later.');
        if (!(artData.items || []).length) throw new Error('Failed to fetch results.');
        return;
      }
      const data = await kbRes.json();

      if ((!data.results || data.results.length === 0) && !(artData.items || []).length) {
        resultsContainer.innerHTML = '<div class="result-card" style="text-align: center; color: var(--text-muted);">No answers found for your query. Try asking our agent below!</div>';
        return;
      }

      (data.results || []).forEach((result) => {
        const card = document.createElement('div');
        card.className = 'result-card';
        const div = document.createElement('div');
        const lines = String(result.text || '').split('\n');
        lines.forEach((line, idx) => {
          if (idx > 0) div.appendChild(document.createElement('br'));
          div.appendChild(document.createTextNode(line));
        });
        card.appendChild(div);
        resultsContainer.appendChild(card);
      });
    } catch (err) {
      loadingEl.style.display = 'none';
      resultsContainer.setAttribute('aria-busy', 'false');
      errorEl.textContent = err.message;
      errorEl.style.display = 'block';
    }
  }

  if (searchBtn) searchBtn.addEventListener('click', performSearch);
  document.querySelectorAll('.topic-chip[data-query]').forEach((chip) => {
    chip.addEventListener('click', () => {
      if (!searchInput) return;
      searchInput.value = chip.dataset.query || '';
      performSearch();
    });
  });
  if (searchInput) {
    searchInput.addEventListener('keypress', (e) => {
      if (e.key === 'Enter') performSearch();
    });
  }
  if (chatCtaBtn) {
    chatCtaBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      const launcher = document.getElementById('launcher');
      if (launcher) launcher.click();
    });
  }

  document.addEventListener('DOMContentLoaded', loadInitialArticles);
})();
