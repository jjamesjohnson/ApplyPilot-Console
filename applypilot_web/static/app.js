/* ApplyPilot console — no build step, no dependencies. */
(() => {
  const CSRF = document.querySelector('meta[name="csrf"]').content;
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];

  async function post(url, body) {
    const r = await fetch(url, {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-CSRF-Token': CSRF},
      body: JSON.stringify(body || {}),
    });
    let data = {};
    try { data = await r.json(); } catch (_) { /* empty body */ }
    if (!r.ok && !data.error) data.error = data.detail || `HTTP ${r.status}`;
    return data;
  }

  let toastTimer;
  function toast(msg, bad = false) {
    const t = $('#toast');
    t.textContent = msg;
    t.className = 'show' + (bad ? ' bad' : '');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.className = ''; }, bad ? 6000 : 2500);
  }

  async function refreshCounts() {
    try {
      const r = await (await fetch('/api/counts')).json();
      for (const [k, v] of Object.entries(r.counts)) $$(`[data-count="${k}"]`).forEach(e => { e.textContent = v; });
      const a = $('#active-run');
      if (a) {
        a.classList.toggle('hidden', !r.active_run);
        if (r.active_run) { a.href = `/runs/${r.active_run}`; $('span', a).textContent = r.active_run; }
      }
      return r;
    } catch (_) { return null; }
  }

  // -- live log (SSE) ---------------------------------------------------------
  function follow(runId, pre, onDone) {
    if (!runId || !pre) return null;
    pre.textContent = '';
    const es = new EventSource(`/api/runs/${runId}/stream`);
    let atBottom = true;
    pre.addEventListener('scroll', () => { atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 20; });
    es.onmessage = (ev) => {
      pre.append(JSON.parse(ev.data) + '\n');
      if (atBottom) pre.scrollTop = pre.scrollHeight;
    };
    es.addEventListener('done', (ev) => {
      es.close();
      const st = JSON.parse(ev.data).status;
      pre.append(`\n[console] run finished: ${st}\n`);
      if (atBottom) pre.scrollTop = pre.scrollHeight;
      onDone && onDone(st);
    });
    es.onerror = () => { /* browser retries automatically */ };
    return es;
  }

  function wireCancel() {
    const b = $('#cancel-run');
    if (!b) return;
    b.addEventListener('click', async () => {
      if (!b.dataset.run || !confirm('Cancel this run? It gets SIGINT first, then SIGTERM after 20 s.')) return;
      const r = await post(`/api/runs/${b.dataset.run}/cancel`);
      toast(r.ok ? 'Cancelling…' : 'Run is not active', !r.ok);
    });
  }

  async function startRun(kind, opts) {
    const r = await post('/api/runs', {kind, opts});
    if (!r.ok) { toast(r.error || 'could not start', true); return null; }
    toast(`Run #${r.id} started`);
    return r.id;
  }

  // -- board ------------------------------------------------------------------
  function board() {
    const form = $('#runform');
    const pre = $('#log');
    const cancel = $('#cancel-run');
    const showOpts = () => {
      const kind = form.kind.value;
      $$('.opts label', form).forEach(l => l.classList.toggle('hidden', !l.dataset.for.split(' ').includes(kind)));
    };
    form.kind.addEventListener('change', showOpts);
    showOpts();
    $$('button.run').forEach(b => b.addEventListener('click', () => {
      form.kind.value = b.dataset.kind; showOpts();
      form.scrollIntoView({behavior: 'smooth', block: 'center'});
      form.querySelector('button[type=submit]').focus();
    }));
    let es = null;
    const watch = (id, active) => {
      es && es.close();
      pre.dataset.run = id;
      cancel.dataset.run = id;
      cancel.classList.toggle('hidden', !active);
      es = follow(id, pre, () => { cancel.classList.add('hidden'); refreshCounts(); });
    };
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const kind = form.kind.value;
      const opts = {};
      $$('.opts label:not(.hidden) input, .opts label:not(.hidden) select', form).forEach(i => {
        opts[i.name] = i.type === 'checkbox' ? i.checked : i.value;
      });
      if (kind === 'apply' && !opts.dry_run &&
          !confirm(`Really submit up to ${opts.limit} application(s)? Dry run is OFF.`)) return;
      const id = await startRun(kind, opts);
      if (id) { watch(id, true); refreshCounts(); }
    });
    wireCancel();
    if (pre.dataset.run) watch(pre.dataset.run, !!document.querySelector('#active-run:not(.hidden)'));
    setInterval(refreshCounts, 5000);
  }

  // -- run page ---------------------------------------------------------------
  function runPage() {
    const pre = $('#log');
    wireCancel();
    follow(pre.dataset.run, pre, (st) => {
      const s = $('#run-status'); s.textContent = st; s.className = `badge st-${st}`;
      $('#cancel-run').classList.add('hidden');
    });
  }

  // -- queue page -------------------------------------------------------------
  function queue(actions) {
    const bulk = $('#bulk');
    const qkey = bulk.dataset.queue;
    const tbody = $('#jobs tbody');
    const detail = $('#detail');
    const undoBtn = $('#undo-last');
    let cur = -1;
    let lastBatch = null;  // urls of the last decision, for page-level undo
    const rows = () => $$('tr[data-url]', tbody);
    const selected = () => rows().filter(r => $('.sel', r).checked);
    const updateSel = () => { $('#sel-count').textContent = `${selected().length} selected`; };

    async function show(i) {
      const rs = rows();
      if (!rs.length) { detail.innerHTML = '<p class="dim">Queue is empty.</p>'; cur = -1; return; }
      cur = Math.max(0, Math.min(i, rs.length - 1));
      rs.forEach((r, k) => r.classList.toggle('cur', k === cur));
      const row = rs[cur];
      row.scrollIntoView({block: 'nearest'});
      const url = row.dataset.url;
      const html = await (await fetch(`/job?url=${encodeURIComponent(url)}&queue=${qkey}`)).text();
      if (rows()[cur] === row) {
        detail.innerHTML = html;
        detail.scrollTop = 0;
        $$('.tabs button', detail).forEach(b => b.addEventListener('click', () => {
          $$('.tabs button', detail).forEach(x => x.classList.toggle('on', x === b));
          $$('.tab', detail).forEach(t => t.classList.toggle('hidden', t.dataset.tab !== b.dataset.tab));
        }));
      }
    }

    const targetRows = () => {
      const t = selected();
      return t.length ? t : (cur >= 0 && rows()[cur] ? [rows()[cur]] : []);
    };

    function rememberReason(reason) {
      const list = $('#reason-list');
      if (!reason || !list) return;
      if ([...list.options].some(o => o.value.toLowerCase() === reason.toLowerCase())) return;
      const o = document.createElement('option'); o.value = reason; list.prepend(o);
    }

    function setBadge(row, reason) {
      const b = $('.rej', row);
      if (!b) return;
      b.textContent = `✗ ${b.dataset.stage}${reason ? ': ' + reason : ''}`;
      b.title = reason || '';
    }

    async function act(action, opts = {}) {
      if (!actions.includes(action) && action !== 'undo') return;
      const targets = opts.rows || targetRows();
      if (!targets.length) { toast('Nothing selected', true); return; }
      const urls = targets.map(r => r.dataset.url);
      if (action === 'mark_applied' && !confirm(`Mark ${urls.length} job(s) as applied?`)) return;
      const reason = (opts.reason !== undefined ? opts.reason : (($('#reason') || {}).value || '')).trim();
      const r = await post('/api/act', {urls, action, reason, queue: qkey});
      if (r.error) { toast(r.error, true); return; }
      if (r.errors && r.errors.length) toast(r.errors.join('\n'), true);
      if (r.done && (action === 'reject' || action === 'reason')) rememberReason(reason);
      if (r.done && action === 'reason') {
        // rows stay in the Rejected queue -- just update them
        toast(reason ? `reason set on ${r.done} job(s): ${reason}` : `reason cleared on ${r.done} job(s)`);
        lastBatch = urls; undoBtn.classList.remove('hidden');
        targets.forEach(t => { if (!r.errors.some(e => e.startsWith(t.dataset.url + ':'))) setBadge(t, reason); });
        if (cur >= 0) show(cur);
        return;
      }
      if (r.done) {
        toast(`${action.replace('_', ' ')}: ${r.done} job(s)${action === 'reject' && reason ? ' — ' + reason : ''}`);
        if (['approve', 'reject', 'send_approve', 'clear', 'send_clear'].includes(action)) {
          lastBatch = urls; undoBtn.classList.remove('hidden');
        }
        const firstIdx = rows().indexOf(targets[0]);
        targets.forEach(t => { if (!r.errors.some(e => e.startsWith(t.dataset.url + ':'))) t.remove(); });
        $('#select-all').checked = false;
        updateSel();
        show(firstIdx);
        refreshCounts();
      }
    }

    async function undoLast() {
      if (!lastBatch) return;
      const r = await post('/api/act', {urls: lastBatch, action: 'undo', queue: qkey});
      if (r.done) { toast(`Undid ${r.done}; reloading`); setTimeout(() => location.reload(), 400); }
      else toast((r.errors || []).join('\n') || 'nothing to undo', true);
    }

    // Shift+R: ask for a reason for just this reject
    const dlg = $('#reason-dlg');
    function rejectWithPrompt() {
      if (!dlg || !actions.includes('reject')) return;
      const targets = targetRows();
      if (!targets.length) { toast('Nothing selected', true); return; }
      const input = $('#reason-dlg-input');
      $('#reason-dlg-n').textContent = `${targets.length} job${targets.length > 1 ? 's' : ''}`;
      input.value = ($('#reason') || {}).value || '';
      dlg.returnValue = '';
      dlg.showModal();
      input.focus(); input.select();
      dlg.addEventListener('close', () => {
        if (dlg.returnValue === 'ok') act('reject', {rows: targets, reason: input.value});
      }, {once: true});
    }

    // reason edit form inside the detail panel (rejected jobs)
    detail.addEventListener('submit', async (e) => {
      const form = e.target.closest('form.reason-edit');
      if (!form) return;
      e.preventDefault();
      const row = rows().find(r => r.dataset.url === form.dataset.url);
      const reason = form.elements.reason.value.trim();
      const r = await post('/api/act', {urls: [form.dataset.url], action: 'reason', reason, queue: qkey});
      if (r.error || (r.errors && r.errors.length)) { toast(r.error || r.errors.join('\n'), true); return; }
      rememberReason(reason);
      if (row) setBadge(row, reason);
      lastBatch = [form.dataset.url]; undoBtn.classList.remove('hidden');
      toast(reason ? `reason saved: ${reason}` : 'reason cleared');
      if (cur >= 0) show(cur);
    });

    tbody.addEventListener('click', (e) => {
      const row = e.target.closest('tr[data-url]');
      if (!row) return;
      if (e.target.classList.contains('sel')) { updateSel(); return; }
      show(rows().indexOf(row));
    });
    $('#select-all').addEventListener('change', (e) => {
      rows().forEach(r => { $('.sel', r).checked = e.target.checked; }); updateSel();
    });
    $$('button[data-act]', bulk).forEach(b => b.addEventListener('click', () => act(b.dataset.act)));
    undoBtn.addEventListener('click', undoLast);
    $$('button.run[data-quick]').forEach(b => b.addEventListener('click', async () => {
      const kind = b.dataset.kind;
      const msg = kind === 'apply' ? 'Start apply (dry run, 1 job, visible Chrome)?' : `Start "${b.textContent.trim()}" with default options?`;
      if (!confirm(msg)) return;
      const id = await startRun(kind, kind === 'apply' ? {dry_run: true, limit: 1} : {});
      if (id) location.href = `/runs/${id}`;
    }));

    document.addEventListener('keydown', (e) => {
      if (e.target.matches('input[type=text], input:not([type]), select, textarea') || e.metaKey || e.ctrlKey || e.altKey) return;
      const k = e.key;
      if (k === 'j' || k === 'ArrowDown') { e.preventDefault(); show(cur + 1); }
      else if (k === 'k' || k === 'ArrowUp') { e.preventDefault(); show(cur - 1); }
      else if (k === 'x' && cur >= 0) { const c = $('.sel', rows()[cur]); c.checked = !c.checked; updateSel(); }
      else if (k === 'a') act('approve');
      else if (k === 's') act('send_approve');
      else if (k === 'r') act('reject');
      else if (k === 'R') { e.preventDefault(); rejectWithPrompt(); }
      else if (k === 'u') undoLast();
      else if (k === 'o' && cur >= 0) {
        const a = $('.links a', detail);
        if (a && a.getAttribute('href') !== '#') window.open(a.href, '_blank', 'noopener');
      }
      else if (k === '?') $('#keys').showModal();
    });

    if (rows().length) show(0);
    setInterval(refreshCounts, 10000);
  }

  window.APP = {board, queue, runPage, toast};
})();
